from service.domain import projection, snapshots
from tests.auction_setup import AuctionCase, record


class SnapshotTests(AuctionCase):
    def test_before_first_event(self):
        with self.assertRaisesRegex(ValueError, "at least one"):
            snapshots.save(self.db, {"snapshot_id": "empty"})

    def test_frozen_snapshot_stays_byte_equal(self):
        record(self.db)
        initial = self.publish()
        record(self.db, revision=2, kind="withdraw")
        projection.advance(self.db, {})
        self.assertEqual(snapshots.load(self.db, "opening")["digest"], initial["digest"])

    def test_pending_withdrawal_masks_detail(self):
        record(self.db)
        self.publish()
        record(self.db, revision=2, kind="withdraw")
        self.assertFalse(snapshots.detail(self.db, "opening", "lamp-a")["available"])

    def test_reinstatement_does_not_unmask_old_snapshot(self):
        record(self.db)
        self.publish()
        record(self.db, revision=2, kind="withdraw")
        record(self.db, revision=3, kind="reinstate")
        self.publish(key="latest", previous="opening")
        self.assertFalse(snapshots.detail(self.db, "opening", "lamp-a")["available"])
        self.assertTrue(snapshots.detail(self.db, "latest", "lamp-a")["available"])

    def test_publish_requires_expected_head(self):
        record(self.db)
        self.publish()
        with self.assertRaisesRegex(ValueError, "head changed"):
            snapshots.publish(self.db, {"snapshot_id": "opening"})

    def test_live_categories_omit_masked_lot(self):
        record(self.db)
        self.publish()
        record(self.db, revision=2, kind="withdraw")
        self.assertEqual(snapshots.available_categories(self.db, "opening")["categories"], {})
