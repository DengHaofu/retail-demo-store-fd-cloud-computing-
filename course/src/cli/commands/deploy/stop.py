"""停止商城，保留所有业务数据。"""
from __future__ import annotations

from cli.services import workloads
from cli.services.rollout.modes import set_reservation, stop_controllers
from cli.services.state import INCOMPLETE_RESTORE_PHASES

from . import DeployContext, command_run, status
from .operations import control


def stop_workloads(env: DeployContext) -> dict:
    env.check_lease()
    before = status.snapshot(env)
    driver = control(env)
    stopped = workloads.stop_workloads(
        cluster=env.cluster, settings=env.settings, catalog=env.catalog(), check_write=env.check_lease,
        stop_controllers=lambda: stop_controllers(driver),
        reserve_fixed=lambda: set_reservation(driver, "fixed"),
    )
    recorded = env.state()
    result = {
        **stopped, "modeBefore": before["mode"], "state": recorded,
        "note": "Workloads scaled to 0 with the platform API (lease held, ownership checked). "
                "Namespace, Services, ConfigMaps, PVC/PV and the cluster are untouched. "
                "Resume with: python -B -m cli deploy fixed",
    }
    env.check_lease()
    # 停机不能解除未完成的数据恢复保护。保留原阶段、错误与商品指纹。
    if recorded.get("phase") in INCOMPLETE_RESTORE_PHASES:
        env.state(recorded["phase"], lastStopAt=result["checkedAt"])
    else:
        env.state("stopped", mode="fixed", error=None, lastStopAt=result["checkedAt"])
    env.save("result", result)
    return result


def run() -> dict:
    return command_run("stop", lambda env: _run(env))


def _run(env: DeployContext) -> dict:
    with env.mutation():
        return stop_workloads(env)
