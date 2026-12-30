import unittest
from scripts.reconcile_digest import routes

class ReconciliationTest(unittest.TestCase):
    def test_select(self):
        p = dict(group_id=1, notebook_name="Test", notebook_id="12345678-1234-1234-1234-123456789abc",digest=dict(enabled=True,question="test"))
        cfg = dict(projects=[p,dict(group_id=1),dict(group_id=2,digest=dict(enabled=False))])
        rows, blocked = routes(cfg, "2026-11")
        self.assertEqual(([r["gid"] for r in rows],blocked),([1],0))
        cfg["projects"].append(dict(p,group_id=3,notebook_id="22345678-1234-1234-1234-123456789abc"))
        self.assertEqual(routes(cfg,"2026-11"),([],2))
