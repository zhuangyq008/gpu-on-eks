/** CloudWatch 告警 → SNS。描述写给值班的人看：发生了什么、先查哪里。 */
import * as cdk from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as actions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as sns from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { DeploymentConfig } from './config';
import { MetricName, metric } from './observability-metrics';

/** 冷启动基线是 3 分 38 秒，没有编译缓存时约 5 分半；超过 8 分钟说明某一段明显变慢 */
const COLD_START_SLOW_SECONDS = 480;

interface AlarmSpec {
  readonly id: string;
  readonly metric: MetricName;
  readonly threshold: number;
  /** 最近 of 个 1 分钟周期里有 minutes 个超过阈值就告警（不写 of 时两者相等） */
  readonly minutes: number;
  readonly of?: number;
  readonly description: string;
  readonly lessThan?: boolean;
  readonly missingIsBad?: boolean;
}

export function alarmSpecs(config: DeploymentConfig): AlarmSpec[] {
  const slaSeconds = config.advanced.observability.e2e_p95_seconds;
  return [
    {
      id: 'observer-down',
      metric: 'ObserverHeartbeat',
      threshold: 1,
      minutes: 5,
      lessThan: true,
      missingIsBad: true,
      description: 'P1 监控失明：observer 5 分钟没有上报，其他告警都不可信。查 inferctl-observability 命名空间里的 observer。',
    },
    {
      id: 'service-down',
      metric: 'ServiceDown',
      threshold: 1,
      minutes: 15,
      description: 'P1 推理服务不可用：需要副本，但 15 分钟没有任何就绪副本。常见原因：主力和回退机型都没货、配额不够、vLLM 启动失败。',
    },
    {
      id: 'prometheus-down',
      metric: 'PrometheusUp',
      threshold: 1,
      minutes: 5,
      lessThan: true,
      description: 'P1 扩缩容失明：查不到集群内 Prometheus，KEDA 会保持当前副本数，不会扩容。查 monitoring 命名空间。',
    },
    {
      id: 'autoscaler-degraded',
      metric: 'AutoscalerDegraded',
      threshold: 1,
      minutes: 5,
      description: 'P1 KEDA 的 ScaledObject 不正常，或者正在用 fallback 副本数。用 kubectl -n qwen-vl describe scaledobject 查看。',
    },
    {
      id: 'gpu-capacity',
      metric: 'UnschedulablePods',
      threshold: 1,
      minutes: 10,
      description: 'P2 有 vLLM 副本 10 分钟调度不上，通常是 GPU 机型没货（ICE）或配额不够。回退机型可能已经在服务，先看就绪副本数。',
    },
    {
      id: 'saturated',
      metric: 'SaturatedQueue',
      threshold: 1,
      minutes: 3,
      description: 'P1 副本数已经到上限，请求还在排队。确认配额后调大 gpu.maxReplicas。',
    },
    {
      id: 'latency',
      metric: 'E2eP95Seconds',
      threshold: slaSeconds,
      minutes: 5,
      description: `P1 端到端延迟 P95 超过 ${slaSeconds} 秒，持续 5 分钟。看面板的排队时间和 KV cache。`,
    },
    {
      id: 'server-errors',
      metric: 'ServerErrorsPerMinute',
      threshold: 1,
      minutes: 3,
      of: 5,
      description: 'P1 vLLM 返回 5xx。查 app 日志组。',
    },
    {
      id: 'kv-cache',
      metric: 'KvCacheUsagePercent',
      threshold: 90,
      minutes: 5,
      description: 'P2 KV cache 使用率超过 90%，请求会被抢占或排队。检查图片大小和 max_num_seqs。',
    },
    {
      id: 'gpu-unhealthy',
      metric: 'GpuNodesUnhealthy',
      threshold: 1,
      minutes: 5,
      description: 'P1 有 GPU 节点不健康（NotReady，或节点监控报告 GPU / 驱动错误）。用 kubectl describe node 查看 Conditions。',
    },
    {
      id: 'system-nodes',
      metric: 'SystemNodesNotReady',
      threshold: 1,
      minutes: 5,
      description: 'P1 系统节点 NotReady：Karpenter、KEDA、Prometheus 都跑在上面。',
    },
    {
      id: 'restarts',
      metric: 'ContainerRestarts',
      threshold: 1,
      minutes: 3,
      of: 15,
      description: 'P2 vLLM 容器 15 分钟内至少有 3 个时间点发生重启。查 app 日志组里的报错（显存不足、模型加载失败）。',
    },
    {
      id: 'coldstart-stuck',
      metric: 'ColdStartStuck',
      threshold: 1,
      minutes: 1,
      description: 'P2 有副本超过 15 分钟还没有就绪。卡在哪一步、原因是什么，见 coldstart 日志组。',
    },
    {
      id: 'coldstart-slow',
      metric: 'ColdStartSeconds',
      threshold: COLD_START_SLOW_SECONDS,
      minutes: 1,
      description: `P2 一次冷启动超过 ${COLD_START_SLOW_SECONDS / 60} 分钟（基线 3 分 38 秒）。各阶段耗时见 coldstart 日志组。`,
    },
  ];
}

/**
 * 心跳用 FILL 把缺失的分钟补成 0。只靠 treatMissingData=breaching 不够：CloudWatch 会往更早的数据点回看，
 * 实测停止上报 9 分钟都没有告警。整个窗口都没有数据时 FILL 没有输出，这时才由 breaching 兜底。
 */
function alarmMetric(config: DeploymentConfig, spec: AlarmSpec): cloudwatch.IMetric {
  const source = metric(config, spec.metric, { stat: spec.lessThan ? 'Minimum' : 'Maximum' });
  if (!spec.missingIsBad) return source;
  return new cloudwatch.MathExpression({
    expression: 'FILL(m, 0)',
    usingMetrics: { m: source },
    period: cdk.Duration.minutes(1),
    label: spec.metric,
  });
}

export function createAlarms(scope: Construct, config: DeploymentConfig, topic: sns.ITopic): cloudwatch.Alarm[] {
  const action = new actions.SnsAction(topic);
  return alarmSpecs(config).map((spec) => {
    const alarm = new cloudwatch.Alarm(scope, `Alarm-${spec.id}`, {
      alarmName: `${config.name}-${spec.id}`,
      alarmDescription: spec.description,
      metric: alarmMetric(config, spec),
      threshold: spec.threshold,
      evaluationPeriods: spec.of ?? spec.minutes,
      datapointsToAlarm: spec.minutes,
      comparisonOperator: spec.lessThan
        ? cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD
        : cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      // 没有流量时延迟类指标没有数据，不算异常；observer 自己不上报才算
      treatMissingData: spec.missingIsBad
        ? cloudwatch.TreatMissingData.BREACHING
        : cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    alarm.addAlarmAction(action);
    alarm.addOkAction(action);
    return alarm;
  });
}
