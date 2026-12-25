import os
import unittest
from unittest.mock import patch
from scripts.check_queue import audit


@patch.dict(os.environ, CHECK_GROUP="1", CHECK_DIGEST="2")
class QueueCheck(unittest.TestCase):
    def test_conflict_and_queue(self):
        cfg = dict(projects=[dict(group_id=1, notebook_id="a"), dict(group_id="1", notebook_id="b"),
                             dict(group_id=2, digest=dict(enabled=True))], digest_pending_queue=[2, "2"])
        self.assertEqual(audit(cfg), dict(group_rows=2, populated=2, distinct=2, queue_size=2,
                         queued=2, candidate_unique=True, candidate_enabled=True))
        cfg["projects"][1]["notebook_id"] = "a"
        self.assertEqual(audit(cfg)["distinct"], 1)

    def test_no_false_empty(self):
        with self.assertRaises(KeyError):
            audit(dict(projects=[]))

    def test_only_unique_queued_target_can_be_inspected(self):
        from scripts.check_queue import route
        row = dict(group_id=2, notebook_name="Example", digest=dict(enabled=True, question="ask"),
                   notebook_id="00000000-0000-4000-8000-000000000001")
        cfg = dict(projects=[row], digest_pending_queue=[2])
        self.assertEqual(route(cfg, audit(cfg))['title'], 'Example')
        for queue in [[], [2,2]]:
            cfg['digest_pending_queue'] = queue
            self.assertIsNone(route(cfg, audit(cfg)))
        cfg['digest_pending_queue'] = [2]
        for extra in [dict(group_id=3, notebook_name='example'),dict(group_id=3,notebook_id=row['notebook_id'])]:
            cfg['projects'] = [row,extra]
            self.assertIsNone(route(cfg, audit(cfg)))
