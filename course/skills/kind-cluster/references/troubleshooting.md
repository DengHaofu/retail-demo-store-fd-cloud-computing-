# 常见问题与限制

何时读：运行报错、行为与预期不符，或在判断本 skill 是否适用于当前任务。

## 常见问题

| 现象 | 处理 |
| --- | --- |
| 镜像导入后 `ctr` 找不到 tar | 用 `docker image save --platform` + `kind load image-archive`，不要 `docker cp` 后再 `ctr import` |
| `kubectl delete` 在 30s 超时 | Pod 默认终止宽限期 30s；删除探针加 `--grace-period=1 --timeout=120s`（脚本已带） |
| 校正后探针立刻跑却 Pending/异常 | kubelet 重启后节点需重新 Ready；脚本已等 Allocatable 收敛且 Ready 后再探针 |
| `Allocatable` 仍是虚拟机容量，或校正不收敛 | 先看 [参考索引](../SKILL.md#参考索引) 的 budget-correction.md 失败模式与 `budget-correction.json`、`corrected-nodes.json` |
| 端口/网段冲突 | 先确认是否本机其他进程、VPN 或 Docker 网络真实占用；网段属内部参数，见 [参考索引](../SKILL.md#参考索引) 的 configuration.md；确需调整时记录变更并重采证据 |
| 清理报 ownership mismatch | 存在非本工具创建的同名容器/网络；先人工确认，不要强删 |
| 上次 `--keep` 后再次 `build` 被预检拒绝 | ownership 标记还在；先 `cleanup` |
| 创建过程中宿主机内存骤降导致中止 | 脚本在 `kind create` 期间监视宿主空闲内存，跌破阈值主动中止；关掉其他占内存程序后从 `check` 重来 |

## 限制

- 仅支持本项目的三节点单控制平面实验环境；不做 HA，也不做跨机调度。
- 容器节点共享 WSL2 内核，性能与真实虚拟机不完全等价；正式对照需固定环境。
- 只安装 kindnet，不装 CNI 之外的组件；PVC、Metrics Server、宿主重启恢复需另行验证。
- 仅支持 cgroup v2，cgroup v1 环境不适用。
- 预算是运行时修改，不是声明式配置；集群重建后必须重新执行 `build`。

## Docker Desktop 镜像存储

- `docker-image-store` 失败时，按[前置条件](../SKILL.md#前置条件)核对 Docker context 和存储标记。使用经典存储的机器需在 Docker Desktop 设置中启用 containerd 镜像存储，应用并重启后再核对。脚本不会更改该设置。
- 切换会暂时隐藏旧存储中的镜像和容器。已有集群时先保留需要的数据和运行证据，确认旧集群与网络的归属。切换后若节点不可见，不要直接删除 ownership 标记或重建同名集群。需要访问旧数据时切回原存储处理。

- `content digest sha256:... not found`：可能是多平台索引引用了本地未下载的内容。helper、商城及 Metrics Server 共用单平台归档入口，不再直接调用 `kind load docker-image`。参见 [kind 已知问题](https://kind.sigs.k8s.io/docs/user/known-issues/#unable-to-kind-load-docker-images)。
- API 能力不足：查看 `image-transport.json`，升级 Docker Client/Server，使两端 API 均满足 1.48+，并确认 CLI 支持 save 的 `--platform`。不要退回无平台过滤的导出。平台不存在/内容不全时，按原批准引用补齐该平台镜像后重试。参见 [Docker save 文档](https://docs.docker.com/reference/cli/docker/image/save/)。
- 拉取时报 `unexpected media type application/octet-stream`：与导入故障分别处理；保存 `run.log`（CLI 为编号命令日志）、`image-transport.json`，补充 Docker Desktop 版本。脚本只对原引用有限重试，不移除摘要，不改全局配置，不自动回退外网。单平台归档不能修复注册表的拉取响应。
- 当前没有经过验证并登记的备用国内源或可信离线镜像包，因此失败后明确阻塞。后续采用离线包必须先登记来源、原镜像摘要、平台与归档 SHA256，接收端校验包哈希及加载后的镜像身份；不能仅凭同名标签替换锁定镜像。

实机验收统一在 containerd 镜像存储下记录 Desktop/Engine/API/kind 版本、存储信息、目标平台和日志，覆盖节点准备、helper 导入、源码构建与商城部署，以及此前失败的多平台镜像在所有目标节点创建 Pod。离线测试只能验证命令编排和失败处理。
