/**
 * 可观测性栈（CloudWatch 模式）：日志组、SNS、告警、面板，以及采集组件的 Pod Identity 角色。
 *
 * 集群内的采集组件由 inferctl 用 kubectl 安装（cli/inferctl/observability.py）：
 * - Fluent Bit：平台组件和 vLLM 的容器日志 → app / platform 日志组
 * - observer：关键指标 → CloudWatch 自定义指标；K8s 事件和冷启动分段 → events / coldstart 日志组
 * 角色只能写这里列出的日志组和 Inferctl 指标命名空间。日志组由这个栈创建（有保留期），采集组件不能自己建。
 */
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as subscriptions from 'aws-cdk-lib/aws-sns-subscriptions';
import { Construct } from 'constructs';
import { DeploymentConfig } from './config';
import { createAlarms } from './observability-alarms';
import { createDashboard } from './observability-dashboard';
import { METRIC_NAMESPACE } from './observability-metrics';
import { podIdentityRole } from './pod-identity';

export const OBSERVABILITY_NAMESPACE = 'inferctl-observability';
export const FLUENT_BIT_SERVICE_ACCOUNT = 'fluent-bit';
export const OBSERVER_SERVICE_ACCOUNT = 'observer';

const LOG_KINDS = ['app', 'platform', 'events', 'coldstart'] as const;
export type LogKind = (typeof LOG_KINDS)[number];
export type LogGroups = Readonly<Record<LogKind, logs.LogGroup>>;

export interface ObservabilityStackProps extends cdk.StackProps {
  readonly config: DeploymentConfig;
}

export class ObservabilityStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: ObservabilityStackProps) {
    super(scope, id, props);
    const { config } = props;
    const groups = createLogGroups(this, config);
    const topic = createTopic(this, config);
    createAlarms(this, config, topic);
    const dashboard = createDashboard(this, config, groups);

    const fluentBit = podIdentityRole(this, 'FluentBitRole', {
      clusterName: config.name,
      namespace: OBSERVABILITY_NAMESPACE,
      serviceAccount: FLUENT_BIT_SERVICE_ACCOUNT,
      description: `Fluent Bit of ${config.name}: write container logs`,
    });
    allowWrite(fluentBit, [groups.app, groups.platform]);
    const observer = podIdentityRole(this, 'ObserverRole', {
      clusterName: config.name,
      namespace: OBSERVABILITY_NAMESPACE,
      serviceAccount: OBSERVER_SERVICE_ACCOUNT,
      description: `observer of ${config.name}: write metrics, events and cold start records`,
    });
    allowWrite(observer, [groups.events, groups.coldstart]);
    observer.addToPolicy(
      new iam.PolicyStatement({
        sid: 'PutMetricsInOneNamespace',
        actions: ['cloudwatch:PutMetricData'],
        // PutMetricData 不支持资源级限制，用命名空间条件收窄
        resources: ['*'],
        conditions: { StringEquals: { 'cloudwatch:namespace': METRIC_NAMESPACE } },
      }),
    );

    new cdk.CfnOutput(this, 'AlarmTopicArn', { value: topic.topicArn });
    new cdk.CfnOutput(this, 'DashboardUrl', {
      value: `https://${this.region}.console.aws.amazon.com/cloudwatch/home?region=${this.region}#dashboards/dashboard/${dashboard.dashboardName}`,
    });
    for (const kind of LOG_KINDS) {
      new cdk.CfnOutput(this, `LogGroup${kind}`, { value: groups[kind].logGroupName });
    }
  }
}

function createLogGroups(scope: Construct, config: DeploymentConfig): LogGroups {
  const days = config.advanced.observability.log_retention_days;
  const retention: Record<LogKind, number> = {
    app: days.app,
    platform: days.app,
    events: days.app,
    coldstart: days.coldstart,
  };
  const kmsKeyArn = config.advanced.compliance.kms_key_arn;
  const encryptionKey = kmsKeyArn ? kms.Key.fromKeyArn(scope, 'LogKey', kmsKeyArn) : undefined;
  const create = (kind: LogKind): logs.LogGroup =>
    new logs.LogGroup(scope, `Logs-${kind}`, {
      logGroupName: `/inferctl/${config.name}/${kind}`,
      retention: retention[kind] as logs.RetentionDays,
      encryptionKey,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
  return { app: create('app'), platform: create('platform'), events: create('events'), coldstart: create('coldstart') };
}

/** 告警内容只有指标名和阈值，不含业务数据；用 aws/sns 托管 key 加密的话，CloudWatch 告警发不出去 */
function createTopic(scope: Construct, config: DeploymentConfig): sns.Topic {
  const topic = new sns.Topic(scope, 'AlarmTopic', { displayName: `${config.name} alarms`, enforceSSL: true });
  // 显式的 topic policy 会替换默认策略：只放行本账号的 CloudWatch 告警
  topic.addToResourcePolicy(
    new iam.PolicyStatement({
      sid: 'AllowCloudWatchAlarms',
      principals: [new iam.ServicePrincipal('cloudwatch.amazonaws.com')],
      actions: ['sns:Publish'],
      resources: [topic.topicArn],
      conditions: { StringEquals: { 'aws:SourceAccount': config.account } },
    }),
  );
  if (config.features.alertEmail) {
    topic.addSubscription(new subscriptions.EmailSubscription(config.features.alertEmail));
  }
  return topic;
}

function allowWrite(role: iam.Role, groups: logs.LogGroup[]): void {
  role.addToPolicy(
    new iam.PolicyStatement({
      sid: 'WriteListedLogGroups',
      actions: ['logs:CreateLogStream', 'logs:PutLogEvents', 'logs:DescribeLogStreams'],
      resources: groups.map((g) => g.logGroupArn),
    }),
  );
}
