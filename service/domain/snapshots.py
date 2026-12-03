"""Publish immutable indexed snapshots and enforce the latest withdrawal overlay."""
import json

from . import ledger, projection


def configure(db):
    db.execute(
        """CREATE TABLE IF NOT EXISTS auction_snapshot (
            snapshot_id TEXT PRIMARY KEY,
            indexed_seq INTEGER NOT NULL,
            digest TEXT NOT NULL,
            data TEXT NOT NULL,
            published INTEGER NOT NULL DEFAULT 0
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS auction_snapshot_head (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            snapshot_id TEXT NOT NULL REFERENCES auction_snapshot(snapshot_id)
        )"""
    )


def save(db, data):
    snapshot_id = ledger.key(data.get("snapshot_id"), "snapshot_id")
    state = projection.content(db)
    if not state["indexed_seq"]:
        raise ValueError("Apply at least one event before taking a snapshot.")
    raw = ledger.content_digest({key: value for key, value in state.items() if key != "digest"})[0]
    existing = db.execute(
        "SELECT digest FROM auction_snapshot WHERE snapshot_id=?", (snapshot_id,),
    ).fetchone()
    if existing and existing["digest"] != state["digest"]:
        raise ValueError("Snapshot ID is already frozen with other content.")
    db.execute(
        """INSERT INTO auction_snapshot(snapshot_id,indexed_seq,digest,data) VALUES (?,?,?,?)
           ON CONFLICT(snapshot_id) DO NOTHING""",
        (snapshot_id, state["indexed_seq"], state["digest"], raw),
    )
    return {"snapshot_id": snapshot_id, "indexed_seq": state["indexed_seq"],
            "lot_count": len(state["lots"]), "digest": state["digest"]}


def head(db):
    row = db.execute("SELECT snapshot_id FROM auction_snapshot_head WHERE singleton=1").fetchone()
    return row["snapshot_id"] if row else None


def load(db, snapshot_id=None, public=False):
    snapshot_id = head(db) if snapshot_id is None else ledger.key(snapshot_id, "snapshot_id")
    row = db.execute("SELECT * FROM auction_snapshot WHERE snapshot_id=?", (snapshot_id,)).fetchone()
    if row is None or (public and not row["published"]):
        raise ValueError("Search snapshot is unavailable.")
    return {**json.loads(row["data"]), "digest": row["digest"], "snapshot_id": snapshot_id,
            "published": bool(row["published"])}


def publish(db, data):
    target = load(db, ledger.key(data.get("snapshot_id"), "snapshot_id"))
    current = head(db)
    if data.get("expected_head") != current:
        raise ValueError("Publication head changed.")
    if current and target["indexed_seq"] < load(db, current)["indexed_seq"]:
        raise ValueError("Cannot publish an older index cursor.")
    db.execute("UPDATE auction_snapshot SET published=1 WHERE snapshot_id=?", (target["snapshot_id"],))
    db.execute(
        """INSERT INTO auction_snapshot_head VALUES(1,?) ON CONFLICT(singleton)
           DO UPDATE SET snapshot_id=excluded.snapshot_id""",
        (target["snapshot_id"],),
    )
    return {"snapshot_id": target["snapshot_id"], "previous_head": current, "published": True}


def current_mask(db, snapshot):
    """A later withdrawal invalidates old snapshots even after reinstatement."""
    return {
        row["lot_id"] for row in db.execute(
            """SELECT current.lot_id
               FROM lot_events current
               GROUP BY current.lot_id
               HAVING MAX(CASE WHEN current.kind='withdraw' THEN current.seq ELSE 0 END)>?
                  OR (SELECT n.kind FROM lot_events n WHERE n.lot_id=current.lot_id
                      ORDER BY n.seq DESC LIMIT 1)='withdraw'""",
            (snapshot["indexed_seq"],),
        )
    }


def detail(db, snapshot_id, lot_id):
    snapshot = load(db, snapshot_id, public=True)
    masked = current_mask(db, snapshot)
    if lot_id in masked:
        return {"snapshot_id": snapshot["snapshot_id"], "lot_id": lot_id, "available": False}
    row = next((row for row in snapshot["lots"] if row["lot_id"] == lot_id), None)
    outcome = {"snapshot_id": snapshot["snapshot_id"], "lot_id": lot_id, "available": row is not None}
    if row is not None:
        outcome["lot"] = row
    return outcome


def diff(db, prior_id, target_id):
    prior, target = load(db, prior_id), load(db, target_id)
    old = {item["lot_id"]: item for item in prior["lots"]}
    new = {item["lot_id"]: item for item in target["lots"]}
    return {"base_snapshot": prior["snapshot_id"], "target_snapshot": target["snapshot_id"],
            "added": sorted(new.keys() - old.keys()), "withdrawn": sorted(old.keys() - new.keys()),
            "updated": sorted(key for key in old.keys() & new.keys() if old[key] != new[key])}


def inventory(db):
    rows = []
    for row in db.execute("SELECT snapshot_id,indexed_seq,digest,published FROM auction_snapshot ORDER BY indexed_seq DESC,snapshot_id"):
        rows.append({**dict(row), "published": bool(row["published"])})
    return {"head": head(db), "snapshots": rows}


def mask_summary(db, snapshot_id):
    snapshot = load(db, snapshot_id, public=True)
    masked = current_mask(db, snapshot)
    visible = sum(row["lot_id"] not in masked for row in snapshot["lots"])
    return {"snapshot_id": snapshot["snapshot_id"], "indexed_seq": snapshot["indexed_seq"],
            "actual_visible_lots": visible, "suppressed_lots": len(snapshot["lots"]) - visible}


def available_categories(db, snapshot_id):
    snapshot = load(db, snapshot_id, public=True)
    masked = current_mask(db, snapshot)
    categories = {}
    for row in snapshot["lots"]:
        if row["lot_id"] in masked:
            continue
        group = categories.setdefault(row["category"], {
            "count": 0, "min_estimate_cents": row["estimate_cents"], "max_estimate_cents": row["estimate_cents"],
        })
        group["count"] += 1
        group["min_estimate_cents"] = min(group["min_estimate_cents"], row["estimate_cents"])
        group["max_estimate_cents"] = max(group["max_estimate_cents"], row["estimate_cents"])
    return {"snapshot_id": snapshot["snapshot_id"], "categories": categories}


def audit_snapshot(db, snapshot_id):
    snapshot = load(db, snapshot_id)
    cursor = snapshot["indexed_seq"]
    source_counts = ledger.summarize(db, cursor)
    return {"snapshot_id": snapshot["snapshot_id"], "event_counts": source_counts,
            "indexed_seq": cursor, "digest": snapshot["digest"], "published": snapshot["published"]}
