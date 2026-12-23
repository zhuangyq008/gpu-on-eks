"""在集群内 Job 里运行：把 Hugging Face 或 ModelScope 上锁定版本（revision）的模型同步到 S3，并逐个文件校验完整性。

- 运行在 vLLM 镜像里（自带 huggingface_hub + hf_xet + boto3），不在运行时 pip install。
- 完整性：对比来源站点公布的 sha256（Hugging Face 的小文件对比 git blob sha1）。不一致直接失败。
- 加一个来源 = 在 SOURCES 里加一对函数（列文件、下载一个文件），其余流程不变。
  通过校验的 sha256 写进 S3 对象元数据和 _COMPLETE 清单（审计用，配合桶版本控制可回滚）。
- 可重复执行：S3 上元数据里的 sha256 和 HF 一致的文件跳过；全部完成后写 _COMPLETE。
- 逐个文件下载 → 校验 → 上传 → 删除本地副本，本地磁盘只需要放得下最大的一个分片。
- 凭证来自 EKS Pod Identity（boto3 默认凭证链）。

环境变量：MODEL_SOURCE（huggingface / modelscope）、MODEL_ENDPOINT、MODEL_ID、MODEL_REVISION、S3_BUCKET、S3_PREFIX（以 / 结尾）、AWS_REGION
"""

import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

# huggingface_hub 在 import 时读 HF_ENDPOINT，要先设好
if os.environ.get("MODEL_SOURCE") == "huggingface" and os.environ.get("MODEL_ENDPOINT"):
    os.environ["HF_ENDPOINT"] = os.environ["MODEL_ENDPOINT"]

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.exceptions import ClientError
from huggingface_hub import HfApi, hf_hub_download

MARKER = "_COMPLETE"
TRANSFER = TransferConfig(multipart_chunksize=64 * 1024 * 1024, max_concurrency=16)
SKIP_FILES = {".gitattributes", MARKER}  # 仓库里的同名文件不能冒充完成标记
CHUNK = 16 * 1024 * 1024
CONNECTIONS = 16
ATTEMPTS = 5
TIMEOUT = 60


class IntegrityError(Exception):
    pass


def expected_hash(sibling):
    """返回 (算法, 期望值)：LFS 文件用 sha256，普通文件用 git blob sha1。"""
    lfs = getattr(sibling, "lfs", None)
    if lfs is not None and getattr(lfs, "sha256", None):
        return "sha256", lfs.sha256
    if getattr(sibling, "blob_id", None):
        return "git-sha1", sibling.blob_id
    raise IntegrityError(f"来源站点没有提供 {sibling.rfilename} 的校验值")


def file_hashes(path):
    sha256, size = hashlib.sha256(), os.path.getsize(path)
    blob = hashlib.sha1(f"blob {size}\0".encode())
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            sha256.update(block)
            blob.update(block)
    return {"sha256": sha256.hexdigest(), "git-sha1": blob.hexdigest()}


def remote_meta(s3, bucket, key):
    try:
        head = s3.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
            return None
        raise
    return {"size": head["ContentLength"], **head.get("Metadata", {})}


# ---- 来源：Hugging Face ----
def hf_list(model, revision):
    return HfApi().model_info(model, revision=revision, files_metadata=True).siblings


def hf_download(model, sibling, revision, work):
    return hf_hub_download(model, sibling.rfilename, revision=revision, local_dir=work)


# ---- 来源：ModelScope（只用标准库，vLLM 镜像里没有它的 SDK）----
def _retry(action):
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return action()
        except OSError as exc:  # URLError、超时、连接重置都是 OSError
            permanent = isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403, 404)
            if permanent or attempt == ATTEMPTS:
                raise
            time.sleep(2**attempt)


def _get(url, headers=None):
    request = urllib.request.Request(url, headers={"User-Agent": "inferctl", **(headers or {})})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return response.status, response.read()


def ms_list(model, revision):
    query = urllib.parse.urlencode({"Revision": revision, "Recursive": "true"})
    url = f"{os.environ['MODEL_ENDPOINT']}/api/v1/models/{model}/repo/files?{query}"
    body = json.loads(_retry(lambda: _get(url))[1])
    if body.get("Code") != 200:
        raise IntegrityError(f"ModelScope 上找不到 {model}@{revision}：{body.get('Message')}")
    return [
        SimpleNamespace(
            rfilename=f["Path"],
            size=f["Size"],
            lfs=SimpleNamespace(sha256=f["Sha256"]) if f.get("Sha256") else None,
            blob_id=None,
        )
        for f in body["Data"]["Files"]
        if f["Type"] == "blob"
    ]


def ms_download(model, sibling, revision, work):
    """分块并行下载：单连接跨境只有几 MB/s。内容由调用方校验 sha256。"""
    name, size = sibling.rfilename, sibling.size
    url = f"{os.environ['MODEL_ENDPOINT']}/models/{model}/resolve/{revision}/{urllib.parse.quote(name)}"
    local = os.path.join(work, name)
    os.makedirs(os.path.dirname(local), exist_ok=True)

    def fetch(start):
        end = min(start + CHUNK, size)

        def once():
            status, data = _get(url, {"Range": f"bytes={start}-{end - 1}"})
            if status == 200:
                data = data[start:end]  # 服务端忽略了 Range（小文件）
            if len(data) != end - start:
                raise OSError(f"{name} 的分块不完整：期望 {end - start} 字节，实际 {len(data)}")
            os.pwrite(handle.fileno(), data, start)

        _retry(once)

    with open(local, "wb") as handle, ThreadPoolExecutor(CONNECTIONS) as pool:
        list(pool.map(fetch, range(0, size, CHUNK)))
    return local


SOURCES = {"huggingface": (hf_list, hf_download), "modelscope": (ms_list, ms_download)}


def check_name(name):
    """文件名来自外部站点，会拼进本地路径和 S3 key。"""
    if name.startswith("/") or "\\" in name or ".." in name.split("/"):
        raise IntegrityError(f"不合法的文件名：{name!r}")


def sync_file(s3, bucket, prefix, model, revision, sibling, work, download=hf_download):
    name = sibling.rfilename
    algorithm, expected = expected_hash(sibling)
    remote = remote_meta(s3, bucket, prefix + name)
    if remote and remote.get("expected-hash") == expected and remote.get("size") == sibling.size:
        print(f"  跳过（已校验）{name}", flush=True)
        return remote["sha256"], 0
    t0 = time.time()
    local = download(model, sibling, revision, work)
    hashes = file_hashes(local)
    if hashes[algorithm] != expected:
        raise IntegrityError(f"{name} 校验失败：{algorithm} 期望 {expected}，实际 {hashes[algorithm]}")
    t1 = time.time()
    metadata = {"sha256": hashes["sha256"], "expected-hash": expected, "hash-algorithm": algorithm}
    s3.upload_file(local, bucket, prefix + name, ExtraArgs={"Metadata": metadata}, Config=TRANSFER)
    os.remove(local)
    print(
        f"  {name}：{sibling.size / 1e9:.2f} GB，下载+校验 {t1 - t0:.0f}s，上传 {time.time() - t1:.0f}s",
        flush=True,
    )
    return hashes["sha256"], sibling.size


def main():
    model, revision = os.environ["MODEL_ID"], os.environ["MODEL_REVISION"]
    bucket, prefix = os.environ["S3_BUCKET"], os.environ["S3_PREFIX"]
    s3 = boto3.client("s3", region_name=os.environ.get("AWS_REGION"))
    if remote_meta(s3, bucket, prefix + MARKER) is not None:
        print(f"s3://{bucket}/{prefix} 已经完整同步并校验过，跳过", flush=True)
        return 0
    list_files, download = SOURCES[os.environ.get("MODEL_SOURCE", "huggingface")]
    siblings = [s for s in list_files(model, revision) if s.rfilename not in SKIP_FILES]
    for sibling in siblings:
        check_name(sibling.rfilename)
    total = sum(s.size or 0 for s in siblings)
    print(f"{model}@{revision[:12]}：{len(siblings)} 个文件，共 {total / 1e9:.1f} GB", flush=True)
    work = tempfile.mkdtemp(prefix="model-sync-")
    started, copied, manifest = time.time(), 0, {}
    try:
        for sibling in siblings:
            sha256, size = sync_file(s3, bucket, prefix, model, revision, sibling, work, download)
            manifest[sibling.rfilename] = {"size": sibling.size, "sha256": sha256}
            copied += size
    finally:
        shutil.rmtree(work, ignore_errors=True)
    body = {"model": model, "revision": revision, "files": manifest, "syncedAt": int(time.time())}
    s3.put_object(Bucket=bucket, Key=prefix + MARKER, Body=json.dumps(body, indent=1).encode())
    elapsed = time.time() - started
    rate = copied / 1e6 / max(elapsed, 1)
    print(
        f"完成：本次复制 {copied / 1e9:.1f} GB，用时 {elapsed:.0f}s（{rate:.0f} MB/s），全部文件校验通过",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except IntegrityError as exc:
        print(f"完整性校验失败：{exc}", flush=True)
        sys.exit(2)
