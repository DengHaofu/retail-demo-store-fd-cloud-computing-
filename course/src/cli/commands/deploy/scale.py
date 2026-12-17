"""已持有 Lease 时将手动伸缩的触发证据写入本次命令目录。"""
from __future__ import annotations

from cli.services import workloads

from . import DeployContext, command_run


def scale_service(env: DeployContext, service: str, replicas: int) -> dict:
    scaled = workloads.scale_service(
        service, replicas, cluster=env.cluster, settings=env.settings, catalog=env.catalog(),
        check_write=env.check_lease, recorded=env.state(),
        on_trigger=lambda trigger: env.save("scale-trigger", trigger),
    )
    result = {**scaled, "evidence": env.evidence_rel()}
    env.save("result", result)
    return result


def run(*, service: str, replicas: int) -> dict:
    return command_run("scale", lambda env: _run(env, service=service, replicas=replicas))


def _run(env: DeployContext, *, service: str, replicas: int) -> dict:
    with env.mutation():
        return scale_service(env, service, replicas)
