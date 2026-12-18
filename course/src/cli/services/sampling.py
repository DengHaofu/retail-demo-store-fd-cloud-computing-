"""一次前台观测的事件基线、窗口差分和采样结果。只读集群，不写文件。"""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from lib import metrics
from lib.kubernetes import KubernetesError, effective_requests, quantity

from . import ServiceError
from .runtime import DEFAULT_EXECUTOR, Session, utc_now
from .shared import events as event_rules
from .shared.resources import pod_ready

FIRST_WINDOW_REASON = "first window: no previous sample"


class BaselineError(ServiceError):
    """一个或多个命名空间无法建立事件基线。"""


@dataclass(frozen=True)
class SampleBatch:
    cluster: list[dict]
    events: list[dict]


def _ignore(message: str) -> None:
    pass


def _budget_window_validity(*, first_window: bool, usage_error: str | None,
                            missing: int, total_nodes: int) -> dict:
    """预算窗口有效性：首窗口无前一次采样，和 service 窗口同口径标无效。"""
    if first_window:
        return {"valid": False, "partial": False, "reason": FIRST_WINDOW_REASON}
    if usage_error is not None:
        return {"valid": False, "partial": missing > 0,
                "reason": f"metrics-server: {usage_error}"}
    if missing:
        return {"valid": False, "partial": True,
                "reason": f"metrics-server: usage missing for {missing}/{total_nodes} nodes"}
    return {"valid": True, "partial": False, "reason": None}


def _budget(session: Session, *, first_window: bool = False) -> dict:
    """节点 Allocatable / 已分配 / 余量与配额用量；Pending Pod 及原因。

    有效性：首窗口没有前一次采样，整窗标无效；任一节点缺 metrics-server
    usage（usage 为 null）记 partial=true 且 valid=false——余量可算但实测
    缺失，不能当成完整窗口。
    """
    nodes = session.cluster.nodes()
    pods = session.cluster.get("pods", all_namespaces=True)["items"]
    quota = None
    quotas = session.cluster.get("resourcequotas", namespace=session.namespace)["items"]
    if quotas:
        hard = quotas[0]["spec"]["hard"]
        used = quotas[0].get("status", {}).get("used", {})
        quota = {"name": quotas[0]["metadata"]["name"],
                 "hard": {key: str(value) for key, value in hard.items()},
                 "used": {key: str(value) for key, value in used.items()}}
    try:
        usage = metrics.node_usage(session.cluster)
        usage_error = None
    except Exception as error:
        usage = {}
        usage_error = str(error)
    rows = []
    missing = 0
    for node in nodes:
        name = node["metadata"]["name"]
        committed = {"cpu": Decimal(0), "memory": Decimal(0)}
        for pod in pods:
            if pod["spec"].get("nodeName") == name and pod["status"]["phase"] not in ("Succeeded", "Failed"):
                request = effective_requests(pod)
                committed = {key: committed[key] + request[key] for key in committed}
        allocatable = node["status"]["allocatable"]
        node_usage_entry = usage.get(name)
        if node_usage_entry is None:
            missing += 1
            node_usage_entry = {}
        rows.append({
            "name": name,
            "allocatableCpuMilli": float(quantity(allocatable["cpu"]) * 1000),
            "allocatableMemoryMi": float(quantity(allocatable["memory"]) / 1024**2),
            "committedCpuMilli": float(committed["cpu"] * 1000),
            "committedMemoryMi": float(committed["memory"] / 1024**2),
            "freeCpuMilli": float((quantity(allocatable["cpu"]) - committed["cpu"]) * 1000),
            "freeMemoryMi": float((quantity(allocatable["memory"]) - committed["memory"]) / 1024**2),
            "usageCpuMilli": node_usage_entry.get("cpuMilli"),
            "usageMemoryMi": node_usage_entry.get("memoryMi"),
        })
    pending = []
    for pod in pods:
        if pod["status"]["phase"] != "Pending":
            continue
        conditions = pod["status"].get("conditions", [])
        unschedulable = next((c for c in conditions if c.get("reason") == "Unschedulable"), None)
        if unschedulable:
            pending.append({"pod": pod["metadata"]["name"], "uid": pod["metadata"]["uid"],
                            "namespace": pod["metadata"]["namespace"],
                            "reason": "Unschedulable",
                            "message": str(unschedulable.get("message", ""))[:300]})
    return {"nodes": rows, "quota": quota, "pending": pending,
            "windowValidity": _budget_window_validity(
                first_window=first_window, usage_error=usage_error,
                missing=missing, total_nodes=len(rows))}


def _controller_log_text(session: Session, *, since_iso: str, log: Callable[[str], None]) -> str:
    """抓取控制器各 Pod 自 since_iso 起的日志文本；控制器缺失或日志不可读返回空串。"""
    try:
        pods = session.cluster.workload_pods("deployment", session.controller,
                                             namespace=session.control_ns)
        chunks = []
        for pod in pods:
            name = pod["metadata"]["name"]
            try:
                chunks.append(session.cluster.logs(session.control_ns, name, since_time=since_iso))
            except KubernetesError as error:
                log(f"observe: controller logs {name} unavailable: {error}")
        return "\n".join(chunks)
    except KubernetesError as error:
        log(f"observe: controller unavailable: {error}")
        return ""


def _build_events_baseline(get_events: Callable[[str], list[dict]], namespaces: Sequence[str], *,
                           attempts: int = 5, sleep: Callable[[float], None] = time.sleep,
                           log: Callable[[str], None] = _ignore) -> set[tuple] | None:
    """按命名空间建立事件启动基线；任一命名空间重试耗尽返回 None。

    get_events(namespace) 返回该命名空间的事件列表或抛异常。两个命名空间
    都建立基线后才能开始采样，否则旧事件会被当成新事件写入记录。
    """
    seen: set[tuple] = set()
    pending = list(namespaces)
    tries = 0
    while pending:
        tries += 1
        retry = []
        for namespace in pending:
            try:
                items = get_events(namespace)
            except Exception as error:
                log(f"observe: events baseline {namespace} attempt {tries} failed: {error}")
                retry.append(namespace)
                continue
            event_rules.prefill_seen(items, namespace=namespace, seen=seen)
        pending = retry
        if pending and tries < attempts:
            sleep(2.0)
        elif pending:
            return None
    return seen


def _pod_rows(pods: list[dict], counters: dict, usage: dict, delta: Mapping, target: bool) -> list[dict]:
    pod_rows = []
    for pod in sorted(pods, key=lambda item: item["metadata"]["name"]):
        metadata = pod["metadata"]
        pstatus = pod.get("status", {})
        uid = metadata["uid"]
        entry = counters.get(uid, {})
        pod_usage_entry = usage.get(metadata["name"])
        request = effective_requests(pod)
        delta_value = (delta["pods"] or {}).get(uid)
        pod_rows.append({
            "pod": metadata["name"], "uid": uid,
            "node": pod.get("spec", {}).get("nodeName"),
            "phase": pstatus.get("phase"), "ready": pod_ready(pod),
            "terminating": bool(metadata.get("deletionTimestamp")),
            "restarts": sum(int(c.get("restartCount", 0))
                            for c in pstatus.get("containerStatuses", [])),
            "requestsTotal": entry.get("requestsTotal"),
            "requestsValid": bool(entry.get("valid")) if target else None,
            "windowRequests": delta_value,
            "cpuMilli": pod_usage_entry["cpuMilli"] if pod_usage_entry else None,
            "memoryMi": pod_usage_entry["memoryMi"] if pod_usage_entry else None,
            "requestsCpuMilli": float(request["cpu"] * 1000),
            "requestsMemoryMi": float(request["memory"] / 1024**2),
        })
    return pod_rows


def _validity(pods: list[dict], first: bool, usage_error: str | None,
              target: bool, qps_valid: bool, partial: bool) -> dict:
    if first:
        return {"valid": False, "partial": False, "reason": FIRST_WINDOW_REASON}
    if usage_error is not None:
        return {"valid": False, "partial": True, "reason": f"metrics-server: {usage_error}"}
    active = [row for row in pods if not row["terminating"]]
    missing = sum(1 for row in active if row["cpuMilli"] is None)
    if missing:
        return {"valid": False, "partial": True,
                "reason": f"metrics-server: usage missing for {missing}/{len(active)} pods"}
    if target and not qps_valid:
        return {"valid": False, "partial": partial, "reason": "counters invalid"}
    return {"valid": True, "partial": False, "reason": None}


class Sampler:
    """每次 start_sampling 创建一个独立实例，跨窗口关联计数、事件和 Pod 生命周期。"""

    def __init__(self, session: Session, services: list[str], seen: set[tuple], *,
                 now: Callable[[], datetime], monotonic: Callable[[], float],
                 log: Callable[[str], None]) -> None:
        self._session = session
        self._services = services
        self.interval = float(session.metrics_config["resolutionSeconds"])
        self._log = log
        self._now = now
        self._monotonic = monotonic
        self._last_tick = now().isoformat()
        self._last_monotonic = monotonic()
        self._first = True
        self._previous_counters: dict[str, dict] = {}
        self._previous_replicas: dict[str, int] = {}
        self._previous_pods: dict[str, dict] = {}
        self._seen_decisions: set = set()
        self._seen_events = seen

    def _service_sample(self, service: str, deployment: dict, all_pods: list[dict],
                        usage: dict, usage_error: str | None, seconds: float) -> dict:
        session = self._session
        target = service in session.targets
        selector = deployment["spec"]["selector"]["matchLabels"]
        pods = [pod for pod in all_pods
                if all(pod["metadata"].get("labels", {}).get(k) == v for k, v in selector.items())]
        active = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")]
        counters = (metrics.scrape_request_totals(
            session.cluster, namespace=session.namespace, executor=DEFAULT_EXECUTOR,
            service=service, pods=active) if target else {})
        delta = metrics.counter_delta(self._previous_counters.get(service, {}), counters)
        self._previous_counters[service] = counters
        qps_valid = bool(counters) and bool(delta["valid"]) and not self._first and seconds > 0
        qps = float(delta["total"]) / seconds if qps_valid else None
        rows = _pod_rows(pods, counters, usage, delta, target)
        endpoints = session.cluster.get_optional("endpoints", service, session.namespace)
        status = deployment.get("status", {})
        used = [usage[row["pod"]] for row in rows if row["pod"] in usage]
        return {
            "service": service, "target": target, "pods": rows,
            "window": _validity(rows, self._first, usage_error, target, qps_valid, bool(delta["partial"])),
            "replicas": {"desired": int(deployment["spec"].get("replicas", 1)),
                         "actual": status.get("replicas", 0), "ready": status.get("readyReplicas", 0)},
            "endpoints": (sum(len(s.get("addresses", [])) for s in endpoints.get("subsets", []))
                          if endpoints else None),
            "qps": {"value": qps, "unit": "requests/s", "valid": qps_valid},
            "cpu": {"requestsMilli": sum(row["requestsCpuMilli"] for row in rows),
                    "usageMilli": sum(p["cpuMilli"] for p in used) if used else None,
                    "unit": "millicore"},
            "memory": {"requestsMi": sum(row["requestsMemoryMi"] for row in rows),
                       "usageMi": sum(p["memoryMi"] for p in used) if used else None,
                       "unit": "Mi"},
        }

    def _kubernetes_events(self) -> list[dict]:
        session = self._session
        events = []
        for namespace in (session.namespace, session.control_ns):
            try:
                items = session.cluster.get("events", namespace=namespace)["items"]
            except KubernetesError:
                continue
            for event in event_rules.select_new_events(items, namespace=namespace, seen=self._seen_events):
                normalized = event_rules.normalize_k8s_event(event, services=self._services)
                if normalized:
                    events.append({**normalized, "namespace": namespace})
            # 只淘汰该命名空间已过期的事件版本，避免随机丢失仍存续的历史基线。
            if len(self._seen_events) > 20000:
                live = {event_rules.dedup_key(namespace, event) for event in items}
                self._seen_events = {key for key in self._seen_events
                                     if key[0] != namespace or key in live}
        return events

    def sample(self) -> SampleBatch:
        """采集同一窗口并推进差分基线。缺测标无效；核心集群读取失败则抛出异常。"""
        session = self._session
        tick, ts = self._monotonic(), self._now().isoformat()
        seconds = tick - self._last_monotonic
        window = {"start": self._last_tick, "end": ts, "seconds": round(seconds, 3)}
        try:
            usage = metrics.pod_usage(session.cluster, session.namespace)
            usage_error = None
        except Exception as error:
            usage, usage_error = {}, str(error)

        pods = session.cluster.get("pods", namespace=session.namespace)["items"]
        hpas = session.cluster.get("hpa", namespace=session.namespace)["items"]
        hpa_targets = {h["spec"]["scaleTargetRef"]["name"] for h in hpas}
        controller = session.cluster.get_optional("deployment", session.controller, session.control_ns)
        controller_active = bool(controller and controller["spec"].get("replicas", 0))
        cluster = []
        events = []
        for service in self._services:
            deployment = session.cluster.get_optional("deployment", service, session.namespace)
            if not deployment:
                continue
            row = self._service_sample(service, deployment, pods, usage, usage_error, seconds)
            desired = row["replicas"]["desired"]
            previous = self._previous_replicas.get(service)
            if row["target"] and previous is not None and previous != desired:
                trigger = "autoscaler" if controller_active else "scale-observed"
                events.append({
                    "record": "events", "category": "scaling", "reason": "replicasChanged",
                    "ts": ts, "service": service, "from": previous, "to": desired,
                    "trigger": "hpa" if service in hpa_targets else trigger,
                    "result": "observed", "source": "observe",
                })
            self._previous_replicas[service] = desired
            row["window"].update(window)
            cluster.append({"record": "cluster", "kind": "service", "ts": ts, **row})

        mode = session.live_mode()
        for row in cluster:
            row["mode"] = mode
        budget = _budget(session, first_window=self._first)
        validity = budget.pop("windowValidity")
        cluster.append({"record": "cluster", "kind": "budget", "ts": ts,
                        "window": {**window, **validity}, **budget})

        events.extend(self._kubernetes_events())
        self._previous_pods, lifecycle = event_rules.pod_lifecycle_transitions(
            self._previous_pods, pods, ts=ts, services=self._services)
        events.extend(lifecycle)
        if controller_active:
            text = _controller_log_text(session, since_iso=self._last_tick, log=self._log)
            events.extend(event_rules.controller_decisions(text, seen=self._seen_decisions))
        self._last_tick = ts
        self._last_monotonic = tick
        self._first = False
        return SampleBatch(cluster, events)


def start_sampling(session: Session, *, log: Callable[[str], None] = _ignore,
                   now: Callable[[], datetime] = utc_now, monotonic: Callable[[], float] = time.monotonic,
                   sleep: Callable[[float], None] = time.sleep) -> Sampler:
    """只读建立双命名空间基线。商城不存在时拒绝采样，事件重试耗尽抛出 BaselineError。"""
    if not session.namespace_exists():
        raise ServiceError(f"namespace {session.namespace} 不存在；先运行 python -B -m cli deploy fixed")
    services = sorted({item["metadata"]["name"] for item in session.business_deployments()})
    seen = _build_events_baseline(
        lambda ns: session.cluster.get("events", namespace=ns)["items"],
        (session.namespace, session.control_ns), log=log, sleep=sleep)
    if seen is None:
        raise BaselineError("事件启动基线建立失败：重试耗尽，集群事件仍不可读")
    log(f"observe events baseline: {len(seen)} historical events marked seen")
    return Sampler(session, services, seen, now=now, monotonic=monotonic, log=log)
