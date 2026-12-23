"""4 个必问问题及其追问（见 docs/03 §3.1）。"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from . import model_source, placement
from .advanced import DEFAULTS, ConfigError
from .az_select import AzSelection, AzSelectionError, select_azs
from .capacity import estimate_cost, max_replicas_by_quota, replica_defaults
from .catalog import GPU_QUOTA_CODE, MAX_GPU_REPLICAS, PROFILES
from .console import Aborted, Console
from .gateway import AwsGateway, EndpointServices, GatewayError, HostedZone
from .models import AccessChoice, Answers, CapacityChoice, FeatureChoice, NetworkChoice, SubnetRef
from .names import is_hosted_zone
from .network import (
    PRIVATE,
    PUBLIC,
    ClassifiedSubnet,
    Vpc,
    classify_subnets,
    eligible_zone_ids,
    pick_subnets,
    rejection_reasons,
)
from .preflight import PreflightReport, pick_system_instance_type, quota_increase_command

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_EXISTING_VPC_REQUIREMENT = (
    "要求：至少 2 个 AZ 各有一个带 NAT/TGW 出口、空闲 IP 足够的私有子网，并且其中有 GPU 机型"
)


@dataclass(frozen=True)
class NetworkResult:
    choice: NetworkChoice
    selection: AzSelection


class VpcRejected(Exception):
    """现有 VPC 不满足要求；message 是给用户看的原因。"""


def ask_all(
    console: Console, report: PreflightReport, gw: AwsGateway, advanced: Mapping[str, Any]
) -> Tuple[Answers, AzSelection]:
    if report.selection is None:
        raise ValueError("环境检查没有选出 AZ，不能继续提问")
    console.heading("[2/3] 4 个问题（直接回车 = 使用默认值）")
    network = ask_network(console, report, report.selection, gw, advanced["network"]["cidr"])
    access = ask_access(console, network, gw)
    capacity = ask_capacity(console, report, network.selection)
    features = ask_features(console, report, gw)
    answers = Answers(network=network.choice, access=access, capacity=capacity, features=features)
    return answers, network.selection


# ---- 1. 网络 ----
def ask_network(
    console: Console,
    report: PreflightReport,
    default_selection: AzSelection,
    gw: AwsGateway,
    default_cidr: str,
) -> NetworkResult:
    options = [("new", f"新建 VPC（{default_cidr}）"), ("existing", "使用现有 VPC")]
    while True:
        mode = console.choose("1. 网络", options, "new")
        if mode == "new":
            return NetworkResult(NetworkChoice(mode="new", cidr=default_cidr), default_selection)
        result = _ask_existing_vpc(console, report, gw)
        if result is not None:
            return result


def _ask_existing_vpc(console: Console, report: PreflightReport, gw: AwsGateway) -> Optional[NetworkResult]:
    try:
        vpcs = gw.vpcs()
    except GatewayError as exc:
        console.status("fail", str(exc))
        return None
    if not vpcs:
        console.status("fail", "当前 region 没有可用的 VPC，请选择新建")
        return None
    by_id = {v.vpc_id: v for v in vpcs}
    vpc_id = console.choose(
        "选择 VPC",
        [(v.vpc_id, f"{v.vpc_id}  {v.cidr}  {v.name}{'（默认 VPC）' if v.is_default else ''}") for v in vpcs],
        vpcs[0].vpc_id,
    )
    try:
        result = inspect_existing_vpc(by_id[vpc_id], report, gw)
    except VpcRejected as exc:
        console.status("fail", f"这个 VPC 不能用：{exc}")
        return None
    for zone, subnet in zip(result.selection.zones, result.choice.private_subnets):
        console.status("ok", f"{zone.label}：私有子网 {subnet.subnet_id}（{subnet.cidr}）")
    return result


def inspect_existing_vpc(vpc: Vpc, report: PreflightReport, gw: AwsGateway) -> NetworkResult:
    """检查现有 VPC 能不能用；不能用时抛 VpcRejected。"""
    try:
        dns = gw.vpc_dns(vpc.vpc_id)
        route_tables = gw.route_tables(vpc.vpc_id)
        classified = classify_subnets(gw.subnets(vpc.vpc_id), route_tables)
        endpoints = gw.endpoint_services(vpc.vpc_id)
    except GatewayError as exc:
        raise VpcRejected(str(exc)) from exc
    if not (dns.support and dns.hostnames):
        raise VpcRejected(
            "没有开启 DNS 解析（enableDnsSupport）和 DNS 主机名（enableDnsHostnames），EKS 节点无法注册"
        )
    try:
        selection = select_azs(report.zones, report.offerings, PROFILES, eligible_zone_ids(classified))
    except AzSelectionError as exc:
        reasons = rejection_reasons(classified)
        detail = "\n      ".join([_EXISTING_VPC_REQUIREMENT, *reasons])
        raise VpcRejected(f"{exc}\n      {detail}") from exc
    if report.upper_bound_for(selection) < 1:
        profile = selection.primary.profile
        command = quota_increase_command(GPU_QUOTA_CODE, profile.vcpus_for(2))
        raise VpcRejected(
            f"这个 VPC 的 AZ 里只能用 {profile.instance_type}，G/VT 配额不够启动 1 个副本。{command}"
        )
    if pick_system_instance_type(selection, report.offerings) is None:
        raise VpcRejected("这个 VPC 的 AZ 里没有可用的系统节点机型")
    return NetworkResult(_existing_choice(vpc, classified, endpoints, selection), selection)


def _existing_choice(
    vpc: Vpc,
    classified: Sequence[ClassifiedSubnet],
    endpoints: EndpointServices,
    selection: AzSelection,
) -> NetworkChoice:
    zone_ids = frozenset(selection.zone_ids)
    private = pick_subnets(classified, PRIVATE, zone_ids)
    public = pick_subnets(classified, PUBLIC, zone_ids)
    return NetworkChoice(
        mode="existing",
        cidr=vpc.cidr,
        secondary_cidrs=vpc.secondary_cidrs,
        vpc_id=vpc.vpc_id,
        private_subnets=tuple(_subnet_ref(private[z]) for z in selection.zone_ids),
        public_subnets=tuple(_subnet_ref(public[z]) for z in selection.zone_ids if z in public),
        existing_interface_endpoints=tuple(sorted(endpoints.interface)),
        s3_covered_route_table_ids=tuple(sorted(endpoints.s3_gateway_route_table_ids)),
    )


def _subnet_ref(c: ClassifiedSubnet) -> SubnetRef:
    return SubnetRef(
        subnet_id=c.subnet.subnet_id,
        zone_id=c.subnet.zone_id,
        cidr=c.subnet.cidr,
        route_table_id=c.route_table_id or "",
    )


# ---- 2. 访问方式 ----
def ask_access(console: Console, network: NetworkResult, gw: AwsGateway) -> AccessChoice:
    options = [("internal", "仅内部访问"), ("public", "公网 HTTPS（需要 ACM 证书）")]
    console.status(
        "info",
        "当前版本的推理 API 只能在集群内访问（ClusterIP，没有认证）。这里的选择只会保存，网关上线后才生效",
    )
    while True:
        mode = console.choose("2. API 访问方式", options, "internal")
        if mode == "internal":
            console.status("info", "部署完成后可以用 e2e/infer_test.py 在集群内验证（docs/04 §5.2）")
            return AccessChoice(mode="internal")
        result = _ask_public(console, network, gw)
        if result is not None:
            return result


def _ask_public(console: Console, network: NetworkResult, gw: AwsGateway) -> Optional[AccessChoice]:
    choice = network.choice
    if choice.mode == "existing" and len(choice.public_subnets) < len(network.selection.zones):
        console.status("fail", "所选 VPC 在这两个 AZ 里没有齐全的公有子网，无法创建公网 ALB")
        return None
    try:
        certs = gw.issued_certificates()
    except GatewayError as exc:
        console.status("fail", str(exc))
        return None
    if not certs:
        console.status(
            "fail", "当前 region 没有 ISSUED 状态的 ACM 证书。请先申请证书，或者选择仅 VPC 内部访问"
        )
        return None
    cert = console.choose("选择证书", [(c.arn, c.domain) for c in certs], certs[0].arn)
    while True:
        raw = console.ask_text("允许访问的来源 CIDR（多个用逗号分隔）", "", validate_cidrs)
        cidrs = tuple(c.strip() for c in raw.split(",") if c.strip())
        if cidrs and not _is_open(cidrs):
            return AccessChoice(mode="public", certificate_arn=cert, allowed_cidrs=cidrs)
        console.status("warn", "不限制来源 IP：网关上线后，公网上任何地址都能访问")
        if not console.interactive:
            raise Aborted("非交互模式下不能对整个公网开放，请填写来源 CIDR")
        if console.ask_bool("确认对整个公网开放？", False):
            return AccessChoice(mode="public", certificate_arn=cert, allowed_cidrs=(), open_to_internet=True)


def _is_open(cidrs: Sequence[str]) -> bool:
    return any(ipaddress.ip_network(c).prefixlen == 0 for c in cidrs)


def validate_cidrs(raw: str) -> Optional[str]:
    for item in (c.strip() for c in raw.split(",") if c.strip()):
        try:
            ipaddress.ip_network(item, strict=True)
        except ValueError:
            try:
                fixed = ipaddress.ip_network(item, strict=False)
            except ValueError:
                return f"{item} 不是合法的 CIDR"
            return f"{item} 的主机位不为 0，应该写成 {fixed}"
    return None


# ---- 3. 副本数 ----
def ask_capacity(console: Console, report: PreflightReport, selection: AzSelection) -> CapacityChoice:
    profile = selection.primary.profile
    upper = min(report.upper_bound_for(selection), MAX_GPU_REPLICAS)
    if upper < 1:
        raise ValueError(f"G/VT 配额不足以启动 1 个 {profile.instance_type} 副本")
    defaults = replica_defaults(upper)
    console.line(f"  3. 副本数（上限 {upper}，按 {profile.instance_type} 和当前配额计算）")
    min_r = console.ask_int("最少副本数", defaults.min_replicas, 1, upper)
    max_r = console.ask_int("最多副本数", max(defaults.max_replicas, min_r), min_r, upper)
    if min_r < 2:
        console.status("warn", "只有 1 个常驻副本：没有跨 AZ 高可用，扩容期间也没有余量")
    _warn_fallback_quota(console, report, selection, max_r)
    cost = estimate_cost(profile, report.prices.get(profile.instance_type), min_r, max_r)
    if cost.baseline_monthly is not None and cost.peak_hourly is not None:
        console.status(
            "info",
            f"常驻 ≈ ${cost.baseline_monthly:,.0f}/月，满载 ≈ ${cost.peak_hourly:,.2f}/h（GPU 部分，On-Demand）",
        )
    return CapacityChoice(min_replicas=min_r, max_replicas=max_r)


def _warn_fallback_quota(
    console: Console, report: PreflightReport, selection: AzSelection, max_replicas: int
) -> None:
    """副本上限按主力机型计算；回退机型每副本占的 vCPU 更多时，同样的配额可能跑不满。"""
    if report.gpu_available_vcpus is None:
        return
    for candidate in selection.placements[1:]:
        fallback = candidate.profile
        reachable = max_replicas_by_quota(fallback, report.gpu_available_vcpus)
        if reachable < max_replicas:
            console.status(
                "warn",
                f"主力没货、回退到 {fallback.instance_type} 时，现有配额最多跑 {reachable} 个副本；"
                f"跑满 {max_replicas} 个需要 {fallback.vcpus_for(max_replicas)} vCPU",
            )


# ---- 4. 可选能力 ----
def ask_features(console: Console, report: PreflightReport, gw: AwsGateway) -> FeatureChoice:
    console.line("  4. 可选能力")
    async_on = console.ask_bool("预留异步通道（SQS）？（还没有实现；本版本只会预建 SQS 接口终端节点）", True)
    overflow = False
    if report.bedrock_overflow_available:
        overflow = console.ask_bool(
            "预留 Bedrock 溢出？（还没有实现，本版本只保存选择；上线后数据会发送给 Bedrock 上的另一个模型）",
            False,
        )
        if overflow:
            overflow = console.ask_bool(
                "确认：溢出的请求由 Qwen3-VL-235B 处理，输出可能和本地模型不一致。仍然启用？", False
            )
    else:
        console.status("info", "Bedrock 溢出：当前 region 不可用，已跳过")
    email = console.ask_text("告警邮箱（CloudWatch 告警发到这里；可留空，以后再订阅）", "", validate_email)
    if email:
        console.status("info", "部署过程中会收到一封 AWS 的订阅确认邮件，点击确认后才能收到告警")
    web = ask_web_ingress(console)
    zones = ask_external_dns(console, gw) if web else ()
    return FeatureChoice(
        async_channel=async_on,
        bedrock_overflow=overflow,
        alert_email=email or None,
        web_ingress=web,
        dns_zones=zones,
    )


def ask_az_affinity(console: Console, selection: AzSelection, advanced: Mapping[str, Any]) -> Dict[str, Any]:
    """应用和 GPU 要不要优先放在同一个 AZ。config.yaml 里已经选了就不问。返回新的 advanced。"""
    network = advanced["network"]
    if network["az_affinity"] != placement.SPREAD:
        return dict(advanced)
    where = "、".join(z.label for z in selection.zones if z.zone_id in selection.primary.zone_ids)
    console.line(f"     主力 GPU 所在的 AZ：{where}。跨 AZ 流量约 $0.02/GB（出入各计一次）")
    chosen = console.ask_bool("应用和 GPU 优先放在同一个 AZ？（省流量费；这个 AZ 出故障时影响更大）", False)
    mode = placement.PREFER_GPU_AZ if chosen else placement.SPREAD
    return {**advanced, "network": {**network, "az_affinity": mode}}


def ask_model_source(console: Console, advanced: Mapping[str, Any]) -> Dict[str, Any]:
    """权重从哪里来。config.yaml 里已经指定了模型就不问。返回新的 advanced。"""
    current = advanced["model"]
    if current != DEFAULTS["model"]:
        return dict(advanced)
    options = [
        (model_source.HUGGINGFACE, "Hugging Face：默认模型"),
        (model_source.MODELSCOPE, "ModelScope（魔搭）：默认模型，访问不了 Hugging Face 时用"),
        (model_source.S3, "自己的 S3 目录：权重已经在你的某个桶里，自动复制过来"),
        (model_source.UPLOAD, "自己上传：桶建好后会给出上传命令，传完再继续部署"),
    ]
    source = console.choose("模型权重从哪里来（都会先存到你自己的 S3）", options, model_source.HUGGINGFACE)
    chosen = {**current, "source": source}
    if source == model_source.S3:
        uri = console.ask_text(
            "权重目录（s3://<桶>/<目录>/，Hugging Face 格式）", "", model_source.s3_uri_problem
        )
        chosen = {**chosen, "s3_uri": uri}
    elif source == model_source.UPLOAD:
        name = console.ask_text("模型名（例如 my-model）", "", model_source.name_problem)
        revision = console.ask_text("版本号（以后换权重要用新的版本号）", "v1", model_source.revision_problem)
        chosen = {**chosen, "id": name, "revision": revision}
    else:
        console.status(
            "info", "要用站点上的其他模型：在 config.yaml 里填 model.id 和 model.revision（docs/04 §5.9）"
        )
    found = model_source.problem(chosen)
    if found:
        raise ConfigError(found)
    return {**advanced, "model": chosen}


def ask_web_ingress(console: Console) -> bool:
    console.line(
        "     Web 应用入口：客户自己的 Web 应用要通过 ALB（Ingress）或 NLB 对外（包括公网）提供服务时需要"
    )
    return console.ask_bool("安装 AWS Load Balancer Controller，并创建给公网 ALB 用的 WAF？", True)


MAX_DNS_ZONES = 10


def ask_external_dns(console: Console, gw: AwsGateway) -> Tuple[HostedZone, ...]:
    """可选：ExternalDNS 按 Ingress / Service 上的域名，自动在 Route 53 里建记录（只增不删）。"""
    try:
        zones = tuple(gw.public_hosted_zones())
    except GatewayError as exc:
        console.status("warn", "无法列出 Route 53 托管区域，跳过 ExternalDNS", str(exc))
        return ()
    # 区域 ID 和名字会拼进 IAM ARN 和 ExternalDNS 配置：不是标准域名的（例如含转义字符）不列出
    usable = tuple(z for z in zones if is_hosted_zone(z.zone_id, z.name))
    if len(usable) < len(zones):
        console.status("info", f"有 {len(zones) - len(usable)} 个托管区域的名字不是标准域名，不列出")
    zones = usable
    if not zones:
        console.status(
            "info", "账号里没有 Route 53 公有托管区域，跳过 ExternalDNS（客户在自己的 DNS 上把域名指向 ALB）"
        )
        return ()
    if not console.ask_bool("用 ExternalDNS 自动在 Route 53 里为 Ingress 建 DNS 记录？（只增不删）", False):
        return ()
    for index, zone in enumerate(zones, start=1):
        console.line(f"       [{index}] {zone.name}  ({zone.zone_id})")
    raw = console.ask_text(
        f"允许 ExternalDNS 管理哪些托管区域？（编号，逗号分隔，最多 {MAX_DNS_ZONES} 个）",
        "1",
        lambda text: _zone_indexes(text, len(zones))[1],
    )
    indexes, _ = _zone_indexes(raw, len(zones))
    return tuple(zones[i - 1] for i in indexes)


def _zone_indexes(raw: str, count: int) -> Tuple[Tuple[int, ...], Optional[str]]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts or not all(p.isdigit() and 1 <= int(p) <= count for p in parts):
        return (), f"请输入 1~{count} 之间的编号，多个用逗号分隔"
    indexes = tuple(dict.fromkeys(int(p) for p in parts))
    if len(indexes) > MAX_DNS_ZONES:
        return (), f"最多选 {MAX_DNS_ZONES} 个托管区域"
    return indexes, None


def validate_email(raw: str) -> Optional[str]:
    if raw and not _EMAIL.match(raw):
        return f"{raw} 不是合法的邮箱地址"
    return None
