"""observer：每 15 秒看一次集群（事件、冷启动），每分钟上报一次关键指标到 CloudWatch。

单副本，没有持久状态：重启最多丢几十秒的事件。它停掉时由 observer-down 告警发现（心跳缺失）。
"""

import os
import time

import boto3
from clients import CloudWatch, Kube, Prometheus
from coldstart import VLLM, Tracker, parse_time, to_metrics
from metrics import collect_cluster, collect_prometheus, prometheus_queries, restarts

POLL_SECONDS = 15
METRIC_SECONDS = 60
HEALTH_FILE = "/tmp/healthy"
CLUSTER_KINDS = {"Node", "NodeClaim", "NodePool", "EC2NodeClass"}


def log(message):
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {message}", flush=True)


def event_time(event):
    series = event.get("series") or {}
    value = (
        series.get("lastObservedTime")
        or event.get("lastTimestamp")
        or event.get("eventTime")
        or event["metadata"]["creationTimestamp"]
    )
    return parse_time(value)


def event_record(event):
    obj = event.get("involvedObject", {})
    return {
        "type": event.get("type"),
        "reason": event.get("reason"),
        "kind": obj.get("kind"),
        "namespace": obj.get("namespace"),
        "name": obj.get("name"),
        "message": event.get("message", "")[:2000],
        "count": event.get("count") or (event.get("series") or {}).get("count") or 1,
        "source": event.get("reportingComponent") or (event.get("source") or {}).get("component"),
    }


class Events:
    """EKS 的事件只保留 1 小时：新出现或又发生一次的事件转存到日志组。"""

    def __init__(self, started):
        self._since, self._seen = started - 60, {}

    def new(self, events):
        fresh, current = [], {}
        for event in events:
            uid, at = event["metadata"]["uid"], event_time(event)
            current[uid] = at
            if at >= self._since and self._seen.get(uid) != at:
                fresh.append((int(at * 1000), event_record(event)))
        self._seen = current
        return fresh


class Observer:
    def __init__(self, env, kube, prometheus, cloudwatch, now):
        self.namespace = env["SERVING_NAMESPACE"]
        self.event_group, self.coldstart_group = env["EVENTS_LOG_GROUP"], env["COLDSTART_LOG_GROUP"]
        self.queries = prometheus_queries(self.namespace, env["GPU_PROFILES"].split(","))
        self.kube, self.prometheus, self.cloudwatch = kube, prometheus, cloudwatch
        self.events, self.tracker, self.restart_counts = Events(now), Tracker(), {}
        self.pending = []  # 冷启动指标：和下一次一起上报，失败会重试

    def _pods(self):
        return self.kube.items(f"/api/v1/namespaces/{self.namespace}/pods", labelSelector="app=qwen-vl")

    def _vllm_log(self, pod):
        try:
            return self.kube.pod_log(self.namespace, pod["metadata"]["name"], VLLM)
        except OSError:
            return ""  # 容器还没启动

    def poll(self, now):
        serving = self.kube.items(f"/api/v1/namespaces/{self.namespace}/events")
        cluster = [
            e
            for e in self.kube.items("/api/v1/namespaces/default/events")
            if e.get("involvedObject", {}).get("kind") in CLUSTER_KINDS
        ]
        self.cloudwatch.put_records(self.event_group, self.events.new(serving + cluster))

        def events_of(pod):
            uid = pod["metadata"]["uid"]
            return [e for e in serving if e.get("involvedObject", {}).get("uid") == uid]

        claims = self.kube.items("/apis/karpenter.sh/v1/nodeclaims")
        records = self.tracker.observe(self._pods(), claims, events_of, self._vllm_log, now)
        self.cloudwatch.put_records(self.coldstart_group, [(int(now * 1000), r) for r in records])
        self.pending += to_metrics(records)

    def report(self, now):
        apps = f"/apis/apps/v1/namespaces/{self.namespace}/deployments"
        scalers = f"/apis/keda.sh/v1alpha1/namespaces/{self.namespace}/scaledobjects"
        pods = self._pods()
        state = {
            "deployments": self.kube.items(apps, labelSelector="app=qwen-vl"),
            "scalers": self.kube.items(scalers),
            "pods": pods,
            "nodes": self.kube.items("/api/v1/nodes"),
        }
        from_prometheus, values = collect_prometheus(self.prometheus, self.queries, log)
        added, counts = restarts(pods, self.restart_counts)
        cluster = collect_cluster(state, values.get("RequestsWaiting", 0), now, parse_time)
        self.cloudwatch.put_metrics(
            [
                *cluster,
                *from_prometheus,
                *self.pending,
                ("ContainerRestarts", added, "Count", {}),
                ("ObserverHeartbeat", 1, "Count", {}),
            ]
        )
        self.restart_counts, self.pending = counts, []


def guarded(name, action, now):
    """一次失败不退出：下一轮重试。连续失败时心跳缺失，告警会响。"""
    try:
        action(now)
        return True
    except Exception as exc:  # noqa: BLE001 — 常驻进程的兜底，原因写进日志
        log(f"{name} 失败：{type(exc).__name__}: {exc}")
        return False


def main():
    env, region = os.environ, os.environ["AWS_REGION"]
    cloudwatch = CloudWatch(
        boto3.client("cloudwatch", region_name=region),
        boto3.client("logs", region_name=region),
        env["METRIC_NAMESPACE"],
        env["DEPLOYMENT"],
    )
    observer = Observer(env, Kube(), Prometheus(env["PROMETHEUS_URL"]), cloudwatch, time.time())
    log("observer 已启动")
    next_report = 0.0
    while True:
        started = time.time()
        guarded("采集事件和冷启动", observer.poll, started)
        if started >= next_report:
            if guarded("上报指标", observer.report, started):
                with open(HEALTH_FILE, "w", encoding="utf-8") as handle:
                    handle.write(str(started))
            next_report = started + METRIC_SECONDS - 1
        time.sleep(max(1.0, POLL_SECONDS - (time.time() - started)))


if __name__ == "__main__":
    main()
