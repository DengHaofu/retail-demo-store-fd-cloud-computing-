"""只读查询入口。校验参数后创建会话，并为查询结果补充观测时间。"""
from collections.abc import Mapping, Sequence
from pathlib import Path

from cli import output
from cli.services import views
from cli.services.runtime import Session, utc_now
from cli.services.shared.events import parse_since


def _success(command: str, result: Mapping[str, object]) -> int:
    return output.success(command, {**result, "observedAt": utc_now().isoformat()})


def services(*, records_dirs: Sequence[Path] = ()) -> int:
    return _success("query services", views.query_services(Session(), records_dirs=records_dirs))


def pods(*, service: str) -> int:
    return _success("query pods", views.query_pods(Session(), service))


def events(*, since: str | None = None, service: str | None = None,
           records_dirs: Sequence[Path] = ()) -> int:
    if since:
        try:
            parse_since(since)
        except ValueError as error:
            return output.fail("events", stage="cli.query", message=str(error),
                               code="usage", exit_code=output.EXIT_USAGE)
    result = views.query_events(Session(), since=since, service=service, records_dirs=records_dirs)
    return _success("events", result)
