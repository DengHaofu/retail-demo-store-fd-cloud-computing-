"""只读控制器快照接口；不写副本、不改模式、不访问集群。

对应 /healthz、/readyz、/status 与 /metrics；只返回控制器自身状态，
不得作为修改副本或触发协调的入口。

Read-only HTTP endpoints over a StatusBoard that the controller updates after
every cycle. Only GET is served; nothing here can trigger a cycle or a write.
"""
from __future__ import annotations

import copy
import json
import threading
from collections.abc import Mapping
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class StatusBoard:
    """控制器状态板（线程安全）/ thread-safe controller state shared with the HTTP thread."""

    def __init__(self) -> None:
        # 主线程更新快照时也可能收到 SIGTERM，信号处理器会调用 mark_stopping。
        self._lock = threading.RLock()
        self.started_at = _now()
        self.config_loaded = False
        self.config_sha256: str | None = None
        self.stopping = False
        self.stopped = False
        self.cycles_total = 0
        self.cycle_errors_total = 0
        self.writes_total = 0
        self.write_failures_total = 0
        self.last_cycle: Mapping[str, object] | None = None
        self.last_success_at: str | None = None

    def mark_config(self, sha256: str) -> None:
        with self._lock:
            self.config_loaded, self.config_sha256 = True, sha256

    def mark_stopping(self) -> None:
        with self._lock:
            self.stopping = True

    def mark_stopped(self) -> None:
        with self._lock:
            self.stopping, self.stopped = True, True

    def update(self, summary: Mapping[str, object]) -> None:
        with self._lock:
            self.cycles_total += 1
            self.last_cycle = copy.deepcopy(dict(summary))
            if summary.get("ok"):
                self.last_success_at = str(summary.get("ts"))
            else:
                self.cycle_errors_total += 1
            execution = summary.get("execution")
            if not isinstance(execution, Mapping):
                return
            for result in execution.values():
                status = result.get("status") if isinstance(result, Mapping) else None
                if status == "accepted":
                    self.writes_total += 1
                elif status == "failed":
                    self.write_failures_total += 1

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return copy.deepcopy({
                "startedAt": self.started_at, "configLoaded": self.config_loaded,
                "configSha256": self.config_sha256, "stopping": self.stopping, "stopped": self.stopped,
                "cyclesTotal": self.cycles_total, "cycleErrorsTotal": self.cycle_errors_total,
                "writesTotal": self.writes_total, "writeFailuresTotal": self.write_failures_total,
                "lastSuccessAt": self.last_success_at, "lastCycle": self.last_cycle,
            })


def healthz(board: StatusBoard) -> tuple[int, Mapping[str, object]]:
    """进程存活 / process alive (the HTTP thread answering is the proof)."""
    return 200, {"ok": True, "status": "alive", "at": _now()}


def readyz(board: StatusBoard) -> tuple[int, Mapping[str, object]]:
    """配置已加载、最近一个周期成功（含副本写入全部成功）、且未在停止中才就绪。

    Ready only while the latest cycle succeeded: a cycle with a failed replica write
    (partial or total) or a failed observe/decide stage makes the controller not ready
    until a later cycle succeeds again.
    """
    state = board.snapshot()
    last = state["lastCycle"] if isinstance(state["lastCycle"], Mapping) else None
    last_ok = bool(last and last.get("ok") is True)
    ready = bool(state["configLoaded"] and state["lastSuccessAt"] and last_ok and not state["stopping"])
    reason = None if ready else ("stopping" if state["stopping"] else
                                 "config not loaded" if not state["configLoaded"] else
                                 "no successful cycle yet" if not state["lastSuccessAt"] else
                                 f"last cycle failed ({last.get('stage') if last else 'unknown'})")
    return (200 if ready else 503), {"ok": ready, "reason": reason, "lastSuccessAt": state["lastSuccessAt"]}


def status_snapshot(board: StatusBoard) -> tuple[int, Mapping[str, object]]:
    """最近一次决策、累计计数与停止进度；只读快照。"""
    return 200, board.snapshot()


def metrics(board: StatusBoard) -> str:
    """控制器自身指标（Prometheus 文本）；不采集业务指标。"""
    state = board.snapshot()
    lines = [
        "# TYPE autoscaler_cycles_total counter", f"autoscaler_cycles_total {state['cyclesTotal']}",
        "# TYPE autoscaler_cycle_errors_total counter", f"autoscaler_cycle_errors_total {state['cycleErrorsTotal']}",
        "# TYPE autoscaler_replica_writes_total counter", f"autoscaler_replica_writes_total {state['writesTotal']}",
        "# TYPE autoscaler_replica_write_failures_total counter",
        f"autoscaler_replica_write_failures_total {state['writeFailuresTotal']}",
        "# TYPE autoscaler_stopping gauge", f"autoscaler_stopping {int(bool(state['stopping']))}",
    ]
    cycle = state.get("lastCycle") or {}
    if isinstance(cycle, Mapping) and cycle.get("durationSeconds") is not None:
        lines += ["# TYPE autoscaler_last_cycle_seconds gauge",
                  f"autoscaler_last_cycle_seconds {cycle['durationSeconds']}"]
    services = cycle.get("services") if isinstance(cycle, Mapping) else None
    if isinstance(services, Mapping) and services:
        for metric, key in (("autoscaler_desired_replicas", "desired"), ("autoscaler_final_replicas", "final"),
                            ("autoscaler_fair_share_replicas", "fairShare")):
            lines.append(f"# TYPE {metric} gauge")
            lines += [f'{metric}{{service="{name}"}} {item.get(key)}' for name, item in sorted(services.items())
                      if isinstance(item, Mapping) and item.get(key) is not None]
        lines.append("# TYPE autoscaler_unmet_replicas gauge")
        lines += [f'autoscaler_unmet_replicas{{service="{name}"}} {item["budget"]["unmetReplicas"]}'
                  for name, item in sorted(services.items())
                  if isinstance(item, Mapping) and isinstance(item.get("budget"), Mapping)]
    return "\n".join(lines) + "\n"


def serve(board: StatusBoard, host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer:
    """在后台线程启动只读 HTTP 服务；返回 server 以便 shutdown()。"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 (http.server naming)
            path = self.path.split("?", 1)[0]
            if path == "/metrics":
                body, code, kind = metrics(board).encode(), 200, "text/plain; version=0.0.4"
            else:
                route = {"/healthz": healthz, "/readyz": readyz, "/status": status_snapshot}.get(path)
                payload: Mapping[str, object]
                if route is None:
                    code, payload = 404, {"ok": False, "error": "not found"}
                else:
                    code, payload = route(board)
                body, kind = json.dumps(payload, ensure_ascii=False, default=str).encode(), "application/json"
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # keep stdout clean for JSONL
            return

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="autoscaler-api", daemon=True).start()
    return server
