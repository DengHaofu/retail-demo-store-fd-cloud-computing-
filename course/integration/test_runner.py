"""离线验证场景选择、错误恢复及真实验收与只读查询的区别。"""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from . import runner


class SelectionTests(unittest.TestCase):
    def test_default_cases_and_optional_selection(self):
        args = runner.parse_args(["--confirm-namespace", "dev-sample", "--allow-restart", "--allow-restore"])
        self.assertEqual(args.cases, (
            "budget", "ownership", "shared", "persistence", "hpa-catalog", "hpa-carts", "restart", "restore",
        ))
        for optional in ("restart-desktop", "autoscaler"):
            self.assertIn(optional, runner.OPTIONAL_CASES)
            args = runner.parse_args(["--confirm-namespace", "dev-sample", "--cases", optional, "--allow-restart"])
            self.assertEqual(args.cases, (optional,))

    def test_invalid_selection_never_creates_a_session(self):
        with (patch("integration.platform.open_platform") as open_platform,
              contextlib.redirect_stderr(io.StringIO())):
            for cases in ("", " ", "budget,", "budget,budget", "unknown", "restart-desktop,restore",
                          "autoscaler,budget", "autoscaler,restart-desktop"):
                with self.subTest(cases=cases), self.assertRaises(SystemExit) as caught:
                    runner.main(["--confirm-namespace", "dev-sample", "--allow-restart",
                                 "--allow-restore", "--cases", cases])
                self.assertEqual(caught.exception.code, 2)
            open_platform.assert_not_called()

    def test_destructive_actions_require_confirmation(self):
        ns = ["--confirm-namespace", "dev-sample"]
        with (patch("integration.platform.open_platform") as open_platform,
              contextlib.redirect_stderr(io.StringIO())):
            for argv in ([], ["--cases", "budget"], ns, [*ns, "--allow-restore"], [*ns, "--allow-restart"],
                         [*ns, "--cases", "restart"], [*ns, "--cases", "restart-desktop"],
                         [*ns, "--cases", "restore"], [*ns, "--cases", "restore", "--allow-res"]):
                with self.subTest(argv=argv), self.assertRaises(SystemExit) as caught:
                    runner.main(argv)
                self.assertEqual(caught.exception.code, 2)
            open_platform.assert_not_called()


class RunnerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.root = Path(self.enterContext(directory))
        self.enterContext(patch("cli.services.shared.settings.REPO_ROOT", self.root))
        settings = self.enterContext(patch("cli.services.shared.settings.ProjectSettings")).return_value
        settings.resolve.return_value = self.root
        self.platform = self.enterContext(patch("integration.platform.open_platform"))
        self.env = self.platform.return_value.__enter__.return_value
        self.env.verify_fixed.return_value = {"mode": "fixed", "passed": True}
        self.run_case = self.enterContext(patch("integration.scenarios.run_case", return_value={"passed": True}))

    def invoke(self, cases: str, expected: int) -> dict:
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(runner.main(["--cases", cases, "--confirm-namespace", "dev-a"]), expected)
        result = json.loads(stdout.getvalue())
        saved = self.root / result["evidence"] / "result.json"
        self.assertEqual(result, json.loads(saved.read_text(encoding="utf-8")))
        return result

    def test_successful_subset_has_no_implicit_restore(self):
        result = self.invoke("shared,persistence", 0)
        self.assertTrue(result["passed"])
        self.assertEqual(result["selected"], ["shared", "persistence"])
        self.assertEqual(result["completed"], result["selected"])
        self.assertEqual(self.run_case.call_args_list, [call(self.env, "shared"), call(self.env, "persistence")])
        self.env.cli.assert_not_called()
        self.assertEqual(self.env.verify_fixed.call_count, 2)

    def test_failure_preserves_first_error_and_names_unexecuted_cases(self):
        failure = RuntimeError("sample failed")
        failure.add_note("could not revert replicas")
        self.run_case.side_effect = [{"passed": True}, failure]
        self.env.verify_fixed.side_effect = [{"mode": "fixed"}, RuntimeError("final check failed")]
        self.env.cli.side_effect = RuntimeError("unavailable")
        result = self.invoke("budget,shared,persistence", 1)
        self.assertFalse(result["passed"])
        self.assertEqual(result["completed"], ["budget"])
        self.assertEqual(result["failed"], ["shared"])
        self.assertEqual(result["notRun"], ["persistence"])
        self.assertEqual(result["error"], {"stage": "shared", "message": "sample failed"})
        self.assertEqual(result["cleanupErrors"], ["could not revert replicas", "final: final check failed"])
        self.assertEqual(self.env.cli.call_args_list, [call("status"), call("events")])

    def test_preflight_failure_stops_before_cases_or_cleanup(self):
        self.env.verify_fixed.side_effect = RuntimeError("wrong deployment")
        result = self.invoke("budget", 1)
        self.assertEqual(result["error"]["stage"], "preflight")
        self.assertEqual(result["notRun"], ["budget"])
        self.assertEqual(self.env.verify_fixed.call_count, 1)
        self.run_case.assert_not_called()

    def test_failed_final_check_is_a_failure(self):
        self.env.verify_fixed.side_effect = [{"mode": "fixed"}, RuntimeError("bad final state")]
        result = self.invoke("autoscaler", 1)
        self.assertFalse(result["passed"])
        self.assertEqual(result["error"]["stage"], "final")
        self.assertEqual(result["completed"], ["autoscaler"])

    def test_false_or_missing_outcome_is_a_failure(self):
        self.run_case.return_value = {"passed": False, "error": "not verified"}
        result = self.invoke("budget", 1)
        self.assertEqual(result["failed"], ["budget"])
        self.assertEqual(result["checks"]["budget"], {"passed": False, "error": "not verified"})
