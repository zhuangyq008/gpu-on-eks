"""应用和 GPU 优先同一个 AZ（advanced.network.az_affinity）。"""

from __future__ import annotations

import json

import pytest

from inferctl.advanced import ConfigError, load_advanced
from inferctl.cli import _check_scaling
from inferctl.installer import run_install
from inferctl.manifests import render
from inferctl.placement import gpu_zone, preferred_zone
from inferctl.preflight import run_preflight
from inferctl.questions import ask_az_affinity
from inferctl.serving import vllm_deployments
from inferctl.versions import load_versions

from .conftest import make_console
from .sample_config import generate
from .test_installer import EKS_OUTPUTS, FakeRunner, _applied, _ctx


def _config(mode):
    config = json.loads(generate("new"))
    network = {**config["advanced"]["network"], "az_affinity": mode}
    return {**config, "advanced": {**config["advanced"], "network": network}}


def _pools(config):
    manifests = render(config, EKS_OUTPUTS, "v1.68.1")
    return {m["metadata"]["name"]: m["spec"] for m in manifests if m["kind"] == "NodePool"}


def _zones(pool):
    requirements = pool["template"]["spec"]["requirements"]
    return next(r["values"] for r in requirements if r["key"] == "topology.k8s.aws/zone-id")


def test_gpu_zone_follows_the_primary_profile():
    config = _config("spread")
    assert gpu_zone(config) == "apse5-az2"  # 马来西亚的 g7e 只在 az2
    assert preferred_zone(config) is None
    both = [{"zoneIds": ["apse5-az1", "apse5-az2"]}]
    assert gpu_zone({**config, "gpu": {"profiles": both}}) == "apse5-az1"
    with pytest.raises(ValueError, match="不在所选的 AZ"):
        gpu_zone({**config, "gpu": {"profiles": [{"zoneIds": ["x"]}]}})


def test_near_gpu_pool_goes_first_and_general_is_left_in_both_zones():
    before, after = _pools(_config("spread")), _pools(_config("prefer-gpu-az"))
    assert "general-near-gpu" not in before
    near, general = after["general-near-gpu"], after["general"]
    assert near["weight"] > general.get("weight", 0)
    assert _zones(near) == ["apse5-az2"]
    # general 完全不变：模板变了会换掉客户正在用的节点；上限变小了，首选 AZ 故障时另一个 AZ 接不住
    assert general == before["general"] and near["limits"] == general["limits"]
    assert after["gpu-g6-tp2"] == before["gpu-g6-tp2"]  # GPU 仍然可以用两个 AZ


def test_vllm_prefers_but_does_not_require_the_zone():
    pod = vllm_deployments(_config("prefer-gpu-az"), load_versions(), "b")[1]["spec"]["template"]["spec"]
    affinity = pod["affinity"]["nodeAffinity"]
    assert list(affinity) == ["preferredDuringSchedulingIgnoredDuringExecution"]
    assert "topologySpreadConstraints" not in pod
    spread = vllm_deployments(_config("spread"), load_versions(), "b")[1]["spec"]["template"]["spec"]
    assert "affinity" not in spread and spread["topologySpreadConstraints"]


def test_turning_it_off_removes_the_extra_pool(tmp_path):
    on, off = FakeRunner(), FakeRunner()
    run_install(_ctx(tmp_path, on, config=_config("prefer-gpu-az"))[0], resume=False)
    assert "general-near-gpu" in [p["metadata"]["name"] for p in _applied(on, "NodePool")]
    assert not any("delete nodepool general-near-gpu" in c for c in on.commands())
    run_install(_ctx(tmp_path, off, config=_config("spread"))[0], resume=False)
    assert any("delete nodepool general-near-gpu --ignore-not-found" in c for c in off.commands())


def test_tampered_zones_are_rejected_before_installing():
    config = _config("prefer-gpu-az")
    profiles = [{**p, "zoneIds": ["apse5-az9"]} for p in config["gpu"]["profiles"]]
    with pytest.raises(ConfigError, match="不在所选的 AZ"):
        _check_scaling({**config, "gpu": {**config["gpu"], "profiles": profiles}})


def test_question(gw):
    advanced = load_advanced(None)
    selection = run_preflight(gw, "qwen-vl", advanced).selection
    con, out = make_console(["y"])
    chosen = ask_az_affinity(con, selection, advanced)
    assert chosen["network"]["az_affinity"] == "prefer-gpu-az" and "apse5-az2" in out.getvalue()
    assert advanced["network"]["az_affinity"] == "spread"
    assert ask_az_affinity(make_console([])[0], selection, chosen) == chosen
    assert ask_az_affinity(make_console([""])[0], selection, advanced)["network"]["az_affinity"] == "spread"
