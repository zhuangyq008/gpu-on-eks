import { execFileSync } from 'child_process';
import * as path from 'path';
import * as cdk from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { buildStacks } from '../lib/app';
import { DeploymentConfig } from '../lib/config';
import { alarmSpecs } from '../lib/observability-alarms';
import { METRICS, METRIC_NAMESPACE } from '../lib/observability-metrics';
import { DeepPartial, fixture, withOverrides } from './helpers';

const CLI_DIR = path.resolve(__dirname, '..', '..', 'cli');
const ON: DeepPartial<DeploymentConfig> = { advanced: { observability: { enabled: true } } };

function synth(overrides: DeepPartial<DeploymentConfig> = {}): Template {
  const config = withOverrides(withOverrides(fixture(), ON), overrides);
  const stack = buildStacks(new cdk.App(), config).observability;
  if (!stack) throw new Error('没有生成可观测性栈');
  return Template.fromStack(stack);
}

describe('可观测性栈', () => {
  const template = synth();

  test('旧配置没有这一项：不创建栈', () => {
    expect(buildStacks(new cdk.App(), fixture()).observability).toBeUndefined();
  });

  test('四个日志组都有保留期', () => {
    template.resourceCountIs('AWS::Logs::LogGroup', 4);
    for (const [kind, days] of Object.entries({ app: 14, platform: 14, events: 14, coldstart: 90 })) {
      template.hasResourceProperties('AWS::Logs::LogGroup', {
        LogGroupName: `/inferctl/qwen-vl/${kind}`,
        RetentionInDays: days,
      });
    }
  });

  test('采集组件只能写自己的日志组和一个指标命名空间', () => {
    const statements = Object.values(template.findResources('AWS::IAM::Policy')).flatMap(
      (r) => (r as { Properties: { PolicyDocument: { Statement: Record<string, unknown>[] } } }).Properties.PolicyDocument.Statement,
    );
    expect(statements).toHaveLength(3);
    for (const s of statements) {
      if (s.Resource === '*') {
        expect(s.Action).toBe('cloudwatch:PutMetricData');
        expect(s.Condition).toEqual({ StringEquals: { 'cloudwatch:namespace': METRIC_NAMESPACE } });
      }
    }
  });

  test('每个告警都发到 SNS；只有心跳把缺数据当成异常', () => {
    const alarms = Object.values(template.findResources('AWS::CloudWatch::Alarm')).map(
      (r) => (r as { Properties: Record<string, unknown> }).Properties,
    );
    expect(alarms).toHaveLength(alarmSpecs(fixture()).length);
    expect(alarms.every((a) => Array.isArray(a.AlarmActions) && a.AlarmActions.length === 1)).toBe(true);
    expect(alarms.filter((a) => a.TreatMissingData === 'breaching').map((a) => a.AlarmName)).toEqual(['qwen-vl-observer-down']);
  });

  test('心跳缺失的分钟按 0 计算，不依赖 CloudWatch 回看旧数据', () => {
    template.hasResourceProperties('AWS::CloudWatch::Alarm', {
      AlarmName: 'qwen-vl-observer-down',
      Metrics: Match.arrayWith([Match.objectLike({ Expression: 'FILL(m, 0)' })]),
    });
  });

  test('面板名带 region：它在整个账号里唯一，两个 region 的同名部署不能冲突', () => {
    template.hasResourceProperties('AWS::CloudWatch::Dashboard', { DashboardName: 'qwen-vl-ap-southeast-5-inference' });
  });

  test('延迟阈值可以配置', () => {
    synth({ advanced: { observability: { e2e_p95_seconds: 4 } } }).hasResourceProperties('AWS::CloudWatch::Alarm', {
      AlarmName: 'qwen-vl-latency',
      Threshold: 4,
    });
  });

  test('填了邮箱才建订阅；SNS 只放行本账号的 CloudWatch', () => {
    template.resourceCountIs('AWS::SNS::Subscription', 0);
    synth({ features: { alertEmail: 'ops@example.com' } }).hasResourceProperties('AWS::SNS::Subscription', {
      Protocol: 'email',
      Endpoint: 'ops@example.com',
    });
    template.hasResourceProperties('AWS::SNS::TopicPolicy', {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Principal: { Service: 'cloudwatch.amazonaws.com' },
            Condition: { StringEquals: { 'aws:SourceAccount': '123456789012' } },
          }),
        ]),
      },
    });
  });

  test('指标名和 observer 写入的一致', () => {
    const script = 'import sys,json; sys.path.insert(0, "inferctl/assets/observer"); import metrics; print(json.dumps(metrics.all_names()))';
    const names: unknown = JSON.parse(execFileSync('python3', ['-c', script], { cwd: CLI_DIR, encoding: 'utf-8' }));
    expect([...METRICS].sort()).toEqual(names);
  });
});
