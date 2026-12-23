"""assets/observer/（在集群里运行）：指标计算、冷启动分段、事件去重。用假的 Kubernetes / Prometheus / CloudWatch。"""

from __future__ import annotations

import json
import os
import sys

import pytest

OBSERVER_DIR = os.path.join(os.path.dirname(__file__), "..", "inferctl", "assets", "observer")
sys.path.insert(0, OBSERVER_DIR)

import clients
import coldstart
import main as observer_main
import metrics

T0 = coldstart.parse_time("2026-12-23T10:00:00Z")


def _iso(seconds):
    return f"2026-12-23T10:{int(seconds) // 60:02d}:{int(seconds) % 60:02d}Z"


def _cond(kind, at, status="True", **extra):
    return {"type": kind, "status": status, "lastTransitionTime": _iso(at), **extra}


def _pod(uid="u1", ready=218, node="n1", conditions=None, restarts=0, created=0):
    done = {"startedAt": _iso(90), "finishedAt": _iso(93)}
    return {
        "metadata": {
            "name": "vllm-g6-tp2-abc-xyz",
            "uid": uid,
            "creationTimestamp": _iso(created),
            "labels": {"inferctl/gpu-profile": "g6-tp2"},
        },
        "spec": {"nodeName": node} if node else {},
        "status": {
            "conditions": conditions or [_cond("PodScheduled", 37), _cond("Ready", ready)],
            "initContainerStatuses": [{"name": "restore-compile-cache", "state": {"terminated": done}}],
            "containerStatuses": [
                {"name": "vllm", "restartCount": restarts, "state": {"running": {"startedAt": _iso(98)}}}
            ],
        },
    }


CLAIM = {
    "metadata": {
        "name": "gpu-g6-tp2-1",
        "creationTimestamp": _iso(1),
        "labels": {
            "node.kubernetes.io/instance-type": "g6.12xlarge",
            "topology.kubernetes.io/zone": "ap-southeast-5a",
            "karpenter.sh/capacity-type": "on-demand",
        },
    },
    "status": {
        "nodeName": "n1",
        "conditions": [_cond("Launched", 4), _cond("Registered", 20), _cond("Initialized", 37)],
    },
}
PULLED = {
    "reason": "Pulled",
    "message": 'Successfully pulled image "vllm" in 52.3s (52.3s including waiting). Image size: 9GB.',
}
LOG = """\
INFO Model loading took 17.5 GiB memory and 36.9 seconds
INFO Model loading took 17.5 GiB memory and 37.4 seconds
INFO torch.compile took 0.52 s in total
INFO init engine (profile, create kv cache, warmup model) took 25.10 s (compilation: 0.52 s)
"""


def test_cold_start_is_split_into_phases():
    record = coldstart.build_record(_pod(), [CLAIM], [PULLED], LOG, T0 + 220)
    assert record["status"] == "ready" and record["path"] == "cold" and record["total_s"] == 218
    assert record["instance_type"] == "g6.12xlarge" and record["profile"] == "g6-tp2"
    assert record["phases"] == {
        "schedule_s": 1,
        "ec2_launch_s": 3,
        "node_boot_s": 16,
        "node_init_s": 17,
        "image_pull_s": 52.3,
        "cache_restore_s": 3,
        "container_to_ready_s": 120,
        "weight_load_s": 37.4,
        "compile_s": 0.52,
        "engine_init_s": 25.1,
    }


def test_reused_node_is_a_warm_start():
    pod = _pod(created=600, conditions=[_cond("PodScheduled", 601), _cond("Ready", 730)])
    record = coldstart.build_record(
        pod, [CLAIM], [{"reason": "Pulled", "message": "already present"}], "", T0 + 731
    )
    assert record["path"] == "warm" and record["total_s"] == 130
    assert record["phases"]["image_pull_s"] == 0 and "ec2_launch_s" not in record["phases"]


def test_stuck_pod_is_reported_once_with_the_reason():
    pending = [_cond("PodScheduled", 0, "False", reason="Unschedulable", message="no capacity")]
    pod = _pod(node=None, conditions=pending)
    tracker = coldstart.Tracker()

    def observe(now):
        return tracker.observe([pod], [], lambda p: [], lambda p: "", T0 + now)

    assert observe(600) == []
    (record,) = observe(901)
    assert record["status"] == "stuck" and record["reason"] == "Unschedulable: no capacity"
    assert observe(960) == []
    assert coldstart.to_metrics([record]) == [("ColdStartStuck", 1, "Count", {})]


def test_stuck_reason_prefers_missing_capacity():
    pending = [_cond("PodScheduled", 0, "False", reason="Unschedulable", message="0/9 nodes")]
    message = "We currently do not have sufficient g6.12xlarge capacity in the Availability Zone you requested (ap-southeast-5b)."
    event = {"reason": "InsufficientCapacityError", "message": message, "type": "Warning"}
    record = coldstart.build_record(_pod(node=None, conditions=pending), [], [event], "", T0 + 901)
    assert record["reason"] == "InsufficientCapacityError: g6.12xlarge @ ap-southeast-5b"


def test_tracker_ignores_old_and_restarted_pods_and_reports_new_ones_once():
    old, restarted = _pod("old"), _pod("again", restarts=1)
    fresh = _pod("new")
    tracker = coldstart.Tracker()
    records = tracker.observe([restarted, fresh], [CLAIM], lambda p: [], lambda p: "", T0 + 230)
    assert len(records) == 1
    assert tracker.observe([fresh], [CLAIM], lambda p: [], lambda p: "", T0 + 245) == []
    assert coldstart.Tracker().observe([old], [CLAIM], lambda p: [], lambda p: "", T0 + 3000) == []
    names = coldstart.to_metrics(records)
    assert names == [
        ("ColdStartSeconds", 218, "Seconds", {}),
        ("ColdStartSeconds", 218, "Seconds", {"Path": "cold"}),
    ]


@pytest.mark.parametrize("text, seconds", [("52.3s", 52.3), ("1m2.5s", 62.5), ("800ms", 0.8)])
def test_go_durations(text, seconds):
    assert coldstart.duration(text) == pytest.approx(seconds)


def _deployment(name, desired, ready):
    return {
        "metadata": {"name": f"vllm-{name}", "labels": {"inferctl/gpu-profile": name}},
        "spec": {"replicas": desired},
        "status": {"readyReplicas": ready} if ready else {},
    }


def _scaler(name, maximum, paused=False, ready="True", fallback="False"):
    annotations = {"autoscaling.keda.sh/paused-replicas": "0"} if paused else {}
    conditions = [{"type": "Ready", "status": ready}, {"type": "Fallback", "status": fallback}]
    return {
        "metadata": {"name": f"vllm-{name}", "annotations": annotations},
        "spec": {"maxReplicaCount": maximum},
        "status": {"conditions": conditions},
    }


def _node(role, ready="True", gpu="True"):
    conditions = [{"type": "Ready", "status": ready}, {"type": "AcceleratedHardwareReady", "status": gpu}]
    return {"metadata": {"labels": {"inferctl/node-role": role}}, "status": {"conditions": conditions}}


def _collect(state, waiting=0, now=1000):
    base = {"deployments": [], "pods": [], "scalers": [], "nodes": []}
    result = metrics.collect_cluster({**base, **state}, waiting, T0 + now, coldstart.parse_time)
    return {(name, extra.get("Profile")): value for name, value, _, extra in result}


def test_service_down_only_when_replicas_are_wanted():
    down = _collect({"deployments": [_deployment("g7e-1gpu", 2, 0), _deployment("g6-tp2", 0, 0)]})
    assert down[("ServiceDown", None)] == 1 and down[("ReplicasDesired", "g7e-1gpu")] == 2
    fallback = _collect({"deployments": [_deployment("g7e-1gpu", 2, 0), _deployment("g6-tp2", 2, 1)]})
    assert fallback[("ServiceDown", None)] == 0 and fallback[("ReplicasReady", None)] == 1
    paused = _collect(
        {"deployments": [_deployment("g7e-1gpu", 0, 0)], "scalers": [_scaler("g7e-1gpu", 0, True)]}
    )
    assert paused[("ServiceDown", None)] == 0 and paused[("ReplicasAtMax", None)] == 0


def test_saturation_needs_both_max_replicas_and_a_queue():
    state = {"deployments": [_deployment("g7e-1gpu", 4, 4)], "scalers": [_scaler("g7e-1gpu", 4)]}
    assert _collect(state, waiting=7)[("SaturatedQueue", None)] == 7
    below = {**state, "scalers": [_scaler("g7e-1gpu", 8)]}
    assert _collect(below, waiting=7)[("SaturatedQueue", None)] == 0


def test_unschedulable_waits_for_the_normal_scale_up_window():
    pod = _pod(node=None, conditions=[_cond("PodScheduled", 0, "False", reason="Unschedulable")])
    assert _collect({"pods": [pod]}, now=60)[("UnschedulablePods", None)] == 0
    assert _collect({"pods": [pod]}, now=200)[("UnschedulablePods", None)] == 1


def test_autoscaler_and_node_health():
    values = _collect(
        {
            "scalers": [
                _scaler("a", 1, fallback="True"),
                _scaler("b", 1, ready="False"),
                _scaler("c", 1, paused=True, ready="False"),
            ],
            "nodes": [
                _node("gpu"),
                _node("gpu", gpu="False"),
                _node("system", ready="Unknown"),
                _node("general"),
            ],
        }
    )
    assert values[("AutoscalerDegraded", None)] == 2
    assert values[("GpuNodes", None)] == 2 and values[("GpuNodesUnhealthy", None)] == 1
    assert values[("SystemNodesNotReady", None)] == 1


def test_restarts_count_only_the_increase():
    added, counts = metrics.restarts([_pod("a", restarts=3)], {})
    assert added == 0
    assert metrics.restarts([_pod("a", restarts=5), _pod("b", restarts=1)], counts)[0] == 2


class FakePrometheus:
    def __init__(self, values=None, error=None):
        self.values, self.error = values or {}, error

    def scalar(self, query):
        if self.error:
            raise self.error
        return next((v for k, v in self.values.items() if k in query), None)


def test_prometheus_down_is_reported_and_missing_series_are_skipped():
    queries = metrics.prometheus_queries("qwen-vl", ["g7e-1gpu", "g6-tp2"])
    result, values = metrics.collect_prometheus(FakePrometheus({"num_requests_waiting": 3}), queries, print)
    assert values == {"RequestsWaiting": 3}
    assert ("PrometheusUp", 1, "Count", {}) in result and len(result) == 2
    result, _ = metrics.collect_prometheus(FakePrometheus(error=OSError("refused")), queries, lambda m: None)
    assert result == [("PrometheusUp", 0, "Count", {})]
    assert 'nodepool=~"gpu-g7e-1gpu(-spot)?|gpu-g6-tp2(-spot)?"' in queries["GpuCostPerHour"][0]


class FakeKube:
    def __init__(self, objects):
        self.objects = objects

    def items(self, path, **params):
        return self.objects.get(path.rsplit("/", 1)[-1] if "events" not in path else path, [])

    def pod_log(self, namespace, pod, container):
        return LOG


class FakeCloudWatch:
    def __init__(self):
        self.metrics, self.records, self.fail = [], {}, False

    def put_metrics(self, data):
        if self.fail:
            raise OSError("throttled")
        self.metrics.append(data)

    def put_records(self, group, records):
        self.records.setdefault(group, []).extend(records)


ENV = {
    "SERVING_NAMESPACE": "qwen-vl",
    "EVENTS_LOG_GROUP": "events",
    "COLDSTART_LOG_GROUP": "cold",
    "GPU_PROFILES": "g6-tp2",
}


def _event(uid, at, kind="Pod", **extra):
    return {
        "metadata": {"uid": uid},
        "lastTimestamp": _iso(at),
        "involvedObject": {"kind": kind, "uid": "u1"},
        **extra,
    }


def test_one_full_cycle():
    serving, default = "/api/v1/namespaces/qwen-vl/events", "/api/v1/namespaces/default/events"
    kube = FakeKube(
        {
            serving: [_event("e1", 100, **PULLED), _event("old", -0 + 1, reason="Old")],
            default: [_event("e2", 200, "NodeClaim"), _event("e3", 200, "Deployment")],
            "pods": [_pod()],
            "nodeclaims": [CLAIM],
            "deployments": [_deployment("g6-tp2", 1, 1)],
            "scaledobjects": [_scaler("g6-tp2", 1)],
            "nodes": [_node("gpu")],
        }
    )
    cloudwatch = FakeCloudWatch()
    observer = observer_main.Observer(ENV, kube, FakePrometheus(), cloudwatch, T0 + 150)
    observer.poll(T0 + 220)
    assert [r["kind"] for _, r in cloudwatch.records["events"]] == [
        "Pod",
        "NodeClaim",
    ]  # 太早的、业务的都不收
    ((_, record),) = cloudwatch.records["cold"]
    assert record["phases"]["image_pull_s"] == 52.3
    observer.poll(T0 + 235)
    assert len(cloudwatch.records["events"]) == 2 and len(cloudwatch.records["cold"]) == 1

    cloudwatch.fail = True
    assert observer_main.guarded("上报", observer.report, T0 + 240) is False
    cloudwatch.fail = False
    observer.report(T0 + 300)  # 上报失败的冷启动指标不会丢
    observer.report(T0 + 360)
    first, second = ({name for name, *_ in batch} for batch in cloudwatch.metrics)
    assert "ColdStartSeconds" in first and "ColdStartSeconds" not in second
    assert {"ObserverHeartbeat", "ContainerRestarts", "ServiceDown"} <= second


class FakeLogs:
    class exceptions:
        class ResourceAlreadyExistsException(Exception):
            pass

    def __init__(self):
        self.calls = []

    def create_log_stream(self, **kwargs):
        raise self.exceptions.ResourceAlreadyExistsException

    def put_log_events(self, **kwargs):
        self.calls.append(kwargs)


def test_cloudwatch_writer_sorts_records_and_adds_dimensions():
    logs, sent = FakeLogs(), []
    cloudwatch = type("C", (), {"put_metric_data": lambda self, **kw: sent.append(kw)})()
    writer = clients.CloudWatch(cloudwatch, logs, "Inferctl", "qwen-vl")
    writer.put_records("g", [])
    writer.put_records("g", [(2, {"a": "二"}), (1, {"a": 1})])
    assert [e["timestamp"] for e in logs.calls[0]["logEvents"]] == [1, 2]
    assert json.loads(logs.calls[0]["logEvents"][1]["message"]) == {"a": "二"}
    writer.put_metrics([("X", 1, "Count", {"Profile": "p"})])
    assert sent[0]["Namespace"] == "Inferctl"
    assert sent[0]["MetricData"][0]["Dimensions"] == [
        {"Name": "Deployment", "Value": "qwen-vl"},
        {"Name": "Profile", "Value": "p"},
    ]
