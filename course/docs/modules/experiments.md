# experiments 实验编排与分析

[代码空间](../../src/README.md#5-experiments) · [源码](../../src/experiments/)

评测层负责矩阵、运行顺序、失败重试与归档。下列五个入口均已实现。在 `course/src` 下运行 `python -B -m experiments --help` 查看参数。需要访问集群时，评测层以子进程调用 CLI，读取退出码和 stdout JSON。

```text
experiments/
├─ __main__.py    入口：python -m experiments（run / analyze / continuity / continuity-scenario / continuity-analyze）
├─ matrix.py      实验矩阵的结构校验与加载
├─ batch.py       子进程调用、串行编排与重跑
├─ observation.py 观测基线、负载与采样窗口覆盖校验
├─ manifest.py    实验身份：构建、一致性校验、漂移核对
├─ archive.py     归档目录布局与文件清单
├─ records.py     三类记录的共享读取、UTC 时间解析与 load 窗口投影
├─ continuity/    扩容接流与缩容退出验证
└─ analysis/      关联、统计、绘图（plots.py 需可选依赖 matplotlib）
```

## 执行矩阵

`run` 使用调用方提供的矩阵。结构见 [matrix.py](../../src/experiments/matrix.py)。`experimentId` 标识本次实验，`runs` 列出各组的标签、模式、计划和摘要，`conditions` 声明预期条件。

```text
python -B -m experiments run --matrix <矩阵文件> --output-dir <新归档目录>
```

1. 按矩阵顺序执行。启用 `restore` 的组会先清空业务数据并回到 fixed，再经 `cli deploy <mode>` 切换模式、读取实际部署身份。
2. 先启动 `cli observe`。同一轮须有两个目标服务、带 UID 的 Pod 和预算行。首轮缺少差分，允许无效。
3. 启动 `cli load run`，与观测共用 `recordsDir`。压测期间持续监测观测进程，观测自行退出会令本次尝试失败。
4. 等待尾窗落盘并主动回收观测进程。失败或取消也会回收进程，保留已有记录。
5. `--retries` 控制重试次数。每次尝试使用独立目录，正式汇总只选择成功的尝试。失败组在 `runs.json` 中保留尝试、错误和证据路径，跳过成功清单。

## 采集校验

- **负载完整性**　独立核对 `stoppedEarly`、`windowsPlanned`、`windowsWritten`、`verification` 和实际 `load.jsonl`。执行器异常可能留下无效窗口，即使 CLI 报告成功，采集不完整仍返回 `capture_incomplete`。
- **覆盖范围**　时间戳须含显式时区，按 UTC 半开区间对齐。每个负载窗口须与至少一轮有效采样有正时长交集，该轮同时包含两个目标服务、带 UID 的 Pod 和预算。多窗口实验还须在发压期间至少完成一次完整有效采样。采样边界可以错位，无伸缩事件也可通过。

## 实验身份与归档

`manifest.json` 记录实验编号、模式、部署身份、负载、预算、压测位置与文件清单。跨组检查区分以下字段。

| 组别 | 字段 | 核对方法 |
| --- | --- | --- |
| 对照条件 | `version`、`imageDigest`、`loadParams`、`nodeBudget`、`loadLocation` | 三组须一致。版本和镜像取自真实部署，负载取实际计划和窗口数 |
| 策略 | `mode`、`paramsSha256`、`manifestSha256` | 按设计允许不同。摘要取自部署输出，清单摘要已含探针、preStop 和宽限期 |

`nodeBudget` 比较节点数、可分配 CPU 和内存、`businessQuota`、`controlReserved`。完整快照保留在 `snapshot`，采样时间、Pod UID 和实时用量不参与条件比较。矩阵声明与实测不符时报 `condition_drift`，指出组别和字段。

正式归档的 `meta.md`、结论和图放入 `course/docs/experiments/<id>/`。原始数据留在本地，目录布局见[代码空间第 6 节](../../src/README.md#6-跨包约定记录与产物)。

## 离线分析

`analyze` 汇总已有记录。以下示例以单次运行的 `records` 目录为输入。矩阵结果应选择对应组成功尝试的记录目录。

```powershell
python -B -m experiments analyze --records-dir ../.evidence/experiments/E01/records --output-dir ../.evidence/experiments/E01/analysis
python -B -m experiments analyze --records-dir ../.evidence/experiments/E01/records --output-dir ../.evidence/experiments/E01/analysis --no-plots
```

默认导出 `summary.json` 和 CSV。绘制 PNG 需要可选的 matplotlib，缺失时返回 `figuresSkipped=true`。只需表格时加 `--no-plots`。

## 单服务连续性

**以下两种触发方式均会改动副本，请分别使用。** 独立场景要求 fixed 模式、无 HPA 和控制器。正式自研控制器运行只观察，不手动伸缩。

- `continuity` 通过 `cli scale` 触发一次副本变化，将触发消息并入指定目录的 `events.jsonl`。
- `continuity-scenario` 先核对目标的期望、实际和就绪副本数。取得基线后持续发压，按计划依次触发 C1 扩容和 C2 缩容，归档两次触发消息。提前停止、核验失败、窗口缺失或观测回收异常均返回失败，保留已有记录。

```powershell
python -B -m experiments continuity --experiment-id E01 --service carts --replicas 2 --records-dir ../.evidence/experiments/E01/records
python -B -m experiments continuity-scenario --experiment-id T04 --service carts --plan cli/commands/load/plans/smoke.json --records-dir ../.evidence/experiments/T04/records --base-replicas 1 --up-replicas 2 --up-at 35 --down-at 75
```

独立场景与矩阵共用采集校验。仅当伸缩目标有完整 Pod UID 且标记 `partial=true`，同轮另一目标和预算有效时，独立场景允许以 `coverage` 返回指标缺失诊断。原始无效采样仍然无效，多窗口实验仍须在发压期间至少有一次完整有效采样。正式 `run` 不适用这条例外。

### 按触发窗口归因

```powershell
python -B -m experiments continuity-analyze --records-dir ../.evidence/experiments/T04/records --service carts --output-dir ../.evidence/experiments/T04/analysis
```

`continuity-analyze` 按服务对齐触发、Pod 生命周期和负载窗口。指定的服务没有触发时返回未归因。省略 `--service` 时沿用选中触发的服务。同一服务优先采用 `scale` 的实际触发时间，没有手动触发时采用观测时间。

标准输出和 `continuity.json` 的 `transitions` 按时间列出每次触发。满足 `start <= triggerAt < end` 的窗口单列在 `window`，保留 `results`、`latencyMs`、有效性和原因，未命中则为 `null`。前后统计只计相邻触发之间的完整有效窗口。顶层 `trigger`、`triggerAt`、`before` 和 `after` 对应首次触发。分析不推断单条请求。
