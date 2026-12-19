import unittest
from twitch_supply import plan, complete_rewards


class SupplyTest(unittest.TestCase):
    def setUp(self):
        self.c = dict(campaign_id="one", product_alias="a", starts_at="2026-01-01T00:00:00Z",
                      ends_at="2099-01-01T00:00:00Z", status="ACTIVE", farm_enabled=True,
                      max_minutes=10, drops=[dict(drop_id="x", name="X", required_minutes=10)])
        self.p = dict(alias="a", funpay_lot=dict(node_id=1))
        self.pool = [dict(id=i, status="idle") for i in range(10)]

    def jobs(self, n=0, sold=0, since="2026-02-01"):
        return plan(self.pool, [self.c], [self.p], {"a": n}, {"a": sold}, since, False)

    def test_cap(self):
        self.pool[0].update(status="farming", assigned_product_alias="a")
        self.assertEqual(len(self.jobs(2, 20)), 2)
        self.assertFalse(self.jobs(4, 20))
        self.assertFalse(self.jobs(24, 0))

    def test_reserve(self):
        for a in self.pool:
            a["status"] = "reserve"
        self.assertFalse(self.jobs())
        self.assertEqual(len(self.jobs(since="2025")), 1)
        self.c["farm_enabled"] = False
        self.assertFalse(self.jobs(since="2025"))

    def test_sales(self):
        self.assertEqual(len(self.jobs(0, 1)), 2)
        self.assertEqual(len(self.jobs(0, 3)), 5)

    def test_complete(self):
        acc = dict(claimed_drops=[dict(drop_id="x", campaign_id="one", state="confirmed")])
        group = [self.c, dict(drops=[dict(drop_id="y", name="Y", required_minutes=2)])]
        self.assertFalse(complete_rewards(acc, group))
        acc["claimed_drops"].append(dict(drop_id="y", state="confirmed"))
        self.assertEqual(complete_rewards(acc, group), ["X", "Y"])

    def test_preassigned_non_rust_gets_campaign(self):
        self.pool = [dict(id=1, status="idle", assigned_product_alias="a", target_campaign_id="")]
        jobs = self.jobs(0, 0)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0][0]["id"], 1)
        self.assertEqual(jobs[0][1]["campaign_id"], "one")
