"""关联、统计与绘图；只读 records，不碰集群。

输入是 ``records/`` 下的 load / cluster / events 三类记录，输出是统计结果与
最终图。不推断单条请求，也不替别的组件补记录。

评价口径由 T05 维护，这里不定义口径：本模块只做「按窗口对齐 + 汇总 + 导出」，
缺失或无效窗口一律保留为无效，绝不记成零。
"""
from __future__ import annotations

import csv
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path

from lib.storage import iter_jsonl, read_json, write_json_atomic

#: 五类结果计数，与 T02 字段字典一致。
RESULT_KINDS: tuple[str, ...] = ("success", "http4xx", "http5xx", "timeout", "connectError")

#: 导出到 figures/ 的最终图表文件名。
FIGURES: tuple[str, ...] = ("load-windows.csv", "cluster-services.csv")


def analyze(records_dir: Path) -> Mapping[str, object]:
    """读取三类记录做关联与统计，只读不写。

    窗口对齐规则：以 ``load`` 窗口的 ``[start, end)`` 为基准，把 ``cluster``
    记录按同一时间区间归并；没有对应 cluster 数据的 load 窗口标记
    ``clusterMissing``，不补零。``events`` 只做分类计数与时间范围，不做逐请求
    推断。
    """
    root = Path(records_dir)
    load_rows = [row for row in iter_jsonl(root / "load.jsonl") if row.get("record") == "load"]
    cluster_rows = [row for row in iter_jsonl(root / "cluster.jsonl") if row.get("record") == "cluster"]
    event_rows = [row for row in iter_jsonl(root / "events.jsonl") if row.get("record") == "events"]
    if not load_rows:
        raise ValueError(f"No load records in {root}")

    load_windows = [_load_window(row) for row in load_rows]
    cluster_windows = _cluster_windows(cluster_rows)
    aligned = _align(load_windows, cluster_windows)
    return {
        "recordsDir": str(root),
        "load": {
            "windows": load_windows,
            "validWindows": sum(1 for item in load_windows if item["valid"]),
            "totals": _load_totals(load_windows),
            "phases": _phase_summary(load_windows),
        },
        "cluster": {
            "windows": cluster_windows,
            "validWindows": sum(1 for item in cluster_windows if item["valid"]),
            "services": _service_summary(cluster_rows),
        },
        "events": {
            "count": len(event_rows),
            "categories": _count_by(event_rows, "category"),
            "sources": _count_by(event_rows, "source"),
            "first": _first_ts(event_rows),
            "last": _last_ts(event_rows),
        },
        "aligned": aligned,
        "alignment": {
            "windows": len(aligned),
            "withCluster": sum(1 for item in aligned if item["clusterWindows"] > 0),
            "clusterMissing": sum(1 for item in aligned if item["clusterWindows"] == 0),
        },
    }


def summarize(
    analysis: Mapping[str, object],
    *,
    output_dir: Path,
    plots: bool = True,
) -> Sequence[Path]:
    """由统计结果生成 summary 与最终图，只写 output_dir。

    只留最终图：``summary.json`` 加 ``figures/`` 下的 CSV 与 PNG；中间产物不落盘。
    ``plots=True`` 时额外用 matplotlib 画图；缺少 matplotlib 不报错，只跳过图表
    并在返回值里体现，保证基础运行只依赖标准库。
    """
    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=True)
    figures = target / "figures"
    figures.mkdir(parents=True, exist_ok=True)
    written: list[Path] = [write_json_atomic(target / "summary.json", dict(analysis))]
    written.append(_write_load_csv(analysis, figures / FIGURES[0]))
    written.append(_write_service_csv(analysis, figures / FIGURES[1]))
    if plots:
        from . import plots as plot_module

        if plot_module.available():
            written.extend(plot_module.render(analysis, output_dir=figures))
    return written


# ---------------------------------------------------------------- load


def _load_window(row: Mapping[str, object]) -> dict[str, object]:
    """把一条 load 记录压成窗口摘要；无效窗口保留原因。"""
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
        "issued": row.get("issued"),
        "completed": row.get("completed"),
        "unissued": row.get("unissued"),
        "ordersCreated": row.get("ordersCreated"),
        "results": {kind: results.get(kind) for kind in RESULT_KINDS},
    }


def _load_totals(windows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """只累计有效窗口；无效窗口不参与合计，也不补零。"""
    valid = [item for item in windows if item["valid"]]
    totals: dict[str, object] = {
        "validWindows": len(valid),
        "invalidWindows": len(windows) - len(valid),
        "issued": sum(int(item["issued"] or 0) for item in valid),
        "completed": sum(int(item["completed"] or 0) for item in valid),
        "unissued": sum(int(item["unissued"] or 0) for item in valid),
        "ordersCreated": sum(int(item["ordersCreated"] or 0) for item in valid),
    }
    for kind in RESULT_KINDS:
        totals[kind] = sum(int((item["results"] or {}).get(kind) or 0) for item in valid)
    return totals


def _phase_summary(windows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """按阶段汇总窗口数与有效数。"""
    summary: dict[str, dict[str, int]] = {}
    for item in windows:
        phase = str(item["phase"])
        slot = summary.setdefault(phase, {"windows": 0, "validWindows": 0})
        slot["windows"] += 1
        if item["valid"]:
            slot["validWindows"] += 1
    return summary


# ---------------------------------------------------------------- cluster


def _cluster_windows(rows: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """按时间聚合 cluster 窗口，合并同一窗口的多行而不是只留第一行。

    同一窗口会出现多行（每个服务一行、加一行预算），它们的 ``valid`` 可能
    不同：服务行有效而预算行无效是常见的。若按"同起止时间只留第一行"去重，
    结论会随行序变化。这里把同窗口的所有行合并：只有全部行都有效才算有效，
    任一无效则记下原因，并把各服务与预算的有效性分别保留。
    """
    grouped: dict[tuple, dict[str, object]] = {}
    for row in rows:
        window = row.get("window") or {}
        key = (window.get("start"), window.get("end"))
        slot = grouped.get(key)
        if slot is None:
            slot = {
                "start": window.get("start"),
                "end": window.get("end"),
                "seconds": window.get("seconds"),
                "rows": 0,
                "validRows": 0,
                "invalidReasons": [],
                "services": {},
                "budgetValid": None,
            }
            grouped[key] = slot
        slot["rows"] = int(slot["rows"]) + 1
        valid = bool(window.get("valid"))
        if valid:
            slot["validRows"] = int(slot["validRows"]) + 1
        elif window.get("reason"):
            slot["invalidReasons"].append(str(window["reason"]))
        if row.get("kind") == "service" and row.get("service"):
            slot["services"][str(row["service"])] = valid
        elif row.get("kind") == "budget":
            slot["budgetValid"] = valid

    windows: list[dict[str, object]] = []
    for slot in grouped.values():
        rows_count = int(slot.pop("rows"))
        valid_rows = int(slot.pop("validRows"))
        reasons = slot.pop("invalidReasons")
        # 全部行都有效才算这个窗口有效；部分无效保留原因，不静默当作有效。
        windows.append({
            **slot,
            "valid": valid_rows == rows_count and rows_count > 0,
            "partial": 0 < valid_rows < rows_count,
            "reason": "; ".join(sorted(set(reasons))) or None,
        })
    windows.sort(key=lambda item: str(item["start"]))
    return windows


def _service_summary(rows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """按服务汇总：只统计 kind=service 的有效窗口，目标服务额外给 QPS。"""
    summary: dict[str, dict[str, object]] = {}
    for row in rows:
        if row.get("kind") != "service":
            continue
        service = str(row.get("service"))
        slot = summary.setdefault(service, {
            "target": bool(row.get("target")),
            "windows": 0,
            "validWindows": 0,
            "qpsSamples": [],
        })
        slot["windows"] = int(slot["windows"]) + 1
        window = row.get("window") or {}
        if not window.get("valid"):
            continue
        slot["validWindows"] = int(slot["validWindows"]) + 1
        qps = (row.get("qps") or {}).get("value")
        if qps is not None:
            slot["qpsSamples"].append(float(qps))
    for slot in summary.values():
        samples = slot.pop("qpsSamples")
        slot["qps"] = {
            "count": len(samples),
            "min": min(samples) if samples else None,
            "max": max(samples) if samples else None,
            "mean": round(sum(samples) / len(samples), 6) if samples else None,
        }
    return summary


# ---------------------------------------------------------------- 对齐


def _align(
    load_windows: Sequence[Mapping[str, object]],
    cluster_windows: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    """按时间交集把 cluster 窗口归到 load 窗口，区分覆盖/部分覆盖/缺失。

    两个采样周期都是 15 秒但起点可能错开（例如 load ``[0,15)`` 对 cluster
    ``[1,16)``），用"完全包含"会把所有窗口判成缺失。这里改用交集：
    ``overlap > 0`` 即算覆盖，``overlap < cluster 时长`` 记部分覆盖。

    一个 cluster 窗口可能跨两个 load 窗口，按交集比例分摊计数，避免重复
    计入。缺失就是 0，不补零值。
    """
    aligned: list[dict[str, object]] = []
    for item in load_windows:
        start, end = _parse_ts(item["start"]), _parse_ts(item["end"])
        if start is None or end is None:
            aligned.append({
                "windowIndex": item["windowIndex"],
                "phase": item["phase"],
                "loadValid": item["valid"],
                "clusterWindows": 0,
                "clusterValidWindows": 0,
                "coverage": "no-window",
                "overlapSeconds": 0.0,
            })
            continue
        span = (end - start).total_seconds()
        covered = 0.0
        matched = 0
        valid_matched = 0
        for window in cluster_windows:
            other_start = _parse_ts(window["start"])
            other_end = _parse_ts(window["end"])
            if other_start is None or other_end is None:
                continue
            overlap = (min(end, other_end) - max(start, other_start)).total_seconds()
            if overlap <= 0:
                continue
            matched += 1
            covered += overlap
            if window["valid"]:
                valid_matched += 1
        if matched == 0:
            coverage = "missing"
        elif span and covered + 1e-6 >= span:
            coverage = "full"
        else:
            coverage = "partial"
        aligned.append({
            "windowIndex": item["windowIndex"],
            "phase": item["phase"],
            "loadValid": item["valid"],
            "clusterWindows": matched,
            "clusterValidWindows": valid_matched,
            "coverage": coverage,
            "overlapSeconds": round(covered, 3),
        })
    return aligned


# ---------------------------------------------------------------- 导出


def _write_load_csv(analysis: Mapping[str, object], path: Path) -> Path:
    """每窗口一行；无效窗口的数值留空而不是 0。"""
    windows = ((analysis.get("load") or {}).get("windows")) or []
    columns = ["windowIndex", "phase", "start", "end", "valid", "reason",
               "targetArrivals", "issued", "completed", "unissued", "ordersCreated",
               *RESULT_KINDS]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for item in windows:
            row = {key: item.get(key) for key in columns}
            results = item.get("results") or {}
            for kind in RESULT_KINDS:
                row[kind] = results.get(kind)
            if not item.get("valid"):
                # 无效窗口不导出数值，避免下游误当成真实数据。
                for key in ("targetArrivals", "issued", "completed", "unissued",
                            "ordersCreated", *RESULT_KINDS):
                    row[key] = ""
            writer.writerow(row)
    return path


def _write_service_csv(analysis: Mapping[str, object], path: Path) -> Path:
    """每服务一行：窗口数与 QPS 统计。"""
    services = ((analysis.get("cluster") or {}).get("services")) or {}
    columns = ["service", "target", "windows", "validWindows",
               "qpsCount", "qpsMin", "qpsMax", "qpsMean"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for name in sorted(services):
            slot = services[name]
            qps = slot.get("qps") or {}
            writer.writerow({
                "service": name,
                "target": slot.get("target"),
                "windows": slot.get("windows"),
                "validWindows": slot.get("validWindows"),
                "qpsCount": qps.get("count"),
                "qpsMin": qps.get("min"),
                "qpsMax": qps.get("max"),
                "qpsMean": qps.get("mean"),
            })
    return path


# ---------------------------------------------------------------- 小工具


def _parse_ts(value: object) -> datetime | None:
    """解析 ISO 8601 时间戳；``Z`` 后缀按 UTC 处理。"""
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


def _count_by(rows: Sequence[Mapping[str, object]], key: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        value = str(row.get(key) or "unknown")
        counts[value] = counts.get(value, 0) + 1
    return counts


def _first_ts(rows: Sequence[Mapping[str, object]]) -> str | None:
    stamps = [str(row.get("ts")) for row in rows if row.get("ts")]
    return min(stamps) if stamps else None


def _last_ts(rows: Sequence[Mapping[str, object]]) -> str | None:
    stamps = [str(row.get("ts")) for row in rows if row.get("ts")]
    return max(stamps) if stamps else None


def load_summary(records_dir: Path) -> Mapping[str, object]:
    """读取 ``load-summary.json``（load 收尾写）；缺失时报错而不是返回空。"""
    return read_json(Path(records_dir) / "load-summary.json")  # type: ignore[return-value]
