# 2026-12-15 D｜experiments 模块拆分与能力复用

- PR：[#13](https://github.com/Jiadezhende/retail-demo-store/pull/13) · 分支 `refactor/experiments-modules` · 提交 `4fd6fd0`
- 涉及路径：`course/src/experiments/`、`course/src/README.md`
- 结论：纯结构整理，命令与行为不变；离线 218 项通过（拆分前后测试数一致）。

## 做了什么

按 A 复验后的提示检查能力复用与职责划分，不重复实现已有能力：

- 新增 `records.py`：共享 `parse_ts`、`read_rows`、`load_window`、`RESULT_KINDS`。原先 `analysis` / `continuity` 各有一份时间解析与窗口投影，`observation.interval` 也自行解析，现统一复用。
- 新增 `matrix.py`：`MatrixError`、`MATRIX_FIELDS`、`load_matrix` 从 `batch.py` 移出。
- 新增 `archive.py`：`attempt_dir`、`selected_attempt_dir`、`list_files`、`collect_archive` 归到归档布局；修正 `__main__` 跨模块调 `batch._list_files` 私有函数的问题。
- `manifest.py` 吸收原在 `__main__.py` 的身份构建与核对：`build_run_records`、`actual_load_params`、`actual_budget`、`detect_drift`；`_milli` / `_bytes` 重复实现合并为 `_number`；删除未调用的 `_collect_files`。
- `__main__.py` 只保留入口：347 → 201 行。
- 测试按被测模块拆分（README 硬约束 8）：`test_experiments.py`（652 行）拆为 `test_entry.py` / `test_manifest.py` / `test_matrix.py` / `test_batch.py` / `test_continuity.py` / `test_analysis.py`，与 A 的 `test_observation.py` 一致。

## 卡点与处理

- 首次用 PowerShell 改写文件时破坏了 UTF-8 编码（带 BOM/乱码），已从 git 恢复并改用 UTF-8 Python 脚本/编辑工具。
- 删 `batch.py` 的矩阵段时连带删掉了 `OBSERVE_WARMUP_SECONDS` / `OBSERVE_DRAIN_SECONDS`，由 A 的观测测试报错发现，已补回。

## 下一步

- 等 A 复核 #13。
- 继续 D 的主线：T04 独立形态连续性验证（集群 fixed 模式 + `cli scale` / `observe`）已在 `experiments continuity` 就绪，待实机跑通；T05 的 S0 标定方法等 C 给出后执行。

## 引用

- 任务：[T05 实验评价需求](../tasks/T05_实验评价需求.md)、[T04 请求连续性探索需求](../tasks/T04_请求连续性探索需求.md)
- 结构与硬约束：[代码空间结构](../../src/README.md) 第 5 节
- 记录口径：[T02 字段字典](../tasks/T02_字段字典.md)
