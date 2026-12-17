# 2026-12-15 D｜T04 连续性基线：C1/C2 场景、缩容挂起与 preStop 修正

- PR：[#14](https://github.com/Jiadezhende/retail-demo-store/pull/14)（叠在 #13 之上）· 分支 `feat/t04-continuity` · 提交 `5385688`、`71ec0fd`、`70873f5`
- 涉及路径：`course/src/experiments/continuity/`、`course/src/experiments/{__main__,batch,records}.py`、`course/deploy/retail/overlays/local/{lifecycle,kustomization}.yaml`、`course/docs/experiments/20261215-continuity-baseline/`
- 结论：基线两次在 C2 缩容窗口出现执行器挂起（窗口无效）；给目标服务 carts 加 `preStop` 后同条件 8/8 窗口有效、C1/C2 窗口 0 失败。

## 做了什么

- **P1-5 归因修复**：`continuity.analyze` 指定 `service` 时只在该服务的触发与生命周期事件中归因；该服务无触发记录时返回未归因，不回退到其他服务。补 3 条回归。先跑通「有 carts 手动触发 + 较晚观测触发」场景，确认按手动 `at` 归因。
- **T04 场景脚本**（`continuity/scenario.py`、`experiments continuity-scenario`）：fixed、无控制器、固定起始副本；先等 `observe` 基线，再发 `cli load run` 持续负载；发压后 +35s 经 `cli scale` 1→2（C1）、+75s 2→1（C2），触发消息原样并入 `events.jsonl`；结束回收观测、核对覆盖。`continuity-analyze` 输出归因 JSON。
- **基线实测**（T04-BASE / T04-BASE2，无 preStop）：目标 carts、smoke 计划、执行器 checkout Pod。两次都在 C2 窗口 `executor failed: kubectl timed out after 70.0s`，该窗口 70s 后顺延，`valid=false`。C1 窗口正常。
- **根因**：C2 缩容时端点摘除与进程退出有空窗，请求被路由到已销毁的 carts Pod IP；checkout Pod 内实测 Node `http.request` 连不可达 IP 时 `req.setTimeout(2000)` 不触发（48s+ 挂起）。执行器卡住 → 窗口超时。属于「交接问题」。
- **修正**：`course/deploy/retail/overlays/local/lifecycle.yaml` 只给 carts 加 `preStop: sh -c "sleep 10"`，加入 `kustomization.yaml` patches；`cli deploy fixed` 应用后 `manifestSha256` 由 `89e07b09…` 变为 `1daf9e22…`。
- **修正后实测**（T04-FIX）：8/8 窗口有效；C1 新 Pod Ready 观测 +19.4s 后接流（窗口内 6 次），C2 窗口 52/52 成功、0 错误/超时，C2 Terminated 观测 +24.4s（含 preStop 10s）。全量 182/182 success、0 错误、20 订单。
- **记录**：`course/docs/experiments/20261215-continuity-baseline/{meta.md,notes.md,result.json}`；原始 records 在 `course/.evidence/experiments/T04-{BASE,BASE2,FIX}/`（不入库）。

## 卡点与处理

- **观测覆盖与扩容窗口冲突**：C1 后新 Pod 指标未入库约 2 个采样周期，`carts` 服务级 `valid=false`；A 的 `observation.check_coverage` 报 `load window 2 missing valid observe coverage: carts service/pods`。T04 场景仅把 `coverage` 当诊断；正式 `experiments run`（T05 的 B1/B2）若发生扩缩容，同样可能报 `capture_incomplete`，已在 PR #14 评论中请 A 确认口径。
- **场景命令输出编码**：PowerShell `>` 重定向生成 UTF-16 的 `scenario.json`，后续用 Python 以 UTF-16 读取/转 UTF-8；不影响记录文件本身。
- **文档 CRLF**：`result.json` 最初由 Windows 文本模式写出带 CRLF，已改为 LF 后重新提交。
- **两次基线**：第一次窗口挂起后补跑第二次（同条件）确认可复现；修正后只跑一次（T04 不设额外重复）。

## 下一步（谁的什么）

- A：确认 `lifecycle.yaml` 归属（T04 维护目标服务生命周期配置、T01 收录）；确认 `check_coverage` 对扩缩容过渡窗口的口径是否放宽（影响 T05 正式 B1/B2）。
- C：S0 标定方法与 autoscaler 控制器仍未入库（`control-plane.json` 的 `controller=null`）；T05 正式对照与 B2 连续性并入待其交付。
- D：T05 S0 标定（等 C 方法）；正式矩阵与 `plans/modes.json` 待参数冻结；T06 论文结构与演示脚本初稿。

## 引用

- 任务：[T04 请求连续性探索需求](../tasks/T04_请求连续性探索需求.md)、[T05 实验评价需求](../tasks/T05_实验评价需求.md)
- 记录：[20261215-continuity-baseline](../experiments/20261215-continuity-baseline/meta.md)
- 代码空间：[README](../../src/README.md) 第 5 节
