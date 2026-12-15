# 2026-12-13 D｜experiments 评测层实现

- PR：[#9](https://github.com/Jiadezhende/retail-demo-store/pull/9) · 分支 `feat/experiments-skeleton`
- 涉及路径：`course/src/experiments/`、`course/src/README.md`
- 结论：11 处 `TODO(D)` 全部实现；离线 158 项通过；用 SMOKE-T02 真实记录端到端验证 `analyze` 与 `run`。

## 做了什么

`experiments/` 从骨架补成可用实现，保持 README 硬约束 5：只经 subprocess 调 `python -m cli ...`，不 import `cli`/`autoscaler`，不直连集群、不改副本。

### `manifest.py`：三组一致性

字段分两类，这是核心设计：

- 条件字段 `version` / `imageDigest` / `loadParams` / `nodeBudget` / `loadLocation`：三组必须逐项一致
- 策略字段 `mode` / `paramsSha256` / `manifestSha256`：按对照设计不同

`validate()` 只比较条件字段。把 `manifestSha256` 归入策略字段是有意的：它覆盖渲染后商城清单**加目标模式对象**（HPA/控制器），按模式必然不同，跨组比较会误报。错误信息带字段名与组别，例如 `condition mismatch on loadParams: E01-B0={"rps":2} vs E01-B2={"rps":5}`。

### `batch.py`：矩阵、子进程、重试

- `load_matrix` 校验结构，拒绝重复 label、缺 hash、空 runs
- `invoke_cli` 只经 subprocess；stdout 必须是单个 JSON 对象，超时/非 JSON/`ok:false` 都返回结构化失败，不解析日志
- `run_matrix` 串行执行 `deploy <mode>` → `load run`，支持 `stop_event` 取消与 `retries` 重试

`recordsDir` 缺省取 `<output_dir>/<label>/records`，让 CLI 的记录目录直接落在归档位置（README 第 6 节：records 即单次 run 的 `--records-dir`）。初版要求矩阵显式给出，实测发现记录落在归档目录外、`files` 清单为空，已改。

### `analysis/`：窗口对齐与导出

- 以 `load` 窗口区间为基准归并 `cluster` 记录，没有对应数据时记 `clusterMissing` 而不是补零
- 无效窗口在 CSV 里数值列留空，不写 0
- `summarize` 导出 `summary.json` + 2 个 CSV + 3 张 PNG

### `continuity/`：两种形态

- `run_isolated`：先 `cli status` 确认 fixed 且无控制器，再 `cli scale`；触发消息原样搬运进 events（只搬运，不生成）
- `analyze`：按触发时刻切前后窗口；无触发时刻时明确标记不归因，不猜
- `archive_trigger`：从已有 scale 证据事后归档

## 图表：可选依赖

`course/src` 的基础运行只依赖标准库（README 硬约束 1）。绘图需要 matplotlib，因此做成可选：

- 缺失时 `analysis.summarize` 只出 CSV 与 summary，`analyze` 结果里 `figuresSkipped=true`，不报错
- `--no-plots` 可显式关闭
- 本机已装 matplotlib 3.11.2 验证出图

三张图：每窗口发出/完成、目标服务 QPS 均值与范围、结果分类计数。

实测修了两处可读性问题：

1. `issued == completed` 时两条线完全重合，先画的被后画的盖住。改用不同线型 + 标记，并在标题标注「两条曲线完全重合」。
2. QPS 图原本用图例标识服务，与 x 轴标签重复；改为柱顶标样本数 `n=`。

## 验证

- 离线 158 项通过（原 133 + 新增 25）
- 真实记录 `SMOKE-T02`：8 窗口全有效、`issued == completed == 182`、13 笔订单；QPS 只出现在 targets，非目标服务 `valid=false`
- `run` 端到端：`ok=true`，归档结构 `<output>/<label>/{manifest.json,records/,raw/}`，manifest 的 `files` 含 manifest 自身
- 三组一致性：条件一致通过、条件漂移拒绝
- 边界检查：`experiments/` 未 import `cli`/`autoscaler`

## 卡点与处理

- 旧测试 `test_run_matrix_reports_not_implemented` 断言骨架行为，实现后必然失败。改为断言「矩阵缺失返回用法错误」。
- `manifest.files` 初版在写盘前采集，导致清单里没有 manifest 自身。改为写盘后补采并重写一次。

## 下一步

- 矩阵样例文件 `plans/modes.json` 尚未入库：正式实验的编号、三组参数与负载档位依赖 S0 标定与 C 的控制器交付，冻结后再写。
- `continuity.run_isolated` 只做了 fixed 独立形态；并入 B2 的观察形态依赖 T03 控制器，等 C 交付后补。
- `analysis` 的评价口径（哪些指标进结论、如何判定改善/退化）由 T05 定，当前只做汇总不做判断。

## 引用

- 任务：`course/docs/tasks/T05_实验评价需求.md`、`course/docs/tasks/T04_请求连续性探索需求.md`
- 结构与硬约束：`course/src/README.md` 第 5 节
- 记录字段：`course/docs/tasks/T02_字段字典.md`
