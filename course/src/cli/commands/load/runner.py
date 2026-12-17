"""load run 的前台编排。每个窗口保留原始输出，收到停止信号后汇总。"""
from __future__ import annotations

import signal
import sys
import threading
from contextlib import ExitStack
from pathlib import Path

from lib.storage import append_jsonl, write_json_atomic

from cli import output
from cli.services import load, records
from cli.services.runtime import Session

COMMAND = "load run"
STAGE = "cli.load"
EXECUTOR_SCRIPT = Path(__file__).with_name("executor.js")


def run(*, plan: Path, records_dir: Path) -> int:
    try:
        job = load.prepare_load(plan, executor_script=EXECUTOR_SCRIPT, session_factory=Session)
    except load.PlanError as error:
        return output.fail(COMMAND, stage=STAGE, message=str(error), exit_code=output.EXIT_USAGE)

    records_dir = Path(records_dir)
    records_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = records_dir.parent / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    load_path = records_dir / "load.jsonl"
    stop = threading.Event()

    def handler(signum, frame):
        stop.set()

    with ExitStack() as cleanup:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous = signal.signal(sig, handler)
            cleanup.callback(signal.signal, sig, previous)
        print(f"load windows={job.windows_planned} executor={job.executor} -> {load_path}",
              file=sys.stderr, flush=True)
        while not stop.is_set():
            result = job.run_next()
            if result is None:
                break
            raw = raw_dir / f"window-{result.index:04d}.log"
            raw.write_text(result.raw, encoding="utf-8")
            append_jsonl(load_path, result.record)

        summary = job.summarize(records_dir)
        write_json_atomic(records_dir / "load-summary.json", summary)

    path = records.evidence_rel(records_dir)
    return output.success(COMMAND, {"records": path, "evidence": path, "summary": summary})
