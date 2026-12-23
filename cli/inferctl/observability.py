"""可观测性（CloudWatch 模式）的集群内组件。AWS 侧（日志组、告警、面板、IAM）在 infra/lib/observability-stack.ts。

- fluent-bit：vLLM 和平台组件的容器日志 → CloudWatch Logs。默认只跑在系统节点和 GPU 节点上，不碰客户业务；
  advanced.observability.extra_log_namespaces 里列出的命名空间才会采集，这时会跑到所有节点
- observer：关键指标、K8s 事件、冷启动分段 → CloudWatch（assets/observer/）
- dcgm-exporter：GPU 指标。连节点上已有的 DCGM 服务（EKS 节点监控 add-on 自带），不需要特权
- ServiceMonitor / PodMonitor：让集群内 Prometheus 多抓 Karpenter 和 GPU 指标（白名单）
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, List, Mapping

from .addons import OBSERVABILITY_NAMESPACE, PROMETHEUS_NAMESPACE, PROMETHEUS_URL, namespace_manifest
from .serving import BASE_SECURITY_CONTEXT, pinned_image

Manifest = Dict[str, Any]

NAMESPACE = OBSERVABILITY_NAMESPACE  # 和 CDK 里 Pod Identity 关联的命名空间、ServiceAccount 一致
FLUENT_BIT, OBSERVER, DCGM = "fluent-bit", "observer", "dcgm-exporter"
METRIC_NAMESPACE = "Inferctl"
PLATFORM_NAMESPACES = ("keda", PROMETHEUS_NAMESPACE, NAMESPACE)
# kube-system 里只收和扩缩容、入口有关的组件，不收所有 DaemonSet
KUBE_SYSTEM_PODS = ("karpenter", "aws-load-balancer-controller", "coredns")
OBSERVER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "observer")
DCGM_PORT = 9400
KARPENTER_METRICS = "karpenter_nodepools_(cost_total|usage|limit)|karpenter_cloudprovider_errors_total"
DCGM_METRICS = (
    "DCGM_FI_DEV_(GPU_UTIL_RATIO|FB_USED_BYTES|FB_FREE_BYTES|GPU_TEMP_CELSIUS|BOARD_POWER_WATTS|XID_ERRORS.*)"
)
NODE_USER = 65534


def enabled(config: Mapping[str, Any]) -> bool:
    return bool(config["advanced"]["observability"].get("enabled"))


def log_group(config: Mapping[str, Any], kind: str) -> str:
    return f"/inferctl/{config['name']}/{kind}"


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:12]


def _service_account(name: str) -> Manifest:
    return {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": name, "namespace": NAMESPACE},
        "automountServiceAccountToken": False,
    }


def _configmap(name: str, data: Mapping[str, str]) -> Manifest:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": NAMESPACE},
        "data": dict(data),
    }


def _env(values: Mapping[str, str]) -> List[Dict[str, str]]:
    return [{"name": k, "value": v} for k, v in values.items()]


def _role_affinity(*roles: str) -> Manifest:
    term = {"matchExpressions": [{"key": "inferctl/node-role", "operator": "In", "values": list(roles)}]}
    return {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [term]}}}


# ---- Fluent Bit ----
FLUENT_BIT_PARSERS = """[PARSER]
    Name   pod_file
    Format regex
    Regex  ^.*/(?<pod>[^_/]+)_(?<namespace>[^_]+)_(?<container>.+)-[0-9a-f]{64}\\.log$
"""


def _log_paths(namespaces: List[str]) -> str:
    return ",".join(f"/var/log/containers/*_{ns}_*.log" for ns in namespaces)


def fluent_bit_config(config: Mapping[str, Any]) -> str:
    extra = config["advanced"]["observability"].get("extra_log_namespaces") or []
    app = _log_paths([config["serving"]["namespace"], *extra])
    system = ",".join(f"/var/log/containers/{pod}-*_kube-system_*.log" for pod in KUBE_SYSTEM_PODS)
    platform = f"{_log_paths(list(PLATFORM_NAMESPACES))},{system}"

    def tail(tag: str, path: str, exclude: str = "") -> str:
        skip = f"    Exclude_Path     {exclude}\n" if exclude else ""
        return f"""[INPUT]
    Name             tail
    Tag              {tag}.*
    Path             {path}
{skip}    Path_Key         file
    multiline.parser cri
    DB               /fluent-bit/state/{tag}.db
    Mem_Buf_Limit    32MB
    Skip_Long_Lines  On
    Read_from_Head   On

"""

    def output(tag: str) -> str:
        return f"""[OUTPUT]
    Name                cloudwatch_logs
    Match               {tag}.*
    region              {config['region']}
    log_group_name      {log_group(config, tag)}
    log_stream_prefix   fallback-
    log_stream_template $namespace.$pod.$container
    auto_create_group   Off
    Retry_Limit         10

"""

    return (
        """[SERVICE]
    Flush         5
    Log_Level     warn
    Parsers_File  /fluent-bit/config/parsers.conf
    HTTP_Server   On
    HTTP_Port     2020

"""
        + tail("app", app)
        # 不收自己的日志：写失败时会自己放大自己
        + tail("platform", platform, exclude=f"/var/log/containers/{FLUENT_BIT}-*_{NAMESPACE}_*.log")
        + """[FILTER]
    Name         parser
    Match        *
    Key_Name     file
    Parser       pod_file
    Reserve_Data On

[FILTER]
    Name    grep
    Match   app.*
    Exclude log "GET /(health|metrics) HTTP

[FILTER]
    Name       record_modifier
    Match      *
    Remove_key file
    Remove_key _p
    Remove_key time

"""
        + output("app")
        + output("platform")
    )


def _fluent_bit(config: Mapping[str, Any], versions: Mapping[str, Any]) -> List[Manifest]:
    files = {"fluent-bit.conf": fluent_bit_config(config), "parsers.conf": FLUENT_BIT_PARSERS}
    labels = {"app": FLUENT_BIT}
    everywhere = bool(config["advanced"]["observability"].get("extra_log_namespaces"))
    container = {
        "name": FLUENT_BIT,
        "image": pinned_image(versions, "fluentBit"),
        "command": ["/fluent-bit/bin/fluent-bit", "-c", "/fluent-bit/config/fluent-bit.conf"],
        "env": _env({"AWS_REGION": config["region"]}),
        "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
        # 节点上的日志文件只有 root 能读；其余权限全部去掉，日志目录只读挂载
        "securityContext": {**BASE_SECURITY_CONTEXT, "runAsUser": 0, "readOnlyRootFilesystem": True},
        "livenessProbe": {"httpGet": {"path": "/", "port": 2020}, "periodSeconds": 30, "failureThreshold": 5},
        "volumeMounts": [
            {"name": "config", "mountPath": "/fluent-bit/config", "readOnly": True},
            {"name": "containers", "mountPath": "/var/log/containers", "readOnly": True},
            {"name": "pods", "mountPath": "/var/log/pods", "readOnly": True},
            {"name": "state", "mountPath": "/fluent-bit/state"},
        ],
    }
    pod = {
        "serviceAccountName": FLUENT_BIT,
        "priorityClassName": "system-node-critical",
        "tolerations": [{"operator": "Exists"}],
        "terminationGracePeriodSeconds": 30,
        "containers": [container],
        "volumes": [
            {"name": "config", "configMap": {"name": FLUENT_BIT}},
            # containers/ 里是指向 pods/ 的软链接，两个都要；不挂整个 /var/log
            {"name": "containers", "hostPath": {"path": "/var/log/containers"}},
            {"name": "pods", "hostPath": {"path": "/var/log/pods"}},
            # 读到哪里了：重启后接着读，不重复上传
            {"name": "state", "hostPath": {"path": "/var/fluent-bit/inferctl", "type": "DirectoryOrCreate"}},
        ],
        **({} if everywhere else {"affinity": _role_affinity("system", "gpu")}),
    }
    return [
        _service_account(FLUENT_BIT),
        _configmap(FLUENT_BIT, files),
        _workload("DaemonSet", FLUENT_BIT, labels, files, pod),
    ]


def _workload(kind: str, name: str, labels: Manifest, files: Any, pod: Manifest, **spec: Any) -> Manifest:
    template = {
        "metadata": {"labels": labels, "annotations": {"inferctl/config": _digest(files)}},
        "spec": pod,
    }
    return {
        "apiVersion": "apps/v1",
        "kind": kind,
        "metadata": {"name": name, "namespace": NAMESPACE, "labels": labels},
        "spec": {"selector": {"matchLabels": labels}, "template": template, **spec},
    }


# ---- observer ----
def _observer_files() -> Dict[str, str]:
    files = {}
    for name in sorted(os.listdir(OBSERVER_DIR)):
        if name.endswith(".py"):
            with open(os.path.join(OBSERVER_DIR, name), encoding="utf-8") as handle:
                files[name] = handle.read()
    return files


def _rule(group: str, resources: List[str], verbs: List[str]) -> Manifest:
    return {"apiGroups": [group], "resources": resources, "verbs": verbs}


def _role(namespace: str, rules: List[Manifest]) -> List[Manifest]:
    """只读，按命名空间授权。"""
    metadata = {"name": "inferctl-observer", "namespace": namespace}
    rbac = "rbac.authorization.k8s.io"
    return [
        {"apiVersion": f"{rbac}/v1", "kind": "Role", "metadata": metadata, "rules": rules},
        {
            "apiVersion": f"{rbac}/v1",
            "kind": "RoleBinding",
            "metadata": metadata,
            "roleRef": {"apiGroup": rbac, "kind": "Role", "name": metadata["name"]},
            "subjects": [{"kind": "ServiceAccount", "name": OBSERVER, "namespace": NAMESPACE}],
        },
    ]


def _cluster_role() -> List[Manifest]:
    rbac, name = "rbac.authorization.k8s.io", "inferctl-observer"
    rules = [_rule("", ["nodes"], ["list"]), _rule("karpenter.sh", ["nodeclaims"], ["list"])]
    return [
        {"apiVersion": f"{rbac}/v1", "kind": "ClusterRole", "metadata": {"name": name}, "rules": rules},
        {
            "apiVersion": f"{rbac}/v1",
            "kind": "ClusterRoleBinding",
            "metadata": {"name": name},
            "roleRef": {"apiGroup": rbac, "kind": "ClusterRole", "name": name},
            "subjects": [{"kind": "ServiceAccount", "name": OBSERVER, "namespace": NAMESPACE}],
        },
    ]


def _observer(config: Mapping[str, Any], versions: Mapping[str, Any]) -> List[Manifest]:
    serving = config["serving"]["namespace"]
    files = _observer_files()
    env = {
        "AWS_REGION": config["region"],
        "DEPLOYMENT": config["name"],
        "SERVING_NAMESPACE": serving,
        "GPU_PROFILES": ",".join(p["name"] for p in config["gpu"]["profiles"]),
        "PROMETHEUS_URL": PROMETHEUS_URL,
        "METRIC_NAMESPACE": METRIC_NAMESPACE,
        "EVENTS_LOG_GROUP": log_group(config, "events"),
        "COLDSTART_LOG_GROUP": log_group(config, "coldstart"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    # 3 分钟没有成功上报过就重启
    alive = "import os,sys,time; sys.exit(time.time() - os.path.getmtime('/tmp/healthy') > 180)"
    container = {
        "name": OBSERVER,
        "image": pinned_image(versions, "observer"),
        "command": ["python3", "/app/main.py"],
        "env": _env(env),
        "resources": {"requests": {"cpu": "50m", "memory": "96Mi"}, "limits": {"memory": "384Mi"}},
        "securityContext": {**BASE_SECURITY_CONTEXT, "readOnlyRootFilesystem": True},
        "livenessProbe": {
            "exec": {"command": ["python3", "-c", alive]},
            "initialDelaySeconds": 180,
            "periodSeconds": 60,
            "timeoutSeconds": 10,
        },
        "volumeMounts": [
            {"name": "app", "mountPath": "/app", "readOnly": True},
            {"name": "tmp", "mountPath": "/tmp"},
        ],
    }
    pod = {
        "serviceAccountName": OBSERVER,
        "automountServiceAccountToken": True,  # 只读访问 Kubernetes API
        "securityContext": {"runAsNonRoot": True, "runAsUser": NODE_USER, "runAsGroup": NODE_USER},
        "nodeSelector": {"inferctl/node-role": "system"},
        "tolerations": [{"key": "CriticalAddonsOnly", "operator": "Exists"}],
        "containers": [container],
        "volumes": [
            {"name": "app", "configMap": {"name": OBSERVER}},
            {"name": "tmp", "emptyDir": {"sizeLimit": "16Mi"}},
        ],
    }
    events = _rule("", ["events"], ["list"])
    return [
        _service_account(OBSERVER),
        _configmap(OBSERVER, files),
        *_role(
            serving,
            [
                events,
                _rule("", ["pods"], ["list"]),
                _rule("", ["pods/log"], ["get"]),
                _rule("apps", ["deployments"], ["list"]),
                _rule("keda.sh", ["scaledobjects"], ["list"]),
            ],
        ),
        *_role("default", [events]),  # 节点、NodeClaim 的事件记在 default 命名空间
        *_cluster_role(),
        _workload(
            "Deployment", OBSERVER, {"app": OBSERVER}, files, pod, replicas=1, strategy={"type": "Recreate"}
        ),
    ]


# ---- GPU 指标 ----
def _dcgm_exporter(versions: Mapping[str, Any]) -> List[Manifest]:
    host = {"name": "NODE_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.hostIP"}}}
    container = {
        "name": DCGM,
        "image": pinned_image(versions, "dcgmExporter"),
        # 远程模式：GPU 由节点监控 add-on 的 DCGM 服务读取，这个容器不碰 GPU 设备
        "args": ["--remote-hostengine-info", "$(NODE_IP):5555", "--address", f":{DCGM_PORT}"],
        "env": [host],
        "ports": [{"name": "metrics", "containerPort": DCGM_PORT}],
        "resources": {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"memory": "512Mi"}},
        "securityContext": BASE_SECURITY_CONTEXT,
    }
    pod = {
        "automountServiceAccountToken": False,
        "securityContext": {"runAsNonRoot": True, "runAsUser": NODE_USER, "runAsGroup": NODE_USER},
        "nodeSelector": {"inferctl/node-role": "gpu"},
        "tolerations": [{"key": "nvidia.com/gpu", "operator": "Exists"}],
        "containers": [container],
    }
    return [_workload("DaemonSet", DCGM, {"app": DCGM}, [], pod)]


def _keep(names: str) -> List[Manifest]:
    """Karpenter 一次输出两万多行，只留面板和告警用到的。"""
    return [{"sourceLabels": ["__name__"], "regex": names, "action": "keep"}]


def _monitors() -> List[Manifest]:
    """都建在 monitoring：Prometheus 只加载可信命名空间里的监控对象（addons.py）。"""
    api = {"apiVersion": "monitoring.coreos.com/v1"}
    return [
        {
            **api,
            "kind": "ServiceMonitor",
            "metadata": {"name": "karpenter", "namespace": PROMETHEUS_NAMESPACE},
            "spec": {
                "namespaceSelector": {"matchNames": ["kube-system"]},
                "selector": {"matchLabels": {"app.kubernetes.io/name": "karpenter"}},
                "endpoints": [
                    {
                        "port": "http-metrics",
                        "interval": "30s",
                        "metricRelabelings": _keep(KARPENTER_METRICS),
                    }
                ],
            },
        },
        {
            **api,
            "kind": "PodMonitor",
            "metadata": {"name": DCGM, "namespace": PROMETHEUS_NAMESPACE},
            "spec": {
                "namespaceSelector": {"matchNames": [NAMESPACE]},
                "selector": {"matchLabels": {"app": DCGM}},
                "podMetricsEndpoints": [
                    {"port": "metrics", "interval": "15s", "metricRelabelings": _keep(DCGM_METRICS)}
                ],
            },
        },
    ]


def _privileged_namespace() -> Manifest:
    """Fluent Bit 要用 hostPath 读节点日志，baseline 不允许；这个命名空间只放 inferctl 自己的采集组件。"""
    manifest = namespace_manifest(NAMESPACE)
    labels = {**manifest["metadata"]["labels"], "pod-security.kubernetes.io/enforce": "privileged"}
    return {**manifest, "metadata": {**manifest["metadata"], "labels": labels}}


def manifests(config: Mapping[str, Any], versions: Mapping[str, Any]) -> List[Manifest]:
    return [
        _privileged_namespace(),
        *_fluent_bit(config, versions),
        *_observer(config, versions),
        *_dcgm_exporter(versions),
        *_monitors(),
    ]


# 关掉可观测性时要删的、不在 NAMESPACE 里的对象：(种类, 名字, 命名空间)
def outside_objects(config: Mapping[str, Any]) -> List[List[str]]:
    serving = config["serving"]["namespace"]
    return [
        ["clusterrole,clusterrolebinding", "inferctl-observer"],
        ["role,rolebinding", "inferctl-observer", "-n", serving],
        ["role,rolebinding", "inferctl-observer", "-n", "default"],
        ["servicemonitor", "karpenter", "-n", PROMETHEUS_NAMESPACE],
        ["podmonitor", DCGM, "-n", PROMETHEUS_NAMESPACE],
    ]
