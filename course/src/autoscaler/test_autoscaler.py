"""autoscaler 入口的离线测试：配置校验与命令退出码；不启动控制循环。"""
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from autoscaler.main import ConfigError, load_config, main

CONFIG = Path(__file__).resolve().parents[2] / "deploy" / "autoscaler" / "config.json"


class ConfigTest(unittest.TestCase):
    def test_shipped_config_is_valid(self):
        config, digest = load_config(CONFIG)
        self.assertEqual(config["namespace"], "retail-dev")
        self.assertEqual(len(digest), 64)

    def test_missing_keys_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "c.json"
            path.write_text(json.dumps({"namespace": "x"}), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(path)

    def test_bad_policy_rejected(self):
        data = json.loads(CONFIG.read_text(encoding="utf-8"))
        data["policy"]["services"][0]["minReplicas"] = 0
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "c.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(path)


class MainContractTest(unittest.TestCase):
    def test_missing_config_exits_1(self):
        with redirect_stderr(StringIO()):
            self.assertEqual(main(["start", "--config", "does-not-exist.json"]), 1)

    def test_stop_is_not_an_in_cluster_command(self):
        with redirect_stderr(StringIO()):
            self.assertEqual(main(["stop", "--config", str(CONFIG)]), 2)

    def test_usage_error_exits_2(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as caught:
            main(["bogus"])
        self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
