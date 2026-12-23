/** 一个 CloudWatch 面板，自上而下：现在好不好 → 扩容卡在哪 → 推理延迟 → GPU 和成本 → 冷启动 → 日志。 */
import * as cdk from 'aws-cdk-lib';
import * as cw from 'aws-cdk-lib/aws-cloudwatch';
import { Construct } from 'constructs';
import { DeploymentConfig } from './config';
import { MetricName, metric } from './observability-metrics';
import type { LogGroups } from './observability-stack';

const FULL = 24;
const HALF = 12;
const THIRD = 8;

const PHASES = [
  'schedule_s',
  'ec2_launch_s',
  'node_boot_s',
  'node_init_s',
  'image_pull_s',
  'cache_restore_s',
  'weight_load_s',
  'compile_s',
  'engine_init_s',
];

export function createDashboard(scope: Construct, config: DeploymentConfig, groups: LogGroups): cw.Dashboard {
  const dashboard = new cw.Dashboard(scope, 'Dashboard', {
    // 面板名在整个账号里唯一，不分 region：不带 region 的话，第二个 region 的同名部署会失败
    dashboardName: `${config.name}-${config.region}-inference`,
    defaultInterval: cdk.Duration.hours(3),
  });
  dashboard.addWidgets(...overview(config));
  dashboard.addWidgets(...scaling(config));
  dashboard.addWidgets(...latency(config));
  dashboard.addWidgets(...gpu(config));
  dashboard.addWidgets(...coldStart(config, groups));
  dashboard.addWidgets(...recentLogs(groups));
  return dashboard;
}

function overview(config: DeploymentConfig): cw.IWidget[] {
  const items: [string, MetricName][] = [
    ['就绪副本', 'ReplicasReady'],
    ['排队请求', 'RequestsWaiting'],
    ['E2E P95（秒）', 'E2eP95Seconds'],
    ['请求 / 分钟', 'RequestsPerMinute'],
    ['GPU 节点', 'GpuNodes'],
    ['GPU 成本（$/小时，估算）', 'GpuCostPerHour'],
  ];
  return items.map(
    ([title, name]) => new cw.SingleValueWidget({ title, metrics: [metric(config, name)], width: 4, height: 4 }),
  );
}

function graph(title: string, width: number, left: cw.IMetric[], right: cw.IMetric[] = []): cw.GraphWidget {
  return new cw.GraphWidget({ title, width, height: 6, left, right, leftYAxis: { min: 0 }, rightYAxis: { min: 0 } });
}

function scaling(config: DeploymentConfig): cw.IWidget[] {
  const perProfile = (name: MetricName, label: string): cw.IMetric[] =>
    config.gpu.profiles.map((p) => metric(config, name, { profile: p.name, label: `${label} ${p.name}` }));
  return [
    graph(
      '扩缩容：需求和副本（扩容卡在哪一层）',
      HALF,
      [...perProfile('ReplicasDesired', '期望'), ...perProfile('ReplicasReady', '就绪'), metric(config, 'UnschedulablePods', { label: '调度不上' })],
      [metric(config, 'RequestsRunning', { label: '处理中' }), metric(config, 'RequestsWaiting', { label: '排队' })],
    ),
    graph('容量问题：调度不上的副本、EC2 启动失败、到达上限', HALF, [
      metric(config, 'UnschedulablePods', { label: '调度不上的副本' }),
      metric(config, 'KarpenterLaunchFailures', { label: '没货导致的启动失败（最近 5 分钟）' }),
      metric(config, 'ReplicasAtMax', { label: '副本数到上限（1 = 是）' }),
      metric(config, 'AutoscalerDegraded', { label: 'KEDA 异常' }),
    ]),
  ];
}

function latency(config: DeploymentConfig): cw.IWidget[] {
  return [
    graph('延迟（秒，最近 5 分钟）', THIRD, [
      metric(config, 'E2eP95Seconds', { label: 'E2E P95' }),
      metric(config, 'E2eP50Seconds', { label: 'E2E P50' }),
      metric(config, 'TtftP95Seconds', { label: '首 token P95' }),
      metric(config, 'QueueTimeP95Seconds', { label: '排队 P95' }),
    ]),
    graph(
      '吞吐',
      THIRD,
      [metric(config, 'OutputTokensPerSecond', { label: '输出 token/s' })],
      [metric(config, 'RequestsPerMinute', { label: '请求/分钟' }), metric(config, 'ServerErrorsPerMinute', { label: '5xx/分钟' })],
    ),
    graph(
      'KV cache（最满的副本）和抢占',
      THIRD,
      [metric(config, 'KvCacheUsagePercent', { label: '使用率 %' })],
      [metric(config, 'PreemptionsPerMinute', { label: '抢占/分钟' })],
    ),
  ];
}

function gpu(config: DeploymentConfig): cw.IWidget[] {
  return [
    graph('GPU 利用率和显存（平均，%）', THIRD, [
      metric(config, 'GpuUtilizationPercent', { label: '利用率' }),
      metric(config, 'GpuMemoryUsedPercent', { label: '显存' }),
    ]),
    graph(
      'GPU 健康',
      THIRD,
      [metric(config, 'GpuTemperatureMaxCelsius', { label: '最高温度 °C' }), metric(config, 'GpuPowerWatts', { label: '平均功耗 W' })],
      [metric(config, 'GpuNodesUnhealthy', { label: '不健康的 GPU 节点' }), metric(config, 'ContainerRestarts', { stat: 'Sum', label: 'vLLM 重启' })],
    ),
    graph('GPU 成本（$/小时，Karpenter 按目录价估算，不是账单）', THIRD, [metric(config, 'GpuCostPerHour', { label: '$/小时' })]),
  ];
}

function coldStart(config: DeploymentConfig, groups: LogGroups): cw.IWidget[] {
  const group = groups.coldstart.logGroupName;
  return [
    new cw.GraphWidget({
      title: '冷启动总耗时（秒）',
      width: THIRD,
      height: 7,
      view: cw.GraphWidgetView.TIME_SERIES,
      left: [
        metric(config, 'ColdStartSeconds', { path: 'cold', minutes: 5, label: '新节点' }),
        metric(config, 'ColdStartSeconds', { path: 'warm', minutes: 5, label: '已有节点' }),
      ],
      leftYAxis: { min: 0 },
    }),
    new cw.LogQueryWidget({
      title: '最近的冷启动：每一段花了多久（秒）',
      width: 16,
      height: 7,
      logGroupNames: [group],
      queryLines: [
        `fields @timestamp, status, profile, path, instance_type, total_s, ${PHASES.map((p) => `phases.${p} as ${p.replace(/_s$/, '')}`).join(', ')}, reason`,
        'sort @timestamp desc',
        'limit 20',
      ],
    }),
  ];
}

function recentLogs(groups: LogGroups): cw.IWidget[] {
  return [
    new cw.LogQueryWidget({
      title: 'vLLM 报错',
      width: HALF,
      height: 6,
      logGroupNames: [groups.app.logGroupName],
      queryLines: ['fields @timestamp, pod, log', 'filter log like /(ERROR|Traceback|OutOfMemory|CUDA error)/', 'sort @timestamp desc', 'limit 50'],
    }),
    new cw.LogQueryWidget({
      title: 'Kubernetes 告警事件（EKS 只保留 1 小时，这里长期保存）',
      width: FULL - HALF,
      height: 6,
      logGroupNames: [groups.events.logGroupName],
      queryLines: ['fields @timestamp, reason, kind, name, message', 'filter type = "Warning"', 'sort @timestamp desc', 'limit 50'],
    }),
  ];
}
