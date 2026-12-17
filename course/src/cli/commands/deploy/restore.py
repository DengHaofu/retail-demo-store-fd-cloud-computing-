"""受控恢复命令和验收共享同一业务操作，保留操作前后证据。"""
from __future__ import annotations

from cli.services import workloads
from cli.services.rollout.modes import set_reservation, stop_controllers

from . import DeployContext, command_run, probes, status
from .operations import control


def restore_data(env: DeployContext) -> dict:
    env.check_lease()
    before = status.snapshot(env)
    env.save("restore-before", {"state": before})
    driver = control(env)
    result = workloads.reset_business_data(
        cluster=env.cluster, settings=env.settings, catalog=env.catalog(), check_write=env.check_lease,
        stop_controllers=lambda: stop_controllers(driver),
        reserve_fixed=lambda: set_reservation(driver, "fixed"),
        recorded=env.state(), record_phase=env.state,
        probes=workloads.RecoveryProbes(
            dynamodb_table_name=lambda: probes.dynamodb_table_name(env),
            ensure_dynamodb_table=lambda: probes.ensure_dynamodb_table(env),
            data_counts=lambda: probes.data_counts(env),
            catalog_fingerprint=lambda: probes.catalog_fingerprint(env),
        ),
    )
    env.save("restore-after", result)
    return dict(result)


def run() -> dict:
    return command_run("restore", lambda env: _run(env))


def _run(env: DeployContext) -> dict:
    with env.mutation():
        return restore_data(env)
