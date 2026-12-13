"""事件转换与合并规则：k8s 事件 / Pod 状态迁移 / 控制器日志 → events 记录。

只做纯转换与归一：不访问集群、不写记录文件；日志抓取等集群访问由调用方
（observe）完成，文本交给本层解析。采样侧与查询侧共用同一口径。
字段字典见 course/docs/tasks/T02_字段字典.md。
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone

from .state import pod_ready

# k8s Event reason → events 记录类别；不在表内的 reason 只保留 Warning 异常类。
# 集合与字段字典对齐：podLifecycle reason ∈ Scheduled/Created/Started/Ready/
# Terminating(Killing)/Terminated。
_POD_LIFECYCLE = {
    "Scheduled": "created",       # 调度成功视为创建起点
    "Created": "created",
    "Started": "ready-ish",       # 容器启动；就绪以 Pod 条件为准（采样侧记录）
    "Killing": "terminating",
}
_ABNORMALITY = {
    "FailedScheduling", "Failed", "BackOff", "Unhealthy", "OOMKilling",
    "Evicted", "FailedMount", "FailedCreatePodSandBox", "CrashLoopBackOff",
    "ImagePullBackOff", "ErrImagePull", "ProbeWarning", "FailedKillPod",
}
_SCALING = {"SuccessfulRescale"}

_SINCE = re.compile(r"^(\d+)([smh])$")
_HPA_NEW_SIZE = re.compile(r"New size:\s*(\d+)")


def dedup_key(namespace: str, event: Mapping[str, object]) -> tuple:
    """k8s 事件的去重键：命名空间 + uid + resourceVersion。"""
    metadata = event.get("metadata") or {}
    return (namespace, metadata.get("uid"), metadata.get("resourceVersion"))


def prefill_seen(items: Sequence[Mapping[str, object]], *, namespace: str,
                 seen: set) -> int:
    """启动基线：把已存在的历史事件标记为已见（不写记录），返回标记数。

    observe 启动时调用一次，保证只有本次运行期间产生的事件进入记录；
    历史事件（上次部署、上次 HPA 测试残留等）不写入 events.jsonl。
    """
    count = 0
    for event in items:
        seen.add(dedup_key(namespace, event))
        count += 1
    return count


def select_new_events(items: Sequence[Mapping[str, object]], *, namespace: str,
                      seen: set) -> list[Mapping[str, object]]:
    """返回尚未见过的事件并把其键记入 seen；同一事件多次采样只返回一次。"""
    fresh = []
    for event in items:
        key = dedup_key(namespace, event)
        if key in seen:
            continue
        seen.add(key)
        fresh.append(event)
    return fresh


def parse_since(value: str) -> timedelta:
    """解析 `--since` 时段：300s / 10m / 2h。"""
    match = _SINCE.match(value.strip())
    if not match:
        raise ValueError(f"invalid --since duration: {value!r}（支持 300s / 10m / 2h）")
    amount = int(match.group(1))
    unit = match.group(2)
    return timedelta(seconds=amount * {"s": 1, "m": 60, "h": 3600}[unit])


def event_time(event: Mapping[str, object]) -> str | None:
    """k8s Event 的时间戳：优先 eventTime / lastTimestamp。"""
    for key in ("eventTime", "lastTimestamp", "firstTimestamp"):
        value = event.get(key)
        if value:
            return str(value)
    metadata = event.get("metadata") or {}
    stamp = metadata.get("creationTimestamp")
    return str(stamp) if stamp else None


def _service_of(pod_name: str, services: Sequence[str]) -> str | None:
    for service in services:
        if pod_name == service or pod_name.startswith(service + "-"):
            return service
    return None


def normalize_k8s_event(
    event: Mapping[str, object],
    *,
    services: Sequence[str],
) -> dict[str, object] | None:
    """把一条 k8s Event 归一为 events 记录；噪音事件返回 None。

    类别：scaling / podLifecycle / abnormality；控制器决策不在这里产生
    （由 controller_decisions 解析控制器日志文本归一）。
    podLifecycle 只保留能归属到业务服务的事件（控制命名空间的 Pod 噪音丢弃）。
    """
    reason = str(event.get("reason", ""))
    involved = event.get("involvedObject") or {}
    kind = str(involved.get("kind", ""))
    name = str(involved.get("name", ""))
    uid = involved.get("uid")
    message = str(event.get("message", ""))[:500]
    if reason in _SCALING:
        category = "scaling"
    elif kind == "Pod" and reason in _POD_LIFECYCLE:
        category = "podLifecycle"
    elif reason in _ABNORMALITY or str(event.get("type", "")) == "Warning":
        category = "abnormality"
    else:
        return None
    record: dict[str, object] = {
        "record": "events",
        "category": category,
        "reason": reason,
        "ts": event_time(event),
        "objectKind": kind,
        "object": name,
        "message": message,
        "count": event.get("count", 1),
        "source": "kubernetes",
    }
    if kind == "Pod":
        service = _service_of(name, services)
        if category == "podLifecycle" and not service:
            # 无业务服务归属的 Pod 生命周期（控制命名空间等）是噪音，丢弃
            return None
        record["pod"] = name
        if uid:
            record["podUid"] = str(uid)
        if service:
            record["service"] = service
    elif kind in ("Deployment", "HorizontalPodAutoscaler"):
        service = _service_of(name, services)
        if service:
            record["service"] = service
        if kind == "HorizontalPodAutoscaler":
            # SuccessfulRescale 消息形如 "New size: 3; reason: cpu resource utilization ..."
            record["hpa"] = name
            if category == "scaling":
                match = _HPA_NEW_SIZE.search(message)
                record["from"] = None          # k8s 事件只含新副本数，旧值不可知
                record["to"] = int(match.group(1)) if match else None
                record["trigger"] = "hpa"
                record["result"] = "observed"
    return record


def pod_lifecycle_transitions(
    previous: dict[str, dict],
    current_pods: list[dict],
    *,
    ts: str,
    services: Sequence[str],
) -> tuple[dict[str, dict], list[dict]]:
    """对比两次采样得到 就绪 / 终止完成 事件（创建与开始终止由 k8s 事件覆盖）。"""
    now: dict[str, dict] = {}
    events: list[dict] = []
    for pod in current_pods:
        uid = pod["metadata"]["uid"]
        name = pod["metadata"]["name"]
        service = _service_of(name, services)
        ready = pod_ready(pod)
        terminating = bool(pod["metadata"].get("deletionTimestamp"))
        now[uid] = {"pod": name, "ready": ready, "terminating": terminating,
                    "service": service}
        before = previous.get(uid)
        if before is None:
            continue
        if ready and not before["ready"]:
            events.append({"record": "events", "category": "podLifecycle", "reason": "Ready",
                           "ts": ts, "pod": name, "podUid": uid,
                           **({"service": service} if service else {}),
                           "message": "pod became Ready", "source": "observe"})
        if terminating and not before["terminating"]:
            events.append({"record": "events", "category": "podLifecycle", "reason": "Terminating",
                           "ts": ts, "pod": name, "podUid": uid,
                           **({"service": service} if service else {}),
                           "message": "deletionTimestamp set", "source": "observe"})
    for uid, before in previous.items():
        if uid not in now:
            events.append({"record": "events", "category": "podLifecycle", "reason": "Terminated",
                           "ts": ts, "pod": before["pod"], "podUid": uid,
                           **({"service": before["service"]} if before["service"] else {}),
                           "message": "pod object removed", "source": "observe"})
    return now, events


def controller_decisions(text: str, *, seen: set) -> list[dict]:
    """把控制器日志文本（JSONL 决策行）归一为 events 记录；纯转换，不访问集群。

    seen 为调用方持有的去重集合（跨窗口复用）。
    """
    events = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            decision = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(decision, dict):
            continue
        key = (decision.get("ts") or decision.get("time"), line[:200])
        if key in seen:
            continue
        seen.add(key)
        events.append({"record": "events", "category": "decision",
                       "ts": str(decision.get("ts") or decision.get("time")
                                 or datetime.now(timezone.utc).isoformat()),
                       "service": decision.get("service"),
                       "decision": decision, "source": "autoscaler"})
    return events
