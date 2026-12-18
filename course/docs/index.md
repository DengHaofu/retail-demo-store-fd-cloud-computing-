# 课程项目材料索引

本页只做导航：每份文档负责什么、该从哪里进入。项目目标、分工、执行规则与运行状态都在链接文档内维护，本页不复述、不摘要。

阅读按层级自顶向下：本页 → [TEAM.md](TEAM.md)（主线）→ 任务需求与协作规范 → [skills/](../skills/)（一项一个 SKILL.md，细节在各自子目录）。

## 文档索引

| 文档 | 负责内容 | 什么时候看 |
| --- | --- | --- |
| [TEAM.md](TEAM.md) | 主线：共同前提、T01—T06 任务清单、四人职责、两周交付节点、接口约定、实验场景、平台当前状态 | 领任务、看分工与排期、确认口径与状态 |
| [COLLABORATION.md](COLLABORATION.md) | 协作规范：目录归属、分支与提交、实验排期、数据归位、单一真源与文档同步 | 提代码、报数据、排实验 |
| [代码空间](../src/README.md) | 包间依赖、跨包约束、离线测试与模块导航 | 开发前了解共同约定 |
| [lib 公共库](modules/lib.md) | 集群与指标访问、存储、配置接口 | 复用公共能力 |
| [CLI 入口](modules/cli.md) | 命令分发、共享服务、输出契约与退出码 | 接入或调用 CLI |
| [部署与模式切换](modules/cli/deploy.md) | 部署、只读核验、恢复、停止与单服务副本 | 操作或核对平台 |
| [平台集成测试](../integration/README.md) | 隔离环境、场景选择、影响范围与证据 | 执行或核对真实平台验收 |
| [查询与事件](modules/cli/query.md) | 服务、Pod、实时与归档事件 | 读取运行状态 |
| [观测](modules/cli/observe.md) | 采样和事件归一、记录收尾 | 采集集群侧记录 |
| [压测](modules/cli/load.md) | 计划、执行器与负载结果核验 | 发压或检查窗口 |
| [autoscaler 容量控制器](modules/autoscaler.md) | 控制循环、协议、适配器与只读接口 | 接入集群内控制器 |
| [experiments 实验编排](modules/experiments.md) | 矩阵执行、完整性校验、身份核对、连续性与分析 | 组织和分析实验 |
| [跨包记录与产物](modules/records.md) | 三类记录的来源及归档目录 | 对接记录和查找实验产物 |
| [部署配置总纲](../deploy/README.md) | 分层原则、索引指针、调参导航、跨域边与校验入口 | 改部署配置或判断某参数放哪 |
| [商城部署](../deploy/retail/README.md) | 官方来源、Kustomize 覆盖、镜像锁、部署与模式切换验证 | 部署或复现商城 |
| [实验台配置](../deploy/lab/README.md) | Metrics Server 清单、控制预留、租约与 T03 接入参数 | 改实验台参数或排查控制器接入 |
| [tasks/](tasks/) | 六份任务需求 T01—T06：交付物、验收标准与协作边界 | 看某个任务要做到什么程度 |
| [log/README.md](log/README.md) | 开发记录的命名、模板与写入规则 | 记录一次开发 |
| [experiments/README.md](experiments/README.md) | 实验记录的目录、meta 模板与入库规则 | 归档一组实验 |
| [skills/](../skills/) | 操作 skill 目录：一项一个 SKILL.md；命名、归属与新增约定见协作规范 | 需要某类操作步骤时 |

## 目录结构

```text
course/
├─ docs/               课程文档（本页：docs/index.md）
│  ├─ index.md         本页：文档索引
│  ├─ TEAM.md          主线：分工、节点、接口、场景与状态
│  ├─ COLLABORATION.md 协作规范与单一真源
│  ├─ modules/         各包与跨包记录文档，CLI 命令组见 modules/cli/
│  ├─ tasks/           任务需求 T01—T06
│  ├─ log/             开发记录（README.md 为规则与模板）
│  └─ experiments/     实验记录（README.md 为规则与模板）
├─ src/                本期实验平台代码空间（见 src/README.md）
├─ integration/       T01 平台集成测试及其离线测试（见 integration/README.md）
├─ deploy/index.json   部署总入口（只放指针）
├─ deploy/local.json   本机工具配置（证据目录）
├─ deploy/README.md    分层原则、调参导航与校验入口
├─ deploy/retail/      商城对象、锁文件与 Kustomize 覆盖（见 README.md）
├─ deploy/lab/         实验台组件与参数（见 README.md）
├─ deploy/control/     伸缩目标与三种模式的参数
├─ skills/             操作 skill 目录（一项一个 SKILL.md，不设清单页）
├─ .evidence/          运行产物，不入库
└─ .local/             运行产物，不入库
```

## 维护约定

- 本页只放链接与定位信息；命令、参数、指标、结论与状态写在各自文档内，不在本页重复。
- 引用只沿层级走：上层指向下层，下层只回指上层或主线，不新增同级之间的互相引用。
- 同一事实只在一个文件维护，清单见 [COLLABORATION.md](COLLABORATION.md) 的「单一真源」；其他文档只写指针。
- skill 的增删不进本页：只加 `skills/<name>/` 目录与 `SKILL.md`，归属与命名见 [COLLABORATION.md](COLLABORATION.md) 的目录所有权。
- 新增、改名或删除文档时同步本页条目，保证每个链接可点击；目录规则说明用 `README.md`，项目级索引用 `index.md`，其余文档按主题命名。
