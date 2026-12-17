"""api 的离线测试：状态板与本机回环 HTTP；不访问集群。"""
import json
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

from autoscaler import api

SUMMARY = {"ts": "2026-12-13T12:00:00+00:00", "ok": True, "durationSeconds": 0.2,
           "execution": {"catalog": {"status": "accepted"}},
           "services": {"catalog": {"desired": 1, "final": 3, "fairShare": 3,
                                    "budget": {"unmetReplicas": 0}}}}


class BoardTest(unittest.TestCase):
    def test_ready_only_after_config_and_successful_cycle(self):
        board = api.StatusBoard()
        self.assertEqual(api.readyz(board)[0], 503)
        board.mark_config("abc")
        self.assertEqual(api.readyz(board)[0], 503)
        board.update(SUMMARY)
        self.assertEqual(api.readyz(board)[0], 200)
        board.mark_stopping()
        self.assertEqual(api.readyz(board)[0], 503)
        self.assertEqual(api.healthz(board)[0], 200)

    def test_failed_cycle_drops_readiness_until_next_success(self):
        board = api.StatusBoard()
        board.mark_config("abc")
        board.update(SUMMARY)
        board.update({"ts": "later", "ok": False, "stage": "execute",
                      "execution": {"catalog": {"status": "failed"}}})
        code, payload = api.readyz(board)
        self.assertEqual(code, 503)
        self.assertEqual(payload["lastSuccessAt"], SUMMARY["ts"])
        board.update(SUMMARY)
        self.assertEqual(api.readyz(board)[0], 200)

    def test_metrics_text(self):
        board = api.StatusBoard()
        board.update(SUMMARY)
        board.update({"ts": "x", "ok": False, "error": "boom"})
        text = api.metrics(board)
        self.assertIn("autoscaler_cycles_total 2", text)
        self.assertIn("autoscaler_cycle_errors_total 1", text)
        self.assertIn("autoscaler_replica_writes_total 1", text)

    def test_http_server_is_read_only(self):
        board = api.StatusBoard()
        board.mark_config("abc")
        board.update(SUMMARY)
        server = api.serve(board, host="127.0.0.1", port=0)
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            opener = build_opener(ProxyHandler({}))
            with opener.open(base + "/status", timeout=5) as response:
                self.assertEqual(json.loads(response.read())["cyclesTotal"], 1)
            with opener.open(base + "/metrics", timeout=5) as response:
                self.assertIn(b'autoscaler_final_replicas{service="catalog"} 3', response.read())
            with self.assertRaises(HTTPError):
                opener.open(base + "/status", data=b"{}", timeout=5)  # POST is not served
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
