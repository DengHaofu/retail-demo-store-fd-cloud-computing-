"""为商城探针装配当前部署的集群、端口转发、证据和锁检查。"""
from __future__ import annotations

from cli.services import probes

from . import DeployContext


def _tools(env: DeployContext) -> probes.ProbeTools:
    return probes.ProbeTools(
        cluster=env.cluster, namespace=env.namespace, forward=env.forward,
        save=env.save, write_text=env.write_text, check_lease=env.check_lease,
    )


def service_http(env: DeployContext, url: str, method: str = "GET", body=None, headers=None,
                 executor: str = "deployment/checkout"):
    return probes.service_http(_tools(env), url, method, body, headers, executor)


def catalog_fingerprint(env: DeployContext) -> str:
    return probes.catalog_fingerprint(_tools(env))


def dynamodb(env: DeployContext, action: str, body: dict):
    return probes.dynamodb(_tools(env), action, body)


def dynamodb_table_name(env: DeployContext) -> str:
    return probes.dynamodb_table_name(_tools(env))


def ensure_dynamodb_table(env: DeployContext) -> dict:
    return probes.ensure_dynamodb_table(_tools(env))


def order_ids(env: DeployContext) -> set[str]:
    return probes.order_ids(_tools(env))


def data_counts(env: DeployContext) -> dict[str, int]:
    return probes.data_counts(_tools(env))


def seed(env: DeployContext) -> dict:
    return probes.seed(_tools(env))


def assert_seed(env: DeployContext, fixture: dict) -> None:
    probes.assert_seed(_tools(env), fixture)


def metrics_count(env: DeployContext, pod: dict, service: str) -> tuple[float, str]:
    return probes.metrics_count(_tools(env), pod, service)


def burst(env: DeployContext, url: str, count: int = 100) -> dict:
    return probes.burst(_tools(env), url, count)


def smoke(env: DeployContext) -> dict:
    return probes.smoke(_tools(env))
