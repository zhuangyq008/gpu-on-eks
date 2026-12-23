#!/usr/bin/env bash
# 在集群里起一个临时 Job 压测一个 vLLM 副本，结束后自动清理。CloudShell 里运行：
#   export KUBECONFIG=~/.inferctl/qwen-vl/kubeconfig
#   ./e2e/run_benchmark.sh g7e-1gpu --price 3.363
# 第一个参数是 GPU profile，后面的原样传给 benchmark.py（--sla、--megapixels、--output-tokens、--levels）
set -euo pipefail
PROFILE="${1:?用法：$0 <GPU profile，例如 g7e-1gpu> [benchmark.py 的参数]}"
shift
NS="${NAMESPACE:-qwen-vl}"
IMAGE="public.ecr.aws/docker/library/python@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14" # 3.12-slim
JOB="benchmark-$(date +%H%M%S)"
HERE="$(cd "$(dirname "$0")" && pwd)"
SCALER="scaledobject/vllm-${PROFILE}"
PAUSE="autoscaling.keda.sh/paused-replicas"

[[ "$PROFILE" =~ ^[a-z0-9-]+$ ]] || { echo "GPU profile 的名字不对：$PROFILE"; exit 1; }
kubectl config view --minify -o jsonpath='集群：{.clusters[0].name}{"\n"}'
if [[ "${YES:-}" != 1 ]]; then
  read -rp "在这个集群上压测？会占满一个 GPU 副本 [y/N] " ANSWER
  [[ "$ANSWER" == [yY] ]] || exit 1
fi

# 已就绪的副本：Pod IP
IP=$(kubectl -n "$NS" get pods -l "inferctl/gpu-profile=${PROFILE}" -o json | jq -r '
  [.items[] | select(.metadata.deletionTimestamp == null)
   | select(any(.status.conditions[]?; .type == "Ready" and .status == "True")) | .status.podIP][0] // empty')
[[ -n "$IP" ]] || { echo "${PROFILE} 没有就绪的副本，先看：kubectl -n $NS get pods -l app=qwen-vl"; exit 1; }
REPLICAS=$(kubectl -n "$NS" get "deployment/vllm-${PROFILE}" -o jsonpath='{.spec.replicas}')
BEFORE=$(kubectl -n "$NS" get "$SCALER" -o json | jq -r --arg k "$PAUSE" '.metadata.annotations[$k] // empty')
if [[ -n "$BEFORE" ]]; then
  echo "$SCALER 已经处于暂停状态：可能有别的压测在跑，或者上次没有恢复。确认后运行："
  echo "  kubectl -n $NS annotate $SCALER ${PAUSE}-"
  exit 1
fi

cleanup() {
  trap - EXIT
  trap '' HUP INT TERM # 恢复扩缩容的过程不能被打断
  kubectl -n "$NS" delete job,configmap "$JOB" --ignore-not-found --wait=false >/dev/null || true
  kubectl -n "$NS" annotate "$SCALER" "${PAUSE}-" >/dev/null && echo "已恢复自动扩缩容" ||
    echo "没能恢复自动扩缩容，请手动运行：kubectl -n $NS annotate $SCALER ${PAUSE}-"
}
trap cleanup EXIT
trap 'exit 130' HUP INT TERM

echo "压测副本 ${IP}（${PROFILE}）。期间副本数固定为 ${REPLICAS}，不会扩容"
kubectl -n "$NS" annotate "$SCALER" "${PAUSE}=${REPLICAS}" >/dev/null
kubectl -n "$NS" create configmap "$JOB" --from-file="$HERE/benchmark.py" \
  --from-file=requirements.txt="$HERE/benchmark-requirements.txt" >/dev/null
jq -n --arg job "$JOB" --arg image "$IMAGE" --arg url "http://${IP}:8000" '
  {apiVersion: "batch/v1", kind: "Job", metadata: {name: $job, labels: {app: "benchmark"}},
   spec: {backoffLimit: 0, activeDeadlineSeconds: 3600, ttlSecondsAfterFinished: 3600, template: {
     metadata: {labels: {app: "benchmark"}},
     spec: {restartPolicy: "Never", automountServiceAccountToken: false,
       securityContext: {runAsNonRoot: true, runAsUser: 1000, runAsGroup: 1000, seccompProfile: {type: "RuntimeDefault"}},
       containers: [{name: "benchmark", image: $image,
         command: ["sh", "-c", "pip install -q --no-cache-dir --disable-pip-version-check --only-binary=:all: --require-hashes --target /tmp/lib -r /app/requirements.txt && exec python3 -u /app/benchmark.py \"$@\"", "sh"],
         args: (["--url", $url] + $ARGS.positional),
         env: [{name: "PYTHONPATH", value: "/tmp/lib"}, {name: "HOME", value: "/tmp"}],
         resources: {requests: {cpu: "1500m", memory: "1Gi"}, limits: {memory: "3Gi"}},
         securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: ["ALL"]}},
         volumeMounts: [{name: "app", mountPath: "/app", readOnly: true}, {name: "tmp", mountPath: "/tmp"}]}],
       volumes: [{name: "app", configMap: {name: $job}}, {name: "tmp", emptyDir: {sizeLimit: "256Mi"}}]}}}}' \
  --args -- "$@" | kubectl -n "$NS" create -f - >/dev/null

echo "等待压测 Pod 启动（可能要先开一台 CPU 节点，约 1 分钟）……"
for _ in $(seq 60); do
  PHASE=$(kubectl -n "$NS" get pods -l "job-name=$JOB" -o jsonpath='{.items[0].status.phase}' 2>/dev/null || true)
  [[ "$PHASE" =~ ^(Running|Succeeded|Failed)$ ]] && break
  sleep 5
done
kubectl -n "$NS" logs -f "job/$JOB" | tee "benchmark-${PROFILE}.log"
kubectl -n "$NS" wait --for=condition=complete "job/$JOB" --timeout=30s >/dev/null || { echo "压测没有正常完成"; exit 1; }
echo "完整结果保存在 benchmark-${PROFILE}.log"
