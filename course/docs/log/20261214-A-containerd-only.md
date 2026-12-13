# 2026-12-14 A｜统一 containerd 镜像存储与重建验收

- 基于 [PR #8](https://github.com/Jiadezhende/retail-demo-store/pull/8) 的 `bac309c`，分支 `codex/containerd-only`，修复提交 `3d866c1`。
- 涉及 `course/skills/kind-cluster/`、`course/src/lib/kubernetes/`、`course/src/cli/commands/deploy/` 与 T01 部署文档。
- 结论为 138 项离线测试通过。使用本地已缓存的锁定镜像重建三节点集群后，首次部署、重复部署及购物冒烟通过。

## 修复

按 TEAM.md A04，集群预检、预算重校和部署操作核对 Docker Desktop 的 containerd 存储标记。普通状态查询、停止与清理保留给旧环境。脚本不切换宿主机设置。

原实现分别按仓库摘要与宿主镜像 ID 计算 Metrics Server 的导入和部署标签。两者取值不同时，禁止拉取的 Pod 无法使用已导入的镜像。现精确匹配锁定的完整仓库引用，部署清单直接复用导入标签。回归测试覆盖同仓库多摘要、摘要不符和宿主 ID 不同的情况。

## 验收

以下路径相对 `course/.evidence/`，目录名使用 UTC。验收使用新卷，旧卷数据未导入。

| 检查 | 结果 | 证据 |
| --- | --- | --- |
| 集群重建 | 18 项预检通过，跨节点 DNS、Service、预算校正和调度探针通过 | `preflight.json`、`result.json` |
| 首次 fixed 部署 | 8 个 Pod 就绪，3 个 PVC 绑定，Metrics API 就绪 | `retail/20261213T175045280627Z-deploy/` |
| 重复部署与 UI 购物 | PostgreSQL 订单由 0 增至 1。镜像锁字节、版本、三项摘要、Pod 和 PVC 的 UID 均未变 | `retail/20261213T175601151865Z-deploy/` 下的 `result.json` 和 `containerd-comparison.json` |
| 预算与控制权 | 配额拒绝、资源不足 Pending、fixed 和 HPA 重复切换、B2 依赖缺失及并发部署保护通过。收尾恢复后订单、购物车、结算缓存计数均为 0 | `retail/20261213T175723846960Z-status-check/result.json` |
| 停止商城 | 业务与后端 Pod 为 0，三节点 Ready，3 个 PVC 保持 Bound | `retail/20261213T180214239446Z-stop/result.json` |

本次执行 `status --check --checks budget,ownership`。未重跑其余六项平台自检、Docker Desktop 重启或正式对照实验。D 在正式采集前按 T05 冻结新版镜像摘要和实验参数。

## 引用

- [T01 实验平台需求](../tasks/T01_实验平台需求.md)
- [集群构建与检查](../../skills/kind-cluster/SKILL.md)
- [商城部署与验收](../../deploy/retail/README.md)
