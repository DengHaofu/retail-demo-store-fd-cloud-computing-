# autoscaler 容量控制器

[代码空间](../../src/README.md#4-autoscaler) · [源码](../../src/autoscaler/) · [项目主线](../TEAM.md)

控制器已实现双服务共享预算决策、串行协调循环、集群内适配器和只读 API。策略以 [params.json](../../deploy/control/autoscaler/params.json) 为准。`PROVISIONAL` 标记的容量参数只用于开发联调，待 S0 标定后冻结。

## 模块边界

| 模块 | 职责 |
| --- | --- |
| [main.py](../../src/autoscaler/main.py) | 管理进程、信号和 HTTP 服务，保留供部署镜像校验的 `load_config(path)` 入口 |
| [runtime.py](../../src/autoscaler/runtime.py) | 读取配置、计算原文件摘要，解析策略并组装控制器。资源读取、指标读取和副本执行共用一个 `KubeView` |
| [core](../../src/autoscaler/core/) | 接收时间、历史与观测，输出副本意图。纯决策不读取网络、文件或系统时钟 |
| [ports.py](../../src/autoscaler/ports.py) | 定义单轮观测 `Observation`、采集目标 `PodTarget`，以及 `MetricsReader`、`ResourceReader`、`ReplicaExecutor`、`DecisionRecorder` 四个协议 |
| [controller.py](../../src/autoscaler/controller.py) | 串行执行协调循环，管理历史状态和停止保护 |
| [adapters](../../src/autoscaler/adapters/) | 通过 `lib.kubernetes.incluster` 访问集群 API，通过 `lib.metrics` 获取各服务的计数器名并汇总逐 Pod 业务请求 |
| [api.py](../../src/autoscaler/api.py) | 只读快照接口 `/healthz`、`/readyz`、`/status` 和 `/metrics` |

### 决策核心

从 [core.decision.decide](../../src/autoscaler/core/decision.py) 进入。调用方可传原始策略或已由 [policy.py](../../src/autoscaler/core/policy.py) 校验的 `Policy`。[demand.py](../../src/autoscaler/core/demand.py) 逐服务计算候选副本数、稳定窗口和保护下限。[budget.py](../../src/autoscaler/core/budget.py) 先分配总预算，再按当前可用资源限制立即扩容的数量。`decide` 汇总为 `DecisionResult`，其中 `changes` 只包含需要写入的服务，`history` 交给下一轮复用。

### 集群适配器

[cluster.py](../../src/autoscaler/adapters/cluster.py) 统一处理 API 路径和请求超时。[resources.py](../../src/autoscaler/adapters/resources.py) 读取节点、所有命名空间的 Pod、业务配额和各目标 Deployment。按命名空间和选择器匹配目标，从同一份 Pod 列表生成资源快照和指标采集目标。终止中的 Pod 仍计入资源占用，退出采样集合。

[metrics.py](../../src/autoscaler/adapters/metrics.py) 读取一次 PodMetrics，对运行中的目标汇总 CPU，仅抓取其中已就绪 Pod 的业务计数。两服务正常周期共发出 6 次 Kubernetes GET，不含应用指标抓取和副本写入。清单每轮重读，采集期间新出现的 Pod 从下一轮开始参与。各资源和指标仍有各自的采集时间。

[execution.py](../../src/autoscaler/adapters/execution.py) 只向登记的 Deployment 发送副本修改请求，并提供独立的 JSONL 记录器。

## 一个决策周期

1. 读取本轮观测。资源读取失败时跳过本轮写入。按服务和 Pod UID 保留上次计数，用差分计算 QPS。新 UID 不能继承旧实例的计数。CPU 样本缺少采样时间、容器用量不全，或样本提供的 UID 与本轮目标不符时，该服务 CPU 信号无效。
2. QPS 除以单 Pod 容量，CPU 用量除以单 Pod 的 CPU 请求量与目标利用率之积。取有效信号中较大的副本需求，应用容差、取整和副本上下限。启动时用当前副本数初始化稳定窗口。缩容参考窗口内的最高建议值。
3. 先为每个服务保留最低副本及受保护的副本。指标缺失、无效或过期时，其他服务不能通过预算竞争回收该服务的现有副本。有效的单项信号仍可触发扩容。
4. 在配额和单节点 CPU、内存均允许时，逐个副本分给单位副本压力最大的服务。压力相同时按配置顺序处理。记录未满足量，执行时遵守步长限制。已承诺给 Pending 或尚未创建的 Pod 的空间先扣除，正在终止的 Pod 释放资源后才可复用。
5. 各服务单独记录写入结果。任一写入失败或返回结果缺失时，本轮失败，`lastSuccessAt` 不更新，`/readyz` 返回 503，直至后续周期成功。

## 运行与交接

- **启动**　由 `cli deploy autoscaler` 安装或切换控制器。按 TEAM A09 使用同集群单副本 Deployment 和 `Recreate` 更新策略，保证只有一个实例写目标副本数。
- **配置**　启动时读取 ConfigMap 挂载的 JSON，校验并解析一次策略，此后每轮复用。集群内通过 ServiceAccount 访问 API，将 `requestTimeoutSeconds` 传给每次请求。宿主 kubectl 传输只用于 CLI 与开发调试。
- **协调**　一个串行循环共同核算两个服务的预算，只写目标副本数，冲突规则确定且可回溯。范围不含调度器替换、节点扩缩容、Pod 资源规格修改、全局最优求解或预测。
- **观测**　每周期向 stdout 输出每个服务的 JSONL 决策记录，由 `observe` 归一为决策事件。`signals.qps` 和 `signals.cpu` 分别保留 `at` 和 `windowSeconds`，未知窗口记为 `null`。`cli status` 经 Pod 代理读取健康状态、最近周期与实际配置摘要，`cli check` 只读核验控制器就绪状态。
- **停止**　`cli stop` 先停控制器。收到 `SIGTERM` 后停止新决策，允许在途写入完成。尚未发出的写入记为 `skipped`，中断的批次不刷新最近成功时间。
