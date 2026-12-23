"""高级配置（config.yaml）：默认值、合并和校验（见 docs/03 §3.3）。"""

from __future__ import annotations

import copy
import ipaddress
import re
from typing import Any, Dict, Mapping, Optional, Tuple

from . import model_source
from .names import is_k8s_name

DEFAULTS: Mapping[str, Mapping[str, Any]] = {
    # 用哪个模型、权重从哪里来（model_source.py）。都不填 = versions.json 里锁定的默认模型，从 Hugging Face 下载
    "model": {
        "source": model_source.HUGGINGFACE,
        "id": None,
        "revision": None,
        "endpoint": None,
        "s3_uri": None,
    },
    "serving": {
        "max_model_len": 32768,
        "max_images_per_request": 4,
        "max_image_pixels": 2097152,
        "gpu_memory_utilization": 0.92,
        "max_num_seqs": 128,
        "extra_args": [],
    },
    "scaling": {
        "c_sla": {},
        "target_utilization": 0.65,
        "waiting_threshold": 4,
        "kv_cache_threshold": 0.8,
        "warm_node_minutes": 10,
        "schedule": None,
    },
    # gpu_spot：off = 只用按需；fallback = 按需没货时才用 Spot；prefer = 优先 Spot（manifests.py）
    "capacity": {"extra_fallback_types": [], "gpu_spot": "off"},
    "general_nodes": {
        "arch": ["amd64"],
        "capacity_types": ["on-demand"],
        "cpu_limit": 200,
    },
    "network": {
        "cidr": "10.100.0.0/16",
        "nat_gateways": 1,
        "eks_endpoint": "public-and-private",
        # auto = 新建 VPC 时创建、现有 VPC 时不创建；客户用集中式终端节点时设为 off
        "interface_endpoints": "auto",
        # spread = 尽量分散到两个 AZ；prefer-gpu-az = 应用和 GPU 优先放在同一个 AZ（placement.py）
        "az_affinity": "spread",
    },
    "compliance": {"kms_key_arn": None, "tags": {}, "extra_admin_role_arns": []},
    "observability": {
        "enabled": True,
        "e2e_p95_seconds": 10,
        "extra_log_namespaces": [],
        "amp": "auto",
        "log_retention_days": {"app": 14, "access": 30, "coldstart": 90},
    },
    "image": {"source_registry": "docker.io", "credentials_secret_arn": None},
    "cdk": {"bootstrap_qualifier": None},
}

Path = Tuple[str, ...]

# 默认值为 None 的字段，允许的类型
_NULLABLE: Mapping[Path, Tuple[type, ...]] = {
    ("scaling", "schedule"): (dict,),
    ("compliance", "kms_key_arn"): (str,),
    ("image", "credentials_secret_arn"): (str,),
    ("cdk", "bootstrap_qualifier"): (str,),
}

# 自由结构的 dict：只检查是 dict，不检查里面的 key
_FREEFORM: Tuple[Path, ...] = (("scaling", "c_sla"), ("compliance", "tags"), ("scaling", "schedule"))

# CloudWatch Logs 只接受这些保留天数
LOG_RETENTION_DAYS = frozenset(
    {1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653}
)

_ENUMS: Mapping[Path, frozenset] = {
    ("model", "source"): frozenset(model_source.SOURCES),
    ("general_nodes", "arch"): frozenset({"amd64", "arm64"}),
    ("general_nodes", "capacity_types"): frozenset({"on-demand", "spot"}),
    ("network", "eks_endpoint"): frozenset({"public-and-private", "private"}),
    ("network", "nat_gateways"): frozenset({1, 2}),
    ("capacity", "gpu_spot"): frozenset({"off", "fallback", "prefer"}),
    ("network", "az_affinity"): frozenset({"spread", "prefer-gpu-az"}),
    ("observability", "amp"): frozenset({"auto", "on", "off"}),
    ("network", "interface_endpoints"): frozenset({"auto", "on", "off"}),
    ("observability", "log_retention_days", "app"): LOG_RETENTION_DAYS,
    ("observability", "log_retention_days", "access"): LOG_RETENTION_DAYS,
    ("observability", "log_retention_days", "coldstart"): LOG_RETENTION_DAYS,
}

_RANGES: Mapping[Path, Tuple[float, float]] = {
    ("serving", "gpu_memory_utilization"): (0.5, 0.98),
    ("serving", "max_images_per_request"): (0, 16),
    ("serving", "max_num_seqs"): (1, 1024),
    ("serving", "max_model_len"): (1024, 1_048_576),
    ("scaling", "warm_node_minutes"): (1, 1440),
    ("scaling", "target_utilization"): (0.1, 1.0),
    ("observability", "e2e_p95_seconds"): (0.1, 3600),
    ("scaling", "waiting_threshold"): (1, 1000),
    ("scaling", "kv_cache_threshold"): (0.1, 1.0),
    ("general_nodes", "cpu_limit"): (2, 10000),
}


class ConfigError(Exception):
    """config.yaml 有误。"""


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> Dict[str, Any]:
    """返回新的 dict，不修改输入。"""
    result: Dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(result.get(key), Mapping):
            result = {**result, key: deep_merge(result[key], value)}
        else:
            result = {**result, key: copy.deepcopy(value)}
    return result


def validate(override: Mapping[str, Any], defaults: Mapping[str, Any] = DEFAULTS, path: Path = ()) -> None:
    for key, value in override.items():
        here = path + (key,)
        dotted = ".".join(here)
        if key not in defaults:
            raise ConfigError(f"未知的配置项：{dotted}")
        _validate_value(here, dotted, value, defaults[key])


def _validate_value(here: Path, dotted: str, value: Any, default: Any) -> None:
    if default is None:
        allowed = _NULLABLE.get(here, (str,))
        if value is not None and not isinstance(value, allowed):
            raise ConfigError(f"{dotted} 的类型不对")
    elif isinstance(default, Mapping) and here not in _FREEFORM:
        if not isinstance(value, Mapping):
            raise ConfigError(f"{dotted} 应该是一个对象")
        validate(value, default, here)
    elif not _same_type(value, default):
        raise ConfigError(f"{dotted} 应该是 {type(default).__name__}，实际是 {type(value).__name__}")
    _validate_enum(here, dotted, value)
    _validate_range(here, dotted, value)
    _validate_special(here, dotted, value)


def _same_type(value: Any, default: Any) -> bool:
    if isinstance(value, bool) or isinstance(default, bool):
        return isinstance(value, bool) and isinstance(default, bool)
    if isinstance(default, (int, float)):
        return isinstance(value, (int, float))
    return isinstance(value, type(default))


def _validate_enum(here: Path, dotted: str, value: Any) -> None:
    allowed = _ENUMS.get(here)
    if allowed is None:
        return
    values = value if isinstance(value, list) else [value]
    bad = [v for v in values if v not in allowed]
    if bad or (isinstance(value, list) and not value):
        raise ConfigError(f"{dotted} 只能取 {sorted(allowed, key=str)}，实际是 {value}")


_IAM_ROLE_ARN = re.compile(r"^arn:aws[a-z-]*:iam::\d{12}:role/[\w+=,.@/-]+$")
# 只接受 key ARN：alias 不能用于 KMS grant（EBS 卷）和 EKS Secret 加密
_KMS_KEY_ARN = re.compile(
    r"^arn:aws[a-z-]*:kms:[a-z]{2}(-[a-z]+)+-\d:\d{12}:key/"
    r"(mrk-[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"  # 和 infra/lib/config.ts 一致
)
C_SLA_RANGE = (1, 1024)


def _bad_c_sla(key: Any, value: Any) -> bool:
    if not is_k8s_name(key):
        return True
    return (
        isinstance(value, bool) or not isinstance(value, int) or not C_SLA_RANGE[0] <= value <= C_SLA_RANGE[1]
    )


# inferctl 自己管理的 vLLM 参数：改了会破坏权重加载、探活、扩缩容或回退机型的显存上限
_MANAGED_VLLM_ARGS = frozenset(
    {
        "--model",
        "--config",
        "--host",
        "--port",
        "--load-format",
        "--model-loader-extra-config",
        "--served-model-name",
        "--tensor-parallel-size",
        "--max-model-len",
        "--max-num-seqs",
        "--gpu-memory-utilization",
        "--limit-mm-per-prompt",
    }
)
_PROMPT_LOGGING_ARGS = frozenset({"--enable-log-requests", "--enable-log-outputs"})
_VLLM_ARG = re.compile(r"(--[a-z][a-z0-9-]*)(=.*)?")


def _extra_args_problem(args: Any) -> Optional[str]:
    for arg in args:
        match = _VLLM_ARG.fullmatch(arg) if isinstance(arg, str) else None
        if not match:
            return f"每一项都要写成 --name 或 --name=value：{arg!r}"
        name = match.group(1)
        # argparse 接受参数名的缩写：--max-model-l 也会覆盖 --max-model-len
        if any(managed.startswith(name) for managed in _MANAGED_VLLM_ARGS):
            return f"{name} 由 inferctl 管理，不能在这里改"
        if any(logged.startswith(name) for logged in _PROMPT_LOGGING_ARGS):
            return f"{name} 会把用户的 prompt 写进日志，不允许打开"
    return None


def _validate_special(here: Path, dotted: str, value: Any) -> None:
    """有特殊格式要求的字段。"""
    if here == ("observability", "extra_log_namespaces"):
        bad = [v for v in value if not is_k8s_name(v)]  # 会拼进 Fluent Bit 的文件路径
        if bad:
            raise ConfigError(f"{dotted} 里有不合法的命名空间：{bad}")
        return
    if here == ("serving", "extra_args"):
        found = _extra_args_problem(value)
        if found:
            raise ConfigError(f"{dotted}：{found}")
        return
    if here == ("compliance", "tags"):
        bad = [k for k, v in value.items() if not isinstance(k, str) or not isinstance(v, str)]
        if bad:
            raise ConfigError(f"{dotted} 的 key 和 value 都必须是字符串：{bad}")
    elif here == ("compliance", "extra_admin_role_arns"):
        bad = [v for v in value if not isinstance(v, str) or not _IAM_ROLE_ARN.match(v)]
        if bad:
            raise ConfigError(f"{dotted} 里有不是 IAM 角色 ARN 的值：{bad}")
    elif here == ("scaling", "c_sla"):
        bad = {k: v for k, v in value.items() if _bad_c_sla(k, v)}
        if bad:
            raise ConfigError(
                f"{dotted} 的 key 是 GPU profile 名，value 是 {C_SLA_RANGE[0]}~{C_SLA_RANGE[1]} 的整数"
                f"（单副本在 SLA 内的并发）：{bad}"
            )
    elif here == ("compliance", "kms_key_arn") and value is not None:
        if not _KMS_KEY_ARN.fullmatch(value):
            raise ConfigError(
                f"{dotted} 必须是 KMS key 的 ARN（arn:aws:kms:<region>:<账号>:key/<id>），不能是别名：{value}"
            )
    elif here == ("network", "cidr"):
        try:
            network = ipaddress.ip_network(value, strict=True)
        except ValueError as exc:
            raise ConfigError(f"{dotted} 不是合法的 CIDR：{value}") from exc
        if network.version != 4 or not 16 <= network.prefixlen <= 17:
            raise ConfigError(
                f"{dotted} 必须是 /16 或 /17 的 IPv4 网段（2 个 /19 私有子网 + 2 个 /24 公有子网）"
            )


def _validate_range(here: Path, dotted: str, value: Any) -> None:
    bounds = _RANGES.get(here)
    if bounds and not (bounds[0] <= value <= bounds[1]):
        raise ConfigError(f"{dotted} 应该在 {bounds[0]}~{bounds[1]} 之间，实际是 {value}")


def _restore_on_off(values: Mapping[str, Any], path: Path = ()) -> Dict[str, Any]:
    """YAML 1.1 把不带引号的 on / off 读成 true / false：这些字段的合法值就是 on / off，换回来。"""
    result: Dict[str, Any] = {}
    for key, value in values.items():
        here = path + (key,)
        word = {True: "on", False: "off"}.get(value) if isinstance(value, bool) else None
        if isinstance(value, Mapping):
            result[key] = _restore_on_off(value, here)
        else:
            result[key] = word if word in _ENUMS.get(here, ()) else value
    return result


def load_advanced(path: Optional[str]) -> Dict[str, Any]:
    """读取 config.yaml 并和默认值合并。不传路径时直接返回默认值。"""
    if not path:
        return deep_merge(DEFAULTS, {})
    override = _restore_on_off(_read_yaml(path))
    validate(override)
    return deep_merge(DEFAULTS, override)


def _read_yaml(path: str) -> Mapping[str, Any]:
    try:
        import yaml  # CloudShell 一般自带；只有用 config.yaml 时才需要
    except ImportError as exc:
        raise ConfigError("读取 config.yaml 需要 PyYAML：pip3 install --user pyyaml") from exc
    try:
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except OSError as exc:
        raise ConfigError(f"无法读取 {path}：{exc.strerror}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} 不是合法的 YAML：{exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, Mapping):
        raise ConfigError(f"{path} 的顶层应该是一个对象")
    return data
