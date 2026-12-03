"""Save shortlists and resolve ever-changing public auction availability."""
from collections import Counter
import json

from . import ledger, snapshots


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS auction_watchlist(
            watchlist_id TEXT PRIMARY KEY,
            revision INTEGER NOT NULL CHECK(revision>0),
            title TEXT NOT NULL,
            lot_ids TEXT NOT NULL,
            source_snapshot TEXT NOT NULL REFERENCES auction_snapshot(snapshot_id)
        )
    """)


def _ids(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 30:
        raise ValueError("A shortlist needs one to thirty lot identifiers.")
    selected = [ledger.key(value, "lot_id") for value in raw]
    if len(set(selected)) != len(selected):
        raise ValueError("A shortlist cannot repeat a lot.")
    return selected


def _watchlist(db, watchlist_id):
    identifier = ledger.key(watchlist_id, "watchlist_id")
    row = db.execute("SELECT * FROM auction_watchlist WHERE watchlist_id=?", (identifier,)).fetchone()
    if row is None:
        return None
    return {**dict(row), "lot_ids": json.loads(row["lot_ids"])}


def _require(db, watchlist_id):
    result = _watchlist(db, watchlist_id)
    if result is None:
        raise ValueError("Unknown auction shortlist.")
    return result


def _visible(db, snapshot):
    withdrawn = snapshots.current_mask(db, snapshot)
    return {lot["lot_id"]: lot for lot in snapshot["lots"] if lot["lot_id"] not in withdrawn}


def save(db, data):
    identifier = ledger.key(data.get("watchlist_id"), "watchlist_id")
    title = ledger.text(data.get("title"), "title", 100)
    selected = _ids(data.get("lot_ids"))
    expected = ledger.integer(data.get("expected_revision"), "expected_revision", 0, 999_999)
    existing = _watchlist(db, identifier)
    current = existing["revision"] if existing else 0
    if current != expected:
        raise ValueError("The auction shortlist revision is stale.")
    snapshot = snapshots.load(db, data.get("snapshot_id"), public=True)
    visible = _visible(db, snapshot)
    if any(lot_id not in visible for lot_id in selected):
        raise ValueError("One or more selected lots are unavailable in this public snapshot.")
    db.execute("""
        INSERT INTO auction_watchlist(watchlist_id,revision,title,lot_ids,source_snapshot) VALUES(?,?,?,?,?)
        ON CONFLICT(watchlist_id) DO UPDATE SET revision=excluded.revision,title=excluded.title,
            lot_ids=excluded.lot_ids,source_snapshot=excluded.source_snapshot
    """, (identifier, current + 1, title, json.dumps(selected), snapshot["snapshot_id"]))
    return {"watchlist_id": identifier, "revision": current + 1,
            "source_snapshot": snapshot["snapshot_id"], "selected_count": len(selected)}


def view(db, data):
    saved = _require(db, data.get("watchlist_id"))
    snapshot = snapshots.load(db, data.get("snapshot_id"), public=True)
    visible = _visible(db, snapshot)
    items = [visible[lot_id] for lot_id in saved["lot_ids"] if lot_id in visible]
    costs = [lot["estimate_cents"] for lot in items]
    return {
        "watchlist_id": saved["watchlist_id"],
        "title": saved["title"],
        "revision": saved["revision"],
        "source_snapshot": saved["source_snapshot"],
        "view_snapshot": snapshot["snapshot_id"],
        "visible_count": len(items),
        "unavailable_count": len(saved["lot_ids"]) - len(items),
        "total_estimate_cents": sum(costs),
        "items": items,
    }


def budget(db, data):
    ceiling = ledger.integer(data.get("ceiling_cents"), "ceiling_cents", 0, 100_000_000)
    report = view(db, data)
    deferred, kept = [], []
    remaining = ceiling
    for lot in report["items"]:
        if lot["estimate_cents"] > remaining:
            deferred.append(lot["lot_id"])
        else:
            kept.append(lot["lot_id"])
            remaining -= lot["estimate_cents"]
    return {"watchlist_id": report["watchlist_id"], "view_snapshot": report["view_snapshot"],
            "ceiling_cents": ceiling, "spent_cents": ceiling - remaining,
            "selected_lot_ids": kept, "deferred_lot_ids": deferred,
            "unavailable_count": report["unavailable_count"]}


def compare(db, data):
    old_id = ledger.key(data.get("base_snapshot"), "base_snapshot")
    new_id = ledger.key(data.get("target_snapshot"), "target_snapshot")
    identifier = ledger.key(data.get("watchlist_id"), "watchlist_id")
    old = view(db, {"watchlist_id": identifier, "snapshot_id": old_id})
    new = view(db, {"watchlist_id": identifier, "snapshot_id": new_id})
    old_items = {lot["lot_id"]: lot for lot in old["items"]}
    new_items = {lot["lot_id"]: lot for lot in new["items"]}
    price_changes = []
    for lot_id in sorted(old_items.keys() & new_items.keys()):
        prior, target = old_items[lot_id]["estimate_cents"], new_items[lot_id]["estimate_cents"]
        if prior != target:
            price_changes.append({"lot_id": lot_id, "estimate_change_cents": target - prior})
    category_balance = Counter(lot["category"] for lot in new["items"])
    return {"watchlist_id": identifier, "base_snapshot": old_id, "target_snapshot": new_id,
            "before_visible": old["visible_count"], "after_visible": new["visible_count"],
            "newly_available": sorted(new_items.keys() - old_items.keys()),
            "price_changes": price_changes, "categories": dict(sorted(category_balance.items()))}


def category_totals(db, data):
    report = view(db, data)
    groups = {}
    for lot in report["items"]:
        estimate = lot["estimate_cents"]
        category = groups.setdefault(lot["category"], {
            "count": 0, "total_cents": 0, "highest_estimate_cents": 0,
        })
        category["count"] += 1
        category["total_cents"] += estimate
        category["highest_estimate_cents"] = max(category["highest_estimate_cents"], estimate)
    return {
        "watchlist_id": report["watchlist_id"],
        "view_snapshot": report["view_snapshot"],
        "unavailable_count": report["unavailable_count"],
        "category_totals": dict(sorted(groups.items())),
    }
