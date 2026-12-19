import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from db import OrderDB
from finance_review import capture, lines


class FinancialReviewTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = OrderDB(Path(directory.name) / "tmp.db")
        self.now = datetime.now(timezone.utc)
        with self.db._connect() as conn:
            conn.execute("""INSERT INTO pending_orders
                (marketplace, external_ref, lot_description, sale_price_rub, state, created_at, updated_at)
                VALUES ('funpay', 'FP-A', 'test', 71, 'completed', ?, ?)""",
                         (self.now.isoformat(), self.now.isoformat()))

    def row(self, key, status, amount):
        return SimpleNamespace(id=key, date=self.now, price=amount, status=SimpleNamespace(name=status))

    def test_reconcile_without_counting_twice(self):
        self.assertEqual(self.db.stats_summary()["review"]["unpriced_count"], 1)
        rows = [self.row("A", "CLOSED", 71), self.row("B", "REFUNDED", 50), self.row("C", "PAID", 2)]
        capture(self.db, "funpay", "FP", rows)
        capture(self.db, "funpay", "FP", rows)
        st = self.db.stats_summary("7d")
        self.assertEqual(st["review"]["unpriced_rub"], 71)
        self.assertEqual(st["review"]["open_rub"], 2)
        self.assertEqual(st["review"]["refund_rub"], 50)
        self.assertEqual(st["total_profit_rub"], 0)
        capture(self.db, "funpay", "FP", [self.row("C", "CLOSED", 2), self.row("A", "REFUNDED", 71)])
        info = self.db.stats_summary()["review"]
        self.assertEqual((info["unpriced_count"], info["unpriced_rub"]), (1, 2))
        self.assertEqual(info["refund_count"], 2)
        self.assertEqual(info["open_count"], 0)

    def test_corrupt_cache_keeps_local_sales_and_recovers_on_sync(self):
        key = "finance.sales.funpay"
        for raw in ("{invalid", "[]", "null", ""):
            with self.subTest(raw=raw):
                self.db.set_setting(key, raw)
                summary = self.db.stats_summary()
                self.assertEqual(summary["review"]["unpriced_rub"], 71)
                self.assertTrue(summary["review"]["cache_partial"])
                self.assertIn("Часть кеша продаж пропущена", " ".join(lines(summary)))
                self.assertEqual(self.db.get_setting(key), raw)

                capture(self.db, "funpay", "FP", [])
                self.assertEqual(self.db.get_setting(key), raw)
                capture(self.db, "funpay", "FP", [self.row("B", "CLOSED", 12)])
                info = self.db.stats_summary()["review"]
                self.assertFalse(info["cache_partial"])
                self.assertEqual((info["unpriced_count"], info["unpriced_rub"]), (2, 83))

    def test_partial_cache_preserves_good_rows_and_pending_fallback(self):
        key = "finance.sales.funpay"
        when = self.now.isoformat()
        raw = json.dumps({
            "FP-A": ["not-an-iso-date", "CLOSED", 500],
            "FP-GOOD": [when, "PAID", 15],
            "FP-BAD-SHAPE": [when, "CLOSED"],
            "FP-BAD-STATUS": [when, None, 800],
            "FP-BAD-PRICE": [when, "CLOSED", "500"],
            "FP-BOOL": [when, "CLOSED", True],
            "FP-NAN": [when, "CLOSED", float("nan")],
        })
        self.db.set_setting(key, raw)
        info = self.db.stats_summary()["review"]
        self.assertTrue(info["cache_partial"])
        self.assertEqual((info["unpriced_count"], info["unpriced_rub"]), (1, 71))
        self.assertEqual((info["open_count"], info["open_rub"]), (1, 15))
        self.assertEqual(self.db.get_setting(key), raw)

        capture(self.db, "funpay", "FP", [self.row("NEW", "REFUNDED", 22)])
        self.assertEqual(set(json.loads(self.db.get_setting(key))), {"FP-GOOD", "FP-NEW"})
        info = self.db.stats_summary()["review"]
        self.assertFalse(info["cache_partial"])
        self.assertEqual((info["unpriced_rub"], info["open_rub"], info["refund_rub"]), (71, 15, 22))

    def test_period_and_priced_sale(self):
        old = self.row("Y", "CLOSED", 80)
        old.date -= timedelta(days=45)
        capture(self.db, "funpay", "FP", [old, self.row("A", "PAID", 71)])
        with self.db._connect() as conn:
            conn.execute("""INSERT INTO afk_deliveries (marketplace, external_ref, lot_description,
                product_alias, product_name, mode, status, sale_price_rub, net_payout_rub, cost_rub,
                profit_rub, created_at, updated_at)
                VALUES ('funpay','FP-A','lot','x','A&B','stock','sent',71,60,72,-12,?,?)""",
                         (self.now.isoformat(), self.now.isoformat()))
        st = self.db.stats_summary("30d")
        self.assertEqual(st["review"]["unpriced_count"], 0)
        self.assertEqual(st["review"]["paid_rub"], 71)
        self.assertEqual(st["total_sales_rub"], 71)
        self.assertEqual(st["total_profit_rub"], -12)
        self.assertIn("A&amp;B", " ".join(lines(st)))
        self.assertEqual(self.db.stats_summary()["review"]["unpriced_rub"], 80)
