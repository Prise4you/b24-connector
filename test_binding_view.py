import unittest
from sync_health import active_projects, validate_targets

NB = "12345678-1234-1234-1234-123456789abc"


class BindingTest(unittest.TestCase):
    def test_order_and_no_mutation(self):
        real = dict(group_id=300, notebook_id=NB)
        blank = dict(group_id="300", notebook_id="")
        other = dict(group_id=301)
        for rows in ([blank, real, other], [real, blank, other]):
            view = active_projects(rows)
            self.assertEqual(view, [real, other])
            self.assertIs(view[1], other)
            self.assertEqual(len(rows), 3)
            self.assertEqual(blank["notebook_id"], "")
            self.assertIn(0, validate_targets(view, {}, set(), lambda _: False))

    def test_conflicts_remain(self):
        real = dict(group_id=300, notebook_id=NB)
        for bad in (NB, " ", "broken", 0, NB.upper()):
            rows = [real, dict(group_id=300, notebook_id=bad)]
            self.assertEqual(active_projects(rows), rows)
            self.assertEqual(len(validate_targets(rows, {}, {NB}, None)), 2)
        rows = active_projects([real, dict(group_id=300)])
        self.assertEqual(len(validate_targets(rows, dict(enabled=True, notebook_id=NB), {NB}, None)), 2)
