# 六类容器故障使用指南

适用于 Chaos SDK 0.2.0.dev2 和 Chaos Mesh 2.8.2～2.8.10。以下 Python 代码按顺序执行，只在本地构造 20 份独立清单。也可以运行 `python examples/container_faults.py`，快速查看每类一份的完整 JSON。

## 先固定范围

```python
import errno
from chaos_sdk import (
    BlockChaos, ChaosSelector, ClockID, CPUStressor, DNSChaos, IOAttrOverride,
    IOChaos, IOMethod, IOMistake, JVMChaos, MemoryStressor, StressChaos, TimeChaos,
)

ns = "chaos-lab"
scope = dict(
    selector=ChaosSelector.from_pods(ns, ["worker-0"]),
    namespace=ns,
    container_names=["worker"],
    duration="30s",
)
cases = []
```

- `namespace` 是实验资源所在的命名空间。`selector` 指定作用目标。上例两者相同。默认模式为 `one`，另外支持 `all`、`fixed`、`fixed-percent`、`random-max-percent`。显式传空容器列表或重复名称会被拒绝。
- 这六类实验默认持续 30 秒。不设置 `container_names` 时采用控制器的选择规则，多容器 Pod 请明确指定容器。`duration=None` 会省略到期时间，自动化测试请保留有限时长。
- 手动确认目标 Pod 的 UID、挂载、进程与对照组。先看 `model.to_crd()`，再用专属集群执行 `controller.manager.dry_run(model)`。一次选择一项，参照[注入与回收流程](../README.md#check-admission-and-inject)运行。复用调用方的认证客户端时，可以在提交和等待之间刷新同一集群的连接。
- 实际生效建议用 `controller.inject(model, verify_effect=probe)` 复核业务信号。分阶段使用 `inject(wait=False)` 时，在控制器上下文内调用 `manager.wait_for_injection(model, verify_effect=probe)`，并保留失败清理通道。结束后单独观测业务恢复。

## P0 · 文件 I/O

```python
files = dict(volume_path="/data", path="/data/probe", percent=100, **scope)
cases += [
    IOChaos.create_latency(**files, delay="150ms", methods=[IOMethod.READ]),
    IOChaos.create_fault(**files, errno=errno.EIO, methods=[IOMethod.READ]),
    IOChaos.create_attr_override(**files, attr=IOAttrOverride(perm=0o400)),
    IOChaos.create_mistake(
        **files, methods=[IOMethod.READ],
        mistake=IOMistake(filling="zero", max_occurrences=1, max_length=1),
    ),
]
```

[IOChaos](https://chaos-mesh.org/docs/simulate-io-chaos-on-kubernetes/) 依赖 FUSE 和 Toda。`volume_path` 填容器内实际挂载点。`path` 是该挂载下的绝对路径或 glob，省略后覆盖整个挂载。`**` 必须独占一个路径段。非法 glob 会被 SDK 拒绝，防止路径过滤失效。`percent` 为 1～100 的整数。部分旧控制器会把 0 当成 100%，SDK 不接受 0。

- `methods` 接受 `IOMethod` 或大小写等价的操作名，输出大写。请核对目标版本的 Toda 是否支持所选操作。`IOCTL` 仅随 2.8.10 的用例一起验证清单。
- `IOAttrOverride` 只发送指定属性，保留显式的零。时间戳使用 `IOTimespec(sec=..., nsec=...)`。该动作不能用 `methods` 缩小范围，请限定路径。
- `mistake` 需要明确指定读或写，`filling` 可选 `zero` 或 `random`。**写操作有持久性**。删除规则只能停止后续扰动。使用全新的可销毁文件，保留原始内容和摘要，结束后重新读回、对账并按需重建。不要使用业务卷。

[实测](../tests/integration/test_live_io.py)在同一个内存卷设置目标和旁路文件，分别检查读取耗时、错误码、文件权限和单字节变化。单独的写入用例核对撤销后已写字节仍然变化、重新写入恢复以及旁路文件摘要不变。

## P0 · CPU 和内存

```python
cases += [
    StressChaos.create_cpu(**scope, workers=1, load=25),
    StressChaos.create_memory(**scope, size="32MiB", workers=1, oom_score_adj=100),
    StressChaos.create_combined(
        **scope, cpu=CPUStressor(workers=1, load=25),
        memory=MemoryStressor(workers=1, size="32MiB"),
    ),
    StressChaos.create_raw(**scope, stressng_stressors="--cpu 1 --cpu-load 25 --timeout 10s"),
]
```

[StressChaos](https://chaos-mesh.org/docs/simulate-heavy-stress-on-kubernetes/) 优先用结构化参数。`create_cpu` 默认 1 个 worker、50% 负载，`create_memory` 默认 1 个 worker、16 MiB。明确设置目标 Pod 的 CPU 和内存上限。`options` 会传给底层工具，后面的参数可能覆盖前面的值。内存大小可以是字节、带单位的量或整数百分比，`MB` 与 `MiB` 的含义不同。

- `time="5s"` 表示内存增长时间，`duration` 控制整个实验时长。`stressors.memory.time` 从 2.8.9 才有。设置此字段后，SDK 在创建前会额外预检。若服务端改变或裁剪该值，抛出 `chaos_sdk.ValidationError`，避免意外立即分配。
- `stressngStressors` 为实验性原始格式。[2.8.7](https://github.com/chaos-mesh/chaos-mesh/blob/v2.8.7/controllers/chaosimpl/stresschaos/impl.go#L65-L87) 和 [2.8.10](https://github.com/chaos-mesh/chaos-mesh/blob/v2.8.10/controllers/chaosimpl/stresschaos/impl.go#L65-L87) 会接收字符串，却没有把参数交给守护进程。当 `AllInjected=True` 而目标无工作进程 ID 时，SDK 等待会抛出 `ExperimentFailedError`。同步注入会尝试回滚。结构化组合压力也会逐个目标检查两种进程 ID。
- [实测](../tests/integration/test_live_stress_time.py)使用 cgroup v2 CPU 时间差和匿名页增量。`memory.current` 还包括加载程序时的文件缓存，单看它可能误判内存压力。同步检查进程身份、OOM 计数、对照 Pod 和撤销后的读数。

## P0 · DNS 应答

```python
cases += [
    DNSChaos.create_error(**scope, patterns=["backend.chaos-lab.svc.cluster.local"]),
    DNSChaos.create_random(**scope, patterns=["backend.chaos-lab.*", "db-?.lab"]),
]
```

[DNSChaos](https://chaos-mesh.org/docs/simulate-dns-chaos-on-kubernetes/) 需要部署 Chaos DNS Server。`?` 匹配一个字符，`*` 只能出现在结尾。普通域名会转为小写并去掉末尾的根点。省略 `patterns` 会影响全部域名，显式空列表会被拒绝。Pod 内多个容器可能共享 DNS 路径，使用独立 Pod 做对照。

[实测](../tests/integration/test_live_dns.py)同时检查命中的域名、旁路域名和对照 Pod。区分 DNS 服务端错误码 2 与一般查询超时。随机地址只比较解析结果，**不建立到该地址的连接**。连续实验使用独立域名，避免缓存把上一次的应答带入下一次。

## P1 · 时钟偏移

```python
cases += [
    TimeChaos.create_offset(**scope, time_offset="+30s"),
    TimeChaos.create_offset(
        **scope, time_offset="-10s",
        clock_ids=[ClockID.REALTIME, ClockID.MONOTONIC],
    ),
]
```

[TimeChaos](https://chaos-mesh.org/docs/simulate-time-chaos-on-kubernetes/) 默认显式选择 `CLOCK_REALTIME`。`time_offset` 接受非零、有符号的时长，支持 `-1m30s` 等复合值。目标需要有可被注入的已运行进程。临时 `kubectl exec date` 可能读到新进程的正常时钟。

[实测](../tests/integration/test_live_stress_time.py)由常驻进程以 `CLOCK_MONOTONIC_RAW` 为参照测量两种时钟。单独改变实时、单调以及同时改变两种时钟都应验证。绝对时间睡眠也可能被偏移，探针使用相对等待，控制端在目标外计时。业务自己的租约、选主与重试仍需单独验证。

## P1 · Java 方法、进程和 SQL

```python
method = dict(class_name="JvmProbe", method="target", **scope)
cases += [
    JVMChaos.create_latency(**method, latency=350, rule_name="target-delay"),
    JVMChaos.create_return(**method, return_value="19"),
    JVMChaos.create_exception(**method, exception='java.lang.IllegalStateException("probe")'),
    JVMChaos.create_stress(**scope, cpu_count=1),
    JVMChaos.create_gc(**scope),
    JVMChaos.create_rule_data(**scope, rule_data="""RULE sdk-probe
CLASS JvmProbe
METHOD target
AT ENTRY
IF true
DO return 23;
ENDRULE
"""),
    JVMChaos.create_mysql(
        **scope, mysql_connector_version="8", database="lab", table="sample",
        sql_type="select", latency=350,
    ),
]
```

[JVMChaos](https://chaos-mesh.org/docs/simulate-jvm-application-chaos/) 使用 Byteman。需要允许动态附加的 JVM、兼容的守护进程镜像和可写的代理目录。建议一个目标容器只运行一个 JVM。[2.8.10 控制器](https://github.com/chaos-mesh/chaos-mesh/blob/v2.8.10/controllers/chaosimpl/jvmchaos/impl.go) 没有将 `pid` 转交安装调用，不能依靠它隔离多个 JVM。

- `name` 对应 Kubernetes 资源名。`rule_name` 单独对应 `spec.name`。省略规则名或端口时采用 webhook 默认值。延迟为整数毫秒。
- 返回表达式、异常构造表达式与原始规则都只能使用可信内容。`exception` 动作用不带 `new` 的异常构造表达式。`stress` 选择 `cpu_count` 或 `mem_type` 其一，内存类型有 `heap` 和 `stack`。内存故障可能使 JVM 退出。
- `mysql` 支持 Connector/J 主版本字符串 `"5"` 和 `"8"`，选择 `latency` 或普通异常消息 `exception` 其一。没有库、表、语句过滤条件时匹配范围会扩大。执行 SQL 时显式带库名，检查不命中的表仍可访问。
- [JDK 实测](../tests/integration/test_live_jvm.py)核对方法结果、控制方法、耗时、显式 GC 和 CPU 使用量。[SQL 实测](../tests/integration/test_live_jvm_mysql.py)使用两版 Connector/J 与 Pod 内回环 MariaDB，分别验证命中与旁路查询。堆、栈耗尽仅做清单和参数校验。

## P1 · 专用块设备

```python
cases.append(BlockChaos.create_delay(
    **scope, volume_name="scratch", latency="120ms", jitter="8ms", correlation="0.25",
))
manifests = [model.to_crd() for model in cases]
```

[BlockChaos](https://chaos-mesh.org/docs/simulate-block-chaos-on-kubernetes/) 依赖匹配客体内核的 chaos-driver。`volume_name` 填 Pod 的 `volumes[].name`。上游[卷选择器](https://github.com/chaos-mesh/chaos-mesh/blob/v2.8.10/pkg/selector/nodevolumepath/selector.go) 支持 hostPath 和已绑定到 hostPath 或 local PV 的 PVC。普通 emptyDir 无法作为块设备目标。

**只允许在独占、可销毁设备上验证。** 守护进程会解析整块底层设备并改变调度器。不要使用根盘、共享卷或与其他负载共享底层盘的分区。确认守护进程能解析与应用一致的挂载路径。`jitter` 默认 `0ms`，不得超过延迟或 2147483647 纳秒。`correlation` 为 0～1 的小数字符串，默认 `"0"`。

[专用设备测试](../tests/integration/test_live_block.py)在同一常驻进程中对两个不同设备交替直读 20 次，核对 P10、P50、P95 和每次读取的 SHA-256。回收后再次读盘。[2.8.10 守护进程](https://github.com/chaos-mesh/chaos-mesh/blob/v2.8.10/pkg/chaosdaemon/blockchaos_server_linux.go) 回收延迟规则后可能保留 `ioem-mq` 调度器。记录原调度器，在所有相关实验结束后由节点管理员核对和恢复，或销毁该测试节点。SDK 不会改写宿主机内核参数。
