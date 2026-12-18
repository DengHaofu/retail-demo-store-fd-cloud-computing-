"""验证启动配置、进程内依赖共享和信号收尾，无需访问集群。"""
from contextlib import redirect_stderr
import hashlib
from io import StringIO
import signal
import tempfile
import unittest
from unittest.mock import patch

from autoscaler import main, runtime
from autoscaler.test_autoscaler import runtime_config, write_config


class RuntimeTest(unittest.TestCase):
    def test_one_view_with_the_configured_request_timeout(self):
        data = runtime_config()
        data.update(requestTimeoutSeconds=3, metricsPort=9091, dryRun=True)
        config = runtime.parse_config(data)
        with patch("lib.kubernetes.incluster.request", return_value={"items": []}) as request:
            controller = runtime.build_controller(config)
            self.assertIs(controller.policy, config.policy)
            self.assertTrue(controller.dry_run)
            self.assertEqual(controller.interval_seconds, data["intervalSeconds"])
            self.assertEqual((controller.metrics.port, controller.metrics.timeout), (9091, 3))
            view = controller.resources.view
            self.assertIs(view, controller.metrics.view)
            self.assertIs(view, controller.executor.view)
            request.assert_not_called()
            view.nodes()
            view.pod_metrics()
            controller.executor.apply({"catalog": 2})
        self.assertEqual([call.kwargs["timeout"] for call in request.call_args_list], [3, 3, 3])
        self.assertEqual(request.call_args.args[1], "PATCH")

    def test_start_parses_once_and_terminates_without_another_cycle(self):
        data = runtime_config()
        handlers = {}

        def serve(board, *, port):
            self.assertEqual(board.snapshot()["configSha256"], digest)
            self.assertEqual(port, data["httpPort"])
            # 在第一轮前模拟停机，避免触及网络和系统信号处理器。
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            self.assertTrue(board.snapshot()["stopping"])
            return server

        with (tempfile.TemporaryDirectory() as folder, redirect_stderr(StringIO()),
              patch("autoscaler.main.signal.signal", side_effect=handlers.__setitem__),
              patch("autoscaler.main.api.serve", side_effect=serve) as mock_serve,
              patch("autoscaler.runtime.parse_policy", wraps=runtime.parse_policy) as parse,
              patch("lib.kubernetes.incluster.request") as request):
            server = mock_serve.return_value
            path = write_config(folder, data)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(main.start(path), 0)
        parse.assert_called_once_with(data["policy"])
        request.assert_not_called()
        self.assertTrue(mock_serve.call_args.args[0].snapshot()["stopped"])
        server.shutdown.assert_called_once_with()
        server.server_close.assert_called_once_with()
