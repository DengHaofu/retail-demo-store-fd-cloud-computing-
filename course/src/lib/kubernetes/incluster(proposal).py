"""集群内传输：ServiceAccount token/CA 直连 API server。

PROPOSAL for course/src/lib/kubernetes/incluster.py (owner: A). Same two public
functions as A's stub; `request` gains an optional keyword `timeout`.

集群内运行是 autoscaler 的默认形态；token 与 CA 由挂载的 ServiceAccount
提供。本层仍是唯一集群访问入口，上层不得自行读取 token、拼接 HTTP 请求，
也不得回退到宿主 kubectl。
"""
from __future__ import annotations

import json
import os
import ssl
from collections.abc import Mapping
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from .client import KubernetesError

SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def load_config(root: Path = SERVICE_ACCOUNT) -> Mapping[str, object]:
    """从 ServiceAccount 挂载读取地址、token 与 CA；缺失必须报错。"""
    host = os.environ.get("KUBERNETES_SERVICE_HOST")
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    token_file, ca_file = root / "token", root / "ca.crt"
    if not host:
        raise KubernetesError("KUBERNETES_SERVICE_HOST not set: not running in a cluster")
    if not token_file.is_file() or not ca_file.is_file():
        raise KubernetesError(f"ServiceAccount token/CA missing under {root}")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # IPv6
    return {"server": f"https://{host}:{port}", "tokenFile": str(token_file), "caFile": str(ca_file)}


def request(
    path: str,
    method: str = "GET",
    body: Mapping[str, object] | None = None,
    *,
    timeout: float = 10,
) -> Mapping[str, object]:
    """发送单次集群 API 请求并解析响应；失败必须抛出，不降级为空。

    PATCH uses JSON merge patch (`application/merge-patch+json`), e.g. for
    `deployments/<name>/scale` with body {"spec": {"replicas": n}}.
    The token is re-read on every call because Kubernetes rotates it.
    """
    config = load_config()
    token = Path(str(config["tokenFile"])).read_text(encoding="utf-8").strip()
    context = ssl.create_default_context(cafile=str(config["caFile"]))
    data = None if body is None else json.dumps(body).encode("utf-8")
    content_type = "application/merge-patch+json" if method == "PATCH" else "application/json"
    req = Request(f"{config['server']}{path}", data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": content_type})
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context))
    try:
        with opener.open(req, timeout=timeout) as response:
            payload = response.read().decode("utf-8")
    except HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:500]
        raise KubernetesError(f"{method} {path} -> HTTP {error.code}: {detail}") from error
    except (URLError, OSError) as error:
        raise KubernetesError(f"{method} {path} failed: {error}") from error
    try:
        result = json.loads(payload) if payload else {}
    except json.JSONDecodeError as error:
        raise KubernetesError(f"{method} {path}: response is not JSON") from error
    if not isinstance(result, dict):
        raise KubernetesError(f"{method} {path}: response is not a JSON object")
    return result
