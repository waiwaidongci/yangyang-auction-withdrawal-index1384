"""End-to-end rules for catalog trial rollouts and pending withdrawal reviews."""
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import ledger, projection, rollouts, search, snapshots, workflow
from tests.auction_setup import AuctionCase


def offer(db, lot_id, title, description, category="lighting", estimate=1000, revision=1, day=3):
    return ledger.append(db, {
        "event_id": f"event-{lot_id}-{revision}", "lot_id": lot_id, "revision": revision,
        "event_time": f"2026-10-{day:02}T12:30:00Z", "kind": "offer",
        "item": {"title": title, "description": description, "category": category,
                 "estimate_cents": estimate},
    })


def publish_catalog(db, snapshot_id, previous=None):
    projection.advance(db, {"limit": 1000})
    snapshots.save(db, {"snapshot_id": snapshot_id})
    snapshots.publish(db, {"snapshot_id": snapshot_id, "expected_head": previous})


class RolloutCase(AuctionCase):
    """Two catalogs over a shared vocabulary.

    Original lots lamp-01..lamp-12 carry the term ``glass``; five new lots
    lamp-13..lamp-17 carry ``brass`` instead and are priced cheaper, so they
    outrank the originals for a broad query. Every lot still matches ``lamp``.
    """

    def setUp(self):
        super().setUp()
        for number in range(1, 13):
            offer(self.db, f"lamp-{number:02}", f"Glass lamp {number:02}",
                  "hand blown glass lamp", estimate=1000 + number)
        publish_catalog(self.db, "old-catalog")
        for number in range(13, 18):
            offer(self.db, f"lamp-{number:02}", f"Brass lamp {number:02}",
                  "polished brass lamp", estimate=100 + number, day=4)
        publish_catalog(self.db, "new-catalog", previous="old-catalog")
        # Broad query fails the guard; the glass-only query keeps every old top ten.
        self.broad_query = {"query": "lamp", "limit": 20}
        self.glass_query = {"query": "glass", "limit": 20}

    def start(self, searches=None):
        return workflow.start_rollout(self.db, {
            "rollout_id": "trial", "old_snapshot": "old-catalog",
            "new_snapshot": "new-catalog",
            "searches": searches or [self.broad_query, self.glass_query],
        })

    def decision(self, query):
        report = workflow.get_rollout(self.db, {"rollout_id": "trial"})
        matches = [item for item in report["searches"] if item["request"]["query"] == query]
        assert len(matches) == 1
        return matches[0]


class RolloutSelectionTests(RolloutCase):
    def test_old_catalog_top_ten_rank_originals_first(self):
        old = snapshots.load(self.db, "old-catalog")
        ids = [row["lot_id"] for row in search.execute(self.db, old, {"query": "lamp", "limit": 10})["items"]]
        self.assertEqual(ids, [f"lamp-{number:02}" for number in range(1, 11)])

    def test_broad_search_missing_old_top_ten_lots_falls_back_to_old(self):
        report = self.start()
        broad = report["searches"][0]
        self.assertFalse(broad["passed"])
        self.assertEqual(broad["chosen_snapshot"], "old-catalog")
        self.assertEqual(broad["failing_combination"], "baseline")
        # Five cheap brass lamps displace the old tail lots lamp-06..lamp-10.
        self.assertEqual(broad["missing_lot_ids"],
                         [f"lamp-{number:02}" for number in range(6, 11)])
        self.assertEqual(report["old_catalog_count"], 1)
        self.assertEqual(report["new_catalog_count"], 1)

    def test_glass_search_preserving_old_top_ten_keeps_new_catalog(self):
        report = self.start()
        glass = report["searches"][1]
        self.assertTrue(glass["passed"])
        self.assertEqual(glass["chosen_snapshot"], "new-catalog")
        self.assertEqual(glass["missing_lot_ids"], [])

    def test_routed_search_uses_chosen_catalog_with_readback(self):
        self.start()
        routed = workflow.rollout_search_lots(self.db, {"rollout_id": "trial", **self.broad_query})
        self.assertEqual(routed["catalog_snapshot"], "old-catalog")
        self.assertEqual(routed["chosen_catalog"], "old")
        self.assertFalse(routed["passed_guards"])
        self.assertEqual(routed["failing_combination"], "baseline")
        passing = workflow.rollout_search_lots(self.db, {"rollout_id": "trial", **self.glass_query})
        self.assertEqual(passing["catalog_snapshot"], "new-catalog")
        self.assertEqual(passing["chosen_catalog"], "new")

    def test_routed_search_respects_request_limit(self):
        workflow.start_rollout(self.db, {
            "rollout_id": "limited", "old_snapshot": "old-catalog",
            "new_snapshot": "new-catalog", "searches": [{"query": "lamp", "limit": 3}]})
        routed = workflow.rollout_search_lots(
            self.db, {"rollout_id": "limited", "query": "lamp", "limit": 3})
        self.assertEqual(len(routed["items"]), 3)

    def test_unregistered_search_is_rejected(self):
        self.start()
        with self.assertRaisesRegex(ValueError, "not registered"):
            workflow.rollout_search_lots(self.db, {"rollout_id": "trial", "query": "vase"})

    def test_duplicate_search_registration_rejected(self):
        with self.assertRaisesRegex(ValueError, "Duplicate common search"):
            workflow.start_rollout(self.db, {
                "rollout_id": "dup", "old_snapshot": "old-catalog",
                "new_snapshot": "new-catalog", "searches": [self.broad_query, self.broad_query]})


class PendingWithdrawalTests(RolloutCase):
    def test_pending_review_adds_a_named_scenario(self):
        self.start()
        workflow.record_pending_withdrawal(self.db, {
            "review_id": "review-lamp-01", "lot_id": "lamp-01", "reason": "title dispute"})
        report = workflow.get_rollout(self.db, {"rollout_id": "trial"})
        glass = next(item for item in report["searches"]
                     if item["request"]["query"] == "glass")
        # lamp-01 is an old top-ten glass lot absent from the new result once masked.
        self.assertFalse(glass["passed"])
        self.assertEqual(glass["failing_combination"], "pending_withdraw:lamp-01")
        self.assertEqual(glass["missing_lot_ids"], ["lamp-01"])

    def test_late_pending_record_recomputes_and_falls_back_without_replay(self):
        report = self.start()
        glass = next(item for item in report["searches"]
                     if item["request"]["query"] == "glass")
        self.assertTrue(glass["passed"])
        workflow.record_pending_withdrawal(self.db, {
            "review_id": "review-lamp-02", "lot_id": "lamp-02", "reason": "consignor check"})
        updated = workflow.get_rollout(self.db, {"rollout_id": "trial"})
        glass = next(item for item in updated["searches"]
                     if item["request"]["query"] == "glass")
        self.assertFalse(glass["passed"])
        self.assertEqual(glass["chosen_snapshot"], "old-catalog")
        self.assertEqual(glass["failing_combination"], "pending_withdraw:lamp-02")

    def test_rejected_review_removes_scenario_and_search_recovers_to_new(self):
        self.start()
        workflow.record_pending_withdrawal(self.db, {
            "review_id": "review-lamp-01", "lot_id": "lamp-01", "reason": "title dispute"})
        self.assertFalse(self.decision("glass")["passed"])
        workflow.resolve_pending_withdrawal(self.db, {
            "review_id": "review-lamp-01", "decision": "reject"})
        recovered = workflow.get_rollout(self.db, {"rollout_id": "trial"})
        glass = next(item for item in recovered["searches"]
                     if item["request"]["query"] == "glass")
        self.assertTrue(glass["passed"])
        self.assertEqual(glass["chosen_snapshot"], "new-catalog")
        reviews = workflow.list_pending_withdrawals(self.db, {})["reviews"]
        self.assertEqual(reviews[0]["status"], "rejected")

    def test_decided_review_cannot_change_again(self):
        workflow.record_pending_withdrawal(self.db, {
            "review_id": "review-lamp-09", "lot_id": "lamp-09", "reason": "check"})
        workflow.resolve_pending_withdrawal(self.db, {
            "review_id": "review-lamp-09", "decision": "reject"})
        with self.assertRaisesRegex(ValueError, "already decided"):
            workflow.resolve_pending_withdrawal(self.db, {
                "review_id": "review-lamp-09", "decision": "approve"})

    def test_duplicate_and_unknown_review_ids_rejected(self):
        workflow.record_pending_withdrawal(self.db, {
            "review_id": "dup", "lot_id": "lamp-09", "reason": "check"})
        with self.assertRaisesRegex(ValueError, "already recorded"):
            workflow.record_pending_withdrawal(self.db, {
                "review_id": "dup", "lot_id": "lamp-10", "reason": "check"})
        with self.assertRaisesRegex(ValueError, "Unknown pending withdrawal"):
            workflow.resolve_pending_withdrawal(self.db, {
                "review_id": "missing", "decision": "approve"})

    def test_pending_review_does_not_redact_published_search_before_decision(self):
        # Pending reviews only shape rollout scenarios; regular public search is untouched.
        self.start()
        workflow.record_pending_withdrawal(self.db, {
            "review_id": "review-lamp-01", "lot_id": "lamp-01", "reason": "check"})
        snapshot = snapshots.load(self.db, "old-catalog")
        result = search.execute(self.db, snapshot, {"query": "glass", "limit": 20})
        self.assertIn("lamp-01", [row["lot_id"] for row in result["items"]])


class FormalWithdrawalTests(RolloutCase):
    def _withdraw(self, lot_id, day):
        return workflow.record_event(self.db, {
            "event_id": f"event-{lot_id}-2", "lot_id": lot_id, "revision": 2,
            "event_time": f"2026-10-{day:02}T12:30:00Z", "kind": "withdraw",
            "reason": "formal cancel"})

    def test_formal_withdrawal_disappears_from_both_catalogs_at_once(self):
        self.start()
        self._withdraw("lamp-01", 6)
        for catalog in ("old-catalog", "new-catalog"):
            snapshot = snapshots.load(self.db, catalog)
            ids = [row["lot_id"] for row in search.execute(
                self.db, snapshot, {"query": "lamp", "limit": 20})["items"]]
            self.assertNotIn("lamp-01", ids)

    def test_formal_withdrawal_recomputes_but_does_not_blame_new_catalog(self):
        # Start a rollout guarded only by the glass query, which passes initially.
        workflow.start_rollout(self.db, {
            "rollout_id": "glass-trial", "old_snapshot": "old-catalog",
            "new_snapshot": "new-catalog", "searches": [self.glass_query]})
        self.assertTrue(
            workflow.get_rollout(self.db, {"rollout_id": "glass-trial"})["searches"][0]["passed"])
        # Withdraw a guarded lot formally. It leaves both catalogs at once, so the
        # remaining guarded lots still survive and the search need not fall back.
        self._withdraw("lamp-01", 7)
        after = workflow.get_rollout(self.db, {"rollout_id": "glass-trial"})
        decision = after["searches"][0]
        self.assertTrue(decision["passed"])
        self.assertEqual(decision["chosen_snapshot"], "new-catalog")
        self.assertNotIn("lamp-01", decision["missing_lot_ids"])

    def test_formal_withdrawal_reranks_and_keeps_a_real_regression_pinned(self):
        # The broad query already fails at baseline. Withdrawing a new-catalog-only
        # lot (never part of the old guard) recomputes without changing that fallback.
        self.start()
        self.assertFalse(self.decision("lamp")["passed"])
        self._withdraw("lamp-17", 8)
        after = self.decision("lamp")
        self.assertFalse(after["passed"])
        self.assertEqual(after["chosen_snapshot"], "old-catalog")
        self.assertEqual(after["failing_combination"], "baseline")

    def test_enough_formal_withdrawals_can_shrink_the_guard_and_recover_a_search(self):
        # Once enough guarded lots are formally gone from both catalogs, the
        # surviving old top-ten set fits inside the new catalog's ranking and the
        # search recovers to the new catalog.
        self.start()
        self.assertFalse(self.decision("lamp")["passed"])
        # Withdraw seven original lots; only five guarded originals remain, and all
        # five still rank in the new catalog's top ten.
        for number in range(1, 8):
            lot_id = f"lamp-{number:02}"
            workflow.record_event(self.db, {
                "event_id": f"event-{lot_id}-2", "lot_id": lot_id, "revision": 2,
                "event_time": f"2026-10-{number + 10:02}T12:30:00Z", "kind": "withdraw",
                "reason": "formal cancel"})
        after = self.decision("lamp")
        self.assertTrue(after["passed"])
        self.assertEqual(after["chosen_snapshot"], "new-catalog")

    def test_withdrawing_new_only_lot_keeps_guard_intact(self):
        # lamp-17 exists only in the new catalog, so no old top-ten lot is lost.
        self.start()
        self._withdraw("lamp-17", 8)
        after = workflow.get_rollout(self.db, {"rollout_id": "trial"})
        glass = next(item for item in after["searches"]
                     if item["request"]["query"] == "glass")
        self.assertTrue(glass["passed"])
        self.assertEqual(glass["chosen_snapshot"], "new-catalog")


class RolloutLifecycleTests(RolloutCase):
    def test_recompute_is_idempotent_and_reflects_current_journal_cursor(self):
        self.start()
        first = workflow.recompute_rollout(self.db, {"rollout_id": "trial"})
        second = workflow.recompute_rollout(self.db, {"rollout_id": "trial"})
        self.assertEqual([item["chosen_snapshot"] for item in first["searches"]],
                         [item["chosen_snapshot"] for item in second["searches"]])

    def test_finalize_freezes_rollout_and_lists_it(self):
        self.start()
        workflow.finalize_rollout(self.db, {"rollout_id": "trial"})
        listing = workflow.list_rollouts(self.db, {})
        self.assertEqual(len(listing["rollouts"]), 1)
        self.assertTrue(listing["rollouts"][0]["finalized"])
        with self.assertRaisesRegex(ValueError, "already finalized"):
            workflow.finalize_rollout(self.db, {"rollout_id": "trial"})

    def test_rollout_requires_distinct_published_catalogs_in_order(self):
        with self.assertRaisesRegex(ValueError, "distinct catalogs"):
            workflow.start_rollout(self.db, {
                "rollout_id": "same", "old_snapshot": "old-catalog",
                "new_snapshot": "old-catalog", "searches": [self.broad_query]})
        with self.assertRaisesRegex(ValueError, "predate"):
            workflow.start_rollout(self.db, {
                "rollout_id": "reversed", "old_snapshot": "new-catalog",
                "new_snapshot": "old-catalog", "searches": [self.broad_query]})

    def test_rollout_rejects_unpublished_catalog(self):
        projection.advance(self.db, {"limit": 1000})
        snapshots.save(self.db, {"snapshot_id": "draft-catalog"})
        with self.assertRaisesRegex(ValueError, "unavailable"):
            workflow.start_rollout(self.db, {
                "rollout_id": "draft", "old_snapshot": "old-catalog",
                "new_snapshot": "draft-catalog", "searches": [self.broad_query]})

    def test_unknown_rollout_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unknown catalog rollout"):
            workflow.get_rollout(self.db, {"rollout_id": "ghost"})
        with self.assertRaisesRegex(ValueError, "Unknown catalog rollout"):
            workflow.recompute_rollout(self.db, {"rollout_id": "ghost"})


class CommittedPointInTimeTests(unittest.TestCase):
    """Concurrency: search routes by records committed at the same point in time."""

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "rollout.sqlite3"
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS)

    def _seed(self):
        def build(db):
            for number in range(1, 13):
                offer(db, f"lamp-{number:02}", f"Glass lamp {number:02}",
                      "hand blown glass lamp", estimate=1000 + number)
            publish_catalog(db, "old-catalog")
            for number in range(13, 18):
                offer(db, f"lamp-{number:02}", f"Brass lamp {number:02}",
                      "polished brass lamp", estimate=100 + number, day=4)
            publish_catalog(db, "new-catalog", previous="old-catalog")
        with self.app.storage.connection() as db:
            with self.app.storage.transaction(db):
                build(db)
        self.app.dispatch("start_rollout", {
            "rollout_id": "trial", "old_snapshot": "old-catalog",
            "new_snapshot": "new-catalog", "searches": [{"query": "glass", "limit": 20}]})

    def test_uncommitted_review_is_invisible_to_a_concurrent_reader(self):
        self._seed()
        # A reader opens a WAL snapshot before the pending review is committed.
        reader = sqlite3.connect(self.path, timeout=5)
        reader.row_factory = sqlite3.Row
        reader.execute("BEGIN")
        try:
            before = reader.execute(
                "SELECT chosen_snapshot, passed FROM rollout_search WHERE rollout_id='trial'"
            ).fetchone()
            self.assertEqual(before["chosen_snapshot"], "new-catalog")
            self.app.dispatch("record_pending_withdrawal", {
                "review_id": "review-lamp-01", "lot_id": "lamp-01", "reason": "dispute"})
            # The long-lived reader still sees the pre-commit routing decision.
            frozen = reader.execute(
                "SELECT chosen_snapshot, passed FROM rollout_search WHERE rollout_id='trial'"
            ).fetchone()
            self.assertEqual(frozen["chosen_snapshot"], "new-catalog")
        finally:
            reader.rollback()
            reader.close()
        # A fresh reader observes the committed fallback.
        fresh = sqlite3.connect(self.path, timeout=5)
        fresh.row_factory = sqlite3.Row
        committed = fresh.execute(
            "SELECT chosen_snapshot FROM rollout_search WHERE rollout_id='trial'"
        ).fetchone()
        fresh.close()
        self.assertEqual(committed["chosen_snapshot"], "old-catalog")

    def test_routed_search_reads_only_committed_records(self):
        self._seed()
        result, _ = self.app.dispatch("rollout_search_lots", {
            "rollout_id": "trial", "query": "glass", "limit": 20})
        self.assertEqual(result["catalog_snapshot"], "new-catalog")
        self.assertTrue(result["passed_guards"])
        # The readback names the catalog and journal cursor the decision was based on.
        self.assertEqual(result["rollout_id"], "trial")
        self.assertIn("evaluated_seq", result)

    def test_committed_review_immediately_flips_routing(self):
        self._seed()
        self.app.dispatch("record_pending_withdrawal", {
            "review_id": "review-lamp-01", "lot_id": "lamp-01", "reason": "dispute"})
        result, _ = self.app.dispatch("rollout_search_lots", {
            "rollout_id": "trial", "query": "glass", "limit": 20})
        self.assertEqual(result["catalog_snapshot"], "old-catalog")
        self.assertFalse(result["passed_guards"])
        self.assertEqual(result["failing_combination"], "pending_withdraw:lamp-01")


class RolloutHttpTransportTests(unittest.TestCase):
    """The new actions are reachable through the same HTTP contract."""

    @classmethod
    def setUpClass(cls):
        from http.client import HTTPConnection
        from threading import Thread
        from service.http_api import ApiServer
        cls.HTTPConnection = HTTPConnection
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.app = Application(Path(directory.name) / "http.sqlite3",
                              workflow.configure, workflow.ACTIONS)
        with cls.app.storage.connection() as db:
            with cls.app.storage.transaction(db):
                for number in range(1, 13):
                    offer(db, f"lamp-{number:02}", f"Glass lamp {number:02}",
                          "hand blown glass lamp", estimate=1000 + number)
                publish_catalog(db, "old-catalog")
                for number in range(13, 18):
                    offer(db, f"lamp-{number:02}", f"Brass lamp {number:02}",
                          "polished brass lamp", estimate=100 + number, day=4)
                publish_catalog(db, "new-catalog", previous="old-catalog")
        cls.app.dispatch("start_rollout", {
            "rollout_id": "trial", "old_snapshot": "old-catalog",
            "new_snapshot": "new-catalog", "searches": [{"query": "glass", "limit": 20}]})
        cls.api = ApiServer(("127.0.0.1", 0), cls.app)
        cls.addClassCleanup(cls.api.server_close)
        worker = Thread(target=cls.api.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)

    def post(self, action, body):
        import json
        conn = self.HTTPConnection(*self.api.server_address, timeout=3)
        self.addCleanup(conn.close)
        conn.request("POST", f"/v1/actions/{action}", json.dumps(body),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_rollout_actions_round_trip_over_http(self):
        status, body = self.post("rollout_search_lots", {
            "rollout_id": "trial", "query": "glass", "limit": 20})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["catalog_snapshot"], "new-catalog")
        status, body = self.post("get_rollout", {"rollout_id": "trial"})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["searches"][0]["chosen_snapshot"], "new-catalog")
        status, body = self.post("list_rollouts", {})
        self.assertEqual(status, 200)
        self.assertEqual([r["rollout_id"] for r in body["result"]["rollouts"]], ["trial"])

    def test_invalid_rollout_input_returns_422(self):
        status, body = self.post("rollout_search_lots", {"rollout_id": "trial", "query": "vase"})
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "invalid_action_input")
