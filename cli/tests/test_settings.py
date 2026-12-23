"""inferctl deploy --update --set 键=值。"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from inferctl.advanced import ConfigError
from inferctl.catalog import GPU_QUOTA_CODE
from inferctl.cli import EXIT_ABORTED, EXIT_CONFIG_ERROR, EXIT_OK, main
from inferctl.models import migrate_config
from inferctl.settings import apply_settings, consequences

from .conftest import RecordingInstall, make_console
from .sample_config import generate

CONFIG = migrate_config(json.loads(generate("new")))


@pytest.mark.parametrize(
    "item, path, expected",
    [
        ("gpu.maxReplicas=4", ("gpu", "maxReplicas"), 4),
        ("features.alertEmail=ops@example.com", ("features", "alertEmail"), "ops@example.com"),
        ("addons.ingress.enabled=false", ("addons", "ingress", "enabled"), False),
        ("capacity.gpu_spot=fallback", ("advanced", "capacity", "gpu_spot"), "fallback"),
        ("network.az_affinity=prefer-gpu-az", ("advanced", "network", "az_affinity"), "prefer-gpu-az"),
        ("observability.e2e_p95_seconds=2.5", ("advanced", "observability", "e2e_p95_seconds"), 2.5),
        ("scaling.target_utilization=1", ("advanced", "scaling", "target_utilization"), 1),
        ("scaling.c_sla.g7e-1gpu=40", ("advanced", "scaling", "c_sla", "g7e-1gpu"), 40),
        ("compliance.tags.team=a=b", ("advanced", "compliance", "tags", "team"), "a=b"),
        (
            "observability.extra_log_namespaces=a, b",
            ("advanced", "observability", "extra_log_namespaces"),
            ["a", "b"],
        ),
        ('serving.extra_args=["--x=1,2"]', ("advanced", "serving", "extra_args"), ["--x=1,2"]),
        ("model.s3_uri=s3://my-bkt/m/", ("advanced", "model", "s3_uri"), "s3://my-bkt/m/"),
    ],
)
def test_values_are_typed_and_input_is_not_mutated(item, path, expected):
    before = json.dumps(CONFIG)
    value, (change,) = apply_settings(CONFIG, [item])
    for part in path:
        value = value[part]
    assert value == expected and type(value) is type(expected) and change.new == expected
    assert json.dumps(CONFIG) == before


@pytest.mark.parametrize(
    "items, message",
    [
        (["gpu.maxReplicas"], "格式是 键=值"),
        (["gpu.maxReplicas=2.5"], "整数"),
        (["gpu.maxReplicas=1e999"], "数字"),
        (["gpu.maxReplicas=2", "gpu.maxReplicas=3"], "写了两次"),
        (["observability.enabled=yes"], "true 或 false"),
        (["serving.extra_args=[oops"], "JSON 列表"),
        (["network.cidr=10.0.0.0/16"], "会重建整个 VPC"),
        (["compliance.kms_key_arn=x"], "部署后不能改"),
        (["scaling.schedule=x"], "还没有实现"),
        (["account=1"], "没有 account 这个配置项"),
        (["serving.namespace=x"], "没有 serving.namespace"),
        (["scaling.c_sla=1"], "请写完整"),
    ],
)
def test_bad_settings_are_rejected(items, message):
    with pytest.raises(ConfigError, match=message):
        apply_settings(CONFIG, items)


def test_null_clears_and_unchanged_values_are_skipped():
    config, _ = apply_settings(CONFIG, ["features.alertEmail=a@b.co"])
    cleared, (change,) = apply_settings(config, ["features.alertEmail=null"])
    assert cleared["features"]["alertEmail"] is None and change.old == "a@b.co"
    assert apply_settings(CONFIG, ["capacity.gpu_spot=off"])[1] == []
    emptied, _ = apply_settings(config, ["features.alertEmail="])
    assert emptied["features"]["alertEmail"] is None  # CDK 不接受空字符串


@pytest.mark.parametrize(
    "item, text, dangerous",
    [
        ("serving.max_num_seqs=8", "滚动重启 vLLM", False),
        ("compliance.tags.team=x", "替换全部通用和 GPU 节点", False),
        ("general_nodes.arch=amd64,arm64", "通用节点会被替换", False),
        ("observability.log_retention_days.access=1", "永久删除", True),
        ("network.eks_endpoint=private", "CloudShell 连不上", True),
        ("addons.ingress.enabled=false", "§5.8", True),
        ("compliance.extra_admin_role_arns=arn:aws:iam::999999999999:role/x", "不是本账号", True),
        ("compliance.extra_admin_role_arns=arn:aws:iam::123456789012:role/x", "管理员权限", False),
    ],
)
def test_consequences_are_spelled_out(item, text, dangerous):
    notes, danger = consequences(apply_settings(CONFIG, [item])[1], "123456789012")
    assert any(text in note for note in notes) and danger is dangerous


def test_harmless_changes_have_no_warnings():
    items = ["capacity.gpu_spot=prefer", "observability.log_retention_days.access=90", "gpu.maxReplicas=3"]
    assert consequences(apply_settings(CONFIG, items)[1], "123456789012") == ([], False)
    spot, _ = apply_settings(CONFIG, ["capacity.gpu_spot=prefer"])
    notes, _ = consequences(apply_settings(spot, ["capacity.gpu_spot=off"])[1], "123456789012")
    assert "可能会被替换" in notes[0]


@pytest.fixture
def deployed(gw, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["deploy", "--yes"], lambda r: gw, make_console(assume_defaults=True)[0]) == EXIT_OK
    return tmp_path / ".inferctl" / "qwen-vl" / "config.json"


def _update(gw, answers, *settings, flags=()):
    install = RecordingInstall()
    con, out = make_console(answers)
    argv = ["deploy", "--update", *flags, *(a for s in settings for a in ("--set", s))]
    return main(argv, lambda r: gw, con, install), out.getvalue(), install.requests


def test_update_shows_the_change_saves_a_backup_and_deploys(gw, deployed):
    before = json.loads(deployed.read_text())
    code, out, requests = _update(gw, ["y"], "gpu.minReplicas=1", "gpu.maxReplicas=3")
    assert code == EXIT_OK and "gpu.maxReplicas：8 → 3" in out
    assert requests[0].config["gpu"]["maxReplicas"] == 3
    assert json.loads(deployed.read_text())["gpu"]["minReplicas"] == 1
    assert json.loads((deployed.parent / "config.json.bak").read_text()) == before


@pytest.mark.parametrize(
    "answers, setting, code",
    [
        (["n"], "gpu.maxReplicas=3", EXIT_ABORTED),
        ([""], "observability.log_retention_days.access=1", EXIT_ABORTED),  # 危险的改动：直接回车 = 不改
        ([], "serving.max_model_len=-1", EXIT_CONFIG_ERROR),
        ([], "gpu.maxReplicas=1", EXIT_CONFIG_ERROR),  # 小于 minReplicas
        ([], "capacity.gpu_spot=always", EXIT_CONFIG_ERROR),
        ([], "features.alertEmail=nope", EXIT_CONFIG_ERROR),
        ([], "scaling.c_sla.g7e=40", EXIT_CONFIG_ERROR),  # 不是这个部署的机型
        ([], "model.source=s3", EXIT_CONFIG_ERROR),  # 缺 s3_uri
    ],
)
def test_cancelled_or_invalid_changes_leave_the_file_alone(gw, deployed, answers, setting, code):
    before = deployed.read_text()
    result, _, requests = _update(gw, answers, setting)
    assert (result, requests, deployed.read_text()) == (code, [], before)


def test_warnings_and_approve(gw, deployed):
    small = replace(gw, quotas={**gw.quotas, GPU_QUOTA_CODE: 64.0})
    code, out, _ = _update(small, [], "gpu.maxReplicas=6", "serving.max_num_seqs=8", flags=["--approve"])
    assert code == EXIT_OK and "滚动重启 vLLM" in out
    assert "g6.12xlarge 跑满 6 个副本需要 144 vCPU" in out and "g7e.2xlarge 跑满" not in out


def test_yes_alone_and_plan_do_not_apply_changes(gw, deployed):
    before, install = deployed.read_text(), RecordingInstall()
    con, out = make_console(assume_defaults=True)
    argv = ["deploy", "--update", "--yes", "--set", "gpu.maxReplicas=3"]
    assert main(argv, lambda r: gw, con, install) == EXIT_ABORTED and "--approve" in out.getvalue()
    con, out = make_console()
    assert main(["deploy", "--update", "--plan"], lambda r: gw, con, install) == EXIT_CONFIG_ERROR
    assert install.requests == [] and deployed.read_text() == before


def test_set_needs_update(gw, deployed):
    con, out = make_console()
    assert main(["deploy", "--resume", "--set", "gpu.maxReplicas=3"], lambda r: gw, con) == EXIT_CONFIG_ERROR
    assert "--set 要和 --update 一起用" in out.getvalue()
