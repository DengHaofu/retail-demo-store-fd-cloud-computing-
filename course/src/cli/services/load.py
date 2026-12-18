"""校验压测计划，按窗口发起购物请求并核对记录。调用方负责写入记录和处理停止信号。"""
from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TypedDict

from lib.config import load as load_config
from lib.kubernetes import KubernetesError
from lib.storage import iter_jsonl

from .runtime import DEFAULT_EXECUTOR, Session, utc_now
from .shared.resources import pod_ready

FLOW_KINDS = ("browse", "cart", "checkout")
RESULT_KINDS = ("success", "http4xx", "http5xx", "timeout", "connectError")


class PlanError(ValueError):
    """负载计划缺失或非法。"""


@dataclass(frozen=True)
class WindowResult:
    index: int
    record: dict
    raw: str


class LoadSummary(TypedDict):
    record: str
    plan: str
    mix: dict
    windowSeconds: float
    timeoutMs: int
    maxConcurrency: int
    phases: list[dict]
    startedAt: str
    finishedAt: str
    stoppedEarly: bool
    windowsPlanned: int
    windowsWritten: int
    location: dict
    verification: Mapping[str, object]


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _parse_plan(data: dict) -> dict:
    if not isinstance(data, dict):
        raise PlanError("plan must be a JSON object")
    phases = data.get("phases")
    if not isinstance(phases, list) or not phases:
        raise PlanError("plan.phases must be a non-empty list")
    parsed_phases = []
    for index, phase in enumerate(phases):
        if not isinstance(phase, dict):
            raise PlanError(f"phases[{index}] must be an object")
        name = phase.get("name")
        duration = phase.get("durationSeconds")
        if not name or not isinstance(name, str):
            raise PlanError(f"phases[{index}].name is required")
        if not _number(duration) or duration <= 0:
            raise PlanError(f"phases[{index}].durationSeconds must be positive")
        if "rps" in phase:
            start = end = _rate(phase["rps"], f"phases[{index}].rps")
        elif "fromRps" in phase and "toRps" in phase:
            start = _rate(phase["fromRps"], f"phases[{index}].fromRps")
            end = _rate(phase["toRps"], f"phases[{index}].toRps")
        else:
            raise PlanError(f"phases[{index}] needs rps or fromRps+toRps")
        parsed_phases.append({"name": name, "durationSeconds": float(duration),
                              "fromRps": start, "toRps": end})
    mix = data.get("mix", {"browse": 70, "cart": 20, "checkout": 10})
    if not isinstance(mix, dict) or any(k not in mix or not _number(mix[k]) or mix[k] < 0
                                        for k in FLOW_KINDS):
        raise PlanError(f"plan.mix must cover {FLOW_KINDS} with non-negative weights")
    if not any(mix[k] > 0 for k in FLOW_KINDS):
        raise PlanError("plan.mix must not be all zero")
    window = data.get("windowSeconds", 15)
    if not _number(window) or window <= 0:
        raise PlanError("plan.windowSeconds must be positive")
    drain = data.get("drainSeconds", 10)
    timeout = data.get("timeoutMs", 8000)
    concurrency = data.get("maxConcurrency", 64)
    if not _number(drain) or drain < 0:
        raise PlanError("plan.drainSeconds must be non-negative")
    for name, value in (("timeoutMs", timeout), ("maxConcurrency", concurrency)):
        if not _number(value) or value <= 0 or int(value) != value:
            raise PlanError(f"plan.{name} must be a positive integer")
    return {
        "name": str(data.get("name", "load")),
        "windowSeconds": float(window),
        "drainSeconds": float(drain),
        "timeoutMs": int(timeout),
        "maxConcurrency": int(concurrency),
        "mix": {k: float(mix[k]) for k in FLOW_KINDS},
        "phases": parsed_phases,
    }


def _rate(value: object, where: str) -> float:
    if not _number(value) or value < 0:
        raise PlanError(f"{where} must be a non-negative number")
    return float(value)


def _windows(plan: dict) -> list[dict]:
    """按阶段划分压测窗口，根据每个窗口的起止速率和时长计算目标请求量。"""
    result = []
    width = plan["windowSeconds"]
    offset = 0.0
    for phase in plan["phases"]:
        span = phase["durationSeconds"]
        cursor = 0.0
        while cursor < span - 1e-9:
            length = min(width, span - cursor)
            rate_start = phase["fromRps"] + (phase["toRps"] - phase["fromRps"]) * (cursor / span)
            rate_end = phase["fromRps"] + (phase["toRps"] - phase["fromRps"]) * ((cursor + length) / span)
            result.append({
                "phase": phase["name"],
                "offsetSeconds": offset,
                "seconds": length,
                "fromRps": rate_start,
                "toRps": rate_end,
                "targetArrivals": (rate_start + rate_end) / 2 * length,
            })
            cursor += length
            offset += length
    return result


def _rates_per_second(window: dict) -> list[int]:
    """将窗口目标请求量取整后按秒均分，再根据速率变化方向分配余数。"""
    whole = int(round(window["targetArrivals"]))
    seconds = max(1, int(round(window["seconds"])))
    if whole <= 0:
        return [0] * seconds
    base, remainder = divmod(whole, seconds)
    rates = [base] * seconds
    ascending = window["toRps"] > window["fromRps"]
    descending = window["toRps"] < window["fromRps"]
    if ascending or descending:
        # 沿用原有分配顺序，升速时从窗口开头分配余数，降速时从末尾分配。
        order = range(seconds) if ascending else reversed(range(seconds))
        for index in list(order)[:remainder]:
            rates[index] += 1
    else:
        # 速率恒定时将余数均匀分散到整个窗口，避免请求集中在前几秒。
        step = seconds / remainder if remainder else 0
        for k in range(remainder):
            rates[min(seconds - 1, int((k + 0.5) * step))] += 1
    return rates


def _executor_target(session: Session, executor: str) -> str:
    """若指定 Deployment，按名称排序后选择第一个就绪且未进入终止流程的 Pod。若指定 Pod，则直接使用。"""
    if executor.startswith("pod/"):
        return executor
    if executor.startswith("deployment/"):
        name = executor.split("/", 1)[1]
        pods = [pod for pod in session.cluster.workload_pods("deployment", name,
                                                             namespace=session.namespace)
                if not pod["metadata"].get("deletionTimestamp")
                and pod_ready(pod)]
        if not pods:
            raise RuntimeError(f"执行器 {executor} 没有就绪 Pod；先确认商城已 deploy")
        return "pod/" + sorted(p["metadata"]["name"] for p in pods)[0]
    raise PlanError(f"unsupported executor: {executor}")


def _verify_records(*, records_dir: Path, executed: int) -> Mapping[str, object]:
    """按已执行的窗口数核对 load.jsonl 中的窗口序号和请求计数，汇总不一致的记录。"""
    records_dir = Path(records_dir)
    rows = [row for row in iter_jsonl(records_dir / "load.jsonl")
            if row.get("record") == "load"]
    problems: list[str] = []
    valid_windows = 0
    totals = {key: 0 for key in RESULT_KINDS}
    totals.update({"issued": 0, "completed": 0, "unissued": 0, "ordersCreated": 0})
    phases: dict[str, int] = {}
    # 仅按文件行数检查序号会漏掉末尾丢失的窗口，因此必须对照实际执行的窗口数。
    seen: set[int] = set()
    for position, row in enumerate(rows):
        index = row.get("windowIndex")
        if type(index) is not int or not 0 <= index < executed:
            problems.append(f"row {position}: invalid window index {index!r} for {executed} executed windows")
        elif index in seen:
            problems.append(f"window {index}: duplicate")
        else:
            seen.add(index)
            if position != index:
                problems.append(f"window {index}: out of order at row {position}")
        window = row.get("window") or {}
        if not window.get("valid"):
            problems.append(f"window {index}: invalid ({window.get('reason')})")
            continue
        valid_windows += 1
        results = row.get("results") or {}
        issued = int(row.get("issued", 0))
        completed = int(row.get("completed", 0))
        classified = sum(int(results.get(key, 0)) for key in RESULT_KINDS)
        responded = sum(int(results.get(key, 0))
                        for key in ("success", "http4xx", "http5xx"))
        if issued != classified:
            problems.append(f"window {index}: issued={issued} != classified={classified}")
        if completed != responded:
            problems.append(
                f"window {index}: completed={completed} != responded={responded}")
        expected_unissued = max(0, round(float(row.get("targetArrivals", 0))) - issued)
        if abs(int(row.get("unissued", 0)) - expected_unissued) > 1:
            problems.append(
                f"window {index}: unissued={row.get('unissued')} != {expected_unissued} (±1)")
        for key in RESULT_KINDS:
            totals[key] += int(results.get(key, 0))
        totals["issued"] += issued
        totals["completed"] += completed
        totals["unissued"] += int(row.get("unissued", 0))
        totals["ordersCreated"] += int(row.get("ordersCreated", 0))
        phase = str(row.get("phase", ""))
        phases[phase] = phases.get(phase, 0) + 1
    for index in range(executed):
        if index not in seen:
            problems.append(f"window {index}: missing")
    return {
        "consistent": not problems,
        "problems": problems,
        "windows": len(rows),
        "validWindows": valid_windows,
        "totals": totals,
        "phaseWindows": phases,
        "note": "核对只基于压测端记录；订单的集群侧核对由 T05 关联 PostgreSQL 计数完成。",
    }


def _decode_result(text: str, seconds: float) -> dict:
    """解析执行器输出的最后一行，核对请求分类与发出数、完成数是否一致。"""
    result = json.loads(text.strip().splitlines()[-1])
    target = result["targetArrivals"]
    if not _number(target) or target < 0:
        raise ValueError("invalid executor targetArrivals")
    results = {key: int(result["results"][key]) for key in RESULT_KINDS}
    issued, completed = int(result["issued"]), int(result["completed"])
    responded = sum(results[key] for key in ("success", "http4xx", "http5xx"))
    if completed != responded or issued != sum(results.values()):
        raise ValueError("inconsistent executor counters")
    return {
        "targetArrivals": target,
        "issued": issued, "issuedRate": round(issued / seconds, 3),
        "completed": completed, "unissued": int(result["unissued"]),
        "results": results, "latencyMs": result["latencyMs"],
        "ordersCreated": int(result["ordersCreated"]),
    }


class LoadRun:
    """一次压测始终使用同一个执行器 Pod。调用方应在执行下一窗口前保存当前结果。"""

    def __init__(self, session: Session, plan: dict, windows: list[dict], executor: str,
                 script: str, now: Callable[[], datetime]) -> None:
        self._session = session
        self._plan = plan
        self._windows = windows
        self._script = script
        self._now = now
        self._started = now()
        self._index = 0
        self._seen_phases: set[str] = set()
        self.executor = executor
        self.windows_planned = len(windows)

    def run_next(self) -> WindowResult | None:
        """执行一个压测窗口。失败时返回原始输出或错误信息，并标记窗口无效。计划执行完毕后返回 None。"""
        index = self._index
        if index == self.windows_planned:
            return None
        session = self._session
        parsed = self._plan
        window = self._windows[index]
        phase = window["phase"]
        self._index += 1
        params = {
            "windowSeconds": window["seconds"],
            "drainSeconds": parsed["drainSeconds"],
            "ratesPerSecond": _rates_per_second(window),
            "timeoutMs": parsed["timeoutMs"],
            "maxConcurrency": parsed["maxConcurrency"],
            "mix": parsed["mix"],
            "endpoints": {"catalog": "http://catalog:80", "carts": "http://carts:80",
                          "ui": "http://ui:80"},
        }
        script = "const PARAMS = " + json.dumps(params, separators=(",", ":")) + ";\n" + self._script
        start = self._now()
        timing = {"start": start.isoformat(), "end": None, "seconds": window["seconds"],
                  "valid": False, "reason": None}
        record = {
            "record": "load", "windowIndex": index, "phase": phase,
            "phaseStart": phase not in self._seen_phases, "window": timing,
            "targetArrivals": window["targetArrivals"],
            "fromRps": round(window["fromRps"], 3), "toRps": round(window["toRps"], 3),
            "location": {"executor": self.executor, "namespace": session.namespace},
        }
        self._seen_phases.add(phase)
        timeout = window["seconds"] + parsed["drainSeconds"] + 45
        try:
            text = session.cluster.exec(session.namespace, self.executor, ["node"],
                                        stdin=script, timeout=timeout)
        except Exception as error:
            timing.update(end=self._now().isoformat(), reason=f"executor failed: {error}")
            raw = ""
            if isinstance(error, KubernetesError):
                raw = "\n".join(part for part in (error.stdout, error.stderr) if part)
            return WindowResult(index, record, raw or str(error))

        end = self._now()
        seconds = round((end - start).total_seconds(), 3)
        timing.update(end=end.isoformat(), seconds=seconds)
        try:
            record.update(_decode_result(text, seconds))
            timing["valid"] = True
        except (ValueError, TypeError, IndexError, KeyError, OverflowError, ZeroDivisionError) as error:
            timing["reason"] = f"bad executor output: {error}"
        return WindowResult(index, record, text)

    def summarize(self, records_dir: Path) -> LoadSummary:
        """对照已执行的窗口数汇总负载记录，区分提前停止和记录缺失。

        记录数以文件中的负载记录为准。无效窗口保留失败原因，JSONL 格式错误时抛出 ValueError。
        """
        parsed = self._plan
        verification = _verify_records(records_dir=records_dir, executed=self._index)
        return {
            "record": "loadSummary", "plan": parsed["name"],
            "mix": parsed["mix"], "windowSeconds": parsed["windowSeconds"],
            "timeoutMs": parsed["timeoutMs"], "maxConcurrency": parsed["maxConcurrency"],
            "phases": parsed["phases"],
            "startedAt": self._started.isoformat(), "finishedAt": self._now().isoformat(),
            "stoppedEarly": self._index < self.windows_planned,
            "windowsPlanned": self.windows_planned, "windowsWritten": verification["windows"],
            "location": {"executor": self.executor, "namespace": self._session.namespace},
            "verification": verification,
        }


def prepare_load(plan_path: Path, *, executor_script: Path,
                 session_factory: Callable[[], Session] = Session,
                 now: Callable[[], datetime] = utc_now) -> LoadRun:
    """校验压测计划并选择就绪的执行器 Pod。

    计划无效时抛出 PlanError，找不到可用的执行器时抛出 RuntimeError。
    """
    try:
        parsed = _parse_plan(load_config(plan_path))
        windows = _windows(parsed)
    except PlanError:
        raise
    except (ValueError, TypeError, OverflowError) as error:
        raise PlanError(f"plan 读取失败: {error}") from error
    session = session_factory()
    if not session.namespace_exists():
        raise RuntimeError(f"namespace {session.namespace} 不存在；先运行 python -B -m cli deploy fixed")
    executor = _executor_target(session, DEFAULT_EXECUTOR)
    return LoadRun(session, parsed, windows, executor, executor_script.read_text(encoding="utf-8"), now)
