"""标准库 kubectl 适配；更新成功不代表副本就绪。"""
from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

DEFAULT_REQUEST_TIMEOUT_SECONDS = 30
DEFAULT_OPERATION_TIMEOUT_SECONDS = 120


class KubernetesError(RuntimeError):
    """集群访问失败；错误信息带命令与输出，不降级为空结果。"""

    def __init__(self, message: str, *, stdout: str | bytes | None = None,
                 stderr: str | bytes | None = None) -> None:
        super().__init__(message)
        # TimeoutExpired 即便在 text 模式下也可能携带未完整解码的字节。
        self.stdout = stdout.decode("utf-8", errors="replace") if isinstance(stdout, bytes) else stdout or ""
        self.stderr = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else stderr or ""


def quantity(value: str | int) -> Decimal:
    text = str(value)
    for suffix, multiplier in (("Ei", 1024**6), ("Pi", 1024**5), ("Ti", 1024**4),
                               ("Gi", 1024**3), ("Mi", 1024**2), ("Ki", 1024),
                               ("E", 10**18), ("P", 10**15), ("T", 10**12),
                               ("G", 10**9), ("M", 10**6), ("k", 1000),
                               ("m", Decimal(".001")), ("u", Decimal(".000001")),
                               ("n", Decimal(".000000001"))):
        if text.endswith(suffix):
            return Decimal(text[:-len(suffix)]) * multiplier
    return Decimal(text)


def effective_requests(pod: Mapping) -> dict[str, Decimal]:
    """常规容器、原生 sidecar、init 峰值、Pod 级 requests 和 overhead。"""
    spec = pod.get("spec", pod)
    resources = ("cpu", "memory")

    def req(c):
        return {k: quantity(c.get("resources", {}).get("requests", {}).get(k, "0")) for k in resources}

    regular = {k: sum(req(c)[k] for c in spec.get("containers", [])) for k in resources}
    sidecars = dict.fromkeys(resources, Decimal(0))
    peak = dict.fromkeys(resources, Decimal(0))
    for container in spec.get("initContainers", []):
        values = req(container)
        if container.get("restartPolicy") == "Always":
            sidecars = {k: sidecars[k] + values[k] for k in resources}
            values = sidecars
        else:
            values = {k: values[k] + sidecars[k] for k in resources}
        peak = {k: max(peak[k], values[k]) for k in resources}
    result = {k: max(regular[k] + sidecars[k], peak[k]) for k in resources}
    for k, v in spec.get("resources", {}).get("requests", {}).items():
        if k in resources:
            result[k] = quantity(v)
    return {k: result[k] + quantity(spec.get("overhead", {}).get(k, "0")) for k in resources}


def command(*, kubeconfig: Path, context: str, timeout_seconds: float) -> list[str]:
    if not context or not kubeconfig.is_file() or timeout_seconds <= 0:
        raise ValueError("An existing kubeconfig, explicit context and positive timeout are required")
    return ["kubectl", "--kubeconfig", str(kubeconfig), "--context", context,
            f"--request-timeout={timeout_seconds:g}s"]


def invoke(args: Sequence[str], timeout_seconds: float):
    result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=timeout_seconds + 5)
    if result.returncode:
        raise KubernetesError(result.stderr.strip() or result.stdout.strip())
    return json.loads(result.stdout)


class Cluster:
    """带显式上下文与超时的集群访问；供 CLI 与控制器共用。"""

    def __init__(
        self,
        *,
        kubeconfig: Path,
        context: str,
        request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
        operation_timeout_seconds: float = DEFAULT_OPERATION_TIMEOUT_SECONDS,
        trace: Callable[[Sequence[str], str, str, int], None] | None = None,
    ) -> None:
        self.kubeconfig = Path(kubeconfig)
        self.context = context
        self.request_timeout_seconds = request_timeout_seconds
        self.operation_timeout_seconds = operation_timeout_seconds
        self.trace = trace
        self.base_args()

    def base_args(self) -> list[str]:
        """返回带 kubeconfig/context/request-timeout 的 kubectl 前缀。"""
        return command(
            kubeconfig=self.kubeconfig,
            context=self.context,
            timeout_seconds=self.request_timeout_seconds,
        )

    def run(self, args: Sequence[str], *, stdin: str | None = None, timeout: float | None = None) -> str:
        """执行一条 kubectl 命令并返回 stdout；失败抛 KubernetesError。"""
        full = self.base_args() + [str(item) for item in args]
        limit = timeout if timeout is not None else self.operation_timeout_seconds
        try:
            result = subprocess.run(
                full,
                input=stdin,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=limit,
            )
        except subprocess.TimeoutExpired as error:
            if self.trace:
                self.trace(full, "", f"timed out after {limit}s", -1)
            raise KubernetesError(f"kubectl timed out after {limit}s: {' '.join(full)}",
                                  stdout=error.stdout, stderr=error.stderr) from error
        if self.trace:
            self.trace(full, result.stdout, result.stderr, result.returncode)
        if result.returncode:
            detail = (result.stderr.strip() or result.stdout.strip())[-2000:]
            raise KubernetesError(f"kubectl failed ({result.returncode}): {detail}",
                                  stdout=result.stdout, stderr=result.stderr)
        return result.stdout

    def render_kustomize(self, overlay: Path) -> list[Mapping]:
        """本地渲染并转成 JSON 对象流；不创建或修改集群资源，沿用 trace。"""
        text = self.run(["kustomize", str(overlay)], timeout=120)
        return self.render_manifest("-", stdin=text)

    def render_manifest(self, path: str | Path, *, stdin: str | None = None) -> list[Mapping]:
        """将 YAML 文件或 stdin 转成对象流；仅执行客户端 dry-run。"""
        output = self.run(["create", "--dry-run=client", "--validate=false",
                           "-f", str(path), "-o", "json"], stdin=stdin)
        decoder = json.JSONDecoder()
        items = []
        while output.strip():
            obj, end = decoder.raw_decode(output.lstrip())
            output = output.lstrip()[end:]
            items.extend(obj["items"] if obj.get("kind") == "List" else [obj])
        return items

    def get(self, resource: str, name: str | None = None, *, namespace: str | None = None,
            all_namespaces: bool = False, selector: str | None = None) -> dict:
        """读取对象或对象列表；不存在时由 kubectl 报错。"""
        args = ["get", resource]
        if name:
            args.append(name)
        if namespace:
            args += ["-n", namespace]
        if all_namespaces:
            args.append("-A")
        if selector:
            args += ["-l", selector]
        args += ["-o", "json"]
        return json.loads(self.run(args))

    def get_optional(self, resource: str, name: str, namespace: str | None = None) -> dict | None:
        """读取对象；不存在返回 None。"""
        args = ["get", resource, name, "--ignore-not-found", "-o", "json"]
        if namespace:
            args += ["-n", namespace]
        text = self.run(args)
        return json.loads(text) if text.strip() else None

    def get_raw(self, path: str) -> dict:
        """读取 Kubernetes API 原始 JSON。"""
        return json.loads(self.run(["get", "--raw", path]))

    def apply(self, items: Sequence[Mapping], *, dry_run: bool = False) -> str:
        """以 JSON List 应用对象；dry_run 使用服务端校验。"""
        payload = json.dumps({"apiVersion": "v1", "kind": "List", "items": list(items)}, ensure_ascii=False)
        args = ["apply"]
        if dry_run:
            args.append("--dry-run=server")
        args += ["-f", "-"]
        return self.run(args, stdin=payload)

    def create(self, obj: Mapping) -> str:
        """创建单个对象。"""
        return self.run(["create", "-f", "-"], stdin=json.dumps(obj, ensure_ascii=False))

    def replace(self, obj: Mapping) -> str:
        """替换单个对象。"""
        return self.run(["replace", "-f", "-"], stdin=json.dumps(obj, ensure_ascii=False))

    def delete(self, resource: str, name: str, *, namespace: str | None = None,
               wait: bool = True, ignore_not_found: bool = True, timeout: float | None = None) -> str:
        """删除对象；默认等待删除完成。"""
        args = ["delete", resource, name]
        if namespace:
            args += ["-n", namespace]
        if ignore_not_found:
            args.append("--ignore-not-found")
        args.append(f"--wait={'true' if wait else 'false'}")
        return self.run(args, timeout=timeout)

    def exec(self, namespace: str, target: str, command: Sequence[str], *,
             timeout: float | None = None, stdin: str | None = None) -> str:
        """在 Pod/Deployment 中执行命令并返回 stdout。"""
        args = ["exec", "-n", namespace, target, "--", *command]
        if stdin is not None:
            args.insert(1, "-i")
        return self.run(args, stdin=stdin, timeout=timeout)

    def logs(self, namespace: str, pod: str, *, since_time: str) -> str:
        """获取指定 Pod 自 RFC 3339 时间戳起的日志。"""
        return self.run(["logs", pod, "-n", namespace, f"--since-time={since_time}"])

    def scale(self, kind: str, name: str, replicas: int, *, namespace: str) -> Mapping[str, object]:
        """调整工作负载副本；部署走带 current-replicas 校验的缩放。"""
        if kind.lower() == "deployment":
            return scale_deployment(
                kubeconfig=self.kubeconfig,
                context=self.context,
                namespace=namespace,
                deployment=name,
                replicas=replicas,
                timeout_seconds=self.request_timeout_seconds,
            )
        current = self.get(kind, name, namespace=namespace)
        response = json.loads(self.run([
            "scale", kind, name, "-n", namespace,
            f"--replicas={replicas}", f"--current-replicas={current['spec'].get('replicas', 1)}", "-o", "json",
        ]))
        return {
            "requestAccepted": True,
            "workload": name,
            "desiredReplicas": replicas,
            "resourceVersion": response["metadata"]["resourceVersion"],
        }

    def workload_pods(self, kind: str, name: str, *, namespace: str) -> list[dict]:
        """按工作负载 selector 读取 Pod；工作负载不存在返回空列表。"""
        workload = self.get_optional(kind, name, namespace)
        if not workload:
            return []
        selector = ",".join(f"{k}={v}" for k, v in workload["spec"]["selector"]["matchLabels"].items())
        return self.get("pods", namespace=namespace, selector=selector)["items"]

    def wait_workload(self, kind: str, name: str, *, namespace: str, replicas: int | None = None,
                      timeout: float | None = None, poll: float = 2) -> dict:
        """等待工作负载收敛到期望副本；更新成功不等于就绪。"""
        limit = timeout if timeout is not None else self.operation_timeout_seconds
        last: object = None
        end = time.monotonic() + limit
        while time.monotonic() < end:
            obj = self.get_optional(kind, name, namespace)
            if not obj:
                last = f"missing {kind}/{name}"
                time.sleep(poll)
                continue
            expected = obj["spec"].get("replicas", 1) if replicas is None else replicas
            status = obj.get("status", {})
            pods = self.workload_pods(kind, name, namespace=namespace)
            if expected == 0:
                if status.get("replicas", 0) == 0 and not pods:
                    return obj
                last = {"replicas": status.get("replicas", 0), "pods": len(pods)}
            else:
                active = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
                ready = all(
                    any(c["type"] == "Ready" and c["status"] == "True" for c in p.get("status", {}).get("conditions", []))
                    for p in active
                )
                if (status.get("observedGeneration", 0) >= obj["metadata"]["generation"]
                        and status.get("replicas", 0) == expected
                        and status.get("readyReplicas", 0) == expected
                        and len(active) == expected and len(pods) == expected and ready):
                    return obj
                last = {"replicas": status.get("replicas", 0), "ready": status.get("readyReplicas", 0),
                        "pods": len(pods), "readyPods": ready}
            time.sleep(poll)
        raise KubernetesError(f"Timed out waiting for {kind}/{name} replicas={replicas}; last={last}")

    def wait_for(self, description: str, predicate: Callable[[], object], *, timeout: float | None = None,
                 poll: float = 2) -> object:
        """轮询一个布尔/返回真值的谓词。"""
        limit = timeout if timeout is not None else self.operation_timeout_seconds
        end = time.monotonic() + limit
        last: object = None
        while time.monotonic() < end:
            try:
                value = predicate()
            except Exception as error:  # 轮询期间保留最后一次错误
                last = str(error)
            else:
                if value:
                    return value
                last = value
            time.sleep(poll)
        raise KubernetesError(f"Timed out: {description}; last={last}")

    def nodes(self) -> list[dict]:
        return self.get("nodes")["items"]

    def pod_metrics(self, namespace: str) -> dict:
        return self.get_raw(f"/apis/metrics.k8s.io/v1beta1/namespaces/{namespace}/pods")

    def node_metrics(self) -> dict:
        return self.get_raw("/apis/metrics.k8s.io/v1beta1/nodes")

    def apiservice(self, name: str) -> dict | None:
        return self.get_optional("apiservice", name)


def read_resources(*, kubeconfig: Path, context: str, namespace: str,
                   deployments: Sequence[str], timeout_seconds: float) -> Mapping[str, object]:
    if not namespace or not deployments:
        raise ValueError("Namespace and deployment names are required")
    base = command(kubeconfig=kubeconfig, context=context, timeout_seconds=timeout_seconds)
    nodes = invoke(base + ["get", "nodes", "-o", "json"], timeout_seconds)["items"]
    pods = invoke(base + ["get", "pods", "-A", "-o", "json"], timeout_seconds)["items"]
    workloads = invoke(base + ["get", "deployments", *deployments, "-n", namespace, "-o", "json"], timeout_seconds)
    workloads = workloads.get("items", [workloads])
    quotas = invoke(base + ["get", "resourcequotas", "-n", namespace, "-o", "json"], timeout_seconds)["items"]
    replica_sets = invoke(base + ["get", "replicasets", "-n", namespace, "-o", "json"], timeout_seconds)["items"]
    events = invoke(base + ["get", "events", "-n", namespace, "-o", "json"], timeout_seconds)["items"]
    normalized = []
    for node in nodes:
        committed = dict.fromkeys(("cpu", "memory"), Decimal(0))
        for pod in pods:
            if pod["spec"].get("nodeName") == node["metadata"]["name"] and pod["status"]["phase"] not in ("Succeeded", "Failed"):
                requests = effective_requests(pod)
                committed = {k: committed[k] + requests[k] for k in committed}
        alloc = node["status"]["allocatable"]
        normalized.append({"name": node["metadata"]["name"], "allocatableCpuMilli": str(quantity(alloc["cpu"]) * 1000),
                           "allocatableMemoryBytes": str(quantity(alloc["memory"])),
                           "committedCpuMilli": str(committed["cpu"] * 1000), "committedMemoryBytes": str(committed["memory"]),
                           "freeCpuMilli": str((quantity(alloc["cpu"]) - committed["cpu"]) * 1000),
                           "freeMemoryBytes": str(quantity(alloc["memory"]) - committed["memory"])})
    return {"observedAt": datetime.now(timezone.utc).isoformat(), "context": context, "namespace": namespace,
            "nodes": nodes, "pods": pods, "deployments": workloads, "nodeResources": normalized,
            "namespaceQuotas": quotas, "replicaSets": replica_sets, "events": events}


def scale_deployment(*, kubeconfig: Path, context: str, namespace: str,
                     deployment: str, replicas: int, timeout_seconds: float) -> Mapping[str, object]:
    if not namespace or not deployment or isinstance(replicas, bool) or not isinstance(replicas, int) or replicas < 0:
        raise ValueError("Explicit namespace/deployment and non-negative integer replicas required")
    base = command(kubeconfig=kubeconfig, context=context, timeout_seconds=timeout_seconds)
    before = invoke(base + ["get", "deployment", deployment, "-n", namespace, "-o", "json"], timeout_seconds)
    response = invoke(base + ["scale", "deployment", deployment, "-n", namespace, f"--replicas={replicas}",
                             f"--current-replicas={before['spec'].get('replicas', 1)}", "-o", "json"], timeout_seconds)
    after = invoke(base + ["get", "deployment", deployment, "-n", namespace, "-o", "json"], timeout_seconds)
    status = after.get("status", {})
    converged = (status.get("observedGeneration", 0) >= after["metadata"]["generation"]
                 and status.get("replicas", 0) == replicas and status.get("readyReplicas", 0) == replicas)
    return {"requestAccepted": True, "deployment": deployment, "desiredReplicas": replicas,
            "actualReplicas": status.get("replicas", 0), "readyReplicas": status.get("readyReplicas", 0),
            "converged": converged, "resourceVersion": response["metadata"]["resourceVersion"]}
