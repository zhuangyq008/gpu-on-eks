/**
 * observer 写入的自定义指标（名字和 cli/inferctl/assets/observer/metrics.py 一致，契约测试会对比）。
 * 维度只有部署名（和 GPU profile），不带 Pod 名：Pod 名一直在变，指标数量和费用会一直涨。
 */
import * as cdk from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import { DeploymentConfig } from './config';

export const METRIC_NAMESPACE = 'Inferctl';

export const METRICS = [
  'ObserverHeartbeat',
  'PrometheusUp',
  'ServiceDown',
  'ReplicasDesired',
  'ReplicasReady',
  'UnschedulablePods',
  'ReplicasAtMax',
  'SaturatedQueue',
  'ContainerRestarts',
  'AutoscalerDegraded',
  'GpuNodes',
  'GpuNodesUnhealthy',
  'SystemNodesNotReady',
  'RequestsRunning',
  'RequestsWaiting',
  'KvCacheUsagePercent',
  'TtftP50Seconds',
  'TtftP95Seconds',
  'E2eP50Seconds',
  'E2eP95Seconds',
  'QueueTimeP95Seconds',
  'RequestsPerMinute',
  'ServerErrorsPerMinute',
  'OutputTokensPerSecond',
  'PreemptionsPerMinute',
  'GpuUtilizationPercent',
  'GpuMemoryUsedPercent',
  'GpuTemperatureMaxCelsius',
  'GpuPowerWatts',
  'GpuCostPerHour',
  'KarpenterLaunchFailures',
  'ColdStartSeconds',
  'ColdStartStuck',
] as const;
export type MetricName = (typeof METRICS)[number];

export function metric(
  config: DeploymentConfig,
  name: MetricName,
  options: { stat?: string; label?: string; minutes?: number; profile?: string; path?: 'cold' | 'warm' } = {},
): cloudwatch.Metric {
  return new cloudwatch.Metric({
    namespace: METRIC_NAMESPACE,
    metricName: name,
    dimensionsMap: {
      Deployment: config.name,
      ...(options.profile ? { Profile: options.profile } : {}),
      ...(options.path ? { Path: options.path } : {}),
    },
    statistic: options.stat ?? 'Maximum',
    period: cdk.Duration.minutes(options.minutes ?? 1),
    label: options.label,
  });
}
