"""``python -m experiments`` 入口。

评测层只通过 subprocess 调 ``python -m cli ...``：不直连集群、不改副本、
不 import cli/autoscaler（README 第 1、5 节）。

子命令：

- ``run``：按矩阵串行执行实验，写 ``manifest.json`` 并归档结果
- ``analyze``：读一组 records，产出 summary 与最终图
- ``continuity``：fixed 模式下独立触发一次副本增减并归档触发消息
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from threading import Event

from lib.storage import write_json_atomic

from experiments import analysis, batch, continuity, manifest as manifest_module

SCHEMA_VERSION = 1
COMMAND = "experiments"


def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器。"""
    parser = argparse.ArgumentParser(
        prog="experiments",
        description="批量评测入口：读实验矩阵，逐条调用 CLI 并归档",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="按实验矩阵执行一组实验")
    run_parser.add_argument("--matrix", required=True, metavar="路径", help="实验矩阵 JSON 路径")
    run_parser.add_argument("--output-dir", required=True, metavar="目录",
                            help="归档目录，写 manifest.json 与 runs/")
    run_parser.add_argument("--cwd", default=None, metavar="目录",
                            help="CLI 子进程工作目录，缺省为当前目录")
    run_parser.add_argument("--timeout", type=float, default=3600.0, metavar="秒",
                            help="单条 CLI 调用超时，缺省 3600 秒")
    run_parser.add_argument("--retries", type=int, default=0, metavar="次数",
                            help="失败重试次数，缺省 0（不重试）")

    analyze_parser = subparsers.add_parser("analyze", help="分析一组 records 并导出图表")
    analyze_parser.add_argument("--records-dir", required=True, metavar="目录",
                                help="CLI 单次 run 的 records 目录")
    analyze_parser.add_argument("--output-dir", required=True, metavar="目录",
                                help="输出目录，写 summary.json 与 figures/")
    analyze_parser.add_argument("--no-plots", action="store_true",
                                help="只导出 CSV 与 summary，不画 PNG（无需 matplotlib）")

    cont_parser = subparsers.add_parser("continuity", help="独立触发一次副本增减并归档")
    cont_parser.add_argument("--experiment-id", required=True, metavar="编号")
    cont_parser.add_argument("--service", required=True, metavar="服务名")
    cont_parser.add_argument("--replicas", required=True, type=int, metavar="副本数")
    cont_parser.add_argument("--records-dir", required=True, metavar="目录",
                             help="触发消息并入该目录的 events.jsonl")
    cont_parser.add_argument("--cwd", default=None, metavar="目录")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """解析参数并分发到对应子命令。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            return _run(args)
        if args.command == "analyze":
            return _analyze(args)
        if args.command == "continuity":
            return _continuity(args)
    except (batch.MatrixError, manifest_module.ManifestError,
            continuity.ContinuityError, ValueError) as error:
        return _fail(args.command, "usage", str(error), exit_code=2)
    except KeyboardInterrupt:
        return _fail(args.command, "interrupted", "interrupted by user", exit_code=1)
    parser.error(f"unknown command: {args.command}")
    return 2


def _run(args: argparse.Namespace) -> int:
    """按矩阵串行执行，写 manifest 与逐条结果。"""
    matrix = batch.load_matrix(Path(args.matrix))
    output = Path(args.output_dir)
    if (output / "runs.json").exists():
        raise batch.MatrixError(f"refusing to overwrite existing run archive: {output}")
    output.mkdir(parents=True, exist_ok=True)
    cwd = Path(args.cwd) if args.cwd else None

    results = batch.run_matrix(
        matrix,
        stop_event=Event(),
        output_dir=output,
        cwd=cwd,
        timeout=args.timeout,
        retries=args.retries,
    )
    records = _record_manifests(matrix, results, output)
    failed = [item for item in results if not item.get("ok")]
    if not failed:
        manifest_module.validate([item["manifest"] for item in records])
        drift = _detect_drift(matrix, records)
        if drift:
            return _fail("run", "condition_drift",
                         "deployed identity differs from declared conditions: "
                         + "; ".join(drift), exit_code=1)
    for item in records:
        if not item["ok"]:
            continue
        attempt_dir = _selected_attempt_dir(output, item)
        if attempt_dir is None:
            continue
        # 先把该次尝试的 records/raw 收进归档，再写清单，保证清单可打开。
        batch.collect_archive(attempt_dir, Path(item["recordsDir"])
                              if item.get("recordsDir") else None)
        manifest_module.write(item["manifest"], attempt_dir / "manifest.json")
        # manifest 自身也是归档文件，写盘后补进清单再落一次。
        item["manifest"]["files"] = batch._list_files(attempt_dir)
        manifest_module.write(item["manifest"], attempt_dir / "manifest.json")
    write_json_atomic(output / "runs.json", {"runs": records})

    payload = {
        "schemaVersion": SCHEMA_VERSION,
        "command": f"{COMMAND}.run",
        "ok": not failed,
        "experimentId": matrix["experimentId"],
        "outputDir": str(output),
        "runs": [{"label": item["label"], "ok": item.get("ok")} for item in results],
    }
    if failed:
        payload["error"] = {"label": failed[0]["label"], **failed[0]["error"]}
    return _emit(payload, exit_code=0 if not failed else 1)


def _selected_attempt_dir(output: Path, item: Mapping) -> Path | None:
    """定位该 run 选中的尝试目录；全部失败时取最后一次尝试。"""
    attempts = item.get("attempts") or []
    if not attempts:
        return None
    index = item.get("selectedAttempt") or len(attempts)
    return Path(output) / str(item["label"]) / f"attempt-{index}"


def _analyze(args: argparse.Namespace) -> int:
    """分析 records 并导出 summary 与图表。"""
    records_dir = Path(args.records_dir)
    result = analysis.analyze(records_dir)
    written = analysis.summarize(result, output_dir=Path(args.output_dir),
                                 plots=not args.no_plots)
    figures = [str(path) for path in written if path.suffix == ".png"]
    return _emit({
        "schemaVersion": SCHEMA_VERSION,
        "command": f"{COMMAND}.analyze",
        "ok": True,
        "recordsDir": str(records_dir),
        "outputDir": str(args.output_dir),
        "written": [str(path) for path in written],
        "figures": figures,
        "figuresSkipped": (not args.no_plots) and not figures,
        "load": {"validWindows": result["load"]["validWindows"],
                 "totals": result["load"]["totals"]},
        "cluster": {"validWindows": result["cluster"]["validWindows"]},
        "events": {"count": result["events"]["count"],
                   "categories": result["events"]["categories"]},
    })


def _continuity(args: argparse.Namespace) -> int:
    """独立触发一次副本增减，把触发消息原样并入 events。"""
    result = continuity.run_isolated(
        experiment_id=args.experiment_id,
        service=args.service,
        target_replicas=args.replicas,
        output_dir=Path(args.records_dir),
        stop_event=Event(),
        cwd=Path(args.cwd) if args.cwd else None,
    )
    return _emit({
        "schemaVersion": SCHEMA_VERSION,
        "command": f"{COMMAND}.continuity",
        "ok": True,
        **result,
    })


def _record_manifests(
    matrix: dict,
    results: Sequence[dict],
    output: Path,
) -> list[dict]:
    """把每条 run 的结果整理成带 manifest 的记录（不写盘）。

    身份字段取**实际部署返回值**（``deploy`` 的 ``version`` / ``digest`` /
    ``paramsSha256`` / ``manifestSha256``），不抄矩阵里的声明值：声明值只用于
    核对漂移，抄它会让实际部署变化被掩盖。``loadParams`` 取实际压测计划与
    采集结果，``nodeBudget`` 取部署返回的预算。
    """
    conditions = dict(matrix.get("conditions") or {})
    records: list[dict] = []
    for run, outcome in zip(matrix["runs"], results):
        label = str(run["label"])
        # 失败尝试可能没有部署身份。保留原始错误和已完成步骤，不能伪造成功清单。
        if not outcome.get("ok"):
            records.append(dict(outcome))
            continue
        deployed = dict(outcome.get("deployed") or {})
        capture = dict(outcome.get("capture") or {})
        attempt_dir = _selected_attempt_dir(output, outcome)
        records.append({
            "label": label,
            "ok": bool(outcome.get("ok")),
            "recordsDir": outcome.get("recordsDir"),
            "attempts": outcome.get("attempts"),
            "selectedAttempt": outcome.get("selectedAttempt"),
            "capture": capture,
            "error": outcome.get("error"),
            "manifest": manifest_module.build(
                experiment_id=f"{matrix['experimentId']}-{label}",
                mode=str(run["mode"]),
                # 以下四项来自实际部署，缺失时 build 会拒绝，不会静默用声明值。
                version=str(deployed.get("version", "")),
                image_digest=str(deployed.get("digest", "")),
                params_sha256=str(deployed.get("paramsSha256", "")),
                manifest_sha256=str(deployed.get("manifestSha256", "")),
                load_params=_actual_load_params(run, capture),
                node_budget=_actual_budget(deployed, conditions),
                load_location=str(deployed.get("loadLocation")
                                  or conditions.get("loadLocation", "")),
                files=batch._list_files(attempt_dir) if attempt_dir else [],
            ),
        })
    return records


def _actual_load_params(run: Mapping, capture: Mapping) -> dict[str, object]:
    """实际压测计划与采集窗口数；不用矩阵声明值。"""
    params: dict[str, object] = {"plan": str(run["plan"])}
    for key in ("windowsPlanned", "windowsWritten", "validWindows",
                "stoppedEarly", "consistent"):
        if capture.get(key) is not None:
            params[key] = capture[key]
    return params


def _actual_budget(deployed: Mapping, conditions: Mapping) -> dict[str, object]:
    """把部署返回的完整预算快照压成稳定条件 + 原始快照。

    完整快照含 ``observedAt``、``categories``（Pod UID、实时用量）、
    ``controlUsage`` 等易变字段，直接进 ``nodeBudget`` 会让 B0/B1 必然不匹配。
    这里只把 :data:`manifest_module.BUDGET_CONDITION_KEYS` 里的稳定容量条件
    提到顶层供跨组比较，快照本身放在 ``snapshot`` 里留作证据。
    """
    budget = deployed.get("budget")
    if not isinstance(budget, Mapping) or not budget:
        declared = dict(conditions.get("nodeBudget") or {})
        if declared:
            declared["source"] = "matrix-declared"
        return declared

    nodes = budget.get("nodeResources") or []
    cpu = sum(_milli(node.get("allocatableCpuMilli")) for node in nodes)
    memory = sum(_bytes(node.get("allocatableMemoryBytes")) for node in nodes)
    stable: dict[str, object] = {
        "nodeCount": len(nodes),
        "allocatableCpuMilli": round(cpu, 3),
        "allocatableMemoryBytes": int(memory),
        "businessQuota": budget.get("businessQuota"),
        "controlReserved": budget.get("controlReserved"),
        "snapshot": dict(budget),
    }
    return stable


def _milli(value: object) -> float:
    """把 ``"1800.000"`` 这类 millicore 文本转成数值；无法解析时记 0。"""
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return 0.0


def _bytes(value: object) -> float:
    """把字节文本转成数值；无法解析时记 0。"""
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return 0.0


def _detect_drift(
    matrix: dict,
    records: Sequence[Mapping],
) -> list[str]:
    """把实际部署值与矩阵声明值逐字段核对，返回漂移描述。"""
    conditions = dict(matrix.get("conditions") or {})
    declared = {
        "version": conditions.get("version"),
        "imageDigest": conditions.get("imageDigest"),
        "loadLocation": conditions.get("loadLocation"),
    }
    problems: list[str] = []
    for record in records:
        manifest = record["manifest"]
        actual = {
            "version": manifest["version"],
            "imageDigest": manifest["imageDigest"],
            "loadLocation": manifest["loadLocation"],
        }
        for field, expected in declared.items():
            if expected and actual[field] != expected:
                problems.append(
                    f"{record['label']}: {field} declared {expected!r} "
                    f"but deployed {actual[field]!r}")
    return problems


def _collect_files(run_dir: Path) -> list[str]:
    """列出该 run 归档目录下的相对路径（含 manifest 自身）；目录不存在返回空表。"""
    if not run_dir.is_dir():
        return []
    return sorted(str(path.relative_to(run_dir)) for path in run_dir.rglob("*") if path.is_file())


def _emit(payload: dict, *, exit_code: int = 0) -> int:
    """把结果写成单个 JSON 到 stdout。"""
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return exit_code


def _fail(command: str, stage: str, message: str, *, exit_code: int) -> int:
    """输出结构化失败结果。"""
    return _emit({
        "schemaVersion": SCHEMA_VERSION,
        "command": f"{COMMAND}.{command}",
        "ok": False,
        "error": {"code": stage, "stage": stage, "message": message},
    }, exit_code=exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
