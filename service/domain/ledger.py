"""Append immutable auction events with revision and withdrawal preconditions."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
import unicodedata


TOKEN = re.compile(r"[a-z][a-z0-9-]{1,39}")
CATEGORIES = {"panels", "lighting", "textiles", "ceramics", "furniture"}


def key(value, label):
    if not isinstance(value, str) or not TOKEN.fullmatch(value):
        raise ValueError(f"{label} must be a lowercase identifier.")
    return value


def text(value, label, limit=160):
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text.")
    value = " ".join(unicodedata.normalize("NFKC", value).split())
    if not value or len(value) > limit or any(unicodedata.category(char).startswith("C") for char in value):
        raise ValueError(f"{label} contains invalid text.")
    return value


def integer(value, label, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be between {minimum} and {maximum}.")
    return value


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Event requires a UTC timestamp.")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Event requires a UTC timestamp.") from None
    if parsed.tzinfo != timezone.utc or parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise ValueError("Event requires YYYY-MM-DDTHH:MM:SSZ.")
    return value


def content_digest(value):
    source = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return source, sha256(source.encode()).hexdigest()


def configure(db):
    db.execute(
        """CREATE TABLE IF NOT EXISTS lot_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE,
            lot_id TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK(revision>0),
            event_time TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('offer','withdraw','reinstate')),
            content TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            UNIQUE(lot_id,revision)
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS event_lot_seq ON lot_events(lot_id,seq)")


def _offer(raw):
    if not isinstance(raw, dict) or set(raw) != {"title", "description", "category", "estimate_cents"}:
        raise ValueError("Lot requires a complete description and estimate.")
    category = raw["category"]
    if not isinstance(category, str) or category not in CATEGORIES:
        raise ValueError("Unknown auction category.")
    return {
        "title": text(raw["title"], "title", 100),
        "description": text(raw["description"], "description", 650),
        "category": category,
        "estimate_cents": integer(raw["estimate_cents"], "estimate_cents", 0, 100000000),
    }


def _validated(raw):
    kind = raw.get("kind")
    if kind == "offer":
        if "reason" in raw:
            raise ValueError("An offer carries catalog content instead of a withdrawal reason.")
        body = _offer(raw.get("item"))
    elif kind in ("withdraw", "reinstate"):
        if "item" in raw:
            raise ValueError("A withdrawal or reinstatement changes status only.")
        body = {"reason": text(raw.get("reason"), "reason")}
    else:
        raise ValueError("Unknown event kind.")
    return {
        "event_id": key(raw.get("event_id"), "event_id"),
        "lot_id": key(raw.get("lot_id"), "lot_id"),
        "revision": integer(raw.get("revision"), "revision", 1, 100000000),
        "event_time": timestamp(raw.get("event_time")),
        "kind": kind,
        "body": body,
    }


def append(db, raw):
    event = _validated(raw)
    _, digest = content_digest(event)
    repeated = db.execute("SELECT seq,fingerprint FROM lot_events WHERE event_id=?", (event["event_id"],)).fetchone()
    if repeated is not None:
        if repeated["fingerprint"] != digest:
            raise ValueError("Event ID was already delivered with different content.")
        return {"seq": repeated["seq"], "lot_id": event["lot_id"], "inserted": False}
    last = db.execute("SELECT * FROM lot_events WHERE lot_id=? ORDER BY revision DESC LIMIT 1", (event["lot_id"],)).fetchone()
    if event["revision"] != (last["revision"] + 1 if last else 1):
        raise ValueError("Lot revisions must advance by exactly one.")
    if last and timestamp(event["event_time"]) < last["event_time"]:
        raise ValueError("Lot event time moved backwards.")
    previous_kind = last["kind"] if last else None
    if event["kind"] == "withdraw" and previous_kind not in ("offer", "reinstate"):
        raise ValueError("Only a visible lot can be withdrawn.")
    if event["kind"] == "reinstate" and previous_kind != "withdraw":
        raise ValueError("Reinstatement requires a prior withdrawal.")
    if event["kind"] == "offer" and previous_kind == "withdraw":
        raise ValueError("Reinstate a withdrawn lot before editing its catalog entry.")
    cursor = db.execute(
        "INSERT INTO lot_events(event_id,lot_id,revision,event_time,kind,content,fingerprint) VALUES (?,?,?,?,?,?,?)",
        (event["event_id"], event["lot_id"], event["revision"], event["event_time"], event["kind"],
         content_digest(event["body"])[0], digest),
    )
    return {"seq": cursor.lastrowid, "lot_id": event["lot_id"], "inserted": True}


def event_dict(row):
    return {"seq": row["seq"], "event_id": row["event_id"], "lot_id": row["lot_id"], "kind": row["kind"],
            "revision": row["revision"], "event_time": row["event_time"], "body": json.loads(row["content"])}


def timeline(db, lot_id):
    return {"lot_id": lot_id, "events": [event_dict(row) for row in db.execute(
        "SELECT * FROM lot_events WHERE lot_id=? ORDER BY revision", (lot_id,),
    )]}


def summarize(db, seq):
    row = db.execute(
        """SELECT COUNT(DISTINCT lot_id) AS lot_count, COUNT(*) AS event_count,
                  MAX(event_time) AS latest_time FROM lot_events WHERE seq<=?""",
        (seq,),
    ).fetchone()
    return dict(row)


def audit_after(db, seq, limit):
    rows = [event_dict(row) for row in db.execute(
        "SELECT * FROM lot_events WHERE seq>? ORDER BY seq LIMIT ?", (seq, limit),
    )]
    return {"after_seq": seq, "last_seq": rows[-1]["seq"] if rows else seq, "events": rows}
