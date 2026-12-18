"""显式运行 T01 真实平台集成测试，保留未执行项目、首个错误和独立收尾结果。"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .platform import Platform


DEFAULT_CASES = ("budget", "ownership", "shared", "persistence", "hpa-catalog",
                 "hpa-carts", "restart", "restore")
OPTIONAL_CASES = ("restart-desktop", "autoscaler")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -B -m integration.runner", allow_abbrev=False,
        description="真实集成测试，会修改集群。须使用独占的开发环境和独立的部署记录。",
    )
    parser.add_argument("--confirm-namespace", required=True, metavar="dev-NAME",
                        help="确认已就绪的 fixed 商城命名空间，必须与当前测试配置一致")
    parser.add_argument("--cases", help=f"逗号分隔，默认 {','.join(DEFAULT_CASES)}。"
                        f"{'、'.join(OPTIONAL_CASES)} 只能单独执行")
    parser.add_argument("--allow-restore", action="store_true", help="允许 restore 场景清空业务数据")
    parser.add_argument("--allow-restart", action="store_true", help="允许所选场景重启整个集群或 Docker Desktop")
    args = parser.parse_args(argv)
    cases = DEFAULT_CASES if args.cases is None else tuple(name.strip() for name in args.cases.split(","))
    if any(not name or name not in DEFAULT_CASES + OPTIONAL_CASES for name in cases):
        parser.error("--cases 包含空项或未知场景")
    if len(cases) != len(set(cases)):
        parser.error("--cases 不允许重复选择")
    if len(cases) != 1 and set(cases).intersection(OPTIONAL_CASES):
        parser.error("autoscaler 和 restart-desktop 均须单独运行")
    if set(cases).intersection({"restart", "restart-desktop"}) and not args.allow_restart:
        parser.error("重启场景必须显式指定 --allow-restart")
    if "restore" in cases and not args.allow_restore:
        parser.error("清空业务数据必须显式指定 --allow-restore")
    args.cases = cases
    return args


def _report(args: argparse.Namespace) -> dict:
    return {
        "passed": False, "namespace": args.confirm_namespace, "selected": list(args.cases),
        "completed": [], "failed": [], "notRun": list(args.cases), "checks": {}, "cleanupErrors": [],
    }


def _failure(report: dict, stage: str, error: BaseException) -> None:
    message = str(error) or type(error).__name__
    if "error" in report:
        report["cleanupErrors"].append(f"{stage}: {message}")
    else:
        report["error"] = {"stage": stage, "message": message}
    report["cleanupErrors"].extend(getattr(error, "__notes__", []))


def execute(env: Platform, report: dict, run_case: Callable[[Platform, str], dict]) -> None:
    """只有起始条件通过后才进入场景。收尾只读复核，不自动切换模式或清空数据。"""
    report["initialState"] = env.verify_fixed()
    try:
        for name in report["selected"]:
            env.log(f"Integration: {name}")
            report["notRun"].remove(name)
            try:
                result = run_case(env, name)
                if result.get("passed") is not True:
                    raise RuntimeError(result.get("error") or f"{name} failed")
                report["checks"][name] = result
                report["completed"].append(name)
            except (Exception, KeyboardInterrupt) as error:
                _failure(report, name, error)
                report["checks"][name] = {"passed": False, "error": report["error"]["message"]}
                report["failed"].append(name)
                for command in ("status", "events"):
                    try:
                        env.cli(command)
                    except Exception as diagnostic:
                        report.setdefault("diagnosticErrors", []).append(str(diagnostic))
                break
            finally:
                env.save(f"case-{name}", report["checks"][name])
    finally:
        try:
            report["finalState"] = env.verify_fixed()
        except (Exception, KeyboardInterrupt) as cleanup:
            _failure(report, "final", cleanup)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    report = _report(args)
    # --help 和参数错误不依赖任何集群配置，也不初始化会话。
    try:
        from cli.services.runtime import utc_now
        from cli.services.shared.settings import REPO_ROOT, ProjectSettings
        from lib.storage import write_json_atomic
        from .platform import open_platform
        from .scenarios import run_case

        settings = ProjectSettings()
        stamp = utc_now().strftime("%Y%m%dT%H%M%S%fZ")
        evidence = settings.resolve(settings.local["evidenceDir"]) / f"{stamp}-integration"
        report["evidence"] = str(evidence.relative_to(REPO_ROOT))
        evidence.mkdir(parents=True)
        try:
            with open_platform(settings, args.confirm_namespace, evidence) as env:
                execute(env, report, run_case)
        except (Exception, KeyboardInterrupt) as error:
            _failure(report, "execution" if "initialState" in report else "preflight", error)
        report["passed"] = ("error" not in report and not report["cleanupErrors"]
                            and report["completed"] == report["selected"] and "finalState" in report)
        write_json_atomic(evidence / "result.json", report)
    except (Exception, KeyboardInterrupt) as error:
        _failure(report, "runner", error)
        report["passed"] = False
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
