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
from collections.abc import Sequence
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
    manifest_module.validate([item["manifest"] for item in records])
    for item in records:
        run_dir = output / item["label"]
        manifest_module.write(item["manifest"], run_dir / "manifest.json")
        # manifest 自身也是归档文件，写盘后补进清单再落一次。
        item["manifest"]["files"] = _collect_files(run_dir)
        manifest_module.write(item["manifest"], run_dir / "manifest.json")
    write_json_atomic(output / "runs.json", {"runs": records})

    failed = [item["label"] for item in results if not item.get("ok")]
    payload = {
        "schemaVersion": SCHEMA_VERSION,
        "command": f"{COMMAND}.run",
        "ok": not failed,
        "experimentId": matrix["experimentId"],
        "outputDir": str(output),
        "runs": [{"label": item["label"], "ok": item.get("ok")} for item in results],
    }
    if failed:
        payload["error"] = {"code": "run_failed", "message": f"failed runs: {', '.join(failed)}"}
    return _emit(payload, exit_code=0 if not failed else 1)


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
    """把每条 run 的结果整理成带 manifest 的记录（不写盘）。"""
    conditions = dict(matrix.get("conditions") or {})
    records: list[dict] = []
    for run, outcome in zip(matrix["runs"], results):
        label = str(run["label"])
        files = _collect_files(output / label)
        manifest = manifest_module.build(
            experiment_id=f"{matrix['experimentId']}-{label}",
            mode=str(run["mode"]),
            version=str(conditions.get("version", "")),
            image_digest=str(conditions.get("imageDigest", "")),
            params_sha256=str(run.get("paramsSha256", "")),
            manifest_sha256=str(run.get("manifestSha256", "")),
            load_params=dict(conditions.get("loadParams") or {}),
            node_budget=dict(conditions.get("nodeBudget") or {}),
            load_location=str(conditions.get("loadLocation", "")),
            files=files,
        )
        records.append({"label": label, "ok": bool(outcome.get("ok")),
                        "manifest": manifest, "result": outcome})
    return records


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
