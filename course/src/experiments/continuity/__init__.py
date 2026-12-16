"""连续性的两种形态：独立触发，以及并入正式运行后只观察。

- 独立触发（fixed 模式）：评测层调用 ``cli scale`` 制造一次副本增减，再由
  ``cli observe`` 记录事件；scale 的触发消息从它自己的 JSON 原样并入
  ``events``，只搬运、不生成内容。
- 并入自研控制器正式运行（autoscaler 模式）：只观察，触发来自控制器，评测
  层不得手动伸缩，也不直接改副本。

连续性只按窗口与触发时刻归因，不做逐请求推断。
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

from lib.storage import append_jsonl, iter_jsonl

from experiments import batch

#: 触发方：独立形态由 CLI scale 产生，正式形态由控制器产生。
TRIGGER_SCALE = "scale-observed"
TRIGGER_CONTROLLER = "autoscaler"

#: 独立形态要求当前处于 fixed 模式且没有控制器在跑。
REQUIRED_MODE = "fixed"


class ContinuityError(RuntimeError):
    """模式不符、控制器在跑或 CLI 调用失败。"""


def run_isolated(
    *,
    experiment_id: str,
    service: str,
    target_replicas: int,
    output_dir: Path,
    stop_event: Event,
    cwd: Path | None = None,
    timeout: float = 600.0,
) -> Mapping[str, object]:
    """fixed 模式下制造一次副本增减，并记录对应事件。

    先经 ``cli status`` 确认 fixed 且无控制器在跑，再调
    ``cli scale --service <名> --replicas <n>``；触发消息从 scale 的 JSON
    原样并入 records 的 ``events.jsonl``（只搬运，不生成内容）。
    """
    records_dir = Path(output_dir)
    records_dir.mkdir(parents=True, exist_ok=True)

    status = batch.invoke_cli(("status",), timeout=timeout, cwd=cwd, stop_event=stop_event)
    if not status.get("ok"):
        raise ContinuityError(f"status failed: {status.get('error')}")
    snapshot = status.get("stdout") or {}
    mode = snapshot.get("mode")
    if mode != REQUIRED_MODE:
        raise ContinuityError(
            f"scale requires {REQUIRED_MODE} mode; current mode is {mode!r}")
    controller = snapshot.get("controller") or {}
    if int(controller.get("actual") or 0) > 0:
        raise ContinuityError("autoscaler is running; scale is not allowed")

    scaled = batch.invoke_cli(
        ("scale", "--service", service, "--replicas", str(target_replicas)),
        timeout=timeout, cwd=cwd, stop_event=stop_event,
    )
    if not scaled.get("ok"):
        raise ContinuityError(f"scale failed: {scaled.get('error')}")
    payload = scaled.get("stdout") or {}
    trigger = payload.get("trigger")
    if not isinstance(trigger, Mapping):
        raise ContinuityError("scale result has no trigger payload to archive")

    # 原样并入 events：只搬运 CLI 产出的触发消息，不补字段。
    archived = dict(trigger)
    archived["record"] = "events"
    archived["category"] = "scaling"
    archived["source"] = "scale"
    archived.setdefault("trigger", TRIGGER_SCALE)
    events_path = append_jsonl(records_dir / "events.jsonl", archived)

    return {
        "experimentId": experiment_id,
        "service": service,
        "from": payload.get("from"),
        "to": payload.get("to"),
        "ready": payload.get("ready"),
        "pods": payload.get("pods"),
        "trigger": dict(trigger),
        "events": str(events_path),
        "recordsDir": str(records_dir),
    }


def analyze(
    records_dir: Path,
    *,
    service: str | None = None,
    trigger_at: datetime | None = None,
) -> Mapping[str, object]:
    """读 records，按窗口与触发时刻对齐，输出归因结果。

    ``trigger_at`` 为空时从 events 记录里取伸缩触发的时刻。``cli scale`` 写
    ``at``，``observe`` 归一的伸缩触发写 ``ts``，两者都要认；同一服务既有手动
    触发又有观测记录时，优先取手动触发（它是真正的操作时刻，不是观测到变化的
    时刻）。只比较触发前后的窗口，不推断单条请求；缺窗口或无效窗口如实标记，
    不补零。
    """
    root = Path(records_dir)
    events = [row for row in iter_jsonl(root / "events.jsonl") if row.get("record") == "events"]
    load_rows = [row for row in iter_jsonl(root / "load.jsonl") if row.get("record") == "load"]
    if not load_rows:
        raise ValueError(f"No load records in {root}")

    trigger = _pick_trigger(events, service=service)
    moment = trigger_at or _trigger_moment(trigger)
    windows = [_window(row) for row in load_rows]
    if moment is None:
        return {
            "recordsDir": str(root),
            "trigger": trigger,
            "triggerAt": None,
            "before": None,
            "after": None,
            "note": "no trigger time available; windows not attributed",
            "windows": windows,
        }

    before = [item for item in windows if item["end"] and _parse_ts(item["end"]) <= moment]
    after = [item for item in windows if item["start"] and _parse_ts(item["start"]) >= moment]
    lifecycle = [
        {"ts": row.get("ts"), "reason": row.get("reason"),
         "pod": row.get("pod"), "podUid": row.get("podUid"), "service": row.get("service")}
        for row in events
        if row.get("category") == "podLifecycle"
    ]
    return {
        "recordsDir": str(root),
        "trigger": trigger,
        "triggerAt": moment.isoformat(),
        "before": _aggregate(before),
        "after": _aggregate(after),
        "lifecycle": lifecycle,
        "lifecycleCount": len(lifecycle),
        "windows": windows,
        "attribution": "window-level only; no per-request inference",
    }


def _pick_trigger(
    events: list[Mapping[str, object]],
    *,
    service: str | None = None,
) -> Mapping[str, object] | None:
    """挑一条伸缩触发事件作为触发时刻来源。

    优先手动触发（``source=scale``，字段是 ``at``）：它是真正的操作时刻；
    没有手动触发时退回观测到的伸缩记录（字段是 ``ts``）。指定 ``service``
    时只在该服务的记录里挑，避免误用另一个服务的触发。
    """
    candidates = [row for row in events if row.get("category") == "scaling"]
    if service:
        scoped = [row for row in candidates if row.get("service") == service]
        if scoped:
            candidates = scoped
    manual = [row for row in candidates if row.get("source") == "scale"]
    if manual:
        return manual[0]
    return candidates[0] if candidates else None


def _trigger_moment(trigger: Mapping[str, object] | None) -> datetime | None:
    """读触发时刻：``cli scale`` 写 ``at``，观测记录写 ``ts``。"""
    if not trigger:
        return None
    for key in ("at", "ts"):
        moment = _parse_ts(trigger.get(key))
        if moment is not None:
            return moment
    return None


def _window(row: Mapping[str, object]) -> dict[str, object]:
    """压一条 load 记录成窗口摘要；无效窗口保留原因。"""
    window = row.get("window") or {}
    results = row.get("results") or {}
    return {
        "windowIndex": row.get("windowIndex"),
        "phase": row.get("phase"),
        "start": window.get("start"),
        "end": window.get("end"),
        "valid": bool(window.get("valid")),
        "reason": window.get("reason"),
        "issued": row.get("issued"),
        "completed": row.get("completed"),
        "success": results.get("success"),
        "http4xx": results.get("http4xx"),
        "http5xx": results.get("http5xx"),
        "timeout": results.get("timeout"),
        "connectError": results.get("connectError"),
    }


def _aggregate(windows: list[Mapping[str, object]]) -> dict[str, object] | None:
    """聚合触发前/后的有效窗口；没有任何有效窗口时返回 None 而不是零值。"""
    valid = [item for item in windows if item["valid"]]
    if not valid:
        return None
    issued = sum(int(item["issued"] or 0) for item in valid)
    completed = sum(int(item["completed"] or 0) for item in valid)
    failures = sum(int(item["http5xx"] or 0) + int(item["timeout"] or 0)
                   + int(item["connectError"] or 0) for item in valid)
    return {
        "windows": len(valid),
        "invalidWindows": len(windows) - len(valid),
        "issued": issued,
        "completed": completed,
        "failures": failures,
        "errorRate": round(failures / issued, 6) if issued else None,
        "completionRate": round(completed / issued, 6) if issued else None,
    }


def _parse_ts(value: object) -> datetime | None:
    """解析 ISO 8601 时间戳；``Z`` 后缀按 UTC 处理。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def archive_trigger(source_evidence: Path, records_dir: Path) -> Path:
    """把 scale 证据目录里的 ``scale-trigger.json`` 原样并入 records。

    供「已有证据、事后归档」的场景使用；只搬运，不改字段。
    """
    source = Path(source_evidence) / "scale-trigger.json"
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ContinuityError(f"Missing scale trigger evidence: {source}") from error
    except json.JSONDecodeError as error:
        raise ContinuityError(f"Corrupt scale trigger evidence: {source}: {error}") from error
    if not isinstance(payload, dict):
        raise ContinuityError(f"Scale trigger must be a JSON object: {source}")
    record = dict(payload)
    record["record"] = "events"
    record["category"] = "scaling"
    record["source"] = "scale"
    record.setdefault("trigger", TRIGGER_SCALE)
    return append_jsonl(Path(records_dir) / "events.jsonl", record)
