"""query pods 的参数与输出适配。"""
from cli import output
from cli.services import views
from cli.services.runtime import Session, utc_now


def run(*, service: str) -> int:
    result = views.query_pods(Session(), service)
    return output.success("query pods", {**result, "observedAt": utc_now().isoformat()})
