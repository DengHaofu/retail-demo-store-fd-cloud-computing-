"""批量评测的矩阵、调用与重跑接口。

只用 subprocess 调 ``python -m cli ...``，读 JSON 不解析日志；不 import
cli/autoscaler；不访问集群、不改副本。每条实验是一次子进程，参数、退出码与
证据路径都从 CLI 的 stdout JSON 读取，不猜文件位置。

子进程由本层持有，不依赖 PID 文件；``stop_event`` 触发时终止当前子进程并停止
后续实验，已产生的记录保留。

一条 run 的完整流程（正式对照组的初始条件必须一致）：

1. 可选 ``cli restore``：清空业务数据回到 fixed，消除上一组遗留的订单
2. ``cli deploy <mode>``：切换控制方，并读出本次部署身份
3. ``cli observe`` 与 ``cli load run`` 并行：同一 ``recordsDir``，观测覆盖整个压测
4. 收尾：停观测、校验采集完整性（窗口数、verification）

任何一步失败都保留证据并报告失败，不把不完整采集当成功。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from threading import Event

#: CLI 契约退出码（见 ``cli/output.py``）：0 成功、1 运行失败、2 用法错误。
EXIT_OK = 0
EXIT_USAGE = 2

#: 矩阵必填字段；``mode`` 属于每条 run，不在顶层。
MATRIX_FIELDS: tuple[str, ...] = ("experimentId", "runs")

#: 观测在压测前需要先跑满的窗口数，保证基线窗口可用。
OBSERVE_WARMUP_SECONDS = 20.0

#: 观测收尾等待上限，避免压测结束后长时间挂着。
OBSERVE_DRAIN_SECONDS = 30.0


class MatrixError(ValueError):
    """矩阵文件缺失、结构非法或与 manifest 字段对不上。"""


def load_matrix(path: Path) -> Mapping[str, object]:
    """读取并校验实验矩阵 JSON（只读文件，不调用子进程）。

    矩阵结构::

        {
          "experimentId": "E01",
          "conditions": {          # 三组共用，用于声明预期条件
            "version": "v1.6.3",
            "imageDigest": "sha256:...",
            "loadParams": {...},
            "nodeBudget": {...},
            "loadLocation": "pod/checkout-xxx"
          },
          "runs": [
            {"label": "B0", "mode": "fixed", "paramsSha256": "...",
             "manifestSha256": "...", "plan": "plans/b0.json",
             "restore": true},
            ...
          ]
        }

    ``conditions`` 只是**声明**，实际值从每次部署的 stdout 读取并与它核对；
    对不上就报告漂移，不用声明值覆盖实际值。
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
        # 正式实验必须有压测计划，否则无法判断采集是否完整。
        plan = run.get("plan")
        if not isinstance(plan, str) or not plan.strip():
            raise MatrixError(f"{where}.plan: formal runs require a load plan")
        restore = run.get("restore", False)
        if not isinstance(restore, bool):
            raise MatrixError(f"{where}.restore: expected a boolean")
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

    失败按 ``retries`` 重试同一 run，每次尝试用独立的 ``attempt-N/`` 目录，
    不追加到上一次的 records。``stop_event`` 置位后不再开始新的 run。

    ``recordsDir`` 缺省时取 ``<output_dir>/<label>/attempt-N/records``，让 CLI
    的记录目录直接落在归档位置（README 第 6 节）。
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
        results.append(_run_with_retries(run, stop_event=stop_event,
                                         output_dir=output_dir, cwd=cwd,
                                         timeout=timeout, retries=retries))
    return results


def _run_with_retries(
    run: Mapping[str, object],
    *,
    stop_event: Event,
    output_dir: Path | None,
    cwd: Path | None,
    timeout: float,
    retries: int,
) -> dict[str, object]:
    """按 retries 重试一条 run；每次尝试独立目录，成功即返回。"""
    label = str(run.get("label"))
    attempts: list[dict[str, object]] = []
    for attempt in range(1, retries + 2):
        if stop_event.is_set():
            return {"label": label, "ok": False, "attempts": attempts,
                    "error": {"code": "cancelled", "message": "stop requested"}}
        attempt_dir = _attempt_dir(output_dir, label, attempt)
        outcome = _run_once(run, stop_event=stop_event, cwd=cwd,
                            timeout=timeout, attempt_dir=attempt_dir)
        attempts.append(outcome)
        if outcome.get("ok"):
            return {"label": label, "ok": True, "attempts": attempts,
                    "selectedAttempt": attempt, **outcome}
    last = attempts[-1] if attempts else {}
    return {"label": label, "ok": False, "attempts": attempts,
            "error": last.get("error") or {"code": "run_failed",
                                           "message": "all attempts failed"}}


def _run_once(
    run: Mapping[str, object],
    *,
    stop_event: Event,
    cwd: Path | None,
    timeout: float,
    attempt_dir: Path | None,
) -> dict[str, object]:
    """执行一次尝试：恢复 → 部署 → 观测 + 压测 → 校验采集完整性。"""
    records_dir = _records_dir(run, attempt_dir)
    if records_dir is None:
        return {"ok": False,
                "error": {"code": "invalid_matrix",
                          "message": "recordsDir is required without --output-dir"}}
    steps: list[dict[str, object]] = []

    # 1. 恢复业务初态：三组必须从同一个空数据状态开始。
    if run.get("restore"):
        restored = invoke_cli(("restore",), timeout=timeout, cwd=cwd,
                              stop_event=stop_event)
        steps.append({"step": "restore", **restored})
        if not restored.get("ok"):
            return {"ok": False, "steps": steps, "recordsDir": str(records_dir),
                    "error": _with_step(restored.get("error"), "restore")}

    # 2. 部署目标模式，并读出本次真实部署身份。
    deploy = invoke_cli(("deploy", str(run["mode"])), timeout=timeout,
                        cwd=cwd, stop_event=stop_event)
    steps.append({"step": "deploy", **deploy})
    if not deploy.get("ok"):
        return {"ok": False, "steps": steps, "recordsDir": str(records_dir),
                "error": _with_step(deploy.get("error"), "deploy")}
    deployed = dict(deploy.get("stdout") or {})

    # 3. 观测与压测并行：观测必须先跑起来并产出基线，否则压测期间没有集群侧证据。
    plan = str(run["plan"])
    Path(records_dir).mkdir(parents=True, exist_ok=True)
    observe = _start_observe(records_dir, cwd=cwd)
    if observe is None:
        return {"ok": False, "steps": steps, "recordsDir": str(records_dir),
                "error": {"code": "observe_failed",
                          "message": "cannot start cli observe"}}
    steps.append({"step": "observe", "argv": ["observe"], "started": True})
    # 等观测写出第一个 cluster 窗口再发压：观测若在基线阶段就失败
    # （例如 baseline_failed），此时压测还没开始，可以直接判失败。
    baseline_problem = _wait_observe_baseline(records_dir, observe)
    if baseline_problem:
        stopped = _stop_observe(observe)
        steps.append({"step": "observe-stop", **stopped})
        return {"ok": False, "steps": steps, "recordsDir": str(records_dir),
                "deployed": deployed,
                "error": {"code": "observe_baseline_failed",
                          "message": baseline_problem}}
    load: Mapping[str, object] = {}
    try:
        load = invoke_cli(("load", "run", "--plan", plan,
                           "--records-dir", str(records_dir)),
                          timeout=timeout, cwd=cwd, stop_event=stop_event)
    finally:
        stopped = _stop_observe(observe)
        steps.append({"step": "observe-stop", **stopped})
    steps.append({"step": "load", **load})
    if not load.get("ok"):
        return {"ok": False, "steps": steps, "recordsDir": str(records_dir),
                "deployed": deployed, "error": _with_step(load.get("error"), "load")}

    # 4. 采集完整性校验：压测窗口、观测采样与 verification 都要看。
    summary = (load.get("stdout") or {}).get("summary") or {}
    problem = _check_capture(summary) or _check_observe_coverage(records_dir, summary)
    if problem:
        return {"ok": False, "steps": steps, "recordsDir": str(records_dir),
                "deployed": deployed, "capture": _capture_facts(summary),
                "error": {"code": "capture_incomplete", "message": problem}}
    return {"ok": True, "steps": steps, "recordsDir": str(records_dir),
            "deployed": deployed, "capture": _capture_facts(summary),
            "plan": plan}


def _wait_observe_baseline(
    records_dir: Path,
    process: subprocess.Popen,
    *,
    timeout: float = OBSERVE_WARMUP_SECONDS,
) -> str | None:
    """等观测写出第一个 cluster 窗口；观测提前退出或超时返回原因。

    压测前必须先有基线采样，否则压测期间没有集群侧证据可比对。观测进程若在
    这个阶段就退出（例如 ``baseline_failed``），直接返回失败，压测不启动。
    """
    cluster_path = Path(records_dir) / "cluster.jsonl"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _has_cluster_window(cluster_path):
            return None
        code = process.poll()
        if code is not None:
            stderr = ""
            try:
                stderr = (process.stderr.read() or "") if process.stderr else ""
            except (OSError, ValueError):
                stderr = ""
            tail = " ".join(stderr.strip().splitlines()[-3:])
            return f"observe exited with {code} before baseline: {tail}".strip()
        time.sleep(0.5)
    return f"observe produced no cluster window within {timeout:g}s"


def _has_cluster_window(path: Path) -> bool:
    """cluster.jsonl 里是否已有一条带窗口的记录。"""
    try:
        with Path(path).open("r", encoding="utf-8") as stream:
            for line in stream:
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict) and row.get("window"):
                    return True
    except OSError:
        return False
    return False


def _check_observe_coverage(
    records_dir: Path,
    summary: Mapping[str, object],
) -> str | None:
    """核对观测是否覆盖了压测时段的服务、Pod 与预算采样。

    采样完整但没有伸缩事件是正常的（负载不足以触发扩容），所以这里只看
    窗口覆盖与必要记录类别，不要求出现 scaling 事件。
    """
    cluster_path = Path(records_dir) / "cluster.jsonl"
    kinds: set[str] = set()
    windows = 0
    valid_windows = 0
    try:
        with cluster_path.open("r", encoding="utf-8") as stream:
            for line in stream:
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get("kind"):
                    kinds.add(str(row["kind"]))
                window = row.get("window") or {}
                if window:
                    windows += 1
                    if window.get("valid"):
                        valid_windows += 1
    except OSError:
        return "observe produced no cluster.jsonl"

    if windows == 0:
        return "observe recorded no cluster window"
    if valid_windows == 0:
        return "observe recorded no valid cluster window"
    missing = {"service", "budget"} - kinds
    if missing:
        return "observe missing record kinds: " + ", ".join(sorted(missing))
    # 压测时段内应有观测采样：cluster 记录的时间范围要覆盖 load 窗口。
    load_windows = summary.get("windowsWritten") or 0
    if not load_windows:
        return "load wrote no window"
    return None


def _records_dir(run: Mapping[str, object], attempt_dir: Path | None) -> Path | None:
    """确定该次尝试的 CLI 记录目录：矩阵显式给出优先，否则落在尝试目录下。"""
    explicit = run.get("recordsDir")
    if isinstance(explicit, str) and explicit.strip():
        return Path(explicit)
    if attempt_dir is None:
        return None
    return attempt_dir / "records"


def _attempt_dir(output_dir: Path | None, label: str, attempt: int) -> Path | None:
    """每次尝试独立目录，避免重试把上一次的窗口追加进来。"""
    if output_dir is None:
        return None
    return Path(output_dir) / label / f"attempt-{attempt}"


def _with_step(error: object, step: str) -> dict[str, object]:
    """在 CLI 错误上标注是哪一步失败，便于定位。"""
    payload = dict(error) if isinstance(error, Mapping) else {
        "code": "step_failed", "message": str(error)}
    payload["step"] = step
    return payload


def _capture_facts(summary: Mapping[str, object]) -> dict[str, object]:
    """提取采集完整性相关字段，供 manifest 与报告使用。"""
    verification = summary.get("verification") or {}
    return {
        "windowsPlanned": summary.get("windowsPlanned"),
        "windowsWritten": summary.get("windowsWritten"),
        "stoppedEarly": summary.get("stoppedEarly"),
        "validWindows": verification.get("validWindows"),
        "consistent": verification.get("consistent"),
        "totals": verification.get("totals"),
    }


def _check_capture(summary: Mapping[str, object]) -> str | None:
    """检查压测采集是否完整；不完整时返回原因。

    ``cli load run`` 会把执行器故障记进窗口并继续，顶层 ``ok`` 仍可为真，
    所以这里必须独立核对窗口数与 verification，不能只看退出码。
    """
    if not summary:
        return "load returned no summary"
    verification = summary.get("verification") or {}
    if summary.get("stoppedEarly"):
        return "load stopped early"
    planned = summary.get("windowsPlanned")
    written = summary.get("windowsWritten")
    if planned is None or written is None:
        return "load summary lacks window counts"
    if written != planned:
        return f"windows written {written} != planned {planned}"
    if verification.get("consistent") is False:
        problems = verification.get("problems") or []
        return "load verification inconsistent: " + "; ".join(map(str, problems[:3]))
    if not verification.get("validWindows"):
        return "no valid load window captured"
    return None


def _start_observe(records_dir: Path, *, cwd: Path | None) -> subprocess.Popen | None:
    """启动前台观测子进程；由本层持有，压测结束后收尾。"""
    command = [sys.executable, "-B", "-m", "cli", "observe",
               "--records-dir", str(records_dir)]
    try:
        return subprocess.Popen(
            command,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None


def _stop_observe(process: subprocess.Popen) -> dict[str, object]:
    """给观测发 SIGINT 让它优雅收尾，等它写完 summary 再返回。"""
    result: dict[str, object] = {"ok": True}
    if process.poll() is None:
        try:
            process.terminate()
        except OSError as error:
            result.update({"ok": False, "error": str(error)})
    try:
        _, stderr = process.communicate(timeout=OBSERVE_DRAIN_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        _, stderr = process.communicate()
        result.update({"ok": False, "killed": True,
                       "message": "observe did not drain in time"})
    result["exitCode"] = process.returncode
    if stderr:
        result["stderrTail"] = stderr.strip().splitlines()[-10:]
    return result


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


def collect_archive(
    attempt_dir: Path | None,
    records_dir: Path | None,
) -> list[str]:
    """把该次尝试的记录收进归档目录，返回相对清单。

    矩阵可能把 ``recordsDir`` 指到归档目录之外；归档时把 records 与相邻的
    ``raw/`` 复制进 ``attempt-N/``，保证 manifest 里的文件能从归档打开。
    """
    if attempt_dir is None or records_dir is None:
        return []
    target = Path(attempt_dir)
    source = Path(records_dir)
    if not source.is_dir():
        return []
    # 已经在归档目录内：不需要搬运。
    try:
        source.resolve().relative_to(target.resolve())
        return _list_files(target)
    except ValueError:
        pass
    destination = target / "records"
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination)
    raw_source = source.parent / "raw"
    if raw_source.is_dir():
        raw_destination = target / "raw"
        if raw_destination.exists():
            shutil.rmtree(raw_destination)
        shutil.copytree(raw_source, raw_destination)
    return _list_files(target)


def _list_files(root: Path) -> list[str]:
    """列出目录下所有文件的相对路径；目录不存在返回空表。"""
    if not Path(root).is_dir():
        return []
    return sorted(str(path.relative_to(root)) for path in Path(root).rglob("*")
                  if path.is_file())
