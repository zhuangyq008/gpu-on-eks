"""CDK 的工作目录：依赖装在哪里、装没装完、要不要编译。

- CloudShell 的 $HOME 只有 1 GB，CDK 依赖要 215~300 MB：空间不够时把 infra/ 复制到 /tmp 里运行。
  /tmp 在断线重连后可能被清空，所以每次用到 CDK 前都检查，缺了就补装
- 直接 git clone 的仓库没有编译好的 infra/dist：自动装上编译工具并编译
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import shutil
import stat
import tempfile
from typing import IO, Callable, List

NEED_MB = 500  # 依赖 300 + cdk 输出和余量
HOME_NEED_MB = 200  # ~/.inferctl 里的 kubectl、helm、chart 约 110
HOME_MIN_MB = 20  # 工具已经下载过：只剩配置和进度要写
MARKER = ".inferctl-complete"
# Node / npm 会向上级目录找这些文件：/tmp 谁都能写，共用主机上别人可以借此运行代码
_PLANTED = ("node_modules", "package.json", ".npmrc")
_locks: List[IO[str]] = []  # 持有到进程结束
_SKIP = ("node_modules", "cdk.out", "coverage")


class WorkspaceError(Exception):
    phase = "准备工作目录"


def free_mb(path: str) -> int:
    return shutil.disk_usage(path).free // 1024**2


def _lock_digest(infra_dir: str) -> str:
    with open(os.path.join(infra_dir, "package-lock.json"), "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def has_dist(infra_dir: str) -> bool:
    return os.path.isfile(os.path.join(infra_dir, "dist", "bin", "app.js"))


def has_compiler(infra_dir: str) -> bool:
    return os.path.isdir(os.path.join(infra_dir, "node_modules", "typescript"))


def deps_ready(infra_dir: str) -> bool:
    """依赖完整并且和 package-lock.json 一致。只看目录在不在不行：磁盘写满时会留下装了一半的目录。"""
    try:
        with open(os.path.join(infra_dir, "node_modules", MARKER), encoding="utf-8") as handle:
            installed = handle.read().strip()
    except OSError:
        return False
    return installed == _lock_digest(infra_dir) and (has_dist(infra_dir) or has_compiler(infra_dir))


def mark_ready(infra_dir: str) -> None:
    """npm ci 成功后调用。npm ci 会先清空 node_modules，标记也随之消失。"""
    with open(os.path.join(infra_dir, "node_modules", MARKER), "w", encoding="utf-8") as handle:
        handle.write(_lock_digest(infra_dir))


def _lock(root: str) -> None:
    """同一台机器上同时跑两个部署会互相删掉对方的文件。锁随进程结束自动释放。"""
    handle = open(os.path.join(root, ".lock"), "w", encoding="utf-8")  # noqa: SIM115 — 要一直持有
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise WorkspaceError(f"另一个 inferctl 正在使用 {root}，请等它结束") from exc
    _locks.append(handle)


def temp_root() -> str:
    """/tmp/inferctl-<uid>：只有本人能进。别人抢先建好的目录或符号链接不能用（里面的代码会带着 AWS 凭证运行）。"""
    path = os.path.join(tempfile.gettempdir(), f"inferctl-{os.getuid()}")
    with contextlib.suppress(FileExistsError):
        os.mkdir(path, 0o700)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise WorkspaceError(f"{path} 不是当前用户的目录。请用 export TMPDIR=<自己的目录> 换一个位置")
    os.chmod(path, 0o700)
    parent = os.path.dirname(path)
    planted = [name for name in _PLANTED if os.path.lexists(os.path.join(parent, name))]
    if planted:
        raise WorkspaceError(
            f"{parent} 里有 {'、'.join(planted)}，会影响 CDK 运行哪些代码。确认来源后删掉，"
            "或者用 export TMPDIR=<自己的目录> 换一个位置"
        )
    return path


def npm_cache() -> str:
    return os.path.join(temp_root(), "npm-cache")


def _relocate(infra_dir: str) -> str:
    """复制 infra/ 和 versions.json（CDK 按相对位置找它）。已经装好的依赖保留。"""
    root = temp_root()
    target = os.path.join(root, "infra")
    if os.path.isdir(target):
        for name in os.listdir(target):
            if name in ("node_modules", "cdk.context.json"):
                continue
            path = os.path.join(target, name)
            shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.unlink(path)
    shutil.copytree(infra_dir, target, ignore=shutil.ignore_patterns(*_SKIP), dirs_exist_ok=True)
    shutil.copy2(os.path.join(os.path.dirname(infra_dir), "versions.json"), root)
    return target


def choose_infra_dir(infra_dir: str, home: str, say: Callable[[str], None]) -> str:
    """返回实际运行 CDK 的目录。磁盘不够时在开始前就报错，不要装到一半才失败。"""
    if deps_ready(infra_dir):
        return infra_dir
    # 装了一半的依赖没有用，还占着空间
    shutil.rmtree(os.path.join(infra_dir, "node_modules"), ignore_errors=True)
    tools = os.path.join(home, ".inferctl", "bin")
    home_need = HOME_MIN_MB if os.path.isdir(tools) and os.listdir(tools) else HOME_NEED_MB
    if free_mb(home) < home_need:
        raise WorkspaceError(
            f"{home} 只剩 {free_mb(home)} MB，至少需要 {home_need} MB（存放 kubectl、helm 和部署配置）。\n"
            "      查看占用：du -xsh ~/* ~/.[!.]* | sort -h | tail；npm 缓存可以删：rm -rf ~/.npm"
        )
    if free_mb(infra_dir) >= NEED_MB:
        return infra_dir
    root = temp_root()
    target = os.path.join(root, "infra")
    ready = os.path.isdir(target) and deps_ready(target)
    if not ready and free_mb(root) < NEED_MB:
        raise WorkspaceError(
            f"磁盘空间不够安装 CDK：{infra_dir} 剩 {free_mb(infra_dir)} MB，{root} 剩 {free_mb(root)} MB，"
            f"需要其中一个有 {NEED_MB} MB"
        )
    _lock(root)
    say(f"{infra_dir} 所在的磁盘只剩 {free_mb(infra_dir)} MB，CDK 改在 {target} 里运行")
    return _relocate(infra_dir)
