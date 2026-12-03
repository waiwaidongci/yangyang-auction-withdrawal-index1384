import json
from pathlib import Path

from service.domain import workflow
from tests.auction_setup import AuctionCase, record


class WorkflowTests(AuctionCase):
    def test_setup_is_repeatable(self):
        record(self.db)
        workflow.configure(self.db)
        self.assertEqual(workflow.status(self.db, {})["event_seq"], 1)

    def test_rebuild_with_wrong_cursor_fails(self):
        with self.assertRaisesRegex(ValueError, "changed before"):
            workflow.recover_projection(self.db, {"expected_indexed_seq": 3})

    def test_explanation_denies_unavailable_documents(self):
        record(self.db)
        self.publish()
        record(self.db, revision=2, kind="withdraw")
        self.assertFalse(workflow.explain_hit(self.db, {"lot_id": "lamp-a", "query": "opal"})["available"])

    def test_unexpected_mutation_key_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unexpected fields"):
            workflow.advance_index(self.db, {"skip": 5})

    def test_public_actions_reject_drafts(self):
        record(self.db)
        workflow.advance_index(self.db,{})
        workflow.take_snapshot(self.db, {"snapshot_id": "draft"})
        with self.assertRaisesRegex(ValueError, "unavailable"):
            workflow.search_lots(self.db, {"snapshot_id": "draft", "query": "lamp"})

    def test_demo(self):
        for step in json.loads((Path(__file__).parents[1] / "fixtures/demo.json").read_text()):
            with self.subTest(action=step["action"]):
                got = workflow.ACTIONS[step["action"]](self.db, step["data"])
                self.assertEqual({key: got[key] for key in step["expect"]}, step["expect"])
