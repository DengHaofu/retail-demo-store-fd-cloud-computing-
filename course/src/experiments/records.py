"""T02 三类记录的共享读取、UTC 时间解析与 load 窗口投影。

记录口径以 ``course/docs/tasks/T02_字段字典.md`` 为准。``analysis``、
``continuity`` 与 ``observation`` 共用这里的解析逻辑，不各自重写 ISO 时间解析
或 load 窗口投影。本模块只读记录，不访问集群、不写文件。
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from lib.storage import iter_jsonl

#: 五类结果计数，与 T02 字段字典一致。
RESULT_KINDS: tuple[str, ...] = ("success", "http4xx", "http5xx", "timeout", "connectError")


def parse_ts(value: object) -> datetime | None:
    """解析 ISO 8601 时间戳；``Z`` 后缀按 UTC 处理，空白或非法返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def read_rows(records_dir: Path, filename: str, record: str) -> list[dict[str, object]]:
    """读取 ``records_dir/filename`` 中 ``record`` 字段匹配的行。"""
    root = Path(records_dir)
    return [row for row in iter_jsonl(root / filename) if row.get("record") == record]


def load_window(row: Mapping[str, object]) -> dict[str, object]:
    """把一条 load 记录压成窗口摘要；无效窗口保留原因，不补零。

    保留 ``latencyMs``（关键操作 P50/P95/P99）与 ``fromRps``/``toRps``，
    供 T04 连续性记录读取 P95 与负载档位；分析层不重算分位。
    """
    window = row.get("window") or {}
    results = row.get("results") or {}
    return {
        "windowIndex": row.get("windowIndex"),
        "phase": row.get("phase"),
        "start": window.get("start"),
        "end": window.get("end"),
        "seconds": window.get("seconds"),
        "valid": bool(window.get("valid")),
        "reason": window.get("reason"),
        "targetArrivals": row.get("targetArrivals"),
        "fromRps": row.get("fromRps"),
        "toRps": row.get("toRps"),
        "issued": row.get("issued"),
        "completed": row.get("completed"),
        "unissued": row.get("unissued"),
        "ordersCreated": row.get("ordersCreated"),
        "results": {kind: results.get(kind) for kind in RESULT_KINDS},
        "latencyMs": row.get("latencyMs"),
    }
