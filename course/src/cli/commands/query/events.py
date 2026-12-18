"""events 的参数与输出适配。非法时段在构造会话前拒绝。"""
from collections.abc import Sequence
from pathlib import Path

from cli import output
from cli.services import views
from cli.services.shared.events import parse_since
from cli.services.runtime import Session, utc_now

COMMAND = "events"
STAGE = "cli.query"


def run(*, since: str | None = None, service: str | None = None,
        records_dirs: Sequence[Path] = ()) -> int:
    if since:
        try:
            parse_since(since)
        except ValueError as error:
            return output.fail(COMMAND, stage=STAGE, message=str(error),
                               code="usage", exit_code=output.EXIT_USAGE)
    result = views.query_events(Session(), since=since, service=service, records_dirs=records_dirs)
    return output.success(COMMAND, {**result, "observedAt": utc_now().isoformat()})
