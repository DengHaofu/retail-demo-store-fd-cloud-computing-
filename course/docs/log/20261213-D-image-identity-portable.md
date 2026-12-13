# 2026-12-13 D｜镜像身份跨存储稳定化

- PR：[#8](https://github.com/Jiadezhende/retail-demo-store/pull/8) · 分支 `fix/image-identity-portable`
- 涉及路径：`course/src/cli/commands/deploy/{__init__,images}.py`、`course/deploy/`、`course/deploy/retail/images.lock.json`
- 结论：`deploy fixed` 在 containerd 存储下不再改写入库的镜像锁，重复部署 `digest` 一致。

## 问题

PR #7 修复了镜像**校验**路径（改用 `pullRef` 匹配 `RepoDigests`），但保留了 `imageId: info["Id"]` 的写入与使用。`docker image inspect` 的 `Id` 随存储驱动变化：

- overlay2：image config digest
- containerd：OCI index/manifest digest

由此产生两个后果：

1. **锁文件每次部署都被改写**。在 containerd 机器上 `git status` 永远不干净，容易误提交；跨机器交换锁文件时对方环境对不上。
2. **部署身份 `digest` 随存储驱动漂移**。`version_info()` 用 `imageId` 参与摘要计算，同一套镜像在两种存储上得到不同的 `digest`。而 `digest` 是 manifest 字段 `imageDigest` 的来源，直接进实验身份，会让三组对照的一致性校验误报。

第 2 点是主要问题：它影响实验可比性，不只是工作区整洁。

## 修复

镜像身份只用跨存储稳定的 registry 清单摘要：

- `localRef` 改为由 `pullRef` 派生（`retail-course/<name>:<tag>-<清单摘要前12位>`）
- `_node_images_ready` 只看该标签在节点上是否存在，不再比较节点侧 `id`
- `version_info()` 的摘要输入改用 `pullRef` + `localRef`，去掉 `imageId`
- `prepare_metrics` 同口径：本地标签由清单摘要派生，`lab-image` 不再记录 `Id`
- 锁文件不再写 `imageId`

一次性迁移：旧锁含 `imageId`，首次部署会重写成新结构；之后稳定。

## 验证

- 离线 133 项通过。`test_images.py` 的节点缓存用例改为断言标签存在性；新增断言锁文件不再含 `imageId`。
- 真机（Docker Desktop 29.10.1 / API 1.57，`io.containerd.snapshotter.v1`，kind 三节点）：
  - `deploy fixed` 通过，8 Pod 就绪、3 PVC 绑定
  - 连续两次部署 `digest` 均为 `sha256:d479627f0a8a…`，不再漂移
  - 第二次部署后锁文件字节不变

## 卡点与处理

- 旧锁与新结构并存时首次部署必然改写一次锁文件。这是预期的一次性迁移，不是不稳定；用第二次部署验证稳定。
- 未改动 PR #7 已修好的校验逻辑（`pullRef` 在 `RepoDigests` 中的精确匹配），只去掉 `Id` 的其余用途。

## 下一步

- A review：重点看 `version_info()` 的摘要输入变更是否影响既有实验身份口径。此前后续 deploy 记录的 `digest` 会变一次，属预期。
- D：T05 正式采集前冻结 `digest`，之后不再改算法。

## 引用

- 任务：`course/docs/tasks/T01_实验平台需求.md`
- 部署入口：`course/deploy/retail/README.md`
- 前序修复：PR [#7](https://github.com/Jiadezhende/retail-demo-store/pull/7)
