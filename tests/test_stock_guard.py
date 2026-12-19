import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import OrderDB
import stock_guard


class StockGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = OrderDB(Path(tmp.name) / "sample.db")
        self.alias = "twitch_drops_sample"
        self.db.set_setting(stock_guard.SETTING, json.dumps({self.alias: {"new": ["a", "b"], "other": ["c"]}}))
        now = datetime.now(timezone.utc)
        self.db.upsert_twitch_campaign(dict(campaign_id="new", name="Live", status="ACTIVE",
                                           starts_at=(now-timedelta(days=1)).isoformat(),
                                           ends_at=(now+timedelta(days=1)).isoformat()))
        self.db.upsert_twitch_accounts([dict(username=name, auth_token=name) for name in ("partial", "good")])
        self.claims = [dict(campaign_id="new", drop_id="a", state="awaiting_link"),
                       dict(campaign_id="new", drop_id="b", state="confirmed"),
                       dict(campaign_id="other", drop_id="c", state="confirmed")]
        ids = {a["username"]: a["id"] for a in self.db.list_twitch_accounts()}
        self.good = ids["good"]
        for name in ("partial", "good"):
            claims = self.claims if name == "good" else self.claims[:2] + [dict(self.claims[2], campaign_id="old")]
            self.db.update_twitch_account(ids[name], status="promoted", assigned_product_alias=self.alias,
                                          claimed_drops=claims)
            self.db.add_afk_stock_items(self.alias, [f"Twitch: {name}:test"])

    def test_skip_partial_and_retry(self):
        self.assertEqual(self.db.count_afk_stock(), {self.alias: 1})
        self.assertEqual(self.db.get_afk_unsold_counts()[self.alias], 1)
        self.assertIsNone(self.db.claim_afk_stock_items(self.alias, 2, "too-many"))
        rows = self.db.claim_afk_stock_items(self.alias, 1, "first")
        self.assertEqual(rows[0]["payload"], "Twitch: good:test")
        self.assertEqual(rows, self.db.claim_afk_stock_items(self.alias, 1, "first"))
        self.assertIsNone(self.db.claim_afk_stock_items(self.alias, 1, "second"))

    def test_expired_wait_and_duplicate(self):
        self.db.upsert_twitch_campaign(dict(campaign_id="new", name="Ended", status="EXPIRED"))
        self.assertEqual(self.db.count_afk_stock(self.alias)[self.alias], 0)
        self.claims[0]["state"] = "confirmed"
        self.db.update_twitch_account(self.good, claimed_drops=self.claims[:2]+self.claims[:1])
        self.assertEqual(self.db.list_available_afk_stock_items(self.alias), [])
        self.db.update_twitch_account(self.good, claimed_drops=self.claims)
        self.assertEqual(len(self.db.reserve_funpay_stock(self.alias)), 1)

    def test_unenrolled_and_unknown(self):
        self.db.add_afk_stock_items("other", ["untracked"])
        self.db.add_afk_stock_items(self.alias, ["Twitch: unknown:test"])
        self.assertEqual(self.db.count_afk_stock(), {self.alias: 1, "other": 1})

    def test_confirmed_only_blocks_delivery_and_reservation_until_confirmed(self):
        alias = "twitch_drops_dead_by_daylight"
        self.db.set_setting(stock_guard.SETTING, json.dumps({alias: {"new": ["a", "b"], "other": ["c"]}}))
        self.db.update_twitch_account(self.good, assigned_product_alias=alias)
        self.db.add_afk_stock_items(alias, ["Twitch: good:test"])
        # awaiting_link is allowed while campaign is active (buyer links & claims with guide)
        self.assertEqual(self.db.count_afk_stock(alias)[alias], 1)
        # If explicitly listed in CONFIRMED_ONLY, awaiting_link is blocked until confirmed
        orig = stock_guard.CONFIRMED_ONLY
        stock_guard.CONFIRMED_ONLY = frozenset({alias})
        try:
            self.assertEqual(self.db.count_afk_stock(alias)[alias], 0)
            self.assertIsNone(self.db.claim_afk_stock_items(alias, 1, "blocked"))
            self.assertFalse(self.db.reserve_funpay_stock(alias))
            self.claims[0]["state"] = "confirmed"
            self.db.update_twitch_account(self.good, claimed_drops=self.claims)
            self.assertEqual(self.db.count_afk_stock(alias)[alias], 1)
            self.assertEqual(len(self.db.claim_afk_stock_items(alias, 1, "accepted")), 1)
        finally:
            stock_guard.CONFIRMED_ONLY = orig

    def test_hold_only_for_enrolled_products_and_only_until_confirmation(self):
        self.assertNotIn("twitch_drops_world_of_warcraft", stock_guard.CONFIRMED_ONLY)
        self.assertEqual(stock_guard.CONFIRMED_ONLY, frozenset())
