"""项目配置的唯一解析入口；按需读取，不创建目录或访问集群。"""
from __future__ import annotations

from functools import cached_property
from pathlib import Path

from lib.config import load, require_keys, require_mapping

from .. import require

COURSE_ROOT = Path(__file__).resolve().parents[4]
SRC_ROOT = COURSE_ROOT / "src"
REPO_ROOT = COURSE_ROOT.parent
MODE_ALIASES = {"fixed": "fixed", "hpa": "hpa", "autoscaler": "autoscaler",
                "B0": "fixed", "B1": "hpa", "B2": "autoscaler"}
MODES = ("fixed", "hpa", "autoscaler")


def mode_name(value: str) -> str:
    require(value in MODE_ALIASES, f"Unknown mode: {value}")
    return MODE_ALIASES[value]


class ProjectSettings:
    def __init__(self, index_path: Path | None = None) -> None:
        self.config_path = (index_path or COURSE_ROOT / "deploy/index.json").resolve()
        self.deploy_dir = self.config_path.parent
        self.index = load(self.config_path)
        require_keys(self.index, ("clusterConfig", "localConfig", "retail", "lab", "control"),
                     where=str(self.config_path))

    def resolve(self, path: object) -> Path:
        require(isinstance(path, str) and bool(path), "Configuration path must be a non-empty string")
        return (self.deploy_dir / path).resolve()

    def section(self, name: str):
        return require_mapping(self.index[name], where=f"{self.config_path}: {name}")

    @cached_property
    def cluster_config_path(self):
        return self.resolve(self.index["clusterConfig"])

    @cached_property
    def cluster_config(self):
        value = load(self.cluster_config_path)
        require_keys(value, ("cluster", "workspace", "timeouts"), where=str(self.cluster_config_path))
        for section, keys in (("cluster", ("name",)), ("workspace", ("stateDir",))):
            require_keys(require_mapping(value[section], where=section), keys, where=section)
        require_mapping(value["timeouts"], where="timeouts")
        return value

    @property
    def context(self):
        return "kind-" + str(self.cluster_config["cluster"]["name"])

    @property
    def kubeconfig_path(self):
        return COURSE_ROOT / str(self.cluster_config["workspace"]["stateDir"]) / "private/kubeconfig"

    @property
    def local_path(self):
        return self.resolve(self.index["localConfig"])

    @cached_property
    def local(self):
        value = load(self.local_path)
        require_keys(value, ("evidenceDir",), where=str(self.local_path))
        require(isinstance(value["evidenceDir"], str), "local.evidenceDir must be a string")
        return value

    @cached_property
    def retail(self):
        value = self.section("retail")
        require_keys(value, ("overlay",), where="index.retail")
        return value

    @property
    def overlay(self):
        return self.resolve(self.retail["overlay"])

    @property
    def base_manifest(self):
        return self.resolve(self.retail["base"])

    @property
    def image_lock_path(self):
        return self.resolve(self.retail["imagesLock"])

    @cached_property
    def upstream(self):
        path = self.resolve(self.retail["upstreamLock"])
        value = load(path)
        require_keys(value, ("tag", "manifestSha256"), where=str(path))
        return value

    @property
    def control_plane_path(self):
        lab = self.section("lab")
        require_keys(lab, ("controlPlane",), where="index.lab")
        return self.resolve(lab["controlPlane"])

    @cached_property
    def control_plane(self):
        value = load(self.control_plane_path)
        require_keys(value, ("controlNamespace", "controllerDeployment"), where=str(self.control_plane_path))
        return value

    @property
    def metrics_path(self):
        lab = self.section("lab")
        require_keys(lab, ("metrics",), where="index.lab")
        return self.resolve(lab["metrics"])

    @cached_property
    def metrics_config(self):
        value = load(self.metrics_path)
        require_keys(value, ("resolutionSeconds",), where=str(self.metrics_path))
        return value

    @property
    def control_ns(self):
        return str(self.control_plane["controlNamespace"])

    @property
    def controller(self):
        return str(self.control_plane["controllerDeployment"])

    @property
    def targets_path(self):
        control = self.section("control")
        require_keys(control, ("targets",), where="index.control")
        return self.resolve(control["targets"])

    @cached_property
    def targets(self):
        value = load(self.targets_path)
        require_keys(value, ("services",), where=str(self.targets_path))
        services = value["services"]
        require(isinstance(services, list) and services
                and all(isinstance(item, str) and item for item in services),
                "control/targets.json: services must be a non-empty string list")
        require(len(set(services)) == len(services), "control/targets.json: duplicate services")
        return list(services)

    @cached_property
    def control_params(self):
        control = self.section("control")
        require_keys(control, ("params",), where="index.control")
        value = require_mapping(control["params"], where="index.control.params")
        require_keys(value, MODES, where="index.control.params")
        return value

    def params(self, mode: str):
        return load(self.resolve(self.control_params[mode_name(mode)]))

    def validate_deployment(self) -> None:
        """部署所需的完整契约；只读命令不被迫加载这些配置。"""
        require_keys(self.cluster_config,
                     ("docker", "cluster", "kind", "images", "nodes", "budget", "workspace", "timeouts"),
                     where=str(self.cluster_config_path))
        self.local
        require_keys(self.retail, ("base", "overlay", "upstreamLock", "imagesLock"), where="index.retail")
        self.upstream
        require_keys(self.control_plane,
                     ("controlNamespace", "controlQuotaName", "reservationDeployment", "controllerDeployment",
                      "stateConfigMap", "leaseName", "leaseSeconds", "renewSeconds", "controlRequests", "controller"),
                     where=str(self.control_plane_path))
        require_keys(self.metrics_config,
                     ("version", "manifest", "manifestUrl", "manifestSha256", "image", "requests",
                      "resolutionSeconds", "insecureKubeletTls"), where=str(self.metrics_path))
        self.targets
        self.control_params
