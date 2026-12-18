"""为商城探针提供集群客户端、命名空间和回调。探针通过回调转发端口、保存证据和检查操作锁。"""
from __future__ import annotations

from cli.services import probes

from . import DeployContext


def tools(env: DeployContext) -> probes.ProbeTools:
    return probes.ProbeTools(
        cluster=env.cluster, namespace=env.namespace, forward=env.forward,
        save=env.save, write_text=env.write_text, check_lease=env.check_lease,
    )
