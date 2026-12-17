"""query services 的参数与输出适配。"""
from collections.abc import Sequence
from pathlib import Path

from cli import output
from cli.services import views
from cli.services.runtime import Session, utc_now


def run(*, records_dirs: Sequence[Path] = ()) -> int:
    result = views.query_services(Session(), records_dirs=records_dirs)
    return output.success("query services", {**result, "observedAt": utc_now().isoformat()})
