"""`python -m cli` 命令分发：只解析参数并调用命令模块，不承载业务逻辑。"""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from cli import output
from cli.commands.deploy import MODES, deploy, status, workloads
from cli.commands.load import runner as load_runner
from cli.commands.observe import sampler
from cli.commands.query import handlers as query


def _removed_status_option(value: str) -> None:
    raise argparse.ArgumentTypeError(
        "只读就绪核验请用 python -m cli check，平台验收请用 python -m integration.runner --cases，"
        "详见 course/integration/README.md"
    )


def build_parser() -> argparse.ArgumentParser:
    """按 README 第 3 节命令表构造子命令与参数。"""
    parser = argparse.ArgumentParser(
        prog="python -m cli",
        description="实验平台 CLI",
    )
    commands = parser.add_subparsers(
        dest="command", required=True, metavar="<command>"
    )

    deploy_parser = commands.add_parser("deploy", help="安装商城或切换部署模式")
    deploy_parser.add_argument(
        "mode",
        nargs="?",
        choices=MODES,
        default="fixed",
        help="部署模式，缺省 fixed",
    )
    deploy_parser.add_argument(
        "--smoke", action="store_true", help="部署后执行一次真实购物验证"
    )
    deploy_parser.set_defaults(
        handler=lambda args: output.success("deploy", deploy.run(mode=args.mode, smoke=args.smoke))
    )

    stop_parser = commands.add_parser("stop", help="停止控制方并把业务副本缩到 0")
    stop_parser.set_defaults(handler=lambda args: output.success("stop", workloads.stop()))

    status_parser = commands.add_parser(
        "status", help="只读查看当前模式、副本与指标", allow_abbrev=False,
        description="只读查看运行快照。查询成功时返回 0，核验就绪状态请用 python -m cli check。",
    )
    # 两种旧用法都在解析时失败，避免旧脚本把一次成功查询当成验收通过。
    status_parser.add_argument("--check", "--checks", nargs="?", const="",
                               type=_removed_status_option, help=argparse.SUPPRESS)
    status_parser.set_defaults(handler=lambda args: output.success("status", status.status()))

    check_parser = commands.add_parser("check", help="只读核验当前环境是否就绪",
                                       description="只读核验当前环境是否就绪，未就绪时返回退出码 1")
    check_parser.set_defaults(handler=lambda args: output.success("check", status.check()))

    restore_parser = commands.add_parser("restore", help="清空业务数据并回到 fixed")
    restore_parser.set_defaults(handler=lambda args: output.success("restore", workloads.restore()))

    scale_parser = commands.add_parser("scale", help="仅 fixed 模式下调整单服务副本")
    scale_parser.add_argument("--service", required=True, help="已登记的业务服务名")
    scale_parser.add_argument("--replicas", required=True, type=int, help="目标副本数")
    scale_parser.set_defaults(
        handler=lambda args: output.success(
            "scale", workloads.scale(service=args.service, replicas=args.replicas)
        )
    )

    query_parser = commands.add_parser("query", help="只读查询")
    query_commands = query_parser.add_subparsers(
        dest="query_command", required=True, metavar="<query>"
    )
    services_parser = query_commands.add_parser("services", help="服务级视图")
    services_parser.add_argument(
        "--records-dir", action="append", type=Path, default=[],
        help="记录目录；可重复；不给则 window=null（不跨 run 取数）"
    )
    services_parser.set_defaults(
        handler=lambda args: query.services(records_dirs=args.records_dir)
    )
    pods_parser = query_commands.add_parser("pods", help="某服务的 Pod 明细")
    pods_parser.add_argument("--service", required=True, help="服务名")
    pods_parser.set_defaults(handler=lambda args: query.pods(service=args.service))

    events_parser = commands.add_parser("events", help="事件流查询")
    events_parser.add_argument("--since", help="时间窗口，例如 10m")
    events_parser.add_argument("--service", help="只查某个服务")
    events_parser.add_argument(
        "--records-dir", action="append", type=Path, default=[],
        help="记录目录；可重复；不给则只看集群实时事件"
    )
    events_parser.set_defaults(
        handler=lambda args: query.events(since=args.since, service=args.service,
                                          records_dirs=args.records_dir)
    )

    observe_parser = commands.add_parser("observe", help="前台采样并写记录")
    observe_parser.add_argument(
        "--records-dir", required=True, type=Path,
        help="记录目录；调用方显式指定，CLI 不感知实验编号"
    )
    observe_parser.add_argument("--duration", type=int, help="采样时长（秒，正整数）")
    observe_parser.set_defaults(
        handler=lambda args: sampler.run(
            records_dir=args.records_dir, duration=args.duration
        )
    )

    load_parser = commands.add_parser("load", help="压测")
    load_commands = load_parser.add_subparsers(
        dest="load_command", required=True, metavar="<load>"
    )
    load_run_parser = load_commands.add_parser("run", help="前台执行四阶段负载")
    load_run_parser.add_argument(
        "--plan", required=True, type=Path, help="负载计划路径"
    )
    load_run_parser.add_argument(
        "--records-dir", required=True, type=Path,
        help="记录目录；调用方显式指定，CLI 不感知实验编号"
    )
    load_run_parser.set_defaults(
        handler=lambda args: load_runner.run(plan=args.plan,
                                             records_dir=args.records_dir)
    )

    return parser


def _configure_streams() -> None:
    """固定 stdout / stderr 为 UTF-8，避免本地编码破坏 JSON 与帮助文本。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")


def _command_label(argv: Sequence[str]) -> str:
    if not argv:
        return "cli"
    if argv[0] in ("query", "load") and len(argv) > 1:
        return f"{argv[0]} {argv[1]}"
    return str(argv[0])


def main(argv: Sequence[str] | None = None) -> int:
    """解析 argv 并调用所选命令；未知命令由 argparse 以退出码 2 结束。"""
    _configure_streams()
    arguments = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(arguments)
    try:
        return int(args.handler(args))
    except Exception as error:
        print(str(error), file=sys.stderr)
        return output.fail(
            _command_label(arguments),
            stage=_command_label(arguments),
            message=str(error),
            code="runtime",
            exit_code=1,
            evidence=getattr(error, "evidence", None),
        )


if __name__ == "__main__":
    raise SystemExit(main())
