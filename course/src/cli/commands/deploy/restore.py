"""执行数据恢复并保存操作前后的证据，供 restore 命令和平台验收共用。"""
from __future__ import annotations

from cli.services import probes, rollout, workloads

from . import DeployContext, command_run, status
from .probes import tools
from .operations import control


def restore_data(env: DeployContext) -> dict:
    env.check_lease()
    before = status.snapshot(env)
    env.save("restore-before", {"state": before})
    driver = control(env)
    probe = tools(env)
    result = workloads.reset_business_data(
        cluster=env.cluster, settings=env.settings, catalog=env.catalog(), check_write=env.check_lease,
        stop_controllers=lambda: rollout.stop_controllers(driver),
        reserve_fixed=lambda: rollout.reserve_fixed(driver),
        recorded=env.state(), record_phase=env.state,
        probes=workloads.RecoveryProbes(
            dynamodb_table_name=lambda: probes.dynamodb_table_name(probe),
            ensure_dynamodb_table=lambda: probes.ensure_dynamodb_table(probe),
            data_counts=lambda: probes.data_counts(probe),
            catalog_fingerprint=lambda: probes.catalog_fingerprint(probe),
        ),
    )
    env.save("restore-after", result)
    return dict(result)


def run() -> dict:
    return command_run("restore", lambda env: _run(env))


def _run(env: DeployContext) -> dict:
    with env.mutation():
        return restore_data(env)
