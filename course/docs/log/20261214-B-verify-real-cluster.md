# 2026-12-14 B｜events 基线修复真机复核（VERIFY01）

- 分支：`fix/t02-events-baseline`（复核时 tip `492e957`，含 A 的 P1 修复）。
- 复核对象：`observe` 事件启动基线（`20261213-B-events-baseline.md` 的维护窗口复测）+ 首窗口标记 + load `completed` 新口径。
- 环境：kind 集群按 skill 文档指引换网段重建（见「环境备注」），`cli deploy fixed`（v1.6.3，digest `453258ab…`），商城命名空间 `retail-dev`。
- 证据目录：`course/.evidence/experiments/VERIFY01/records`（observe 150s + smoke 压测同目录）。
- 结论：复核项全部通过，口径与设计一致。

## 复核项与结果

| 复核项 | 操作 | 预期 | 实测 | 结果 |
| --- | --- | --- | --- | --- |
| 事件启动基线 | observe 前 `cli scale carts 1→2→1` 造历史事件，随后启动 observe | stderr 输出基线数 N>0；`events.jsonl` 无早于启动时刻的事件 | `events baseline: 80 historical events marked seen`；events.jsonl 首条 `04:34:17Z`（启动 `04:33:31` 之后），scale 事件（04:32–04:33）全部排除 | 通过 |
| 运行期间捕获 | observe 运行中途 `kubectl delete pod catalog-…-75m26` | 生命周期事件落入窗口 | 6 条：Killing / Scheduled / Created / Started / Unhealthy(readiness 瞬态) / Terminated，时间戳均在窗口内，分类 podLifecycle 5 + abnormality 1 | 通过 |
| 首窗口标记 | 检查 cluster.jsonl 各序列首窗口 | `valid=false`、`reason="first window: no previous sample"` | 6 个序列（5 服务 + budget）首窗口全部符合；之后 43 窗口 valid=true | 通过 |
| counters invalid 归因 | 解释 observe 期间 carts 持续 invalid | 非缺陷 | carts 自部署起无业务流量，`http_server_requests_seconds_count` 序列尚不存在，按「缺失≠零」记 invalid；压测后 `query pods --service carts` 得 `requestsTotal=278, requestsValid=true`，链路闭环 | 通过 |
| completed 新口径 | 同目录跑 `load run --plan smoke` | 每窗口 `completed == success+http4xx+http5xx` | 8/8 窗口全部相等（总计 182=182+0+0） | 通过 |
| issuedRate 实测秒数 | 检查 load.jsonl | `issuedRate == issued / 实测窗口秒数` | 8/8 窗口符合（如 w0：8 / 15.181s = 0.527），窗口秒数为实测值（14.472–15.181，非名义 15） | 通过 |
| summary 分立 | 检查 records 目录 | `load-summary.json` 与 `summary.json` 分立 | `summary.json` 为 observe 汇总（recordsDir/files），`load-summary.json` 为 `record=loadSummary, plan=smoke`，互不覆盖 | 通过 |
| query 收尾 | `query services --records-dir`、`query pods --service carts` | 窗口字段与字典一致 | services：catalog 最近有效窗口含 `stale=true / ageSeconds=369.72`（observe 已结束），carts 无有效窗口故 `window=null`；pods：`requestsValid / requestsError` 字段名与字典一致 | 通过 |

## 环境备注（本次集群与仓库默认配置的差异）

- 复核期间宿主机所在网络（以太网 2，疑似 VPN/校园网客户端）路由了几乎整个 `10.0.0.0/8` 与 `192.168.0.0/16`：预检 `network-cidr-overlap` FAIL（`10.247.0.0/16` 撞 `10.240.0.0/12`，`10.112.0.0/16` 撞 `10.0.0.0/9`）。
- 按 `skills/kind-cluster/references/checks.md` 的指引，网段属内部参数：本地覆盖配置 `course/.local/kind-cluster/cluster.local.json`（已被 .gitignore 忽略，未入库）把 `podSubnet`/`serviceSubnet` 改为 `172.22.0.0/16` / `172.23.0.0/16`（172.16/12 内避开 docker bridge `172.17/16` 与 WSL `172.24.192/20`），`kind_cluster.py build --config <覆盖配置>` 重建通过。
- 若 A/D 在相同网络环境复跑，可复用同一覆盖配置；应用按 Service 名访问，换网段无其他影响。
- 另：首次 build 曾因宿主机空闲内存低于护栏（16GB 机型开 Steam/360 浏览器等时仅剩约 0.9GB）失败，关闭部分应用后（约 9GB 空闲）成功——16GB 机器跑集群前建议先关大内存应用。

## 其他观察

- observe 启动后第一条窗口的采样耗时 28.9s 超过 15s 间隔（`sample overrun`），原因是首窗口内含基线建立与首次全量抓取；仅首轮出现，后续窗口正常，不视为缺陷。
- 复核结束后 `cli stop`：workload 全部缩 0，命名空间/PVC/集群保留，可 `cli deploy fixed` 直接恢复。

## 引用

- 修复记录：`course/docs/log/20261213-B-events-baseline.md`（含 P1 追加）。
- 字段口径：`course/docs/tasks/T02_字段字典.md`；换网段依据：`course/skills/kind-cluster/references/checks.md`。
