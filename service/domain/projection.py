"""Maintain materialized documents and token postings from unseen inventory events."""
import json
import re
from unicodedata import normalize

from .ledger import content_digest, event_dict, integer


TERM = re.compile(r"[^\W_]+", re.UNICODE)


def word_counts(text):
    normalized = normalize("NFKC", text).casefold()
    counts = {}
    for term in TERM.findall(normalized):
        counts[term] = counts.get(term, 0) + 1
    return counts


def configure(db):
    db.execute(
        """CREATE TABLE IF NOT EXISTS projected_lots (
            lot_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            category TEXT NOT NULL,
            estimate_cents INTEGER NOT NULL,
            last_event INTEGER NOT NULL,
            visible INTEGER NOT NULL CHECK(visible IN (0,1))
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS projected_postings (
            term TEXT NOT NULL,
            lot_id TEXT NOT NULL REFERENCES projected_lots(lot_id) ON DELETE CASCADE,
            weight INTEGER NOT NULL,
            PRIMARY KEY(term,lot_id)
        ) WITHOUT ROWID"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS posting_by_lot ON projected_postings(lot_id)")
    db.execute(
        """CREATE TABLE IF NOT EXISTS projection_head (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            last_seq INTEGER NOT NULL
        )"""
    )
    db.execute("INSERT INTO projection_head VALUES(1,0) ON CONFLICT(singleton) DO NOTHING")


def head(db):
    return db.execute("SELECT last_seq FROM projection_head WHERE singleton=1").fetchone()["last_seq"]


def _rewrite_postings(db, lot_id, title, description):
    db.execute("DELETE FROM projected_postings WHERE lot_id=?", (lot_id,))
    weighted = word_counts(description)
    for word, count in word_counts(title).items():
        weighted[word] = weighted.get(word, 0) + count * 3
    db.executemany(
        "INSERT INTO projected_postings(term,lot_id,weight) VALUES (?,?,?)",
        ((word, lot_id, count) for word, count in sorted(weighted.items())),
    )


def apply(db, event):
    body, lot_id, kind = event["body"], event["lot_id"], event["kind"]
    if kind == "offer":
        db.execute(
            """INSERT INTO projected_lots VALUES(?,?,?,?,?,?,1)
               ON CONFLICT(lot_id) DO UPDATE SET title=excluded.title,description=excluded.description,
               category=excluded.category,estimate_cents=excluded.estimate_cents,last_event=excluded.last_event""",
            (lot_id, body["title"], body["description"], body["category"], body["estimate_cents"], event["seq"]),
        )
        _rewrite_postings(db, lot_id, body["title"], body["description"])
    elif kind == "withdraw":
        db.execute("UPDATE projected_lots SET visible=0,last_event=? WHERE lot_id=?", (event["seq"], lot_id))
        db.execute("DELETE FROM projected_postings WHERE lot_id=?", (lot_id,))
    else:
        db.execute("UPDATE projected_lots SET visible=1,last_event=? WHERE lot_id=?", (event["seq"], lot_id))
        row = db.execute("SELECT title,description FROM projected_lots WHERE lot_id=?", (lot_id,)).fetchone()
        _rewrite_postings(db, lot_id, row["title"], row["description"])


def advance(db, data):
    limit = integer(data.get("limit", 250), "limit", 1, 1000)
    prior = head(db)
    rows = db.execute("SELECT * FROM lot_events WHERE seq>? ORDER BY seq LIMIT ?", (prior, limit)).fetchall()
    for event in rows:
        apply(db, event_dict(event))
    last = rows[-1]["seq"] if rows else prior
    db.execute("UPDATE projection_head SET last_seq=? WHERE singleton=1", (last,))
    return {"indexed_seq": last, "applied_events": len(rows), "more": high_water(db) > last}


def high_water(db):
    return db.execute("SELECT COALESCE(MAX(seq),0) AS seq FROM lot_events").fetchone()["seq"]


def rebuild(db, data):
    expected = integer(data.get("expected_indexed_seq"), "expected_indexed_seq", 0, 1000000000)
    if expected != head(db):
        raise ValueError("Projection changed before rebuild.")
    db.execute("DELETE FROM projected_postings")
    db.execute("DELETE FROM projected_lots")
    for event in db.execute("SELECT * FROM lot_events WHERE seq<=? ORDER BY seq", (expected,)):
        apply(db, event_dict(event))
    return content(db)


def content(db):
    lots = [dict(row) for row in db.execute(
        """SELECT lot_id,title,description,category,estimate_cents FROM projected_lots
           WHERE visible=1 ORDER BY lot_id"""
    )]
    rows = db.execute("SELECT term,lot_id,weight FROM projected_postings ORDER BY term,lot_id")
    by_term = {}
    for row in rows:
        by_term.setdefault(row["term"], {})[row["lot_id"]] = row["weight"]
    encoded, digest = content_digest({"lots": lots, "postings": by_term, "indexed_seq": head(db)})
    return {**json.loads(encoded), "digest": digest}


def backlog(db):
    current = head(db)
    upstream = high_water(db)
    kinds = {row["kind"]: row["pending"] for row in db.execute(
        """SELECT kind,COUNT(*) AS pending FROM lot_events WHERE seq>?
           GROUP BY kind ORDER BY kind""", (current,),
    )}
    return {"indexed_seq": current, "event_seq": upstream, "pending_event_counts": kinds,
            "caught_up": current == upstream}


def coverage(db):
    report = backlog(db)
    report["inventory_by_category"] = {
        row["category"]: row["count"] for row in db.execute(
            """SELECT category,COUNT(*) AS count FROM projected_lots
               WHERE visible=1 GROUP BY category ORDER BY category"""
        )
    }
    report["vocabulary_size"] = db.execute(
        "SELECT COUNT(DISTINCT term) AS count FROM projected_postings",
    ).fetchone()["count"]
    report["withdrawal_marker_count"] = db.execute(
        "SELECT COUNT(*) AS count FROM projected_lots WHERE visible=0",
    ).fetchone()["count"]
    return report
