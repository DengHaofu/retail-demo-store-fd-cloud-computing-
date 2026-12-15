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

import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

from experiments import batch, observation

from . import ContinuityError, REQUIRED_MODE, run_isolated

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
    records = Path(records_dir)
    if records.exists() and any(records.iterdir()):
        raise ContinuityError(f"refusing to reuse non-empty records dir: {records}")
    records.mkdir(parents=True, exist_ok=True)

    _check_start_state(service=service, base_replicas=base_replicas,
                       cwd=cwd, timeout=timeout, stop=stop)

    diagnostics = tempfile.TemporaryFile()
    observer = subprocess.Popen(
        [sys.executable, "-B", "-m", "cli", "observe", "--records-dir", str(records)],
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.DEVNULL,
        stderr=diagnostics,
    )
    steps: list[dict[str, object]] = []
    targets: set[str] = set()
    load_result: dict[str, object] = {}
    worker: threading.Thread | None = None
    c1: Mapping[str, object] = {}
    c2: Mapping[str, object] = {}
    load_started_at = ""
    try:
        targets = _wait_for_baseline(records, observer, stop)
        steps.append({"step": "baseline", "targets": sorted(targets)})

        t0 = time.monotonic()
        load_started_at = _utc_now()

        def run_load() -> None:
            load_result["value"] = batch.invoke_cli(
                ("load", "run", "--plan", plan, "--records-dir", str(records)),
                timeout=timeout, cwd=cwd, stop_event=stop, observer=observer)

        worker = threading.Thread(target=run_load, name="continuity-load", daemon=True)
        worker.start()

        _wait_until(t0 + up_at, worker, observer, stop, "C1")
        c1 = run_isolated(experiment_id=experiment_id, service=service,
                          target_replicas=up_replicas, output_dir=records,
                          stop_event=stop, cwd=cwd, timeout=timeout)
        steps.append(_trigger_step("c1", c1))

        _wait_until(t0 + down_at, worker, observer, stop, "C2")
        c2 = run_isolated(experiment_id=experiment_id, service=service,
                          target_replicas=base_replicas, output_dir=records,
                          stop_event=stop, cwd=cwd, timeout=timeout)
        steps.append(_trigger_step("c2", c2))

        worker.join()
    except BaseException:
        stop.set()
        if worker is not None:
            worker.join(timeout=30)
        raise
    finally:
        stopped = batch.stop_observe(observer)
        diagnostics.close()

    load = load_result.get("value") or {}
    if not load.get("ok"):
        raise ContinuityError(f"load failed: {load.get('error')}")
    summary = (load.get("stdout") or {}).get("summary") or {}
    coverage = _coverage(records, targets, summary)
    return {
        "experimentId": experiment_id,
        "service": service,
        "plan": plan,
        "recordsDir": str(records),
        "baseReplicas": base_replicas,
        "upReplicas": up_replicas,
        "timing": {"loadStartedAt": load_started_at, "upAtSeconds": up_at,
                   "downAtSeconds": down_at},
        "c1": _trigger_summary(c1),
        "c2": _trigger_summary(c2),
        "load": {
            "windowsPlanned": summary.get("windowsPlanned"),
            "windowsWritten": summary.get("windowsWritten"),
            "stoppedEarly": summary.get("stoppedEarly"),
            "verification": summary.get("verification"),
        },
        "observe": stopped,
        "coverage": coverage,
        "steps": steps,
    }


def _check_start_state(
    *, service: str, base_replicas: int,
    cwd: Path | None, timeout: float, stop: Event,
) -> None:
    """核对 fixed 模式、无控制器在跑、目标服务起始副本为固定值。"""
    status = batch.invoke_cli(("status",), timeout=timeout, cwd=cwd, stop_event=stop)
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
    entry = (snapshot.get("replicas") or {}).get(service) or {}
    current = entry.get("desired")
    if current != base_replicas:
        raise ContinuityError(
            f"starting replicas for {service} must be {base_replicas}, got {current}")


def _wait_for_baseline(records: Path, observer: subprocess.Popen, stop: Event) -> set[str]:
    """等第一轮包含两个目标服务、Pod UID 与预算的采样；期间观测退出即失败。"""
    deadline = time.monotonic() + BASELINE_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if stop.is_set():
            raise ContinuityError("cancelled before baseline")
        code = observer.poll()
        if code is not None:
            raise ContinuityError(f"observe exited before baseline (exit {code})")
        try:
            targets = observation.baseline(observation.samples(records))
        except ValueError:
            targets = set()
        if targets:
            return targets
        stop.wait(0.2)
    raise ContinuityError("observe baseline not ready in time")


def _wait_until(
    target: float,
    worker: threading.Thread,
    observer: subprocess.Popen,
    stop: Event,
    label: str,
) -> None:
    """等到发压后的目标时刻；期间观测或负载提前退出都算失败。"""
    while True:
        if stop.is_set():
            raise ContinuityError(f"cancelled before {label}")
        if observer.poll() is not None:
            raise ContinuityError(f"observe exited before {label} (exit {observer.returncode})")
        if not worker.is_alive():
            raise ContinuityError(f"load finished before {label}")
        remaining = target - time.monotonic()
        if remaining <= 0:
            return
        stop.wait(min(0.25, remaining))


def _trigger_step(name: str, result: Mapping[str, object]) -> dict[str, object]:
    trigger = result.get("trigger") or {}
    return {
        "step": name,
        "triggerAt": trigger.get("at"),
        "from": result.get("from"),
        "to": result.get("to"),
        "ready": result.get("ready"),
        "pods": result.get("pods"),
    }


def _trigger_summary(result: Mapping[str, object]) -> dict[str, object]:
    trigger = result.get("trigger") or {}
    return {
        "triggerAt": trigger.get("at"),
        "from": result.get("from"),
        "to": result.get("to"),
        "ready": result.get("ready"),
        "pods": result.get("pods"),
    }


def _coverage(
    records: Path,
    targets: set[str],
    summary: Mapping[str, object],
) -> str | None:
    """采集后核对：负载窗口是否被有效观测覆盖；返回 None 表示通过。"""
    written = summary.get("windowsWritten")
    if not isinstance(written, int) or written <= 0:
        return None
    try:
        windows = observation.load_windows(records, written)
        return observation.check_coverage(observation.samples(records), targets, windows)
    except (OSError, ValueError) as error:
        return str(error)
