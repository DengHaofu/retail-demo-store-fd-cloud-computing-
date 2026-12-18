# 组员协作规范

2026-12-18 更新，适用于四人小组在 `retail-demo-store` 上的课程项目实施期。
分工与任务口径见 [TEAM.md](TEAM.md)；环境搭建见 [skills/kind-cluster/SKILL.md](../skills/kind-cluster/SKILL.md)。

## 1. 目录所有权

只改自己负责的目录，其他目录如需修改先在群里说明。

| 目录 / 文件 | 主责 | 其他人 |
| --- | --- | --- |
| `course/skills/<skill>/` | 交付该 skill 的任务负责人（当前 kind-cluster 属 T01 / A） | 只读；新增、改名或删除前先在群里确认归属 |
| `course/docs/tasks/T01` | A | T01 变更须同步 TEAM.md 的接口约定 |
| `course/docs/tasks/T02` | B | — |
| `course/docs/tasks/T03` | C | — |
| `course/docs/tasks/T04—T05` | D | — |
| `course/docs/tasks/T06` | 各自负责自己章节 | 合稿由 D 组织 |
| `course/docs/log/` | 各自的记录 | 只追加，不改别人的历史记录；命名规则见 [log/README.md](log/README.md) |
| `course/docs/experiments/` | D 主笔；meta 条件由 A/B/C 提供 | 在自己负责的目录内写入，不改已归档目录 |
| `course/docs/TEAM.md` | A 维护、D 复核 | 涉及分工变更须两人确认 |
| `course/docs/COLLABORATION.md` | D | 全员可提修改建议 |
| `course/src/cli/commands/deploy/`（部署、模式、恢复、只读核验、`scale`） | A | 只经命令行调用，不改内部实现；`scale` 与控制器、`deploy` 不并发 |
| `course/integration/` | A 负责 T01 真实平台验收和夹具 | 在独占时段使用隔离的开发命名空间与独立状态记录。场景通过 CLI 操作平台，夹具访问边界见[代码空间](../src/README.md) |
| `course/src/cli/commands/query/`（服务级与 Pod 级只读视图、事件流） | B | 只读，不改集群；T04/T05 与评测层经此取数，不直接调集群 API |
| `course/src/cli/commands/observe/`（采样、事件归一、导出） | B | 记录字段按 T02 字段字典；前台运行写记录，不设常驻服务 |
| `course/src/cli/commands/load/`（四阶段压测、压测端记录） | B | 负载档位由 T05 标定给出，脚本不写死；压测位置三组一致 |
| `course/src/autoscaler/`（core / ports / controller / adapters / api） | C：集群内控制器 | 经 `cli deploy autoscaler` 部署，只改目标副本数；`core`、`ports` 零依赖 |
| `course/src/experiments/`（batch / manifest / continuity / analysis） | D：编排与统一执行 | 只经 subprocess 调 CLI，不 import `cli` / `autoscaler`，不直连集群或改副本 |
| `course/src/lib/kubernetes/` | A：共用集群访问 | 不包含容量决策与模式切换流程 |
| `course/src/cli/services/{runtime,shared/settings,shared/resources,shared/guard}.py` | A 维护公共会话、配置、资源判断和操作保护 | `shared/guard.py` 提供 Lease 和状态读写，部署命令控制持锁范围与证据目录 |
| `course/src/cli/services/images/`、`rollout/` 及同级 `manifests.py`、`state.py`、`probes.py`、`workloads.py` | A 维护镜像、部署、核验、探针和工作负载操作 | 通过部署命令使用，T01 集成夹具的访问范围见[代码空间](../src/README.md#平台集成测试) |
| `course/src/cli/services/{views,sampling,load}.py` | B 维护查询视图、采样和压测 | 命令层管理前台进程、信号和记录写入，服务层负责取数、执行和核验 |
| `course/src/cli/services/{shared/events,records}.py` | B 维护事件转换与记录汇总 | 不访问集群，只有 `summarize` 写入目录摘要 |
| `course/src/lib/config/` | A：配置、契约校验与哈希 | 不含业务规则与实验参数 |
| `course/src/lib/{metrics,storage}/` | B：指标访问与数据读写 | 不反向依赖控制器或脚本 |
| `course/deploy/`（部署指针、商城 Kustomize 覆盖、锁文件、实验台组件与模式参数） | A | T03 只改伸缩相关字段 |

代码空间只有四个包：`lib/`、`cli/`、`autoscaler/`、`experiments/`。旧的 `scripts/` 与旧代码空间说明已删除；控制器包由 `capacity_scheduler/` 迁往 `autoscaler/`，旧包不再保留。

新增 skill：目录用 `course/skills/<kebab-name>/`，入口为 `SKILL.md`（frontmatter 含 `name`、`description`，文末附参考索引），细节放 `references/`，配置放 `assets/`，脚本放 `scripts/`。归属由交付它的任务主责确认；课程索引只登记 `skills/` 目录，不逐个登记 SKILL。

## 2. 分支与提交

- `master` 保持可复现：随时能从干净克隆跑通 `course/skills/kind-cluster` 的 `check`。
- 工作分支短命名：`feat/<主题>`、`fix/<主题>`、`docs/<主题>`、`exp/<实验编号>`。
- 一次提交只做一件事；提交信息用 `feat:` `fix:` `docs:` `exp:` `chore:` 前缀，正文写"为什么"，不写"改了哪些文件"。
- 不提交：`course/.local/`、`course/.evidence/`、任何 `kubeconfig`、`private/` 目录、个人机器路径。
- 提交前自查：`git status` 里不该出现本机绝对路径与凭据；文档里的命令路径能被另一位组员原样复制执行。

## 3. 实验排期与互不干扰

- 正式对照实验由 D 统一排期、串行执行；排期确定后在群里公告时间段，期间其他人不在共享集群上做部署、手动伸缩或压力测试。
- 开发与自测使用独立 namespace（例如 `dev-<姓名>`），不占用正式实验使用的 namespace 与端口。
- 正式实验前按 [TEAM 的对照方案](TEAM.md#实验场景与对照方案) 确认"只有一个副本控制方"；切换动作统一走 A 提供的入口，不在集群上手工并启两套控制器。
- 实验过程中出现异常，先记录现场（时间、现象、`kubectl` 输出），再决定是否中止；中止的实验保留记录，不覆盖重跑。

## 4. 开发记录、实验数据与环境产物

三类东西三个位置，不混放：

| 位置 | 放什么 | 谁写 | 入库 |
| --- | --- | --- | --- |
| `course/docs/log/` | 一次 PR / 一个功能一条记录 | 每人自己 | 是 |
| `course/docs/experiments/` | 一组实验条件一个目录 | D 主笔，A/B/C 提供片段 | 是（只 `meta` / `result` / `notes` / 图） |
| `course/.evidence/` | 环境验收产物（集群构建、诊断与平台集成测试证据） | A | 否 |

- 两类记录的命名、模板与写入规则分别在 [log/README.md](log/README.md) 与 [experiments/README.md](experiments/README.md)，本节只定位置与归属，不重复格式。
- 实验编号由 D 统一分配并写入 `meta.md`；共用数据字段按 [TEAM.md](TEAM.md) 的接口约定，不在此另立一套。
- 阶段验收确需留证时，把 `result.json`、`preflight.json` 这类结论性文件复制进对应 `experiments/` 目录，而不是提交整个 `.evidence/`。

## 5. 单一真源与文档同步

同一事实只在一个文件维护，其他文件写指针，不抄写取值：

| 事实类别 | 唯一维护位置 |
| --- | --- |
| 项目前提、任务清单、角色职责、阶段边界、实验场景、决策、平台当前状态 | [TEAM.md](TEAM.md) |
| 单个任务的交付物、验收标准与协作边界 | [tasks/](tasks/) 中对应文档 |
| 分支、提交、排期、数据归位与文档同步流程 | 本文件 |
| 开发记录、实验记录的命名、模板与入库规则 | [log/README.md](log/README.md)、[experiments/README.md](experiments/README.md) |
| 节点规格、kind/Kubernetes 版本、集群镜像、网段、端口、预算参数 | [cluster.json](../skills/kind-cluster/assets/cluster.json) |
| 商城上游版本、官方/自建镜像来源与版本、Kustomize 覆盖、命名空间/配额/基础副本 | `course/deploy/retail/` 的锁文件与 `overlays/local/` |
| 伸缩目标（实验策略） | `course/deploy/control/targets.json` |
| 模式控制参数（固定副本、HPA、autoscaler 预留） | `course/deploy/control/<mode>/params.json` |
| 控制命名空间、控制预算、Lease、Metrics Server 参数 | `course/deploy/lab/control-plane.json`、`metrics.json` |
| 部署指针与本机证据路径 | `course/deploy/index.json`、`local.json` |
| 预算公式与预期 Allocatable | `skills/kind-cluster/references/budget-correction.md` |
| skill 的命名、目录结构与归属 | 本文件「目录所有权」 |
| 各 skill 的操作步骤、配置字段与排错 | 对应 skill 的 `SKILL.md` 及其 `references/` |
| 指标字段字典与采集口径 | T02 交付物 |
| 跨包依赖、开发约束与离线测试入口 | [代码空间](../src/README.md) |
| 代码包结构、接口、实现状态与示例 | [lib](modules/lib.md)、[cli](modules/cli.md)、[autoscaler](modules/autoscaler.md)、[experiments](modules/experiments.md)，签名与 TODO 以源码为准 |
| CLI 公共输出与各命令组的参数、产出 | [公共契约](modules/cli.md)、[部署](modules/cli/deploy.md)、[查询](modules/cli/query.md)、[观测](modules/cli/observe.md)、[压测](modules/cli/load.md) |
| 三类记录的写入边界与归档布局 | [跨包记录与产物](modules/records.md) |
| 决策规则与参数 | T03 交付物 |
| 实验评价口径与结论 | T05 交付物 |

数值类事实（版本、配额、预算、超时、镜像摘要）以配置或运行证据为准；其他文档只引用文件与字段，或标明来源与推导，不另立一份“当前值”。

- 模块内部变更由对应代码负责人同步 `course/docs/modules/` 下的模块页。CLI 命令组各自维护 `modules/cli/` 下的页面。只有跨包约定、测试入口或导航变化时才改 `course/src/README.md`。
- 需求或约束变化：先判断是否触及 TEAM 的共同前提或实验场景；触及则先改 `TEAM.md` 中的对应条目，再落到 `tasks/T0x`；只影响单个任务交付细节的，直接改对应 `T0x`。
- README、模块说明和任务需求优先引用对应的维护文档或配置，避免直接引用单次开发日志或实验记录。记录模板与归档规则见第 4 节。
- 平台状态（通过/未验证）只在 [TEAM.md 的平台当前状态](TEAM.md#平台当前状态)用三行维护，不逐条抄实验日志。
- 命令与路径变更（目录移动、配置字段改名）由改动者负责同步该 skill 的 `SKILL.md` 与相关需求文档，否则视为未完成。
- skill 内部引用保持单向：`SKILL.md` → 其 `references/`，`references/` 只回指该 `SKILL.md`；skill 之间不互链。

## 6. 检查点与交接

- 每日 10 分钟同步：昨天完成什么、今天做什么、卡在哪；阻塞超过半天要在群里说明。
- 第 4 天检查点：真实链路、可用指标、有效扩容是否成立；不成立则调整方案，不增加任务。
- 冻结后只做必要修复与重跑；新增想法记入待办，不临时改口径。
- 交接：每个任务交付时留下"起点—入口—命令—预期输出"，保证他人无需口头解释即可接手；最终交付索引由 T06 整理，只汇总源码、数据与运行入口，课程文档导航见 [index.md](index.md)。

## 7. 变更与争议

- 技术方案分歧：先按 `TEAM.md` 的共同前提判断；前提未覆盖的，由主责角色提出方案，D 组织 10 分钟内决策并记录，不长期悬置。
- 影响验收口径的变更必须全员知情；只在个人分支里改口径不算数。
- 与他人实验冲突时，以已公告的正式实验排期优先。
