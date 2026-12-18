"""加载控制器配置，组装进程内共享的集群访问和四个端口。"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import adapters
from .controller import CapacityController
from .core import Policy, parse_policy
from .ports import DecisionRecorder


class ConfigError(ValueError):
    """配置文件缺失或非法。"""


@dataclass(frozen=True)
class RuntimeConfig:
    namespace: str
    interval_seconds: float
    http_port: int
    policy: Policy
    dry_run: bool
    metrics_port: int
    request_timeout_seconds: float


def parse_config(data: Mapping[str, Any]) -> RuntimeConfig:
    """只在启动时解析一次策略，保留宿主调试使用的可选参数。"""
    required = ("namespace", "intervalSeconds", "httpPort", "policy")
    missing = [key for key in required if key not in data]
    if missing:
        raise ConfigError(f"config missing keys: {', '.join(missing)}")
    interval = data["intervalSeconds"]
    if not isinstance(interval, (int, float)) or interval <= 0:
        raise ConfigError("intervalSeconds must be > 0")
    try:
        return RuntimeConfig(
            namespace=str(data["namespace"]),
            interval_seconds=interval,
            http_port=int(data["httpPort"]),
            policy=parse_policy(data["policy"]),
            dry_run=bool(data.get("dryRun", False)),
            metrics_port=int(data.get("metricsPort", 8080)),
            request_timeout_seconds=float(data.get("requestTimeoutSeconds", 5)),
        )
    except (TypeError, ValueError, OverflowError) as error:
        raise ConfigError(str(error)) from error


def read_config(path: Path) -> tuple[dict[str, Any], str]:
    """按挂载文件的原始字节计算摘要，供平台核验配置身份。"""
    try:
        raw = Path(path).read_bytes()
    except OSError as error:
        raise ConfigError(f"cannot read config {path}: {error}") from error
    try:
        config = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ConfigError(f"invalid JSON in {path}: {error}") from error
    if not isinstance(config, dict):
        raise ConfigError("config must be a JSON object")
    return config, hashlib.sha256(raw).hexdigest()


def build_controller(
    config: RuntimeConfig, *,
    request: adapters.ApiRequest | None = None,
    fetch: adapters.Fetch | None = None,
    on_cycle: Callable[[Mapping[str, object]], None] | None = None,
    recorder: DecisionRecorder | None = None,
) -> CapacityController:
    """共享一个 KubeView，按进程保留指标前值和缩容历史。"""
    timeout = config.request_timeout_seconds
    if request is None:
        request = adapters.default_request(timeout)
    view = adapters.KubeView(request, config.namespace)
    services = config.policy.names
    return CapacityController(
        resources=adapters.ClusterResourceReader(view, services),
        metrics=adapters.ClusterMetricsReader(view, port=config.metrics_port, timeout_seconds=timeout, fetch=fetch),
        executor=adapters.ScaleExecutor(view, services),
        recorder=adapters.StdoutRecorder() if recorder is None else recorder,
        policy=config.policy,
        interval_seconds=config.interval_seconds,
        dry_run=config.dry_run,
        on_cycle=on_cycle,
    )
