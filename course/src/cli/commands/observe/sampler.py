"""`observe --records-dir <目录> [--duration <秒>]`：前台采样并写记录。

每个采样窗口写 cluster.jsonl（服务级 + Pod 级 + 预算），并把伸缩触发、
Pod 生命周期、控制器决策与异常归一后追加 events.jsonl；SIGINT/SIGTERM
优雅收尾，结束时导出 summary.json。不设常驻服务；窗口数据缺失记为无效，
绝不填零。字段字典见 course/docs/tasks/T02_字段字典.md。

CLI 只处理单次 run：记录目录由调用方显式传入，本命令不感知实验编号；
跨 run 的定位与归档归 experiments 层。事件转换规则归 cli.services.events
（纯转换），控制器日志抓取等集群访问在本模块完成；记录收尾汇总归
cli.services.records；本模块只做采样编排。
"""
from __future__ import annotations

import signal
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path

from lib import metrics
from lib.kubernetes import KubernetesError, effective_requests, quantity
from lib.storage import append_jsonl

from cli import output
from cli.services import events as event_rules
from cli.services import records
from cli.services.runtime import DEFAULT_EXECUTOR, Session, utc_now
from cli.services.state import pod_ready

COMMAND = "observe"
STAGE = "cli.observe"
FIRST_WINDOW_REASON = "first window: no previous sample"


class _Stop:
    def __init__(self) -> None:
        self.flag = threading.Event()

    def install(self) -> None:
        def handler(signum, frame):  # noqa: ARG001
            self.flag.set()
        signal.signal(signal.SIGINT, handler)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, handler)


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------- 采样原语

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


def _controller_log_text(session: Session, *, since_iso: str) -> str:
    """抓取控制器各 Pod 自 since_iso 起的日志文本；控制器缺失或日志不可读返回空串。"""
    try:
        deployment = session.cluster.get_optional("deployment", session.controller,
                                                  session.control_ns)
        if not deployment or not deployment["spec"].get("replicas", 0):
            return ""
        pods = session.cluster.workload_pods("deployment", session.controller,
                                             namespace=session.control_ns)
        chunks = []
        for pod in pods:
            name = pod["metadata"]["name"]
            try:
                chunks.append(session.cluster.run(
                    ["logs", name, "-n", session.control_ns,
                     f"--since-time={since_iso}"]))
            except KubernetesError as error:
                log(f"observe: controller logs {name} unavailable: {error}")
        return "\n".join(chunks)
    except KubernetesError as error:
        log(f"observe: controller unavailable: {error}")
        return ""


# ---------------------------------------------------------------------- 主循环

def build_events_baseline(get_events, namespaces, *, attempts: int = 5,
                          sleep=time.sleep) -> set[tuple] | None:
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


def run(*, records_dir: Path, duration: int | None = None) -> int:
    if duration is not None and duration <= 0:
        return output.fail(COMMAND, stage=STAGE,
                           message="--duration 必须为正整数秒",
                           code="usage", exit_code=output.EXIT_USAGE)
    session = Session()
    if not session.namespace_exists():
        raise RuntimeError(f"namespace {session.namespace} 不存在；先运行 python -B -m cli deploy fixed")
    records_dir = Path(records_dir)
    records_dir.mkdir(parents=True, exist_ok=True)
    cluster_path = records_dir / "cluster.jsonl"
    events_path = records_dir / "events.jsonl"
    interval = float(session.metrics_config["resolutionSeconds"])
    stop = _Stop()
    stop.install()
    log(f"observe interval={interval:g}s "
        f"duration={duration if duration else 'until SIGINT'} -> {records_dir}")

    deployments = {item["metadata"]["name"]: item for item in session.business_deployments()}
    services = sorted(deployments)
    previous_counters: dict[str, dict[str, dict]] = {}
    previous_replicas: dict[str, int] = {}
    previous_pods: dict[str, dict] = {}
    seen_decisions: set = set()
    last_tick = utc_now().isoformat()
    started = time.monotonic()
    last_monotonic = started
    first_window = True
    samples = 0

    # 启动基线：把已存在的历史事件标记为已见，只记录本次运行期间产生的事件；
    # 两个命名空间都必须建立基线，重试耗尽则明确失败（不返回 ok=true）
    seen_events = build_events_baseline(
        lambda ns: session.cluster.get("events", namespace=ns)["items"],
        (session.namespace, session.control_ns))
    if seen_events is None:
        return output.fail(COMMAND, stage=STAGE,
                           message="事件启动基线建立失败：重试耗尽，集群事件仍不可读",
                           code="baseline_failed", exit_code=output.EXIT_FAIL)
    log(f"observe events baseline: {len(seen_events)} historical events marked seen")

    while not stop.flag.is_set():
        tick_start = time.monotonic()
        window_start = last_tick
        ts = utc_now().isoformat()
        window_end = ts
        window_seconds = tick_start - last_monotonic
        last_monotonic = tick_start

        try:
            usage = metrics.pod_usage(session.cluster, session.namespace)
            usage_error = None
        except Exception as error:
            usage = {}
            usage_error = str(error)

        all_pods = session.cluster.get("pods", namespace=session.namespace)["items"]
        hpas = session.cluster.get("hpa", namespace=session.namespace)["items"]
        controller_obj = session.cluster.get_optional("deployment", session.controller,
                                                      session.control_ns)
        controller_active = bool(controller_obj and controller_obj["spec"].get("replicas", 0))
        service_records = []
        for service in services:
            deployment = session.cluster.get_optional("deployment", service, session.namespace)
            if not deployment:
                continue
            status = deployment.get("status", {})
            selector = deployment["spec"]["selector"]["matchLabels"]
            wanted = {pod["metadata"]["uid"] for pod in all_pods
                      if all(pod["metadata"].get("labels", {}).get(k) == v
                             for k, v in selector.items())}
            pods = [pod for pod in all_pods if pod["metadata"]["uid"] in wanted]
            active = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")]
            counters = (metrics.scrape_request_totals(
                            session.cluster, namespace=session.namespace,
                            executor=DEFAULT_EXECUTOR, service=service, pods=active)
                        if service in session.targets else {})
            delta = metrics.counter_delta(previous_counters.get(service, {}), counters)
            previous_counters[service] = counters
            qps_valid = bool(counters) and bool(delta["valid"]) and not first_window
            qps = (float(delta["total"]) / window_seconds) if qps_valid else None

            desired = int(deployment["spec"].get("replicas", 1))
            if service in session.targets and service in previous_replicas \
                    and previous_replicas[service] != desired:
                trigger = "unknown"
                for item in hpas:
                    if item["spec"]["scaleTargetRef"]["name"] == service:
                        trigger = "hpa"
                if trigger == "unknown":
                    trigger = "autoscaler" if controller_active else "scale-observed"
                append_jsonl(events_path, {
                    "record": "events", "category": "scaling", "reason": "replicasChanged",
                    "ts": ts, "service": service,
                    "from": previous_replicas[service], "to": desired,
                    "trigger": trigger, "result": "observed",
                    "source": "observe"})
            previous_replicas[service] = desired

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
                    "requestsValid": bool(entry.get("valid")) if service in session.targets else None,
                    "windowRequests": delta_value,
                    "cpuMilli": pod_usage_entry["cpuMilli"] if pod_usage_entry else None,
                    "memoryMi": pod_usage_entry["memoryMi"] if pod_usage_entry else None,
                    "requestsCpuMilli": float(request["cpu"] * 1000),
                    "requestsMemoryMi": float(request["memory"] / 1024**2),
                })
            endpoints_obj = session.cluster.get_optional("endpoints", service, session.namespace)
            endpoints = (sum(len(s.get("addresses", [])) for s in endpoints_obj.get("subsets", []))
                         if endpoints_obj else None)
            used = [usage[p["pod"]] for p in pod_rows if p["pod"] in usage]
            active_rows = [row for row in pod_rows if not row["terminating"]]
            missing_usage = sum(1 for row in active_rows if row["cpuMilli"] is None)
            if first_window:
                window_valid = False
                window_partial = False
                window_reason = FIRST_WINDOW_REASON
            elif usage_error is not None:
                window_valid = False
                window_partial = True
                window_reason = f"metrics-server: {usage_error}"
            elif missing_usage:
                window_valid = False
                window_partial = True
                window_reason = (f"metrics-server: usage missing for "
                                 f"{missing_usage}/{len(active_rows)} pods")
            elif service in session.targets and not qps_valid:
                window_valid = False
                window_partial = bool(delta["partial"])
                window_reason = "counters invalid"
            else:
                window_valid = True
                window_partial = False
                window_reason = None
            service_records.append({
                "record": "cluster", "kind": "service", "ts": ts,
                "mode": None,  # 由下方统一填充
                "service": service, "target": service in session.targets,
                "window": {"start": window_start, "end": window_end,
                           "seconds": round(window_seconds, 3),
                           "valid": window_valid,
                           "partial": window_partial,
                           "reason": window_reason},
                "replicas": {"desired": desired,
                             "actual": status.get("replicas", 0),
                             "ready": status.get("readyReplicas", 0)},
                "endpoints": endpoints,
                "qps": {"value": qps, "unit": "requests/s", "valid": qps_valid}
                       if service in session.targets else
                       {"value": None, "unit": "requests/s", "valid": False},
                "cpu": {"requestsMilli": sum(p["requestsCpuMilli"] for p in pod_rows),
                        "usageMilli": (sum(p["cpuMilli"] for p in pod_rows
                                           if p["cpuMilli"] is not None)
                                       if used else None),
                        "unit": "millicore"},
                "memory": {"requestsMi": sum(p["requestsMemoryMi"] for p in pod_rows),
                           "usageMi": (sum(p["memoryMi"] for p in pod_rows
                                           if p["memoryMi"] is not None)
                                       if used else None),
                           "unit": "Mi"},
                "pods": pod_rows,
            })

        mode = session.live_mode()
        for record in service_records:
            record["mode"] = mode
            append_jsonl(cluster_path, record)

        budget = _budget(session, first_window=first_window)
        validity = budget.pop("windowValidity")
        append_jsonl(cluster_path, {"record": "cluster", "kind": "budget", "ts": ts,
                                    "window": {"start": window_start, "end": window_end,
                                               "seconds": round(window_seconds, 3),
                                               **validity},
                                    **budget})

        # k8s 事件归一（新业务命名空间 + 控制命名空间；历史事件已被启动基线排除）
        for namespace in (session.namespace, session.control_ns):
            try:
                k8s_events = session.cluster.get("events", namespace=namespace)["items"]
            except KubernetesError:
                continue
            for event in event_rules.select_new_events(k8s_events, namespace=namespace,
                                                       seen=seen_events):
                normalized = event_rules.normalize_k8s_event(event, services=services)
                if normalized:
                    normalized["namespace"] = namespace
                    append_jsonl(events_path, normalized)
        if len(seen_events) > 20000:  # 防长跑膨胀
            seen_events = set(list(seen_events)[-10000:])

        # Pod 生命周期迁移（就绪 / 终止完成）
        previous_pods, lifecycle = event_rules.pod_lifecycle_transitions(
            previous_pods, all_pods, ts=ts, services=services)
        for event in lifecycle:
            append_jsonl(events_path, event)

        # 控制器决策日志（集群访问在本模块，解析归 events 服务层）
        log_text = _controller_log_text(session, since_iso=window_start)
        for event in event_rules.controller_decisions(log_text, seen=seen_decisions):
            append_jsonl(events_path, event)

        samples += 1
        last_tick = window_end
        first_window = False
        if duration is not None and time.monotonic() - started >= duration:
            break
        elapsed = time.monotonic() - tick_start
        if elapsed > interval:
            log(f"observe: sample overrun {elapsed:.1f}s > {interval:g}s")
        stop.flag.wait(max(0.0, interval - elapsed))

    summary = records.summarize(records_dir=records_dir)
    log(f"observe finished: samples={samples} records={records_dir}")
    return output.emit({
        "schemaVersion": output.SCHEMA_VERSION, "command": COMMAND, "ok": True,
        "samples": samples,
        "intervalSeconds": interval,
        "records": session.evidence_rel(records_dir),
        "evidence": session.evidence_rel(records_dir),
        "summary": summary,
    })
