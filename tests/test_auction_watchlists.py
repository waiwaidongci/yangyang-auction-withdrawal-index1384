from service.domain import projection, snapshots, watchlists
from tests.auction_setup import AuctionCase, record


class WatchlistTests(AuctionCase):
    def setUp(self):
        super().setUp()
        record(self.db, estimate=8000)
        record(self.db, lot="table-b", title="Oval table", category="furniture", estimate=2500)
        self.publish()

    def request(self, **patch):
        return {"watchlist_id": "buyer-notes", "title": "Find a hall light",
                "lot_ids": ["lamp-a", "table-b"], "expected_revision": 0, **patch}

    def test_preserves_buyer_priority_and_totals(self):
        watchlists.save(self.db, self.request(lot_ids=["table-b", "lamp-a"]))
        results = watchlists.view(self.db, {"watchlist_id": "buyer-notes"})
        self.assertEqual([row["lot_id"] for row in results["items"]], ["table-b", "lamp-a"])
        self.assertEqual(results["total_estimate_cents"], 10500)

    def test_later_withdrawal_redacts_shortlist_even_with_unadvanced_index(self):
        watchlists.save(self.db, self.request())
        record(self.db, revision=2, kind="withdraw")
        results = watchlists.view(self.db, {"watchlist_id": "buyer-notes", "snapshot_id": "opening"})
        self.assertEqual(results["unavailable_count"], 1)
        self.assertNotIn("lamp-a", str(results))
        self.assertEqual(results["total_estimate_cents"], 2500)

    def test_historical_shortlist_cannot_be_saved_again_with_withdrawn_source(self):
        record(self.db, revision=2, kind="withdraw")
        with self.assertRaisesRegex(ValueError, "unavailable"):
            watchlists.save(self.db, self.request(snapshot_id="opening"))

    def test_stale_revision_leaves_original_shortlist_intact(self):
        watchlists.save(self.db, self.request())
        with self.assertRaisesRegex(ValueError, "stale"):
            watchlists.save(self.db, self.request(title="Stale title"))
        results = watchlists.view(self.db, {"watchlist_id": "buyer-notes"})
        self.assertEqual(results["title"], "Find a hall light")

    def test_budget_skips_expensive_picks_and_considers_later_items(self):
        watchlists.save(self.db, self.request())
        result = watchlists.budget(self.db, {"watchlist_id": "buyer-notes", "ceiling_cents": 3000})
        self.assertEqual(result["selected_lot_ids"], ["table-b"])
        self.assertEqual(result["deferred_lot_ids"], ["lamp-a"])
        self.assertEqual(result["spent_cents"], 2500)

    def test_budget_rejects_unpublished_snapshot(self):
        watchlists.save(self.db, self.request())
        record(self.db, revision=2, day=4, estimate=5000)
        projection.advance(self.db, {})
        snapshots.save(self.db, {"snapshot_id": "draft"})
        with self.assertRaisesRegex(ValueError, "snapshot is unavailable"):
            watchlists.budget(self.db, {"watchlist_id": "buyer-notes", "ceiling_cents": 3000, "snapshot_id": "draft"})

    def test_diffs_report_only_public_price_movements(self):
        watchlists.save(self.db, self.request())
        record(self.db, revision=2, day=4, estimate=6500)
        self.publish("revised", "opening")
        query = {"watchlist_id": "buyer-notes", "base_snapshot": "opening", "target_snapshot": "revised"}
        result = watchlists.compare(self.db, query)
        self.assertEqual(result["price_changes"], [{"lot_id": "lamp-a", "estimate_change_cents": -1500}])
        record(self.db, revision=3, day=5, kind="withdraw")
        result = watchlists.compare(self.db, query)
        self.assertEqual(result["price_changes"], [])
        self.assertNotIn("lamp-a", str(result))

    def test_category_totals_only_include_visible_lots(self):
        watchlists.save(self.db, self.request())
        query = {"watchlist_id": "buyer-notes"}
        full = watchlists.category_totals(self.db, query)
        self.assertEqual(full["category_totals"]["lighting"],
                         {"count": 1, "total_cents": 8000, "highest_estimate_cents": 8000})
        record(self.db, revision=2, day=4, kind="withdraw")
        limited = watchlists.category_totals(self.db, query)
        self.assertEqual(set(limited["category_totals"]), {"furniture"})
        self.assertEqual(limited["unavailable_count"], 1)
