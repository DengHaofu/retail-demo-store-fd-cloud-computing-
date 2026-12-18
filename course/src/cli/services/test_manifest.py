"""部署上下文与清单摘要的离线测试；不访问集群。"""
import copy
import unittest

from . import ServiceError as DeploymentError
from .manifests import Catalog, _normalize_manifest, manifest_sha256
from .shared.settings import MODE_ALIASES, mode_name


def workload(kind: str, name: str, component: str, *, replicas: int = 1,
             claim: str | None = None, container: str | None = None) -> dict:
    pod = {
        "labels": {
            "app.kubernetes.io/name": name,
            "app.kubernetes.io/component": component,
        },
        "containers": [{
            "name": container or name,
            "image": f"retail-course/{container or name}:1.0.0",
            "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}},
        }],
        "volumes": [],
    }
    if claim:
        pod["volumes"].append({"name": "data", "persistentVolumeClaim": {"claimName": claim}})
    return {
        "apiVersion": "apps/v1",
        "kind": kind,
        "metadata": {"name": name, "namespace": "retail-dev",
                     "labels": {"app.kubernetes.io/component": component}},
        "spec": {"replicas": replicas, "template": {"metadata": {"labels": pod["labels"]},
                                                    "spec": {"containers": pod["containers"],
                                                             "volumes": pod["volumes"]}}},
    }


def catalog_items() -> list[dict]:
    return [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "retail-dev"}},
        {"apiVersion": "v1", "kind": "ResourceQuota",
         "metadata": {"name": "retail-budget", "namespace": "retail-dev"},
         "spec": {"hard": {"requests.cpu": "3000m", "requests.memory": "4608Mi"}}},
        workload("Deployment", "catalog", "service", container="catalog"),
        workload("Deployment", "carts-dynamodb", "dynamodb", claim="carts-dynamodb-data",
                 container="dynamodb"),
        workload("StatefulSet", "orders-postgresql", "postgresql", claim="orders-postgresql-data",
                 container="postgresql"),
    ]


def deployment(pre_stop: str = "sleep 5") -> dict:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": "catalog",
            "namespace": "retail-dev",
            "creationTimestamp": None,
            "resourceVersion": "123",
            "labels": {"app": "catalog"},
        },
        "spec": {
            "replicas": 1,
            "template": {"spec": {
                "terminationGracePeriodSeconds": 30,
                "containers": [{
                    "name": "catalog",
                    "lifecycle": {"preStop": {"exec": {"command": ["sh", "-c", pre_stop]}}},
                    "readinessProbe": {"httpGet": {"path": "/health", "port": 8080}},
                    "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}},
                }],
            }},
        },
        "status": {"replicas": 1},
    }


class ManifestHashTest(unittest.TestCase):
    def test_server_side_fields_are_ignored(self):
        left = deployment()
        right = copy.deepcopy(left)
        right["metadata"]["resourceVersion"] = "999"
        right["metadata"]["creationTimestamp"] = "2026-01-01T00:00:00Z"
        right["status"] = {"replicas": 3}
        self.assertEqual(manifest_sha256([left]), manifest_sha256([right]))

    def test_list_order_is_ignored(self):
        first = deployment()
        second = copy.deepcopy(first)
        second["metadata"]["name"] = "carts"
        self.assertEqual(manifest_sha256([first, second]), manifest_sha256([second, first]))

    def test_lifecycle_configuration_is_covered(self):
        base = manifest_sha256([deployment()])
        self.assertNotEqual(base, manifest_sha256([deployment(pre_stop="sleep 30")]))
        changed = deployment()
        changed["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] = 60
        self.assertNotEqual(base, manifest_sha256([changed]))

    def test_normalize_keeps_probes(self):
        normalized = _normalize_manifest([deployment()])[0]
        self.assertNotIn("status", normalized)
        self.assertNotIn("resourceVersion", normalized["metadata"])
        self.assertIn("readinessProbe", normalized["spec"]["template"]["spec"]["containers"][0])


class ModeNameTest(unittest.TestCase):
    def test_aliases(self):
        self.assertEqual(mode_name("B0"), "fixed")
        self.assertEqual(mode_name("B1"), "hpa")
        self.assertEqual(mode_name("B2"), "autoscaler")
        self.assertEqual(mode_name("fixed"), "fixed")
        self.assertEqual(set(MODE_ALIASES), {"fixed", "hpa", "autoscaler", "B0", "B1", "B2"})


class CatalogTest(unittest.TestCase):
    def test_derives_business_backends_claims_images_and_baseline(self):
        catalog = Catalog(catalog_items())
        self.assertEqual(catalog.namespace, "retail-dev")
        self.assertEqual(catalog.business_services, ["catalog"])
        self.assertEqual(catalog.workload_names,
                         {"catalog", "carts-dynamodb", "orders-postgresql"})
        self.assertEqual(catalog.baseline_replicas,
                         {"catalog": 1, "carts-dynamodb": 1, "orders-postgresql": 1})
        self.assertEqual([volume["claim"] for volume in catalog.restore_volumes],
                         ["carts-dynamodb-data", "orders-postgresql-data"])
        self.assertEqual([image["name"] for image in catalog.container_images],
                         ["catalog", "dynamodb", "postgresql"])
        self.assertEqual(catalog.quota["metadata"]["name"], "retail-budget")

    def test_targets_must_be_business_services(self):
        catalog = Catalog(catalog_items())
        catalog.require_targets(["catalog"])
        with self.assertRaisesRegex(DeploymentError, "not business services"):
            catalog.require_targets(["carts-dynamodb"])

    def test_multiple_namespaces_are_rejected(self):
        items = catalog_items()
        items[2]["metadata"]["namespace"] = "other"
        with self.assertRaisesRegex(DeploymentError, "exactly one namespace"):
            Catalog(items)

    def test_missing_quota_is_rejected(self):
        items = [item for item in catalog_items() if item["kind"] != "ResourceQuota"]
        with self.assertRaisesRegex(DeploymentError, "exactly one ResourceQuota"):
            Catalog(items)

    def test_duplicate_container_names_are_rejected(self):
        items = catalog_items()
        items[3]["spec"]["template"]["spec"]["containers"][0]["name"] = "catalog"
        with self.assertRaisesRegex(DeploymentError, "Duplicate container image name"):
            Catalog(items)


if __name__ == "__main__":
    unittest.main()
