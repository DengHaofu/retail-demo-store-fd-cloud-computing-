"""向部署能力分配本次操作所需的配置、传输和回调。"""
from functools import cache

from cli.services import images, rollout
from cli.services.rollout import modes
from cli.services.state import status_mode

from . import DeployContext, probes, status


def control(env: DeployContext) -> modes.Control:
    tools = images.ImageTools(
        cluster_config=env.cluster_config, control_plane=env.control_plane,
        metrics_config=env.metrics_config, image_lock_path=env.image_lock_path,
        kind_binary=env.kind_binary, container_images=env.container_images,
        resolve=env.resolve, docker_run=env.docker_run, kind_load=env.kind_load,
        run_logged=env.run_logged, log=env.log, save=env.save, check_lease=env.check_lease,
    )
    return modes.Control(
        cluster=env.cluster, namespace=env.namespace, control_plane=env.control_plane,
        targets=env.targets, params=cache(env.params), check_lease=env.check_lease,
        save=env.save, tools=tools,
    )


def deployment(env: DeployContext) -> rollout.Rollout:
    return rollout.Rollout(
        control=control(env), catalog=env.catalog(), validate_cluster=env.validate_cluster,
        ensure_namespace=env.ensure_namespace, ensure_table=lambda: probes.ensure_dynamodb_table(env),
        snapshot=lambda: status.snapshot(env), state=env.state,
    )


def live_mode(env: DeployContext) -> str:
    return status_mode(modes.live_mode(control(env)), env.state())


def metrics_available(env: DeployContext) -> bool:
    return modes.metrics_available(control(env))
