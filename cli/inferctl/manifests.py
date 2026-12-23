"""生成 Karpenter 的 EC2NodeClass / NodePool（JSON，kubectl 直接接受，不依赖 PyYAML）。

节点分层见 docs/01 §3.1：
- general：客户的非 GPU 业务，不带污点
- gpu-<profile>：每个 GPU profile 一个，带 nvidia.com/gpu 污点，weight 决定回退顺序
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .placement import preferred_zone

KARPENTER_API = "karpenter.sh/v1"
NODECLASS_API = "karpenter.k8s.aws/v1"
NODE_ROLE_LABEL = "inferctl/node-role"
GPU_PROFILE_LABEL = "inferctl/gpu-profile"
GPU_TAINT = {"key": "nvidia.com/gpu", "value": "true", "effect": "NoSchedule"}
GENERAL_INSTANCE_CATEGORIES = ["c", "m", "r"]
MIN_INSTANCE_GENERATION = "5"  # 只用第 6 代及以后
NODE_EXPIRE_AFTER = "720h"
NEAR_GPU_POOL = "general-near-gpu"
NEAR_GPU_WEIGHT = 10  # general 没有权重（0），新节点先从这个池开

Manifest = Dict[str, Any]


class ManifestError(Exception):
    """CDK 输出里缺少生成节点池所需的值。"""


def gpu_limit(profile: Mapping[str, Any], max_replicas: int) -> int:
    """NodePool 的 GPU 上限 = 跑满 max_replicas 需要的节点数 × 每节点 GPU 数。"""
    per_node = profile["replicasPerNode"]
    gpus_per_node = per_node * profile["tensorParallel"]
    return math.ceil(max_replicas / per_node) * gpus_per_node


# GPU 节点（目录里的 GPU 机型都带本地 NVMe）：
# - instanceStorePolicy RAID0：Karpenter 把 NVMe 组成 RAID0，containerd、kubelet、Pod 临时存储都放上去，
#   EBS 数据盘只剩系统数据和日志（AMI 自带的数据盘快照是 18 GiB，不能更小）
# - SOCI 并行下载 + 并行解压（不需要 SOCI index）：默认参数很保守（每个镜像 3 路下载、不分块、1 路解压），
#   按 AWS 的推荐值调大。vLLM 镜像 9.2 GB，只有几个超过 1 GB 的大层，解压并发再大没有意义
GPU_USER_DATA = """[settings.container-runtime]
snapshotter = "soci"

[settings.container-runtime-plugins.soci-snapshotter]
pull-mode = "parallel-pull-unpack"

[settings.container-runtime-plugins.soci-snapshotter.parallel-pull-unpack]
max-concurrent-downloads-per-image = 20
concurrent-download-chunk-size = "16mb"
max-concurrent-unpacks-per-image = 4
discard-unpacked-layers = true
"""


def render(config: Mapping[str, Any], outputs: Mapping[str, str], bottlerocket: str) -> List[Manifest]:
    """config 是 inferctl 保存的部署配置（JSON 契约），outputs 是 EKS 栈的 CloudFormation 输出。"""
    node_role = _required(outputs, "KarpenterNodeRoleName")
    security_group = _required(outputs, "ClusterSecurityGroupId")
    subnets = [s for s in _required(outputs, "PrivateSubnetIds").split(",") if s]
    # 系统 tag 放在最后，客户的 tag 不能覆盖它
    tags = {**config["advanced"]["compliance"]["tags"], "inferctl:deployment": config["name"]}
    base = {
        "role": node_role,
        "amiSelectorTerms": [{"alias": f"bottlerocket@{bottlerocket}"}],
        "subnetSelectorTerms": [{"id": s} for s in subnets],
        "securityGroupSelectorTerms": [{"id": security_group}],
        "metadataOptions": {
            "httpEndpoint": "enabled",
            "httpProtocolIPv6": "disabled",
            "httpPutResponseHopLimit": 1,
            "httpTokens": "required",
        },
        "tags": tags,
    }
    zone_ids = [z["zoneId"] for z in config["zones"]]
    manifests = [
        _nodeclass("general", base, data_volume={"volumeSize": "50Gi", "volumeType": "gp3"}),
        _nodeclass(
            "gpu",
            {**base, "instanceStorePolicy": "RAID0", "userData": GPU_USER_DATA},
            data_volume={"volumeSize": "30Gi", "volumeType": "gp3"},
        ),
        *_general_nodepools(config["advanced"]["general_nodes"], zone_ids, preferred_zone(config)),
    ]
    warm = config["advanced"]["scaling"]["warm_node_minutes"]
    max_replicas = config["gpu"]["maxReplicas"]
    spot = config["advanced"]["capacity"]["gpu_spot"]
    for profile in config["gpu"]["profiles"]:
        manifests.extend(_gpu_nodepools(profile, max_replicas, warm, spot))
    return manifests


def _required(outputs: Mapping[str, str], key: str) -> str:
    value = outputs.get(key)
    if not value:
        raise ManifestError(f"EKS 栈的输出里没有 {key}，请先完成 CloudFormation 部署")
    return value


def _nodeclass(name: str, base: Mapping[str, Any], data_volume: Mapping[str, Any]) -> Manifest:
    # Bottlerocket：xvda 是只读的系统盘，xvdb 放容器镜像和数据
    devices = [
        {"deviceName": "/dev/xvda", "ebs": {"volumeSize": "4Gi", "volumeType": "gp3", "encrypted": True}},
        {"deviceName": "/dev/xvdb", "ebs": {**data_volume, "encrypted": True}},
    ]
    return {
        "apiVersion": NODECLASS_API,
        "kind": "EC2NodeClass",
        "metadata": {"name": name},
        "spec": {**base, "blockDeviceMappings": devices},
    }


def _requirement(key: str, values: Sequence[str], operator: str = "In") -> Dict[str, Any]:
    return {"key": key, "operator": operator, "values": list(values)}


def _general_nodepools(
    general: Mapping[str, Any], zone_ids: Sequence[str], near_gpu: Optional[str]
) -> List[Manifest]:
    if near_gpu is None:
        return [_general_nodepool(general, zone_ids)]
    # 两个池各有完整的 vCPU 上限：首选 AZ 出故障时，另一个 AZ 要接得住全部应用。代价是合计上限变成 2 倍
    near = _general_nodepool(general, [near_gpu])
    return [
        {
            **near,
            "metadata": {"name": NEAR_GPU_POOL},
            "spec": {"weight": NEAR_GPU_WEIGHT, **near["spec"]},
        },
        _general_nodepool(general, zone_ids),
    ]


def _general_nodepool(general: Mapping[str, Any], zone_ids: Sequence[str]) -> Manifest:
    return {
        "apiVersion": KARPENTER_API,
        "kind": "NodePool",
        "metadata": {"name": "general"},
        "spec": {
            "template": {
                "metadata": {"labels": {NODE_ROLE_LABEL: "general"}},
                "spec": {
                    "nodeClassRef": {"group": "karpenter.k8s.aws", "kind": "EC2NodeClass", "name": "general"},
                    "requirements": [
                        _requirement("kubernetes.io/arch", general["arch"]),
                        _requirement("kubernetes.io/os", ["linux"]),
                        _requirement("karpenter.sh/capacity-type", general["capacity_types"]),
                        _requirement("karpenter.k8s.aws/instance-category", GENERAL_INSTANCE_CATEGORIES),
                        _requirement(
                            "karpenter.k8s.aws/instance-generation", [MIN_INSTANCE_GENERATION], "Gt"
                        ),
                        _requirement("topology.k8s.aws/zone-id", zone_ids),
                    ],
                    "expireAfter": NODE_EXPIRE_AFTER,
                },
            },
            "limits": {"cpu": str(general["cpu_limit"])},
            "disruption": {"consolidationPolicy": "WhenEmptyOrUnderutilized", "consolidateAfter": "1m"},
        },
    }


SPOT_OFF, SPOT_FALLBACK, SPOT_PREFER = "off", "fallback", "prefer"
ON_DEMAND = ("reserved", "on-demand")


def spot_pool_name(profile: str) -> str:
    return f"gpu-{profile}-spot"


def _gpu_nodepools(
    profile: Mapping[str, Any], max_replicas: int, warm_minutes: int, spot: str
) -> List[Manifest]:
    """同一个池里允许多种容量类型时，Karpenter 总是先选 Spot。所以「按需优先」要拆成两个池，用权重排先后：
    按需没货时，同一个机型马上改用 Spot，不用等 3 分钟再换机型。"""
    types = [*ON_DEMAND, "spot"] if spot == SPOT_PREFER else list(ON_DEMAND)
    main = _gpu_nodepool(profile, max_replicas, warm_minutes, types)
    if spot != SPOT_FALLBACK:
        return [main]
    extra = _gpu_nodepool(profile, max_replicas, warm_minutes, ["spot"])
    return [
        main,
        {
            **extra,
            "metadata": {**extra["metadata"], "name": spot_pool_name(profile["name"])},
            "spec": {**extra["spec"], "weight": max(1, profile["nodepoolWeight"] - 1)},
        },
    ]


def _gpu_nodepool(
    profile: Mapping[str, Any], max_replicas: int, warm_minutes: int, capacity_types: Sequence[str]
) -> Manifest:
    labels = {NODE_ROLE_LABEL: "gpu", GPU_PROFILE_LABEL: profile["name"]}
    return {
        "apiVersion": KARPENTER_API,
        "kind": "NodePool",
        "metadata": {"name": f"gpu-{profile['name']}", "labels": {GPU_PROFILE_LABEL: profile["name"]}},
        "spec": {
            "weight": profile["nodepoolWeight"],
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "nodeClassRef": {"group": "karpenter.k8s.aws", "kind": "EC2NodeClass", "name": "gpu"},
                    "taints": [GPU_TAINT],
                    "requirements": [
                        _requirement("node.kubernetes.io/instance-type", profile["instanceTypes"]),
                        _requirement("karpenter.sh/capacity-type", capacity_types),
                        _requirement("topology.k8s.aws/zone-id", profile["zoneIds"]),
                    ],
                    "expireAfter": NODE_EXPIRE_AFTER,
                },
            },
            "limits": {"nvidia.com/gpu": str(gpu_limit(profile, max_replicas))},
            # 只回收空节点，绝不为了装箱驱逐正在推理的 Pod；空节点保留一段时间作为保温节点
            "disruption": {"consolidationPolicy": "WhenEmpty", "consolidateAfter": f"{warm_minutes}m"},
        },
    }
