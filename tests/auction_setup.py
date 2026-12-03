"""Auction fixture builders for isolated SQLite business tests."""
import sqlite3
import unittest

from service.domain import ledger, projection, snapshots, workflow


def record(db, lot="lamp-a", revision=1, kind="offer", title="Opal pendant lamp",
           description="Ivory glass pendant", estimate=8000, category="lighting", day=3, event_id=None):
    fields = {"item": {"title": title, "description": description, "estimate_cents": estimate, "category": category}}
    if kind != "offer":
        fields = {"reason": "Catalog inspection needs another check"}
    return ledger.append(db, {"event_id": event_id or f"event-{lot}-{revision}", "revision": revision, "lot_id": lot,
                              "event_time": f"2026-10-{day:02}T12:30:00Z", "kind": kind, **fields})


class AuctionCase(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.db.close)
        workflow.configure(self.db)

    def publish(self, key="opening", previous=None):
        projection.advance(self.db, {})
        saved = snapshots.save(self.db, {"snapshot_id": key})
        snapshots.publish(self.db, {"snapshot_id": key, "expected_head": previous})
        return saved
