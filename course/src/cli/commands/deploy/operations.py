"""从命令上下文中提取配置、集群客户端和回调，供镜像准备、商城探针和部署服务使用。"""
from functools import cache, partial

from cli.services import images, probes, rollout, state

from . import DeployContext


def probe_tools(env: DeployContext) -> probes.ProbeTools:
    return probes.ProbeTools(
        cluster=env.cluster, namespace=env.namespace, forward=env.forward,
        save=env.save, write_text=env.write_text, check_lease=env.check_lease,
    )


def image_tools(env: DeployContext, *, controller_available: bool = True) -> images.ImageTools:
    return images.image_tools(
        env.settings, env.catalog().container_images, docker_run=env.docker_run, run_logged=env.run_logged,
        log=env.log, save=env.save, check_lease=env.check_lease, controller_available=controller_available,
    )


def control(env: DeployContext, tools: images.ImageTools | None = None) -> rollout.Control:
    return rollout.Control(
        cluster=env.cluster, namespace=env.namespace, control_plane=env.settings.control_plane,
        targets=env.settings.targets, params=cache(env.settings.params), check_lease=env.check_lease,
        save=env.save, tools=tools if tools is not None else image_tools(env),
    )


def deployment(env: DeployContext, tools: images.ImageTools | None = None) -> rollout.Rollout:
    return rollout.Rollout(
        control=control(env, tools), catalog=env.catalog(), validate_cluster=env.validate_cluster,
        ensure_namespace=env.ensure_namespace, ensure_table=partial(probes.ensure_dynamodb_table, probe_tools(env)),
        snapshot=partial(state.diagnostic_snapshot, env.cluster, env.settings, env.namespace, env.state),
        read_state=env.state, record_phase=env.state,
    )


def live_mode(env: DeployContext) -> str:
    return state.status_mode(rollout.live_mode(control(env)), env.state())


def metrics_available(env: DeployContext) -> bool:
    return rollout.metrics_available(control(env))
