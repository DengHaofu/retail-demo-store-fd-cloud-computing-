"""用虚拟时钟和模拟 HTTP 响应离线运行 Node 压测执行器。"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path


HARNESS = """
const { EventEmitter } = require('events');
const PARAMS = {
  windowSeconds: 2, drainSeconds: 1, ratesPerSecond: [4, 4],
  maxConcurrency: 1, timeoutMs: 1000,
  mix: { browse: 1, cart: 0, checkout: 0 }, endpoints: { catalog: 'mock' },
};
Math.random = () => 0.5;

// 每次执行最早到期的定时器，让 Promise 回调在下一次计时前完成。
let now = 0;
const timers = [];
Date.now = () => now;
global.setTimeout = (callback, delay) => {
  timers.push({ at: now + delay, callback });
  setImmediate(() => {
    timers.sort((a, b) => a.at - b.at);
    const next = timers.shift();
    now = next.at;
    next.callback();
  });
};

require('http').request = (url, options, respond) => {
  const req = new EventEmitter();
  req.setTimeout = () => {};
  req.end = () => setTimeout(() => {
    const res = new EventEmitter();
    res.statusCode = 200;
    respond(res);
    res.emit('data', '[{"id":"product"}]');
    res.emit('end');
  }, responseMs);
  return req;
};
"""


@unittest.skipUnless(shutil.which("node"), "需要本机 Node.js 执行压测调度测试")
class ExecutorTest(unittest.TestCase):
    def test_concurrency_limit_only_skips_busy_arrivals(self):
        script = Path(__file__).with_name("executor.js").read_text(encoding="utf-8")
        # 每 250ms 到达一个浏览流程，每个流程有两次 HTTP 请求。
        for response_ms, expected in [(5, 8), (150, 4)]:
            with self.subTest(response_ms=response_ms):
                result = subprocess.run(
                    ["node", "-"], input=f"const responseMs = {response_ms};\n" + HARNESS + script,
                    capture_output=True, encoding="utf-8", timeout=5, check=True,
                )
                row = json.loads(result.stdout)
                self.assertEqual(row["targetArrivals"], 8)
                self.assertEqual(row["issued"], expected)
                self.assertEqual(row["unissued"], 8 - expected)
                self.assertEqual(row["results"]["success"], expected)
