# 拍卖标的操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `record_event` | inserted, seq |
| 2 | `advance_index` | applied_events, indexed_seq |
| 3 | `take_snapshot` | lot_count, indexed_seq |
| 4 | `publish_snapshot` | published |
| 5 | `search_lots` | total, category_counts |
| 6 | `record_event` | inserted, seq |
| 7 | `search_lots` | total, category_counts |
| 8 | `read_lot` | available |
| 9 | `advance_index` | applied_events, indexed_seq |
| 10 | `take_snapshot` | lot_count |
| 11 | `publish_snapshot` | published, previous_head |
| 12 | `record_event` | inserted, seq |
| 13 | `recover_projection` | lot_count |
| 14 | `advance_index` | applied_events, indexed_seq |
| 15 | `take_snapshot` | lot_count |
| 16 | `publish_snapshot` | published |
| 17 | `search_lots` | total |
| 18 | `search_lots` | total |
