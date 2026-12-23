"""推理服务的 K8s 清单：命名空间、ServiceAccount、权重同步 Job、每个 GPU profile 一个 vLLM Deployment。

- 一个 Deployment 对应一个 GPU profile（TP 大小、GPU 数不同，不能共用一个 Pod 模板）；共用一个 Service。
- 主力 profile 的副本数 = minReplicas，回退 profile 从 0 开始；回退的自动扩容由 KEDA 负责（docs/03 §9 待实现）。
- 权重用 Run:ai Model Streamer 直接从 S3 流式加载（docs/01 §4.2），不经过本地磁盘。
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import AbstractSet, Any, Dict, List, Mapping, Optional

from . import compile_cache
from .addons import namespace_manifest
from .model_source import DEFAULT_ENDPOINTS, HUGGINGFACE
from .placement import ZONE_KEY, preferred_zone, zone_preference

Manifest = Dict[str, Any]

APP_LABEL = {"app": "qwen-vl"}
SERVED_MODEL_NAME = "qwen-vl"
VLLM_PORT = 8000
STREAMER_CONCURRENCY = 16
STARTUP_TIMEOUT_SECONDS = 1800
SYNC_DEADLINE_SECONDS = 3 * 3600  # 跨境下载可能只有约 10 MB/s，37.5 GB 要 1 小时以上
# 私有 / 需要授权的 Hugging Face 模型：客户自己建这个 Secret（docs/04 §5.9），没有就匿名下载
TOKEN_SECRET = "model-source-token"
TOKEN_KEY = "token"
SYNC_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "model_sync.py")


def model_prefix(config: Mapping[str, Any], versions: Mapping[str, Any]) -> str:
    """s3 前缀里带上 revision：换模型版本不会覆盖正在使用的权重。"""
    model = versions["model"]
    name = model["id"].split("/")[-1].lower()
    return f"{config['serving']['modelPrefix']}{name}/{model['revision'][:12]}/"


def image_ref(versions: Mapping[str, Any]) -> str:
    return pinned_image(versions, "vllm")


def pinned_image(versions: Mapping[str, Any], name: str) -> str:
    """按 digest 引用镜像（tag 可以被重新推送）。"""
    image = versions["images"][name]
    repository = image["tag"].rsplit(":", 1)[0]
    return f"{repository}@{image['digest']}"


# 去掉全部 capabilities + seccomp：两者都不影响 GPU 访问（设备由 NVIDIA 运行时挂载）
BASE_SECURITY_CONTEXT = {
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
    "seccompProfile": {"type": "RuntimeDefault"},
}
SYNC_USER = 1000


def _sync_script() -> str:
    with open(SYNC_SCRIPT, encoding="utf-8") as handle:
        return handle.read()


def _sync_digest(versions: Mapping[str, Any]) -> str:
    return hashlib.sha256((_sync_script() + image_ref(versions)).encode()).hexdigest()[:6]


def sync_job_name(versions: Mapping[str, Any], template: Mapping[str, Any]) -> str:
    """Job 的 Pod 模板不可变：名字里带上整个模板的哈希，模板有任何变化就换一个新 Job。"""
    digest = hashlib.sha256(json.dumps(template, sort_keys=True).encode()).hexdigest()[:6]
    return f"model-sync-{versions['model']['revision'][:8]}-{digest}"


def base_manifests(config: Mapping[str, Any]) -> List[Manifest]:
    serving = config["serving"]
    ns = serving["namespace"]
    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": SERVED_MODEL_NAME, "namespace": ns, "labels": APP_LABEL},
        "spec": {
            "selector": APP_LABEL,
            "ports": [{"name": "http", "port": VLLM_PORT, "targetPort": VLLM_PORT}],
        },
    }
    return [
        namespace_manifest(ns),
        _service_account(ns, serving["vllmServiceAccount"]),
        _service_account(ns, serving["syncServiceAccount"]),
        service,
        compile_cache.configmap(ns),
    ]


def _service_account(namespace: str, name: str) -> Manifest:
    return {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": name, "namespace": namespace},
        "automountServiceAccountToken": False,
    }


def _token_env(model: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """token 只经 Secret 传给 Job，不进部署配置和命令行。只发给 Hugging Face 官方站，不发给镜像站。"""
    if model["source"] != HUGGINGFACE or model["endpoint"] != DEFAULT_ENDPOINTS[HUGGINGFACE]:
        return []
    ref = {"name": TOKEN_SECRET, "key": TOKEN_KEY, "optional": True}
    return [{"name": "HF_TOKEN", "valueFrom": {"secretKeyRef": ref}}]


def sync_job(config: Mapping[str, Any], versions: Mapping[str, Any], bucket: str) -> List[Manifest]:
    """权重同步：跑在通用 CPU 节点上，用 vLLM 镜像（自带 huggingface_hub + boto3）。"""
    ns = config["serving"]["namespace"]
    script = _sync_script()
    model = versions["model"]
    env = {
        "MODEL_SOURCE": model["source"],
        "MODEL_ENDPOINT": model["endpoint"],
        "MODEL_ID": versions["model"]["id"],
        "MODEL_REVISION": versions["model"]["revision"],
        "S3_BUCKET": bucket,
        "S3_PREFIX": model_prefix(config, versions),
        "AWS_REGION": config["region"],
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "HF_HOME": "/tmp/hf",  # 非 root 用户没有可写的 HOME
        "HOME": "/tmp",
    }
    configmap = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        # 名字带哈希：脚本更新时不会改掉正在运行的旧 Job 用的脚本
        "metadata": {"name": f"model-sync-script-{_sync_digest(versions)}", "namespace": ns},
        "data": {"model_sync.py": script},
    }
    job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"namespace": ns, "labels": {"app": "model-sync"}},
        "spec": {
            "backoffLimit": 2,
            "activeDeadlineSeconds": SYNC_DEADLINE_SECONDS,
            "ttlSecondsAfterFinished": 86400,
            "template": {
                "metadata": {"labels": {"app": "model-sync"}},
                "spec": {
                    "serviceAccountName": config["serving"]["syncServiceAccount"],
                    "restartPolicy": "Never",
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": SYNC_USER,
                        "runAsGroup": SYNC_USER,
                    },
                    "nodeSelector": {"inferctl/node-role": "general", "kubernetes.io/arch": "amd64"},
                    "containers": [
                        {
                            "name": "sync",
                            "image": image_ref(versions),
                            "command": ["python3", "/scripts/model_sync.py"],
                            "env": [{"name": k, "value": v} for k, v in env.items()] + _token_env(model),
                            "resources": {
                                "requests": {"cpu": "2", "memory": "4Gi"},
                                "limits": {"memory": "8Gi"},
                            },
                            "securityContext": BASE_SECURITY_CONTEXT,
                            "volumeMounts": [
                                {"name": "script", "mountPath": "/scripts", "readOnly": True},
                                {"name": "work", "mountPath": "/tmp"},
                            ],
                        }
                    ],
                    "volumes": [
                        {
                            "name": "script",
                            "configMap": {"name": f"model-sync-script-{_sync_digest(versions)}"},
                        },
                        {"name": "work", "emptyDir": {"sizeLimit": "20Gi"}},
                    ],
                },
            },
        },
    }
    name = sync_job_name(versions, job["spec"]["template"])
    return [configmap, {**job, "metadata": {"name": name, **job["metadata"]}}]


def effective_limits(config: Mapping[str, Any], profile: Mapping[str, Any]) -> Dict[str, int]:
    """高级配置的值和 profile 的上限取较小者（显存小的回退机型需要收紧）。"""
    serving = config["advanced"]["serving"]
    caps = profile.get("servingLimits") or {}

    def pick(value: int, cap: Any) -> int:
        return min(value, cap) if isinstance(cap, int) else value

    return {
        "max_model_len": pick(serving["max_model_len"], caps.get("maxModelLen")),
        "max_num_seqs": pick(serving["max_num_seqs"], caps.get("maxNumSeqs")),
        "max_images": pick(serving["max_images_per_request"], caps.get("maxImages")),
    }


def vllm_args(
    config: Mapping[str, Any], versions: Mapping[str, Any], bucket: str, profile: Mapping[str, Any]
) -> List[str]:
    serving = config["advanced"]["serving"]
    limits = effective_limits(config, profile)
    # 0 = 纯文本模型：不传多模态参数
    mm_limit = {"image": limits["max_images"], "video": 0}
    mm_args = [f"--limit-mm-per-prompt={json.dumps(mm_limit)}"] if limits["max_images"] else []
    return [
        f"s3://{bucket}/{model_prefix(config, versions)}",
        "--load-format=runai_streamer",
        f"--model-loader-extra-config={json.dumps({'concurrency': STREAMER_CONCURRENCY})}",
        f"--served-model-name={SERVED_MODEL_NAME}",
        f"--tensor-parallel-size={profile['tensorParallel']}",
        f"--max-model-len={limits['max_model_len']}",
        f"--max-num-seqs={limits['max_num_seqs']}",
        f"--gpu-memory-utilization={serving['gpu_memory_utilization']}",
        *mm_args,
        "--host=0.0.0.0",
        f"--port={VLLM_PORT}",
        *serving.get("extra_args", []),
    ]


def _zone_placement(config: Mapping[str, Any]) -> Dict[str, Any]:
    zone = preferred_zone(config)
    if zone:
        return {"affinity": zone_preference(zone)}
    return {
        "topologySpreadConstraints": [
            {
                "maxSkew": 1,
                "topologyKey": ZONE_KEY,
                "whenUnsatisfiable": "ScheduleAnyway",
                "labelSelector": {"matchLabels": APP_LABEL},
            }
        ]
    }


def vllm_deployment(
    config: Mapping[str, Any],
    versions: Mapping[str, Any],
    bucket: str,
    profile: Mapping[str, Any],
    replicas: Optional[int],
) -> Manifest:
    labels = {**APP_LABEL, "inferctl/gpu-profile": profile["name"]}
    gpus = profile["tensorParallel"]
    image, args = image_ref(versions), vllm_args(config, versions, bucket, profile)
    cache_key = compile_cache.cache_key(
        prefix=config["serving"]["compileCachePrefix"],
        profile=profile["name"],
        image=image,
        revision=versions["model"]["revision"],
        args=args,
    )
    env = {
        "AWS_REGION": config["region"],
        "HF_HUB_OFFLINE": "1",  # 启动过程不访问外网
        "VLLM_CACHE_ROOT": compile_cache.CACHE_ROOT,
    }
    container = {
        "name": compile_cache.VLLM_CONTAINER,
        "image": image,
        "command": ["vllm", "serve"],
        "args": args,
        "env": [{"name": k, "value": v} for k, v in env.items()],
        "ports": [{"name": "http", "containerPort": VLLM_PORT}],
        "resources": {
            "requests": {"cpu": profile["podCpu"], "memory": profile["podMemory"], "nvidia.com/gpu": gpus},
            "limits": {"memory": profile["podMemory"], "nvidia.com/gpu": gpus},
        },
        "startupProbe": _probe(10, STARTUP_TIMEOUT_SECONDS // 10),
        "readinessProbe": _probe(5, 3),
        # 先从网关摘掉流量，再停止接收请求
        "lifecycle": {"preStop": {"exec": {"command": ["sleep", "15"]}}},
        "volumeMounts": [
            {"name": compile_cache.VOLUME, "mountPath": compile_cache.MOUNT},
            {"name": "shm", "mountPath": "/dev/shm"},
        ],
        "securityContext": BASE_SECURITY_CONTEXT,
    }
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": f"vllm-{profile['name']}",
            "namespace": config["serving"]["namespace"],
            "labels": labels,
        },
        "spec": {
            # 不多开：多开一个副本就要多一台 GPU 节点
            "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1}},
            "selector": {"matchLabels": labels},
            "template": {
                # inferctl 从就绪的 Pod 上读这个 key，把它冷编译出来的缓存存到 S3
                "metadata": {"labels": labels, "annotations": {compile_cache.ANNOTATION: cache_key}},
                "spec": {
                    "serviceAccountName": config["serving"]["vllmServiceAccount"],
                    "nodeSelector": {"inferctl/gpu-profile": profile["name"]},
                    "tolerations": [{"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}],
                    **_zone_placement(config),
                    "terminationGracePeriodSeconds": 180,
                    "initContainers": [
                        compile_cache.restore_container(
                            image=image,
                            bucket=bucket,
                            key=cache_key,
                            region=config["region"],
                            security_context=BASE_SECURITY_CONTEXT,
                        )
                    ],
                    "containers": [container],
                    "volumes": [
                        # 编译缓存约 250 MB；上限防止异常内容写满节点的临时存储
                        {"name": compile_cache.VOLUME, "emptyDir": {"sizeLimit": "20Gi"}},
                        {"name": "shm", "emptyDir": {"medium": "Memory", "sizeLimit": "16Gi"}},
                        compile_cache.restore_volume(),
                    ],
                },
            },
        },
    }
    if replicas is None:  # 已存在的 Deployment：副本数归 KEDA 管，不覆盖
        return deployment
    return {**deployment, "spec": {"replicas": replicas, **deployment["spec"]}}


def _probe(period: int, failures: int) -> Dict[str, Any]:
    return {
        "httpGet": {"path": "/health", "port": VLLM_PORT},
        "periodSeconds": period,
        "failureThreshold": failures,
    }


def vllm_deployments(
    config: Mapping[str, Any],
    versions: Mapping[str, Any],
    bucket: str,
    existing: AbstractSet[str] = frozenset(),
) -> List[Manifest]:
    """首次创建时：主力 profile 跑 minReplicas，其余从 0 开始。已经存在的 Deployment 不写副本数（由 KEDA 管）。"""
    profiles = config["gpu"]["profiles"]
    minimum = config["gpu"]["minReplicas"]
    result = []
    for index, profile in enumerate(profiles):
        name = f"vllm-{profile['name']}"
        initial = None if name in existing else (minimum if index == 0 else 0)
        result.append(vllm_deployment(config, versions, bucket, profile, initial))
    return result
