# 2026-12-18 A｜CLI 业务服务分层与回归

- [PR #19](https://github.com/Jiadezhende/retail-demo-store/pull/19) · 分支 `feat/issue17-cli-services` · 实现提交 `7ce17d1`
- 涉及 `course/src/cli/`、`course/src/lib/kubernetes/`、`course/docs/modules/` 及源码与部署说明。
- 416 项离线测试通过。与 `88dc490` 对照的 13 个解析器帮助、选项和默认值一致。变更的 Python 文件通过 Ruff。未访问真实集群。

## 做了什么

按 [#17](https://github.com/Jiadezhende/retail-demo-store/issues/17) 拆出部署、查询、采样和压测的业务操作。命令选择步骤、管理前台进程和证据。部署与验收共用计划、控制权交接和复核流程。接口见 [CLI 服务分层](../modules/cli.md#服务分层)。

## 卡点与处理

在独立工作树接入已合并的 [PR #18](https://github.com/Jiadezhende/retail-demo-store/pull/18)，保留共享会话及其测试。内存集群替身验证了首次安装、切换和复用。故障注入覆盖失锁、停机未确认和恢复保护，也验证了执行器异常时保留原始输出及无效窗口。

## 下一步

A 与 B 按课程排期联调真实集群，核对控制权交接、负载窗口和信号收尾。

## 引用

- [T01 实验平台需求](../tasks/T01_实验平台需求.md)
- [T02 观测与压测工具需求](../tasks/T02_观测与压测工具需求.md)
