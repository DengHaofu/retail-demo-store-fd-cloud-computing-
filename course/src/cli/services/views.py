"""服务、Pod 和事件的只读业务视图。只合并调用方显式指定的记录目录。"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import NotRequired, TypedDict

from lib import metrics
from lib.kubernetes import KubernetesError
from lib.storage import iter_jsonl

from .shared.events import normalize_k8s_event, parse_since
from .runtime import DEFAULT_EXECUTOR, Session, utc_now
from .shared.resources import pod_ready


class ServicesView(TypedDict):
    mode: str
    namespace: str
    services: list[dict]
    targets: list[str]
    recordsDirs: list[str]


class PodsView(TypedDict):
    service: str
    namespace: str
    pods: list[dict]
    note: str


class EventsView(TypedDict):
    events: list[dict]
    count: int
    since: str | None
    service: str | None
    sources: dict
    liveErrors: NotRequired[dict[str, str]]


STALE_AFTER_SECONDS = 120


def _parse_ts(value: object) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _endpoints(session: Session, service: str) -> int | None:
    obj = session.cluster.get_optional("endpoints", service, session.namespace)
    if not obj:
        return None
    return sum(len(subset.get("addresses", [])) for subset in obj.get("subsets", []))


def _latest_windows(records_dirs: Sequence[Path]) -> dict[str, dict]:
    """各服务在指定记录目录内最近一条 valid=true 的 cluster 窗口记录。"""
    latest: dict[str, dict] = {}
    for records_dir in records_dirs:
        for record in iter_jsonl(Path(records_dir) / "cluster.jsonl"):
            if record.get("record") != "cluster" or record.get("kind") != "service":
                continue
            if not (record.get("window") or {}).get("valid"):
                continue
            service = str(record.get("service", ""))
            end = str((record.get("window") or {}).get("end", ""))
            current = latest.get(service)
            if service and (not current or end > str((current.get("window") or {}).get("end", ""))):
                latest[service] = record
    return latest


def query_services(session: Session, *, records_dirs: Sequence[Path] = ()) -> ServicesView:
    """读取实时副本和最近有效窗口。指标读取失败标为无效，损坏的记录抛出异常。"""
    mode = session.live_mode()
    deployments = {item["metadata"]["name"]: item for item in session.business_deployments()}
    try:
        usage = metrics.pod_usage(session.cluster, session.namespace)
    except (metrics.MetricsError, KubernetesError) as error:
        usage = {}
        usage_error = str(error)
    else:
        usage_error = None
    windows = _latest_windows(records_dirs)
    observed = utc_now()

    services = []
    for name in sorted(deployments):
        deployment = deployments[name]
        status = deployment.get("status", {})
        selector = deployment["spec"]["selector"]["matchLabels"]
        pods = session.cluster.get("pods", namespace=session.namespace,
                                   selector=",".join(f"{k}={v}" for k, v in selector.items()))["items"]
        active = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")]
        pod_names = [pod["metadata"]["name"] for pod in active]
        used = [usage[pod_name] for pod_name in pod_names if pod_name in usage]
        cpu_milli = sum(item["cpuMilli"] for item in used) if used else None
        memory_mi = sum(item["memoryMi"] for item in used) if used else None
        window = windows.get(name)
        entry = {
            "service": name,
            "target": name in session.targets,
            "replicas": {
                "desired": deployment["spec"].get("replicas", 1),
                "actual": status.get("replicas", 0),
                "ready": status.get("readyReplicas", 0),
            },
            "endpoints": _endpoints(session, name),
            "usage": {
                "valid": bool(pod_names) and len(used) == len(pod_names),
                "cpuMilli": cpu_milli,
                "memoryMi": memory_mi,
                "window": used[0]["window"] if used else None,
                "timestamp": used[0]["timestamp"] if used else None,
            },
            "window": None,
        }
        if usage_error:
            entry["usage"]["error"] = usage_error
        if window:
            end_stamp = _parse_ts((window.get("window") or {}).get("end"))
            age_seconds = (round((observed - end_stamp).total_seconds(), 3)
                           if end_stamp else None)
            entry["window"] = {
                "start": (window.get("window") or {}).get("start"),
                "end": (window.get("window") or {}).get("end"),
                "seconds": (window.get("window") or {}).get("seconds"),
                "valid": bool((window.get("window") or {}).get("valid")),
                "stale": (age_seconds is not None and age_seconds > STALE_AFTER_SECONDS),
                "ageSeconds": age_seconds,
                "qps": (window.get("qps") or {}).get("value"),
                "cpuMilli": (window.get("cpu") or {}).get("usageMilli"),
                "memoryMi": (window.get("memory") or {}).get("usageMi"),
                "cpuRequestsMilli": (window.get("cpu") or {}).get("requestsMilli"),
                "memoryRequestsMi": (window.get("memory") or {}).get("requestsMi"),
            }
        services.append(entry)
    return {"mode": mode, "namespace": session.namespace, "services": services,
            "targets": session.targets,
            "recordsDirs": [str(Path(d)) for d in records_dirs]}


def query_pods(session: Session, service: str) -> PodsView:
    """读取逐 Pod 状态与累计计数。服务不存在抛出 LookupError，缺失计数保留未知。"""
    deployment = session.cluster.get_optional("deployment", service, session.namespace)
    if not deployment:
        raise LookupError(f"unknown service {service!r}: deployment not found in {session.namespace}")
    pods = session.cluster.workload_pods("deployment", service, namespace=session.namespace)
    counters = metrics.scrape_request_totals(
        session.cluster, namespace=session.namespace,
        executor=DEFAULT_EXECUTOR, service=service, pods=pods)

    try:
        usage = metrics.pod_usage(session.cluster, session.namespace)
    except Exception:
        usage = {}
    items = []
    for pod in sorted(pods, key=lambda item: item["metadata"]["name"]):
        metadata = pod["metadata"]
        status = pod.get("status", {})
        uid = metadata["uid"]
        restarts = sum(int(container.get("restartCount", 0))
                       for container in status.get("containerStatuses", []))
        pod_usage_entry = usage.get(metadata["name"])
        items.append({
            "pod": metadata["name"],
            "uid": uid,
            "node": pod.get("spec", {}).get("nodeName"),
            "phase": status.get("phase"),
            "ready": pod_ready(pod),
            "terminating": bool(metadata.get("deletionTimestamp")),
            "restarts": restarts,
            "startedAt": status.get("startTime"),
            "requestsTotal": counters.get(uid, {}).get("requestsTotal"),
            "requestsValid": bool(counters.get(uid, {}).get("valid")),
            **({"requestsError": counters[uid]["error"]}
               if counters.get(uid, {}).get("error") else {}),
            "cpuMilli": pod_usage_entry["cpuMilli"] if pod_usage_entry else None,
            "memoryMi": pod_usage_entry["memoryMi"] if pod_usage_entry else None,
        })
    return {"service": service, "namespace": session.namespace, "pods": items,
            "note": "requestsTotal 是 Pod 启动以来业务路由的累计计数；"
                    "窗口 QPS 见 observe 的 cluster 记录。"}


def _service_match(record: dict, service: str) -> bool:
    if record.get("service") == service:
        return True
    pod = str(record.get("pod") or record.get("object") or "")
    return pod == service or pod.startswith(service + "-")


def _event_stamp(record: dict) -> datetime | None:
    # experiments 保留手动 scale 的 at，实时与观测事件使用 ts。查询不改写源记录。
    stamp = _parse_ts(record.get("ts") or record.get("at"))
    return stamp if stamp and stamp.tzinfo is not None else None


def query_events(session: Session, *, since: str | None = None, service: str | None = None,
                 records_dirs: Sequence[Path] = ()) -> EventsView:
    """只读合并实时与归档事件。时段无效抛出 ValueError，局部读取错误保留在 liveErrors。"""
    cutoff = None
    if since:
        cutoff = utc_now() - parse_since(since)

    def keep(record: dict) -> bool:
        stamp = _event_stamp(record)
        if cutoff and stamp and stamp < cutoff:
            return False
        if service and not _service_match(record, service):
            return False
        return True

    events: list[dict] = []
    sources: dict[str, list] = {"records": [], "liveNamespaces": []}
    for records_dir in records_dirs:
        path = Path(records_dir) / "events.jsonl"
        rows = [row for row in iter_jsonl(path) if keep(row)]
        events.extend(rows)
        sources["records"].append({"path": session.evidence_rel(path), "matched": len(rows)})

    live_errors: dict[str, str] = {}
    if session.namespace_exists():
        known = sorted({item["metadata"]["name"] for item in session.business_deployments()})
        for namespace in (session.namespace, session.control_ns):
            try:
                k8s_events = session.cluster.get("events", namespace=namespace)["items"]
            except KubernetesError as error:
                live_errors[namespace] = str(error)
                continue
            matched = 0
            for event in k8s_events:
                normalized = normalize_k8s_event(event, services=known)
                if normalized and keep(normalized):
                    normalized["namespace"] = namespace
                    events.append(normalized)
                    matched += 1
            sources["liveNamespaces"].append({"namespace": namespace, "matched": matched})

    deduped: dict[tuple, dict] = {}
    for record in events:
        key = (record.get("source"), record.get("namespace"),
               record.get("podUid") or record.get("object") or record.get("service"),
               record.get("reason"), _event_stamp(record), record.get("category"))
        deduped[key] = record
    earliest = datetime.min.replace(tzinfo=timezone.utc)
    ordered = sorted(deduped.values(), key=lambda record: _event_stamp(record) or earliest)
    return {"events": ordered, "count": len(ordered),
            "since": since, "service": service,
            "sources": sources,
            **({"liveErrors": live_errors} if live_errors else {})}
