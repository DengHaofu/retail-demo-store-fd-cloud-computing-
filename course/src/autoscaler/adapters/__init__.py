"""将 lib 的技术能力转换成控制器端口；不包含容量规则。

Adapters turn `lib` capabilities into the four ports. They know Kubernetes JSON
and Prometheus text; they contain NO scaling rules. All cluster access goes
through one injected `request(path, method, body)` callable, which defaults to
`lib.kubernetes.incluster.request` (ServiceAccount transport). Pod /metrics are
fetched over plain HTTP by pod IP via `lib.metrics.query` (works in-cluster).
"""
from __future__ import annotations

import functools
import json
import math
import re
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import TextIO
from urllib.parse import quote

from lib.kubernetes import effective_requests, quantity
from lib.metrics import MetricsError, counter_delta, metrics_path, query, request_total

from ..ports import DecisionRecorder, MetricsReader, ReplicaExecutor, ResourceReader

ApiRequest = Callable[..., Mapping[str, object]]
Fetch = Callable[[str, float], str]

# Mirrors lib.metrics.request_counter_samples (T02 口径): which counter carries business requests.
_COUNTER = {"catalog": "gin_requests_total"}
_DEFAULT_COUNTER = "http_server_requests_seconds_count"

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


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _default_request(timeout_seconds: float) -> ApiRequest:
    """ServiceAccount transport with the configured per-request timeout bound in."""
    from lib.kubernetes import incluster  # imported lazily: only needed in the cluster
    return functools.partial(incluster.request, timeout=timeout_seconds)


# --------------------------------------------------------------------------- pod helpers


def _terminating(pod: Mapping) -> bool:
    return bool(pod.get("metadata", {}).get("deletionTimestamp"))


def _finished(pod: Mapping) -> bool:
    return pod.get("status", {}).get("phase") in ("Succeeded", "Failed")


def _ready(pod: Mapping) -> bool:
    return any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in pod.get("status", {}).get("conditions", []))


def _matches(pod: Mapping, selector: Mapping[str, str]) -> bool:
    labels = pod.get("metadata", {}).get("labels", {}) or {}
    return all(labels.get(key) == value for key, value in selector.items())


def _cpu_milli(value: object) -> float:
    return float(quantity(str(value)) * 1000)


def _memory_mi(value: object) -> float:
    return float(quantity(str(value)) / 1024**2)


class KubeView:
    """只读/写一层薄封装：路径拼接集中在这里 / the only place that builds API paths."""

    def __init__(self, request: ApiRequest, namespace: str) -> None:
        self.request = request
        self.namespace = namespace

    def deployment(self, name: str) -> Mapping:
        return self.request(f"/apis/apps/v1/namespaces/{self.namespace}/deployments/{name}")

    def pods(self, selector: Mapping[str, str] | None = None) -> list[Mapping]:
        path = f"/api/v1/namespaces/{self.namespace}/pods"
        if selector:
            path += "?labelSelector=" + quote(",".join(f"{k}={v}" for k, v in sorted(selector.items())))
        return list(self.request(path).get("items", []))

    def all_pods(self) -> list[Mapping]:
        return list(self.request("/api/v1/pods").get("items", []))

    def nodes(self) -> list[Mapping]:
        return list(self.request("/api/v1/nodes").get("items", []))

    def quotas(self) -> list[Mapping]:
        return list(self.request(f"/api/v1/namespaces/{self.namespace}/resourcequotas").get("items", []))

    def pod_metrics(self) -> list[Mapping]:
        return list(self.request(f"/apis/metrics.k8s.io/v1beta1/namespaces/{self.namespace}/pods").get("items", []))

    def scale(self, name: str, replicas: int) -> Mapping:
        return self.request(f"/apis/apps/v1/namespaces/{self.namespace}/deployments/{name}/scale",
                            "PATCH", {"spec": {"replicas": replicas}})


def _selector(deployment: Mapping) -> dict[str, str]:
    selector = deployment.get("spec", {}).get("selector", {}).get("matchLabels")
    if not selector:
        raise MetricsError(f"deployment {deployment.get('metadata', {}).get('name')} has no matchLabels")
    return dict(selector)


# --------------------------------------------------------------------------- metrics


class ClusterMetricsReader:
    """服务级 QPS（两次计数差 / 秒）与 CPU 用量（metrics-server）；缺失标无效，不填零。"""

    def __init__(self, view: KubeView, *, port: int = 8080, timeout_seconds: float = 5,
                 fetch: Fetch | None = None) -> None:
        self.view = view
        self.port = port
        self.timeout = timeout_seconds
        self.fetch = fetch
        self._previous: dict[str, tuple[datetime, dict[str, dict[str, object]]]] = {}

    def _scrape(self, service: str, pod: Mapping, at: datetime) -> tuple[str, dict[str, object]]:
        uid = str(pod["metadata"].get("uid", ""))
        entry: dict[str, object] = {"pod": pod["metadata"].get("name"), "requestsTotal": None, "valid": False}
        ip = pod.get("status", {}).get("podIP")
        if not ip:
            entry["error"] = "pod has no IP"
            return uid, entry
        result = query(endpoint=f"http://{ip}:{self.port}{metrics_path(service)}",
                       expression=_COUNTER.get(service, _DEFAULT_COUNTER),
                       at=at, timeout_seconds=self.timeout, fetch=self.fetch)
        if not result.get("valid"):
            entry["error"] = result.get("error", "scrape failed")
            return uid, entry
        try:
            entry["requestsTotal"] = request_total(result["series"], service)  # type: ignore[arg-type]
            entry["valid"] = True
        except MetricsError as error:
            entry["error"] = str(error)
        return uid, entry

    def _qps(self, service: str, pods: Sequence[Mapping], at: datetime) -> dict[str, object]:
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
        if not delta["valid"]:
            errors = sorted({str(e.get("error")) for e in totals.values() if e.get("error")})
            reason = "counter window invalid (new pod, restart or scrape failure)"
            return {"value": None, "valid": False, "at": at.isoformat(), "windowSeconds": seconds,
                    "reason": reason + (f": {errors[0]}" if errors else "")}
        return {"value": float(delta["total"]) / seconds, "valid": True,  # type: ignore[arg-type]
                "at": at.isoformat(), "windowSeconds": round(seconds, 3)}

    @staticmethod
    def _cpu(pods: Sequence[Mapping], usage: Mapping[str, Mapping] | None,
             error: str | None) -> dict[str, object]:
        if usage is None:
            return {"value": None, "valid": False, "at": None, "reason": f"metrics.k8s.io unavailable: {error}"}
        if not pods:
            return {"value": None, "valid": False, "at": None, "reason": "no running pods"}
        # 只校验本服务的 Pod，避免一个服务的坏样本污染另一个服务。
        samples = []
        for pod in pods:
            name = pod["metadata"]["name"]
            try:
                item = usage[name]
                stamp = datetime.fromisoformat(item["timestamp"])
                if stamp.tzinfo is None:
                    raise ValueError("timestamp lacks timezone")
                containers = item["containers"]
                expected = pod.get("spec", {}).get("containers", [])
                if not containers or len(containers) < len(expected):
                    raise ValueError("missing container usage")
                values = [_cpu_milli(c["usage"]["cpu"]) for c in containers]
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

    def read(self, services: Sequence[str], *, at: datetime) -> Mapping[str, object]:
        usage_error = None
        try:
            usage = {item["metadata"]["name"]: item for item in self.view.pod_metrics()}
        except Exception as error:
            usage, usage_error = None, str(error)
        snapshot: dict[str, object] = {}
        for service in services:
            try:
                pods = [pod for pod in self.view.pods(_selector(self.view.deployment(service)))
                        if not _terminating(pod) and not _finished(pod)]
            except Exception as error:
                reason = f"pod listing failed: {error}"
                snapshot[service] = {"qps": {"valid": False, "reason": reason},
                                     "cpu": {"valid": False, "reason": reason}}
                continue
            running = [pod for pod in pods if pod.get("status", {}).get("phase") == "Running"]
            snapshot[service] = {
                "qps": self._qps(service, [pod for pod in running if _ready(pod)], at),
                "cpu": self._cpu(running, usage, usage_error),
            }
        return snapshot


# --------------------------------------------------------------------------- resources


def _schedulable(node: Mapping) -> bool:
    if node.get("spec", {}).get("unschedulable"):
        return False
    if "node-role.kubernetes.io/control-plane" in (node.get("metadata", {}).get("labels") or {}):
        return False
    if not any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in node.get("status", {}).get("conditions", [])):
        return False
    return not any(t.get("effect") in ("NoSchedule", "NoExecute") for t in node.get("spec", {}).get("taints", []) or [])


def _quota_value(values: Mapping[str, object], kind: str) -> object:
    return values.get(f"requests.{kind}", values.get(kind))


class ClusterResourceReader:
    """预算视图：节点余量、配额、目标服务副本状态；失败直接抛出。"""

    def __init__(self, view: KubeView, services: Sequence[str], *, clock: Callable[[], datetime] = utc_now) -> None:
        self.view = view
        self.services = list(services)
        self.clock = clock

    def read(self) -> Mapping[str, object]:
        nodes = self.view.nodes()
        all_pods = self.view.all_pods()
        quotas = self.view.quotas()
        live = [pod for pod in all_pods if not _finished(pod)]

        services: dict[str, dict[str, object]] = {}
        target_uids: dict[str, str] = {}
        pending: list[dict[str, object]] = []
        target_used = [0.0, 0.0]
        for name in self.services:
            deployment = self.view.deployment(name)
            selector = _selector(deployment)
            template = effective_requests(deployment["spec"]["template"])
            pods = [pod for pod in live if pod["metadata"].get("namespace") == self.view.namespace
                    and _matches(pod, selector)]
            active = [pod for pod in pods if not _terminating(pod)]
            for pod in pods:
                target_uids[str(pod["metadata"]["uid"])] = name
                requests = effective_requests(pod)
                target_used[0] += float(requests["cpu"] * 1000)
                target_used[1] += float(requests["memory"] / 1024**2)
                if not pod["spec"].get("nodeName") and not _terminating(pod):
                    condition = next((c for c in pod.get("status", {}).get("conditions", [])
                                      if c.get("type") == "PodScheduled"), {})
                    pending.append({"service": name, "pod": pod["metadata"]["name"],
                                    "uid": pod["metadata"]["uid"], "reason": condition.get("reason"),
                                    "message": condition.get("message")})
            services[name] = {
                "desired": int(deployment["spec"].get("replicas", 1)),
                "created": len(active),
                "scheduled": sum(1 for pod in active if pod["spec"].get("nodeName")),
                "ready": sum(1 for pod in active if _ready(pod)),
                "terminating": len(pods) - len(active),
                "podCpuMilli": float(template["cpu"] * 1000),
                "podMemoryMi": float(template["memory"] / 1024**2),
            }

        node_view = []
        for node in sorted(nodes, key=lambda item: item["metadata"]["name"]):
            if not _schedulable(node):
                continue
            name = node["metadata"]["name"]
            allocatable = node["status"]["allocatable"]
            committed = [0.0, 0.0]
            target = [0.0, 0.0]
            for pod in live:
                if pod["spec"].get("nodeName") != name:
                    continue
                requests = effective_requests(pod)
                cpu, memory = float(requests["cpu"] * 1000), float(requests["memory"] / 1024**2)
                committed[0] += cpu
                committed[1] += memory
                if str(pod["metadata"].get("uid")) in target_uids:
                    target[0] += cpu
                    target[1] += memory
            node_view.append({
                "name": name,
                "freeCpuMilli": _cpu_milli(allocatable["cpu"]) - committed[0],
                "freeMemoryMi": _memory_mi(allocatable["memory"]) - committed[1],
                "targetCpuMilli": target[0], "targetMemoryMi": target[1],
            })

        quota = None
        for item in quotas:
            hard = item.get("spec", {}).get("hard", {})
            used = item.get("status", {}).get("used", {})
            cpu_hard, memory_hard = _quota_value(hard, "cpu"), _quota_value(hard, "memory")
            if cpu_hard is None and memory_hard is None:
                continue
            quota = {
                "name": item["metadata"]["name"],
                "hardCpuMilli": None if cpu_hard is None else _cpu_milli(cpu_hard),
                "hardMemoryMi": None if memory_hard is None else _memory_mi(memory_hard),
                "usedCpuMilli": _cpu_milli(_quota_value(used, "cpu") or "0"),
                "usedMemoryMi": _memory_mi(_quota_value(used, "memory") or "0"),
                "targetUsedCpuMilli": target_used[0], "targetUsedMemoryMi": target_used[1],
            }
            break  # the business namespace has exactly one quota (T01 renders it)

        return {"observedAt": self.clock().isoformat(), "services": services,
                "nodes": node_view, "quota": quota, "pending": pending}


# --------------------------------------------------------------------------- executor & recorder


class ScaleExecutor:
    """只改已登记目标服务的 deployments/scale；返回逐服务结果，不等待就绪。"""

    def __init__(self, view: KubeView, allowed: Sequence[str]) -> None:
        self.view = view
        self.allowed = set(allowed)

    def apply(self, targets: Mapping[str, int], *,
              should_stop: Callable[[], bool] | None = None) -> Mapping[str, object]:
        results: dict[str, object] = {}
        for name, replicas in sorted(targets.items()):
            if name not in self.allowed:
                results[name] = {"status": "failed", "error": "not a registered target service"}
                continue
            if should_stop is not None and should_stop():
                results[name] = {"status": "skipped", "reason": "stopping"}
                continue
            try:
                response = self.view.scale(name, int(replicas))
                results[name] = {"status": "accepted", "requested": int(replicas),
                                 "specReplicas": response.get("spec", {}).get("replicas"),
                                 "statusReplicas": response.get("status", {}).get("replicas")}
            except Exception as error:
                results[name] = {"status": "failed", "requested": int(replicas), "error": str(error)}
        return results


class StdoutRecorder:
    """每条决策一行 JSON 写 stdout，由 cli observe 抓取日志并归一为 events。"""

    def __init__(self, stream: TextIO | None = None) -> None:
        self.stream = stream
        self._lock = threading.Lock()

    def append(self, record: Mapping[str, object]) -> None:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)
        stream = self.stream or sys.stdout
        with self._lock:
            stream.write(line + "\n")
            stream.flush()


# --------------------------------------------------------------------------- builders


def _timeout(config: Mapping[str, object]) -> float:
    return float(config.get("requestTimeoutSeconds", 5))  # type: ignore[arg-type]


def _view(config: Mapping[str, object], request: ApiRequest | None) -> KubeView:
    return KubeView(request or _default_request(_timeout(config)), str(config["namespace"]))


def _services(config: Mapping[str, object]) -> list[str]:
    return [str(item["name"]) for item in config["policy"]["services"]]  # type: ignore[index]


def build_metrics_reader(config: Mapping[str, object], request: ApiRequest | None = None,
                         fetch: Fetch | None = None) -> MetricsReader:
    return ClusterMetricsReader(_view(config, request), port=int(config.get("metricsPort", 8080)),  # type: ignore[arg-type]
                                timeout_seconds=_timeout(config),
                                fetch=fetch)


def build_resource_reader(config: Mapping[str, object], request: ApiRequest | None = None) -> ResourceReader:
    return ClusterResourceReader(_view(config, request), _services(config))


def build_replica_executor(config: Mapping[str, object], request: ApiRequest | None = None) -> ReplicaExecutor:
    return ScaleExecutor(_view(config, request), _services(config))


def build_decision_recorder(config: Mapping[str, object]) -> DecisionRecorder:
    return StdoutRecorder()
