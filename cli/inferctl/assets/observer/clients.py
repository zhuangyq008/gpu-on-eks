"""集群内的只读访问（Kubernetes API、Prometheus）和 CloudWatch 写入。只用标准库 + 镜像自带的 boto3。"""

import json
import math
import os
import ssl
import time
import urllib.parse
import urllib.request

TIMEOUT = 10
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
MAX_LOG_BYTES = 2_000_000
MAX_EVENTS_PER_CALL = 500
MAX_METRICS_PER_CALL = 500


class Kube:
    """只读。每次请求重新读 token：投射的 token 会轮换。"""

    def __init__(self):
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        port = os.environ.get("KUBERNETES_SERVICE_PORT_HTTPS", "443")
        self._base = f"https://{f'[{host}]' if ':' in host else host}:{port}"
        self._tls = ssl.create_default_context(cafile=f"{SA_DIR}/ca.crt")

    def _open(self, path, params=None):
        with open(f"{SA_DIR}/token", encoding="utf-8") as handle:
            token = handle.read().strip()
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        request = urllib.request.Request(
            f"{self._base}{path}{query}", headers={"Authorization": f"Bearer {token}"}
        )
        return urllib.request.urlopen(request, timeout=TIMEOUT, context=self._tls)

    def items(self, path, **params):
        with self._open(path, params) as response:
            return json.load(response).get("items", [])

    def pod_log(self, namespace, pod, container):
        """从头读，最多 2 MB：启动日志都在最前面。"""
        path = f"/api/v1/namespaces/{namespace}/pods/{pod}/log"
        with self._open(path, {"container": container, "limitBytes": MAX_LOG_BYTES}) as response:
            return response.read().decode(errors="replace")


class Prometheus:
    def __init__(self, url):
        self._url = url

    def scalar(self, query):
        """查询结果的第一个值；没有数据或 NaN（例如没有流量时的分位数）返回 None。"""
        url = f"{self._url}/api/v1/query?{urllib.parse.urlencode({'query': query})}"
        with urllib.request.urlopen(url, timeout=TIMEOUT) as response:
            result = json.load(response)["data"]["result"]
        if not result:
            return None
        value = float(result[0]["value"][1])
        return value if math.isfinite(value) else None


class CloudWatch:
    def __init__(self, cloudwatch, logs, namespace, deployment):
        self._cloudwatch, self._logs = cloudwatch, logs
        self._namespace, self._deployment = namespace, deployment
        self._streams = set()

    def put_metrics(self, metrics):
        """metrics：[(名字, 值, 单位, 额外维度)]"""
        data = [
            {
                "MetricName": name,
                "Value": value,
                "Unit": unit,
                "Dimensions": [
                    {"Name": k, "Value": v} for k, v in {"Deployment": self._deployment, **extra}.items()
                ],
            }
            for name, value, unit, extra in metrics
        ]
        for start in range(0, len(data), MAX_METRICS_PER_CALL):
            self._cloudwatch.put_metric_data(
                Namespace=self._namespace, MetricData=data[start : start + MAX_METRICS_PER_CALL]
            )

    def put_records(self, group, records):
        """records：[(毫秒时间戳, dict)]。每天一个日志流。"""
        if not records:
            return
        stream = time.strftime("observer-%Y-%m-%d", time.gmtime())
        if (group, stream) not in self._streams:
            try:
                self._logs.create_log_stream(logGroupName=group, logStreamName=stream)
            except self._logs.exceptions.ResourceAlreadyExistsException:
                pass
            self._streams.add((group, stream))
        events = [
            {"timestamp": ts, "message": json.dumps(record, ensure_ascii=False)}
            for ts, record in sorted(records, key=lambda r: r[0])
        ]
        for start in range(0, len(events), MAX_EVENTS_PER_CALL):
            self._logs.put_log_events(
                logGroupName=group,
                logStreamName=stream,
                logEvents=events[start : start + MAX_EVENTS_PER_CALL],
            )
