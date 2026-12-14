"""ServiceAccount transport. Read projected credentials on each request."""
from __future__ import annotations

import json
import os
import ssl
from collections.abc import Mapping
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from .client import KubernetesError

SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def load_config(root: Path = SERVICE_ACCOUNT) -> Mapping[str, str]:
    host = os.environ.get("KUBERNETES_SERVICE_HOST")
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    if not host:
        raise KubernetesError("KUBERNETES_SERVICE_HOST missing: not running in a cluster")
    token, ca = root / "token", root / "ca.crt"
    try:
        if not token.is_file() or not ca.is_file():
            raise KubernetesError("ServiceAccount token or CA missing")
    except OSError:
        raise KubernetesError("Cannot access ServiceAccount mount") from None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return {"server": f"https://{host}:{port}", "tokenFile": str(token), "caFile": str(ca)}


def request(path: str, method: str = "GET", body: Mapping[str, object] | None = None,
            *, timeout: float = 10) -> Mapping[str, object]:
    """Send one authenticated request. Never replay writes or expose response bodies."""
    if not path.startswith("/") or path.startswith("//"):
        raise KubernetesError("Expected an absolute Kubernetes API path")
    config = load_config()
    try:
        token = Path(config["tokenFile"]).read_text(encoding="ascii").strip()
        if not token or any(ch.isspace() for ch in token):
            raise KubernetesError("Invalid ServiceAccount token")
        context = ssl.create_default_context(cafile=config["caFile"])
    except (OSError, ValueError):
        raise KubernetesError("Cannot load ServiceAccount token or CA") from None

    content_type = "application/merge-patch+json" if method == "PATCH" else "application/json"
    try:
        data = None if body is None else json.dumps(dict(body), allow_nan=False).encode()
        req = Request(config["server"] + path, data=data, method=method,
                      headers={"Accept": "application/json", "Content-Type": content_type})
        # Redirects must never carry the ServiceAccount token.
        req.add_unredirected_header("Authorization", f"Bearer {token}")
        opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context))
        with opener.open(req, timeout=timeout) as response:
            payload = response.read()
    except HTTPError as error:
        error.close()
        raise KubernetesError(f"{method} {path}: HTTP {error.code}") from None
    except (OSError, HTTPException, ValueError, TypeError) as error:
        raise KubernetesError(f"{method} {path}: {type(error).__name__}") from None
    try:
        result = json.loads(payload.decode("utf-8"))
    except ValueError:
        raise KubernetesError(f"{method} {path}: missing or malformed JSON response") from None
    if not isinstance(result, dict) or not result:
        raise KubernetesError(f"{method} {path}: expected a nonempty JSON object")
    return result
