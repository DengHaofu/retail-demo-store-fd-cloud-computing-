# 2026-12-11 A｜Docker 镜像存储兼容导入

- Issue：#4 · PR：未创建 · 分支 `codex/fix-docker-image-import` · 主分支基线 `fb967d3`
- 涉及路径：`course/src/lib/kubernetes/`、`course/src/cli/commands/deploy/`、`course/skills/kind-cluster/` 及 T01 操作说明。
- 结论：离线回归通过；双存储后端实机验收未完成。

## 做了什么

helper、应用镜像及 Metrics Server 复用按目标节点平台导出的临时归档，通过 kind image-archive 导入；导入前记录版本、API、存储后端和平台，检查 API/CLI 能力，失败清理归档。保留所有目标工作节点标签与锁定 image ID 的跳过检查。

节点/helper/应用/Metrics Server 拉取均有三次同引用重试；日志保留原始错误与超时部分输出，不移除摘要、不切源、不修改 Docker 全局设置。归档导入无法修复注册表 media type 错误，拉取失败仍明确阻塞。未登记未经验证的备用源或离线包。

## 验证与阻塞

- Python 3.13.5；`python -B -m unittest discover -s course/src -t course/src -p "test_*.py"`：59 项通过，覆盖两种存储的命令编排、旧 API/CLI、缺平台内容、归档清理、拉取失败/超时重试及镜像跳过判断。
- `kind_cluster.py --help` 正常；`git diff --check` 通过。
- 本机只读探测：Docker Client 28.4.0、API 1.51、context `desktop-linux`；Linux Engine 命名管道不存在，Server 版本/存储后端无法取得。本次没有启动集群、构建应用或改变共享实验环境。

## 下一步

A/D 在维护窗口分别使用 overlay2 和 containerd 存储执行节点准备、helper 导入、应用源码构建与部署；覆盖报告失败的多平台镜像并验证所有目标节点可创建 Pod，归档版本和日志后再确认 Issue 的实机验收项。不能用离线测试结果勾选实机验收。

## 引用

- 任务：`course/docs/tasks/T01_实验平台需求.md`
- 操作与排错：`course/skills/kind-cluster/SKILL.md`
- Issue：<https://github.com/Jiadezhende/retail-demo-store/issues/4>
