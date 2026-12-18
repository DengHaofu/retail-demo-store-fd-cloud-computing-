"""基于本轮采集目标计算 QPS 与 CPU。仅保留按服务和 Pod UID 索引的上一轮计数器。"""
from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone

from lib.metrics import MetricsError, counter_delta, metrics_path, query, request_counter_name, request_total

from ..ports import MetricTargets, PodTarget, ServiceMetrics, Signal
from .cluster import KubeView, cpu_milli

Fetch = Callable[[str, float], str]

_DURATION_PART = re.compile(r"([0-9]+(?:\.[0-9]+)?)(ms|µs|μs|us|ns|h|m|s)")
_SECONDS = {"h": 3600, "m": 60, "s": 1, "ms": 1e-3, "µs": 1e-6, "μs": 1e-6, "us": 1e-6, "ns": 1e-9}


def _window_seconds(window: object) -> float | None:
    """PodMetrics.window 是 Go 时长，例如 484ms、15.2s 或 1m2.5s。"""
    if not isinstance(window, str) or not window:
        return None
    pos = 0
    seconds = 0.0
    while pos < len(window):
        part = _DURATION_PART.match(window, pos)
        if part is None:
            return None
        seconds += float(part[1]) * _SECONDS[part[2]]
        pos = part.end()
    return seconds if math.isfinite(seconds) else None


class ClusterMetricsReader:
    """服务级 QPS（两次计数差 / 秒）与 CPU 用量（metrics-server）；缺失标无效，不填零。"""

    def __init__(self, view: KubeView, *, port: int = 8080, timeout_seconds: float = 5,
                 fetch: Fetch | None = None) -> None:
        self.view = view
        self.port = port
        self.timeout = timeout_seconds
        self.fetch = fetch
        self._previous: dict[str, tuple[datetime, dict[str, dict[str, object]]]] = {}

    def _scrape(self, service: str, pod: PodTarget, at: datetime) -> tuple[str, dict[str, object]]:
        entry: dict[str, object] = {"pod": pod.name, "requestsTotal": None, "valid": False}
        if not pod.ip:
            entry["error"] = "pod has no IP"
            return pod.uid, entry
        result = query(endpoint=f"http://{pod.ip}:{self.port}{metrics_path(service)}",
                       expression=request_counter_name(service),
                       at=at, timeout_seconds=self.timeout, fetch=self.fetch)
        if not result.get("valid"):
            entry["error"] = result.get("error", "scrape failed")
            return pod.uid, entry
        try:
            series = result["series"]
            if not isinstance(series, list):
                raise MetricsError("missing counter series")
            entry["requestsTotal"] = request_total(series, service)
            entry["valid"] = True
        except MetricsError as error:
            entry["error"] = str(error)
        return pod.uid, entry

    def _qps(self, service: str, pods: Sequence[PodTarget], at: datetime) -> Signal:
        totals = dict(self._scrape(service, pod, at) for pod in pods)
        previous = self._previous.get(service)
        self._previous[service] = (at, totals)
        if not totals:
            return {"value": None, "valid": False, "at": at.isoformat(), "reason": "no ready pods to scrape"}
        if previous is None:
            return {"value": None, "valid": False, "at": at.isoformat(), "reason": "first window: no previous sample"}
        before_at, before = previous
        seconds = (at - before_at).total_seconds()
        if seconds <= 0:
            return {"value": None, "valid": False, "at": at.isoformat(), "reason": "non-positive window"}
        delta = counter_delta(before, totals)
        total = delta["total"]
        if not delta["valid"] or not isinstance(total, (int, float)):
            errors = sorted({str(e.get("error")) for e in totals.values() if e.get("error")})
            reason = "counter window invalid (new pod, restart or scrape failure)"
            return {"value": None, "valid": False, "at": at.isoformat(), "windowSeconds": seconds,
                    "reason": reason + (f": {errors[0]}" if errors else "")}
        return {"value": total / seconds, "valid": True,
                "at": at.isoformat(), "windowSeconds": round(seconds, 3)}

    @staticmethod
    def _cpu(pods: Sequence[PodTarget], usage: Mapping[str, Mapping] | None,
             error: str | None) -> Signal:
        if usage is None:
            return {"value": None, "valid": False, "at": None, "reason": f"metrics.k8s.io unavailable: {error}"}
        if not pods:
            return {"value": None, "valid": False, "at": None, "reason": "no running pods"}
        # 只校验本服务的 Pod，避免一个服务的坏样本污染另一个服务。
        samples = []
        for pod in pods:
            name = pod.name
            try:
                item = usage[name]
                # Metrics Server 可能只给出名字。带有 UID 时必须匹配同一个实例。
                uid = item["metadata"].get("uid")
                if uid and uid != pod.uid:
                    raise ValueError("pod UID mismatch")
                stamp = datetime.fromisoformat(item["timestamp"])
                if stamp.tzinfo is None:
                    raise ValueError("timestamp lacks timezone")
                containers = item["containers"]
                if not containers or len(containers) < pod.container_count:
                    raise ValueError("missing container usage")
                values = [cpu_milli(c["usage"]["cpu"]) for c in containers]
                if any(not math.isfinite(value) or value < 0 for value in values):
                    raise ValueError("invalid CPU usage")
            except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
                return {"value": None, "valid": False, "at": None,
                        "reason": f"partial: invalid CPU sample for {name}: {exc}"}
            samples.append((stamp, sum(values), item.get("window")))
        oldest, _, duration = min(samples, key=lambda sample: sample[0])
        return {"value": sum(value for _, value, _ in samples), "valid": True,
                "at": oldest.astimezone(timezone.utc).isoformat(),
                "windowSeconds": _window_seconds(duration)}

    def read(self, targets: MetricTargets, *, at: datetime) -> Mapping[str, ServiceMetrics]:
        usage_error = None
        try:
            usage = {item["metadata"]["name"]: item for item in self.view.pod_metrics()}
        except Exception as error:
            usage, usage_error = None, str(error)
        snapshot: dict[str, ServiceMetrics] = {}
        for service, running in targets.items():
            snapshot[service] = {
                "qps": self._qps(service, [pod for pod in running if pod.ready], at),
                "cpu": self._cpu(running, usage, usage_error),
            }
        return snapshot
