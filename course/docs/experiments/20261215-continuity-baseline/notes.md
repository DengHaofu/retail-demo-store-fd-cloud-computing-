# T04 连续性验证记录：carts C1 扩容接流 / C2 缩容退出

对应 [meta.md](meta.md) 与 [result.json](result.json)。目标服务 `carts`（两个伸缩目标之一），fixed 模式、单副本起始，负载用 `smoke.json`，发压后 +35s 触发 C1（`cli scale` 1→2）、+75s 触发 C2（`cli scale` 2→1）。

## 1. 目标与场景

- 目标服务：`carts`（显式选定：两个伸缩目标之一；购物车状态在共享 DynamoDB；工作量 mix 中 `cart` 20% / `checkout` 10% 持续访问 carts）。
- 场景脚本：`python -B -m experiments continuity-scenario ...`（`course/src/experiments/continuity/scenario.py`）。脚本只经 `cli` 调用（`status` / `scale` / `observe` / `load`），不直连集群；触发消息由 `cli scale` 输出原样并入 `events.jsonl`。
- 固定条件：三节点预算、版本 v1.6.3、镜像 digest `d479627f…`、起始副本 1、负载计划 `smoke.json`（窗口 15s，4 阶段各 30s，峰值 4 rps）、执行器 `deployment/checkout` 就绪 Pod。
- 窗口归因：以 `cli scale` 写入的 `trigger.at` 为准对齐 `load` 窗口；事件以 Pod UID 关联。

## 2. 基线结果（无 preStop，manifest `89e07b09…`）

两次运行同条件：

| 运行 | 负载窗口 valid | 无效窗口 | 现象 |
| --- | --- | --- | --- |
| T04-BASE | 7/8 | w5（ramp） | `executor failed: kubectl timed out after 70.0s` |
| T04-BASE2 | 7/8 | w5（ramp） | 同上 |

- 两次的 **w5 都正落在 C2 缩容所覆盖的时段**（触发 10:00:55 / 10:06:49，窗口起点 10:00:51 / 10:06:45）。
- `kubectl exec ... node`（负载执行器）在 70s 内未返回；窗口持续 70s（正常 15s），`valid=false`，`verification.consistent=false`。后续窗口被顺延（w6/w7 从 15:00 之后顺延）。
- 基线中 C1 窗口表现正常（新 Pod 接流、0 错误）；可测的 C1 前、C1 窗口与 C1–C2 之间窗口全部 0 失败；但 **C2 窗口没有有效负载计数**。
- 详见 `result.json` 的 `variants.baseline.runs`。

## 3. 根因定位

1. `cli load run` 每个窗口在 `checkout` Pod 内用 `kubectl exec -i ... -- node` 启动执行器；窗口超时 = `window + drain + 45s = 70s`。超时的 w5 正处 C2 删除 `carts` 副本的时刻。
2. 在 `checkout` Pod 内对**不可达 Pod IP**做 `http.request` 实测：`req.setTimeout(2000)` **不触发**，进程在 48s+ 仍未退出（连接阶段挂起，Node `setTimeout` 只在连接建立后生效）。
3. 即：C2 时被删 Pod 的端点尚未从 kube-proxy 摘除，部分请求被路由到已销毁的 `carts` Pod IP → TCP 建连无响应 → 执行器请求挂起 → 窗口 70s 超时（合规的 `connectError`/`timeout` 计数也因此缺失）。
4. C1 新增 Pod 的 Ready 观测约 +19.4s（采样周期 15s 粒度），期间无错误。

## 4. 必要修正

- 修改 `course/deploy/retail/overlays/local/lifecycle.yaml`（只针对 `carts` 容器）：`preStop: exec.command: ["sh", "-c", "sleep 10"]`，并加入 `kustomization.yaml` 的 `patches`。
- 作用：缩容/删除时先做 preStop 等待，让 kube-proxy 摘除端点先于进程退出；等待期间进程仍监听并可正常响应已到达的连接，避免连接到已销毁 Pod IP。
- 修正后 `manifestSha256=1daf9e22…`，由 `cli deploy fixed` 应用并验收通过（见 `course/.evidence/retail/20261215T101235082685Z-deploy/result.json`）。

## 5. 修正后结果（T04-FIX，manifest `1daf9e22…`）

- 8/8 负载窗口有效，`verification.consistent=true`，issued=completed=182，success=182，http4xx/http5xx/timeout/connectError 全 0，ordersCreated=20。
- 触发点：C1 `10:14:09.399Z`，C2 `10:14:49.471Z`。

窗口分组（同一脚本、同参数）：

| 分组 | 窗口 | valid | issued | success | 错误/超时 | 订单 |
| --- | --- | --- | --- | --- | --- | --- |
| C1 前 | w0–w1 | 2/2 | 16 | 16 | 0 | 1 |
| C1 触发窗口（step） | w2 | 1/1 | 30 | 30 | 0 | 5 |
| C1 后 ~ C2 前 | w3–w4 | 2/2 | 68 | 68 | 0 | 5 |
| **C2 触发窗口（ramp）** | **w5** | **1/1** | **52** | **52** | **0** | **7** |
| C2 后（recover） | w6–w7 | 2/2 | 16 | 16 | 0 | 2 |

逐窗口 P95（ms，`latencyMs` 的 P95）：

| 窗口 | 阶段 | issued | success | browse P95 | cart P95 | checkout P95 |
| --- | --- | --- | --- | --- | --- | --- |
| w0 | baseline | 8 | 8 | 60 | 143 | – |
| w1 | baseline | 8 | 8 | 18 | 48 | 231 |
| w2 | step | 30 | 30 | 77 | 50 | 517 |
| w3 | step | 30 | 30 | 14 | 85 | 180 |
| w4 | ramp | 38 | 38 | 14 | 65 | 224 |
| w5 | ramp（C2） | 52 | 52 | 78 | 92 | 195 |
| w6 | recover | 8 | 8 | 13 | 43 | 151 |
| w7 | recover | 8 | 8 | 19 | 47 | 166 |

（样本小：每窗 checkout 最多 7 次；517ms 出现在 w2，32 请求量、数量不足以单独定性。）

### 生命周期时间线（T04-FIX）

| 事件 | 时间/相对触发 | 备注 |
| --- | --- | --- |
| C1 `scale 1→2` | `trigger.at=10:14:09.399` | `cli scale` 返回来自 `wait_workload(ready=2)` |
| 新 Pod `carts-9958dd66f-ft6wq`（uid `c367bd6e…`）Scheduled/Created/Started | +0.6s（10:14:10） | k8s 事件 |
| 新 Pod Ready（observe 采样） | **+19.44s**（10:14:28.836） | 采样 15s 粒度；实际 Ready 在 10:14:13.8~28.8 间 |
| 新 Pod 接流 | 窗口 10:14:28–43 | 新 Pod `windowRequests=6`、`requestsTotal=9`；旧 Pod 同窗 40 |
| C2 `scale 2→1` | `trigger.at=10:14:49.471` | 触发后 ReplicaSet 选择的删除对象是 **C1 新增的新 Pod**（两次基线同样） |
| Killing | +0.5s（10:14:49Z） | k8s 事件 |
| Terminating（observe 采样到 deletionTimestamp） | +9.37s（10:14:58.846） | |
| Terminated（Pod 对象消失） | **+24.38s**（10:15:13.855） | 含 preStop 10s；观察 15s 粒度 |
| 旧 Pod `carts-9958dd66f-pm4qp`（uid `0004a5f9…`） | 全程存活并继续服务 | 窗口 10:14:43–58 承接 82 次请求 |

**结论**：C1 新 Pod 在 Ready 后开始接流（窗口内 6 次请求），C1 窗口与后续窗口 0 失败；C2 缩容窗口 52/52 成功、0 错误/超时，被移除 Pod 的退出发生在 24.4s 内（含 preStop 10s）。基线时 C2 窗口因连接挂起无法得到负载计数，说明**缩容交接在基线配置下不可靠**；preStop 修正后同条件通过。

## 6. 共享状态说明

`carts` 的购物车数据存放在共享 DynamoDB（`carts-dynamodb`，T01 A07），不是 Pod 内存。两副本并存期间（C1 后）`cart` 流（加购 + 读购物车）与 `checkout` 流全部成功，未观察到状态丢失；本记录未单列数据库层计数核对（`cli` 无只读数据计数入口；按 T04 边界只按记录归因）。

## 7. 观测覆盖限制（需 A 关注）

A 的 `observation.check_coverage`（`experiments run` 的采集完整性检查）要求每个负载窗口与"两个目标服务均 valid 的采样"有正交集。真实扩容发生后：

- 新 Pod 在 metrics-server 首次抓取前 `usage` 缺失（`metrics-server: usage missing for 1/2 pods`），下一采样窗 `counters invalid`，观测的 `carts` 服务级 `valid=false` 持续约 2 个采样周期；
- 结果：`check_coverage` 对包含 C1 的负载窗口报 `load window 2 missing valid observe coverage: carts service/pods`（`T04-FIX` 场景输出里 `coverage` 字段）。

T04 使用 `experiments continuity-scenario` 时该结果仅作为诊断返回，不影响场景本身；但 **T05 正式 B1/B2 运行（`experiments run`）中一旦发生扩容/缩容，同一条规则可能报 `capture_incomplete`**。需要与 A/B 确认：是否对"新 Pod 尚未就绪/指标未入库的过渡窗口"放宽判定，或按窗口内有效样本数/实际就绪 Pod 口径判定。

## 8. 已知限制

- 目标服务为 `carts`；`catalog` 未做连续基线。
- 缩容退出 Pod 是 ReplicaSet 选择的 C1 新增 Pod；未覆盖"必须移除原 Pod"的指定排序（不属于 `cli scale` 语义）。
- 无生命周期配置的基线因 C2 窗口挂起，C2 窗口的 `errors/timeout` 无法计数（只能看到执行器挂起这一结果）；修正后的 C2 窗口有效。
- 观察粒度为 15s，加入/退出耗时是上界（Ready/Terminated 由 `observe` 状态迁移合成事件给出）。
- 本记录为 T04 独立形态；并入 B2 统一负载的连续性观察待 C 控制器交付后补充（同一目标、同一生命周期配置）。

## 9. 复现

在 `course/src` 下（集群 fixed 模式、无 HPA/控制器、carts 起始副本 1；生命周期配置见 `course/deploy/retail/overlays/local/lifecycle.yaml`）：

```powershell
# 修正版配置（当前）
python -B -m experiments continuity-scenario --experiment-id T04-FIX --service carts `
  --plan cli/commands/load/plans/smoke.json `
  --records-dir ../.evidence/experiments/T04-FIX/records `
  --base-replicas 1 --up-replicas 2 --up-at 35 --down-at 75

# 按触发时刻归因
python -B -m experiments continuity-analyze --records-dir ../.evidence/experiments/T04-FIX/records `
  --service carts --output-dir ../.evidence/experiments/T04-FIX/analysis

# 统计与出图（可选）
python -B -m experiments analyze --records-dir ../.evidence/experiments/T04-FIX/records `
  --output-dir ../.evidence/experiments/T04-FIX/analysis
```

基线复现：去掉 `course/deploy/retail/overlays/local/lifecycle.yaml` 及其在 `kustomization.yaml` 的 patch（即 `manifestSha256=89e07b09…`），`cli deploy fixed` 后同命令跑 `T04-BASE`。

## 10. 引用

- 任务：[T04 单服务连续性验证需求](../../tasks/T04_请求连续性探索需求.md)
- 主线：[TEAM.md](../../TEAM.md) · [COLLABORATION.md](../../COLLABORATION.md)
- 生命周期配置：[lifecycle.yaml](../../../deploy/retail/overlays/local/lifecycle.yaml)（说明见 [retail/README.md](../../../deploy/retail/README.md)）
- 脚本：`course/src/experiments/continuity/scenario.py`；入口 `python -m experiments continuity-scenario` / `continuity-analyze`
- 记录格式：[T02 字段字典](../../tasks/T02_字段字典.md)
