# 2026-12-13 B｜observe 事件启动基线（D 的 events 缺陷报告修复）

- 分支：`fix/t02-events-baseline`（自 `012fe44` 切出）；对应 D 的 `T02-observe-events-report.md`（2026-12-13，基线 `6c3d48b`）。
- 涉及路径：`course/src/cli/commands/observe/sampler.py`、`course/src/cli/services/{events,test_events}.py`、`course/docs/tasks/T02_字段字典.md`。
- 结论：缺陷成立并已修复；修复后 115 项离线测试全绿（新增 4 项基线用例）；真机复测留维护窗口。

## 缺陷（D 报告，确认成立）

`observe` 的 `seen_events` 初值为空集，首次采样把集群中当时存在的全部历史事件（含前一天 `status --check` 的 HPA 测试残留）写入 `events.jsonl`：实测 236 条全部早于启动时刻，污染 T04 按触发时刻归因与三组对照之间的隔离。采集能力本身正常（受控删 Pod 的 6 条事件全部正确落在窗口内），load / cluster / summary 均正常。

## 做了什么

- 采用报告建议的方案 2（启动基线）：`run()` 启动时先对两个命名空间全量拉一次事件，只把去重键记入 `seen_events`（`prefill_seen`），不写盘；后续采样经 `select_new_events` 只写入基线之后出现的事件。
- 去重键构造与筛选下沉为 `services/events.py` 的纯函数（`dedup_key` / `prefill_seen` / `select_new_events`），sampler 不再手写 key 拼装；启动日志输出基线标记数。
- 字段字典 events 公共字段补一句口径：k8s 事件以 observe 启动时刻为基线，历史事件不入记录。
- 新增 4 项离线测试：预填后历史事件不再入选、基线后新事件入选、同一事件不重复、命名空间独立去重（覆盖报告建议的三类用例）。

## 说明

- 同一事件在运行期间 count 递增（resourceVersion 变化）会被视为新事件写入，其 `ts` 取 `lastTimestamp` 即本次发生时刻，语义正确。
- D 报告附带确认正常的部分（load 8 窗口、cluster 三类记录、summary 分立、invalidWindows 原因）与实现一致，无需改动。

## 下一步（谁的什么）

- 网络恢复后推送分支并开 PR，A review 合并；维护窗口用 PROBE-EVENTS 方式复测一次（启动基线数 >0、运行期间事件正常捕获）。

## 引用

- 报告：`T02-observe-events-report.md`（D，2026-12-13，微信发送）。
- 字段口径：`course/docs/tasks/T02_字段字典.md`；上一阶段：`course/docs/log/20261211-B-review-fixes.md`。

## 追加（2026-12-14）：A review P1——基线读取失败的场景

- A 离线复现：某命名空间基线读取失败（如首次超时）时未建立基线却照常采样，下一轮把旧事件当新事件写入，且 observe 仍返回 ok=true。
- 修复：基线建立抽为 `sampler.build_events_baseline`，按命名空间独立重试（默认 5 次、间隔 2s），两个命名空间都建立基线后才进入采样循环；重试耗尽返回 `ok=false`、`code=baseline_failed`、exit 1，明确采集失败。
- 补采样器层回归测试（`cli/commands/observe/test_observe.py`）：首次失败恢复后旧事件不落盘且新事件只写一次、重试耗尽返回 None、两命名空间都入基线、失败命名空间独立重试。
- 验证：141 项离线测试全绿。
