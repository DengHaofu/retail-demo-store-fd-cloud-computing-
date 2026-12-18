"""渲染商城清单，生成资源目录、各模式的部署对象和部署身份。"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from lib.config import canonical_json, params_sha256, require_keys, sha256_bytes, sha256_file

from . import OWNER, ControllerUnavailable, ServiceError, images, require
from .images import PreparedImages, source_parts
from .shared.resources import is_business_deployment

if TYPE_CHECKING:
    from .rollout import Control


def overlay_namespace(settings) -> str:
    """从商城 overlay 的 kustomization.yaml 中读取 namespace 字段。

    只需要业务命名空间的命令可跳过完整的清单渲染。
    """
    kustomization = settings.overlay / "kustomization.yaml"
    try:
        text = kustomization.read_text(encoding="utf-8")
    except OSError as error:
        raise ServiceError(
            f"Cannot read overlay kustomization: {kustomization}: {error}") from error
    match = re.search(r"^namespace:\s*(\S+)\s*$", text, flags=re.M)
    require(match, f"Overlay kustomization has no namespace field: {kustomization}")
    return match.group(1)


def load_catalog(settings, cluster) -> Catalog:
    """核对上游清单的摘要，渲染商城清单并据此构建资源目录。"""
    require(sha256_file(settings.base_manifest) == settings.upstream["manifestSha256"],
            "Upstream manifest digest changed")
    items = cluster.render_kustomize(settings.overlay)
    require(items, "Kustomize rendered an empty manifest")
    return Catalog(items)


def _normalize_manifest(items: Sequence[Mapping]) -> list[Mapping]:
    """去掉服务端/客户端默认字段，保留探针、preStop、宽限期等生命周期配置。"""
    normalized = []
    for item in items:
        value = json.loads(json.dumps(item, ensure_ascii=False))
        value.pop("status", None)
        metadata = value.get("metadata") or {}
        for key in ("creationTimestamp", "resourceVersion", "uid", "generation",
                    "managedFields", "selfLink"):
            metadata.pop(key, None)
        annotations = metadata.get("annotations") or {}
        annotations.pop("kubectl.kubernetes.io/last-applied-configuration", None)
        if not annotations and "annotations" in metadata:
            metadata.pop("annotations")
        normalized.append(value)
    normalized.sort(key=lambda item: (
        str(item.get("kind", "")),
        str((item.get("metadata") or {}).get("namespace", "")),
        str((item.get("metadata") or {}).get("name", "")),
    ))
    return normalized


def manifest_sha256(items: Sequence[Mapping]) -> str:
    """计算规范化后的清单摘要，忽略运行状态、自动生成的元数据和资源排列顺序。"""
    return hashlib.sha256(canonical_json(_normalize_manifest(items)).encode("utf-8")).hexdigest()


class Catalog:
    """根据渲染后的商城清单整理工作负载、镜像、配额和卷映射，保留原始清单。"""

    def __init__(self, items: Sequence[Mapping]) -> None:
        self.items = list(items)
        self.namespace = self._namespace()
        self.quota = self._quota()
        self.workloads = self._workloads()
        names = [item["name"] for item in self.workloads]
        require(len(names) == len(set(names)), "Duplicate workload names in rendered manifest")
        self.workload_names = set(names)
        self.deployment_count = sum(1 for item in self.workloads if item["kind"] == "deployment")
        self.statefulset_count = sum(1 for item in self.workloads if item["kind"] == "statefulset")
        self.business_services = [
            item["name"] for item in self.workloads
            if is_business_deployment({"kind": item["apiKind"], "spec": {"template": {"metadata": {"labels": item["labels"]}}}})
        ]
        require(self.business_services, "No business Deployments found in rendered manifest")
        self.baseline_replicas = {item["name"]: item["replicas"] for item in self.workloads}
        self.restore_volumes = self._restore_volumes()
        self.container_images = self._container_images()

    def _namespace(self) -> str:
        namespaces = {item["metadata"].get("namespace") for item in self.items
                      if item["metadata"].get("namespace")}
        require(len(namespaces) == 1,
                f"Rendered manifest must use exactly one namespace, got {sorted(namespaces)}")
        namespace = next(iter(namespaces))
        namespaces_objects = [item for item in self.items if item.get("kind") == "Namespace"]
        if namespaces_objects:
            require(namespaces_objects[0]["metadata"]["name"] == namespace,
                    "Namespace object name does not match rendered namespace")
        return str(namespace)

    def _quota(self) -> Mapping:
        quotas = [item for item in self.items if item.get("kind") == "ResourceQuota"]
        require(len(quotas) == 1,
                f"Rendered manifest must contain exactly one ResourceQuota, got {len(quotas)}")
        return quotas[0]

    def _workloads(self) -> list[dict]:
        workloads = []
        for item in self.items:
            if item.get("kind") not in ("Deployment", "StatefulSet"):
                continue
            spec = item.get("spec") or {}
            template = spec.get("template") or {}
            labels = ((template.get("metadata") or {}).get("labels") or {})
            containers = ((template.get("spec") or {}).get("containers") or [])
            require(containers, f"{item['metadata']['name']}: workload has no containers")
            workloads.append({
                "kind": item["kind"].lower(),
                "apiKind": item["kind"],
                "name": item["metadata"]["name"],
                "replicas": int(spec.get("replicas", 1)),
                "labels": labels,
            })
        require(workloads, "Rendered manifest has no Deployments or StatefulSets")
        return workloads

    def _restore_volumes(self) -> list[Mapping[str, str]]:
        result: list[Mapping[str, str]] = []
        for item in self.items:
            if item.get("kind") not in ("Deployment", "StatefulSet"):
                continue
            spec = item.get("spec") or {}
            pod = ((spec.get("template") or {}).get("spec") or {})
            claims = [
                volume["persistentVolumeClaim"]["claimName"]
                for volume in pod.get("volumes", [])
                if "persistentVolumeClaim" in volume
            ]
            require(len(claims) <= 1,
                    f"{item['metadata']['name']}: expected at most one PVC volume, got {len(claims)}")
            for claim in claims:
                result.append({
                    "claim": claim,
                    "kind": item["kind"].lower(),
                    "workload": item["metadata"]["name"],
                })
        return result

    def _container_images(self) -> list[Mapping[str, str]]:
        result: list[Mapping[str, str]] = []
        names: set[str] = set()
        for item in self.items:
            if item.get("kind") not in ("Deployment", "StatefulSet"):
                continue
            spec = item.get("spec") or {}
            pod = ((spec.get("template") or {}).get("spec") or {})
            for container in pod.get("containers", []):
                name = str(container["name"])
                image = str(container.get("image", ""))
                require(image, f"{item['metadata']['name']}/{name}: container image is required")
                require(name not in names, f"Duplicate container image name: {name}")
                names.add(name)
                result.append({
                    "name": name,
                    "image": image,
                    "workload": item["metadata"]["name"],
                })
        require(result, "Rendered manifest has no container images")
        return result

    def require_targets(self, targets: Sequence[str]) -> None:
        missing = sorted(set(targets) - set(self.business_services))
        require(not missing, "Scaling targets are not business services: " + ", ".join(missing))


@dataclass(frozen=True)
class Bundle:
    objects: list[dict]
    image: dict
    identity: dict


def reservation_replicas(control: Control, mode: str) -> int:
    value = control.params(mode).get("reservationReplicas")
    require(isinstance(value, int) and not isinstance(value, bool) and value >= 0,
            f"{mode}: reservationReplicas must be a non-negative integer")
    require(value == (0 if mode == "autoscaler" else 1), f"{mode}: invalid control reservation")
    return value


def fixed_params(control: Control) -> Mapping[str, object]:
    params = control.params("fixed")
    replicas = params.get("replicas")
    require(isinstance(replicas, dict), "fixed: replicas must be an object")
    require(set(replicas) == set(control.targets), "fixed: replicas must list exactly the registered targets")
    for name, value in replicas.items():
        require(isinstance(value, int) and not isinstance(value, bool) and value >= 1,
                f"fixed: replicas[{name}] must be a positive integer")
    return params


def hpa_params(control: Control) -> Mapping[str, object]:
    params = control.params("hpa")
    for key in ("minReplicas", "maxReplicas", "cpuUtilization",
                "scaleUpPeriodSeconds", "scaleDownWindowSeconds", "scaleDownPeriodSeconds"):
        value = params.get(key)
        require(isinstance(value, int) and not isinstance(value, bool) and value > 0,
                f"hpa: {key} must be a positive integer")
    require(params["minReplicas"] <= params["maxReplicas"], "hpa: minReplicas must not exceed maxReplicas")
    require(params["cpuUtilization"] <= 100, "hpa: cpuUtilization must not exceed 100")
    return params


def hpa_objects(control: Control) -> list[dict]:
    params = hpa_params(control)
    return [{
        "apiVersion": "autoscaling/v2",
        "kind": "HorizontalPodAutoscaler",
        "metadata": {"name": name + "-cpu", "namespace": control.namespace,
                     "labels": dict(OWNER)},
        "spec": {
            "scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": name},
            "minReplicas": params["minReplicas"],
            "maxReplicas": params["maxReplicas"],
            "metrics": [{
                "type": "Resource",
                "resource": {"name": "cpu", "target": {"type": "Utilization",
                                                       "averageUtilization": params["cpuUtilization"]}},
            }],
            "behavior": {
                "scaleUp": {"stabilizationWindowSeconds": 0, "selectPolicy": "Max",
                            "policies": [{"type": "Pods", "value": 1,
                                          "periodSeconds": params["scaleUpPeriodSeconds"]}]},
                "scaleDown": {"stabilizationWindowSeconds": params["scaleDownWindowSeconds"],
                              "selectPolicy": "Min",
                              "policies": [{"type": "Pods", "value": 1,
                                            "periodSeconds": params["scaleDownPeriodSeconds"]}]},
            },
        },
    } for name in control.targets]


def controller_config(control: Control, params: Mapping) -> str:
    require_keys(params, ("reservationReplicas", "intervalSeconds", "httpPort", "metricsPort",
                          "requestTimeoutSeconds", "dryRun", "policy"), where="autoscaler")
    require("namespace" not in params and params["dryRun"] is False, "B2 requires derived namespace and live mode")
    require(type(params["reservationReplicas"]) is int and params["reservationReplicas"] == 0,
            "B2 must replace the reservation")
    for key in ("intervalSeconds", "requestTimeoutSeconds", "httpPort", "metricsPort"):
        require(type(params[key]) is int and params[key] > 0, f"Invalid B2 {key}")
    require(max(params["httpPort"], params["metricsPort"]) <= 65535, "Invalid B2 port")
    policy = params["policy"]
    require(isinstance(policy, dict), "Invalid policy")
    require_keys(policy, ("tolerance", "staleSeconds", "scaleUp", "scaleDown", "services"), where="policy")
    services = policy["services"]
    require(isinstance(services, list) and all(isinstance(row, dict) for row in services)
            and len(services) == len(control.targets)
            and {row.get("name") for row in services} == set(control.targets), "B2 targets mismatch or duplicate")
    bounds = control.params("hpa")
    for row in services:
        for key in ("minReplicas", "maxReplicas"):
            require(type(row.get(key)) is int and row[key] == bounds[key], f"B2/HPA {key} mismatch")
    runtime = dict(params, namespace=control.namespace)
    runtime.pop("reservationReplicas")
    return canonical_json(runtime)


def _controller_bundle(control: Control, image: dict) -> Bundle:
    config = control.control_plane.get("controller")
    if not isinstance(config, Mapping) or not config.get("manifest"):
        raise ControllerUnavailable("B2 dependency unavailable: T03 controller has not been delivered")
    require(config.get("shutdownContract") == "SIGTERM-quiesce-before-exit", "Invalid B2 shutdown contract")
    params = control.params("autoscaler")
    text = controller_config(control, params)
    digest = sha256_bytes(text.encode("utf-8"))
    objects = control.cluster.render_manifest(control.tools.resolve(config["manifest"]))
    require(len(objects) == 1 and objects[0]["kind"] == "Deployment", "Expected one B2 Deployment")
    obj = objects[0]
    obj.pop("status", None)
    obj["metadata"].update(name=control.controller, namespace=control.control_ns)
    obj["metadata"].setdefault("labels", {}).update(OWNER)
    spec = obj["spec"]
    template = spec["template"]
    pod = template["spec"]
    require(spec.get("replicas") == 1 and spec["strategy"]["type"] == "Recreate"
            and len(pod["containers"]) == 1 and not pod.get("initContainers")
            and pod.get("terminationGracePeriodSeconds") == 60 and pod.get("automountServiceAccountToken"),
            "B2 requires a single Recreate process with ServiceAccount and 60s grace")
    pod["serviceAccountName"] = control.controller
    container = pod["containers"][0]
    require(container.get("name") == "autoscaler" and all(
        container.get(probe, {}).get("httpGet", {}).get("path") == path
        and container[probe]["httpGet"]["port"] == "http"
        for probe, path in (("livenessProbe", "/healthz"), ("readinessProbe", "/readyz"))),
        "Invalid B2 container or probes")
    require(container["command"] == ["python", "-B", "-m", "autoscaler.main"]
            and container["args"] == ["start", "--config", "/etc/autoscaler/config.json"]
            and container["imagePullPolicy"] == "Never"
            and container["volumeMounts"] == [{"name": "config", "mountPath": "/etc/autoscaler", "readOnly": True}],
            "Invalid B2 entrypoint, image policy or config mount")
    budget = control.control_plane["controlRequests"]
    container["resources"] = {"requests": budget, "limits": {"memory": budget["memory"]}}
    container["ports"] = [{"name": "http", "containerPort": params["httpPort"]}]
    name = control.controller + "-config"
    pod["volumes"][0]["configMap"]["name"] = name
    cm = {"apiVersion": "v1", "kind": "ConfigMap",
          "metadata": {"name": name, "namespace": control.control_ns, "labels": OWNER},
          "data": {"config.json": text}}
    container["image"] = image["localRef"]
    images.validate_controller_config(control.tools, image, text)
    template["metadata"].setdefault("annotations", {}).update({
        "course.retail/config-sha256": digest, "course.retail/image-digest": image["configDigest"]})
    return Bundle([cm, obj], image, {"controllerConfigSha256": digest,
                                     "controllerImageDigest": image["configDigest"],
                                     "paramsSha256": params_sha256(params)})


@dataclass(frozen=True)
class DeploymentSpec:
    """保存本次部署的固定基线、目标模式资源及其身份信息。切换失败时可用同一份基线恢复 fixed。"""

    baseline: list[Mapping]
    mode_objects: list[dict]
    identity: dict[str, str]
    fixed_identity: dict[str, str]
    images: list[dict]
    b2: Bundle | None = None

    @property
    def mode(self) -> str:
        return self.identity["mode"]


def render_manifest(mode: str, images: PreparedImages, *, catalog: Catalog, control: Control,
                    version: str) -> DeploymentSpec:
    """生成目标模式的部署清单和身份信息，同时保留恢复 fixed 所需的基线和身份信息。

    渲染时检查伸缩目标、参数和镜像。若目标模式为 B2，还会在本地容器中校验控制器配置。
    整个过程不写入集群。
    """
    reservation_replicas(control, mode)
    fixed_params(control)
    baseline = _render_baseline(catalog, control, images)
    objects = []
    bundle = None
    if mode == "autoscaler":
        require("controller" in images, "Missing prepared B2 image")
        bundle = _controller_bundle(control, images["controller"])
        objects = bundle.objects
    elif mode == "hpa":
        objects = hpa_objects(control)
    else:
        require(mode == "fixed", f"Unknown mode: {mode}")

    # 用镜像引用计算商城摘要，避免 Docker 存储驱动的差异影响结果。
    # B2 控制器镜像有独立的摘要，不参与商城摘要的计算。
    refs = [[row["name"], row["pullRef"], row["localRef"]] for row in images["images"]]
    fixed_identity = {"mode": "fixed", "version": version,
                      "digest": "sha256:" + sha256_bytes(canonical_json(sorted(refs)).encode("utf-8")),
                      "paramsSha256": params_sha256(control.params("fixed")),
                      "manifestSha256": manifest_sha256(baseline)}
    identity = dict(fixed_identity)
    if mode != "fixed":
        identity.update(mode=mode, manifestSha256=manifest_sha256([*baseline, *objects]))
        identity.update(bundle.identity if bundle else {"paramsSha256": params_sha256(control.params(mode))})
    return DeploymentSpec(baseline, objects, identity, fixed_identity, images["images"], bundle)


def _render_baseline(catalog: Catalog, control: Control, images: PreparedImages) -> list[Mapping]:
    catalog.require_targets(control.targets)
    fixed = control.params("fixed")["replicas"]
    items = copy.deepcopy(catalog.items)
    settings = {(item["kind"], item["metadata"]["name"]): item.get("data", {})
                for item in items if item["kind"] in ("ConfigMap", "Secret")}
    image_map = {image["name"]: image for image in images["images"]}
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
        if name in control.targets:
            item["spec"]["replicas"] = int(fixed[name])
        workloads.append(name)
        for container in item["spec"]["template"]["spec"]["containers"]:
            container_name = str(container["name"])
            require(container_name in image_map,
                    f"{name}: no images.lock entry for container {container_name}")
            entry = image_map[container_name]
            source_parts(container_name, container["image"], entry)
            container["image"] = entry["localRef"]
            container["imagePullPolicy"] = "Never"
            resources = container.get("resources", {})
            require(resources.get("requests", {}).get("cpu") and resources.get("requests", {}).get("memory"),
                    f"{name}: CPU and memory requests are required")
    require(set(workloads) == catalog.workload_names, "Rendered workload set changed")
    require(not any(item["metadata"]["name"] in ("catalog-mysql", "orders-rabbitmq", "catalog-db")
                    for item in items), "Removed dependencies reappeared")
    return items
