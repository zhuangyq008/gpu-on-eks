# 架构与使用手册（当前实现）

> 版本：v1.1 | 日期：2026-12-23 | 对应代码：`main` 分支
> 本文描述**已经实现**的架构和用法，大部分在 ap-southeast-5 验证过，没有实测的地方会注明。设计目标和取舍见 [01 方案设计](01-architecture-design.md)，测试数据见 [05 测试报告](05-test-report.md)。
> 文中命令默认部署名为 `qwen-vl`，region 用 CloudShell 当前的 region。执行前先设置：
> ```bash
> export KUBECONFIG=~/.inferctl/qwen-vl/kubeconfig          # 部署完成时 inferctl 会提示
> alias kubectl=~/.inferctl/bin/kubectl-v1.36.6              # 可选：用和部署时相同版本的 kubectl
> ```

---

## 0. 当前能力一览

| 能力 | 状态 | 说明 |
|---|---|---|
| CloudShell 交互式部署（4 个问题），断线续跑，用保存的配置更新 | ✅ | `./inferctl deploy`、`--resume`、`--update`（§5.1） |
| 网络、EKS、Karpenter、通用 CPU 节点池、GPU 节点池 | ✅ | CloudFormation 4 个栈（可观测性可选） + 客户端 helm / kubectl（§1） |
| 模型权重放进客户自己的 S3；来源可选 Hugging Face / ModelScope / 自己的 S3 / 自己上传 | ✅ | 一次性，之后自动跳过（§5.9） |
| vLLM 推理服务（每个 GPU 机型一个 Deployment） | ✅ | OpenAI 兼容 API，**目前只能在集群内访问，没有认证**（§5.2） |
| 按负载自动扩缩容 + 主力机型没货时自动回退 | ✅ | KEDA + Karpenter（§4） |
| 冷启动优化（NVMe、SOCI 并行拉取、S3 流式加载权重、S3 编译缓存） | ✅ | 新节点扩容约 3 分 40 秒（§3） |
| 客户的非 GPU 业务共用集群 | ✅ | 不加任何设置就落到通用 CPU 节点池（§4.7） |
| 客户 Web 应用对外提供服务：ALB Ingress / NLB + WAF；可选 ExternalDNS | ✅ 部署时可选 | §5.8 |
| HPA（metrics-server）、持久卷（EBS CSI + 加密的 gp3 默认 StorageClass） | ✅ | 始终安装，§5.8 |
| 推理 API 网关（API Key、限流、校验）、NetworkPolicy | ⏳ 计划中 | **推理 API 对集群外开放前必须完成**；生产清单见 [06](06-production-checklist.md) |
| 可观测性：CloudWatch 面板、14 个告警、日志、K8s 事件、冷启动分段记录 | ✅ | §6。Grafana 和请求级 trace 还没有 |
| 应用和 GPU 优先放在同一个 AZ（省跨 AZ 流量费） | ✅ 部署时可选 | §4.9。用 CPU 节点验证过，没有用 GPU 节点验证 |
| 换成其他开源模型或自己的权重 | 🔧 改配置即可；换模型后的推理未实测 | §5.9 |
| `status`、`test`、`scale`、`destroy` 等运维命令 | ⏳ 计划中 | 临时做法见 §5 |
| 部署时提问的「访问方式」和「异步通道 / Bedrock 溢出」 | ⏳ 已保存，基本不生效 | 网关阶段接入。目前只有「异步通道」会影响是否创建 sqs 接口终端节点 |

---

## 1. 总体架构

```mermaid
flowchart LR
  subgraph Client["客户端（CloudShell 或跳板机）"]
    Q[inferctl]
  end
  subgraph AWS["客户 AWS 账号 / 一个 region / 2 个 AZ"]
    CFN[CloudFormation<br/>network / eks / serving / observability 栈]
    S3[(S3 模型桶<br/>models/ 权重<br/>compile-cache/ 编译缓存)]
    CWL[CloudWatch<br/>面板、告警 → SNS、日志、指标]
    subgraph VPC["VPC（私有子网 + NAT + S3 网关终端节点 + 接口终端节点）"]
      subgraph EKS["EKS 1.36"]
        SYS["系统节点组 2 × m7g.large<br/>Karpenter、KEDA、Prometheus、CoreDNS<br/>observer、Fluent Bit"]
        GEN["通用 CPU 节点池（Karpenter）<br/>客户的非 GPU 业务"]
        GPU["GPU 节点池（Karpenter，每个机型一个）<br/>vLLM Pod"]
        SVC["Service qwen-vl:8000（ClusterIP）"]
      end
    end
    EC2[EC2 GPU / CPU 实例]
  end
  HF[模型来源<br/>Hugging Face / ModelScope<br/>或客户自己的 S3、自己上传]
  DH[Docker Hub]

  Q -- cdk deploy --> CFN
  Q -- helm / kubectl --> EKS
  Q -- 保存编译缓存 --> S3
  HF -- 权重同步 Job（一次性） --> S3
  S3 -- Run:ai Streamer 流式加载权重 --> GPU
  S3 -- initContainer 恢复编译缓存 --> GPU
  DH -- vLLM 镜像（SOCI 并行拉取） --> GPU
  SYS -- Karpenter 创建 / 回收节点 --> EC2
  SVC --> GPU
  EKS -.->|日志、指标、事件| CWL
```

### 1.1 资源清单

| 位置 | 内容 |
|---|---|
| CloudFormation `qwen-vl-network` | VPC（新建时）、2 个 AZ 的公有 / 私有子网、NAT、S3 网关终端节点、ecr.api / ecr.dkr / sts / eks-auth / sqs 接口终端节点、VPC Flow Logs |
| CloudFormation `qwen-vl-eks` | EKS 集群（控制面日志开启 api / audit / authenticator / scheduler；API 端点默认公网 + 私网，见 §7）、系统节点组（Bottlerocket、IMDSv2、EBS 加密）、5 个 add-on（vpc-cni、kube-proxy、coredns、eks-pod-identity-agent、eks-node-monitoring-agent）、Karpenter 的 IAM 角色和 Pod Identity、中断事件 SQS 队列 + EventBridge 规则、管理员 access entry |
| CloudFormation `qwen-vl-serving` | S3 模型桶（禁止公开访问、强制 TLS、加密、版本控制，**删栈时保留**）；vLLM 和权重同步 Job 的 Pod Identity 角色 |
| CloudFormation `qwen-vl-observability`（可选，新部署默认启用） | 4 个日志组、CloudWatch 面板、14 个告警、SNS 主题；Fluent Bit 和 observer 的 Pod Identity 角色 |
| Helm（kube-system） | Karpenter 1.15.1 |
| Helm（monitoring） | kube-prometheus-stack 92.17.1 精简版：Prometheus（保留 6 小时）、kube-state-metrics、operator |
| Helm（keda） | KEDA 2.21.0 |
| EKS 托管 add-on（集群插件） | metrics-server、aws-ebs-csi-driver（Pod Identity）；选了 ExternalDNS 时还有 external-dns（Pod Identity，权限只限所选的托管区域） |
| Helm（kube-system，选了 Web 应用入口时） | AWS Load Balancer Controller 3.6.2（2 副本、PDB，跑在系统节点；IAM 在 EKS 栈里，以上游策略为基础按 region / 账号 / VPC 收紧）；WAF WebACL 在 EKS 栈里 |
| K8s（集群级，插件） | 默认 StorageClass `gp3`（加密）；选了 Web 应用入口时有 IngressClass `alb` |
| K8s（集群级） | EC2NodeClass `general`、`gpu`；NodePool `general`、`gpu-<profile>`；启用同 AZ 模式时还有 `general-near-gpu` |
| K8s（命名空间 `inferctl-observability`，启用可观测性时） | Fluent Bit（DaemonSet）、observer（Deployment）、dcgm-exporter（只在 GPU 节点）；另外在 `monitoring` 里有 Karpenter 和 GPU 指标的 ServiceMonitor / PodMonitor |
| K8s（命名空间 `qwen-vl`） | Deployment `vllm-<profile>`、Service `qwen-vl`、ScaledObject `vllm-<profile>`、PodMonitor `vllm`、权重同步 Job、编译缓存恢复脚本 ConfigMap |
| 客户端 `~/.inferctl/qwen-vl/` | 部署配置 `config.json`、进度 `state.json`、kubeconfig、Helm values（只有本人可读写）。**这是更新和续跑用的唯一一份配置，请备份**（§5.1） |

所有版本都锁定在仓库根目录的 `versions.json`：工具和 chart 带 sha256，vLLM 镜像按 digest，默认模型按 revision。用哪个模型在部署配置里选（§5.9）。

### 1.2 节点分层

| 节点 | 管理方式 | 机型 | 污点 | 运行什么 |
|---|---|---|---|---|
| 系统节点 | EKS 托管节点组，固定 2 台（每个 AZ 1 台） | m7g.large（Graviton） | `CriticalAddonsOnly` | Karpenter、KEDA、Prometheus、CoreDNS、metrics-server、EBS CSI 控制器、AWS Load Balancer Controller、ExternalDNS、observer、Fluent Bit 等插件 |
| 通用 CPU 节点 | Karpenter NodePool `general`（启用同 AZ 模式时还有 `general-near-gpu`） | c / m / r 系列第 6 代及以上，x86，按需实例，vCPU 合计上限 200（同 AZ 模式下两个池各 200） | 无 | **客户的非 GPU 业务**、权重同步 Job |
| GPU 节点 | Karpenter NodePool `gpu-<profile>`，每个 GPU profile 一个 | 见 §4.2 | `nvidia.com/gpu` | vLLM，以及每节点一个的采集组件（Fluent Bit、dcgm-exporter） |

### 1.3 推理服务

- 每个 GPU profile 一个 Deployment（`vllm-g7e-1gpu`、`vllm-g6-tp2`），所有 profile 共用一个 Service `qwen-vl.qwen-vl.svc:8000`，所以回退副本扩出来后会直接分担流量。
- **共用 Service 的代价**：一个请求会随机落到任意一个 profile 的副本上，所以**客户端要按所有 profile 中最小的上限来发请求**。按下表，当前是 8K 上下文、每请求 2 张图。超出回退机型上限的请求，落到回退副本上会返回 400。
- vLLM 从 S3 流式加载权重（`--load-format=runai_streamer`），启动过程不访问 Hugging Face 等模型站点（`HF_HUB_OFFLINE=1`）。
- 每个 profile 有自己的参数上限：

  | profile | 上下文 | 最大并发序列 | 每请求图片数 |
  |---|---|---|---|
  | g7e-1gpu | 32K | 128 | 4 |
  | g6-tp2 | 8K | 16 | 2 |

  g6-tp2 的上限更小，是因为 L4 显存小。
- 优雅下线：先 `preStop` 等 15 s，让流量摘掉，再用剩下的最多 165 s 处理完正在进行的请求（合计 `terminationGracePeriodSeconds: 180`）。
- 滚动更新时不会多开副本（`maxSurge: 0`），因为多开一个副本就要多一台 GPU 节点。代价是：更新期间每次先停一个副本，minReplicas = 1 时服务会中断，minReplicas = 2 时容量减半。

---

## 2. 请求路径

| 阶段 | 路径 |
|---|---|
| 当前 | 集群内的客户端 → Service `qwen-vl:8000` → 任意一个就绪的 vLLM Pod（kube-proxy 随机分发，不感知各副本的负载） |
| 计划（网关阶段） | 客户端 → internal ALB（或公网 HTTPS） → 网关（API Key 鉴权、限流、请求大小和图片像素校验） → vLLM；NetworkPolicy 只放行网关 |

> 在网关上线之前，**不要**把 Service 改成 LoadBalancer 或者通过 Ingress 暴露出去：vLLM 本身没有认证。

---

## 3. 冷启动全流程

「冷启动」指从需要一个新副本开始，到这个副本能接流量为止。最慢的情况是「新节点」：GPU 节点要现拉，镜像也要现拉。

### 3.1 一次扩容的完整链路（新节点，实测 3 分 38 秒）

```mermaid
sequenceDiagram
  autonumber
  participant P as Prometheus
  participant K as KEDA / HPA
  participant KP as Karpenter
  participant EC2 as EC2
  participant N as GPU 节点
  participant S3 as S3 模型桶
  P->>K: vLLM 负载（每 5 s 抓取）
  K->>K: 超过阈值，扩容（不设稳定窗口）
  K->>KP: 新 Pod 调度不上（没有空闲 GPU）
  KP->>EC2: 按 NodePool weight 选机型，CreateFleet
  EC2->>N: 启动 Bottlerocket，NVMe 组 RAID0，注册到集群
  N->>N: SOCI 并行拉取、解压 vLLM 镜像（9.2 GB）
  N->>S3: initContainer 恢复编译缓存（34 MB）
  N->>S3: vLLM 流式加载权重（37.5 GB）
  N->>N: 引擎初始化（命中编译缓存）、KV cache、CUDA graph
  N-->>K: readiness 通过，Service 开始转发流量
```

| # | 阶段 | 由谁完成 | 怎么优化的 | 实测（优化前 → 优化后） |
|---|---|---|---|---|
| 1 | 扩容决策 | KEDA 查询集群内 Prometheus | vLLM 指标每 5 s 抓取一次；扩容不设稳定窗口 | 秒级（按负载扩容尚未压测；回退判定见 §4.4） |
| 2 | 调度、建节点 | Karpenter 直接调 EC2 Fleet，不经过 ASG | 多个 GPU 机型按 weight 依次尝试 | 42 s → 37 s（从副本数变化到节点就绪） |
| 3 | 拉镜像 | Bottlerocket 的 SOCI snapshotter | 镜像层落到本地 NVMe（RAID0）；20 路并行下载、16 MB 分块、4 路解压 | 89 s → **52 s** |
| 4 | 恢复编译缓存 + 启动容器 | initContainer（用的就是 vLLM 镜像，不多拉镜像） | torch.compile / Triton 产物从 S3 下载，只读 | — → 9 s（恢复 3 s + 启动容器 6 s） |
| 5 | 进程启动 + 权重 | vLLM + Run:ai Model Streamer | 权重放在同 region 的 S3，经网关终端节点读取，16 路并发 | 93 s → 84 s（其中权重 37 s） |
| 6 | 引擎初始化 + 接流量 | vLLM；readiness probe（每 5 s）→ Service | 命中编译缓存：torch.compile 31 s → 0.5 s，首次 profiling（kernel JIT）60 s → 0.7 s | 139 s → **36 s**（引擎初始化 25 s + API 启动和 readiness 11 s） |
| | **合计** | | | **6 分 02 秒 → 3 分 38 秒** |

各段按 Kubernetes 和 vLLM 记录的时间戳计算，精度 1 秒。

**保温节点**：缩容后，空闲的 GPU 节点会保留 10 分钟（§4.5）。这段时间里再扩容，第 2、3 步为 0，约 2 分钟就能接流量。这是按「同一个 Pod 内重启容器、编译缓存还在」实测 2 分 07 秒估算的。

### 3.2 编译缓存的生命周期

1. **首次部署**：第一个副本从头编译（多 90 s 左右）。`serving` 阶段等到它就绪后，inferctl 用部署者自己的凭证，把它的缓存打包上传到 `s3://<模型桶>/compile-cache/<profile>/<key>/`。
2. **之后每个新副本**：initContainer 先把缓存恢复到本地，vLLM 直接加载。
3. **key** 由镜像 digest、模型 revision、profile 和 vLLM 参数一起计算。升级 vLLM、换模型、改参数（例如 `max_model_len`）都会得到新的 key。新 key 的第一个副本会重新编译，下次 `--update` 时再保存。
4. **回退机型的缓存**：只有部署时回退机型恰好有就绪副本，才会保存它的缓存。否则回退副本第一次扩出时会冷编译（多约 90 s），等下次 `--update` 时再补上。
5. **安全**：缓存里有生成的代码。vLLM 对它**只读**；上传前检查压缩包（只能是普通文件和目录，不能指向目录外，数量和大小都有上限），并且只在不存在时才写入（条件写）；恢复时用同样的规则。任何一步失败都会退回冷编译，不会挡住启动。要清掉缓存，删除 `compile-cache/<profile>/` 下的对象即可。

### 3.3 还能怎么继续压缩

离新节点 3 分钟的目标还差约 40 s：
- 进程启动约 47 s，其中多模态预处理预热 16 s；
- 拉镜像 52 s：可以改从区域内的 ECR 拉，或者预缓存到 EBS 快照；
- 权重 37 s：g7e 的网络是 50 Gbps，预计会更快。

见 [05 §6.3](05-test-report.md#63-离目标还差多少)。

---

## 4. 弹性伸缩：KEDA + Karpenter

### 4.1 两层伸缩

```mermaid
flowchart LR
  M[vLLM 指标<br/>running + waiting] --> KEDA
  U[主力 Pod 调度不上<br/>kube-state-metrics] --> KEDA
  KEDA -->|设置副本数| HPA --> D[Deployment vllm-&lt;profile&gt;]
  D -->|新 Pod 调度不上| KP[Karpenter]
  KP -->|按 NodePool 拉起 / 回收 GPU 节点| EC2
```

- **Pod 层（KEDA → HPA）**：决定每个 profile 要几个副本。KEDA 只看 vLLM 自己的负载指标，不看 GPU 利用率：低负载时 GPU 利用率也可能很高，反映不出真实的饱和度。
- **节点层（Karpenter）**：Pod 调度不上时，按 NodePool 的机型、AZ、上限拉起节点；节点空了以后回收。Karpenter 直接调 EC2，不经过 Auto Scaling Group。
- 两层都由 inferctl 生成配置，客户不需要手写 YAML。

### 4.2 GPU profile 和 NodePool

| profile | 机型 | 每副本 GPU | 每节点副本 | NodePool weight | 可用 AZ（马来西亚） | 容量类型 |
|---|---|---|---|---|---|---|
| g7e-1gpu（主力） | g7e.2xlarge / g7e.4xlarge | 1 | 1 | 100 | apse5-az2 | 按需 |
| g6-tp2（回退） | g6.12xlarge（4×L4） | 2（TP=2） | 2 | 10 | apse5-az1、apse5-az2 | 按需 |

**Spot**（`advanced.capacity.gpu_spot`，默认 `off`）

| 值 | 行为 | 适合 |
|---|---|---|
| `off` | 只用按需 | 生产 |
| `fallback` | 按需优先。按需没货时，**同一个机型马上改用 Spot**，不用等 3 分钟再换机型 | 测试；容量紧张、能接受偶尔中断的场景 |
| `prefer` | 优先用 Spot，没有再用按需 | 只适合测试、能重试的离线任务 |

- **Spot 随时可能被收回，只提前 2 分钟通知**。新副本冷启动要 4 分钟左右，只有 1 个副本时服务会中断；正在处理的请求如果超过 2 分钟也会失败。
- **Spot 也可能没货**，而且有单独的配额（G/VT Spot，Service Quotas `L-3819A6DF`），默认很小。启用后环境检查会检查这个配额。想先看容量，可以用 `aws ec2 get-spot-placement-scores` 查各 AZ 的评分（1~10，只是参考）。
- 第一次启用时，会在账号里创建服务关联角色 `AWSServiceRoleForEC2Spot`（需要 `iam:CreateServiceLinkedRole` 权限）。它是账号级的，删除部署后仍会保留。
- `fallback` 会给每个机型多建一个节点池 `gpu-<profile>-spot`，两个池各有一份 GPU 上限，合计是平时的 2 倍。副本数仍然不超过 maxReplicas，多出来的节点只会短暂出现。按需恢复有货后，已经在 Spot 上的副本不会自动换回来。
- 改了以后运行 `--update` 生效，正在运行的按需副本不受影响。从 `fallback` / `prefer` 改回 `off` 时，Spot 上的副本会被替换。

> **容量预留（ODCR）**：NodePool 的容量类型里允许了 `reserved`，但 EC2NodeClass 还没有配置容量预留选择器（`capacityReservationSelectorTerms`），**所以 Karpenter 目前不会主动指定或优先使用 ODCR**。open 类型的 ODCR 能不能被 EC2 自动套用，没有验证。购买 ODCR 之前请先确认这项支持已经上线（计划中）。

- GPU 节点的容器镜像和 Pod 临时存储（emptyDir）都在本地 NVMe 实例存储上，由 Nitro 硬件加密，**不受客户 CMK 约束**；EBS 数据盘仍按配置加密。有「落盘数据都要用 CMK」合规要求的客户，需要评估这一点。
- profile 在部署时按当前 region 的供货情况自动选择，锁定在 `cli/inferctl/catalog.py`。别的 region 可能还有 g6e-1gpu（L40S）。
- **GPU 上限**：每个 NodePool 的 `limits.nvidia.com/gpu` = 跑满 maxReplicas 需要的 GPU 数。例如 maxReplicas = 8 时，g7e 上限是 8 卡，g6-tp2 上限是 16 卡（4 台节点）。指标异常时副本数也不会超过 maxReplicas。Karpenter 的上限是最终一致的，同时拉起多台节点时可能短暂多出一台。
- 回收策略：`consolidationPolicy: WhenEmpty`，**只回收空节点，不会为了装箱驱逐正在推理的 Pod**。
- **节点到期**：节点最长存活 30 天（`expireAfter: 720h`），到期后 Karpenter 强制替换，以便更新 AMI。同一批拉起的节点会差不多同时到期，副本可能一起被重建，新节点上要重新冷启动，也可能遇到 ICE。目前没有为 vLLM 配置 PodDisruptionBudget，生产环境建议在低峰期主动滚动替换（计划中）。

### 4.3 主力机型：按负载扩缩容

| 触发器 | 指标 | 每副本阈值（默认） |
|---|---|---|
| 负载 | `vllm:num_requests_running + vllm:num_requests_waiting`（所有副本求和） | `target_utilization × C_sla` = 0.65 × 32 ≈ **21** |
| 排队 | 过去 1 分钟里 `vllm:num_requests_waiting`（所有副本求和）的最大值 | **4** |

- 阈值都是「每副本平均值」：目标副本数 = ⌈指标 ÷ 阈值⌉。两个触发器取较大者，范围在 `minReplicas` 和 `maxReplicas` 之间。例如负载为 50 时要 3 个副本；1 分钟内最多排队 9 个时，排队触发器要 3 个副本。
- **扩得快**：不设稳定窗口，每 30 s 最多扩 100% 或 +4 个，取两者较大者。
- **缩得慢**：稳定窗口 15 分钟，之后每 5 分钟最多缩 1 个副本，因为每次冷启动都很贵。
- **指标查不到时**（Prometheus 故障）：连续失败 3 次后启用 fallback，保持当前副本数，不会缩到最小值（`fallback: currentReplicasIfHigher`）。测试中 Prometheus 刚启动时触发过，KEDA 日志里有 `Suppressing error, using fallback metrics`。
- `C_sla` 是单副本在 SLA 内能承受的并发数。现在用的是**占位值**（g7e 32、g6-tp2 8），要压测后写入 `advanced.scaling.c_sla`（§4.8）。

### 4.4 主力机型没货时：自动回退（接力）

马来西亚的 g7e 只在一个 AZ 有，经常出现容量不足（ICE）。回退由两层共同完成：

1. **Pod 层**：回退 profile 的 ScaledObject 平时副本数是 0。它的触发器是「主力 profile 里创建超过 180 s 还**调度不上**的 Pod 数」，按 1:1 扩出回退副本。
   - 判断的是「调度不上」，不是「Pending」：镜像拉取期间 Pod 也处于 Pending，正常扩容不应该触发回退。有容量时，Karpenter 约 40 s 就能让 Pod 调度上，远小于 180 s。
2. **节点层**：回退副本有自己的 NodePool（g6.12xlarge，两个 AZ），Karpenter 直接拉起。
3. **主力恢复后**：调度不上的 Pod 数归零，回退副本再保留 10 分钟（`cooldownPeriod: 600`，让主力新副本有时间完成冷启动）才缩回 0，节点空闲 10 分钟后被回收。
4. **3 个以上 profile 时按顺序接力**：第二个看主力，第三个看第二个。只有上一级也没货才会轮到下一级，不会同时扩出好几种机型。

实测：回退副本数被设为 1 之后，新节点上的副本约 3 分 40 秒 Ready（优化后，[05 §6.1](05-test-report.md#61-新节点冷启动扩容触发--新节点上的副本-ready)）。加上 180 s 的判定时间和约 30 s 的指标延迟，主力没货时**约 7 分钟**后有回退副本在服务（[05 §5.2](05-test-report.md#52-keda-自动扩出回退副本)）。

**回退期间的负载**：按负载扩容的触发器只挂在主力 profile 上，阈值用的是主力的 `C_sla`。回退副本数只跟着「调度不上的主力 Pod 数」走，所以回退期间：
- 每个回退副本实际承担的并发可能超过它的能力（g6-tp2 在 8K 上下文下约 9 路），多出的请求会在 vLLM 里排队；
- 排队会让主力的目标副本数继续上升，这些新的主力 Pod 同样调度不上，于是又按 1:1 扩出回退副本。所以容量最终会跟上，但会慢一拍。

> **成本上限**：主力和回退各自最多 maxReplicas 个副本，同时打满时成本是两者之和。

### 4.5 缩容和保温

| 层 | 行为 | 时间 |
|---|---|---|
| 主力副本 | 15 分钟稳定窗口，之后每 5 分钟缩 1 个，不低于 minReplicas | 慢 |
| 回退副本 | 主力恢复后保留 10 分钟，再缩到 0 | 10 分钟 |
| GPU 节点 | 节点空了以后保留 `warm_node_minutes`（默认 10 分钟），这段时间内再扩容约 2 分钟就能服务（保温） | 10 分钟 |
| 节点终止 | EC2 进入 `shutting-down` 后就停止计费。g6.12xlarge 要 7~8 分钟才完全终止，期间 NodeClaim 还会显示 | — |

### 4.6 配额和副本数上限

- 部署时会按当前 G/VT 配额计算副本数上限，客户选的 maxReplicas 不会超过它。**但这个上限是按主力机型算的**：主力 g7e.2xlarge 每副本 8 vCPU，回退 g6-tp2 每副本 24 vCPU（g6.12xlarge 48 vCPU，跑 2 个副本）。环境检查和提问时会提示回退机型在现有配额下能跑几个副本。回退打满 maxReplicas 时，需要的 G/VT 配额是主力的 3 倍。按「maxReplicas × 24 vCPU」准备配额，回退时才不会被配额卡住。
- **配额和其他业务共享**：账号里其他 G/VT 实例占用的配额，在扩容时同样会让 Karpenter 拿不到实例。Karpenter 会报 `InsufficientCapacity` 或配额错误，排查方法见 §6.3。

### 4.7 通用 CPU 节点池（客户的非 GPU 业务）

- **用法**：像在普通集群里一样 `kubectl apply`，不需要 nodeSelector 或 toleration。Karpenter 按 Pod 的 requests 拉起合适的 c / m / r 实例：实测 37 s 就绪，删除业务后约 2 分钟回收节点。
- **建议**：
  - 一定要写 `resources.requests`：Karpenter 按 requests 选机型和装箱。
  - 这个节点池会把负载低的节点上的 Pod 挪走、合并节点（`WhenEmptyOrUnderutilized`，空闲 1 分钟后开始）。对中断敏感的业务，请配置 PodDisruptionBudget，或者给 Pod 加上 annotation `karpenter.sh/do-not-disrupt: "true"`。
  - 默认只用 x86 按需实例。确认业务镜像支持 arm64 后，可以在高级配置 `general_nodes.arch` 里加上 `arm64`（Graviton 更便宜）。能容忍中断的业务，可以在 `general_nodes.capacity_types` 里加上 `spot`。
  - vCPU 合计上限 200（`general_nodes.cpu_limit`），用来防止成本失控。
- 业务 Pod 不会落到 GPU 节点（`nvidia.com/gpu` 污点）和系统节点（`CriticalAddonsOnly` 污点）上。

### 4.8 可以调的参数

用 `--set 键=值` 修改，可以写多次。工具会先校验，列出「旧值 → 新值」，确认后保存并更新，改之前的配置留在 `config.json.bak`：

```bash
./inferctl deploy --name qwen-vl --update --set gpu.minReplicas=2 --set gpu.maxReplicas=4   # 副本数
./inferctl deploy --name qwen-vl --update --set observability.e2e_p95_seconds=5            # 延迟告警阈值
./inferctl deploy --name qwen-vl --update --set network.az_affinity=prefer-gpu-az          # 应用和 GPU 同 AZ
./inferctl deploy --name qwen-vl --update --set capacity.gpu_spot=fallback                 # 没货时用 Spot
./inferctl deploy --name qwen-vl --update --set features.alertEmail=ops@example.com        # 告警邮箱
./inferctl deploy --name qwen-vl --update --set scaling.c_sla.g7e-1gpu=40                  # 某个机型的并发
./inferctl deploy --name qwen-vl --update --set observability.extra_log_namespaces=app1,app2   # 列表用逗号分隔
```

- 键就是下表「位置」一列的名字，去掉开头的 `advanced.`。清空一项用 `null`。
- 自动化时加 `--approve`，不再询问。
- 会重启 vLLM、替换节点的，确认时会提示。**会永久删除日志、断开公网端点或增加外部管理员的，要手动输入 `y`**，直接回车不会执行。调大 `gpu.maxReplicas` 时会检查 G/VT 配额，不够只提醒，不阻止。
- `config.json.bak` 只保留上一次的配置，重要的修改前请自己再备份一份。
- **改了会重建集群的会被拒绝**，例如 VPC 网段、加密密钥；还没有实现的配置项也会被拒绝。
- 直接编辑 `~/.inferctl/qwen-vl/config.json` 再运行 `--update` 也可以，效果一样。

| 参数 | 位置 | 默认 | 作用 |
|---|---|---|---|
| 副本范围 | `gpu.minReplicas` / `gpu.maxReplicas` | 部署时回答 | 主力的常驻副本数和上限；回退的上限也是 maxReplicas；NodePool 的 GPU 上限随之变化 |
| AZ 放置 | `advanced.network.az_affinity` | `spread` | 见 §4.9 |
| 目标利用率 | `advanced.scaling.target_utilization` | 0.65 | 越小越早扩容：buffer 越大，冷启动越不容易打破 SLA，成本越高 |
| 单副本 SLA 并发 | `advanced.scaling.c_sla.<profile>` | 占位值 | **压测后必填**，例如 `{"g7e-1gpu": 40}`。目前只有主力 profile 的值会用来算阈值（§4.4） |
| 排队阈值 | `advanced.scaling.waiting_threshold` | 4 | 每副本平均排队数：目标副本数 = ⌈1 分钟内最大排队数 ÷ 阈值⌉ |
| 保温时长 | `advanced.scaling.warm_node_minutes` | 10 | 空闲 GPU 节点保留多久 |
| GPU 用不用 Spot | `advanced.capacity.gpu_spot` | `off` | 见 §4.2 |
| 模型和权重来源 | `advanced.model` | Hugging Face 上的默认模型 | 见 §5.9。改了会滚动重启 vLLM |
| 推理参数 | `advanced.serving.max_model_len` / `max_num_seqs` / `max_images_per_request` / `gpu_memory_utilization` | 32768 / 128 / 4 / 0.92 | 前三项和 profile 的上限取较小者。改了会滚动重启 vLLM（§1.3 的中断说明），编译缓存的 key 也会变 |

> 高级配置里其他的项，**当前版本还没有接入，填了也不生效**：`kv_cache_threshold`、`schedule`、`max_image_pixels`、`capacity.extra_fallback_types`、`observability.amp`、`image.*`。见 [03 §3.3](03-deployment-parameters.md#33-高级配置configyaml全部可选不写就用默认值)。

### 4.9 AZ 放置：分散，还是应用和 GPU 放在一起

**AZ 是怎么来的**：部署时自动选 2 个 AZ，优先选 GPU 机型最齐的（[03 §4](03-deployment-parameters.md#4-az-选择固定-2-个)）。EKS 控制面、系统节点和通用节点用两个 AZ，GPU 节点用有对应机型的 AZ。在马来西亚，g7e 只在 apse5-az2，g6.12xlarge 两个 AZ 都有。

**两种模式**（部署时会问，也可以改 `advanced.network.az_affinity`）

| 模式 | 应用和 GPU 放在哪 | 适合 |
|---|---|---|
| `spread`（默认） | 尽量分散在两个 AZ | 可用性优先 |
| `prefer-gpu-az` | 优先都放在主力 GPU 所在的 AZ，没有容量时用另一个 AZ | 应用和模型之间流量大，想省跨 AZ 流量费 |

`prefer-gpu-az` 做了两件事：
- **客户应用**：多一个只在首选 AZ 的通用节点池 `general-near-gpu`，权重更高，新节点先从这里开。应用不用改 YAML。
- **vLLM**：优先调度到首选 AZ，不再按 AZ 打散。回退机型也优先放在这个 AZ。

**要知道的**
- **是「优先」，不保证 100% 同 AZ**。没有提供「只用一个 AZ」的选项：GPU 经常没货，锁死一个 AZ 会让扩容和回退失效。
- **已经在运行的应用不会被搬走**，只影响新开的节点。`general` 里有空位的旧节点仍然可能接新 Pod。要搬过去，在低峰期 `kubectl rollout restart` 应用，再让 Karpenter 回收空节点。某个应用一定要在首选 AZ，就给它加上 `nodeSelector: {topology.k8s.aws/zone-id: apse5-az2}`。
- **这个 AZ 出故障时影响更大**：大部分应用和 GPU 副本会一起中断，要等在另一个 AZ 重建。重要的应用请自己加 `topologySpreadConstraints` 分散。
- **应用节点的 vCPU 合计上限变成 2 倍**：两个池各自都有完整的 `general_nodes.cpu_limit`（默认 200），这样首选 AZ 出故障时，另一个 AZ 才接得住全部应用。要控制成本上限，把 `cpu_limit` 相应调小。
- 在已有部署上打开时，vLLM 会滚动重启一次（§1.3）。改回 `spread` 时，`general-near-gpu` 上的 Pod 会被驱逐，重新调度。
- **没有用 Service 的同 AZ 路由**（`trafficDistribution: PreferSameZone`）：扩容出来的 GPU 副本如果落在另一个 AZ，同 AZ 路由会让它收不到请求，GPU 白白闲着。

**能省多少**：跨 AZ 流量是 $0.01/GB，出入各计一次，合计 $0.02/GB。例如每月 100 万张图、每张 2 MB，约 2 TB，全部跨 AZ 也只有约 $40/月，远小于 GPU 费用。流量大的通常是应用和数据库、Kafka 之间，**它们也要放在同一个 AZ 才真正省钱**。

其他会产生跨 AZ 流量的地方：
- 默认只有 1 个 NAT，另一个 AZ 访问公网会跨 AZ。设 `network.nat_gateways: 2` 可以避免，每月多约 $37；已有 VPC 上修改前请先评估出口 IP 的变化。
- 访问 S3 走网关终端节点，没有跨 AZ 费用。

---

## 5. 使用手册

### 5.1 部署、续跑、更新

**获取工具**：下面两种方式都可以。

- **`git clone`**：直接运行就行。首次运行会自动装编译工具并编译 CDK，依赖约 300 MB。
- **交付包**：带编译好的 CDK，依赖约 215 MB，不需要访问 git 仓库。在一台装了 Node.js 和 GNU tar 的开发机上打包（先提交所有改动：`git archive` 打包的是已提交的内容，`infra/dist` 却是从工作区编译的，两者要一致）：

```bash
cd gpu-on-eks/infra && npm ci && npm run build && cd ..
git archive --format=tar --prefix=gpu-on-eks/ HEAD > ../gpu-on-eks.tar         # 只打包 git 里的文件
tar rf ../gpu-on-eks.tar --transform 's,^,gpu-on-eks/,' infra/dist              # 再加上编译好的 CDK
gzip ../gpu-on-eks.tar                                                          # 得到 gpu-on-eks.tar.gz（约 320 KB）
```

不要直接 `tar` 整个工作目录：`infra/cdk.out/`、`cdk.context.json` 里有执行 synth 的账号信息，还会带上测试覆盖率和缓存文件。

然后在 CloudShell 里用 **Actions → Upload file** 上传 `gpu-on-eks.tar.gz`，再 `tar xzf gpu-on-eks.tar.gz`。

```bash
cd gpu-on-eks
./inferctl preflight                  # 只做环境检查（只读）
./inferctl deploy                     # 环境检查 + 4 个问题 + 确认 → 部署（首次约 30~40 分钟，含权重同步）
./inferctl deploy --resume            # 断线或失败后，从中断的阶段继续，不再提问
./inferctl deploy --update            # 用保存的配置重新执行所有阶段（升级交付包、改参数后使用）
export KUBECONFIG=~/.inferctl/qwen-vl/kubeconfig
```

- **磁盘空间**：CloudShell 的主目录只有 1 GB。`inferctl` 自己的文件（kubectl、helm、chart、配置）约占 110 MB，放在 `~/.inferctl/`。放代码的磁盘不足 500 MB 时，CDK 自动改在 `/tmp/inferctl-<uid>/` 里运行；断线后 `/tmp` 被清空也没关系，`--resume` 会自动补装。主目录不足 200 MB 时会在开始前报错，可以先删 `~/.npm`。多人共用的跳板机请设 `export TMPDIR=<自己的目录>`，不要用公共的 `/tmp`。
- **看版本**：`./inferctl --version` 会显示提交号，反馈问题时请带上。
- CloudShell 空闲 20~30 分钟会断开，但 CloudFormation 会在服务端继续执行。重新打开后运行 `--resume` 即可。
- **已经部署过的，只用 `--resume` 或 `--update`**。对已有部署再次运行不带这两个参数的 `deploy`（包括 `--yes`），inferctl 会直接拒绝：重新提问会覆盖保存的 `config.json`。只想看看新的配置，可以用 `--plan --output <另一个路径>`。
- **备份 `~/.inferctl/qwen-vl/config.json`**：这是更新和续跑用的唯一一份配置。CloudShell 的 home 目录虽然会保留，但只有 1 GB、只属于当前用户，而且 **120 天没有使用 CloudShell 就会被清除**。
- **换一个人或换一台机器操作**：
  1. 把交付包和 `config.json` 复制到对方的同一路径下。
  2. 集群只给部署者的 IAM 角色和 `advanced.compliance.extra_admin_role_arns` 里的角色授了访问权限。所以对方如果用的是另一个 IAM 角色，先把自己的角色 ARN 加进 `config.json` 的 `advanced.compliance.extra_admin_role_arns`，再运行 `./inferctl deploy --update`。第 3 阶段（CloudFormation）会先给这个角色建好集群访问权限，之后的阶段就能用了。这一步还没有实测。

### 5.2 调用推理服务

服务是 OpenAI 兼容 API，模型名是 `qwen-vl`。**目前只能在集群内访问，没有认证。**

```bash
# 集群内的地址
http://qwen-vl.qwen-vl.svc:8000/v1/chat/completions

# 从 CloudShell 临时测试（转发到本机端口；只用于测试，测出来的延迟不准）
kubectl -n qwen-vl port-forward svc/qwen-vl 8000:8000 &
curl -s localhost:8000/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "qwen-vl",
  "messages": [{"role": "user", "content": [
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,<BASE64>"}},
    {"type": "text", "text": "识别这张设备铭牌，只输出 JSON"}]}],
  "max_tokens": 512, "temperature": 0,
  "chat_template_kwargs": {"enable_thinking": false}
}'
```

- **记得关闭 thinking**：每个请求都带上 `"chat_template_kwargs": {"enable_thinking": false}`。服务端没有默认关闭，不带的话模型会先输出一段推理过程，变慢、变长。
- 图片用 base64 内嵌。请按所有 profile 中最小的上限发请求（当前是 8K 上下文、每请求 2 张图，见 §1.3），否则落到回退副本上会返回 400。图片像素目前没有在服务端限制，请在客户端把单图控制在 2 MP 以内。
- 不要在请求里用 `http(s)://` 图片 URL：vLLM 会去拉取这个地址，服务端目前没有限制可拉取的域名（§7）。
- 验收测试：[`e2e/infer_test.py`](../e2e/infer_test.py) 在 vLLM 容器里直接请求本地端口，测纯文本、图片 → JSON、8 路并发：

  ```bash
  # 选一个已就绪的副本（加载模型期间 Pod 也是 Running，但还不能接请求）
  POD=$(kubectl -n qwen-vl get pod -l app=qwen-vl -o jsonpath='{range .items[?(@.status.containerStatuses[0].ready==true)]}{.metadata.name}{"\n"}{end}' | head -1)
  kubectl -n qwen-vl exec -i "$POD" -c vllm -- python3 - < e2e/infer_test.py   # 最后一行输出「结果：通过」，退出码 0
  ```

  脚本会在这个副本上并发 8 路请求，有真实流量时会和业务争用 GPU，请在低峰期运行。

**压测（得出 `C_sla` 和每千张图的成本）**：在集群里起一个临时 Job，逐级加大并发，直到端到端 P95 超过目标。CloudShell 里直接运行：

```bash
export KUBECONFIG=~/.inferctl/qwen-vl/kubeconfig
./e2e/run_benchmark.sh g7e-1gpu --price 3.363              # GPU profile；--price 是每个副本每小时的价格
./e2e/run_benchmark.sh g7e-1gpu --megapixels 2 --sla 5     # 200 万像素的图，目标 P95 ≤ 5 秒
```

- 只压一个副本，期间会锁定这个机型的副本数，避免触发扩容；结束后自动恢复并清理。**会和真实流量争用 GPU，请在没有业务时运行。**
- 每个请求带一张内容不同的合成图片，固定输出 200 token。这测的是容量，**不能说明识别准确率**；要接近真实业务，请按实际的图片大小和输出长度调整 `--megapixels` 和 `--output-tokens`。
- 结果保存在 `benchmark-<profile>.log`。把得出的并发写回配置，扩缩容才准：`./inferctl deploy --name qwen-vl --update --set scaling.c_sla.g7e-1gpu=<结果>`。
- 窗口意外关闭时，Job 最多再跑 1 小时。重新打开后，再次压测会提示仍在暂停，确认没有别的压测在跑之后，运行 `kubectl -n qwen-vl annotate scaledobject vllm-g7e-1gpu autoscaling.keda.sh/paused-replicas-`。

### 5.3 部署客户自己的业务

```bash
kubectl create namespace my-app
kubectl -n my-app create deployment web --image=public.ecr.aws/nginx/nginx:stable --replicas=2
kubectl -n my-app set resources deployment web --requests=cpu=500m,memory=512Mi
kubectl get nodeclaims -w        # 可以看到 Karpenter 拉起通用节点
```

### 5.4 调整副本范围、扩缩容参数（`scale` 命令上线前的临时做法）

```bash
./inferctl deploy --name qwen-vl --update --set gpu.minReplicas=2 --set gpu.maxReplicas=4
```

会更新 NodePool 的 GPU 上限和 ScaledObject，正在服务的副本不会重启。其他可以改的配置和用法见 §4.8。

### 5.5 暂停 / 恢复 GPU（不用的时候省钱）

副本数由 KEDA 管理，直接 `kubectl scale` 到 0 会被 KEDA 改回来。要暂停，就让 KEDA 停在 0：

```bash
# 暂停：所有 GPU 副本停到 0，GPU 节点空闲 10 分钟后被回收
kubectl -n qwen-vl annotate scaledobject --all autoscaling.keda.sh/paused-replicas=0 --overwrite

# 恢复：去掉注解，KEDA 恢复按 minReplicas 和负载扩缩容（主力有货时冷启动约 4 分钟）
kubectl -n qwen-vl annotate scaledobject --all autoscaling.keda.sh/paused-replicas-

# 确认 GPU 节点都已回收
kubectl get nodeclaims
```

暂停期间，`./inferctl deploy --update` 的最后一个阶段会一直等不到就绪的副本，最多等 25 分钟后给出提示（不算失败）。所以暂停时尽量不要做更新。

### 5.6 清理环境（`destroy` 命令上线前的临时做法）

Karpenter 拉起的实例、它为节点创建的 instance profile，都不在 CloudFormation 的管理范围里，**必须先在集群里清掉，再删栈**：
- 不先回收节点：实例会继续计费，VPC 也会因为还有网卡而删不掉；
- 不先删 EC2NodeClass：它的 instance profile 还挂着节点角色，删 EKS 栈时删不掉这个角色。

> 这套步骤还没有在测试环境完整执行过（`destroy` 命令会把它自动化）。请按顺序执行，每一步确认完成再做下一步。

```bash
# 准备：明确指定集群和 region，避免 kubectl 落到 CloudShell 里配置的其他集群
NAME=qwen-vl
export KUBECONFIG=~/.inferctl/$NAME/kubeconfig
REGION=$(python3 -c "import json,os;print(json.load(open(os.path.expanduser('~/.inferctl/$NAME/config.json')))['region'])")
kubectl config current-context        # 确认输出里是 cluster/$NAME，不是就停下
kubectl get nodepools                  # 确认是要删除的节点池

# 0. 先删除客户自己的业务（含 PodDisruptionBudget、LoadBalancer 类型的 Service、Ingress）。
#    PDB 和 do-not-disrupt 会挡住节点回收；负载均衡器不先删，VPC 删不掉。确认下面没有输出：
kubectl get svc -A | grep LoadBalancer; kubectl get ingress -A

# 1. 停掉所有 GPU 副本，删除 NodePool（Karpenter 会终止它创建的所有节点）
kubectl -n qwen-vl annotate scaledobject --all autoscaling.keda.sh/paused-replicas=0 --overwrite
kubectl delete nodepools --all

# 2. 等到没有任何 NodeClaim（GPU 节点终止要 7~8 分钟）。超时了就停下排查，不要往下做
kubectl wait --for=delete nodeclaims --all --timeout=30m

# 3. 删除 EC2NodeClass，Karpenter 会删掉它创建的 instance profile
kubectl delete ec2nodeclasses --all

# 4. 硬检查：不能还有 Karpenter 拉起的实例。有输出就停下，否则删掉集群后就没人能回收它们了
aws ec2 describe-instances --region $REGION \
  --filters "Name=tag:eks:eks-cluster-name,Values=$NAME" "Name=tag-key,Values=karpenter.sh/nodepool" \
            "Name=instance-state-name,Values=pending,running,stopping,stopped" \
  --query 'Reservations[].Instances[].InstanceId' --output text

# 5. 按顺序删栈，任何一步失败就停下；最后复查
# observability 栈没有启用时，删除一个不存在的栈会直接成功
for s in $NAME-observability $NAME-serving $NAME-eks $NAME-network; do
  aws cloudformation delete-stack --region $REGION --stack-name $s &&
  aws cloudformation wait stack-delete-complete --region $REGION --stack-name $s ||
  { echo "删除 $s 没有成功，先处理再继续"; break; }
done
aws cloudformation describe-stacks --region $REGION \
  --query "Stacks[?starts_with(StackName, '$NAME-')].[StackName,StackStatus]" --output table
```

删栈之后，还有几样东西会保留，要手动处理：
- **模型桶**（37.5 GB 权重，误删要重新下载）。确认不再需要后，到 S3 控制台清空桶（包括所有对象版本）再删除。
- **可观测性的日志**会随 `<name>-observability` 栈一起删除，需要留档的先导出。
- **VPC Flow Logs 的日志组**（`<name>-network-VpcFlowLogs...`）：删栈时保留，确认不需要后到 CloudWatch Logs 删除。
- `CDKToolkit` 栈是账号级的 CDK bootstrap，其他 CDK 项目可能也在用，不要随手删除。
- 最后删除本地的 `~/.inferctl/qwen-vl/`。

### 5.7 升级交付包的注意事项

新版本的交付包通过 `./inferctl deploy --update` 升级：
- **手工改过的节点池会被恢复**：`--update` 以 `config.json` 为准，覆盖前会列出被改过的字段。要长期保留的修改请写进 `config.json`。
- **新功能不会自动打开**：可观测性（§6.1）在旧部署上默认关闭，把 `advanced.observability.enabled` 改成 `true` 再更新。同 AZ 放置（§4.9）和模型来源（§5.9）保持原来的行为。
- **不能升级用旧工具 `qwenctl` 部署的集群**（2026-12-23 改名之前的内部测试版本）：节点标签、命名空间、日志组和本地目录的名字都变了，强行更新会替换节点、重启 vLLM，并删掉旧日志组。`inferctl` 找不到自己保存的配置时会拒绝更新。这类集群继续用旧版本的工具管理，或者重新部署。
- **GPU profile 的参数不会自动更新**：保存的配置里已有的 profile 参数（`cSla`、`servingLimits`、`podCpu` / `podMemory` 等）会原样保留，新版机型目录里的新值只用来补齐缺失的字段。要用新值，请对照新版的 `cli/inferctl/catalog.py` 手动修改 `config.json`。
- **Bottlerocket 版本变化会替换全部节点**：EC2NodeClass 变了，Karpenter 会把所有节点（包括 GPU 节点）换成新 AMI 的节点。GPU 副本要在新节点上冷启动，也可能遇到 ICE，请在低峰期升级。
- **vLLM 镜像、模型或推理参数变化**：vLLM 会滚动重启（中断说明见 §1.3）；编译缓存的 key 会变，第一个副本会重新编译，这次 `--update` 结束时自动保存新缓存。

### 5.8 部署客户 Web 应用并对外提供服务

部署时第 4 个问题里选了「Web 应用入口」，集群里就有 AWS Load Balancer Controller 和一个 WAF WebACL。下面这些能力不管选没选，都会安装：
- metrics-server：HPA 按 CPU / 内存扩缩容，`kubectl top` 也能用；
- EBS CSI 驱动 + 默认 StorageClass `gp3`：加密、可扩容、按 Pod 所在 AZ 建卷。

**公网 HTTPS（ALB Ingress）**：证书要先在 ACM 里签发或导入，并且和集群在同一个 region。

```yaml
apiVersion: apps/v1
kind: Deployment
metadata: {name: web, namespace: my-app}
spec:
  replicas: 2
  selector: {matchLabels: {app: web}}
  template:
    metadata: {labels: {app: web}}
    spec:
      securityContext: {runAsNonRoot: true, seccompProfile: {type: RuntimeDefault}}
      containers:
      - name: web
        image: <镜像，生产建议用 digest 引用>
        ports: [{containerPort: 8080}]
        resources: {requests: {cpu: 250m, memory: 256Mi}}   # Karpenter 按 requests 选机型
        securityContext: {allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}}
---
apiVersion: v1
kind: Service
metadata: {name: web, namespace: my-app}
spec:
  selector: {app: web}
  ports: [{port: 80, targetPort: 8080}]
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: web
  namespace: my-app
  annotations:
    alb.ingress.kubernetes.io/scheme: internet-facing          # 内网用 internal
    alb.ingress.kubernetes.io/target-type: ip                  # 直接转发到 Pod
    alb.ingress.kubernetes.io/listen-ports: '[{"HTTP": 80}, {"HTTPS": 443}]'
    alb.ingress.kubernetes.io/ssl-redirect: "443"
    alb.ingress.kubernetes.io/certificate-arn: <ACM 证书 ARN>
    alb.ingress.kubernetes.io/ssl-policy: ELBSecurityPolicy-TLS13-1-2-2021-06
    alb.ingress.kubernetes.io/wafv2-acl-arn: <WAF WebACL ARN，部署完成时打印，也在 EKS 栈输出 WebAclArn 里>
    alb.ingress.kubernetes.io/load-balancer-attributes: routing.http.drop_invalid_header_fields.enabled=true
    alb.ingress.kubernetes.io/group.name: my-app               # 多个 Ingress 共用一个 ALB 时用同一个组名
spec:
  ingressClassName: alb
  rules:
  - host: www.example.com
    http:
      paths:
      - {path: /, pathType: Prefix, backend: {service: {name: web, port: {number: 80}}}}
```

```bash
kubectl -n my-app get ingress web     # ADDRESS 一栏就是 ALB 的 DNS 名，创建大约需要 2~3 分钟
```

- **WAF 是强制的**：公网（`internet-facing`）Ingress 不带 `wafv2-acl-arn` 注解、或者注解值不是本账号、本 region 的 WAFv2 WebACL ARN，集群会直接拒绝（见下面的准入策略）。只支持 WAFv2；旧的 `waf-acl-id` 注解（WAF Classic）在马来西亚没有服务，不要用。这个 WebACL 包含：
  - AWS 托管的通用规则、已知恶意输入、IP 信誉、SQL 注入四组规则；
  - 每个 IP 5 分钟 2000 次请求的限速。
  - 规则命中情况在 CloudWatch 的 WAF 指标里看。上线后先观察一段时间的拦截情况，确认没有误拦。
  - ⚠️ **超过 8 KB 的请求体，WAF 只检查前 8 KB**。通用规则里「请求体超过 8 KB 就拦截」那一条已经改成只计数，因为 Web 应用经常要上传图片。代价是：攻击者在请求体前面垫 8 KB 数据，就能绕过所有针对请求体的规则。所以**应用自己必须校验输入**，不能只依赖 WAF。不需要上传的应用，可以为它单独建一个不改这条规则的 WebACL。
- **集群里的两条准入策略**（ValidatingAdmissionPolicy，在 API server 内部求值，不依赖控制器是否在线）：
  - `inferctl-public-alb-waf`：
    - 公网 Ingress 必须带 `wafv2-acl-arn` 注解，值必须是本账号、本 region 的 WAFv2 WebACL ARN（`arn:aws:wafv2:<region>:<账号>:regional/webacl/...`）。空值、`none`、别的账号或别的 region 的 ARN 都会被拒；
    - ⚠️ 准入策略**查不到这个 WebACL 是否真的存在**。实测：ARN 格式正确、但 WebACL 不存在（比如复制时改错了一位）时，控制器**照样建出公网 ALB，监听器也在转发流量，只是没有挂上 WAF**；控制器不断重试关联 WAF，Ingress 上一直拿不到地址。所以 Ingress 建好后请确认：
      ```bash
      kubectl -n <命名空间> get ingress <名字>          # ADDRESS 一栏有地址才算部署成功
      kubectl -n <命名空间> describe ingress <名字>     # 有 FailedDeployModel ... AssociateWebACL 就是 ARN 写错了
      ```
      发现写错后，改正注解就行（控制器会自动重新关联）；或者直接删掉这个 Ingress。
    - 只能用 `spec.ingressClassName: alb`，不能用旧的 `kubernetes.io/ingress.class: alb` 注解：旧注解不经过 IngressClassParams，下面的命名空间限制会失效。
  - `inferctl-lb-service-class`：
    - `type: LoadBalancer` 的 Service 必须写 `loadBalancerClass`（见下面的 NLB）。EKS 自带的旧版控制器不处理写了 `loadBalancerClass` 的 Service，所以写了别的值也不会建出 Classic LB；
    - 系统命名空间（`kube-system` 等）、`keda`、`monitoring`、`external-dns` 和推理命名空间（`qwen-vl`）里不能建 `type: LoadBalancer` 的 Service。
  - 另外，`alb` 这个 IngressClass 不允许在上面这些命名空间里使用（IngressClassParams 的 `namespaceSelector`）。推理服务和 Prometheus 没有认证，不能被发布出去。
  - 正在删除的对象不检查：策略生效（或收紧）之前就建好的不合规 Ingress / Service，删除时控制器要更新对象、摘掉 finalizer，不能被拦住。
  - ⚠️ 这些护栏**防误操作，不防有意绕过**：有 cluster-admin 权限的人可以直接删掉准入策略。给客户开发团队的权限请按命名空间授权（RBAC），不要给 cluster-admin。
- **DNS**：
  - 部署时选了 ExternalDNS：Ingress 里写的 `host` 会自动在所选的 Route 53 托管区域里建记录。ExternalDNS 只增不删，删 Ingress 不会删记录。
  - 没选 ExternalDNS：在客户自己的 DNS 上，把域名 CNAME 到 ALB 的 DNS 名。
- **NLB（四层，Service type=LoadBalancer）**：必须写 `loadBalancerClass: service.k8s.aws/nlb`（准入策略会检查）。不写的话会落到 EKS 自带的旧版控制器，建出**默认对公网开放**、没有安全组、也挂不了 WAF 的 Classic LB。默认用内网 NLB：

  ```yaml
  apiVersion: v1
  kind: Service
  metadata:
    name: web-nlb
    namespace: my-app
    annotations:
      service.beta.kubernetes.io/aws-load-balancer-scheme: internal          # 公网改 internet-facing，并且一定要限制来源
      service.beta.kubernetes.io/aws-load-balancer-nlb-target-type: ip
  spec:
    type: LoadBalancer
    loadBalancerClass: service.k8s.aws/nlb
    loadBalancerSourceRanges: [10.0.0.0/8]                                     # 允许访问的来源网段
    selector: {app: web}
    ports: [{port: 80, targetPort: 8080}]
  ```

  NLB 挂不了 WAF。公网的 HTTP(S) 服务请用 ALB Ingress；公网 NLB 只用于非 HTTP 协议，并且必须写 `loadBalancerSourceRanges`。
  控制器自带一个 Service webhook，默认对集群里所有 Service 生效，并且失败就拒绝。控制器不可用时，任何 Service 都建不了，所以我们把它关掉了，改用上面的准入策略。
- **HPA**：

  ```bash
  kubectl -n my-app autoscale deployment web --cpu-percent=60 --min=2 --max=10
  kubectl -n my-app get hpa     # TARGETS 显示 CPU 百分比，说明 metrics-server 正常
  ```

  HPA 扩出来的 Pod 放不下时，Karpenter 会在通用节点池拉起节点（§4.7）。
- **持久卷**：PVC 不写 `storageClassName` 就用默认的 `gp3`。配置了客户 CMK 时，卷用这个 CMK 加密：CMK 的 key policy 要允许 EBS CSI 驱动的 IAM 角色使用这个 key，否则 PVC 会一直卡在创建中。卷建在 Pod 被调度到的 AZ，之后 Pod 只能调度回这个 AZ。需要多 AZ 共享的数据，请用 S3 或 EFS（EFS CSI 驱动目前没有装）。

  ```yaml
  apiVersion: v1
  kind: PersistentVolumeClaim
  metadata: {name: data, namespace: my-app}
  spec:
    accessModes: [ReadWriteOnce]
    resources: {requests: {storage: 20Gi}}
  ```

- **部署之后再启用**：已有部署想加上 Web 应用入口（或 ExternalDNS），把 `~/.inferctl/qwen-vl/config.json` 里的 `addons.ingress.enabled` 改成 `true`，再运行 `./inferctl deploy --update`。ExternalDNS 还要在 `addons.externalDns.hostedZones` 里填 `{"id": "Z...", "name": "example.com"}`，并把 `addons.externalDns.enabled` 改成 `true`。
- **关掉**（顺序不能反）：
  1. 删掉所有 Ingress 和 `loadBalancerClass: service.k8s.aws/nlb` 的 Service，等控制器把对应的 ALB / NLB 删干净（`kubectl get ingress,svc -A` 里没有这些对象，EC2 控制台里也没有这些负载均衡器）。
  2. `helm -n kube-system uninstall aws-load-balancer-controller`。
  3. 把 `addons.ingress.enabled` 改回 `false`，运行 `--update`：删除控制器的 IAM 角色和 WAF，以及集群里的两条准入策略（不删的话，策略的报错提示会让人去写一个已经不存在的控制器的 class）。如果第 2 步还没做，`--update` 会提示「还装着 aws-load-balancer-controller」，但不会自动卸载。

  如果先删了 IAM 角色，控制器就没有权限清理负载均衡器，ALB / NLB 会遗留下来，并且继续计费。

### 5.9 模型来源与换成其他模型

权重从哪里来、用哪个模型，都在部署配置的 `advanced.model` 里选，**不用改代码，也不用改 `versions.json`**。不管选哪种来源，权重都先放进客户自己的 S3 模型桶，vLLM 只从这个桶读，所以推理、扩缩容、冷启动和 IAM 都不随来源变化。

**四种来源**

| `source` | 适合谁 | 权重怎么进模型桶 | 完整性检查 |
|---|---|---|---|
| `huggingface`（默认） | 能访问 Hugging Face 或公司内部镜像站 | 集群内 Job 下载 | 逐文件校验站点公布的哈希 |
| `modelscope` | 访问不了 Hugging Face | 集群内 Job 分块并行下载 | 逐文件校验站点公布的 sha256 |
| `s3` | 权重已经在自己的某个桶里（微调、内部审批过的） | S3 服务端复制，不经过本机 | 检查格式和分片是否齐全，不校验哈希 |
| `upload` | 自己把权重直接传到模型桶，不想存两份 | 客户上传，inferctl 给出命令 | 同上 |

首次部署时会问「模型权重从哪里来」，直接回车就是 Hugging Face 上的默认模型。已有部署改 `~/.inferctl/qwen-vl/config.json` 的 `advanced.model`（首次部署也可以写在 `config.yaml` 的 `model` 下，写了就不再提问），再运行 `./inferctl deploy --update`。

```json
// 1. 默认模型，从 ModelScope 下载。默认用国际站；国内站加上 "endpoint": "https://modelscope.cn"
"model": {"source": "modelscope"}

// 2. Hugging Face 或 ModelScope 上的其他模型：id 和 revision 一起填，revision 是该站点上的 40 位 commit
"model": {"source": "huggingface", "id": "Qwen/Qwen3.6-35B-A3B-FP8", "revision": "<commit>"}

// 3. 公司内部的 Hugging Face 镜像站（默认模型不用填 id）
"model": {"source": "huggingface", "endpoint": "https://hf.example.com"}

// 4. 权重已经在自己的桶里
"model": {"source": "s3", "s3_uri": "s3://my-bucket/models/my-model/", "revision": "v1"}

// 5. 自己上传到模型桶
"model": {"source": "upload", "id": "my-model", "revision": "v1"}
```

（JSON 不支持注释，复制时去掉 `//` 行。没写的字段留空即可。）

- **查 commit**：
  - Hugging Face：`curl -s https://huggingface.co/api/models/<组织>/<模型> | jq -r .sha`
  - ModelScope：`curl -s https://modelscope.ai/api/v1/models/<组织>/<模型>/revisions | jq -r '.Data.RevisionMap.Branches[] | select(.Revision=="master").Sha'`
  - 同一个模型在 Hugging Face、ModelScope 国际站、国内站上的 commit 都不一样，要在哪个站下载就查哪个站。不能写 `main` / `master`：S3 目录按版本区分，分支名会导致以后不再更新。
- **私有或需要授权的 Hugging Face 模型**：先建一个 Secret，再部署。token 不会写进部署配置。首次部署时集群还没有，下载会失败，建好 Secret 后运行 `--resume`：

  ```bash
  read -rs HF_TOKEN     # 粘贴 token，不会显示，也不会进 shell 历史
  kubectl -n qwen-vl create secret generic model-source-token --from-file=token=<(printf %s "$HF_TOKEN")
  ```

  token 只会发给 Hugging Face 官方站；配置了镜像站时不带 token，需要认证的内部镜像站请改用 `s3` 或 `upload`。下载完可以删掉这个 Secret。ModelScope 的私有模型不支持，请用 `s3` 或 `upload`。
- **下载慢**：下载 Job 最多跑 3 小时。中断或失败后重跑，已经校验过的文件会跳过。

**客户自己上传到 S3**

权重目录要是完整的 Hugging Face 格式，直接放在这一级目录下：`config.json`、tokenizer、processor 相关文件和 `.safetensors` 权重。

- **方式一：传到自己的桶（`s3`）**。先用自己习惯的方式传好，再把路径填进 `s3_uri`。
  - 执行部署的人要有源桶的 `s3:ListBucket` 和 `s3:GetObject` 权限（KMS 加密的桶还要 `kms:Decrypt`）。跨账号、跨 region 的桶也可以，跨 region 有流量费。
  - 不填 `id` 时用最后一级目录名；不填 `revision` 时按路径生成。
- **方式二：直接传到模型桶（`upload`）**。模型桶是部署时创建的，所以分两步：
  1. 运行 `./inferctl deploy`，选「自己上传」。它建好桶后会在权重这一步停下，并打印带真实桶名的命令：
     ```bash
     aws s3 sync <本地权重目录> s3://<模型桶>/models/my-model/v1/ --region <region> --exclude _COMPLETE
     ```
  2. 在存放权重的机器上执行这条命令（CloudShell 磁盘不够，不要在那里传），传完后运行 `./inferctl deploy --resume`。

  上传的人要有这个目录的 `s3:PutObject` 和 `s3:ListBucket` 权限。没有传完就继续的话，会提示还缺哪些分片，不会上线。
- **换了权重一定要换 `revision`**（最长 12 个字符，例如 `v2`）。同一个版本号第二次部署时会直接跳过，新权重不会生效。

**先判断新模型能不能直接换**

| 情况 | 要做什么 |
|---|---|
| 同架构，例如 `Qwen/Qwen3.6-35B-A3B-FP8`（37.5 GB） | 只改 `advanced.model` |
| vLLM v0.32.0 支持的其他多模态模型 | 再按模型调整 `advanced.serving` 的上下文、并发、图片数 |
| 纯文本模型 | 再把 `advanced.serving.max_images_per_request` 设为 0 |
| 需要额外的 vLLM 参数 | 写在 `advanced.serving.extra_args`，例如 `["--reasoning-parser=qwen3"]`。inferctl 自己管理的参数（端口、上下文、TP 等）不能在这里改。`--trust-remote-code` 会执行模型仓库里的代码，只用于信任的模型 |
| 需要更新版本的 vLLM | 改 `versions.json` 里 vLLM 镜像的 tag 和 digest，并重新验证冷启动和性能 |
| 显存放不下 | 在 `cli/inferctl/catalog.py` 里新增 GPU profile，并重新部署 |

**显存**：主力和回退机型都要放得下，否则回退会失效。g7e 每副本 96 GB，g6-tp2 每副本 2 × 24 GB。现在 37.5 GB 的权重在 g6-tp2 上每卡只剩 1.29 GiB 给 KV cache，**比它更大的模型基本不能用 g6-tp2 回退**。从 Hugging Face / ModelScope 下载时，单个权重文件不能超过 20 GB（下载 Job 的临时盘上限）。

**切换时会发生什么**
- **会中断或减容**：每次先停一个副本再起新的（§1.3）。minReplicas = 1 时服务中断，直到新副本就绪；新模型起不来就会一直中断。请在低峰期做。
- **新旧模型会混着回答**：多副本滚动期间，两个模型共用同一个 Service。
- **客户端不用改**：对外的模型名仍然是 `qwen-vl`，Service 地址也不变。所以从模型名看不出实际用的是哪个模型。
- 编译缓存按模型区分，第一个新副本要重新编译，多约 90 s。
- `enable_thinking` 是 Qwen 的参数，其他模型的 chat template 不一定认。

**换完必须重新做的**
1. 跑验收脚本（§5.2），再用客户的真实图片评测准确率。
2. 重新压测 `C_sla`，写入 `advanced.scaling.c_sla`（§4.8），否则扩缩容阈值不准。
3. 确认模型的许可证允许商用。

**回滚**：把 `advanced.model` 改回原来的内容，再运行 `--update`。旧权重还在 S3 上，不用重新下载，但同样要滚动重启。确认不再需要后，再手工删除旧模型的 S3 目录。

> **验证情况（2026-12-23）**：在马来西亚集群上，用 1.5 GB 的小模型（Qwen3-0.6B）实测了四种来源的权重准备，全部通过。下载并校验最大的权重文件用时：Hugging Face 22 s，ModelScope 国际站 40 s，国内站 24 s（各测一次，速度会波动）。默认模型的 15 个大文件，在 ModelScope 两个站点上的 sha256 和 Hugging Face 完全一致。
> **没有验证的**：换模型之后的推理（需要 GPU）；从 ModelScope 完整下载 37.5 GB；私有模型的 token；内部镜像站；跨账号、跨 region 的 `s3` 来源；KMS 加密的源桶

---

## 6. 可观测性：如何使用

### 6.1 有什么、在哪里看

部署时默认启用 CloudWatch 可观测性（`advanced.observability.enabled`）。部署完成时会打印面板地址，也在 `<name>-observability` 栈的输出 `DashboardUrl` 里。

| 想知道什么 | 在哪里看 |
|---|---|
| **服务现在好不好、扩容卡在哪一层、延迟、GPU、成本** | CloudWatch 面板 `<name>-<region>-inference` |
| **出问题了要通知我** | 14 个 CloudWatch 告警 → SNS 邮件（下表） |
| **一次冷启动慢在哪一段** | 面板里的「最近的冷启动」，或日志组 `/inferctl/<name>/coldstart` |
| vLLM 的日志（Pod 删掉后还在） | 日志组 `/inferctl/<name>/app` |
| Karpenter、KEDA、Prometheus、负载均衡控制器、CoreDNS 的日志 | 日志组 `/inferctl/<name>/platform` |
| Kubernetes 事件（EKS 自己只保留 1 小时） | 日志组 `/inferctl/<name>/events` |
| 谁改了集群里的什么 | EKS 审计日志（§6.6） |
| 网络流量 | VPC Flow Logs |
| 更细的推理指标 | 集群内 Prometheus，保留 6 小时（§6.4） |

**组件**（命名空间 `inferctl-observability`）
- **Fluent Bit**：收集容器日志。默认只跑在系统节点和 GPU 节点上，只收 vLLM 和平台组件的日志，**不收客户业务的日志**。健康检查和抓取指标的访问日志会被过滤掉。
- **observer**：每分钟把约 30 个关键指标写进 CloudWatch，转存 Kubernetes 事件，并给每次冷启动写一条分段记录。它对集群只读。
- **dcgm-exporter**：GPU 利用率、显存、温度、功耗，只跑在 GPU 节点上，不需要特权。

**隐私**：vLLM 默认不记录 prompt 和图片，实测日志里搜不到请求内容。会打开请求日志的 vLLM 参数在 `extra_args` 里不允许使用。

**告警**

| 告警 | 什么时候响 | 先做什么 |
|---|---|---|
| `service-down` | 需要副本，但 15 分钟没有任何就绪副本 | 看 `events` 里有没有 `InsufficientCapacityError` |
| `gpu-capacity` | 有副本 10 分钟调度不上（没货或配额不够） | 看面板上回退副本是否已经就绪 |
| `saturated` | 副本数已到上限，还在排队，持续 3 分钟 | 确认配额后调大 `gpu.maxReplicas` |
| `latency` | E2E P95 超过 `e2e_p95_seconds`（默认 10 秒），持续 5 分钟 | 看排队时间和 KV cache |
| `server-errors` | 5 分钟里有 3 分钟返回 5xx | 看 `app` 日志 |
| `kv-cache` | KV cache 超过 90%，持续 5 分钟 | 检查图片大小和 `max_num_seqs` |
| `prometheus-down` / `autoscaler-degraded` | 扩缩容拿不到指标，持续 5 分钟 | 查 `monitoring`、`keda` 命名空间 |
| `gpu-unhealthy` / `system-nodes` | GPU 或系统节点不健康，持续 5 分钟 | `kubectl describe node`（§6.7） |
| `restarts` | 15 分钟里 vLLM 有 3 个时间点发生重启 | 看 `app` 日志 |
| `coldstart-stuck` / `coldstart-slow` | 启动超过 15 分钟没就绪 / 一次冷启动超过 8 分钟 | 看 `coldstart` 日志 |
| `observer-down` | 监控自己停了 | 查 `inferctl-observability` 命名空间。这时其他告警都不可信 |

暂停 GPU（§5.5）时期望副本数是 0，不会误报 `service-down`。

**邮件通知**：填了告警邮箱后，会收到一封 AWS 的订阅确认邮件，**必须点击确认**，否则收不到告警。没填的话，用栈输出 `AlarmTopicArn` 自己订阅：

```bash
aws sns subscribe --topic-arn <AlarmTopicArn> --protocol email --notification-endpoint ops@example.com
```

**可以调的**（`config.json` 的 `advanced.observability`，改完运行 `--update`）

| 字段 | 默认 | 作用 |
|---|---|---|
| `enabled` | 新部署 `true`；旧版本升级上来是 `false` | 旧部署要手动打开，升级不会自动新增资源和费用 |
| `e2e_p95_seconds` | 10 | 延迟告警的阈值，按你的 SLA 改 |
| `extra_log_namespaces` | `[]` | 另外采集这些业务命名空间的日志，例如 `["my-app"]`。这时 Fluent Bit 会跑到所有节点，日志费用随业务日志量增长 |
| `log_retention_days` | app 14 天、coldstart 90 天 | app 的保留期同时用于 `app`、`platform`、`events` |

**费用**：约 $15~20/月（自定义指标约 $12，告警 $1.4，其余是面板和日志），不含你自己加的业务日志。

**关掉**：把 `enabled` 改成 `false` 再运行 `--update`，会删掉集群内的组件；CloudFormation 栈 `<name>-observability` 要自己删除（日志会一起删掉）。

**常用查询**（CloudWatch Logs Insights）

```
# 冷启动各段的平均耗时（选 coldstart 日志组）
filter status = "ready"
| stats count(*) as n, pct(total_s, 90) as p90, avg(phases.schedule_s) as wait_node, avg(phases.image_pull_s) as image, avg(phases.weight_load_s) as weights, avg(phases.engine_init_s) as engine by path, instance_type

# 哪种机型在哪个 AZ 没货（选 events 日志组）
filter reason = "InsufficientCapacityError"
| parse message "sufficient * capacity in the Availability Zone you requested (*)" as type, az
| stats count(*) as n by type, az
```

冷启动记录里的 `schedule_s` 是等节点的时间，包括等 GPU 有货；`path` 为 `cold` 表示新开了节点，`warm` 表示用了已有节点。

**还没有的**：Grafana（AMG / AMP）、请求级 trace（X-Ray）、客户 ALB 的 5xx 和 WAF 告警、网关访问日志。

### 6.2 日常巡检

```bash
kubectl -n qwen-vl get deploy,pods -o wide          # 每个 profile 有几个就绪副本
kubectl -n qwen-vl get scaledobject,hpa             # 扩缩容是否 Ready / Active，期望副本数
kubectl get nodepools                               # 各节点池当前用了多少资源
kubectl get nodeclaims -o wide                      # 当前的 Karpenter 节点：机型、AZ、容量类型、是否 Ready
kubectl -n qwen-vl get events --sort-by=.lastTimestamp | tail -20
```

### 6.3 扩缩容链路排查

```bash
# KEDA：触发器是否健康（Happy），是否在触发（Active），有没有走 fallback
kubectl -n qwen-vl describe scaledobject vllm-g7e-1gpu
kubectl -n keda logs deploy/keda-operator --since=30m | grep -E "vllm-|error"

# 主力 Pod 为什么调度不上；Karpenter 为什么拉不起节点（ICE 会显示 InsufficientCapacityError）
kubectl -n qwen-vl describe pod <vllm Pod 名>       # 看 Events
kubectl describe nodeclaim <NodeClaim 名>           # 看 Launched / Registered / Ready 和 Events
kubectl -n kube-system logs deploy/karpenter -c controller --since=30m | grep -iE "insufficient|quota|launch"
```

常见情况：

| 现象 | 原因 | 处理 |
|---|---|---|
| 主力 Pod 一直 Pending，事件里是 `InsufficientCapacityError` | 这个 AZ 暂时没有这种机型（ICE） | 等回退副本自动扩出（约 3 分钟判定 + 冷启动）。长期办法是给常驻副本预留容量（ODCR），但需要等 ODCR 支持上线（§4.2） |
| 回退副本也起不来（`service-down` 告警） | 回退机型也 ICE（2026-12-23 实测遇到过），或者 G/VT 配额不够 | 先看事件：是 `InsufficientCapacityError` 就联系 AWS 落实容量，提额没有用；是配额错误才去提额（Service Quotas `L-DB2E81BA`） |
| ScaledObject 的 `READY` 为 False，或者事件里有 `KEDAScalerFailed` | Prometheus 不可用 | `kubectl -n monitoring get pods`。这期间副本数保持不变 |
| 副本数顶在 maxReplicas，`num_requests_waiting` 持续 > 0 | 容量不够 | 调大 maxReplicas（§5.4），先确认配额 |

### 6.4 推理指标（PromQL）

集群内 Prometheus 只为扩缩容服务，保留 6 小时，没有对外暴露。查询时先做端口转发：

```bash
kubectl -n monitoring port-forward svc/kps-prometheus 9090:9090 &
q() { curl -s localhost:9090/api/v1/query --data-urlencode "query=$1" | jq -c '.data.result[] | [.metric, .value[1]]'; }
q 'sum by (gpu_profile) (vllm:num_requests_running)'
```

| 关注点 | PromQL |
|---|---|
| 当前负载（每个 profile） | `sum by (gpu_profile) (vllm:num_requests_running + vllm:num_requests_waiting)` |
| 排队 | `sum by (gpu_profile) (vllm:num_requests_waiting)` |
| TTFT P95（5 分钟） | `histogram_quantile(0.95, sum by (le) (rate(vllm:time_to_first_token_seconds_bucket[5m])))` |
| 端到端延迟 P95 | `histogram_quantile(0.95, sum by (le) (rate(vllm:e2e_request_latency_seconds_bucket[5m])))` |
| 排队时间 P95 | `histogram_quantile(0.95, sum by (le) (rate(vllm:request_queue_time_seconds_bucket[5m])))` |
| KV cache 使用率 | `max by (pod) (vllm:kv_cache_usage_perc)` |
| 输出吞吐（token/s） | `sum(rate(vllm:generation_tokens_total[1m]))` |
| 抢占（KV 不够时） | `sum(rate(vllm:num_preemptions_total[5m]))` |
| 主力 Pod 调度不上的个数（回退触发器） | `count(((time() - kube_pod_created{namespace="qwen-vl",pod=~"vllm-g7e-1gpu-[a-z0-9]+-[a-z0-9]+"}) > 180) and on(pod) (kube_pod_status_unschedulable{namespace="qwen-vl"} == 1)) or vector(0)` |
| 可用副本数 | `kube_deployment_status_replicas_available{namespace="qwen-vl"}` |

> Karpenter 的指标只采集面板和告警要用的几个；KEDA 的状态由 observer 直接从 ScaledObject 读取。出于安全考虑，Prometheus 只加载推理命名空间和 monitoring 命名空间里的监控对象。

### 6.5 一次冷启动的时间线

启用可观测性后，每次冷启动会自动记录各段耗时（§6.1），一般不用手工查。没有启用，或者要核对细节时用下面的命令：

```bash
POD=<vllm Pod 名>
# Pod：创建 → 调度 → initContainer 完成 → Ready
kubectl -n qwen-vl get pod $POD -o jsonpath='{.metadata.creationTimestamp}{"\n"}{range .status.conditions[*]}{.type} {.lastTransitionTime}{"\n"}{end}'
# 节点：NodeClaim 创建 → Launched → Registered → Ready
kubectl get nodeclaim <NodeClaim 名> -o jsonpath='{.metadata.creationTimestamp}{"\n"}{range .status.conditions[*]}{.type} {.lastTransitionTime}{"\n"}{end}'
# 镜像拉取耗时（"already present" 说明节点上已有镜像，即保温节点）
kubectl -n qwen-vl get events --field-selector involvedObject.name=$POD,reason=Pulled
# 编译缓存是否命中
kubectl -n qwen-vl logs $POD -c restore-compile-cache
# vLLM 内部各阶段
kubectl -n qwen-vl logs $POD -c vllm | grep -E "Model loading took|torch.compile took|Initial profiling|init engine|Application startup"
```

注意：
- Kubernetes 的事件（Events）在 EKS 上只保留约 1 小时。更早的查 `/inferctl/<name>/events` 日志组（启用可观测性时）。Pod 和 NodeClaim 的状态时间会一直保留到对象被删除。
- 编译缓存命中时，`torch.compile took` 在 1 s 以内，`Initial profiling/warmup run took` 也在 1 s 以内；未命中时分别约 30 s 和 60 s。
- `Model loading took ... seconds` 是权重加载时间，37.5 GB 除以它就是实际的流式读取吞吐。

### 6.6 日志

历史日志（包括已经删除的 Pod）在 CloudWatch 日志组里查（§6.1）。看实时日志用 kubectl：

```bash
kubectl -n qwen-vl logs deploy/vllm-g6-tp2 -c vllm --since=10m              # vLLM（换成有副本在运行的 profile）
kubectl -n kube-system logs deploy/karpenter -c controller --since=30m      # Karpenter：选了什么机型、为什么失败
kubectl -n keda logs deploy/keda-operator --since=30m                       # KEDA：扩缩容决策
kubectl -n qwen-vl get jobs -l app=model-sync                               # 权重同步（Job 完成 24 小时后自动删除；已同步过时不会创建 Job）
kubectl -n qwen-vl logs job/<上一条命令列出的 Job 名>
```

**EKS 控制面日志**在 CloudWatch Logs 的 `/aws/eks/qwen-vl/cluster`，保留 30 天，日志流有 `kube-apiserver-audit-*`、`kube-scheduler-*`、`authenticator-*`、`kube-apiserver-*`。在 CloudWatch 控制台的 Logs Insights 里查，例如：

```
# 谁在推理命名空间里改过什么（审计）
fields @timestamp, user.username, verb, objectRef.resource, objectRef.name
| filter @logStream like /kube-apiserver-audit/ and objectRef.namespace = "qwen-vl"
    and verb in ["create", "update", "patch", "delete"]
| sort @timestamp desc
| limit 50
```

```
# 调度器日志里和推理 Pod 有关的记录
fields @timestamp, @message
| filter @logStream like /kube-scheduler/ and @message like /qwen-vl/
| sort @timestamp desc
| limit 50
```

### 6.7 节点和 GPU 健康

EKS Node Monitoring Agent（add-on）检查每个节点，把结果写成节点的状态：`KernelReady`、`NetworkingReady`、`StorageReady`、`ContainerRuntimeReady`。GPU 节点上还有 `AcceleratedHardwareReady`，反映 NVIDIA 驱动和 GPU 错误（如 XID）。

```bash
kubectl get nodes -L karpenter.sh/nodepool,node.kubernetes.io/instance-type
kubectl describe node <节点名> | sed -n '/Conditions/,/Addresses/p'
```

---

## 7. 已知限制与后续计划

| 项 | 现状 | 计划 |
|---|---|---|
| 访问控制 | vLLM 没有认证，Service 只在集群内 | 网关（internal ALB / 公网 HTTPS + API Key、限流、请求和图片校验）+ NetworkPolicy 只放行网关。**交付生产前必须完成** |
| 可观测性 | CloudWatch 模式已实现（§6.1）；没有 Grafana、请求级 trace、客户 ALB / WAF 告警 | Grafana 模式（[02](02-observability-design.md)） |
| 运维命令 | 只有 `preflight`、`deploy` | `status`、`test`、`scale`、`destroy` |
| 镜像来源 | Docker Hub 匿名拉取（有限流风险） | 同步到客户 ECR；镜像预缓存 |
| 图片像素上限 | 服务端没有限制 | 在网关阶段统一校验 |
| thinking | 服务端没有默认关闭，靠客户端在请求里关闭 | 网关阶段统一处理 |
| 扩缩容阈值 | `C_sla` 是占位值 | 压测后写入实测值 |
| g7e（主力机型） | 测试期间一直 ICE，没有实机数据 | 用 ODCR 锁定容量后实测 |
| 图片 URL（SSRF） | vLLM 没有限制可拉取的图片域名，集群内的客户端可以让它去访问任意 http(s) 地址，包括集群内的服务（例如没有认证的 Prometheus）和 VPC 内的地址。节点 IMDS 有 hop limit 1，Pod 访问不到 | 网关阶段只接受 base64 图片，或者设置 `--allowed-media-domains`；加 NetworkPolicy |
| 回退期间的请求上限 | 主力和回退共用一个 Service，客户端要按最小的上限发请求（§1.3） | 网关按副本的 profile 路由，或者回退机型改用更大显存的机型 |
| 容量预留（ODCR） | Karpenter 不会主动指定或优先使用 ODCR（没有配置容量预留选择器）。open 类型的 ODCR 能不能被 EC2 自动套用，没有验证 | EC2NodeClass 加上容量预留选择器；购买前先验证 |
| EKS API 端点 | 默认公网 + 私网（`network.eks_endpoint: public-and-private`），受 IAM 和 access entry 保护。CloudShell 不在 VPC 里，需要公网端点 | 有要求时设为 `private`，并改用 CloudShell VPC 环境或跳板机执行 |
| 编译缓存的剩余窗口 | 被保存缓存的副本在就绪后的几秒里已经开始接流量 | 用不接流量的预热副本产生缓存 |
| 本地 NVMe 的加密 | GPU 节点的镜像和临时存储由 Nitro 硬件加密，不是客户的 CMK | 有 CMK 合规要求时评估 |
| 节点到期 / 更新时的中断 | 节点 30 天到期强制替换；滚动更新时先停一个副本；没有 PodDisruptionBudget | 低峰期主动滚动；为 vLLM 配置 PodDisruptionBudget |
| 容器安全 | vLLM 容器以 root 运行；chart 里的镜像用 tag，没有用 digest | 生产加固 |
| 配置备份 | 只在客户端 `~/.inferctl/` 下 | 存到 S3（带版本）和 SSM |

**部署工具已修复的问题**：
- 已修复：部署时长、没有实现的能力（网关、异步通道、Bedrock 溢出、告警）在界面上的提示和实际不一致。
- 已修复：环境检查不再要求用不到的 CodeBuild 权限；已有同名部署时，`deploy` 会直接拒绝并提示改用 `--update` / `--resume`，不会再覆盖保存的配置。

**成本**：GPU 部分的估算见 [01 §11](01-architecture-design.md#11-成本估算gpu-部分730-h月)。注意主力和回退各自最多 maxReplicas 个副本，主力没货、回退打满时，成本按回退机型算（g6.12xlarge 每副本约 $2.90/h）。

---

## 附录：命名约定

| 对象 | 名称 |
|---|---|
| CloudFormation 栈 | `<name>-network`、`<name>-eks`、`<name>-serving`、`<name>-observability`（`<name>` 默认 `qwen-vl`） |
| EKS 集群 | `<name>` |
| 推理命名空间 / Service | `qwen-vl` / `qwen-vl:8000` |
| vLLM Deployment / ScaledObject | `vllm-<profile>` |
| GPU NodePool | `gpu-<profile>`，启用 Spot 回退时还有 `gpu-<profile>-spot`；通用节点池 `general`、`general-near-gpu`（同 AZ 模式） |
| 可观测性 | 命名空间 `inferctl-observability`；日志组 `/inferctl/<name>/{app,platform,events,coldstart}`；面板 `<name>-<region>-inference`；告警 `<name>-<告警名>`；指标命名空间 `Inferctl` |
| S3 前缀 | 权重 `models/<模型>/<revision 前 12 位>/`；编译缓存 `compile-cache/<profile>/<key>/` |
| 本地目录 | `~/.inferctl/<name>/`；工具在 `~/.inferctl/bin/` |
