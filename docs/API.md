# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 图录试发动作

| 动作 | 入参 | 说明 |
| --- | --- | --- |
| `start_rollout` | rollout_id, old_snapshot, new_snapshot, searches | 建立试发并按每种待核组合逐检索选版 |
| `rollout_search_lots` | rollout_id 加检索字段 | 按判定选版搜索，回读所用图录与失守组合 |
| `get_rollout` | rollout_id | 回读一次试发的逐检索判定 |
| `list_rollouts` | — | 列出全部试发及结束状态 |
| `recompute_rollout` | rollout_id | 按当前事件水位手动复算判定 |
| `finalize_rollout` | rollout_id | 结束试发 |
| `record_pending_withdrawal` | review_id, lot_id, reason | 登记待核撤拍并重算未结束试发 |
| `resolve_pending_withdrawal` | review_id, decision | 核准(approve)或驳回(reject)待核记录 |
| `list_pending_withdrawals` | — | 列出待核、核准与驳回记录 |

待核撤拍不进事件流水，只作用于试发场景；正式撤拍仍用 `record_event`，
入账后即刻从两版图录的搜索结果消失。所有写动作在同一立即事务内提交，
读路只看到该时点已入账的记录。
