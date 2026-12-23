"""版本标识：版本号 + 提交号，用来确认客户手里是哪一版。

交付包由 git archive 打出，_commit.txt 里的占位符会被换成提交号（.gitattributes 的 export-subst）；
git clone 下来的直接问 git。
"""

from __future__ import annotations

import os
import subprocess
from typing import List

from . import __version__
from .paths import REPO_ROOT

COMMIT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_commit.txt")


def _git(*args: str) -> str:
    command: List[str] = ["git", "-C", REPO_ROOT, *args]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip()


def describe() -> str:
    try:
        with open(COMMIT_FILE, encoding="utf-8") as handle:
            commit = handle.read().strip()
    except OSError:
        commit = ""
    if not commit or commit.startswith("$Format"):
        # 交付包被解压到别的 git 仓库里时，不要误报那个仓库的提交号
        top = _git("rev-parse", "--show-toplevel")
        inside = bool(top) and os.path.realpath(top) == os.path.realpath(REPO_ROOT)
        commit = _git("rev-parse", "--short", "HEAD") if inside else ""
        if commit and _git("status", "--porcelain", "--untracked-files=no"):
            commit += "，有未提交的修改"
    return f"{__version__}（{commit or '提交号未知'}）"
