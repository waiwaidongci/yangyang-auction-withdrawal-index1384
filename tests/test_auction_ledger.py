from service.domain import ledger
from tests.auction_setup import AuctionCase, record


class LedgerTests(AuctionCase):
    def test_idempotent_event(self):
        self.assertTrue(record(self.db)["inserted"])
        self.assertFalse(record(self.db)["inserted"])

    def test_reused_event_changes_rejected(self):
        record(self.db)
        with self.assertRaisesRegex(ValueError, "different content"):
            record(self.db, title="Changed lot")

    def test_revision_gap(self):
        with self.assertRaisesRegex(ValueError, "exactly one"):
            record(self.db, revision=2)

    def test_retrograde_timestamp(self):
        record(self.db)
        with self.assertRaisesRegex(ValueError, "backwards"):
            record(self.db, revision=2, day=2)

    def test_reinstate_before_withdrawal(self):
        record(self.db)
        with self.assertRaisesRegex(ValueError, "prior withdrawal"):
            record(self.db, revision=2, kind="reinstate")

    def test_timeline_keeps_full_history(self):
        record(self.db)
        record(self.db, revision=2, kind="withdraw")
        record(self.db, revision=3, kind="reinstate")
        self.assertEqual([row["kind"] for row in ledger.timeline(self.db, "lamp-a")["events"]],
                         ["offer", "withdraw", "reinstate"])

    def test_boolean_is_not_price(self):
        with self.assertRaisesRegex(ValueError, "estimate_cents"):
            record(self.db, estimate=True)
