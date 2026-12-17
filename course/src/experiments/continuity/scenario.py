"""T04 独立形态 C1/C2 场景：持续购物负载下的一次扩容接流与一次缩容退出。

固定 fixed 模式（无 HPA、无控制器），只用 ``cli`` 命令触发与采集：

1. ``cli status`` 核对 fixed、无控制器与固定起始副本
2. 启动 ``cli observe``（与压测共用同一 recordsDir）
3. 等第一个含两个目标服务、Pod UID 与预算的基线窗口
4. 启动 ``cli load run`` 持续负载，记录发压时刻
5. 发压后 ``up_at`` 秒：``cli scale`` 升到 ``up_replicas``（C1 扩容接流）
6. 发压后 ``down_at`` 秒：``cli scale`` 回到 ``base_replicas``（C2 缩容退出）
7. 等负载结束、回收 observe；两次 ``scale`` 的触发消息原样并入 ``events.jsonl``

调度用单调时钟相对发压时刻计；触发时刻以 ``cli scale`` 自己的 ``at`` 为准，
分析只按记录中的 UTC 时间与窗口归因。
"""
from __future__ import annotations

import time
from collections.abc import Mapping
from concurrent.futures import Future
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

from experiments import batch

from . import ContinuityError, fixed_snapshot, run_isolated

#: 等第一轮基线采样的上限（秒）：采样分辨率 15s + 余量。
BASELINE_TIMEOUT_SECONDS = 30.0


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def run_scenario(
    *,
    experiment_id: str,
    service: str,
    base_replicas: int,
    up_replicas: int,
    plan: str,
    records_dir: Path,
    up_at: float = 35.0,
    down_at: float = 75.0,
    cwd: Path | None = None,
    timeout: float = 900.0,
    stop_event: Event | None = None,
) -> Mapping[str, object]:
    """执行一次 C1/C2 场景并返回时间线、触发与采集摘要（见模块文档）。"""
    if base_replicas < 1 or up_replicas <= base_replicas:
        raise ContinuityError("require 1 <= base_replicas < up_replicas")
    if not 0 < up_at < down_at:
        raise ContinuityError("require 0 < up_at < down_at")
    stop = stop_event or Event()
    records = Path(records_dir).resolve()
    if records.exists() and (not records.is_dir() or any(records.iterdir())):
        raise ContinuityError(f"refusing to reuse non-empty records dir: {records}")
    records.mkdir(parents=True, exist_ok=True)

    _check_start_state(service=service, base_replicas=base_replicas,
                       cwd=cwd, timeout=timeout, stop=stop)

    triggers = {}
    timing = {"upAtSeconds": up_at, "downAtSeconds": down_at}

    def trigger_pair(pending: Future) -> None:
        started = time.monotonic()
        timing["loadStartedAt"] = _utc_now()
        for name, offset, replicas in (("c1", up_at, up_replicas), ("c2", down_at, base_replicas)):
            _wait_until(started + offset, pending, stop, name)
            scaled = run_isolated(experiment_id=experiment_id, service=service,
                                  target_replicas=replicas, output_dir=records,
                                  stop_event=stop, cwd=cwd, timeout=timeout)
            triggers[name] = _trigger_summary(scaled)

    outcome = batch.capture(plan, records, [], cwd=cwd, timeout=timeout, stop_event=stop,
                            warmup=BASELINE_TIMEOUT_SECONDS, during_load=trigger_pair,
                            transition_service=service)
    if not outcome["ok"]:
        error = outcome["error"]
        raise ContinuityError(f"{error.get('code', 'capture_failed')}: {error.get('message', error)}")
    summary = outcome["load"]
    return {
        "experimentId": experiment_id,
        "service": service,
        "plan": plan,
        "recordsDir": str(records),
        "baseReplicas": base_replicas,
        "upReplicas": up_replicas,
        "timing": timing,
        **triggers,
        "load": {
            "windowsPlanned": summary.get("windowsPlanned"),
            "windowsWritten": summary.get("windowsWritten"),
            "stoppedEarly": summary.get("stoppedEarly"),
            "verification": summary.get("verification"),
        },
        "observe": outcome["observe"],
        "coverage": outcome["coverage"],
        "steps": [{"step": "baseline", "targets": outcome["targets"]},
                  *({"step": name, **step} for name, step in triggers.items())],
    }


def _check_start_state(
    *, service: str, base_replicas: int,
    cwd: Path | None, timeout: float, stop: Event,
) -> None:
    """核对 fixed 模式、无控制器在跑、目标服务起始副本为固定值。"""
    snapshot = fixed_snapshot(cwd=cwd, timeout=timeout, stop_event=stop)
    entry = (snapshot.get("replicas") or {}).get(service) or {}
    if any(entry.get(key) != base_replicas for key in ("desired", "actual", "ready")):
        raise ContinuityError(
            f"starting replicas for {service} must be {base_replicas}, got {entry}")


def _wait_until(target: float, pending: Future, stop: Event, label: str) -> None:
    """负载线程同步监视 observe。若提前结束，保留实际失败原因并停止触发。"""
    while True:
        if stop.is_set():
            raise ContinuityError(f"cancelled before {label}")
        if pending.done():
            load = pending.result()
            if not load.get("ok"):
                raise ContinuityError(f"load failed: {load.get('error')}")
            raise ContinuityError(f"load finished before {label}")
        remaining = target - time.monotonic()
        if remaining <= 0:
            return
        stop.wait(min(0.25, remaining))


def _trigger_summary(result: Mapping[str, object]) -> dict[str, object]:
    trigger = result.get("trigger") or {}
    return {
        "triggerAt": trigger.get("at"),
        "from": result.get("from"),
        "to": result.get("to"),
        "ready": result.get("ready"),
        "pods": result.get("pods"),
    }
