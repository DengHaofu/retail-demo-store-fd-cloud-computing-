"""从项目配置构造外部依赖；不创建证据，不持有锁。"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path

from lib.config import ConfigError
from lib.kubernetes import Cluster

from . import ServiceError, records, require
from .manifests import overlay_namespace
from .shared.resources import business_deployments, read_control_mode
from .shared.settings import ProjectSettings

# 压测与指标抓取的固定执行器（商城内的 checkout Pod，保证三组对照压测位置一致）
DEFAULT_EXECUTOR = "deployment/checkout"
Trace = Callable[[Sequence[str], str, str, int], None]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def build_cluster(settings: ProjectSettings, trace: Trace | None = None) -> Cluster:
    return Cluster(kubeconfig=settings.kubeconfig_path, context=settings.context,
                   operation_timeout_seconds=float(settings.cluster_config["timeouts"].get("readySeconds", 90)),
                   trace=trace)


class Session:
    """一次命令共用一份项目配置和一个集群客户端。

    部署时额外校验完整配置。会话只传递客户端跟踪回调，证据和锁由调用方管理。
    """

    def __init__(self, config_path: Path | None = None, *, deployment: bool = False,
                 trace: Trace | None = None) -> None:
        try:
            self.settings = ProjectSettings(config_path)
        except ConfigError as error:
            raise ServiceError(str(error)) from error
        settings = self.settings
        if deployment:
            settings.validate_deployment()
        self.config_path = settings.config_path
        self.context = settings.context
        self.kubeconfig_path = settings.kubeconfig_path
        if not deployment:
            require(self.kubeconfig_path.is_file(),
                    f"kubeconfig missing: {self.kubeconfig_path}; "
                    "先按 course/skills/kind-cluster 构建集群")
        self.control_ns = settings.control_ns
        self.controller = settings.controller
        self.targets = settings.targets
        self.metrics_config = settings.metrics_config
        self.cluster = build_cluster(settings, trace=trace)

    @cached_property
    def namespace(self) -> str:
        """只读访问按需读取 overlay，部署由渲染后的 Catalog 确定命名空间。"""
        return overlay_namespace(self.settings)

    # ------------------------------------------------------------------ 集群资源与副本控制模式
    def namespace_exists(self) -> bool:
        return bool(self.cluster.get_optional("namespace", self.namespace))

    def business_deployments(self) -> list[dict]:
        """商城业务服务 Deployment（label component=service）；namespace 缺失时为空表。"""
        return business_deployments(self.cluster, self.namespace)

    def live_mode(self) -> str:
        """只读判断当前副本控制方：fixed / hpa / autoscaler / CONFLICT / missing。"""
        return read_control_mode(self.cluster, self.namespace, self.control_ns,
                                 self.controller, self.targets)

    # ------------------------------------------------------------------ 记录展示（records）
    def evidence_rel(self, path: Path) -> str:
        """证据/记录文件的仓库相对路径，用于输出契约。"""
        return records.evidence_rel(path)
