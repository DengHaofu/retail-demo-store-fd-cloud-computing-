"""根据控制器指令写入副本数，逐行记录决策。"""
from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import TextIO

from .cluster import KubeView


class ScaleExecutor:
    """只改已登记目标服务的 deployments/scale；返回逐服务结果，不等待就绪。"""

    def __init__(self, view: KubeView, allowed: Sequence[str]) -> None:
        self.view = view
        self.allowed = set(allowed)

    def apply(self, targets: Mapping[str, int], *,
              should_stop: Callable[[], bool] | None = None) -> Mapping[str, object]:
        results: dict[str, object] = {}
        for name, replicas in sorted(targets.items()):
            if name not in self.allowed:
                results[name] = {"status": "failed", "error": "not a registered target service"}
                continue
            if should_stop is not None and should_stop():
                results[name] = {"status": "skipped", "reason": "stopping"}
                continue
            try:
                response = self.view.scale(name, int(replicas))
                results[name] = {"status": "accepted", "requested": int(replicas),
                                 "specReplicas": response.get("spec", {}).get("replicas"),
                                 "statusReplicas": response.get("status", {}).get("replicas")}
            except Exception as error:
                results[name] = {"status": "failed", "requested": int(replicas), "error": str(error)}
        return results


class StdoutRecorder:
    """每条决策一行 JSON 写 stdout，由 cli observe 抓取日志并归一为 events。"""

    def __init__(self, stream: TextIO | None = None) -> None:
        self.stream = stream
        self._lock = threading.Lock()

    def append(self, record: Mapping[str, object]) -> None:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)
        stream = self.stream or sys.stdout
        with self._lock:
            stream.write(line + "\n")
            stream.flush()
