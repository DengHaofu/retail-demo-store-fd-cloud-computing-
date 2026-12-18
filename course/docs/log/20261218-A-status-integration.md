# 2026-12-18 A｜只读就绪检查与平台集成测试分离

- 分支 `codex/status-integration-split`，基线 `1ae5944`，功能提交 `bf70051`。本地验收，尚未创建 PR。
- 代码与使用说明见 [CLI 部署命令](../modules/cli/deploy.md)、[独立平台集成测试](../../integration/README.md)和[离线测试入口](../../src/README.md)。
- 离线测试通过 532 项，其中四个业务包 463 项，集成执行器、场景及夹具 69 项。CLI 和集成测试通过 Ruff，诊断负载脚本通过 Node 语法检查。

## 做了什么

`status --check` 只读核验当前环境。真实验收独立运行，部署、模式切换和手动伸缩均经过公开 CLI。原验收专用部署分支已移除。旧 `--checks` 参数提示迁移并返回 2。

在独立开发命名空间 `dev-status-split-1218` 和独立状态记录上运行 fixed、HPA 与 autoscaler。手动将 carts 从 1 调至 2，核验通过后调回 1。控制权切换中返回未就绪，三种稳定模式的检查均通过。重复部署 HPA 保留 UID，缺少控制器依赖、租约冲突、B2 下手动伸缩均按预期拒绝。

## 卡点与处理

- 同一集群的控制预留、操作锁和控制器共享。B2 专项结束后，在锁内核对资源归属、UID、零副本和本次部署摘要，复原并比对原停用控制器配置与部署规格。此复原是本次验收额外执行的操作。
- 验收收尾时测试工作负载活动 Pod 为 0，卷保留，预算探针无残留。共享商城仍为停止状态，验收前后部署记录一致。最后补充的业务拒绝与失锁同时发生的路径由离线测试覆盖。
- 隔离副本的 `course/.evidence/retail/` 下，`20261218T080013996515Z-integration/result.json` 覆盖 budget 和 ownership，`20261218T075749575211Z-integration/result.json` 覆盖 autoscaler，`20261218T080312927217Z-stop/result.json` 记录停机结果。运行产物不入库。

## 验收范围

本次未执行 shared、persistence、两项 HPA 负载、restart、restore 和 restart-desktop。未重启、未清库、未采集正式实验数据。A 在完整平台验收时另行排期，D 依据实际完成的场景核对交付。

## 引用

- [T01 实验平台](../tasks/T01_实验平台需求.md)
