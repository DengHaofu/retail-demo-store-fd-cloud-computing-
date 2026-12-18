"""手动伸缩、停机与数据恢复。独立命令持锁执行，验收复用已持锁的操作。"""
from __future__ import annotations

from collections.abc import Callable

from cli.services import probes, rollout, workloads as workload_service

from . import DeployContext, command_run, status
from .operations import control, probe_tools


def _run_mutation(command: str, operation: Callable[[DeployContext], dict]) -> dict:
    def execute(env: DeployContext) -> dict:
        with env.mutation():
            return operation(env)

    return command_run(command, execute)


def scale(*, service: str, replicas: int) -> dict:
    return _run_mutation("scale", lambda env: scale_service(env, service, replicas))


def stop() -> dict:
    return _run_mutation("stop", stop_workloads)


def restore() -> dict:
    return _run_mutation("restore", restore_data)


def scale_service(env: DeployContext, service: str, replicas: int) -> dict:
    scaled = workload_service.scale_service(
        service, replicas, cluster=env.cluster, settings=env.settings, catalog=env.catalog(),
        check_write=env.check_lease, recorded=env.state(),
        on_trigger=lambda trigger: env.save("scale-trigger", trigger),
    )
    result = {**scaled, "evidence": env.evidence_rel()}
    env.save("result", result)
    return result


def stop_workloads(env: DeployContext) -> dict:
    env.check_lease()
    before = status.snapshot(env)
    driver = control(env)
    stopped = workload_service.stop_workloads(
        cluster=env.cluster, settings=env.settings, catalog=env.catalog(), check_write=env.check_lease,
        stop_controllers=lambda: rollout.stop_controllers(driver),
        reserve_fixed=lambda: rollout.reserve_fixed(driver),
        read_state=env.state, record_phase=env.state,
    )
    result = {
        **stopped, "modeBefore": before["mode"],
        "note": "Workloads scaled to 0 with the platform API (lease held, ownership checked). "
                "Namespace, Services, ConfigMaps, PVC/PV and the cluster are untouched. "
                "Resume with: python -B -m cli deploy fixed",
    }
    env.save("result", result)
    return result


def restore_data(env: DeployContext) -> dict:
    env.check_lease()
    before = status.snapshot(env)
    env.save("restore-before", {"state": before})
    driver = control(env)
    probe = probe_tools(env)
    result = workload_service.reset_business_data(
        cluster=env.cluster, settings=env.settings, catalog=env.catalog(), check_write=env.check_lease,
        stop_controllers=lambda: rollout.stop_controllers(driver),
        reserve_fixed=lambda: rollout.reserve_fixed(driver),
        recorded=env.state(), record_phase=env.state,
        probes=workload_service.RecoveryProbes(
            dynamodb_table_name=lambda: probes.dynamodb_table_name(probe),
            ensure_dynamodb_table=lambda: probes.ensure_dynamodb_table(probe),
            data_counts=lambda: probes.data_counts(probe),
            catalog_fingerprint=lambda: probes.catalog_fingerprint(probe),
        ),
    )
    env.save("restore-after", result)
    return dict(result)
