"""关键指标：从 Kubernetes API 算服务状态，从集群内 Prometheus 算推理和 GPU 指标。

服务状态不经过 Prometheus：Prometheus 挂掉时，「服务不可用」这类告警仍然有效。
每个指标的名字要和 infra/lib/observability-metrics.ts 一致（契约测试会对比）。
"""

COUNT, SECONDS, PERCENT, NONE = "Count", "Seconds", "Percent", "None"
UNSCHEDULABLE_GRACE = 180  # 正常扩容时节点约 40 s 就绪，这段时间调度不上不算异常

CLUSTER_METRICS = (
    "ObserverHeartbeat",
    "PrometheusUp",
    "ServiceDown",
    "ReplicasDesired",
    "ReplicasReady",
    "UnschedulablePods",
    "ReplicasAtMax",
    "SaturatedQueue",
    "ContainerRestarts",
    "AutoscalerDegraded",
    "GpuNodes",
    "GpuNodesUnhealthy",
    "SystemNodesNotReady",
)
COLDSTART_METRICS = ("ColdStartSeconds", "ColdStartStuck")


def prometheus_queries(namespace, profiles):
    """名字 → (PromQL, 单位)。延迟用最近 5 分钟的分布。"""
    ns = f'namespace="{namespace}"'
    pools = "|".join(f"gpu-{p}(-spot)?" for p in profiles)

    def quantile(q, name):
        return f"histogram_quantile({q}, sum by (le) (rate(vllm:{name}_bucket{{{ns}}}[5m])))"

    def per_minute(selector):
        return f"sum(rate({selector}[1m])) * 60"

    no_capacity = f'error="InsufficientCapacityError",nodepool=~"{pools}"'
    # dcgm-exporter 4.10 起指标名带单位；升级 exporter 后要重新核对
    memory = "DCGM_FI_DEV_FB_USED_BYTES / (DCGM_FI_DEV_FB_USED_BYTES + DCGM_FI_DEV_FB_FREE_BYTES)"
    return {
        "RequestsRunning": (f"sum(vllm:num_requests_running{{{ns}}})", COUNT),
        "RequestsWaiting": (f"sum(vllm:num_requests_waiting{{{ns}}})", COUNT),
        "KvCacheUsagePercent": (f"max(vllm:kv_cache_usage_perc{{{ns}}}) * 100", PERCENT),
        "TtftP50Seconds": (quantile(0.5, "time_to_first_token_seconds"), SECONDS),
        "TtftP95Seconds": (quantile(0.95, "time_to_first_token_seconds"), SECONDS),
        "E2eP50Seconds": (quantile(0.5, "e2e_request_latency_seconds"), SECONDS),
        "E2eP95Seconds": (quantile(0.95, "e2e_request_latency_seconds"), SECONDS),
        "QueueTimeP95Seconds": (quantile(0.95, "request_queue_time_seconds"), SECONDS),
        "RequestsPerMinute": (per_minute(f"vllm:request_success_total{{{ns}}}"), COUNT),
        "ServerErrorsPerMinute": (per_minute(f'http_requests_total{{{ns},status="5xx"}}'), COUNT),
        "OutputTokensPerSecond": (f"sum(rate(vllm:generation_tokens_total{{{ns}}}[1m]))", NONE),
        "PreemptionsPerMinute": (per_minute(f"vllm:num_preemptions_total{{{ns}}}"), COUNT),
        "GpuUtilizationPercent": ("avg(DCGM_FI_DEV_GPU_UTIL_RATIO) * 100", PERCENT),
        "GpuMemoryUsedPercent": (f"avg({memory}) * 100", PERCENT),
        "GpuTemperatureMaxCelsius": ("max(DCGM_FI_DEV_GPU_TEMP_CELSIUS)", NONE),
        "GpuPowerWatts": ("avg(DCGM_FI_DEV_BOARD_POWER_WATTS)", NONE),
        "GpuCostPerHour": (f'sum(karpenter_nodepools_cost_total{{nodepool=~"{pools}"}})', NONE),
        # 最近 5 分钟里因为没货而失败的次数（instance_launch_failures_total 没有节点池标签，分不出是谁的）
        "KarpenterLaunchFailures": (
            f"sum(increase(karpenter_cloudprovider_errors_total{{{no_capacity}}}[5m]))",
            COUNT,
        ),
    }


def collect_prometheus(prometheus, queries, log):
    """返回 (指标列表, 名字 → 值)。单条查询失败只跳过这一条；全部失败才算 Prometheus 不可用。"""
    values, failures = {}, 0
    for name, (query, _) in queries.items():
        try:
            value = prometheus.scalar(query)
        except (OSError, ValueError, KeyError, IndexError) as exc:
            failures += 1
            log(f"PromQL 查询失败 {name}: {exc}")
            continue
        if value is not None:
            values[name] = value
    up = 0 if queries and failures == len(queries) else 1
    metrics = [(name, value, queries[name][1], {}) for name, value in values.items()]
    return [*metrics, ("PrometheusUp", up, COUNT, {})], values


def condition(obj, kind):
    return next((c for c in obj.get("status", {}).get("conditions") or [] if c.get("type") == kind), {})


def _unschedulable(pod, now, parse_time):
    scheduled = condition(pod, "PodScheduled")
    return (
        scheduled.get("status") == "False"
        and scheduled.get("reason") == "Unschedulable"
        and now - parse_time(pod["metadata"]["creationTimestamp"]) > UNSCHEDULABLE_GRACE
    )


def _paused(scaler):
    return "autoscaling.keda.sh/paused-replicas" in (scaler["metadata"].get("annotations") or {})


def _degraded(scaler):
    if _paused(scaler):
        return False
    return (
        condition(scaler, "Ready").get("status") != "True"
        or condition(scaler, "Fallback").get("status") == "True"
    )


def _node_ready(node):
    return condition(node, "Ready").get("status") == "True"


def restarts(pods, previous):
    """(这次比上次多出来的重启次数, 新的计数)。第一次看到的 Pod 只记基线。"""
    current = {
        pod["metadata"]["uid"]: sum(
            c.get("restartCount", 0) for c in pod.get("status", {}).get("containerStatuses") or []
        )
        for pod in pods
    }
    return sum(max(0, n - previous.get(uid, n)) for uid, n in current.items()), current


def collect_cluster(state, waiting, now, parse_time):
    """state：deployments / pods / scalers / nodes（Kubernetes 对象列表）。"""
    metrics, desired_total, ready_total = [], 0, 0
    for item in state["deployments"]:
        profile = {"Profile": item["metadata"]["labels"]["inferctl/gpu-profile"]}
        desired = item["spec"].get("replicas", 0)
        ready = item.get("status", {}).get("readyReplicas", 0)
        desired_total, ready_total = desired_total + desired, ready_total + ready
        metrics += [("ReplicasDesired", desired, COUNT, profile), ("ReplicasReady", ready, COUNT, profile)]
    limits = {s["metadata"]["name"]: s["spec"]["maxReplicaCount"] for s in state["scalers"] if not _paused(s)}
    at_max = any(
        d["spec"].get("replicas", 0) >= limits.get(d["metadata"]["name"], float("inf"))
        for d in state["deployments"]
    )
    roles = [(n["metadata"].get("labels", {}).get("inferctl/node-role"), n) for n in state["nodes"]]
    gpu = [n for role, n in roles if role == "gpu"]
    # 节点监控组件把 XID 等 GPU 错误写成 AcceleratedHardwareReady=False
    unhealthy = [
        n
        for n in gpu
        if not _node_ready(n) or condition(n, "AcceleratedHardwareReady").get("status") == "False"
    ]
    totals = {
        "ReplicasDesired": desired_total,
        "ReplicasReady": ready_total,
        "ServiceDown": int(desired_total > 0 and ready_total == 0),
        "UnschedulablePods": sum(_unschedulable(p, now, parse_time) for p in state["pods"]),
        "ReplicasAtMax": int(at_max),
        "SaturatedQueue": waiting if at_max else 0,
        "AutoscalerDegraded": sum(_degraded(s) for s in state["scalers"]),
        "GpuNodes": len(gpu),
        "GpuNodesUnhealthy": len(unhealthy),
        "SystemNodesNotReady": sum(role == "system" and not _node_ready(n) for role, n in roles),
    }
    return metrics + [(name, value, COUNT, {}) for name, value in totals.items()]


def all_names():
    return sorted({*CLUSTER_METRICS, *COLDSTART_METRICS, *prometheus_queries("x", ["x"])})
