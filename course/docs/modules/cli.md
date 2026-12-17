# CLI 命令入口与输出契约

[代码空间](../../src/README.md#3-cli) · [源码](../../src/cli/)

从 `course/src` 运行 `python -B -m cli --help`。每次调用执行一条命令，参数定义见 [__main__.py](../../src/cli/__main__.py)。各组命令的参数、示例、实现进度和产出在对应文档中维护。

| 命令组 | 适用场景 |
| --- | --- |
| [部署与模式切换](cli/deploy.md) | 安装、切换模式、查看平台状态、验收、恢复或手动调整副本 |
| [查询与事件](cli/query.md) | 只读查询服务、Pod 和事件流 |
| [观测](cli/observe.md) | 采样服务与预算，归一事件并写入记录 |
| [压测](cli/load.md) | 按计划发压，写入负载窗口及核验结果 |

## 服务分层

```mermaid
flowchart TB
    A["入口 cli.__main__ / output"] --> B["命令 cli.commands：deploy / query / observe / load"]
    B --> C["服务 cli.services：settings / runtime / manifests / state / events / records"]
    C --> D["技术 lib：kubernetes / metrics / config / storage"]
```

[commands/](../../src/cli/commands/) 的子包各自负责命令流程。共享规则下沉到 [services/](../../src/cli/services/)，服务层不反向导入命令。

| 服务 | 职责 |
| --- | --- |
| `settings.py` | 项目配置的唯一解析入口，按需读取部署索引指向的配置 |
| `runtime.py` | 通过 `Session` 统一组装公共依赖，每次命令复用一份 `ProjectSettings` 和一个 `Cluster` |
| `manifests.py` | 渲染清单、生成资源目录、派生 namespace。只读命令使用 `overlay_namespace`，部署流程用渲染结果校验 |
| `state.py` | 判断实时副本控制模式，单独处理部署恢复与失败阶段 |
| `events.py` | 转换和合并 Kubernetes 事件、Pod 生命周期和控制器决策，采集由观测命令执行 |
| `records.py` | 汇总一次运行的记录并展示路径，不检索其他运行 |

- `query`、`events`、`observe` 和 `load run` 直接使用 `Session()`。首次访问命名空间时只读取 overlay 中的 `namespace` 并缓存结果，无需渲染清单、创建部署证据目录或获取操作锁。观测和压测仍按参数写入运行记录。
- 部署命令组由 `DeployContext` 持有本次命令的 `Session`。会话校验完整部署配置，客户端将命令跟踪信息交给 `DeployContext` 记录。部署侧从渲染并校验过的 `Catalog` 取得命名空间，管理证据、操作锁和执行状态。普通 `status` 也保留诊断证据，只有变更操作才需要获取锁。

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
