"""只读 T02 记录，按真实 UTC 时间区间校验基线与压测覆盖。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from lib.storage import iter_jsonl

from experiments.records import parse_ts


@dataclass
class Sample:
    """同一轮 observe 的服务和预算行共用一个区间，Pod 嵌在服务行中。"""

    start: datetime
    end: datetime
    services: set[str] = field(default_factory=set)
    valid_services: set[str] = field(default_factory=set)
    partial_services: set[str] = field(default_factory=set)
    budget: bool = False
    valid_budget: bool = False

    def add(self, row: dict) -> None:
        valid = row["window"].get("valid") is True
        if row.get("kind") == "budget":
            self.budget = True
            self.valid_budget = valid
        elif row.get("kind") == "service" and row.get("target") is True:
            name = row.get("service")
            pods = row.get("pods")
            if (isinstance(name, str) and name and isinstance(pods, list) and pods
                    and all(isinstance(p, dict) and p.get("uid") for p in pods)):
                self.services.add(name)
                if valid:
                    self.valid_services.add(name)
                elif row["window"].get("partial") is True:
                    self.partial_services.add(name)


def interval(row: dict) -> tuple[datetime, datetime]:
    window = row.get("window")
    if not isinstance(window, dict):
        raise ValueError("missing window")
    start, end = parse_ts(window.get("start")), parse_ts(window.get("end"))
    if start is None or end is None or start >= end:
        raise ValueError(f"invalid UTC interval: {window}")
    return start, end


def samples(records: Path) -> list[Sample]:
    ticks = {}
    for row in iter_jsonl(records / "cluster.jsonl"):
        if row.get("record") != "cluster":
            continue
        key = interval(row)
        if key not in ticks:
            ticks[key] = Sample(*key)
        ticks[key].add(row)
    return list(ticks.values())


def baseline(ticks: list[Sample]) -> set[str]:
    # TEAM A02 约定两个目标，名称沿用 T02 的 target 标记。首轮无差分，允许 valid=false。
    for tick in ticks:
        if tick.budget and len(tick.services) == 2:
            return tick.services
    return set()


def load_windows(records: Path, written: int) -> list[tuple[datetime, datetime]]:
    windows = []
    for row in iter_jsonl(records / "load.jsonl"):
        window = interval(row)
        if (row.get("record") != "load" or row.get("windowIndex") != len(windows)
                or row["window"].get("valid") is not True):
            raise ValueError(f"invalid or out-of-order load window {len(windows)}")
        windows.append(window)
    if not windows or len(windows) != written:
        raise ValueError(f"load.jsonl has {len(windows)} windows, expected {written}")
    return windows


def check_coverage(ticks: list[Sample], targets: set[str],
                   windows: list[tuple[datetime, datetime]], *,
                   partial_service: str | None = None) -> str | None:
    """每个负载窗口应与至少一轮有效采样有正交集，不要求边界对齐或发生伸缩。"""
    for index, (start, end) in enumerate(windows):
        overlapping = [tick for tick in ticks if tick.start < end and start < tick.end]
        if any(tick.valid_budget and targets <= tick.valid_services for tick in overlapping):
            continue
        # 仅供独立伸缩场景复核。允许指定服务有 Pod UID 但部分指标缺失，
        # 不改变原始有效性，预算、另一服务与压测期间的完整采样仍须有效。
        if partial_service and any(
            tick.valid_budget and partial_service in tick.partial_services
            and targets - {partial_service} <= tick.valid_services for tick in overlapping
        ):
            continue
        missing = []
        if not any(tick.valid_budget for tick in overlapping):
            missing.append("budget")
        for service in sorted(targets):
            if not any(service in tick.valid_services for tick in overlapping):
                missing.append(f"{service} service/pods")
        detail = ", ".join(missing) or "complete simultaneous sample"
        return f"load window {index} missing valid observe coverage: {detail}"
    # 多窗口实验至少要在压测期间完成一次有效采样。收尾时才恢复的单个长窗
    # 可能与所有负载窗口相交，却没有任何中间观测点。
    if len(windows) > 1 and not any(
        windows[0][0] < tick.end <= windows[-1][1] and tick.valid_budget
        and targets <= tick.valid_services for tick in ticks
    ):
        return "no complete target/pod/budget sample during load"
    return None
