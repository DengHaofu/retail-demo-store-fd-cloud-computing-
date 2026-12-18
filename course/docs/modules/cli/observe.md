# CLI 前台观测

[CLI 契约](../cli.md) · [前台命令](../../../src/cli/commands/observe/sampler.py) · [采样服务](../../../src/cli/services/sampling.py)

`start_sampling` 在业务和控制命名空间建立事件基线，重试耗尽则报告 `baseline_failed`。每次 `Sampler.sample()` 按 Pod UID 关联计数，返回同一窗口的服务、Pod、预算和事件。`observe` 命令控制时长、间隔与信号，在调用方指定的目录中追加记录，不改动副本。

## 启动与收尾

在 `course/src` 下执行。`--records-dir` 必填。同一次实验的观测与压测使用同一记录目录，下一次运行另选目录。

```powershell
python -B -m cli observe --records-dir ../.evidence/experiments/E01/records --duration 300
```

`--duration` 的单位为秒，传入时须为正整数。省略后持续运行到收到停止信号。正常结束或收到 Ctrl+C 时汇总已写入的记录。

## 输出

| 文件 | 写入时机 | 内容 |
| --- | --- | --- |
| `cluster.jsonl` | 每轮采样 | 目标与其他服务、Pod 状态、窗口指标和节点预算 |
| `events.jsonl` | 事件发生时 | 伸缩触发、Pod 生命周期、控制器决策和异常 |
| `summary.json` | 正常收尾时 | 记录条数、时间范围、无效服务窗口和事件类别 |

查询和采样通过 [shared/resources.py](../../../src/cli/services/shared/resources.py) 共用 Pod 基础字段、容器重启次数、就绪地址数和副本状态。采样单独维护跨窗口差分，非伸缩目标的 `requestsValid` 为 `null`。

首轮采样缺少差分基线，后续窗口也可能因指标缺失或计数异常而无效。读取时同时检查 `window.valid`、`partial` 和 `reason`，保留缺失值。事件转换由 `cli.services.shared.events` 负责，收尾汇总由 `cli.services.records` 负责。
