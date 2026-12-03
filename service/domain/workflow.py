"""Action contracts for a catalog handoff and withdrawn-lot guarantees."""
from collections.abc import Callable
from sqlite3 import Connection

from . import ledger, projection, rollouts, search, snapshots, watchlists


def configure(db: Connection):
    ledger.configure(db)
    projection.configure(db)
    snapshots.configure(db)
    watchlists.configure(db)
    rollouts.configure(db)


def checked(data, *keys):
    if not isinstance(data, dict):
        raise ValueError("Action expects an object.")
    unexpected = set(data) - set(keys)
    if unexpected:
        raise ValueError(f"Unexpected fields: {', '.join(sorted(unexpected))}.")
    return data


def record_event(db, data):
    checked(data, "event_id", "lot_id", "revision", "event_time", "kind", "item", "reason")
    outcome = ledger.append(db, data)
    # A formal withdrawal is journaled immediately and must both redact both
    # catalogs at once and re-evaluate every open trial rollout in the same commit.
    if outcome["inserted"] and data.get("kind") == "withdraw":
        rollouts.recompute_all(db)
    return outcome


def audit_lot(db, data):
    checked(data, "lot_id")
    return ledger.timeline(db, ledger.key(data.get("lot_id"), "lot_id"))


def advance_index(db, data):
    checked(data, "limit")
    return projection.advance(db, data)


def status(db, data):
    checked(data)
    return projection.backlog(db)


def recover_projection(db, data):
    checked(data, "expected_indexed_seq")
    repaired = projection.rebuild(db, data)
    return {"indexed_seq": repaired["indexed_seq"], "digest": repaired["digest"], "lot_count": len(repaired["lots"])}


def take_snapshot(db, data):
    checked(data, "snapshot_id")
    return snapshots.save(db, data)


def publish_snapshot(db, data):
    checked(data, "snapshot_id", "expected_head")
    return snapshots.publish(db, data)


def list_snapshots(db, data):
    checked(data)
    return snapshots.inventory(db)


def compare_snapshots(db, data):
    checked(data, "base_snapshot", "target_snapshot")
    before_id = ledger.key(data.get("base_snapshot"), "base_snapshot")
    after_id = ledger.key(data.get("target_snapshot"), "target_snapshot")
    return snapshots.diff(db, before_id, after_id)


def search_lots(db, data):
    checked(data, "snapshot_id", "query", "operator", "category", "limit", "min_cents", "max_cents", "order")
    snapshot = snapshots.load(db, data.get("snapshot_id"), public=True)
    return search.execute(db, snapshot, data)


def suggest_terms(db, data):
    checked(data, "snapshot_id", "prefix", "limit")
    snapshot = snapshots.load(db, data.get("snapshot_id"), public=True)
    return search.vocabulary(db, snapshot, data)


def read_lot(db, data):
    checked(data, "snapshot_id", "lot_id")
    return snapshots.detail(db, data.get("snapshot_id"), ledger.key(data.get("lot_id"), "lot_id"))


def visibility_report(db, data):
    checked(data, "snapshot_id")
    return snapshots.mask_summary(db, data.get("snapshot_id"))


def verify_visible_lots(db, data):
    checked(data, "snapshot_id", "lot_ids")
    return search.inspect_visibility(db, snapshots.load(db, data.get("snapshot_id"), public=True), data)


def regress_queries(db, data):
    checked(data, "base_snapshot", "target_snapshot", "samples")
    before_id = ledger.key(data.get("base_snapshot"), "base_snapshot")
    after_id = ledger.key(data.get("target_snapshot"), "target_snapshot")
    before = snapshots.load(db, before_id)
    after = snapshots.load(db, after_id)
    result = search.compare_queries(db, before, after, data.get("samples"))
    return {"base_snapshot": before_id, "target_snapshot": after_id, **result}


def verify_projection(db, data):
    checked(data, "snapshot_id")
    snapshot = snapshots.load(db, ledger.key(data.get("snapshot_id"), "snapshot_id"))
    current = projection.content(db)
    matching = current["indexed_seq"] == snapshot["indexed_seq"] and current["digest"] == snapshot["digest"]
    return {"snapshot_id": snapshot["snapshot_id"], "indexed_seq": current["indexed_seq"],
            "matches": matching, "projection_digest": current["digest"]}


def audit_events(db, data):
    checked(data, "after_seq", "limit")
    cursor = ledger.integer(data.get("after_seq", 0), "after_seq", 0, 1000000000)
    limit = ledger.integer(data.get("limit", 20), "limit", 1, 200)
    if cursor > projection.high_water(db):
        raise ValueError("Cannot audit from a cursor ahead of the journal.")
    return ledger.audit_after(db, cursor, limit)


def summarize_projection(db, data):
    checked(data)
    return projection.coverage(db)


def browse_categories(db, data):
    checked(data, "snapshot_id")
    return snapshots.available_categories(db, data.get("snapshot_id"))


def snapshot_audit(db, data):
    checked(data, "snapshot_id")
    return snapshots.audit_snapshot(db, ledger.key(data.get("snapshot_id"), "snapshot_id"))


def explain_hit(db, data):
    checked(data, "snapshot_id", "lot_id", "query", "operator", "category", "min_cents", "max_cents", "order")
    lot_id = ledger.key(data.get("lot_id"), "lot_id")
    snapshot = snapshots.load(db, data.get("snapshot_id"), public=True)
    return search.explain_lot(db, snapshot, lot_id, data)


def save_watchlist(db, data):
    checked(data, "watchlist_id", "title", "lot_ids", "snapshot_id", "expected_revision")
    return watchlists.save(db, data)


def view_watchlist(db, data):
    checked(data, "watchlist_id", "snapshot_id")
    return watchlists.view(db, data)


def budget_watchlist(db, data):
    checked(data, "watchlist_id", "snapshot_id", "ceiling_cents")
    return watchlists.budget(db, data)


def summarize_watchlist(db, data):
    checked(data, "watchlist_id", "snapshot_id")
    return watchlists.category_totals(db, data)


def compare_watchlist(db, data):
    checked(data, "watchlist_id", "base_snapshot", "target_snapshot")
    return watchlists.compare(db, data)


def record_pending_withdrawal(db, data):
    checked(data, "review_id", "lot_id", "reason")
    return rollouts.record_pending(db, data)


def resolve_pending_withdrawal(db, data):
    checked(data, "review_id", "decision")
    return rollouts.resolve_pending(db, data)


def list_pending_withdrawals(db, data):
    checked(data)
    return {"reviews": rollouts.pending_reviews(db)}


def start_rollout(db, data):
    checked(data, "rollout_id", "old_snapshot", "new_snapshot", "searches")
    return rollouts.start_rollout(db, data)


def recompute_rollout(db, data):
    checked(data, "rollout_id")
    return rollouts.recompute(db, data)


def finalize_rollout(db, data):
    checked(data, "rollout_id")
    return rollouts.decide_rollout(db, data)


def get_rollout(db, data):
    checked(data, "rollout_id")
    return rollouts.get_rollout(db, data.get("rollout_id"))


def list_rollouts(db, data):
    checked(data)
    return rollouts.list_rollouts(db)


def rollout_search_lots(db, data):
    checked(data, "rollout_id", "query", "operator", "category", "limit",
            "min_cents", "max_cents", "order")
    return rollouts.rollout_search(db, data)


ACTIONS: dict[str, Callable[[Connection, dict], dict]] = {
    "record_event": record_event,
    "audit_lot": audit_lot,
    "advance_index": advance_index,
    "status": status,
    "recover_projection": recover_projection,
    "take_snapshot": take_snapshot,
    "publish_snapshot": publish_snapshot,
    "list_snapshots": list_snapshots,
    "compare_snapshots": compare_snapshots,
    "search_lots": search_lots,
    "suggest_terms": suggest_terms,
    "read_lot": read_lot,
    "visibility_report": visibility_report,
    "verify_visible_lots": verify_visible_lots,
    "regress_queries": regress_queries,
    "verify_projection": verify_projection,
    "audit_events": audit_events,
    "summarize_projection": summarize_projection,
    "browse_categories": browse_categories,
    "snapshot_audit": snapshot_audit,
    "explain_hit": explain_hit,
    "save_watchlist": save_watchlist,
    "view_watchlist": view_watchlist,
    "budget_watchlist": budget_watchlist,
    "compare_watchlist": compare_watchlist,
    "summarize_watchlist": summarize_watchlist,
    "record_pending_withdrawal": record_pending_withdrawal,
    "resolve_pending_withdrawal": resolve_pending_withdrawal,
    "list_pending_withdrawals": list_pending_withdrawals,
    "start_rollout": start_rollout,
    "recompute_rollout": recompute_rollout,
    "finalize_rollout": finalize_rollout,
    "get_rollout": get_rollout,
    "list_rollouts": list_rollouts,
    "rollout_search_lots": rollout_search_lots,
}
