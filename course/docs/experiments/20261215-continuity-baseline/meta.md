# 2026-12-15 T04 连续性基线（carts，C1/C2 独立形态）

- 实验编号：T04-BASE / T04-BASE2（基线）、T04-FIX（修正）；由 D 分配
- 阶段：continuity（T04 独立形态连续性验证，不属于 b0/b1/b2 正式对照）
- 起止（UTC）：2026-12-15T09:59Z ~ 2026-12-15T10:15Z
- 执行：D；环境与入口：A（kind 集群、`cli deploy` / `scale` / `observe`）；负载与记录：B（`cli load`）；策略：C 未参与，本基线不依赖 S0 / B2
- 目标服务：`carts`（两个伸缩目标 `catalog` / `carts` 之一；购物车状态在共享 DynamoDB，可做共享状态旁证）；固定起始副本 1
- 应用版本 / 镜像摘要：`v1.6.3` / `sha256:d479627f0a8aeb37429f8f0c8487e1ea8362982622d1fb79fa2c02199afd1b40`（`digest`）
- 生命周期配置版本：
  - 基线：`manifestSha256=89e07b09a4b2d51f8ddab1a26cd8122456fd1e8e5af21031c984dc6422c125cd`（无 preStop）
  - 修正：`manifestSha256=1daf9e2254573230dd63095a91d792e859d29b6817bcdeda6892e0c5104a6d50`（`course/deploy/retail/overlays/local/lifecycle.yaml`：carts `preStop: sh -c "sleep 10"`）
- 节点与预算（本次实测）：见 `course/.evidence/retail/20261215T101235082685Z-deploy/result.json` 的 `budget`（工作区，不入库）
- 副本控制方：fixed（无 HPA、无控制器）；C1 / C2 由 `cli scale` 手动触发
- 负载：`cli/commands/load/plans/smoke.json`（四阶段 120s：baseline 0.5 rps → step 2 rps → ramp 2→4 rps → recover 0.5 rps；窗口 15s；mix browse 70 / cart 20 / checkout 10）；执行器为固定 `deployment/checkout` 就绪 Pod
- 触发时间线（发压后）：C1 扩容 1→2 于 `+35s`，C2 缩容 2→1 于 `+75s`；命令见 `notes.md`「复现」
- 固定条件：同一集群 / 命名空间、三节点预算、应用版本与镜像摘要、起始副本 1、负载计划与执行器位置、采样周期 15s
- 原始数据（工作区，不入库）：`course/.evidence/experiments/T04-BASE/`、`T04-BASE2/`、`T04-FIX/` 的 `records/{cluster,load,events}.jsonl`、`scenario.json`、`raw/`
- 结论摘要：基线两次运行都在 C2 缩容窗口出现 executor 挂起（`kubectl exec` 70s 超时，负载窗口 `valid=false`）；只给目标服务加 `preStop` 后同条件复测 8/8 窗口有效、C1/C2 窗口 0 失败。详见 `notes.md` 与 `result.json`。
- 备注：后续正式连续性观察（并入 B2 统一负载）沿用 `carts` 作为目标；如 S0 后团队另定目标，脚本可用 `--service` 直接切换。
