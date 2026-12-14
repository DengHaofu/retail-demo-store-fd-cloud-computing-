"""商城清单渲染与对象目录：K8s YAML 是唯一真源，集合与卷映射从这里派生。"""
from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from lib.config import load, sha256_file

from . import OWNER, require, DeploymentError
from .images import _source_parts
from cli.services import ServiceError
from cli.services import manifests as service_manifests

if TYPE_CHECKING:
    from . import Environment


def render_raw(env: "Environment") -> list[Mapping]:
    try:
        return service_manifests.render_raw(env.settings, env.cluster)
    except ServiceError as error:
        raise DeploymentError(str(error)) from error


class Catalog(service_manifests.Catalog):
    """部署异常适配；资源派生规则只在 services 中维护。"""
    def __init__(self, items):
        try:
            super().__init__(items)
        except ServiceError as error:
            raise DeploymentError(str(error)) from error

    def require_targets(self, targets):
        try:
            super().require_targets(targets)
        except ServiceError as error:
            raise DeploymentError(str(error)) from error


def render(env: "Environment") -> list[Mapping]:
    """在原始清单上注入镜像、目标副本、归属标签与配置摘要。"""
    catalog = env.catalog()
    catalog.require_targets(env.targets)
    fixed = env.params("fixed").get("replicas")
    require(isinstance(fixed, dict), "fixed: replicas must be an object")
    require(set(fixed) == set(env.targets),
            "fixed: replicas must list exactly the registered targets")
    items = copy.deepcopy(catalog.items)
    settings = {(item["kind"], item["metadata"]["name"]): item.get("data", {})
                for item in items if item["kind"] in ("ConfigMap", "Secret")}
    lock = load(env.image_lock_path)
    image_map = {image["name"]: image for image in lock["images"]}
    workloads = []
    for item in items:
        item["metadata"].setdefault("labels", {}).update(OWNER)
        if item["kind"] not in ("Deployment", "StatefulSet"):
            continue
        dependencies = []
        for container in item["spec"]["template"]["spec"]["containers"]:
            for ref in container.get("envFrom", []):
                for field, kind in (("configMapRef", "ConfigMap"), ("secretRef", "Secret")):
                    if field in ref:
                        key = (kind, ref[field]["name"])
                        dependencies.append([list(key), settings.get(key, {})])
        if dependencies:
            digest = hashlib.sha256(json.dumps(dependencies, sort_keys=True).encode()).hexdigest()
            item["spec"]["template"]["metadata"].setdefault("annotations", {})[
                "course.retail/config-sha256"] = digest
        name = item["metadata"]["name"]
        if name in env.targets:
            item["spec"]["replicas"] = int(fixed[name])
        workloads.append(name)
        for container in item["spec"]["template"]["spec"]["containers"]:
            container_name = str(container["name"])
            require(container_name in image_map,
                    f"{name}: no images.lock entry for container {container_name}")
            entry = image_map[container_name]
            _source_parts(container_name, container["image"], entry)
            container["image"] = entry["localRef"]
            container["imagePullPolicy"] = "Never"
            resources = container.get("resources", {})
            require(resources.get("requests", {}).get("cpu") and resources.get("requests", {}).get("memory"),
                    f"{name}: CPU and memory requests are required")
    require(set(workloads) == catalog.workload_names, "Rendered workload set changed")
    require(not any(item["metadata"]["name"] in ("catalog-mysql", "orders-rabbitmq", "catalog-db")
                    for item in items), "Removed dependencies reappeared")
    env.save("rendered", items)
    return items
