"""autoscaler 入口：集群内 start 为主，status 仅宿主调试。

    python -B -m autoscaler.main start  --config /etc/autoscaler/config.json   (in the cluster)
    python -B -m autoscaler.main status --config <same file>                     (host debug, read-only)
    python -B -m autoscaler.main stop   --config <same file>                     (host debug only)

Exit codes follow the CLI contract: 0 ok, 1 runtime failure, 2 usage error.
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from . import api
from .runtime import ConfigError, build_controller, parse_config, read_config


def load_config(path: Path) -> tuple[dict[str, object], str]:
    """保留部署镜像校验和宿主调试使用的原始配置及摘要接口。"""
    data, digest = read_config(path)
    parse_config(data)
    return data, digest


def _log(event: str, **fields: object) -> None:
    """运行日志走 stderr，stdout 只留决策 JSONL / logs to stderr, stdout is decisions only."""
    print(json.dumps({"event": event, **fields}, ensure_ascii=False, default=str), file=sys.stderr, flush=True)


def start(config_path: Path) -> int:
    """集群内前台常驻；收到 SIGTERM 先停决策，等在途写入结束后再退出。"""
    data, digest = read_config(config_path)
    config = parse_config(data)
    board = api.StatusBoard()
    board.mark_config(digest)
    controller = build_controller(config, on_cycle=board.update)
    stop_event = threading.Event()

    def on_signal(signum: int, _frame: object) -> None:
        # Only set flags here: an in-flight replica write keeps running to completion.
        stop_event.set()
        board.mark_stopping()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    server = api.serve(board, port=config.http_port)
    _log("started", configSha256=digest, namespace=config.namespace,
         dryRun=config.dry_run, interval=config.interval_seconds)
    try:
        controller.run(stop_event=stop_event)
    finally:
        controller.wait_for_inflight_write(timeout=30)
        board.mark_stopped()
        server.shutdown()
        server.server_close()
        _log("stopped", cycles=controller.cycle)
    return 0


def _debug_url(config: Mapping[str, object], path: str) -> str:
    debug = config.get("debug")
    if not isinstance(debug, Mapping):
        debug = {}
    base = str(debug.get("statusUrl") or f"http://127.0.0.1:{config['httpPort']}")
    return base.rstrip("/") + path


def status(config_path: Path) -> int:
    """宿主调试：GET /status（例如配合 kubectl port-forward）；只读，不写副本。"""
    config, _ = load_config(config_path)
    url = _debug_url(config, "/status")
    try:
        with build_opener(ProxyHandler({})).open(url, timeout=5) as response:
            print(response.read().decode("utf-8"))
    except OSError as error:
        _log("status-unreachable", url=url, error=str(error))
        return 1
    return 0


def stop(config_path: Path) -> int:
    """集群内停止只经 `python -m cli stop` / `cli deploy fixed`；本命令只提示宿主调试做法。"""
    load_config(config_path)
    _log("stop-not-supported",
         message="In the cluster use `python -B -m cli stop` or `python -B -m cli deploy fixed` "
                 "(they scale the controller to 0 -> SIGTERM). For a host debug run press Ctrl+C.")
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="autoscaler 容量控制器 / B2 capacity controller",
        epilog="start 在集群内前台常驻；status/stop 仅供宿主调试。",
    )
    parser.add_argument("command", choices=("start", "stop", "status"))
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    commands = {"start": start, "stop": stop, "status": status}
    try:
        return commands[args.command](args.config)
    except ConfigError as error:
        _log("config-error", error=str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
