"""GPU 用不用 Spot（advanced.capacity.gpu_spot）。"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from inferctl.advanced import ConfigError, deep_merge, load_advanced, validate
from inferctl.catalog import GPU_SPOT_QUOTA_CODE
from inferctl.installer import InstallError, run_install
from inferctl.manifests import render
from inferctl.models import migrate_config
from inferctl.preflight import run_preflight
from inferctl.runner import CommandError

from .sample_config import generate
from .test_installer import EKS_OUTPUTS, FakeRunner, _ctx


def _config(spot):
    config = json.loads(generate("new"))
    return {**config, "advanced": deep_merge(config["advanced"], {"capacity": {"gpu_spot": spot}})}


def _pools(spot):
    items = render(_config(spot), EKS_OUTPUTS, "v1.68.1")
    return {m["metadata"]["name"]: m["spec"] for m in items if m["metadata"]["name"].startswith("gpu-")}


def _types(pool):
    requirements = pool["template"]["spec"]["requirements"]
    return next(r["values"] for r in requirements if r["key"] == "karpenter.sh/capacity-type")


def test_off_by_default_and_for_saved_configs():
    config = json.loads(generate("new"))
    assert config["advanced"]["capacity"]["gpu_spot"] == "off"
    old = {**config, "advanced": {**config["advanced"], "capacity": {"extra_fallback_types": []}}}
    assert migrate_config(old)["advanced"]["capacity"]["gpu_spot"] == "off"
    assert set(_pools("off")) == {"gpu-g7e-1gpu", "gpu-g6-tp2"}
    assert all(_types(p) == ["reserved", "on-demand"] for p in _pools("off").values())
    with pytest.raises(ConfigError, match="gpu_spot"):
        validate({"capacity": {"gpu_spot": "yes"}})


def test_fallback_tries_on_demand_first_with_the_same_gpu():
    pools = _pools("fallback")
    for name in ("gpu-g7e-1gpu", "gpu-g6-tp2"):
        main, spot = pools[name], pools[f"{name}-spot"]
        assert main == _pools("off")[name]  # 正在运行的按需节点不受影响
        assert _types(spot) == ["spot"] and 1 <= spot["weight"] < main["weight"] <= 100
        assert spot["template"]["metadata"] == main["template"]["metadata"]


def test_prefer_allows_spot_in_the_main_pool():
    pools = _pools("prefer")
    assert set(pools) == {"gpu-g7e-1gpu", "gpu-g6-tp2"}
    assert _types(pools["gpu-g7e-1gpu"]) == ["reserved", "on-demand", "spot"]


class NoSpotRole(FakeRunner):
    def run(self, args, **kwargs):
        result = super().run(args, **kwargs)
        if "get-role" in args:
            raise CommandError(args, 254, "An error occurred (NoSuchEntity)")
        return result


def test_install_creates_the_service_linked_role_only_when_needed(tmp_path):
    runner = NoSpotRole()
    ctx, out = _ctx(tmp_path, runner, config=_config("fallback"))
    run_install(ctx, resume=False)
    commands = runner.commands()
    assert any("create-service-linked-role --aws-service-name spot.amazonaws.com" in c for c in commands)
    assert not any("delete nodepool" in c and "-spot" in c for c in commands)
    assert "随时可能被收回" in out.getvalue()


def test_turning_it_off_removes_spot_pools_and_overrides_manual_edits(tmp_path):
    runner = FakeRunner()
    run_install(_ctx(tmp_path, runner, config=_config("off"))[0], resume=False)
    commands = runner.commands()
    assert any("delete nodepool gpu-g7e-1gpu-spot gpu-g6-tp2-spot --ignore-not-found" in c for c in commands)
    assert not any("get-role" in c for c in commands)
    applies = [c for c in runner.calls if '"NodePool"' in (c["input"] or "")]
    assert "--dry-run=server" in applies[0]["args"]
    apply = applies[1]
    assert "--force-conflicts" in apply["args"]


class Scripted(FakeRunner):
    """按命令里的关键字返回错误。"""

    def __init__(self, errors):
        super().__init__()
        self.errors = errors

    def run(self, args, **kwargs):
        result = super().run(args, **kwargs)
        for word, output in self.errors.items():
            if word in args:
                raise CommandError(args, 1, output)
        return result


def test_manual_edits_are_announced_before_being_overwritten(tmp_path):
    conflict = 'Apply failed with 1 conflict: conflict with "kubectl-patch": .spec.limits.nvidia.com/gpu'
    ctx, out = _ctx(tmp_path, Scripted({"--dry-run=server": conflict}), config=_config("off"))
    run_install(ctx, resume=False)
    assert "节点池有手工修改" in out.getvalue() and ".spec.limits.nvidia.com/gpu" in out.getvalue()


def test_denied_service_linked_role_shows_the_reason(tmp_path):
    errors = {"get-role": "NoSuchEntity", "create-service-linked-role": "AccessDenied by SCP"}
    ctx, _ = _ctx(tmp_path, Scripted(errors), config=_config("prefer"))
    with pytest.raises(InstallError, match="AccessDenied by SCP"):
        run_install(ctx, resume=False)


def test_preflight_checks_the_spot_quota_only_when_enabled(gw):
    def titles(quota, spot):
        advanced = deep_merge(load_advanced(None), {"capacity": {"gpu_spot": spot}})
        gateway = replace(gw, quotas={**gw.quotas, GPU_SPOT_QUOTA_CODE: quota})
        return {c.title: c.status for c in run_preflight(gateway, "x", advanced).checks if "Spot" in c.title}

    assert titles(64.0, "off") == {}
    assert list(titles(64.0, "fallback").values()) == ["ok"]
    assert list(titles(8.0, "prefer").values()) == ["warn"]
    assert list(titles(None, "prefer").values()) == ["warn"]


def test_unquoted_off_in_yaml_works(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "capacity: {gpu_spot: off}\nnetwork: {interface_endpoints: on}\nobservability: {enabled: false}\n"
    )
    loaded = load_advanced(str(path))
    assert loaded["capacity"]["gpu_spot"] == "off" and loaded["network"]["interface_endpoints"] == "on"
    assert loaded["observability"]["enabled"] is False  # 真正的布尔值不动
