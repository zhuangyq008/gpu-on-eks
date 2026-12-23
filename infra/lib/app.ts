/**
 * 根据部署配置组装 CDK App。栈按依赖顺序加入：network → eks → serving → observability（可选）。
 */
import * as cdk from 'aws-cdk-lib';
import { DeploymentConfig } from './config';
import { EksStack } from './eks-stack';
import { NetworkStack } from './network-stack';
import { ObservabilityStack } from './observability-stack';
import { ServingStack } from './serving-stack';
import { Versions, loadVersions } from './versions';

export interface QwenVlStacks {
  readonly network: NetworkStack;
  readonly eks: EksStack;
  readonly serving: ServingStack;
  readonly observability?: ObservabilityStack;
}

export function stackNames(name: string): { network: string; eks: string; serving: string; observability: string } {
  return { network: `${name}-network`, eks: `${name}-eks`, serving: `${name}-serving`, observability: `${name}-observability` };
}

export function buildStacks(app: cdk.App, config: DeploymentConfig, versions: Versions = loadVersions()): QwenVlStacks {
  const env: cdk.Environment = { account: config.account, region: config.region };
  const names = stackNames(config.name);
  const network = new NetworkStack(app, names.network, {
    env,
    config,
    description: `Qwen-VL on EKS (${config.name}): VPC and endpoints`,
  });
  const eks = new EksStack(app, names.eks, {
    env,
    config,
    versions,
    vpc: network.vpc,
    description: `Qwen-VL on EKS (${config.name}): EKS cluster, system nodes, Karpenter IAM`,
  });
  const serving = new ServingStack(app, names.serving, {
    env,
    config,
    description: `Qwen-VL on EKS (${config.name}): model bucket and serving IAM`,
  });
  // Pod Identity 关联要在集群建好之后才能创建
  serving.addStackDependency(eks, 'Pod Identity 关联需要集群先存在');
  let observability: ObservabilityStack | undefined;
  if (config.advanced.observability.enabled) {
    observability = new ObservabilityStack(app, names.observability, {
      env,
      config,
      description: `Qwen-VL on EKS (${config.name}): logs, dashboard, alarms`,
    });
    observability.addStackDependency(eks, 'Pod Identity 关联需要集群先存在');
  }
  applyTags(app, config);
  return { network, eks, serving, observability };
}

function applyTags(app: cdk.App, config: DeploymentConfig): void {
  cdk.Tags.of(app).add('inferctl:deployment', config.name);
  for (const [key, value] of Object.entries(config.advanced.compliance.tags)) {
    cdk.Tags.of(app).add(key, value);
  }
}
