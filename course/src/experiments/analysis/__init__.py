"""关联、统计与绘图；只读 records，不碰集群。

输入是 ``records/`` 下的 load / cluster / events 三类记录，输出是统计结果与
最终图。不推断单条请求，也不替别的组件补记录。

评价口径由 T05 维护，这里不定义口径：本模块只做「按窗口对齐 + 汇总 + 导出」，
缺失或无效窗口一律保留为无效，绝不记成零。
"""
from __future__ import annotations

import csv
from collections.abc import Mapping, Sequence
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
    """提取 cluster 记录里的窗口（同窗口多行去重），保留 valid/partial/reason。"""
    seen: set[tuple] = set()
    windows: list[dict[str, object]] = []
    for row in rows:
        window = row.get("window") or {}
        key = (window.get("start"), window.get("end"))
        if key in seen:
            continue
        seen.add(key)
        windows.append({
            "start": window.get("start"),
            "end": window.get("end"),
            "seconds": window.get("seconds"),
            "valid": bool(window.get("valid")),
            "partial": bool(window.get("partial")),
            "reason": window.get("reason"),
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
    """把 cluster 窗口归到 load 窗口区间；不匹配就记 0 个，不补零值。"""
    aligned: list[dict[str, object]] = []
    for item in load_windows:
        start, end = item["start"], item["end"]
        matched = [
            window for window in cluster_windows
            if start and end and window["start"] and window["end"]
            and str(window["start"]) >= str(start) and str(window["end"]) <= str(end)
        ]
        aligned.append({
            "windowIndex": item["windowIndex"],
            "phase": item["phase"],
            "loadValid": item["valid"],
            "clusterWindows": len(matched),
            "clusterValidWindows": sum(1 for window in matched if window["valid"]),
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
