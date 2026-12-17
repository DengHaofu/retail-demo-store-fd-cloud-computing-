# 实验 CLI 代码结构

> 本文是代码空间的设计总纲：四个包各自负责什么、边界在哪、彼此怎么依赖。
> 主线见 [TEAM.md](../docs/TEAM.md)，归属见[协作规范](../docs/COLLABORATION.md)。

## 1. 总纲

CLI 只提供可组合的命令，不判断实验该怎么跑；批量评测是 CLI 的上层消费者。

| 层 | 负责 | 不负责 |
| --- | --- | --- |
| CLI（A/B/C） | 部署、切换、伸缩、观测、查询、压测；每条命令可单独执行、可重放、输出机器可读结果 | 实验编号、矩阵、重跑策略 |
| 评测（D） | 跑几组、什么顺序、失败怎么办、如何归档 | 直接操作集群、改副本、import CLI 代码 |
| 集群内常驻 | 容量控制器 `autoscaler`（仅 `deploy autoscaler` 时存在） | 采集、压测、编排、节点扩缩容 |

两个入口：`python -m cli` 是 CLI，`python -m experiments` 是评测。评测只调用 CLI，CLI 不认识评测。

### 四个包

| 包 | 角色 | 入口 | 依赖方向 | 状态 |
| --- | --- | --- | --- | --- |
| `lib/` | 共用技术能力，宿主与集群通用 | 被导入 | 只用标准库 | `kubernetes`/`config`/`storage`/`metrics` 已实现；`incluster` 待 C |
| `cli/` | 命令行入口：部署、伸缩、观测、查询、压测 | `python -m cli` | `lib` | `deploy` 系列已实现；`query`/`observe`/`load` 已实现（B） |
| `autoscaler/` | `deploy autoscaler` 的集群内控制器 | `main.py` | `core`/`ports`，`adapters` 接 `lib` | 骨架 |
| `experiments/` | 批量评测编排与归档 | `python -m experiments` | `lib` + subprocess 调 `cli` | 已实现（图表需可选依赖） |

```text
course/src/
├─ lib/                 共用能力：kubernetes、metrics、storage、config
├─ cli/                 命令行入口：deploy、query、observe、load
├─ autoscaler/          集群内控制器：core、ports、controller、adapters、api
└─ experiments/         批量评测：matrix、batch、observation、manifest、archive、records、continuity、analysis
```

### 依赖方向

```text
experiments/（D，批量评测）
   └─ batch：读矩阵 → 逐条 subprocess 调 `python -m cli ...` → 汇总 manifest
        │
        ▼
python -m cli（A/B/C，四组子命令）
├─ commands/deploy/  部署 · 模式 · 恢复 · 自检 · 单服务副本  ──▶ kubectl / docker / kind
├─ commands/query/   服务级与 Pod 级只读视图 · 事件流        ──▶ lib.kubernetes / lib.metrics
├─ commands/observe/ 采样 · 事件归一 · 导出                  ──▶ lib.metrics / lib.kubernetes
└─ commands/load/    四阶段压测 · 压测端记录                 ──▶ HTTP ──▶ Service

共享服务 cli.services/：settings（配置）、runtime（会话组装）、manifests（清单）、
state（实时状态）、events（事件规则）、records（记录收尾汇总与路径展示）
共用能力 lib/：kubernetes（集群）、metrics（指标）、storage（记录）、config（配置/哈希）
集群内常驻：autoscaler（仅 `deploy autoscaler`），经 lib 的 in-cluster 传输访问 API
```

### 服务分层

```mermaid
flowchart TB
    A["入口 cli.__main__ / output"] --> B["命令 cli.commands：deploy / query / observe / load"]
    B --> C["服务 cli.services：settings / runtime / manifests / state / events / records"]
    C --> D["技术 lib：kubernetes / metrics / config / storage"]
```

A 维护配置、运行依赖、清单和实时状态服务；事件和记录服务由 B 在观测接入阶段迁入（events：k8s 事件 / Pod 生命周期 / 控制器决策的归一规则（纯转换，集群访问由 observe 完成）；records：单次 run 记录的收尾汇总与路径展示）。部署 Environment 只组合服务并管理证据、锁和操作状态；query/observe/load 的只读运行环境由 `services.runtime.Session` 统一组装。

settings 是项目配置唯一解析入口，按需读取 index 指向的配置；namespace 等商城声明由 Kustomize overlay 派生（只读命令经 `manifests.overlay_namespace` 轻量读取，部署流程经渲染结果校验）。实时控制模式与部署恢复/失败阶段分开判断，部署对外行为保持不变。

硬约束：

1. `lib` 只用标准库，不 import 任何业务包；换传输或换存储只改这一层。
2. 集群访问只走 `lib.kubernetes`，指标只走 `lib.metrics`，落盘只走 `lib.storage`，配置与哈希只走 `lib.config`。
3. 命令流程归 `cli.commands`，共享规则归 `cli.services`；services 不 import commands，命令子包不得互相导入（共享的会话、事件与记录规则一律下沉 services）。
4. `autoscaler` 的 `core`、`ports` 零依赖；`controller` 只依赖 `ports`/`core`；`adapters` 是 `lib` 进入控制器的唯一入口；`api` 只读控制器快照。
5. `experiments` 只通过 subprocess 调 `python -m cli ...`，可依赖 `lib` 处理记录与清单，**不得 import `cli.*` 或 `autoscaler`，也不得直接访问集群或改副本**。
6. 模式是代码接口，参数是数据：CLI 不把参数写进清单，也不把清单写进代码。
7. 集群调度观测只经 CLI：状态、服务级与 Pod 级查询、事件流、窗口指标都由 `cli` 提供，外部工具不直接调 kubectl 或集群 API 取数。
8. 测试跟着被测模块走：`test_<模块>.py` 放在被测代码所在包内（如 `cli/commands/deploy/test_manifest.py` 与 `cli/commands/deploy/` 同目录），不设独立 `tests/` 目录；批量入口统一用 `unittest discover`，不维护模块清单（开发时可单独运行某个模块）。测试只做离线断言，不访问集群、不写证据目录。

## 2. libs

`lib/` 是宿主与集群共用的技术层：把"怎么访问集群、怎么取指标、怎么落盘、怎么读配置"收在一处，上层只表达意图。

```text
lib/
├─ kubernetes/     唯一集群访问入口
│  ├─ client.py    宿主传输：Cluster（读取/apply/exec/scale/等待）、资源读取与 scale
│  ├─ incluster.py 集群传输：ServiceAccount 直连 API（待 C 接入控制器）
│  └─ __init__.py  公开 Cluster 与资源账目函数
├─ metrics/        指标取数：metrics-server 与 app /metrics（B 维护）
├─ storage/        记录读写：原子 JSON 写入与严格读取
└─ config/         配置与契约加载、校验、sha256 / paramsSha256 / manifestSha256
```

- **双传输一个接口**：`cli` 走宿主传输（kubectl），`autoscaler` 走集群内传输（ServiceAccount），上层代码不感知差别；集群内传输是控制器的默认形态，宿主传输只用于 CLI 与开发调试。
- **唯一入口**：任何包都不直接拼 kubectl 命令或 HTTP 请求访问集群与指标，只有这一层可以。
- **不掺业务**：不含容量规则、实验编排、输出格式与判断，只做访问与序列化。

## 3. cli

`cli/` 是命令行入口：deploy、query、observe、load 各自是可单独执行、可重放、输出机器可读结果的命令，供人和 `experiments` 调用。

```text
cli/
├─ __main__.py         命令分发
├─ output.py           单 JSON、退出码、证据路径
├─ commands/           命令流程层（子包不得互相导入）
│  ├─ deploy/          部署、停止、恢复、状态、单服务副本
│  │  ├─ deploy.py        安装或切换模式（deploy fixed/hpa/autoscaler）
│  │  ├─ manifest.py      清单渲染与对象目录（Kustomize → 派生集合/卷/镜像）
│  │  ├─ images.py        镜像准备（deploy 内部步骤）
│  │  ├─ stop.py          业务副本缩到 0，保留数据（stop）
│  │  ├─ status.py        当前状态；--check 跑环境检查（status）
│  │  ├─ selfcheck.py     环境检查实现（status --check 调用）
│  │  ├─ restore.py       数据与环境恢复（restore）
│  │  ├─ scale.py         单服务副本调整（scale，仅 fixed 模式）
│  │  ├─ probes.py        真实 Service / 订单 / DynamoDB / 数据计数探针
│  │  ├─ selfcheck_load.js HPA 诊断负载（固定 Checkout Pod 内有界 Node 进程）
│  │  ├─ guard.py         操作锁与状态记录（deploy/stop/restore/scale 共用）
│  │  └─ modes/           三种部署模式
│  │     ├─ __init__.py   模式接口与分发
│  │     ├─ fixed.py      固定副本
│  │     ├─ hpa.py        CPU HPA
│  │     └─ autoscaler.py 容量控制器
│  ├─ query/           只读视图，不改集群
│  │  ├─ services.py      服务级快照与窗口指标（query services）
│  │  ├─ pods.py          某服务的 Pod 明细与逐 Pod 计数（query pods）
│  │  └─ events.py        事件流查询（events）
│  ├─ observe/         观测与导出
│  │  └─ sampler.py       采样循环：指标、Pod 状态、事件归一
│  └─ load/            压测
│     ├─ runner.py        阶段执行与压测端记录
│     ├─ verify.py        订单与业务结果核对
│     ├─ executor.js      集群内 Node 执行器
│     └─ plans/           负载计划样例
└─ services/           平台共享能力层（不 import commands）
   ├─ settings.py        项目配置唯一解析入口
   ├─ runtime.py         集群客户端组装与只读会话 Session
   ├─ manifests.py       清单渲染、资源目录与 namespace 派生
   ├─ state.py           实时状态与副本控制模式判定
   ├─ events.py          事件转换与合并规则（B）
   └─ records.py         单次 run 记录的收尾汇总与路径展示（B）
```

**四组命令关系**：`commands/deploy/` 负责部署及其生命周期，`commands/query/` 只读，`commands/observe/` 只读并写记录，`commands/load/` 只产生负载；互不导入，共享能力一律经 `services/`。

**命令**：

| 命令 | 作用 | 主要产出 |
| --- | --- | --- |
| `python -m cli deploy [fixed/hpa/autoscaler]` | 准备镜像、安装或恢复/切换模式；缺省 fixed，重复执行幂等，可加 `--smoke` | JSON + evidence |
| `python -m cli stop` | 先停控制方，再把业务与后端副本缩到 0；保留 PVC/PV、namespace 与数据 | JSON + state |
| `python -m cli status [--check [--checks a,b]]` | 当前模式、副本、HPA/控制器、控制用量与资源预算表；`--check` 跑破坏性平台验收（默认 8 项） | JSON + evidence + `budget.md` |
| `python -m cli restore` | 清空已登记卷内业务数据并回到 fixed 模式 | JSON |
| `python -m cli scale --service <名> --replicas <n>` | 仅 fixed 模式、无控制器时改单个已登记业务服务的副本数；等到就绪并输出触发消息 | JSON + evidence |
| `python -m cli query services [--records-dir <目录>]…` | 服务级视图：模式、期望/实际/就绪副本、endpoint 数、窗口指标（窗口只取自指定记录目录，不给则 null） | JSON |
| `python -m cli query pods --service <名>` | 该服务的 Pod 明细：UID、节点、状态、就绪、逐 Pod 请求计数 | JSON |
| `python -m cli events [--since <时段>] [--service <名>] [--records-dir <目录>]…` | 事件流：伸缩触发、Pod 生命周期、控制器决策、异常（不给 `--records-dir` 只看集群实时事件） | JSON |
| `python -m cli observe --records-dir <目录> [--duration]` | 前台采样；归一伸缩触发、Pod 生命周期与指标窗口 | `cluster`、`events` |
| `python -m cli load run --plan <路径> --records-dir <目录>` | 前台执行四阶段负载，按计划结束 | `load.jsonl`、`load-summary.json` |

**三种部署模式**：

| 模式 | 部署物 | 副本控制方 | 控制额度 |
| --- | --- | --- | --- |
| `fixed` | 无控制器 | CLI 按参数设固定副本；`scale` 可单独调整一个服务 | 预留占位保持 |
| `hpa` | 两个 HPA | HPA | 预留占位保持 |
| `autoscaler` | 单副本 Deployment + SA/RBAC | autoscaler 进程 | 占满，预留切 0 |

- `modes/__init__.py` 定义 `check / start / stop / status`；`deploy.py` 负责加锁、停旧、起新、断言、记录。
- 新增模式 = 新增 `modes/<name>.py` + 一个 `deploy/control/<mode>/` 参数目录，不改 `deploy.py` 流程。
- 模式参数在 `course/deploy/control/<mode>/params.json`，是唯一真源；旧名 B0/B1/B2 只作为 CLI 输入别名（B0=fixed、B1=hpa、B2=autoscaler），状态记录统一写新名。
- 参数由 CLI 渲染成 ConfigMap 挂载，**不烘进镜像**；改参数不重建镜像。
- 每次部署/切换记录 `mode + version + digest + paramsSha256 + manifestSha256`，其中 `manifestSha256` 是渲染后商城清单加目标模式对象（含探针、preStop、宽限期等生命周期配置）的摘要，实验数据据此回溯。
- 内部切换在写入 `mode-after` 快照前更新目标模式的完整身份。`status` 使用集群记录的部署身份。重复部署 HPA 时，身份相同就保留控制器并核验运行状态，身份变化则重新应用。
- `deploy` 是声明式入口：首次执行安装商城；已有环境同一模式执行幂等恢复，不同模式则先校验目标、停旧控制方、应用固定基线并启动新模式；收尾都断言只有一个副本控制方。
- `scale` 只改一个已登记业务服务的副本数，要求当前是 fixed 模式且没有 HPA、没有控制器在跑；它不改模式、不改参数文件，也不与 `deploy` 并发。
- `status --check` 是破坏性验收套件（会切模式、压两条 HPA 负载、重启节点并清空业务数据），不是只读探针；排错后可用 `--checks` 只重跑受影响项。`--checks restart-desktop` 是显式的宿主级检查，默认不包含。

**部署资产**在源码树外：

```text
course/deploy/
├─ index.json                  部署总入口：只放指针
├─ local.json                  本机工具配置：证据目录
├─ README.md                   分层原则、调参导航与校验入口
├─ retail/                     商城对象、上游锁、镜像锁与 Kustomize 覆盖（T01）
│  ├─ base/kubernetes.yaml     官方发布清单原件
│  └─ overlays/local/          namespace、配额、存储、应用配置、后端、镜像覆盖与 patch
├─ lab/                        实验台：control-plane.json、metrics.json、metrics-server.yaml
└─ control/
   ├─ targets.json             伸缩目标（实验策略）
   ├─ fixed/params.json        固定副本数、预留副本
   ├─ hpa/params.json          HPA 参数、预留副本
   └─ autoscaler/params.json   预留副本；控制器清单由 lab/control-plane.json 的 controller 指向 T03 交付物
```

商城对象以 `retail/overlays/local` 的 Kustomize 渲染结果为准：namespace、配额、业务/后端集合、PVC claim、镜像与基础副本都由渲染结果派生；`control/targets.json` 只登记实验用的伸缩目标，不定义 K8s 对象。控制命名空间、控制预算、Lease 与 Metrics Server 参数在 `lab/`，由代码生成对象时使用。分层与调参入口见[部署配置总纲](../deploy/README.md)。

**集群边界**：集群本身的创建、预算校正与清理**不在 `cli` 内**，沿 `course/skills/kind-cluster` 执行；`cli deploy` 假设集群已就绪，只做节点身份、Allocatable 与 Ready 校验，失败即停。本地 UI 用 `kubectl port-forward`，不设命令。

**不在 CLI 内的操作**：单服务源码构建练习（build-catalog / verify-source）与旧 `serve` 随旧入口一并删除，不再提供命令；需要重建时按 `upstream.lock.json` 的源码与官方 Dockerfile 手工执行，已有练习记录保留在 `course/.evidence/` 与 `course/.local/`。

**停的三层语义**：`deploy fixed` 只停自动伸缩；`stop` 连业务副本一起缩到 0（保留数据）；集群本身用 kind skill 的 clean，不在 CLI。

**契约**：

- stdout 只输出一个 JSON；日志走 stderr；退出码 `0` 成功、`1` 失败、`2` 用法错误。
- 成功输出带 `schemaVersion`、`command`、`ok=true` 与证据路径；失败输出 `ok=false` 与 `error.code/stage/message/evidence`，不打印堆栈当结果。
- 命令幂等：重复 `deploy` 到同一模式安全且不重置数据；需要清数据时显式调用 `restore`。
- 不交互，不等待标准输入。
- 长任务（`observe`、`load`）前台运行，`SIGINT`/`SIGTERM` 优雅收尾；批量评测自己持有子进程，不依赖 PID 文件。
- 每条命令写自己的证据目录，并在 JSON 中返回路径；调用方不解析日志、不猜文件位置。
- 输出带 `schemaVersion` 与组件版本，评测层原样记录。
- JSON 的 `command` 字段是实际执行的命令路径（如 `deploy`、`query services`），嵌套命令不拆成对象。
- stdout 固定 UTF-8；评测层用子进程读取时显式指定 `encoding="utf-8"`，不依赖系统默认编码。
- 骨架阶段未实现命令以退出码 `2` 返回 `not_implemented`；实现完成后 `2` 只表示用法错误，运行失败用 `1`。
- **不设常驻服务**：观测由前台 `observe` 完成并落盘，`query`/`events` 直接读记录与集群状态；查询不依赖任何后台进程在线。

## 4. autoscaler

`autoscaler` 是 `deploy autoscaler` 部署的集群内常驻控制器：单进程、单串行循环，统一处理两个服务的预算，只写目标副本数。它不替代 Kubernetes Scheduler，也不做节点扩缩容、采集与压测。

```text
autoscaler/
├─ main.py        集群内前台启动；配置、组装、信号
├─ core/          纯决策，不访问网络、文件、系统时钟
├─ ports/         四个 Reader/Executor/Recorder 协议
├─ controller/    单串行循环、历史状态、停止保护
├─ adapters/      lib → ports
└─ api/           只读 /healthz、/readyz、/status、/metrics（待建）
```

- **分层**：`core` 只做决策（输入时间、历史、观测，输出副本意图），`controller` 管循环与状态，`ports` 声明所需能力，`adapters` 用 `lib` 实现协议，`main.py` 只负责集群内前台 `start`。
- **集群内优先**：默认走集群内传输（ServiceAccount 直连 API），配置从 ConfigMap 或环境变量读，不从命令行参数读；宿主 kubectl 传输只用于 CLI 与开发调试。暴露 `/healthz`、`/readyz`、`/status`、`/metrics`；收到 `SIGTERM` 先停决策、等在途写完再退出。
- **运行形态**：正式实验作为同集群单副本（Recreate）容量控制微服务（TEAM.md A09），部署与更新期间保证只有一个实例写目标副本数；`stop`/`status` 只作为宿主调试入口，不是集群内的运维方式。
- **可观测**：每个周期的决策以 JSONL 输出到 stdout，由 `observe` 归一为 `events` 中的伸缩触发与决策记录；控制器不自己写实验证据目录。
- **与 CLI 的关系**：`deploy autoscaler` 安装或切换控制器清单，`stop` 先停控制器，`observe` 采集其决策与 `/metrics`；控制器的部署与启停都经 `cli`，它自己不部署、不写实验产物。
- **边界**：不做全局最优求解、不预测、不改 Pod 资源规格；冲突规则保持确定性、可回溯。

## 5. experiments

`experiments` 是评测层：读实验矩阵，逐条以子进程调用 CLI 命令，收集退出码与产物并归档。它不直接操作集群，也不 import CLI 代码。

```text
experiments/
├─ __main__.py    入口：python -m experiments（run / analyze / continuity / continuity-scenario / continuity-analyze）
├─ matrix.py      实验矩阵的结构校验与加载
├─ batch.py       子进程调用、串行编排与重跑
├─ observation.py 观测基线、负载与采样窗口覆盖校验
├─ manifest.py    实验身份：构建、一致性校验、漂移核对
├─ archive.py     归档目录布局与文件清单
├─ records.py     三类记录的共享读取、UTC 时间解析与 load 窗口投影
├─ continuity/    扩容接流与缩容退出验证
└─ analysis/      关联、统计、绘图（plots.py 需可选依赖 matplotlib）
```

- **只经命令行**：每条实验 = 一条 `python -m cli ...` 子进程；参数、退出码、证据路径都从 JSON 读，不解析日志。评测层不直连集群、不改副本，需要观测就用 `cli query` / `cli events`。
- **一条 run 的完整流程**：`cli restore`（可选，恢复业务初态）→ `cli deploy <mode>`（读出实际部署身份）→ `cli observe` 与 `cli load run` 并行（同一 `recordsDir`）→ 收尾校验采集完整性。观测必须先于压测启动，否则压测期间没有集群侧证据；压测结束、失败或取消都要回收观测进程。
- **采集不完整即失败**：`cli load run` 会把执行器故障记进窗口并继续，顶层 `ok` 仍可为真。因此本层独立核对 `stoppedEarly`、`windowsPlanned`/`windowsWritten` 与 `verification`，任一不满足就报 `capture_incomplete` 并保留证据，不把不完整采集当成功。失败组在 `runs.json` 保留尝试、错误与证据路径，跳过成功清单构造。
- **观测生命周期**：发压前等待同一轮的两个目标服务、带 UID 的 Pod 与预算行，允许首轮因无差分而无效。压测期间持续检查观测进程，观测自行退出则终止本次压测并报错。收尾会限时等待尾窗落盘，再主动停止观测。没有伸缩事件不影响验收。
- **时间覆盖** 按 UTC 半开区间对齐，记录须有显式时区。每个有效负载窗口须与至少一轮有效采样有正时长交集，该轮须同时包含基线中的两个目标服务、带 UID 的 Pod 和预算。多窗口实验还须在发压期间至少完成一次这样的采样，避免用结束后才恢复的长窗替代全过程。允许采样起止时间错位，不要求逐秒覆盖。
- **身份取实际值**：manifest 的 `version`/`imageDigest`/`paramsSha256`/`manifestSha256` 来自 `deploy` 的 stdout，不抄矩阵声明值；`loadParams` 取实际压测计划与采集窗口数。矩阵 `conditions` 只用于核对漂移，对不上就报 `condition_drift` 并指出组别与字段。
- **预算只比稳定条件**：`nodeBudget` 顶层放 `nodeCount`、可分配 CPU/内存、`businessQuota`、`controlReserved`，完整快照留在 `snapshot` 里作为证据。跨组比较只比这些容量条件，`observedAt`、Pod UID 与实时用量不参与——否则同一环境的两次部署必然不匹配。
- **重试隔离**：每次尝试用独立的 `<output>/<label>/attempt-N/`，不追加到上一次的 records；正式汇总只读选中的成功尝试。
- **编排归它**：跑几组、什么顺序、失败重试与跳过、产物归档都在这一层；`cli` 不知道实验、矩阵和重跑的存在。
- **清单**：`manifest.json` 记录实验身份（编号、模式、版本、镜像摘要、`paramsSha256`、`manifestSha256`、负载参数、节点预算、压测位置）与文件清单，是回溯入口；三组对照的一致性检查以这些字段为输入。`manifestSha256` 已覆盖探针、preStop、宽限期等生命周期配置，不单列摘要。字段分两类：条件字段（`version`/`imageDigest`/`loadParams`/`nodeBudget`/`loadLocation`）三组必须逐项一致，策略字段（`mode`/`paramsSha256`/`manifestSha256`）按对照设计不同。
- **连续性分析** `continuity-analyze` 按服务对齐伸缩触发、Pod 生命周期与负载窗口。指定的服务没有触发时返回未归因。省略 `--service` 时沿用选中触发的服务。同一服务优先采用 `scale` 的实际触发时间，没有手动触发时采用观测时间。正式自研控制器运行只观察，评测层不手动伸缩。
- **触发窗口** 标准输出和 `continuity.json` 的 `transitions` 按时间列出每次触发。满足 `start <= triggerAt < end` 的窗口单列在 `window`，保留 `results`、`latencyMs`、有效性和原因。未命中时为 `null`。前后统计只计相邻触发之间的完整有效窗口。顶层 `trigger`、`triggerAt`、`before` 和 `after` 对应首次触发。分析不推断单条请求。
- **T04 独立形态 C1/C2 场景** `continuity-scenario` 核对 fixed、无 HPA 与控制器、起始副本的期望数、实际数和就绪数。取得观测基线后开始持续负载，按计划经 `cli scale` 依次触发 C1 扩容和 C2 缩容，触发消息并入 `events.jsonl`。场景与 `run` 共用观测回收、尾窗等待、负载摘要和落盘记录校验。提前停止、核验失败、窗口缺失或回收异常均返回失败，并保留已有记录。
- **独立场景的指标缺失** 仅当伸缩目标仍有完整 Pod UID 且标记 `partial=true`，同轮另一目标和预算有效时，允许在 `coverage` 中保留诊断。原始无效采样保持无效，多窗口实验在发压期间仍须至少完成一次完整有效采样。正式矩阵 `experiments run` 不适用这条例外。
- **图表是可选依赖**：`analysis.summarize` 默认导出 `summary.json` 与 CSV；PNG 需要 matplotlib，缺失时自动跳过（`analyze` 结果里 `figuresSkipped=true`），基础运行仍只用标准库。`--no-plots` 可显式关闭绘图。
- **归档**：正式归档的 `meta.md`、结果与图放 `course/docs/experiments/<id>/`，原始数据不入库。

## 6. 跨包约定：记录与产物

边界：CLI 只处理单次 run——`observe` / `load run` 的记录目录由调用方 `--records-dir` 显式指定，记录内不写实验编号；跨 run 的定位、检索与归档归 experiments 层。归档后的实验产物统一放在 `course/.evidence/experiments/<id>/`：

```text
<id>/
├─ manifest.json        experiments 写
├─ records/             即 CLI 单次 run 的 --records-dir 目录，experiments 归档时收入
│  ├─ load.jsonl        load 写
│  ├─ cluster.jsonl     observe 写：服务级 + Pod 级 + 窗口指标
│  └─ events.jsonl      observe 写：伸缩触发、Pod 生命周期、决策、异常
├─ raw/                 压测原始报告、kubectl dump（load 的窗口原始输出写 records 同级 raw/）
└─ figures/             analysis 写，只留最终图
```

三类记录，各有唯一写入者：

| 记录 | 写入者 | 内容 |
| --- | --- | --- |
| `load` | `load` | 压测端事实，不查集群 |
| `cluster` | `observe` | 集群侧状态与窗口统计，不从压测报告反推 |
| `events` | `observe` | 伸缩触发、Pod 生命周期、控制器决策、异常 |

字段（T02 维护字段字典与单位）：

- **`load`**：每窗口的目标到达率、实际发出率、完成量、未发出量；按结果分类的计数（成功、4xx、5xx、超时、连接失败）；关键操作延迟分位（P50/P95/P99）；业务完成（订单实际创建数）；阶段标记（阶段名与起止时间）。
- **`cluster` 服务级**：期望/实际/就绪副本、endpoint 数、服务 QPS、CPU 与内存的 requests 和实际用量。
- **`cluster` Pod 级**：Pod 名、UID、所在节点、状态、是否就绪、逐 Pod 请求计数、CPU 与内存。
- **`cluster` 预算**：节点 Allocatable、已分配、余量、Pending 与配额拒绝原因。
- **`cluster` 窗口**：固定窗口起止与数据有效性；缺失不得记成零。
- **`events` 伸缩触发**：时间、服务、from→to、触发方（`hpa` / `autoscaler` / 手动）、原因、期望/实际/就绪副本、结果。
- **`events` Pod 生命周期**：创建、就绪、开始终止、终止完成，带 UID 与节点。
- **`events` 控制器决策**：候选/最终目标、预算判断、选择原因、执行结果。
- **`events` 异常**：调度失败、配额拒绝、探针失败、OOM。

规则：

- **一种记录只有一个写入者**，字段共用一个字典（T02 维护），谁也不能替别人补记录。
- 伸缩触发由 `observe` 归一：HPA 看对象状态变化与它发出的事件，`autoscaler` 读决策记录；`scale` 的触发消息写在自己的证据 JSON 里，归档时由 `experiments` 原样并入 `events`（只搬运，不生成内容）。
- 不做逐请求记录：连续性问题只按窗口与触发时刻归因，不推断单条请求。
- 共用字段带 UTC 时间戳与服务名，实例事件另带 Pod UID；实验归属由记录所在目录表达（experiments 归档为 `<id>/records/`），记录内不写实验编号。
- 没有后台常驻服务：`observe` 前台运行期间写文件，`query` / `events` 直接读记录与集群状态。

## 附录

### A. 状态

| 包 | 状态 | 说明 |
| --- | --- | --- |
| `lib/kubernetes` | 已实现（宿主侧） | `Cluster` 覆盖 kubectl 读取/apply/exec/scale/等待；`read_resources`/`scale_deployment` 保留；in-cluster 传输仍为接口，待 C 接入 |
| `lib/metrics` | 已实现 | Prometheus 文本解析/筛选、metrics-server 用量、逐 Pod 应用计数抓取；口径见 T02 字段字典 |
| `lib/storage` | 已实现 | 原子 JSON 写入与严格读取；JSONL 追加/严格读取（B） |
| `lib/config` | 已实现 | 加载、必填校验、sha256、params/manifest 摘要 |
| `cli/commands/deploy` | 已实现 | `deploy` / `stop` / `status` / `restore` / `scale` / `status --check` 与三种模式 |
| `cli/commands/query` | 已实现 | 服务级、Pod 级只读视图与事件流；只读会话由 `services.runtime.Session` 组装 |
| `cli/commands/observe` | 已实现 | 前台采样写 cluster/events 记录，收尾导出 summary.json |
| `cli/commands/load` | 已实现 | 计划驱动的分阶段负载（集群内 Node 执行器），写 load.jsonl 与 load-summary.json |
| `autoscaler` | 骨架 | 包已按集群内形态建立；决策、循环、适配器、`/status` 待实现 |
| `experiments` | 已实现 | `run` / `analyze` / `continuity` / `continuity-scenario` / `continuity-analyze` 可用；`run` 按矩阵串行调 CLI 并写 manifest，`analyze` 导出 summary、CSV 与 PNG（PNG 需可选依赖 matplotlib，缺失时自动只出 CSV），`continuity-scenario` 执行 T04 独立形态 C1/C2 场景 |

### B. 起步命令

在 `course/src` 下运行（Python 3.12+，仅标准库）：

```powershell
python -B -m cli deploy fixed
python -B -m cli status
python -B -m cli status --check
python -B -m cli status --check --checks shared,persistence
python -B -m cli status --check --checks restart-desktop
python -B -m cli query services
python -B -m cli query pods --service carts
python -B -m cli events --since 10m
python -B -m cli scale --service carts --replicas 2
python -B -m cli deploy hpa
python -B -m cli deploy fixed
python -B -m cli deploy autoscaler
python -B -m cli stop
python -B -m cli observe --records-dir ../.evidence/experiments/E01/records --duration 300
python -B -m cli load run --plan plans/smoke.json --records-dir ../.evidence/experiments/E01/records
python -B -m experiments run --matrix plans/modes.json --output-dir ../.evidence/experiments/E01
python -B -m experiments analyze --records-dir ../.evidence/experiments/E01/records --output-dir ../.evidence/experiments/E01/analysis
python -B -m experiments analyze --records-dir <目录> --output-dir <目录> --no-plots
python -B -m experiments continuity --experiment-id E01 --service carts --replicas 2 --records-dir ../.evidence/experiments/E01/records
python -B -m experiments continuity-scenario --experiment-id T04 --service carts --plan cli/commands/load/plans/smoke.json --records-dir ../.evidence/experiments/T04/records --base-replicas 1 --up-replicas 2 --up-at 35 --down-at 75
python -B -m experiments continuity-analyze --records-dir ../.evidence/experiments/T04/records --service carts --output-dir ../.evidence/experiments/T04/analysis
```

离线测试（在 `course/src` 下运行，发现与放置规则见硬约束 8）：

```powershell
python -B -m unittest discover -s . -p "test_*.py" -v
```
