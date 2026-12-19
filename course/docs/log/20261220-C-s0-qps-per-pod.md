# 2026-12-20 C｜S0 候选容量参数（验证运行用，未冻结）

- PR：#30 · 分支 `feat/s0-qps-per-pod` · 基线 `9bcdeb6`（#27）
- 涉及 [params.json](../../deploy/control/autoscaler/params.json)（只改 `qpsPerPod` 和说明）
- 离线测试 480 项通过。未操作集群。参数保留 `PROVISIONAL` 标记，真机验证运行后另开 PR 冻结。

## 做了什么

按 D 2026-12-19 的 S0 探测数据确定 B2 的候选 `qpsPerPod`：catalog 50 → **10**，carts 30 → **6**。负载档位沿用 [s0-unified.json](../../src/cli/commands/load/plans/s0-unified.json)（1 → 6 → 6→16 → 1 rps），其余策略字段不变。

取值口径：`qpsPerPod` 是规划容量，不是单 Pod 极限。D 测得单 Pod 健康区间为 catalog ≈ 60–70 QPS、carts ≈ 35–40 QPS，两者都取下界的约 1/6。预算在 quota 内存上只容得下约 6 个目标副本（catalog 256Mi、carts 512Mi，组合如 3+3、4+2），1/6 使 16 rps 峰值的需求超过预算。全程负载 ≤ 16 rps，处于 D 测得的低延迟区。

## 卡点与处理

D 给出的参考值 13/7 在离线回放中几乎不触发预算冲突。回放方法：把 D 各档实测的服务 QPS 按 15s 周期输入当前 `core.decide`，覆盖整条 s0-unified，并对 QPS 占比取三种假设（低/中/高）。ramp 末端窗口只到约 15.7 rps，加上 10% 容差，需求停在 3+3。低假设最接近 D 在 16 rps 的实测，此时全程无冲突。

10/6 在三种假设下预期行为一致：

- baseline 保持 1+1；
- 6 rps 时两服务扩到 2；
- ramp 后段需求 4+3 超过预算 3+3，受 quota-memory 限制，16 个 ramp 周期中有 4–8 个冲突；
- recover 约 75–90s 回到 1+1。

回放假设：新 Pod 下一周期就绪；节点不构成瓶颈；QPS 与总 rps 成固定比例。实际冲突起点可能偏移一两个周期。carts 在 6 rps 时处于 10% 容差边缘，可能保持 1 副本，不影响 catalog 的扩容。

## 下一步

- D：在本机用本分支参数跑一次 B2 + s0-unified 验证运行，确认扩容、预算冲突和回收。必要时 C 按 ±1 调整。
- C：验证通过后另开冻结 PR，去掉 `PROVISIONAL` 标记、更新对应测试与模块说明，并附 S0 方法说明。
- A/C：决定 HPA 目标。D 建议保持 60%，并如实记录 B1 在该负载下不扩容（CPU 最高约 83m，低于 154m）。

## 引用

- [T03 弹性容量改造](../tasks/T03_弹性容量改造需求.md)
- [控制器模块说明](../modules/autoscaler.md)
