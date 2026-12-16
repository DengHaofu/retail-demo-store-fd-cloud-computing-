"""autoscaler 入口的离线测试：配置校验与命令退出码；不启动控制循环。"""
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from autoscaler.main import ConfigError, load_config, main

# Single source of truth for the policy (A's deploy flow renders it into the ConfigMap).
PARAMS = Path(__file__).resolve().parents[2] / "deploy" / "control" / "autoscaler" / "params.json"
TEST_NAMESPACE = "retail-test"


def runtime_config() -> dict:
    """Mimic the CLI: drop the placeholder-only key and inject the derived namespace."""
    data = json.loads(PARAMS.read_text(encoding="utf-8"))
    data.pop("reservationReplicas")
    data["namespace"] = TEST_NAMESPACE
    return data


def write_config(folder: str, data: dict) -> Path:
    path = Path(folder) / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class ConfigTest(unittest.TestCase):
    def test_shipped_params_are_valid(self):
        with tempfile.TemporaryDirectory() as folder:
            config, digest = load_config(write_config(folder, runtime_config()))
        self.assertEqual(config["namespace"], TEST_NAMESPACE)
        self.assertNotIn("reservationReplicas", config)
        self.assertEqual(len(digest), 64)

    def test_shipped_params_are_still_provisional(self):
        # Keep the development marker until S0 calibration freezes the policy.
        self.assertIn("PROVISIONAL", runtime_config()["policy"]["note"])

    def test_missing_keys_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "c.json"
            path.write_text(json.dumps({"namespace": "x"}), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(path)

    def test_bad_policy_rejected(self):
        data = runtime_config()
        data["policy"]["services"][0]["minReplicas"] = 0
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ConfigError):
                load_config(write_config(folder, data))


class MainContractTest(unittest.TestCase):
    def test_missing_config_exits_1(self):
        with redirect_stderr(StringIO()):
            self.assertEqual(main(["start", "--config", "does-not-exist.json"]), 1)

    def test_stop_is_not_an_in_cluster_command(self):
        with tempfile.TemporaryDirectory() as folder, redirect_stderr(StringIO()):
            self.assertEqual(main(["stop", "--config", str(write_config(folder, runtime_config()))]), 2)

    def test_usage_error_exits_2(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as caught:
            main(["bogus"])
        self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
