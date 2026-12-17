"""单个串行协调循环；禁止控制周期重叠。

One serial reconcile loop: observe -> decide -> act -> record, then wait.
Cycles never overlap (one thread, the next cycle starts only after the previous
one returned). Once the stop event is set, no replica write is issued again.
"""
from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from threading import Event

from ..core import POLICY_VERSION, decide, parse_policy
from ..ports import DecisionRecorder, MetricsReader, ReplicaExecutor, ResourceReader


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class CapacityController:
    def __init__(
        self,
        *,
        metrics: MetricsReader,
        resources: ResourceReader,
        executor: ReplicaExecutor,
        recorder: DecisionRecorder,
        config: Mapping[str, object],
        on_cycle: Callable[[Mapping[str, object]], None] | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.metrics = metrics
        self.resources = resources
        self.executor = executor
        self.recorder = recorder
        self.config = config
        self.on_cycle = on_cycle
        self.clock = clock
        self.cycle = 0
        self.history: Mapping[str, object] = {}
        self._writing = threading.Lock()  # held while a replica write is in flight

    # ------------------------------------------------------------------ helpers

    @property
    def policy(self):
        return parse_policy(self.config["policy"])  # type: ignore[arg-type]

    @property
    def dry_run(self) -> bool:
        return bool(self.config.get("dryRun", False))

    def _emit(self, record: Mapping[str, object]) -> None:
        try:
            self.recorder.append(record)
        except Exception:  # a broken log pipe must not crash the control loop
            pass

    def _notify(self, summary: Mapping[str, object]) -> None:
        if self.on_cycle:
            self.on_cycle(copy.deepcopy(summary))

    # ------------------------------------------------------------------ one cycle

    def reconcile(self, *, now: datetime, stop_event: Event | None = None) -> Mapping[str, object]:
        """观察、决策、执行、记录；确认资源释放后再扩容（由 core 的“当前可用”模拟保证）。"""
        self.cycle += 1
        started = time.monotonic()
        policy = self.policy
        ts = now.isoformat()
        base = {"ts": ts, "cycle": self.cycle, "policyVersion": POLICY_VERSION}

        # Observe. Without a resource view we cannot reason about budget -> skip, write nothing.
        try:
            resources = self.resources.read()
        except Exception as error:
            summary = {**base, "ok": False, "stage": "observe-resources", "error": str(error),
                       "durationSeconds": round(time.monotonic() - started, 3)}
            for name in policy.names:
                self._emit({**base, "service": name, "kind": "cycle-error",
                            "stage": "observe-resources", "error": str(error), "action": "none"})
            self._notify(summary)
            return summary
        try:
            metrics = self.metrics.read(policy.names, at=now)
        except Exception as error:
            # Metrics failure is NOT zero traffic: decide() will hold, never scale down.
            reason = f"metrics read failed: {error}"
            metrics = {name: {"qps": {"valid": False, "reason": reason},
                              "cpu": {"valid": False, "reason": reason}} for name in policy.names}

        # Decide (pure).
        try:
            result = decide(metrics=metrics, resources=resources, parameters=policy,
                            history=self.history, now=now)
        except Exception as error:
            summary = {**base, "ok": False, "stage": "decide", "error": str(error),
                       "durationSeconds": round(time.monotonic() - started, 3)}
            for name in policy.names:
                self._emit({**base, "service": name, "kind": "cycle-error",
                            "stage": "decide", "error": str(error), "action": "none"})
            self._notify(summary)
            return summary
        self.history = result["history"]  # type: ignore[assignment]
        changes: Mapping[str, int] = result["changes"]  # type: ignore[assignment]

        # Act. Never write after stop was requested.
        execution: dict[str, object] = {}
        if changes:
            if stop_event is not None and stop_event.is_set():
                execution = {name: {"status": "skipped", "reason": "stopping"} for name in changes}
            elif self.dry_run:
                execution = {name: {"status": "dry-run", "replicas": value} for name, value in changes.items()}
            else:
                with self._writing:
                    try:
                        should_stop = stop_event.is_set if stop_event is not None else None
                        execution = dict(self.executor.apply(changes, should_stop=should_stop))
                    except Exception as error:
                        execution = {name: {"status": "failed", "error": str(error)} for name in changes}
                for name in changes:  # an executor that silently drops a target did not write it
                    execution.setdefault(name, {"status": "failed", "error": "executor returned no result"})
        failed = sorted(name for name, outcome in execution.items()
                        if isinstance(outcome, Mapping) and outcome.get("status") == "failed")
        skipped = sorted(name for name, outcome in execution.items()
                         if isinstance(outcome, Mapping) and outcome.get("status") == "skipped")

        # Record: one JSONL line per service (observe expects `ts` + `service`).
        services: Mapping[str, Mapping[str, object]] = result["services"]  # type: ignore[assignment]
        for name in policy.names:
            decision = dict(services[name])
            decision["execution"] = execution.get(name, {"status": "no-change"})
            self._emit({**base, "kind": "decision", "budgetConflict": result["budget"]["conflict"],  # type: ignore[index]
                        **decision})
        # A cycle whose replica write failed (partly or fully) is NOT a successful cycle:
        # it must not refresh lastSuccessAt or keep the controller ready.
        summary = {**base, "ok": not (failed or skipped), "changes": dict(changes), "execution": execution,
                   "budget": result["budget"], "services": services,
                   "durationSeconds": round(time.monotonic() - started, 3)}
        if failed:
            summary.update(stage="execute", failedServices=failed,
                           error=f"replica write failed for {', '.join(failed)}")
        elif skipped:
            summary.update(stage="stopping", skippedServices=skipped)
        self._notify(summary)
        return summary

    # ------------------------------------------------------------------ loop

    def run(self, *, stop_event: Event) -> None:
        """串行循环：每个周期结束后等待剩余间隔；stop_event 置位后立即退出，不再写副本。"""
        interval = float(self.config.get("intervalSeconds", 15))  # type: ignore[arg-type]
        while not stop_event.is_set():
            started = time.monotonic()
            try:
                self.reconcile(now=self.clock(), stop_event=stop_event)
            except Exception as error:  # defensive: the loop itself must survive
                self._notify({"ts": self.clock().isoformat(), "cycle": self.cycle, "ok": False,
                              "stage": "loop", "error": str(error)})
            elapsed = time.monotonic() - started
            stop_event.wait(max(0.0, interval - elapsed))

    def wait_for_inflight_write(self, timeout: float | None = None) -> bool:
        """SIGTERM 收尾：等待在途副本写入结束 / wait until an in-flight write has finished."""
        acquired = self._writing.acquire(timeout=-1 if timeout is None else timeout)
        if acquired:
            self._writing.release()
        return acquired
