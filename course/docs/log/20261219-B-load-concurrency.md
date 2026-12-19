# 2026-12-19 B｜压测达到并发上限后继续按计划发压

- [PR #27](https://github.com/Jiadezhende/retail-demo-store/pull/27) · 分支 `codex/fix-load-concurrency` · 修复提交 `ae070b1` · 基线 `7018e9e`
- [T02 压测执行器](../../src/cli/commands/load/executor.js) 在每次计划发送时检查并发。原先提前检查会在名额释放前跳过窗口内所有后续流程。
- [离线回归](../../src/cli/commands/load/test_executor.py) 使用 Node.js 模拟 HTTP 和时钟。并发上限为 1，每 250 毫秒到达一个浏览流程。修复前两种场景均只发出 1 个。修复后，流程耗时 10 毫秒时发出 8 个，耗时 300 毫秒时发出 4 个、跳过 4 个。
- 另用真实计时和模拟 HTTP 让首个流程连接失败。4 个流程中，修复前只发出 1 个，修复后其余 3 个均成功，Python 结果解析通过。
- 在 `course/src` 下运行 `python -B -m unittest discover -s . -p "test_*.py"`，480 项通过。集成执行器离线测试 71 项通过。未在集群上发压。
