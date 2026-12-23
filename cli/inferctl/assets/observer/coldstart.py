"""一次冷启动慢在哪一段：把 Pod、NodeClaim、事件和 vLLM 启动日志的时间拼成一条记录。"""

import re
from datetime import datetime

from metrics import condition

VLLM, RESTORE = "vllm", "restore-compile-cache"
STUCK_SECONDS = 900
# 观察器重启后，已经就绪超过这么久的副本不再重复记录
RECENT_SECONDS = 300

# vLLM v0.32.0 的启动日志。升级 vLLM 后要用真实日志重新核对（测试里有样例）
LOG_PATTERNS = {
    "weight_load_s": re.compile(r"Model loading took .*?([\d.]+) seconds"),
    "compile_s": re.compile(r"torch\.compile took ([\d.]+) s"),
    "engine_init_s": re.compile(r"init engine .*?took ([\d.]+) s"),
}
_NO_CAPACITY = re.compile(r"sufficient (\S+) capacity in the Availability Zone you requested \(([^)]+)\)")
_PULLED = re.compile(r"Successfully pulled image .*? in ([\dhms.µ]+)")
_DURATION = re.compile(r"([\d.]+)(ms|h|m|s)")
_UNIT = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def duration(text):
    """Go 的时长格式：1m2.5s、52.3s、800ms。"""
    return sum(float(number) * _UNIT[unit] for number, unit in _DURATION.findall(text))


def _at(obj, kind):
    found = condition(obj, kind)
    return parse_time(found["lastTransitionTime"]) if found.get("status") == "True" else None


def _between(start, end):
    return None if start is None or end is None else round(max(0.0, end - start), 1)


def _pull_seconds(events):
    """这个 Pod 所有镜像拉取的合计；节点上已经有镜像时是 0。"""
    pulled = [e.get("message", "") for e in events if e.get("reason") == "Pulled"]
    if not pulled:
        return None  # 事件已经过期或还没采到
    return round(sum(duration(m.group(1)) for m in map(_PULLED.search, pulled) if m), 1)


def _log_phases(text):
    found = {name: pattern.findall(text) for name, pattern in LOG_PATTERNS.items()}
    # TP > 1 时每个 worker 各打一行：取最慢的
    return {name: max(float(v) for v in values) for name, values in found.items() if values}


def _init_seconds(pod):
    for status in pod.get("status", {}).get("initContainerStatuses") or []:
        done = status.get("state", {}).get("terminated")
        if status.get("name") == RESTORE and done:
            return _between(parse_time(done["startedAt"]), parse_time(done["finishedAt"]))
    return None


def _started(pod):
    for status in pod.get("status", {}).get("containerStatuses") or []:
        running = status.get("state", {}).get("running")
        if status.get("name") == VLLM and running:
            return parse_time(running["startedAt"])
    return None


def _restarted(pod):
    return any(c.get("restartCount") for c in pod.get("status", {}).get("containerStatuses") or [])


def _reason(pod, events):
    # 没货是最常见的原因，调度器自己的报错里看不出来，要看 Karpenter 的事件
    capacity = [e for e in events if e.get("reason") == "InsufficientCapacityError"]
    if capacity:
        found = _NO_CAPACITY.search(capacity[-1].get("message", ""))
        detail = f"{found.group(1)} @ {found.group(2)}" if found else capacity[-1].get("message", "")
        return f"InsufficientCapacityError: {detail}"[:300]
    for status in pod.get("status", {}).get("containerStatuses") or []:
        waiting = status.get("state", {}).get("waiting")
        if waiting and waiting.get("reason") not in (None, "PodInitializing", "ContainerCreating"):
            return f"{waiting['reason']}: {waiting.get('message', '')}"[:300]
    scheduled = condition(pod, "PodScheduled")
    if scheduled.get("status") == "False":
        return f"{scheduled.get('reason')}: {scheduled.get('message', '')}"[:300]
    warnings = [e for e in events if e.get("type") == "Warning"]
    return f"{warnings[-1].get('reason')}: {warnings[-1].get('message', '')}"[:300] if warnings else "启动中"


def build_record(pod, nodeclaims, events, log_text, now):
    """就绪 → status=ready；超过 15 分钟没有就绪 → status=stuck；其他情况返回 None。"""
    created = parse_time(pod["metadata"]["creationTimestamp"])
    ready = _at(pod, "Ready")
    if ready is None and now - created < STUCK_SECONDS:
        return None
    node = pod.get("spec", {}).get("nodeName")
    claim = next((c for c in nodeclaims if node and c.get("status", {}).get("nodeName") == node), None)
    claimed = parse_time(claim["metadata"]["creationTimestamp"]) if claim else None
    labels = claim["metadata"].get("labels", {}) if claim else {}
    # 节点是为这个 Pod 拉起来的才算 cold；节点比 Pod 早，就是复用保温节点
    cold = claimed is not None and claimed >= created - 5
    launched, registered, initialized = (
        (_at(claim, k) for k in ("Launched", "Registered", "Initialized")) if cold else (None, None, None)
    )
    phases = {
        "schedule_s": _between(created, claimed if cold else _at(pod, "PodScheduled")),
        "ec2_launch_s": _between(claimed if cold else None, launched),
        "node_boot_s": _between(launched, registered),
        "node_init_s": _between(registered, initialized),
        "image_pull_s": _pull_seconds(events),
        "cache_restore_s": _init_seconds(pod),
        "container_to_ready_s": _between(_started(pod), ready),
        **_log_phases(log_text),
    }
    return {
        "status": "ready" if ready else "stuck",
        "pod": pod["metadata"]["name"],
        "profile": pod["metadata"]["labels"].get("inferctl/gpu-profile"),
        "path": "cold" if cold or not node else "warm",
        "node": node,
        "instance_type": labels.get("node.kubernetes.io/instance-type"),
        "zone": labels.get("topology.kubernetes.io/zone"),
        "capacity_type": labels.get("karpenter.sh/capacity-type"),
        "total_s": _between(created, ready or now),
        "phases": {k: v for k, v in phases.items() if v is not None},
        **({} if ready else {"reason": _reason(pod, events)}),
    }


class Tracker:
    """每个 Pod 的「就绪」和「卡住」各记一次。"""

    def __init__(self):
        self._seen = {}

    def observe(self, pods, nodeclaims, events_of, log_of, now):
        records = []
        alive = {pod["metadata"]["uid"] for pod in pods}
        self._seen = {uid: done for uid, done in self._seen.items() if uid in alive}
        for pod in pods:
            uid = pod["metadata"]["uid"]
            done = self._seen.get(uid, frozenset())
            ready = _at(pod, "Ready")
            status = "ready" if ready else "stuck"
            if status in done or "ready" in done or pod["metadata"].get("deletionTimestamp"):
                continue
            # 重启过的容器：Ready 时间是最后一次的，算出来不是冷启动；太早就绪的是观察器启动之前的
            if ready and (now - ready > RECENT_SECONDS or _restarted(pod)):
                self._seen[uid] = done | {"ready"}
                continue
            if not ready and now - parse_time(pod["metadata"]["creationTimestamp"]) < STUCK_SECONDS:
                continue
            record = build_record(pod, nodeclaims, events_of(pod), log_of(pod), now)
            if record:
                self._seen[uid] = done | {status}
                records.append(record)
        return records


def to_metrics(records):
    result = []
    for record in records:
        if record["status"] == "ready":
            for extra in ({}, {"Path": record["path"]}):
                result.append(("ColdStartSeconds", record["total_s"], "Seconds", extra))
        else:
            result.append(("ColdStartStuck", 1, "Count", {}))
    return result
