"""记录服务：单次 run 记录的收尾汇总与路径展示。

边界：CLI 只处理单次 run——记录目录由调用方显式传入；跨 run 的定位、检索
与归档归 experiments 层，本模块不持有任何实验编号或目录布局知识。
字段口径见 course/docs/tasks/T02_字段字典.md。
"""
from __future__ import annotations

from pathlib import Path
from typing import TypedDict

from lib.storage import iter_jsonl, write_json_atomic

from .shared.settings import REPO_ROOT


class RunSummary(TypedDict):
    recordsDir: str
    files: dict[str, dict[str, object]]


def evidence_rel(path: Path) -> str:
    """证据/记录文件的仓库相对路径，用于输出契约。"""
    try:
        return str(Path(path).resolve().relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def summarize(*, records_dir: Path) -> RunSummary:
    """汇总指定目录并原子写入 summary.json。记录缺失按空表处理，损坏或写入失败则报错。"""
    records_dir = Path(records_dir)
    files: dict[str, dict[str, object]] = {}
    summary: RunSummary = {"recordsDir": str(records_dir), "files": files}
    for name in ("cluster.jsonl", "events.jsonl", "load.jsonl"):
        path = records_dir / name
        rows = list(iter_jsonl(path))  # 缺失文件返回空表
        info: dict[str, object] = {"records": len(rows)}
        if rows:
            stamps = [str(row.get("ts") or (row.get("window") or {}).get("end") or "")
                      for row in rows]
            stamps = [stamp for stamp in stamps if stamp]
            if stamps:
                info["first"] = min(stamps)
                info["last"] = max(stamps)
        if name == "cluster.jsonl":
            invalid = [row for row in rows
                       if row.get("kind") == "service"
                       and not (row.get("window") or {}).get("valid", False)]
            info["invalidWindows"] = len(invalid)
        if name == "events.jsonl":
            categories: dict[str, int] = {}
            for row in rows:
                category = str(row.get("category", "unknown"))
                categories[category] = categories.get(category, 0) + 1
            info["categories"] = categories
        files[name] = info
    write_json_atomic(records_dir / "summary.json", summary)
    return summary
