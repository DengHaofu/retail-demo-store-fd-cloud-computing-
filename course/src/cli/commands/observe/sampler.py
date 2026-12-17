"""前台观测命令。运行到指定时长或 SIGINT/SIGTERM，按批追加记录并汇总。"""
from __future__ import annotations

import signal
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from lib.storage import append_jsonl

from cli import output
from cli.services import records, sampling
from cli.services.runtime import Session

COMMAND = "observe"
STAGE = "cli.observe"


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def run(*, records_dir: Path, duration: int | None = None) -> int:
    if duration is not None and duration <= 0:
        return output.fail(COMMAND, stage=STAGE, message="--duration 必须为正整数秒",
                           code="usage", exit_code=output.EXIT_USAGE)

    session = Session()
    records_dir = Path(records_dir)
    stop = threading.Event()

    def handler(signum, frame):
        stop.set()

    with ExitStack() as cleanup:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous = signal.signal(sig, handler)
            cleanup.callback(signal.signal, sig, previous)
        started = time.monotonic()
        try:
            sampler = sampling.start_sampling(session, log=_log)
        except sampling.BaselineError as error:
            return output.fail(COMMAND, stage=STAGE, message=str(error),
                               code="baseline_failed", exit_code=output.EXIT_FAIL)
        interval = sampler.interval
        records_dir.mkdir(parents=True, exist_ok=True)
        _log(f"observe interval={interval:g}s "
             f"duration={duration if duration else 'until SIGINT'} -> {records_dir}")
        samples = 0
        while not stop.is_set():
            tick = time.monotonic()
            batch = sampler.sample()
            for row in batch.cluster:
                append_jsonl(records_dir / "cluster.jsonl", row)
            for row in batch.events:
                append_jsonl(records_dir / "events.jsonl", row)
            samples += 1
            if duration is not None and time.monotonic() - started >= duration:
                break
            elapsed = time.monotonic() - tick
            if elapsed > interval:
                _log(f"observe: sample overrun {elapsed:.1f}s > {interval:g}s")
            stop.wait(max(0.0, interval - elapsed))

        summary = records.summarize(records_dir=records_dir)
        _log(f"observe finished: samples={samples} records={records_dir}")

    path = records.evidence_rel(records_dir)
    return output.success(COMMAND, {
        "samples": samples, "intervalSeconds": interval,
        "records": path, "evidence": path, "summary": summary,
    })
