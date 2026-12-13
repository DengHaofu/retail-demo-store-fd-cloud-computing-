"""批量评测的矩阵、调用与重跑接口。

只用 subprocess 调 ``python -m cli ...``，读 JSON 不解析日志；不 import
cli/autoscaler；不访问集群、不改副本。每条实验是一次子进程，参数、退出码与
证据路径都从 CLI 的 stdout JSON 读取，不猜文件位置。

子进程由本层持有，不依赖 PID 文件；``stop_event`` 触发时终止当前子进程并停止
后续实验，已产生的记录保留。
"""
from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from threading import Event

#: CLI 契约退出码（见 ``cli/output.py``）：0 成功、1 运行失败、2 用法错误。
EXIT_OK = 0
EXIT_USAGE = 2

#: 矩阵必填字段；``mode`` 属于每条 run，不在顶层。
MATRIX_FIELDS: tuple[str, ...] = ("experimentId", "runs")


class MatrixError(ValueError):
    """矩阵文件缺失、结构非法或与 manifest 字段对不上。"""


def load_matrix(path: Path) -> Mapping[str, object]:
    """读取并校验实验矩阵 JSON（只读文件，不调用子进程）。

    矩阵结构::

        {
          "experimentId": "E01",
          "conditions": {          # 三组共用，写入每组的 manifest
            "version": "v1.6.3",
            "imageDigest": "sha256:...",
            "loadParams": {...},
            "nodeBudget": {...},
            "loadLocation": "pod/checkout-xxx"
          },
          "runs": [
            {"label": "B0", "mode": "fixed", "paramsSha256": "...",
             "manifestSha256": "...", "plan": "plans/b0.json"},
            ...
          ]
        }
    """
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise MatrixError(f"Missing matrix file: {target}") from error
    except OSError as error:
        raise MatrixError(f"Cannot read matrix file: {target}: {error}") from error
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise MatrixError(f"Invalid JSON in {target}: {error}") from error
    if not isinstance(data, dict):
        raise MatrixError(f"Matrix must be a JSON object: {target}")
    missing = [field for field in MATRIX_FIELDS if field not in data]
    if missing:
        raise MatrixError(f"{target}: missing fields: {', '.join(missing)}")
    for field in ("experimentId",):
        value = data[field]
        if not isinstance(value, str) or not value.strip():
            raise MatrixError(f"{field}: expected a non-empty string, got {value!r}")
    conditions = data.get("conditions")
    if not isinstance(conditions, Mapping):
        raise MatrixError("conditions: expected a JSON object")
    runs = data["runs"]
    if not isinstance(runs, list) or not runs:
        raise MatrixError("runs: expected a non-empty list")
    labels: list[str] = []
    for index, run in enumerate(runs):
        where = f"runs[{index}]"
        if not isinstance(run, Mapping):
            raise MatrixError(f"{where}: expected a JSON object")
        for field in ("label", "mode"):
            value = run.get(field)
            if not isinstance(value, str) or not value.strip():
                raise MatrixError(f"{where}.{field}: expected a non-empty string")
        label = str(run["label"])
        if label in labels:
            raise MatrixError(f"{where}.label: duplicate label {label!r}")
        labels.append(label)
        for field in ("paramsSha256", "manifestSha256"):
            value = run.get(field)
            if not isinstance(value, str) or not value.strip():
                raise MatrixError(f"{where}.{field}: expected a non-empty string")
    return data


def invoke_cli(
    argv: Sequence[str],
    *,
    timeout: float,
    cwd: Path | None = None,
    stop_event: Event | None = None,
) -> Mapping[str, object]:
    """执行一条 CLI 命令并返回其 JSON 结果。

    ``argv`` 是 ``python -m cli`` 之后的参数，例如 ``("query", "services")``。
    stdout 必须是单个合法 JSON 对象；退出码非 0、超时、无法解析都返回结构化
    失败（``ok=False`` 且带 ``error``），不解析日志、不抛异常。

    返回值始终带 ``exitCode``、``argv``、``stdout``（解析成功时）与
    ``error``（失败时），调用方据 ``ok`` 判断。
    """
    command = [sys.executable, "-B", "-m", "cli", *[str(item) for item in argv]]
    result: dict[str, object] = {"argv": list(argv)}
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result.update({"ok": False, "exitCode": None,
                       "error": {"code": "timeout",
                                 "message": f"CLI timed out after {timeout:g}s"}})
        return result
    except OSError as error:
        result.update({"ok": False, "exitCode": None,
                       "error": {"code": "spawn_failed", "message": str(error)}})
        return result

    result["exitCode"] = completed.returncode
    if completed.stderr.strip():
        # 日志只作为诊断上下文保留，不参与判定。
        result["stderrTail"] = completed.stderr.strip().splitlines()[-20:]
    payload = _parse_single_json(completed.stdout)
    if payload is None:
        result.update({"ok": False,
                       "error": {"code": "invalid_stdout",
                                 "message": "stdout is not a single JSON object"}})
        return result
    result["stdout"] = payload
    ok = completed.returncode == EXIT_OK and payload.get("ok") is True
    result["ok"] = ok
    if not ok:
        error = payload.get("error")
        if isinstance(error, Mapping):
            result["error"] = dict(error)
        elif completed.returncode == EXIT_USAGE:
            result["error"] = {"code": "usage", "message": "CLI reported usage error"}
        else:
            result["error"] = {"code": "cli_failed",
                               "message": f"CLI exited with {completed.returncode}"}
    return result


def run_matrix(
    matrix: Mapping[str, object],
    *,
    stop_event: Event,
    output_dir: Path | None = None,
    cwd: Path | None = None,
    timeout: float = 3600.0,
    retries: int = 0,
) -> Sequence[Mapping[str, object]]:
    """按矩阵串行执行实验并汇总每条结果。

    每条 run 的执行顺序：``deploy <mode>`` → ``load run``。失败按 ``retries``
    重试同一 run；``stop_event`` 置位后不再开始新的 run，并终止在途子进程。

    ``recordsDir`` 缺省时取 ``<output_dir>/<label>/records``，让 CLI 的记录目录
    直接落在归档位置（README 第 6 节：records 即单次 run 的 ``--records-dir``）。
    返回每条 run 的汇总记录，带 ``label``、``steps`` 与最终 ``ok``。
    """
    runs = matrix.get("runs")
    if not isinstance(runs, list):
        raise MatrixError("runs: expected a list")
    results: list[dict[str, object]] = []
    for run in runs:
        if stop_event.is_set():
            results.append({"label": run.get("label"), "ok": False,
                            "error": {"code": "cancelled",
                                      "message": "stop requested before run started"}})
            continue
        results.append(_run_once(run, matrix, stop_event=stop_event,
                                 output_dir=output_dir, cwd=cwd,
                                 timeout=timeout, retries=retries))
    return results


def _run_once(
    run: Mapping[str, object],
    matrix: Mapping[str, object],
    *,
    stop_event: Event,
    output_dir: Path | None,
    cwd: Path | None,
    timeout: float,
    retries: int,
) -> dict[str, object]:
    """执行一条 run：部署目标模式，再按计划压测；失败按 retries 重试。"""
    label = str(run.get("label"))
    records_dir = _records_dir(run, label, output_dir)
    if records_dir is None:
        return {"label": label, "ok": False,
                "error": {"code": "invalid_matrix",
                          "message": "runs[].recordsDir is required without --output-dir"}}
    attempt = 0
    last: dict[str, object] = {}
    while attempt <= retries:
        if stop_event.is_set():
            return {"label": label, "ok": False, "attempts": attempt,
                    "error": {"code": "cancelled", "message": "stop requested"}}
        steps: list[dict[str, object]] = []
        deploy = invoke_cli(("deploy", str(run["mode"])), timeout=timeout,
                            cwd=cwd, stop_event=stop_event)
        steps.append({"step": "deploy", **deploy})
        if not deploy.get("ok"):
            last = {"label": label, "ok": False, "attempts": attempt + 1,
                    "steps": steps, "error": deploy.get("error")}
            attempt += 1
            continue
        plan = run.get("plan")
        if isinstance(plan, str) and plan.strip():
            load = invoke_cli(("load", "run", "--plan", plan,
                               "--records-dir", records_dir),
                              timeout=timeout, cwd=cwd, stop_event=stop_event)
            steps.append({"step": "load", **load})
            if not load.get("ok"):
                last = {"label": label, "ok": False, "attempts": attempt + 1,
                        "steps": steps, "error": load.get("error")}
                attempt += 1
                continue
        return {"label": label, "ok": True, "attempts": attempt + 1,
                "mode": run["mode"], "recordsDir": records_dir,
                "steps": steps}
    return last


def _records_dir(
    run: Mapping[str, object],
    label: str,
    output_dir: Path | None,
) -> str | None:
    """确定该 run 的 CLI 记录目录：矩阵显式给出优先，否则落在归档目录下。"""
    explicit = run.get("recordsDir")
    if isinstance(explicit, str) and explicit.strip():
        return explicit
    if output_dir is None:
        return None
    return str(Path(output_dir) / label / "records")


def _parse_single_json(text: str) -> Mapping[str, object] | None:
    """把 stdout 解析成单个 JSON 对象；多余内容或非对象返回 None。"""
    stripped = text.strip()
    if not stripped:
        return None
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, Mapping) else None
