"""共用指标访问（T02 维护）：Prometheus 文本解析、metrics-server 用量、应用 /metrics 抓取。

采集口径见 course/docs/tasks/T02_字段字典.md；本层只做取数与解析，
不决定伸缩行为，也不得把缺失或异常响应替换为零。
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.request import ProxyHandler, Request, build_opener

from lib.kubernetes import Cluster, KubernetesError, quantity

# 业务服务的指标端点与健康检查/抓取路径；用于剔除探针与监控流量（T02 口径）。
METRICS_PATH = {"catalog": "/metrics"}
DEFAULT_METRICS_PATH = "/actuator/prometheus"
EXCLUDED_ROUTES = {
    "catalog": ("/health", "/metrics", "/favicon.ico"),
}
DEFAULT_EXCLUDED_PREFIXES = ("/actuator",)

# 集群内 HTTP 抓取器：在固定执行器 Pod 里跑有界 Node 进程，GET 一个 URL 并回传状态与正文。
_HTTP_GET = (
    "const http=require('http');const u=process.argv[1];const t=Number(process.argv[2]);"
    "const r=http.get(u,{agent:false},s=>{let b='';s.on('data',c=>b+=c);"
    "s.on('end',()=>{process.stdout.write(JSON.stringify({status:s.statusCode,body:b}));});});"
    "r.on('error',e=>{console.error('HTTP_ERROR '+e.message);process.exit(3)});"
    "r.setTimeout(t,()=>r.destroy(new Error('timeout')));"
)


class MetricsError(RuntimeError):
    """指标取数失败；调用方据此标记窗口无效，不得当成零。"""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------- Prometheus 文本

_NAME = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*")
_LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"')


def _split_sample(line: str) -> tuple[str, str, str]:
    """拆出指标名、标签段（允许值内出现 {}）、数值段；非法行抛 MetricsError。"""
    name_match = _NAME.match(line)
    if not name_match:
        raise MetricsError(f"Bad metric name: {line[:120]}")
    name = name_match.group(0)
    rest = line[name_match.end():]
    label_text = ""
    if rest.startswith("{"):
        index, in_quote, escaped = 1, False, False
        while index < len(rest):
            char = rest[index]
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_quote = not in_quote
            elif char == "}" and not in_quote:
                break
            index += 1
        else:
            raise MetricsError(f"Unterminated label block: {line[:120]}")
        label_text = rest[1:index]
        rest = rest[index + 1:]
    return name, label_text, rest.strip()


def parse_text(text: str) -> list[dict[str, object]]:
    """解析 Prometheus 文本 exposition；忽略注释与空行，非法行报错。"""
    samples: list[dict[str, object]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            name, label_text, value_text = _split_sample(line)
        except MetricsError as error:
            raise MetricsError(f"Unparseable metrics line {number}: {error}") from error
        parts = value_text.split()
        if not parts:
            raise MetricsError(f"Missing sample value at line {number}")
        try:
            value = float(parts[0])
        except ValueError as error:
            raise MetricsError(f"Bad sample value at line {number}: {parts[0]}") from error
        labels = {m.group(1): m.group(2).replace('\\"', '"').replace("\\\\", "\\")
                  for m in _LABEL.finditer(label_text)}
        samples.append({"metric": name, "labels": labels, "value": value,
                        **({"timestampMs": int(parts[1])} if len(parts) > 1 else {})})
    return samples


_EXPRESSION = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{\s*([^{}]*)\s*\})?$"
)
_MATCHER = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*(=~|!~|!=|=)\s*"((?:[^"\\]|\\.)*)"')


def select(samples: Sequence[Mapping[str, object]], expression: str) -> list[Mapping[str, object]]:
    """按 `name{label="v", label=~"re", label!="v", label!~"re"}` 筛选序列。"""
    match = _EXPRESSION.match(expression.strip())
    if not match:
        raise MetricsError(f"Unsupported expression: {expression!r}")
    name, matcher_text = match.groups()
    matchers = []
    for item in _MATCHER.finditer(matcher_text or ""):
        label, operator, value = item.groups()
        matchers.append((label, operator, value.replace('\\"', '"')))

    def ok(sample: Mapping[str, object]) -> bool:
        if sample["metric"] != name:
            return False
        labels = sample["labels"]
        assert isinstance(labels, Mapping)
        for label, operator, value in matchers:
            actual = str(labels.get(label, ""))
            if operator == "=" and actual != value:
                return False
            if operator == "!=" and actual == value:
                return False
            if operator == "=~" and not re.fullmatch(value, actual):
                return False
            if operator == "!~" and re.fullmatch(value, actual):
                return False
        return True

    return [sample for sample in samples if ok(sample)]


def _direct_fetch(endpoint: str, timeout_seconds: float) -> str:
    """宿主机直连抓取（例如 port-forward 场景）；集群内抓取由调用方注入 fetch。"""
    opener = build_opener(ProxyHandler({}))
    with opener.open(Request(endpoint), timeout=timeout_seconds) as response:
        return response.read().decode("utf-8")


def query(
    *,
    endpoint: str,
    expression: str,
    at: datetime,
    timeout_seconds: float,
    fetch: Callable[[str, float], str] | None = None,
) -> Mapping[str, object]:
    """查询一个 Prometheus 文本端点并筛选序列。

    返回数据时间、筛选表达式、匹配序列与有效性；抓取或解析失败时
    `valid=false` 并带 `error`，不把缺失响应替换成零值。
    """
    fetcher = fetch or _direct_fetch
    result: dict[str, object] = {
        "endpoint": endpoint, "expression": expression,
        "at": at.isoformat(), "valid": False, "series": [],
    }
    try:
        text = fetcher(endpoint, timeout_seconds)
        matched = select(parse_text(text), expression)
    except Exception as error:
        result["error"] = str(error)
        result["scrapedAt"] = utc_now().isoformat()
        return result
    result.update({
        "valid": True,
        "scrapedAt": utc_now().isoformat(),
        "series": [{"metric": s["metric"], "labels": s["labels"], "value": s["value"]}
                   for s in matched],
    })
    return result


# ---------------------------------------------------------------------- 应用 /metrics 抓取

def metrics_path(service: str) -> str:
    return METRICS_PATH.get(service, DEFAULT_METRICS_PATH)


def request_counter_name(service: str) -> str:
    """返回服务暴露的 HTTP 请求计数器名，供直接查询与本地筛选共用。"""
    return "gin_requests_total" if service == "catalog" else "http_server_requests_seconds_count"


def scrape_pod(
    cluster: Cluster,
    *,
    namespace: str,
    executor: str,
    pod_ip: str,
    service: str,
    timeout_seconds: float = 10,
) -> str:
    """经集群内执行器抓取某个 Pod 的指标端点，返回原始文本；失败抛 MetricsError。"""
    url = f"http://{pod_ip}:8080{metrics_path(service)}"
    try:
        raw = cluster.exec(
            namespace,
            executor,
            ["node", "-e", _HTTP_GET, url, str(int(timeout_seconds * 1000))],
            timeout=timeout_seconds + 15,
        )
    except KubernetesError as error:
        raise MetricsError(f"scrape {url} via {executor} failed: {error}") from error
    try:
        result = json.loads(raw)
    except json.JSONDecodeError as error:
        raise MetricsError(f"scrape {url} returned unparseable output: {raw[:200]!r}") from error
    status = int(result.get("status", 0))
    if status != 200:
        raise MetricsError(f"scrape {url} returned HTTP {status}")
    return str(result.get("body", ""))


def request_route(sample: Mapping[str, object], service: str) -> str:
    """提取请求路由。Catalog 的 Gin 指标使用 url，Spring 使用 uri。"""
    labels = sample["labels"]
    assert isinstance(labels, Mapping)
    keys = ("route", "url", "path", "uri") if service == "catalog" else ("uri", "route")
    return next((str(labels[key]) for key in keys if key in labels), "")


def business_route(sample: Mapping[str, object], service: str) -> bool:
    """判断一个请求计数样本是否属于业务流量（剔除健康检查与监控抓取）。"""
    route = request_route(sample, service)
    if service in EXCLUDED_ROUTES:
        return route not in EXCLUDED_ROUTES[service]
    return not any(route.startswith(prefix) for prefix in DEFAULT_EXCLUDED_PREFIXES)


def request_counter_samples(samples: Sequence[Mapping[str, object]], service: str) -> list[Mapping[str, object]]:
    """从解析后的样本中挑出该服务的业务请求计数序列。"""
    counters = select(samples, request_counter_name(service))
    return [sample for sample in counters if business_route(sample, service)]


def request_total(samples: Sequence[Mapping[str, object]], service: str) -> float:
    """业务请求累计计数（含成功与失败）。

    没有任何匹配的业务计数序列时抛 MetricsError——缺失不等于零流量；
    计数器真实为零（序列为 0）是合法值，照常返回。
    """
    counters = request_counter_samples(samples, service)
    if not counters:
        raise MetricsError(f"no business request counter series for {service}")
    return float(sum(float(sample["value"]) for sample in counters))


def scrape_request_totals(
    cluster: Cluster,
    *,
    namespace: str,
    executor: str,
    service: str,
    pods: Sequence[Mapping],
    timeout_seconds: float = 10,
    max_workers: int = 8,
) -> dict[str, dict[str, object]]:
    """逐 Pod 抓取业务请求累计计数；单 Pod 失败只标记该 Pod，不影响其他 Pod。

    query pods 与 observe 共用的唯一抓取实现；并行抓取。
    返回 {uid: {"pod", "requestsTotal", "scrapedAt", "valid", "error"?}}；
    valid=false 时 requestsTotal 为 None，绝不填零。
    """
    def one(pod: Mapping) -> tuple[str, dict[str, object]]:
        metadata = pod.get("metadata", {})
        uid = str(metadata.get("uid", ""))
        name = str(metadata.get("name", ""))
        entry: dict[str, object] = {"pod": name, "requestsTotal": None,
                                    "scrapedAt": utc_now().isoformat(), "valid": False}
        pod_ip = (pod.get("status") or {}).get("podIP")
        try:
            if not pod_ip:
                raise MetricsError("pod has no IP yet")
            text = scrape_pod(cluster, namespace=namespace, executor=executor,
                              pod_ip=str(pod_ip), service=service,
                              timeout_seconds=timeout_seconds)
            entry["requestsTotal"] = request_total(parse_text(text), service)
            entry["valid"] = True
        except Exception as error:
            entry["error"] = str(error)
        return uid, entry

    if not pods:
        return {}
    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(pods)))) as pool:
        return dict(pool.map(one, pods))


def counter_delta(
    before: Mapping[str, Mapping[str, object]],
    after: Mapping[str, Mapping[str, object]],
) -> Mapping[str, object]:
    """计算两次抓取之间的逐 Pod 增量与服务合计；计数器重置或缺失记为无效。

    返回 {"pods": {uid: delta|None}, "total": float|None, "valid": bool, "partial": bool}；
    任一 Pod 无效则 total=None 且 valid=false（partial 表示部分 Pod 有效）。
    """
    deltas: dict[str, object] = {}
    valid_uids = 0
    for uid, current in after.items():
        previous = before.get(uid)
        if not current.get("valid") or not previous or not previous.get("valid"):
            deltas[uid] = None
            continue
        delta = float(current["requestsTotal"]) - float(previous["requestsTotal"])  # type: ignore[arg-type]
        if delta < 0:  # 计数器重置（进程重启但 UID 未变）无法归因，标记无效
            deltas[uid] = None
            continue
        deltas[uid] = delta
        valid_uids += 1
    valid = bool(after) and valid_uids == len(after)
    total = sum(value for value in deltas.values() if isinstance(value, float))
    return {"pods": deltas, "total": total if valid else None,
            "valid": valid, "partial": 0 < valid_uids < len(after)}


# ---------------------------------------------------------------------- metrics-server 用量

def pod_usage(cluster: Cluster, namespace: str) -> dict[str, dict[str, object]]:
    """metrics.k8s.io 的 Pod CPU/内存用量；失败抛 MetricsError，不填零。"""
    try:
        data = cluster.pod_metrics(namespace)
    except KubernetesError as error:
        raise MetricsError(f"metrics.k8s.io pods unavailable: {error}") from error
    usage: dict[str, dict[str, object]] = {}
    for pod in data.get("items", []):
        name = str(pod["metadata"]["name"])
        usage[name] = {
            "timestamp": pod.get("timestamp"),
            "window": pod.get("window"),
            "cpuMilli": float(sum(quantity(c["usage"]["cpu"]) * 1000 for c in pod.get("containers", []))),
            "memoryMi": float(sum(quantity(c["usage"]["memory"]) / 1024**2 for c in pod.get("containers", []))),
        }
    return usage


def node_usage(cluster: Cluster) -> dict[str, dict[str, object]]:
    """metrics.k8s.io 的节点 CPU/内存用量；失败抛 MetricsError，不填零。"""
    try:
        data = cluster.node_metrics()
    except KubernetesError as error:
        raise MetricsError(f"metrics.k8s.io nodes unavailable: {error}") from error
    usage: dict[str, dict[str, object]] = {}
    for node in data.get("items", []):
        name = str(node["metadata"]["name"])
        usage[name] = {
            "timestamp": node.get("timestamp"),
            "window": node.get("window"),
            "cpuMilli": float(quantity(node["usage"]["cpu"]) * 1000),
            "memoryMi": float(quantity(node["usage"]["memory"]) / 1024**2),
        }
    return usage
