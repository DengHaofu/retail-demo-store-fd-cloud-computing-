"""受控数据恢复：清空已登记卷内业务数据，保留 PVC/PV 并回到 fixed。"""
from __future__ import annotations

from uuid import uuid4

from . import OWNER, Environment, command_run, require, utc
from . import probes, status
from .modes import stop_controllers


def restore_data(env: Environment) -> dict:
    """执行恢复；调用方必须已持有 Lease。失败保留 restore-failed 阶段。"""
    env.check_lease()
    probes.dynamodb_table_name(env)
    env.save("restore-before", {"state": status.snapshot(env)})
    before_volumes = env.cluster.get("pvc", namespace=env.namespace)["items"]
    expected = {volume["claim"] for volume in env.restore_volumes}
    require({claim["metadata"]["name"] for claim in before_volumes} == expected,
            "Unexpected PVC set; refusing destructive recovery")
    for claim in before_volumes:
        require(claim["metadata"].get("labels", {}).get("course.retail/managed-by") == "environment",
                "Unowned PVC")
        require(claim["status"]["phase"] == "Bound" and claim["spec"]["storageClassName"] == "standard",
                "Unexpected storage binding")
        pv = env.cluster.get("pv", claim["spec"]["volumeName"])
        reference = pv["spec"]["claimRef"]
        require(reference["namespace"] == env.namespace and reference["uid"] == claim["metadata"]["uid"],
                "PV ownership changed")
    deployed = env.state()
    existing_catalog = deployed.get("catalogFingerprint")
    if not existing_catalog:
        existing_catalog = probes.catalog_fingerprint(env)
    env.state("restoring", mode=None, error=None, catalogFingerprint=existing_catalog)
    try:
        stop_controllers(env)
        workloads = env.workloads
        for workload in workloads:
            env.cluster.scale(workload["kind"], workload["name"], 0, namespace=env.namespace)
        for workload in workloads:
            env.cluster.wait_workload(workload["kind"], workload["name"], namespace=env.namespace, replicas=0)
        for job in env.cluster.get("jobs", namespace=env.namespace)["items"]:
            name = job["metadata"]["name"]
            if job["metadata"].get("labels", {}).get("course.retail/managed-by") == "environment" and name.startswith("reset-"):
                claims = [volume["persistentVolumeClaim"]["claimName"]
                          for volume in job["spec"]["template"]["spec"].get("volumes", [])
                          if "persistentVolumeClaim" in volume]
                require(len(claims) == 1 and claims[0] in expected, "Unexpected recovery Job volume")
                env.cluster.delete("job", name, namespace=env.namespace, wait=True, timeout=120)
        remaining = [pod for pod in env.cluster.get("pods", namespace=env.namespace)["items"]
                     if pod["status"]["phase"] not in ("Succeeded", "Failed")]
        require(not remaining, "Unexpected remaining Pods prevent safe data reset")
        for volume in env.restore_volumes:
            name = "reset-" + volume["claim"] + "-" + uuid4().hex[:6]
            job = {
                "apiVersion": "batch/v1", "kind": "Job",
                "metadata": {"name": name, "namespace": env.namespace, "labels": OWNER},
                "spec": {
                    "backoffLimit": 0, "activeDeadlineSeconds": 90,
                    "template": {"metadata": {"labels": OWNER}, "spec": {
                        "restartPolicy": "Never", "automountServiceAccountToken": False,
                        "containers": [{
                            "name": "reset", "image": env.cluster_config["images"]["helper"],
                            "imagePullPolicy": "Never",
                            "command": ["sh", "-ec", "test -d /data && find /data -mindepth 1 -maxdepth 1 -exec rm -rf -- '{}' +"],
                            "resources": {"requests": {"cpu": "25m", "memory": "32Mi"},
                                          "limits": {"memory": "64Mi"}},
                            "volumeMounts": [{"name": "data", "mountPath": "/data"}],
                        }],
                        "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": volume["claim"]}}],
                    }},
                },
            }
            env.cluster.apply([job], dry_run=False)
            env.cluster.run(["wait", "-n", env.namespace, "--for=condition=complete",
                             "job/" + name, "--timeout=110s"], timeout=130)
            env.cluster.delete("job", name, namespace=env.namespace)
        for volume in env.restore_volumes:
            env.cluster.scale(volume["kind"], volume["workload"],
                              int(env.baseline_replicas[volume["workload"]]), namespace=env.namespace)
            env.cluster.wait_workload(volume["kind"], volume["workload"], namespace=env.namespace,
                                      replicas=int(env.baseline_replicas[volume["workload"]]))
        probes.ensure_dynamodb_table(env)
        fixed = env.params("fixed")
        for name in env.business_services:
            replicas = (int(fixed["replicas"][name]) if name in env.targets
                        else int(env.baseline_replicas[name]))
            env.cluster.scale("deployment", name, replicas, namespace=env.namespace)
        for name in env.business_services:
            env.cluster.wait_workload("deployment", name, namespace=env.namespace)
        env.cluster.scale("deployment", env.reservation, int(fixed["reservationReplicas"]), namespace=env.control_ns)
        env.cluster.wait_workload("deployment", env.reservation, namespace=env.control_ns)
        counts = probes.data_counts(env)
        require(all(value == 0 for value in counts.values()), f"Restore did not empty business data: {counts}")
        require(probes.catalog_fingerprint(env) == existing_catalog, "Fixed catalog changed")
        after_volumes = env.cluster.get("pvc", namespace=env.namespace)["items"]
        before_ids = {(claim["metadata"]["uid"], claim["spec"]["volumeName"]) for claim in before_volumes}
        require(before_ids == {(claim["metadata"]["uid"], claim["spec"]["volumeName"]) for claim in after_volumes},
                "Restore replaced PVC/PV")
        # Restore scales existing workloads. Only retain hashes for an unchanged fixed baseline.
        hashes = {}
        if deployed.get("mode") == "fixed" and deployed.get("paramsSha256") == env.params_sha256("fixed"):
            hashes = {key: deployed[key] for key in ("paramsSha256", "manifestSha256") if key in deployed}
        env.state("ready", mode="fixed", error=None, lastResetAt=utc().isoformat(),
                  catalogFingerprint=existing_catalog, **hashes)
        return env.save("restore-after", {
            "passed": True, "mode": "fixed", "dataCounts": counts,
            "preservedPVCs": sorted(expected), "catalogFingerprint": existing_catalog,
        })  # type: ignore[return-value]
    except Exception as error:
        env.state("restore-failed", error=str(error))
        raise


def run() -> dict:
    return command_run("restore", lambda env: _run(env))


def _run(env: Environment) -> dict:
    with env.mutation():
        return restore_data(env)
