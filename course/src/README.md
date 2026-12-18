# 实验平台代码空间

在 `course/src` 下使用 Python 3.12+。从[课程索引](../docs/index.md)查看项目材料，分工见 [TEAM.md](../docs/TEAM.md)，目录归属见[协作规范](../docs/COLLABORATION.md)。

## 1. 总纲

`python -m cli` 执行单条操作，`python -m experiments` 负责编排、重试和归档。集群内的 `autoscaler` 只在自研控制模式下负责目标服务的副本决策。

### 四个包

| 包 | 入口 | 依赖 |
| --- | --- | --- |
| [lib](../docs/modules/lib.md) | 由其他包导入 | Python 标准库 |
| [cli](../docs/modules/cli.md) | `python -m cli` | `lib` |
| [autoscaler](../docs/modules/autoscaler.md) | `main.py` | 仅通过 `adapters` 接入 `lib` |
| [experiments](../docs/modules/experiments.md) | `python -m experiments` | `lib` 和 CLI 子进程 |

### 依赖方向

```mermaid
flowchart LR
    E["experiments"] -->|子进程| C["cli"]
    E --> L["lib"]
    C --> L
    A["autoscaler"] -->|adapters| L
```

### 服务分层

共享规则和组装方式见 [CLI 服务分层](../docs/modules/cli.md#服务分层)。以下八条硬约束适用于整个代码空间。

1. `lib` 只用标准库，不导入业务包。传输和存储实现留在这一层。
2. 集群访问、指标、落盘、配置与哈希分别经 `lib.kubernetes`、`lib.metrics`、`lib.storage`、`lib.config`。
3. 命令流程归 `cli.commands`，共享会话、业务操作、事件和记录规则归 `cli.services`。服务不导入命令，各命令子包不互相导入。
4. `autoscaler` 的 `core`、`ports` 零依赖。`controller` 只依赖这两层，`adapters` 是接入 `lib` 的唯一入口，`api` 只读控制器快照。
5. `experiments` 仅以子进程调用 CLI，可用 `lib` 处理记录与清单。禁止导入 `cli` 或 `autoscaler`、直连集群或直接修改副本。
6. 模式由代码定义，参数由数据提供。CLI 不把参数硬编码进清单，也不把清单写进代码。
7. 外部工具通过 CLI 获取集群状态、服务与 Pod 视图、事件和窗口指标，不直接调用 kubectl 或集群 API 取数。
8. `test_<模块>.py` 与被测模块同包，例如 `cli/services/test_manifest.py`。统一用 `unittest discover`，不另设 `tests/` 或模块清单。测试只做离线断言，不访问集群、不写证据目录。

### 平台集成测试

[独立集成测试](../integration/README.md)位于 `course/integration/`。四个业务包均不导入它。平台部署、切换、伸缩和恢复由真实 CLI 子进程执行。T01 的 `platform.py` 和 `probes.py` 可用 `cli.services` 与 `lib` 装配会话、锁及探针，做独立基线核验、故障注入和 CLI 无法提供的验证。不得导入 `cli.commands`。此例外仅限 T01 内部夹具，外部工具与 `experiments` 仍遵循上面的访问约束。

## 2. libs

[公共库](../docs/modules/lib.md)维护集群传输、指标、配置与持久化接口。

## 3. cli

[命令入口与输出契约](../docs/modules/cli.md) · [部署与模式切换](../docs/modules/cli/deploy.md) · [查询与事件](../docs/modules/cli/query.md) · [观测](../docs/modules/cli/observe.md) · [压测](../docs/modules/cli/load.md)

## 4. autoscaler

[容量控制器](../docs/modules/autoscaler.md)说明决策、控制循环、适配器及只读接口。

## 5. experiments

[实验编排](../docs/modules/experiments.md)说明矩阵执行、采集校验、实验身份、连续性验证与分析。

## 6. 跨包约定：记录与产物

[记录与产物](../docs/modules/records.md)说明三类记录的写入边界、单次运行目录和矩阵归档布局。

## 附录

### A. 状态

各包的实现进度和命令示例由上面的模块文档维护。平台验收结论见 [TEAM.md](../docs/TEAM.md#平台当前状态)。

### B. 起步命令

在 `course/src` 下查看命令帮助或运行四个包的离线测试，均无需集群。

```powershell
python -B -m cli --help
python -B -m experiments --help
python -B -m unittest discover -s . -p "test_*.py" -v
```

在 `course/` 下另跑集成执行器及场景的离线测试。使用模拟对象，不会启动真实场景。

```powershell
$previousPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = (Resolve-Path -LiteralPath ./src).Path
    python -B -m unittest discover -s integration -t . -p "test_*.py" -v
} finally {
    $env:PYTHONPATH = $previousPath
}
```
