"""Offline checks for projected ServiceAccount credentials and API responses."""
import io
import json
import os
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from . import KubernetesError, incluster


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.token = self.root / "token"
        self.token.write_text("token-one", encoding="ascii")
        (self.root / "ca.crt").touch()
        self.enterContext(patch.dict(os.environ, {"KUBERNETES_SERVICE_HOST": "fd00::1",
                                                "KUBERNETES_SERVICE_PORT": "443"}))
        self.config = incluster.load_config(self.root)
        self.enterContext(patch.object(incluster, "load_config", return_value=self.config))
        self.ssl = self.enterContext(patch.object(ssl, "create_default_context"))
        self.build = self.enterContext(patch.object(incluster, "build_opener"))
        self.open = self.build.return_value.open
        self.read = self.open.return_value.__enter__.return_value.read
        self.read.return_value = b'{"items":[]}'

    def test_rotation_ca_proxy_timeout_and_patch(self):
        self.assertEqual(incluster.request("/api/v1/pods"), {"items": []})
        first = self.open.call_args.args[0]
        self.assertEqual(first.full_url, "https://[fd00::1]:443/api/v1/pods")
        self.assertEqual(first.get_header("Authorization"), "Bearer token-one")
        self.assertNotIn("Authorization", first.headers)
        self.assertEqual(self.build.call_args.args[0].proxies, {})
        self.ssl.assert_called_once_with(cafile=str(self.root / "ca.crt"))
        self.token.write_text("token-two", encoding="ascii")
        body = {"spec": {"replicas": 3}}
        incluster.request("/scale", "PATCH", body, timeout=5)
        req = self.open.call_args.args[0]
        self.assertEqual(self.open.call_args.kwargs["timeout"], 5)
        self.assertEqual(req.get_method(), "PATCH")
        self.assertEqual(req.get_header("Authorization"), "Bearer token-two")
        self.assertEqual(req.get_header("Content-type"), "application/merge-patch+json")
        self.assertEqual(json.loads(req.data), body)

    def test_failures_hide_credentials(self):
        for exc in (TimeoutError("token-one"), HTTPError("url", 403, "token-one", {}, io.BytesIO(b"token-one"))):
            self.open.side_effect = exc
            with self.assertRaises(KubernetesError) as raised:
                incluster.request("/pods")
            self.assertNotIn("token-one", str(raised.exception))
            if isinstance(exc, HTTPError):
                self.assertIn("403", str(raised.exception))

    def test_no_fallback_when_credentials_fail(self):
        self.ssl.side_effect = ssl.SSLError("invalid certificate")
        with self.assertRaises(KubernetesError):
            incluster.request("/pods")
        self.ssl.side_effect = None
        self.token.unlink()
        with self.assertRaises(KubernetesError):
            incluster.request("/pods")
        self.open.assert_not_called()

    def test_invalid_api_response(self):
        for data in (b"", b"{}", b"[]", b"null", b"bad json", bytes([255])):
            self.read.return_value = data
            with self.subTest(data=data), self.assertRaises(KubernetesError):
                incluster.request("/scale", "PATCH", {"spec": {"replicas": 1}})


class MountTests(unittest.TestCase):
    def test_missing_ca(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"KUBERNETES_SERVICE_HOST": "host"}):
            root = Path(directory)
            (root / "token").touch()
            with self.assertRaises(KubernetesError):
                incluster.load_config(root)
