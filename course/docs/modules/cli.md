# CLI 命令入口与输出契约

[代码空间](../../src/README.md#3-cli) · [源码](../../src/cli/)

从 `course/src` 运行 `python -B -m cli --help`。每次调用执行一条命令，参数定义见 [__main__.py](../../src/cli/__main__.py)。各组命令的参数、示例、实现进度和产出在对应文档中维护。

| 命令组 | 适用场景 |
| --- | --- |
| [部署与模式切换](cli/deploy.md) | 安装、切换模式、查看平台状态、核验就绪情况、恢复或手动调整副本 |
| [查询与事件](cli/query.md) | 只读查询服务、Pod 和事件流 |
| [观测](cli/observe.md) | 采样服务与预算，归一事件并写入记录 |
| [压测](cli/load.md) | 按计划发压，写入负载窗口及核验结果 |

## 服务分层

```mermaid
flowchart TB
    A["入口 cli.__main__ / output"] --> B["命令 cli.commands：deploy / query / observe / load"]
    B --> C["服务 cli.services：部署与平台、查询、采样、压测"]
    C --> D["技术 lib：kubernetes / metrics / config / storage"]
    B --> S["共享规则 cli.services.shared"]
    C --> S
    S --> D
    B -->|运行记录| D
```

[commands/](../../src/cli/commands/) 的各命令组独立编排一次用例，选择可选步骤，管理前台循环、信号和证据。[services/](../../src/cli/services/) 负责取数、业务判断、执行与复核，可调用 Lib。服务不导入命令，不接收 `DeployContext` 或命令行参数对象，不输出 CLI 结果。写操作在关键步骤前通过回调复核 Lease。

[shared/](../../src/cli/services/shared/) 集中管理配置、操作锁、集群资源判断和事件转换。命令和业务服务都可以使用这些模块。`shared` 不导入外层业务模块。组装会话的 `runtime.py` 还需要清单和记录服务，因此保留在 `services/`。

| 共享模块 | 职责 |
| --- | --- |
| [settings](../../src/cli/services/shared/settings.py) | 根据部署索引按需读取项目配置，解析路径和模式参数 |
| [guard](../../src/cli/services/shared/guard.py) | 校验集群与命名空间归属，管理 Lease，读写平台操作记录 |
| [resources](../../src/cli/services/shared/resources.py) | 识别业务服务和副本控制模式，统一转换 Pod 基础字段、容器重启次数、就绪地址数与工作负载副本状态 |
| [events](../../src/cli/services/shared/events.py) | 将 Kubernetes 事件、Pod 状态变化和控制器决策日志转换为统一的事件记录 |

| 服务 | 职责 |
| --- | --- |
| `runtime.py` | 通过 `Session` 统一组装公共依赖，每次命令复用一份 `ProjectSettings` 和一个 `Cluster` |
| [images](../../src/cli/services/images/) | `prepare_images` 先检查模式和依赖，再准备商城与所需的控制器镜像。包内封装 Docker、kind 导入及运行镜像核验 |
| [manifests](../../src/cli/services/manifests.py) | `load_catalog` 校验商城目录，`render_manifest` 派生固定基线、目标对象和部署身份，不写集群 |
| [state](../../src/cli/services/state.py) | `diagnostic_snapshot` 汇合现场与操作记录，`deployment_identity` 选择对应模式的身份字段，`read_budget` 计算资源预算，`check_status` 根据当前事实判断是否就绪 |
| [rollout](../../src/cli/services/rollout/) | `plan_deployment` 决定安装、重建、切换或复用，`apply_deployment` 复核计划并执行，部署完成与独立验收共用 `verify_deployment` |
| [workloads](../../src/cli/services/workloads.py) | `scale_service` 保留伸缩触发证据，`stop_workloads` 保留数据及未完成恢复的保护状态，`reset_business_data` 校验卷并清理业务数据 |
| [probes](../../src/cli/services/probes.py) | 部署购物冒烟、DynamoDB 建表与业务恢复所需的读写及核对 |
| [views](../../src/cli/services/views.py) | `query_services`、`query_pods`、`query_events` 查询实时视图，只从显式指定的目录补充记录 |
| [sampling](../../src/cli/services/sampling.py) | `start_sampling` 建立事件基线，`Sampler.sample` 维护单次运行内的指标差分、Pod UID 和事件去重 |
| [load](../../src/cli/services/load.py) | `prepare_load` 校验计划并定位执行器，`LoadRun.run_next` 执行单窗，`LoadRun.summarize` 只读核验负载记录 |
| [records](../../src/cli/services/records.py) | `summarize` 汇总一次运行的记录并写入摘要，不检索其他运行 |

- `query`、`events`、`observe` 和 `load run` 直接使用 `Session()`。首次访问命名空间时只读取 overlay 中的 `namespace` 并缓存结果，无需渲染清单、创建部署证据目录或获取操作锁。观测和压测仍按参数写入运行记录。
- 部署命令组由 [DeployContext](../../src/cli/commands/deploy/context.py) 持有本次命令的 `Session`，命令直接从 `settings` 读取配置，从 `catalog()` 获取缓存的商城目录。会话校验完整部署配置，客户端将命令跟踪信息交给 `DeployContext` 记录。部署侧从渲染并校验过的 `Catalog` 取得命名空间，管理证据、操作锁和执行状态。`status` 和 `status --check` 都保留本地证据。只有变更操作需要获取锁。

## 输出与退出码

[output.py](../../src/cli/output.py) 规定命令结果。调用方用 UTF-8 解码 stdout 的单个 JSON 对象，日志走 stderr。帮助文本和 argparse 的用法提示由解析器输出。

| 退出码 | 含义 | 读取方式 |
| --- | --- | --- |
| `0` | 成功 | 读取 `schemaVersion`、`command`、`ok=true` 和命令结果 |
| `1` | 运行失败 | 读取 `ok=false` 及 `error.code`、`error.stage`、`error.message`，有证据时读取 `error.evidence` |
| `2` | 参数或用法错误 | 参数解析可能只输出用法提示。骨架命令也可用 `not_implemented` 表明尚未实现 |

`command` 保存实际命令路径，例如 `query services`。调用方原样记录返回的组件版本与证据路径，不解析日志或猜测文件位置。

## 进程约定

命令不等待标准输入。观测和压测以前台进程运行，支持 `SIGINT` 和 `SIGTERM` 收尾。评测层持有子进程，不依赖 PID 文件。查询直接读取指定记录和集群实时状态，无需常驻采集服务。
