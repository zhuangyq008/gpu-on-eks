"""交互回答和最终部署配置（交给 CDK 的契约，见 infra/lib/config.ts）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

from .az_select import AzSelection, ProfilePlacement
from .gateway import HostedZone

SCHEMA_VERSION = 1


@dataclass(frozen=True)
class SubnetRef:
    subnet_id: str
    zone_id: str
    cidr: str = ""
    route_table_id: str = ""


@dataclass(frozen=True)
class NetworkChoice:
    mode: str  # "new" | "existing"
    cidr: Optional[str] = None  # 新建时是要创建的 CIDR；现有 VPC 时是它的主 CIDR
    secondary_cidrs: Tuple[str, ...] = ()
    vpc_id: Optional[str] = None
    private_subnets: Tuple[SubnetRef, ...] = ()  # 与 zones 顺序一致
    public_subnets: Tuple[SubnetRef, ...] = ()
    existing_interface_endpoints: Tuple[str, ...] = ()
    s3_covered_route_table_ids: Tuple[str, ...] = ()  # 已经挂了 S3 网关终端节点的路由表


@dataclass(frozen=True)
class AccessChoice:
    mode: str  # "internal" | "public"
    certificate_arn: Optional[str] = None
    allowed_cidrs: Tuple[str, ...] = ()
    open_to_internet: bool = False  # 公网且不限来源 IP 时，客户明确确认过


@dataclass(frozen=True)
class CapacityChoice:
    min_replicas: int
    max_replicas: int


@dataclass(frozen=True)
class FeatureChoice:
    async_channel: bool
    bedrock_overflow: bool
    alert_email: Optional[str] = None
    # 客户 Web 应用的入口：AWS Load Balancer Controller（ALB Ingress / NLB）+ WAF WebACL
    web_ingress: bool = False
    # ExternalDNS 允许管理的 Route 53 公有托管区域；为空 = 不装 ExternalDNS
    dns_zones: Tuple[HostedZone, ...] = ()


@dataclass(frozen=True)
class Answers:
    network: NetworkChoice
    access: AccessChoice
    capacity: CapacityChoice
    features: FeatureChoice


@dataclass(frozen=True)
class EndpointPlan:
    interface: Tuple[str, ...]
    skipped: Tuple[Tuple[str, str], ...]  # (服务, 原因)
    s3_gateway: bool
    s3_route_table_ids: Tuple[str, ...]  # 空 = 新建 VPC 的全部私有路由表


@dataclass(frozen=True)
class DeploymentConfig:
    name: str
    account: str
    region: str
    admin_principal_arn: str
    selection: AzSelection
    system_instance_type: str
    observability_mode: str  # "cloudwatch" | "grafana"
    answers: Answers
    endpoints: EndpointPlan
    advanced: Mapping[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        a = self.answers
        return {
            "schemaVersion": SCHEMA_VERSION,
            "name": self.name,
            "account": self.account,
            "region": self.region,
            "adminPrincipalArn": self.admin_principal_arn,
            "zones": [{"zoneId": z.zone_id, "zoneName": z.zone_name} for z in self.selection.zones],
            "network": _network_dict(a.network, self.endpoints),
            "access": {
                "mode": a.access.mode,
                "certificateArn": a.access.certificate_arn,
                "allowedCidrs": list(a.access.allowed_cidrs),
                "openToInternet": a.access.open_to_internet,
            },
            "gpu": {
                "minReplicas": a.capacity.min_replicas,
                "maxReplicas": a.capacity.max_replicas,
                "profiles": [_placement_dict(p) for p in self.selection.placements],
            },
            "systemNodes": {"instanceType": self.system_instance_type},
            "features": {
                "asyncChannel": a.features.async_channel,
                "bedrockOverflow": a.features.bedrock_overflow,
                "alertEmail": a.features.alert_email,
            },
            "observability": {"mode": self.observability_mode},
            "addons": addons_section(a.features),
            "serving": serving_section(),
            "advanced": dict(self.advanced),
        }


# 推理服务的固定命名（Python 生成、CDK 读取：Pod Identity 关联和 K8s 清单用的是同一份）
SERVING_NAMESPACE = "qwen-vl"
VLLM_SERVICE_ACCOUNT = "vllm"
SYNC_SERVICE_ACCOUNT = "model-sync"
MODEL_PREFIX = "models/"
# vLLM 编译缓存（torch.compile / Triton 产物）。vLLM 只读，由 inferctl 写入（见 compile_cache.py）
COMPILE_CACHE_PREFIX = "compile-cache/"


def addons_section(features: Optional[FeatureChoice] = None) -> Dict[str, Any]:
    """集群插件的选择。没有 features（旧版本保存的配置）时全部关闭：升级不会悄悄改动客户的集群。"""
    zones = features.dns_zones if features else ()
    return {
        "ingress": {"enabled": bool(features and features.web_ingress)},
        "externalDns": {
            "enabled": bool(zones),
            "hostedZones": [{"id": z.zone_id, "name": z.name} for z in zones],
        },
    }


def serving_section() -> Dict[str, Any]:
    return {
        "namespace": SERVING_NAMESPACE,
        "vllmServiceAccount": VLLM_SERVICE_ACCOUNT,
        "syncServiceAccount": SYNC_SERVICE_ACCOUNT,
        "modelPrefix": MODEL_PREFIX,
        "compileCachePrefix": COMPILE_CACHE_PREFIX,
    }


# 会新增资源和费用的功能：旧配置里没有这一项时保持关闭，由客户自己打开
_OPT_IN = {"observability": {"enabled": False}}


def migrate_config(data: Mapping[str, Any]) -> Dict[str, Any]:
    """旧版本 inferctl 保存的配置缺少后来新增的派生字段（不含客户输入）：补上默认值，不改客户的选择。"""
    from .advanced import DEFAULTS, deep_merge  # 避免循环导入
    from .catalog import PROFILES

    catalog = {p.name: p for p in PROFILES}
    gpu = dict(data.get("gpu") or {})
    profiles = []
    for profile in gpu.get("profiles", []):
        known = catalog.get(profile.get("name"))
        defaults = (
            {
                "podCpu": known.pod_cpu,
                "podMemory": known.pod_memory,
                "servingLimits": profile_limits(known),
                "cSla": known.c_sla,
            }
            if known
            else {}
        )
        profiles.append({**defaults, **profile})
    return {
        **data,
        "gpu": {**gpu, "profiles": profiles},
        "serving": {**serving_section(), **dict(data.get("serving") or {})},
        "addons": data.get("addons") or addons_section(),
        # 新版本新增的高级配置项用默认值补上；客户已有的值优先
        "advanced": deep_merge(deep_merge(DEFAULTS, _OPT_IN), data.get("advanced") or {}),
    }


def _network_dict(network: NetworkChoice, endpoints: EndpointPlan) -> Dict[str, Any]:
    return {
        "mode": network.mode,
        "cidr": network.cidr,
        "secondaryCidrs": list(network.secondary_cidrs),
        "vpcId": network.vpc_id,
        "privateSubnets": [
            {"subnetId": s.subnet_id, "zoneId": s.zone_id, "cidr": s.cidr, "routeTableId": s.route_table_id}
            for s in network.private_subnets
        ],
        "publicSubnets": [{"subnetId": s.subnet_id, "zoneId": s.zone_id} for s in network.public_subnets],
        "endpoints": {
            "interface": list(endpoints.interface),
            "s3Gateway": endpoints.s3_gateway,
            "s3RouteTableIds": list(endpoints.s3_route_table_ids),
        },
    }


def _placement_dict(placement: ProfilePlacement) -> Dict[str, Any]:
    p = placement.profile
    return {
        "name": p.name,
        "instanceTypes": list(p.instance_types),
        "tensorParallel": p.tensor_parallel,
        "replicasPerNode": p.replicas_per_node,
        "nodepoolWeight": p.nodepool_weight,
        "experimental": p.experimental,
        "zoneIds": list(placement.zone_ids),
        "podCpu": p.pod_cpu,
        "podMemory": p.pod_memory,
        "servingLimits": profile_limits(p),
        "cSla": p.c_sla,
    }


def profile_limits(profile: Any) -> Dict[str, Any]:
    return {
        "maxModelLen": profile.max_model_len,
        "maxNumSeqs": profile.max_num_seqs,
        "maxImages": profile.max_images,
    }
