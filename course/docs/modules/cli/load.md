# CLI 计划压测

[CLI 契约](../cli.md) · [源码](../../../src/cli/commands/load/)

四阶段负载执行与结果核验已实现。`load run` 在固定执行位置发压，按窗口记录压测端事实。三组对照必须使用相同的压测位置，执行器的资源开销计入集群预算。

## 运行示例

在 `course/src` 下运行。此命令对已部署的商城发出实际购物请求。`--plan` 和 `--records-dir` 均为必填项，同一次运行的压测和观测共用记录目录。

```powershell
python -B -m cli load run --plan cli/commands/load/plans/smoke.json --records-dir ../.evidence/experiments/E01/records
```

[smoke.json](../../../src/cli/commands/load/plans/smoke.json) 用于自检，[s0-unified.json](../../../src/cli/commands/load/plans/s0-unified.json) 提供统一负载的阶段结构。正式负载档位由 T05 标定后冻结。

## 窗口与核验

1. [压测服务](../../../src/cli/services/load.py) 的 `prepare_load` 校验计划并按阶段划分窗口，再选定 `deployment/checkout` 的就绪 Pod。每次 `LoadRun.run_next()` 调用 `executor.js` 在该 Pod 内用有界 Node 进程执行一个窗口的请求。执行器在每个流程的计划发送时刻检查 `maxConcurrency`，满载时只将当次流程计入 `unissued`，后续流程仍按计划尝试发送。
2. `runner.py` 每窗口追加一条 `load.jsonl`，原始输出保存在记录目录同级的 `raw/window-*.log`。执行器异常会留下无效窗口及原因。
3. 计划执行完毕或收到停止信号时，`LoadRun.summarize` 将已执行的窗口数与 `load.jsonl` 对照，核对窗口序号、发出数、结果分类和完成数。命令将核验结果随 `load-summary.json` 写入记录目录。集群侧订单核对由评测层负责。

`windowsWritten` 和 `verification.windows` 反映实际读到的负载记录数。`stoppedEarly` 由已执行窗口数与计划窗口数决定。执行了前两个窗口后正常停止时，记录序号 `[0, 1]` 仍可通过核验。执行了四个窗口却只留下 `[0, 1, 2]`，或出现重复、越界、乱序等问题，`verification.consistent` 为 `false`。

命令成功退出仍可能存在无效窗口。检查 `stoppedEarly`、`windowsPlanned`、`windowsWritten`、`verification.consistent` 和 `verification.validWindows` 后再使用结果。
