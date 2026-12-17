# lib 公共库

[代码空间](../../src/README.md#2-libs) · [源码](../../src/lib/)

`lib` 为宿主命令和集群内控制器提供统一的技术接口，只依赖标准库。调用方负责业务规则、实验编排、结果判定和输出格式。

## 模块与实现

| 模块 | 能力 | 实现状态 |
| --- | --- | --- |
| [kubernetes](../../src/lib/kubernetes/) | `Cluster` 封装 kubectl 读取、资源快照、apply、exec、logs、scale 和等待，`incluster` 负责集群内 API 请求 | 宿主与集群内传输均已实现 |
| [metrics](../../src/lib/metrics/) | 解析与筛选 Prometheus 文本，读取 Metrics Server 用量和逐 Pod 应用计数 | 已实现 |
| [storage](../../src/lib/storage/) | 原子写入 JSON、追加 JSONL、严格读取两类文件 | 已实现 |
| [config](../../src/lib/config/) | 加载配置与契约、校验必填字段，计算 `sha256`、`paramsSha256` 和 `manifestSha256` | 已实现 |

## 集群传输

宿主侧复用当前会话的 [Cluster](../../src/lib/kubernetes/client.py)。`Cluster.run` 使用显式 kubeconfig 和 context，分别以 `request_timeout_seconds` 和 `operation_timeout_seconds` 控制请求和进程时限。注册 `trace` 后，每次执行回调一次，提供命令、标准输出、标准错误和退出码。非零退出、超时或启动失败均抛出 `KubernetesError`，保留已捕获的输出。超时和启动失败的跟踪记录用 `-1` 标记。

- `cluster.scale(kind, name, replicas, namespace=...)` 先读取当前副本数，再通过 `--current-replicas` 防止覆盖并发更新。Deployment 还会回读实际副本数、就绪数与收敛状态。需要等待就绪时调用 `cluster.wait_workload`。
- `cluster.read_resources(namespace=..., deployments=...)` 读取节点、所有命名空间的 Pod、指定的 Deployment，以及目标命名空间的配额、ReplicaSet 和事件。`nodeResources` 按已调度且未结束的 Pod 的资源请求量计算每个节点的已分配和剩余额度。
- `cluster.exec` 可从标准输入传送执行器脚本，`cluster.logs` 读取指定时间之后的日志。

[模块级入口](../../src/lib/kubernetes/__init__.py) `scale_deployment` 和 `read_resources` 保留原签名，按传入的连接参数构造客户端，再调用对应实例方法。兼容入口以 `timeout_seconds` 设置请求时限，进程时限保留原有的额外缓冲。

集群内控制器通过 [incluster.request](../../src/lib/kubernetes/incluster.py) 使用 ServiceAccount 直连 API，每次请求重新读取 token 并验证 CA。接口支持超时与 JSON Merge Patch。配置缺失或请求失败时直接报错，不回退到宿主 kubectl。

## 应用请求计数

[lib.metrics](../../src/lib/metrics/__init__.py) 通过 `metrics_path(service)` 和 `request_counter_name(service)` 提供抓取路径和计数器名，口径见 [T02 字段字典](../tasks/T02_字段字典.md#通用口径)。`parse_text` 将样本值放在 `value`，可选时间戳单独放在 `timestampMs`。

- `select(samples, request_counter_name(service))` 返回该服务的全部请求计数样本。`request_route(sample, service)` 在 Catalog 中依次读取 `route`、`url`、`path`、`uri`，在 Spring 服务中优先读取 `uri`，其次读取 `route`。当前商城镜像的 Gin 计数器使用 `url`。接流探针和业务流量过滤共用这套标签读取规则。
- `request_counter_samples(samples, service)` 排除健康检查和监控抓取，保留成功与失败的业务请求。观测和控制器用 `request_total` 汇总这些样本。真实的零值有效，缺少业务序列时抛出 `MetricsError`。窗口有效性由调用方判定。
