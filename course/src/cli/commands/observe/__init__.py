"""在前台采集指标和事件，逐个窗口写入 cluster.jsonl 和 events.jsonl。

cli.services.shared.events 负责转换事件，cli.services.records 在采样结束时汇总记录。
"""
