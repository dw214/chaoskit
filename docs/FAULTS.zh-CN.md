# ChaosKit 故障支持清单

适用范围为 Chaos Mesh 2.8.2～2.8.10 的 `chaos-mesh.org/v1alpha1`。按 [Helm CRD](https://github.com/chaos-mesh/chaos-mesh/tree/v2.8.10/helm/chaos-mesh/crds) 和 Schedule 实验模板分类，23 个 CRD 中有 **14 类用户实验，SDK 已实现 9 类，还缺 5 类**。P0 和 P1 的 6 类都提供了类型化模型、构造方法和生命周期管理，使用前请核对[运行条件和验证方法](CONTAINER_FAULTS.zh-CN.md)。

[CSV 清单](faults-2.8.csv) 中，`members` 记录基线，`added_2_8_6` 记录自 2.8.6 增加的成员，`typed=yes` 表示有内置模型。Python 顶层的 `SUPPORTED_KINDS` 列出 9 类已实现模型，`CHAOS_KINDS` 列出上游 14 类。回收工具保留原有 3 类的默认权限范围，按需显式传入 `kinds`。

## 已实现的 9 类

| 模型 | 动作或配置 | 请求矩阵场景数 |
|---|---|---:|
| `PodChaos` | `pod-kill`、`pod-failure`、`container-kill` | 3 |
| `NetworkChaos` | `delay`、`loss`、`duplicate`、`corrupt`、`partition`、`bandwidth`、`netem`，另测 `delay.reorder`、`netem.rate` | 9 |
| `HTTPChaos` | `abort`、`delay`、`replace`、`patch` 与 Request、Response 两个方向 | 8 |
| P0 · `IOChaos` | `latency`、`fault`、`attrOverride`、`mistake` | 4 |
| P0 · `StressChaos` | CPU、内存、组合、实验性 `stressngStressors` | 4 |
| P0 · `DNSChaos` | `error`、`random` | 2 |
| P1 · `TimeChaos` | `timeOffset` 正负偏移，可选 `clockIds` | 2 |
| P1 · `JVMChaos` | `latency`、`return`、`exception`、`stress`、`gc`、`ruleData`、`mysql` | 7 |
| P1 · `BlockChaos` | `delay` | 1 |

[请求矩阵](../tests/fault_matrix.py)将 40 个场景与 5 种源选择模式交叉，共 200 种配置。[补充样本](../tests/conftest.py)另有 34 份，覆盖选择器、容器、参数边界和各版本可选字段。网络乱序按 [NetworkChaos 定义](https://github.com/chaos-mesh/chaos-mesh/blob/v2.8.10/api/v1alpha1/networkchaos_types.go) 放在延迟参数下。

**统计边界**　字段覆盖、服务端准入和工作负载效果分开报告。原始压力字符串在部分 2.8 版本能被接收却不会启动工作进程，SDK 会在等待阶段识别空实例。HTTP TLS、跨集群字段及复杂选择器有清单校验，实际证书、远程集群和全部参数组合仍需独立验证。

## 未实现的 5 类

以下是 P2 候选项。表中列的是后续验收条件。

| 建议 | 缺少的模型 | 官方动作或参数 | 首批应验证的行为 |
|---|---|---|---|
| P2 | `KernelChaos` | `failKernRequest.failtype` 为 0 时模拟 slab 分配失败，1 为内存页分配失败，2 为块 I/O 请求失败 | 独占可丢弃节点上核对命中计数、受影响进程及清理状态 |
| P2 | `AWSChaos` | `ec2-stop`、`ec2-restart`、`detach-volume` | 专用测试实例或卷的实际状态、替换与挂载恢复、云端资源盘点 |
| P2 | `AzureChaos` | `vm-stop`、`vm-restart`、`disk-detach` | 核对唯一目标、服务恢复、磁盘挂载和费用边界 |
| P2 | `GCPChaos` | `node-stop`、`node-reset`、`disk-loss` | 节点或磁盘的真实事件、状态变化、数据与资源回收 |
| P2 | `PhysicalMachineChaos` | 以下 43 种动作，须核对目标机 Chaosd 版本和能力 | 逐主机核对目标及效果，每类保留独立恢复路径和失败退出条件 |

依据包括 [IOChaos](https://chaos-mesh.org/docs/simulate-io-chaos-on-kubernetes/)、[StressChaos](https://chaos-mesh.org/docs/simulate-heavy-stress-on-kubernetes/)、[TimeChaos](https://chaos-mesh.org/docs/simulate-time-chaos-on-kubernetes/) 和 [KernelChaos](https://chaos-mesh.org/docs/simulate-kernel-chaos-on-kubernetes/) 的官方定义。部分类型通过参数表达故障，单独统计 `spec.action` 会漏项。

### PhysicalMachineChaos 全部动作

以下按[官方字段名](https://github.com/chaos-mesh/chaos-mesh/blob/v2.8.10/api/v1alpha1/physical_machine_chaos_types.go)保留原始大小写和分隔符。2.8.2～2.8.5 有 39 项，2.8.6～2.8.10 有 43 项。

| 类别 | 数量 | 动作 |
|---|---:|---|
| 压力 | 2 | `stress-cpu`、`stress-mem` |
| 磁盘 | 3 | `disk-read-payload`、`disk-write-payload`、`disk-fill` |
| 网络 | 9 | `network-corrupt`、`network-duplicate`、`network-loss`、`network-delay`、`network-partition`、`network-dns`、`network-bandwidth`、`network-flood`、`network-down` |
| 进程 | 1 | `process` |
| JVM | 7 | `jvm-exception`、`jvm-gc`、`jvm-latency`、`jvm-return`、`jvm-stress`、`jvm-rule-data`、`jvm-mysql` |
| 时间 | 1 | `clock` |
| Redis | 5 | `redis-expiration`、`redis-penetration`、`redis-cacheLimit`、`redis-restart`、`redis-stop` |
| Kafka | 3 | `kafka-fill`、`kafka-flood`、`kafka-io` |
| 文件 | 6 | `file-create`、`file-modify`、`file-delete`、`file-rename`、`file-append`、`file-replace` |
| 虚机 | 1 | `vm` |
| HTTP，2.8.6 起 | 4 | `http-abort`、`http-delay`、`http-config`、`http-request` |
| 自定义 | 1 | `user_defined` |

## 计数边界

- `PodHttpChaos`、`PodIOChaos`、`PodNetworkChaos` 为控制器派生对象。
- `PhysicalMachine`、`RemoteCluster`、`Schedule`、`StatusCheck`、`Workflow`、`WorkflowNode` 是目标注册、编排和检查资源。SDK 没有这些独立类型化管理接口。上面 9 项都不计入 14 类实验分母。
- 集群里注册了 CRD 只能确认能够发现该资源。实际故障还取决于控制器、权限、节点环境及目标应用。物理机上 Chaosd 单机命令、第三方插件与自定义故障没有纳入此版本清单。
- [契约测试](../tests/test_crd_schema.py)逐版读取 chart，检查 14 类、动作枚举、内核取值范围以及非枚举型配置路径。模型清单另做逐字段检查。
