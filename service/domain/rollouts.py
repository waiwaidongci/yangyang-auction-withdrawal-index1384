"""Catalog trial rollouts: choose the new or old catalog per common search.

A rollout pairs a published old catalog (``old_snapshot``) with a published new
catalog (``new_snapshot``). For every registered common search the new catalog
is only kept when it preserves, under each effective pending-withdrawal
combination, the lots the old catalog ranks in its first ten results. A single
missing lot on any combination pins that search to the old catalog.

Pending-review withdrawals never reach the event journal, so they do not alter
the immutable snapshots or the formal withdrawal mask; they are layered on as a
scenario mask while ranking. Formal withdrawals are journaled and therefore
disappear from both catalogs immediately through the regular snapshot mask.
"""
import json

from ..codec import encode
from . import ledger, search, snapshots
from .ledger import integer, key, text
from .snapshots import current_mask

# The regression guarantee covers the old catalog's first ten ranked lots.
GUARD_LIMIT = 10


def configure(db):
    db.execute(
        """CREATE TABLE IF NOT EXISTS catalog_rollout (
            rollout_id TEXT PRIMARY KEY,
            old_snapshot TEXT NOT NULL REFERENCES auction_snapshot(snapshot_id),
            new_snapshot TEXT NOT NULL REFERENCES auction_snapshot(snapshot_id),
            created_seq INTEGER NOT NULL,
            decided INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS rollout_search (
            rollout_id TEXT NOT NULL REFERENCES catalog_rollout(rollout_id),
            search_key TEXT NOT NULL,
            request TEXT NOT NULL,
            chosen_snapshot TEXT NOT NULL,
            passed INTEGER NOT NULL,
            failing_combination TEXT,
            missing_lot_ids TEXT NOT NULL,
            evaluated_seq INTEGER NOT NULL,
            PRIMARY KEY(rollout_id, search_key)
        ) WITHOUT ROWID"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS pending_withdrawal (
            review_id TEXT PRIMARY KEY,
            lot_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','rejected','approved')),
            recorded_seq INTEGER NOT NULL,
            decided_seq INTEGER,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )


# --------------------------------------------------------------------------- #
# Pending-review withdrawals
# --------------------------------------------------------------------------- #
def record_pending(db, data):
    review_id = key(data.get("review_id"), "review_id")
    lot_id = key(data.get("lot_id"), "lot_id")
    reason = text(data.get("reason"), "reason")
    existing = db.execute(
        "SELECT status FROM pending_withdrawal WHERE review_id=?", (review_id,),
    ).fetchone()
    if existing is not None:
        raise ValueError("Pending review identifier is already recorded.")
    db.execute(
        """INSERT INTO pending_withdrawal(review_id,lot_id,reason,status,recorded_seq)
           VALUES(?,?,?,'pending',?)""",
        (review_id, lot_id, reason, ledger_high_water(db)),
    )
    # A late record changes the effective combinations; re-evaluate every open rollout.
    recompute_all(db)
    return {"review_id": review_id, "lot_id": lot_id, "status": "pending"}


def resolve_pending(db, data):
    review_id = key(data.get("review_id"), "review_id")
    decision = data.get("decision")
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be approve or reject.")
    row = db.execute("SELECT * FROM pending_withdrawal WHERE review_id=?", (review_id,)).fetchone()
    if row is None:
        raise ValueError("Unknown pending withdrawal review.")
    if row["status"] != "pending":
        raise ValueError("Pending withdrawal review was already decided.")
    new_status = "approved" if decision == "approve" else "rejected"
    db.execute(
        "UPDATE pending_withdrawal SET status=?, decided_seq=? WHERE review_id=?",
        (new_status, ledger_high_water(db), review_id),
    )
    # Rejected reviews leave the scenario set; approvals are journaled separately as
    # formal withdrawals. Either way the open rollouts must be recomputed.
    recompute_all(db)
    return {"review_id": review_id, "lot_id": row["lot_id"], "status": new_status}


def pending_lots(db):
    """Lot ids whose review is still awaiting a decision."""
    return {
        row["lot_id"] for row in db.execute(
            "SELECT lot_id FROM pending_withdrawal WHERE status='pending'"
        )
    }


def pending_reviews(db):
    return [
        {"review_id": row["review_id"], "lot_id": row["lot_id"], "reason": row["reason"],
         "status": row["status"], "recorded_seq": row["recorded_seq"], "decided_seq": row["decided_seq"]}
        for row in db.execute(
            "SELECT * FROM pending_withdrawal ORDER BY review_id"
        )
    ]


def ledger_high_water(db):
    return db.execute("SELECT COALESCE(MAX(seq),0) AS seq FROM lot_events").fetchone()["seq"]


# --------------------------------------------------------------------------- #
# Rollout lifecycle
# --------------------------------------------------------------------------- #
def start_rollout(db, data):
    rollout_id = key(data.get("rollout_id"), "rollout_id")
    old_id = key(data.get("old_snapshot"), "old_snapshot")
    new_id = key(data.get("new_snapshot"), "new_snapshot")
    if old_id == new_id:
        raise ValueError("A rollout needs two distinct catalogs.")
    old = snapshots.load(db, old_id, public=True)
    new = snapshots.load(db, new_id, public=True)
    if new["indexed_seq"] < old["indexed_seq"]:
        raise ValueError("The new catalog cannot predate the old catalog.")
    if db.execute("SELECT 1 FROM catalog_rollout WHERE rollout_id=?", (rollout_id,)).fetchone():
        raise ValueError("Rollout identifier is already in use.")
    searches = _validated_searches(data.get("searches"))
    db.execute(
        """INSERT INTO catalog_rollout(rollout_id,old_snapshot,new_snapshot,created_seq)
           VALUES(?,?,?,?)""",
        (rollout_id, old_id, new_id, ledger_high_water(db)),
    )
    decisions = [_evaluate(db, rollout_id, old, new, request) for request in searches]
    return _rollout_report(db, rollout_id, decisions)


def _validated_searches(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 100:
        raise ValueError("Register one to one hundred common searches.")
    requests, keys = [], set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("Each common search needs a request object.")
        request = _normalized_request(entry)
        search_key = request_key(request)
        if search_key in keys:
            raise ValueError("Duplicate common search registered.")
        keys.add(search_key)
        requests.append(request)
    return requests


def _normalized_request(entry):
    """Project a search request onto the ranking-relevant, validated fields."""
    allowed = {"query", "operator", "category", "min_cents", "max_cents", "order", "limit"}
    unexpected = set(entry) - allowed
    if unexpected:
        raise ValueError(f"Unexpected search fields: {', '.join(sorted(unexpected))}.")
    # Validate through the same admission rules as a public search.
    normalized = search._query(entry)
    normalized["limit"] = integer(entry.get("limit", 20), "limit", 1, 100)
    return normalized


def request_key(request):
    return encode({name: request[name] for name in
                   ("query", "operator", "category", "min_cents", "max_cents", "order", "limit")})


# --------------------------------------------------------------------------- #
# Scenario evaluation
# --------------------------------------------------------------------------- #
def _scenario_masks(db):
    """Effective pending-withdrawal combinations, each a frozenset of lot ids.

    The baseline (no pending withdrawal) is always evaluated first, followed by
    one scenario per still-pending review so that any single removal can fail a
    search on its own.
    """
    pending = pending_lots(db)
    masks = [frozenset()]
    for lot_id in sorted(pending):
        masks.append(frozenset({lot_id}))
    return masks


def _evaluate(db, rollout_id, old, new, request):
    guard = {**request, "limit": GUARD_LIMIT}
    # The guarantee is anchored on the old catalog's baseline top ten, computed
    # once from the formal state. Lots already formally withdrawn disappear from
    # both catalogs by design, so they cannot be a new-catalog regression and are
    # removed from the guard.
    old_formal = current_mask(db, old)
    guarded = [lot_id for lot_id in (
        row["lot_id"] for row in search.execute(db, old, guard)["items"]
    ) if lot_id not in old_formal]
    failing = None
    missing = []
    for mask in _scenario_masks(db):
        # Both catalogs are re-ranked over the same still-on-sale lots. A guarded
        # lot that a pending scenario withdraws cannot appear in the new result, so
        # any guarded lot missing from that ranking is a regression.
        new_result = search.execute(db, new, guard, extra_mask=mask)
        new_ids = {row["lot_id"] for row in new_result["items"]}
        dropped = [lot_id for lot_id in guarded if lot_id not in new_ids]
        if dropped:
            failing = _label(mask)
            missing = dropped
            break
    passed = failing is None
    chosen = new["snapshot_id"] if passed else old["snapshot_id"]
    db.execute(
        """INSERT INTO rollout_search(rollout_id,search_key,request,chosen_snapshot,passed,
           failing_combination,missing_lot_ids,evaluated_seq) VALUES(?,?,?,?,?,?,?,?)
           ON CONFLICT(rollout_id,search_key) DO UPDATE SET request=excluded.request,
           chosen_snapshot=excluded.chosen_snapshot,passed=excluded.passed,
           failing_combination=excluded.failing_combination,
           missing_lot_ids=excluded.missing_lot_ids,evaluated_seq=excluded.evaluated_seq""",
        (rollout_id, request_key(request), json.dumps(request), chosen, int(passed),
         failing, json.dumps(missing), ledger_high_water(db)),
    )
    return {"search_key": request_key(request), "request": request, "chosen_snapshot": chosen,
            "passed": passed, "failing_combination": failing, "missing_lot_ids": missing}


def _label(mask):
    return "baseline" if not mask else f"pending_withdraw:{sorted(mask)[0]}"


def recompute(db, data):
    rollout_id = key(data.get("rollout_id"), "rollout_id")
    return _rollout_report(db, rollout_id, _recompute_one(db, rollout_id))


def recompute_all(db):
    """Re-evaluate every open rollout after journal or review state changes."""
    reports = []
    for row in db.execute("SELECT rollout_id FROM catalog_rollout WHERE decided=0"):
        reports.append(_rollout_report(db, row["rollout_id"], _recompute_one(db, row["rollout_id"])))
    return reports


def _recompute_one(db, rollout_id):
    rollout = db.execute("SELECT * FROM catalog_rollout WHERE rollout_id=?", (rollout_id,)).fetchone()
    if rollout is None:
        raise ValueError("Unknown catalog rollout.")
    old = snapshots.load(db, rollout["old_snapshot"], public=True)
    new = snapshots.load(db, rollout["new_snapshot"], public=True)
    rows = db.execute(
        "SELECT request FROM rollout_search WHERE rollout_id=? ORDER BY search_key", (rollout_id,),
    ).fetchall()
    return [_evaluate(db, rollout_id, old, new, json.loads(row["request"])) for row in rows]


def decide_rollout(db, data):
    rollout_id = key(data.get("rollout_id"), "rollout_id")
    row = db.execute("SELECT decided FROM catalog_rollout WHERE rollout_id=?", (rollout_id,)).fetchone()
    if row is None:
        raise ValueError("Unknown catalog rollout.")
    if row["decided"]:
        raise ValueError("Rollout was already finalized.")
    db.execute("UPDATE catalog_rollout SET decided=1 WHERE rollout_id=?", (rollout_id,))
    return _rollout_report(db, rollout_id, _recompute_one(db, rollout_id), finalized=True)


def _rollout_report(db, rollout_id, decisions, finalized=None):
    rollout = db.execute("SELECT * FROM catalog_rollout WHERE rollout_id=?", (rollout_id,)).fetchone()
    new_count = sum(1 for item in decisions if item["chosen_snapshot"] == rollout["new_snapshot"])
    return {
        "rollout_id": rollout_id,
        "old_snapshot": rollout["old_snapshot"],
        "new_snapshot": rollout["new_snapshot"],
        "finalized": bool(rollout["decided"]) if finalized is None else finalized,
        "search_count": len(decisions),
        "new_catalog_count": new_count,
        "old_catalog_count": len(decisions) - new_count,
        "searches": decisions,
    }


def get_rollout(db, rollout_id):
    rollout_id = key(rollout_id, "rollout_id")
    rows = db.execute(
        "SELECT * FROM rollout_search WHERE rollout_id=? ORDER BY search_key", (rollout_id,),
    ).fetchall()
    if not rows:
        raise ValueError("Unknown catalog rollout.")
    decisions = [
        {"search_key": row["search_key"], "request": json.loads(row["request"]),
         "chosen_snapshot": row["chosen_snapshot"], "passed": bool(row["passed"]),
         "failing_combination": row["failing_combination"],
         "missing_lot_ids": json.loads(row["missing_lot_ids"]),
         "evaluated_seq": row["evaluated_seq"]}
        for row in rows
    ]
    return _rollout_report(db, rollout_id, decisions)


def list_rollouts(db):
    return {
        "rollouts": [
            {"rollout_id": row["rollout_id"], "old_snapshot": row["old_snapshot"],
             "new_snapshot": row["new_snapshot"], "finalized": bool(row["decided"]),
             "created_seq": row["created_seq"]}
            for row in db.execute("SELECT * FROM catalog_rollout ORDER BY rollout_id")
        ]
    }


# --------------------------------------------------------------------------- #
# Catalog-aware search routing
# --------------------------------------------------------------------------- #
def rollout_search(db, data):
    rollout_id = key(data.get("rollout_id"), "rollout_id")
    request = _normalized_request({name: value for name, value in data.items() if name != "rollout_id"})
    row = db.execute(
        "SELECT * FROM rollout_search WHERE rollout_id=? AND search_key=?",
        (rollout_id, request_key(request)),
    ).fetchone()
    if row is None:
        raise ValueError("This search is not registered with the rollout.")
    chosen = row["chosen_snapshot"]
    snapshot = snapshots.load(db, chosen, public=True)
    result = search.execute(db, snapshot, request)
    # Readback reveals which catalog served the answer and why it was chosen.
    result.update({
        "rollout_id": rollout_id,
        "catalog_snapshot": chosen,
        "chosen_catalog": "new" if chosen == _new_snapshot(db, rollout_id) else "old",
        "passed_guards": bool(row["passed"]),
        "failing_combination": row["failing_combination"],
        "evaluated_seq": row["evaluated_seq"],
    })
    return result


def _new_snapshot(db, rollout_id):
    return db.execute(
        "SELECT new_snapshot FROM catalog_rollout WHERE rollout_id=?", (rollout_id,),
    ).fetchone()["new_snapshot"]
