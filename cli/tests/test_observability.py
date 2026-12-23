"""可观测性的集群内清单、安装阶段，以及旧配置升级时保持关闭。"""

from __future__ import annotations

import json

import pytest

from inferctl import observability
from inferctl.advanced import ConfigError, validate
from inferctl.installer import run_install
from inferctl.models import migrate_config
from inferctl.versions import load_versions

from .sample_config import generate
from .test_installer import FakeRunner, _ctx, _items

VERSIONS = load_versions()


def _config(**values):
    config = json.loads(generate("new"))
    merged = {**config["advanced"]["observability"], **values}
    return {**config, "advanced": {**config["advanced"], "observability": merged}}


def _find(manifests, kind, name):
    return next(m for m in manifests if m["kind"] == kind and m["metadata"]["name"] == name)


def test_every_image_is_pinned_and_no_container_is_privileged():
    for item in observability.manifests(_config(), VERSIONS):
        if item["kind"] not in ("Deployment", "DaemonSet"):
            continue
        for container in item["spec"]["template"]["spec"]["containers"]:
            assert "@sha256:" in container["image"]
            context = container["securityContext"]
            assert context["capabilities"] == {"drop": ["ALL"]} and "privileged" not in context


def test_fluent_bit_collects_only_platform_logs_by_default():
    manifests = observability.manifests(_config(), VERSIONS)
    conf = _find(manifests, "ConfigMap", "fluent-bit")["data"]["fluent-bit.conf"]
    assert "Path             /var/log/containers/*_qwen-vl_*.log\n" in conf
    assert "log_group_name      /inferctl/qwen-vl/app" in conf and "auto_create_group   Off" in conf
    assert "/var/log/containers/*_kube-system_*.log" not in conf
    spec = _find(manifests, "DaemonSet", "fluent-bit")["spec"]["template"]["spec"]
    terms = spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    assert terms["nodeSelectorTerms"][0]["matchExpressions"][0]["values"] == ["system", "gpu"]


def test_extra_namespaces_run_fluent_bit_on_every_node():
    manifests = observability.manifests(_config(extra_log_namespaces=["my-app"]), VERSIONS)
    conf = _find(manifests, "ConfigMap", "fluent-bit")["data"]["fluent-bit.conf"]
    assert "/var/log/containers/*_my-app_*.log" in conf
    assert "affinity" not in _find(manifests, "DaemonSet", "fluent-bit")["spec"]["template"]["spec"]
    with pytest.raises(ConfigError, match="不合法的命名空间"):
        validate({"observability": {"extra_log_namespaces": ["*"]}})


def test_observer_is_read_only():
    manifests = observability.manifests(_config(), VERSIONS)
    rules = [r for m in manifests if m["kind"] in ("Role", "ClusterRole") for r in m["rules"]]
    assert {v for r in rules for v in r["verbs"]} == {"get", "list"}
    assert not any("secrets" in r["resources"] or "*" in r["resources"] for r in rules)
    data = _find(manifests, "ConfigMap", "observer")["data"]
    assert set(data) == {"main.py", "clients.py", "metrics.py", "coldstart.py"}


def test_install_applies_collectors_before_the_first_cold_start(tmp_path):
    runner = FakeRunner()
    ctx, out = _ctx(tmp_path, runner, config=_config())
    run_install(ctx, resume=False)
    kinds = [
        (i["kind"], i["metadata"]["name"]) for c in runner.calls if c["input"] for i in _items(c["input"])
    ]
    assert kinds.index(("Deployment", "observer")) < kinds.index(("Deployment", "vllm-g7e-1gpu"))
    assert "没有填告警邮箱" in out.getvalue()


def test_disabled_removes_collectors(tmp_path):
    runner = FakeRunner()
    ctx, out = _ctx(tmp_path, runner, config=_config(enabled=False))
    run_install(ctx, resume=False)
    commands = runner.commands()
    assert any("delete namespace inferctl-observability --ignore-not-found" in c for c in commands)
    assert any("delete clusterrole,clusterrolebinding inferctl-observer" in c for c in commands)
    assert "没有启用 CloudWatch 可观测性" in out.getvalue()


def test_upgrade_keeps_it_off_until_the_customer_opts_in():
    old = json.loads(generate("new"))
    observability_config = {
        k: v for k, v in old["advanced"]["observability"].items() if k in ("amp", "log_retention_days")
    }
    saved = {**old, "advanced": {**old["advanced"], "observability": observability_config}}
    assert migrate_config(saved)["advanced"]["observability"]["enabled"] is False
    assert migrate_config(old)["advanced"]["observability"]["enabled"] is True
