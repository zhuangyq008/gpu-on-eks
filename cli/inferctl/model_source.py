"""模型来源：决定「用哪个模型、权重从哪里来」。

解耦点是客户自己的 S3 模型桶：来源只影响 model-sync 阶段怎么把权重放进桶里，
vLLM 永远只从 S3 读，推理、扩缩容、IAM 都不随来源变化。

- huggingface：集群内 Job 下载（可以配镜像站；私有 / 需要授权的模型用 K8s Secret 里的 token）
- modelscope：集群内 Job 下载（默认国际站，也可以配国内站）
- s3：从客户自己的 S3 路径做服务端复制（微调权重、内网审批过的权重），用部署者自己的凭证，不经过本机
- upload：客户自己直接上传到模型桶（不用存两份）；桶建好后 inferctl 会给出上传命令，传完再继续

客户的选择保存在部署配置的 advanced.model；没填的字段用 versions.json 里锁定的默认模型。
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, Mapping, Optional, Tuple

HUGGINGFACE, MODELSCOPE, S3, UPLOAD = "huggingface", "modelscope", "s3", "upload"
SOURCES = (HUGGINGFACE, MODELSCOPE, S3, UPLOAD)
LABELS = {
    HUGGINGFACE: "Hugging Face",
    MODELSCOPE: "ModelScope（魔搭）",
    S3: "客户自己的 S3",
    UPLOAD: "客户自己上传",
}
DEFAULT_ENDPOINTS = {HUGGINGFACE: "https://huggingface.co", MODELSCOPE: "https://modelscope.ai"}

_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,94}[A-Za-z0-9])?"
_REPO_ID = re.compile(rf"{_NAME}/{_NAME}")
_S3_ID = re.compile(rf"(?:{_NAME}/)?{_NAME}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
# S3 路径只取 revision 的前 12 位：版本号更长的话，两个版本可能落到同一个目录
_S3_REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,11}")
_ENDPOINT = re.compile(r"https://[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::\d{1,5})?(?:/[A-Za-z0-9._~-]+)*")
_S3_URI = re.compile(r"s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/([A-Za-z0-9!_.*'()=/-]+)")


def split_s3_uri(uri: str) -> Tuple[str, str]:
    """(桶, 以 / 结尾的前缀)。"""
    match = _S3_URI.fullmatch(uri)
    if not match or not match.group(2).strip("/"):
        raise ValueError(f"不是合法的 S3 路径：{uri}（格式：s3://<桶>/<目录>/）")
    return match.group(1), match.group(2).strip("/") + "/"


def s3_uri_problem(uri: str) -> Optional[str]:
    try:
        split_s3_uri(uri)
    except ValueError as exc:
        return str(exc)
    return None


def problem(model: Mapping[str, Any]) -> Optional[str]:
    """检查 advanced.model 各字段的组合；没有问题返回 None。"""
    source, model_id, revision = model["source"], model.get("id"), model.get("revision")
    if source not in SOURCES:
        return f"advanced.model.source 只能是 {'、'.join(SOURCES)}，实际是 {source}"
    if source == S3:
        return _s3_problem(model)
    if source == UPLOAD:
        return _upload_problem(model)
    if model.get("s3_uri"):
        return "advanced.model.s3_uri 只在 source 是 s3 时使用"
    if bool(model_id) != bool(revision):
        return "advanced.model 的 id 和 revision 要一起填（都不填就用默认模型）"
    if model_id and not _REPO_ID.fullmatch(model_id):
        return f"advanced.model.id 的格式应该是 <组织>/<模型>，实际是 {model_id}"
    if revision and not _COMMIT.fullmatch(revision):
        # 分支名会变，而 S3 目录按 revision 区分：写 main 的话以后不会再更新，也没法复现
        return f"advanced.model.revision 要写 40 位的 commit，不能写分支名或 tag：{revision}"
    if model.get("endpoint") and not _ENDPOINT.fullmatch(model["endpoint"]):
        return f"advanced.model.endpoint 要是 https 地址，结尾不带 /：{model['endpoint']}"
    return None


def _s3_problem(model: Mapping[str, Any]) -> Optional[str]:
    if not model.get("s3_uri"):
        return "advanced.model.source 是 s3 时，要填 s3_uri（例如 s3://my-bucket/my-model/v1/）"
    if model.get("endpoint"):
        return "advanced.model.endpoint 在 source 是 s3 时不使用"
    found = _own_name_problem(model) or s3_uri_problem(model["s3_uri"])
    if found:
        return found
    if not model.get("id") and not _S3_ID.fullmatch(_last_segment(model["s3_uri"])):
        return "从 s3_uri 的最后一级目录推不出模型名，请填 advanced.model.id"
    return None


def _upload_problem(model: Mapping[str, Any]) -> Optional[str]:
    if not model.get("id") or not model.get("revision"):
        return "advanced.model.source 是 upload 时，要填 id（模型名）和 revision（自己定的版本号，例如 v1）"
    if model.get("endpoint") or model.get("s3_uri"):
        return "advanced.model 的 endpoint 和 s3_uri 在 source 是 upload 时不使用"
    return _own_name_problem(model)


def _own_name_problem(model: Mapping[str, Any]) -> Optional[str]:
    """客户自己的权重：名字和版本号由客户定，会拼进 S3 目录。"""
    if model.get("id") and name_problem(model["id"]):
        return f"advanced.model.id：{name_problem(model['id'])}"
    if model.get("revision") and revision_problem(model["revision"]):
        return f"advanced.model.revision：{revision_problem(model['revision'])}"
    return None


def name_problem(value: str) -> Optional[str]:
    return None if _S3_ID.fullmatch(value) else f"模型名只能用字母、数字和 . _ -，实际是 {value!r}"


def revision_problem(value: str) -> Optional[str]:
    if _S3_REVISION.fullmatch(value):
        return None
    return f"版本号最长 12 个字符，只能用字母、数字和 . _ -，实际是 {value!r}"


def _last_segment(uri: str) -> str:
    return split_s3_uri(uri)[1].rstrip("/").rsplit("/", 1)[-1]


def resolve(model: Mapping[str, Any], locked: Mapping[str, Any]) -> Dict[str, Any]:
    """advanced.model + versions.json 的默认模型 → 实际使用的模型。配置不合法时抛 ValueError。"""
    found = problem(model)
    if found:
        raise ValueError(found)
    source = model["source"]
    if source == S3:
        uri = "s3://{}/{}".format(*split_s3_uri(model["s3_uri"]))
        revision = model.get("revision") or hashlib.sha256(uri.encode()).hexdigest()[:12]
        return {
            "source": S3,
            "id": model.get("id") or _last_segment(uri),
            "revision": revision,
            "s3_uri": uri,
            "endpoint": None,
        }
    if source == UPLOAD:
        own = {"id": model["id"], "revision": model["revision"]}
        return {"source": UPLOAD, "s3_uri": None, "endpoint": None, **own}
    endpoint = model.get("endpoint") or DEFAULT_ENDPOINTS[source]
    if model.get("id"):
        chosen = {"id": model["id"], "revision": model["revision"]}
    else:
        chosen = {"id": locked["id"], "revision": _default_revision(source, endpoint, locked)}
    return {"source": source, "endpoint": endpoint, "s3_uri": None, **chosen}


def _default_revision(source: str, endpoint: str, locked: Mapping[str, Any]) -> str:
    """同一个模型在不同站点的 commit 不一样，versions.json 里分别锁定。"""
    if source == HUGGINGFACE:
        return locked["revision"]  # 镜像站和官方站的 commit 一致
    revision = (locked.get("modelscope") or {}).get(endpoint)
    if not revision:
        raise ValueError(
            f"默认模型没有锁定 {endpoint} 上的版本，请在 advanced.model 里同时填写 id 和 revision"
        )
    return revision


def with_model(versions: Mapping[str, Any], config: Mapping[str, Any]) -> Dict[str, Any]:
    """返回新的 versions，model 换成实际使用的模型。下游只认 versions["model"]，不关心来源。"""
    chosen = (config.get("advanced") or {}).get("model") or {"source": HUGGINGFACE}
    return {**versions, "model": resolve(chosen, versions["model"])}


def describe(model: Mapping[str, Any]) -> str:
    """给确认页用。"""
    where = model["s3_uri"] or model["endpoint"] or "部署时给出上传命令"
    return f"{model['id']} @ {model['revision'][:12]}，来源 {LABELS[model['source']]}（{where}）"
