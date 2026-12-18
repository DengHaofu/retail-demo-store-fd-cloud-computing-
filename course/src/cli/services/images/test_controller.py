"""离线验证 B2 镜像的构建输入、配置校验和节点导入流程。"""
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from lib.config import load

from .. import ServiceError as DeploymentError
from ..shared.settings import SRC_ROOT, ProjectSettings
from . import controller


class ControllerImageTests(unittest.TestCase):
    def setUp(self):
        self.lock = ProjectSettings().resolve("control/autoscaler/image.lock.json")
        self.inputs = load(self.lock)
        self.dockerfile = self.lock.with_name("Dockerfile")

    def test_validate_config_uses_selected_image_without_network(self):
        tools = MagicMock()
        config = '{"mode":"autoscaler"}'
        controller.validate_controller_config(tools, {"localRef": "test:b2"}, config)
        tools.docker_run.assert_called_once()
        args, kwargs = tools.docker_run.call_args
        self.assertEqual(args[:-1], ("run", "--rm", "--network", "none", "-i", "test:b2", "python", "-B", "-c"))
        self.assertIn("main.load_config", args[-1])
        self.assertEqual(kwargs, {"stdin": config})

    def test_context_and_source_hash(self):
        digest, files = controller.build_inputs(SRC_ROOT, self.dockerfile, self.inputs)
        self.assertIn("app/lib/kubernetes/incluster.py", files)
        self.assertFalse(any("test_" in f or "proposal" in f or "config.json" in f or
                             "private" in f or "/cli/" in f for f in files))
        with tempfile.TemporaryDirectory() as path:
            df = Path(path) / "Dockerfile"
            df.write_bytes(self.dockerfile.read_bytes() + b"\n")
            self.assertNotEqual(digest, controller.build_inputs(SRC_ROOT, df, self.inputs)[0])

    def test_only_runtime_sources_affect_image_tag(self):
        with tempfile.TemporaryDirectory() as directory:
            src = Path(directory)
            for package in ("autoscaler", "lib"):
                shutil.copytree(SRC_ROOT / package, src / package, ignore=shutil.ignore_patterns("__pycache__"))
            def digest():
                return controller.build_inputs(src, self.dockerfile, self.inputs)[0]
            before = digest()
            entry = src / "autoscaler/main.py"
            entry.write_bytes(entry.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
            self.assertEqual(digest(), before)
            (src / "lib/kubernetes/images.py").write_text("# unrelated host code")
            (src / "autoscaler/test_local.py").write_text("# unit test")
            self.assertEqual(digest(), before)
            (src / "autoscaler/main.py").write_text("# new controller")
            self.assertNotEqual(digest(), before)

    def test_cache_and_import_validation(self):
        sha = "1" * 64
        ref = self.inputs["repository"] + ":" + sha
        digest = "sha256:" + "2" * 64
        env = MagicMock(cluster_config={"docker": {"platform": "linux/amd64"}})
        env.resolve.return_value = self.lock
        env.docker_run.return_value = json.dumps([{"Os": "linux", "Architecture": "amd64",
            "Config": {"Labels": {"course.retail/source": sha}}}])
        with patch.object(controller, "build_inputs", return_value=(sha, {})), \
             patch.object(controller, "archive_config_digests", return_value={ref: digest}), \
             patch.object(controller.runtime, "node_images_ready", side_effect=[True, False, False, True, False, False]):
            config = {"imageLock": "lock"}
            self.assertEqual(controller.prepare(env, config)["configDigest"], digest)
            env.kind_load.assert_not_called()
            env.kind_load.return_value = {ref: "wrong"}
            with self.assertRaisesRegex(DeploymentError, "archive changed"):
                controller.prepare(env, config)
            env.kind_load.return_value = {ref: digest}
            controller.prepare(env, config)
            self.assertEqual(env.kind_load.call_count, 2)
            with self.assertRaisesRegex(DeploymentError, "mismatch on worker"):
                controller.prepare(env, config)

    def test_lost_lease_blocks_build_and_import(self):
        sha = "1" * 64
        ref = self.inputs["repository"] + ":" + sha
        tools = MagicMock(cluster_config={"docker": {"platform": "linux/amd64"}})
        tools.resolve.return_value = self.lock
        tools.check_lease.side_effect = DeploymentError("lease lost")
        tools.docker_run.return_value = json.dumps([{"Os": "linux", "Architecture": "amd64",
            "Config": {"Labels": {"course.retail/source": sha}}}])
        with patch.object(controller, "build_inputs", return_value=(sha, {})), \
             patch.object(controller, "archive_config_digests", return_value={ref: "digest"}), \
             patch.object(controller.runtime, "node_images_ready", return_value=False):
            for present in (False, True):
                with self.subTest(present=present), \
                     patch.object(controller.runtime, "present", return_value=present), \
                     self.assertRaisesRegex(DeploymentError, "lease lost"):
                    controller.prepare(tools, {"imageLock": "lock"})
        self.assertNotIn("build", [call.args[0] for call in tools.docker_run.call_args_list])
        tools.kind_load.assert_not_called()
