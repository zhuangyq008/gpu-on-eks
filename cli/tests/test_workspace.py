"""CDK 工作目录：磁盘不够时换到 /tmp、装了一半能识别、版本标识。"""

from __future__ import annotations

import os
import stat

import pytest

from inferctl import build_info, workspace


@pytest.fixture
def layout(tmp_path, monkeypatch):
    repo, home, temp = tmp_path / "repo", tmp_path / "home", tmp_path / "tmp"
    infra = repo / "infra"
    for directory in (infra / "lib", infra / "node_modules" / "half", home, temp):
        directory.mkdir(parents=True)
    (infra / "package-lock.json").write_text("lock-1")
    (infra / "lib" / "a.ts").write_text("a")
    (repo / "versions.json").write_text("{}")
    monkeypatch.setattr(workspace.tempfile, "gettempdir", lambda: str(temp))
    free = {"home": 900, "tmp": 5000}
    monkeypatch.setattr(workspace, "_locks", [])
    monkeypatch.setattr(workspace, "free_mb", lambda p: free["tmp" if str(temp) in str(p) else "home"])
    return infra, home, temp, free


def _choose(layout, said=None):
    return workspace.choose_infra_dir(
        str(layout[0]), str(layout[1]), (said if said is not None else []).append
    )


def _install(infra, compiler=False):
    os.makedirs(os.path.join(infra, "node_modules", "typescript" if compiler else "x"), exist_ok=True)
    workspace.mark_ready(str(infra))


def test_enough_space_stays_in_place_and_drops_half_installed_deps(layout):
    assert _choose(layout) == str(layout[0])
    assert not (layout[0] / "node_modules").exists()


def test_full_home_moves_to_a_private_temp_dir(layout):
    infra, _, temp, free = layout
    free["home"] = 300
    said = []
    target = _choose(layout, said)
    assert target.startswith(str(temp)) and "CDK 改在" in said[0]
    assert os.path.isfile(os.path.join(target, "lib", "a.ts"))
    assert os.path.isfile(os.path.join(os.path.dirname(target), "versions.json"))
    assert stat.S_IMODE(os.stat(os.path.dirname(target)).st_mode) == 0o700
    with pytest.raises(workspace.WorkspaceError, match="另一个 inferctl"):
        _choose(layout)
    workspace._locks.pop().close()  # 进程结束
    # 再次运行：依赖保留，源码更新，已经删掉的文件不残留
    _install(target, compiler=True)
    (infra / "lib" / "a.ts").unlink()
    (infra / "lib" / "b.ts").write_text("b")
    assert _choose(layout) == target and workspace.deps_ready(target)
    assert sorted(os.listdir(os.path.join(target, "lib"))) == ["b.ts"]


def test_ready_needs_matching_lock_and_a_way_to_get_dist(layout):
    infra = layout[0]
    _install(infra)
    assert not workspace.deps_ready(str(infra))  # 没有 dist，也没有编译工具
    _install(infra, compiler=True)
    assert workspace.deps_ready(str(infra))
    (infra / "package-lock.json").write_text("lock-2")
    assert not workspace.deps_ready(str(infra))


def test_no_space_anywhere_fails_before_installing(layout):
    layout[3].update(home=300, tmp=100)
    with pytest.raises(workspace.WorkspaceError, match="磁盘空间不够"):
        _choose(layout)
    layout[3].update(home=50)
    with pytest.raises(workspace.WorkspaceError, match="只剩 50 MB，至少需要 200 MB"):
        _choose(layout)
    tools = layout[1] / ".inferctl" / "bin"
    tools.mkdir(parents=True)
    (tools / "kubectl").write_text("")
    layout[3].update(tmp=5000)
    assert _choose(layout)  # 工具已经下载过，剩 50 MB 也够


def test_foreign_temp_dir_is_refused(layout, tmp_path):
    (tmp_path / "evil").mkdir()
    os.symlink(tmp_path / "evil", layout[2] / f"inferctl-{os.getuid()}")
    with pytest.raises(workspace.WorkspaceError, match="不是当前用户的目录"):
        workspace.temp_root()


@pytest.mark.parametrize("name", ["node_modules", "package.json", ".npmrc"])
def test_files_planted_next_to_the_temp_dir_are_refused(layout, name):
    (layout[2] / name).mkdir()
    with pytest.raises(workspace.WorkspaceError, match="会影响 CDK 运行哪些代码"):
        workspace.temp_root()


def test_version_shows_the_commit(tmp_path, monkeypatch):
    stamp = tmp_path / "_commit.txt"
    monkeypatch.setattr(build_info, "COMMIT_FILE", str(stamp))
    stamp.write_text("abc1234\n")
    assert build_info.describe() == "0.1.0（abc1234）"
    stamp.write_text("$Format:%h$\n")
    answers = {"rev-parse --show-toplevel": build_info.REPO_ROOT, "rev-parse --short HEAD": "def5678"}
    monkeypatch.setattr(build_info, "_git", lambda *a: answers.get(" ".join(a), ""))
    assert "def5678" in build_info.describe()
    answers["rev-parse --show-toplevel"] = "/somewhere/else"
    assert "提交号未知" in build_info.describe()
