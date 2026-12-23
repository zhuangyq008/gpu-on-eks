"""--set 键=值：改保存的部署配置，不用手工编辑 JSON。

键和配置文件里的一致：advanced 下的项直接写（例如 capacity.gpu_spot），另外支持 gpu.minReplicas 等几个常用项。
只负责解析和生成新配置；取值范围由原来的校验（advanced.validate 等）把关。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Mapping, NamedTuple, Sequence, Tuple

from .advanced import DEFAULTS, ConfigError

Path = Tuple[str, ...]

# advanced 以外允许改的：键 → 类型
_TOP_LEVEL: Mapping[Path, type] = {
    ("gpu", "minReplicas"): int,
    ("gpu", "maxReplicas"): int,
    ("features", "alertEmail"): str,
    ("addons", "ingress", "enabled"): bool,
}
# 部署后改了会重建集群或 VPC，或者改了也不起作用
_FIXED: Mapping[str, str] = {
    "network.cidr": "改网段会重建整个 VPC 和集群",
    "network.interface_endpoints": "终端节点在首次部署时已经定下来",
    "compliance.kms_key_arn": "已有的集群和存储不能直接换加密密钥",
    "cdk.bootstrap_qualifier": "首次部署时已经定下来",
}
_NOT_IMPLEMENTED = (
    "serving.max_image_pixels",
    "scaling.kv_cache_threshold",
    "scaling.schedule",
    "capacity.extra_fallback_types",
    "observability.amp",
    "image.source_registry",
    "image.credentials_secret_arn",
)
# 子键由客户自己定的：scaling.c_sla.<profile>、compliance.tags.<键>
_OPEN_MAPS: Mapping[Path, type] = {("scaling", "c_sla"): int, ("compliance", "tags"): str}
_FRACTIONS = ("observability.e2e_p95_seconds",)  # 默认值是整数，但小数也合法
# 键前缀 → 改之前要告诉客户的后果
_CONSEQUENCES: Sequence[Tuple[Tuple[str, ...], str]] = (
    (
        ("serving.", "model.", "network.az_affinity"),
        "会滚动重启 vLLM：只有 1 个副本时服务会中断，直到新副本就绪",
    ),
    (("compliance.tags.",), "节点标签变了，Karpenter 会替换全部通用和 GPU 节点，上面的应用会重新调度"),
    (("general_nodes.",), "不再符合要求的通用节点会被替换，上面的应用会重新调度"),
    (("compliance.extra_admin_role_arns",), "列表里的角色会得到整个集群的管理员权限，请逐个核对"),
)


class Change(NamedTuple):
    key: str
    old: Any
    new: Any


def _is_shorter_retention(change: Change) -> bool:
    return change.key.startswith("observability.log_retention_days.") and change.new < (change.old or 0)


def consequences(changes: Sequence[Change], account: str) -> Tuple[List[str], bool]:
    """(要提示的后果, 是否危险)。危险的改动默认不确认。"""
    notes = [
        text for prefixes, text in _CONSEQUENCES if any(change.key.startswith(prefixes) for change in changes)
    ]
    danger = []
    for change in changes:
        if _is_shorter_retention(change):
            danger.append(f"{change.key}：{change.new} 天以前的日志会被永久删除，改回来也找不回")
        if change.key == "network.eks_endpoint" and change.new == "private":
            danger.append("公网端点会关闭：CloudShell 连不上集群，后面的阶段会失败。要在 VPC 内运行 inferctl")
        if change.key == "addons.ingress.enabled" and change.new is False:
            danger.append(
                "会删除负载均衡控制器的权限和 WAF：请先按 docs/04 §5.8 删掉 Ingress 和 NLB，否则它们会遗留并继续计费"
            )
        if change.key == "capacity.gpu_spot" and change.old in ("fallback", "prefer"):
            notes.append("正在 Spot 上的 GPU 副本可能会被替换")
        if change.key == "compliance.extra_admin_role_arns":
            foreign = [arn for arn in change.new if f":{account}:" not in arn]
            danger += [f"{arn} 不是本账号的角色，它会成为集群管理员" for arn in foreign]
    return danger + notes, bool(danger)


def _lookup(tree: Any, path: Path) -> Any:
    for part in path:
        tree = tree.get(part) if isinstance(tree, Mapping) else None
    return tree


def _replace(tree: Mapping[str, Any], path: Path, value: Any) -> Dict[str, Any]:
    """返回新的 dict，不修改输入。"""
    head, rest = path[0], path[1:]
    return {**tree, head: _replace(tree.get(head) or {}, rest, value) if rest else value}


def _locate(key: str) -> Tuple[Path, Any]:
    """(在完整配置里的路径, 期望的类型；None 表示可以为空的字符串)。"""
    path = tuple(key.split("."))
    if path in _TOP_LEVEL:
        return path, _TOP_LEVEL[path]
    if key in _FIXED:
        raise ConfigError(f"{key} 部署后不能改：{_FIXED[key]}")
    if key in _NOT_IMPLEMENTED:
        raise ConfigError(f"{key} 还没有实现，改了也不生效")
    if path[:-1] in _OPEN_MAPS and path[-1]:
        return ("advanced", *path), _OPEN_MAPS[path[:-1]]
    default: Any = DEFAULTS
    for part in path:
        if not isinstance(default, Mapping) or part not in default:
            raise ConfigError(f"没有 {key} 这个配置项，可以改的见 docs/04 §4.8")
        default = default[part]
    if isinstance(default, Mapping):
        raise ConfigError(f"{key} 下面还有子项，请写完整，例如 {key}.{next(iter(default), '<名字>')}")
    kind = float if key in _FRACTIONS else type(default)
    return ("advanced", *path), None if default is None else kind


def _parse(key: str, raw: str, kind: Any) -> Any:
    if key == "features.alertEmail" or kind is None:
        return None if raw in ("", "null") else raw
    if kind is str:
        return raw
    if kind is list:
        if raw.startswith("["):
            try:
                return json.loads(raw)
            except ValueError as exc:
                raise ConfigError(f"{key} 不是合法的 JSON 列表：{raw}") from exc
        return [item.strip() for item in raw.split(",") if item.strip()]
    if kind is bool:
        if raw not in ("true", "false"):
            raise ConfigError(f"{key} 只能是 true 或 false，实际是 {raw}")
        return raw == "true"
    try:
        number = float(raw)
        whole = int(raw) if number == int(number) and "." not in raw else None
    except (ValueError, OverflowError) as exc:
        raise ConfigError(f"{key} 要填数字，实际是 {raw}") from exc
    if kind is int and whole is None:
        raise ConfigError(f"{key} 要填整数，实际是 {raw}")
    return number if whole is None else whole


def apply_settings(
    config: Mapping[str, Any], assignments: Sequence[str]
) -> Tuple[Dict[str, Any], List[Change]]:
    """返回 (新配置, 真正有变化的项)。同一个键写两次按错误处理，避免不知道以哪个为准。"""
    result, changes, seen = dict(config), [], set()
    for item in assignments:
        key, separator, raw = item.partition("=")
        key = key.strip()
        if not separator or not key:
            raise ConfigError(f"--set 的格式是 键=值，实际是 {item!r}")
        if key in seen:
            raise ConfigError(f"--set {key} 写了两次")
        seen.add(key)
        path, kind = _locate(key)
        new, old = _parse(key, raw.strip(), kind), _lookup(result, path)
        if new != old or type(new) is not type(old):
            result = _replace(result, path, new)
            changes.append(Change(key, old, new))
    return result, changes


def show(value: Any) -> str:
    return "（空）" if value in (None, "", [], {}) else json.dumps(value, ensure_ascii=False).strip('"')
