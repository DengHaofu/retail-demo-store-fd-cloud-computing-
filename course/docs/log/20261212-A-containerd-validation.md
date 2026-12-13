# 2026-12-12 A｜containerd 导入回归与 PR 交接

- PR：[#6](https://github.com/Jiadezhende/retail-demo-store/pull/6) · Issue：#4 · 分支 `codex/fix-docker-image-import` · 修复提交 `9a11c3a`
- 涉及路径：`course/src/lib/kubernetes/images.py`、部署镜像准备与 kind-cluster skill。
- 结论：overlay2 轻量导入通过；隔离 containerd 环境复现旧导入错误，单平台归档修复通过。

## 补充前次记录

补充 `20261211-A-docker-image-transport.md` 中当时因 Docker 未启动而未实测的记录；原记录保留，不回改历史。当前 PR 已创建为草稿。

## 实测结果

- 宿主：Docker Desktop 4.47.0、Engine 28.4.0、API 1.51、overlay2。已有 BusyBox 单平台导出并导入三个 kind 节点成功；锁定节点镜像按摘要拉取成功，但已有缓存。
- 隔离 Docker-in-Docker：Engine 28.4.0、API 1.51、containerd v1.7.28，DriverStatus 确认为 `io.containerd.snapshotter.v1`；kind v0.33.0，目标 linux/amd64。
- BusyBox 全新标签拉取成功；删除标签后按摘要拉取成功（不能排除 blob 缓存）。普通未过滤平台归档实际复现 `content digest ... not found`；同一镜像经共享单平台归档代码成功导入全部三个 kind 节点。
- 临时容器及匿名卷已清理，宿主全局存储保持 overlay2。测试工具镜像留作本地缓存。
- 国内测试工具镜像重试下载约 386.5 秒完成；镜像层进度显示后期持续慢速传输，未出现 media type 错误，不能将先前日志静默判断为连接卡死。

## 验证边界与交接

离线 59 项测试通过。上述实测验证镜像传输，不代表切换 Docker Desktop 全局 containerd 存储后从零部署通过；应用源码构建、完整部署及目标节点 Pod 启动仍需维护窗口验收。拉取 media type 异常未复现，根因未确认；PR 关联 Issue，不自动关闭。

原始运行证据不入库：`course/.evidence/issue4-light-check/result.json`、`course/.evidence/issue4-containerd-check/20261211T163503Z-test/result.json`；下载进度在后者父目录的 `20261211T162734Z-download/`。证据目录时间使用 UTC，本记录日期使用 Asia/Shanghai。

## 引用

- 任务：`course/docs/tasks/T01_实验平台需求.md`
- 操作入口：`course/skills/kind-cluster/SKILL.md`
