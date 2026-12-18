"""串行协调控制周期，管理决策历史、写入保护和决策记录。"""
from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from threading import Event
from typing import NotRequired, TypedDict

from .core import POLICY_VERSION, Policy, decide
from .ports import DecisionRecorder, MetricsReader, ReplicaExecutor, ResourceReader, ServiceMetrics


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class CycleSummary(TypedDict):
    ts: str
    cycle: int
    policyVersion: str
    ok: bool
    durationSeconds: float
    stage: NotRequired[str]
    error: NotRequired[str]
    changes: NotRequired[dict[str, int]]
    execution: NotRequired[dict[str, object]]
    services: NotRequired[dict[str, dict[str, object]]]
    budget: NotRequired[Mapping[str, object]]
    failedServices: NotRequired[list[str]]
    skippedServices: NotRequired[list[str]]


class CapacityController:
    def __init__(
        self,
        *,
        metrics: MetricsReader,
        resources: ResourceReader,
        executor: ReplicaExecutor,
        recorder: DecisionRecorder,
        policy: Policy,
        interval_seconds: float,
        dry_run: bool,
        on_cycle: Callable[[Mapping[str, object]], None] | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.metrics = metrics
        self.resources = resources
        self.executor = executor
        self.recorder = recorder
        self.policy = policy
        self.interval_seconds = interval_seconds
        self.dry_run = dry_run
        self.on_cycle = on_cycle
        self.clock = clock
        self.cycle = 0
        self.history: Mapping[str, object] = {}
        self._writing = threading.Lock()

    def _emit(self, record: Mapping[str, object]) -> None:
        try:
            self.recorder.append(record)
        except Exception:  # 日志管道异常不能中断控制循环。
            pass

    def _notify(self, summary: Mapping[str, object]) -> None:
        if self.on_cycle:
            self.on_cycle(copy.deepcopy(summary))

    def _failed_cycle(self, ts: str, started: float, stage: str, error: Exception) -> CycleSummary:
        summary: CycleSummary = {
            "ts": ts, "cycle": self.cycle, "policyVersion": POLICY_VERSION, "ok": False,
            "stage": stage, "error": str(error), "durationSeconds": round(time.monotonic() - started, 3),
        }
        for name in self.policy.names:
            self._emit({"ts": ts, "cycle": self.cycle, "policyVersion": POLICY_VERSION,
                        "service": name, "kind": "cycle-error", "stage": stage,
                        "error": str(error), "action": "none"})
        self._notify(summary)
        return summary

    def _apply(self, changes: Mapping[str, int], stop_event: Event | None) -> dict[str, object]:
        if not changes:
            return {}
        if stop_event is not None and stop_event.is_set():
            return {name: {"status": "skipped", "reason": "stopping"} for name in changes}
        if self.dry_run:
            return {name: {"status": "dry-run", "replicas": value} for name, value in changes.items()}
        # 在途请求完成后，执行器在发下一条 PATCH 前再次检查停止信号。
        with self._writing:
            try:
                should_stop = stop_event.is_set if stop_event is not None else None
                execution = dict(self.executor.apply(changes, should_stop=should_stop))
            except Exception as error:
                return {name: {"status": "failed", "error": str(error)} for name in changes}
        for name in changes:
            execution.setdefault(name, {"status": "failed", "error": "executor returned no result"})
        return execution

    def reconcile(self, *, now: datetime, stop_event: Event | None = None) -> CycleSummary:
        """资源读取失败时放弃本轮。指标失败则交给策略执行缺样保护。"""
        self.cycle += 1
        started = time.monotonic()
        ts = now.isoformat()
        try:
            observation = self.resources.read()
        except Exception as error:
            return self._failed_cycle(ts, started, "observe-resources", error)

        metrics: Mapping[str, ServiceMetrics]
        try:
            metrics = self.metrics.read(observation.targets, at=now)
        except Exception as error:
            reason = f"metrics read failed: {error}"
            metrics = {name: {"qps": {"valid": False, "reason": reason},
                              "cpu": {"valid": False, "reason": reason}} for name in self.policy.names}

        try:
            result = decide(metrics=metrics, resources=observation.resources, parameters=self.policy,
                            history=self.history, now=now)
        except Exception as error:
            return self._failed_cycle(ts, started, "decide", error)
        self.history = result["history"]
        execution = self._apply(result["changes"], stop_event)
        failed = sorted(name for name, outcome in execution.items()
                        if isinstance(outcome, Mapping) and outcome.get("status") == "failed")
        skipped = sorted(name for name, outcome in execution.items()
                         if isinstance(outcome, Mapping) and outcome.get("status") == "skipped")

        for name in self.policy.names:
            self._emit({"ts": ts, "cycle": self.cycle, "policyVersion": POLICY_VERSION,
                        "kind": "decision", "budgetConflict": result["budget"]["conflict"],
                        **result["services"][name], "execution": execution.get(name, {"status": "no-change"})})

        # 部分失败或停止中跳过的批次均不能刷新 lastSuccessAt。
        summary: CycleSummary = {
            "ts": ts, "cycle": self.cycle, "policyVersion": POLICY_VERSION, "ok": not (failed or skipped),
            "changes": result["changes"], "execution": execution, "budget": result["budget"],
            "services": result["services"], "durationSeconds": round(time.monotonic() - started, 3),
        }
        if failed:
            summary["stage"] = "execute"
            summary["failedServices"] = failed
            summary["error"] = f"replica write failed for {', '.join(failed)}"
        elif skipped:
            summary["stage"] = "stopping"
            summary["skippedServices"] = skipped
        self._notify(summary)
        return summary

    def run(self, *, stop_event: Event) -> None:
        """串行循环：每个周期结束后等待剩余间隔；stop_event 置位后立即退出，不再写副本。"""
        while not stop_event.is_set():
            started = time.monotonic()
            try:
                self.reconcile(now=self.clock(), stop_event=stop_event)
            except Exception as error:  # defensive: the loop itself must survive
                self._notify({"ts": self.clock().isoformat(), "cycle": self.cycle, "ok": False,
                              "stage": "loop", "error": str(error)})
            elapsed = time.monotonic() - started
            stop_event.wait(max(0.0, self.interval_seconds - elapsed))

    def wait_for_inflight_write(self, timeout: float | None = None) -> bool:
        """SIGTERM 收尾：等待在途副本写入结束 / wait until an in-flight write has finished."""
        acquired = self._writing.acquire(timeout=-1 if timeout is None else timeout)
        if acquired:
            self._writing.release()
        return acquired
