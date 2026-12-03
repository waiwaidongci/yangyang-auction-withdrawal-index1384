from service.domain import search, snapshots
from tests.auction_setup import AuctionCase, record


class SearchTests(AuctionCase):
    def setUp(self):
        super().setUp()
        record(self.db)
        record(self.db, lot="table-b", title="Oak oval table", category="furniture", estimate=2500)
        self.publish()
        self.snapshot = snapshots.load(self.db)

    def hits(self, query, **args):
        return search.execute(self.db, self.snapshot, {"query": query, **args})

    def test_any_and_all_distinct(self):
        self.assertEqual(self.hits("table opal")["total"], 0)
        self.assertEqual(self.hits("table opal", operator="any")["total"], 2)

    def test_fullwidth_is_normalized(self):
        self.assertEqual(self.hits("ＯＰＡＬ")["total"], 1)

    def test_estimate_sort_breaks_ties(self):
        self.assertEqual(self.hits("table opal", operator="any", order="estimate")["items"][0]["lot_id"], "table-b")

    def test_prefix_cannot_leak_withdrawn_terms(self):
        record(self.db, revision=2, kind="withdraw")
        self.assertEqual(search.vocabulary(self.db, self.snapshot, {"prefix": "op"})["suggestions"], [])

    def test_withdrawn_lot_disappears_from_facets(self):
        record(self.db, revision=2, kind="withdraw")
        self.assertEqual(self.hits("table opal", operator="any")["category_counts"], {"furniture": 1})

    def test_inverted_estimate_range(self):
        with self.assertRaisesRegex(ValueError, "reversed"):
            self.hits("table", min_cents=5000, max_cents=3000)
