from service.domain import projection
from tests.auction_setup import AuctionCase, record


class ProjectionTests(AuctionCase):
    def test_advance_honors_count(self):
        record(self.db)
        record(self.db, lot="lamp-b")
        self.assertEqual(projection.advance(self.db, {"limit": 1}), {"indexed_seq": 1, "applied_events": 1, "more": True})
        self.assertFalse(projection.advance(self.db, {"limit": 1})["more"])

    def test_title_terms_weighted_higher(self):
        record(self.db)
        projection.advance(self.db, {})
        postings = projection.content(self.db)["postings"]
        self.assertGreater(postings["opal"]["lamp-a"], postings["glass"]["lamp-a"])

    def test_description_update_clears_stale_terms(self):
        record(self.db)
        record(self.db, revision=2, description="Painted tin shell")
        projection.advance(self.db, {})
        self.assertNotIn("ivory", projection.content(self.db)["postings"])

    def test_withdrawal_removes_postings(self):
        record(self.db)
        record(self.db, revision=2, kind="withdraw")
        projection.advance(self.db, {})
        self.assertEqual(projection.content(self.db)["postings"], {})

    def test_rebuild_recreates_identical_projection(self):
        record(self.db)
        projection.advance(self.db, {})
        digest = projection.content(self.db)["digest"]
        self.db.execute("DELETE FROM projected_postings")
        self.assertEqual(projection.rebuild(self.db, {"expected_indexed_seq": 1})["digest"], digest)

    def test_backlog_reports_event_kind(self):
        record(self.db)
        self.assertEqual(projection.backlog(self.db)["pending_event_counts"], {"offer": 1})
