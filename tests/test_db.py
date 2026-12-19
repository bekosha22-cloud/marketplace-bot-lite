import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from db import OrderDB


class TestOrderDB(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test_db.sqlite"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_wal_mode_and_timeout_configured(self) -> None:
        db = OrderDB(self.db_path)
        with db._connect() as conn:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        self.assertEqual(str(journal_mode).lower(), "wal")
        self.assertEqual(int(busy_timeout), 15000)

        with patch("db.sqlite3.connect", wraps=sqlite3.connect) as mock_connect:
            with db._connect():
                pass
            mock_connect.assert_called_once()
            self.assertEqual(mock_connect.call_args.kwargs.get("timeout"), 15.0)

    async def test_concurrent_to_thread_operations_without_lock_errors(self) -> None:
        db = OrderDB(self.db_path)

        def worker(idx: int) -> str:
            ref = f"FP-CONC-{idx}"
            pending, _ = db.create_or_get_pending(
                external_ref=ref,
                marketplace="funpay",
                chat_id=str(1000 + idx),
                buyer_username=f"buyer_{idx}",
                lot_description="Weekly Diamond Pass RU",
                sale_price_rub=220.0,
                product_alias="mlbb_ru_weekly",
                item_id=294,
                item_name="Weekly Diamond Pass (RU)",
                required_fields=["player_id", "zone_id"],
                state="ready",
            )
            db.update_pending(pending["id"], player_name=f"Nick_{idx}")
            db.save_intent(
                order_id=f"ord-{idx}",
                external_ref=ref,
                marketplace="funpay",
                item_id=294,
                item_name="Weekly Diamond Pass (RU)",
                quantity=1,
                requirements={"player_id": "123456789", "zone_id": "1234"},
                unit_cost_usd=1.9,
                usdt_rub_rate=85.0,
                sale_price_rub=220.0,
                net_payout_rub=195.0,
                profit_rub=33.5,
            )
            db.update_status(f"ord-{idx}", "completed")
            db.list_active_pending(20)
            return ref

        results = await asyncio.gather(*(asyncio.to_thread(worker, i) for i in range(25)))
        self.assertEqual(len(results), 25)
        self.assertEqual(db.summary()["total_orders"], 25)

    def test_legacy_unique_migration_and_partial_unique_index(self) -> None:
        conn = sqlite3.connect(self.db_path)
        with conn:
            conn.execute(
                """
                CREATE TABLE orders (
                    order_id TEXT PRIMARY KEY,
                    external_ref TEXT UNIQUE,
                    marketplace TEXT NOT NULL,
                    item_id INTEGER NOT NULL,
                    item_name TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    requirements_json TEXT NOT NULL,
                    unit_cost_usd REAL NOT NULL,
                    total_cost_usd REAL NOT NULL,
                    usdt_rub_rate REAL NOT NULL,
                    sale_price_rub REAL NOT NULL,
                    net_payout_rub REAL NOT NULL,
                    profit_rub REAL NOT NULL,
                    status TEXT NOT NULL,
                    player_name TEXT,
                    raw_response_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, external_ref, marketplace, item_id, item_name,
                    quantity, requirements_json, unit_cost_usd, total_cost_usd,
                    usdt_rub_rate, sale_price_rub, net_payout_rub, profit_rub,
                    status, player_name, raw_response_json, created_at, updated_at
                ) VALUES (
                    'ord-old-err', 'FP-RETRY-1', 'funpay', 294, 'Weekly',
                    1, '{}', 1.9, 1.9, 85.0, 220.0, 195.0, 33.0,
                    'error:TIMEOUT', NULL, NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
                )
                """
            )
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, external_ref, marketplace, item_id, item_name,
                    quantity, requirements_json, unit_cost_usd, total_cost_usd,
                    usdt_rub_rate, sale_price_rub, net_payout_rub, profit_rub,
                    status, player_name, raw_response_json, created_at, updated_at
                ) VALUES (
                    'ord-old-ok', 'FP-KEEP-1', 'funpay', 294, 'Weekly',
                    1, '{}', 1.9, 1.9, 85.0, 220.0, 195.0, 33.0,
                    'completed', 'Nick', NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
                )
                """
            )
        conn.close()

        db = OrderDB(self.db_path)
        self.assertIsNone(db.find_active_by_external_ref("FP-RETRY-1"))
        self.assertIsNotNone(db.find_by_external_ref("FP-RETRY-1"))
        self.assertIsNotNone(db.find_active_by_external_ref("FP-KEEP-1"))

        # Retry insert for FP-RETRY-1 succeeds because old row is error:TIMEOUT
        db.save_intent(
            order_id="ord-new-retry",
            external_ref="FP-RETRY-1",
            marketplace="funpay",
            item_id=294,
            item_name="Weekly",
            quantity=1,
            requirements={"player_id": "123456789", "zone_id": "1234"},
            unit_cost_usd=1.9,
            usdt_rub_rate=85.0,
            sale_price_rub=220.0,
            net_payout_rub=195.0,
            profit_rub=33.0,
        )
        active = db.find_active_by_external_ref("FP-RETRY-1")
        self.assertIsNotNone(active)
        self.assertEqual(active["order_id"], "ord-new-retry")
        self.assertEqual(db.find_by_external_ref("FP-RETRY-1")["order_id"], "ord-new-retry")

        # Duplicate active insert for FP-KEEP-1 is blocked by partial unique index
        with self.assertRaises(sqlite3.IntegrityError):
            db.save_intent(
                order_id="ord-dup-keep",
                external_ref="FP-KEEP-1",
                marketplace="funpay",
                item_id=294,
                item_name="Weekly",
                quantity=1,
                requirements={},
                unit_cost_usd=1.9,
                usdt_rub_rate=85.0,
                sale_price_rub=220.0,
                net_payout_rub=195.0,
                profit_rub=33.0,
            )

    def test_processing_transition_and_settings_persistence(self) -> None:
        db = OrderDB(self.db_path)
        p, _ = db.create_or_get_pending(
            external_ref="FP-PROC-1",
            marketplace="funpay",
            chat_id="100",
            buyer_username="buyer",
            lot_description="Weekly",
            sale_price_rub=220.0,
            state="ready",
        )
        self.assertTrue(db.claim_pending_for_processing(p["id"]))
        db.update_pending(p["id"], s2t_order_id="s2t-uuid-1")

        processing = db.list_processing_pending()
        self.assertEqual(len(processing), 1)
        self.assertEqual(processing[0]["s2t_order_id"], "s2t-uuid-1")

        row1, t1 = db.transition_processing_pending(p["id"], target_state="completed", last_error=None)
        row2, t2 = db.transition_processing_pending(p["id"], target_state="completed", last_error=None)
        self.assertTrue(t1)
        self.assertFalse(t2)
        self.assertEqual(row1["state"], "completed")
        self.assertEqual(row2["state"], "completed")

        self.assertIsNone(db.get_setting("dry_run"))
        db.set_setting("dry_run", "false")
        db_reloaded = OrderDB(self.db_path)
        self.assertEqual(db_reloaded.get_setting("dry_run"), "false")

    def test_find_active_pending_prioritizes_awaiting_id_over_ready(self) -> None:
        db = OrderDB(self.db_path)
        p_wait, _ = db.create_or_get_pending(
            external_ref="FP-WAIT-1",
            marketplace="funpay",
            chat_id="chat-repeat",
            buyer_username="repeat_buyer",
            lot_description="Lot 1",
            sale_price_rub=155.0,
            state="awaiting_id",
        )
        p_ready, _ = db.create_or_get_pending(
            external_ref="FP-READY-2",
            marketplace="funpay",
            chat_id="chat-repeat",
            buyer_username="repeat_buyer",
            lot_description="Lot 2",
            sale_price_rub=445.0,
            state="ready",
        )
        self.assertNotEqual(p_wait["id"], p_ready["id"])
        picked_chat = db.find_active_pending_by_chat("chat-repeat")
        picked_buyer = db.find_active_pending_by_buyer("repeat_buyer")
        self.assertIsNotNone(picked_chat)
        self.assertEqual(picked_chat["id"], p_wait["id"])
        self.assertEqual(picked_buyer["id"], p_wait["id"])

    def test_unified_accounting_summary_and_order_refund(self) -> None:
        db = OrderDB(self.db_path)
        db.save_intent(
            order_id="ord-man-1",
            external_ref="FP-MAN-1",
            marketplace="funpay",
            item_id=0,
            item_name="60 UC",
            quantity=1,
            requirements={},
            unit_cost_usd=0.98,
            usdt_rub_rate=87.0,
            sale_price_rub=150.0,
            net_payout_rub=127.95,
            profit_rub=42.69,
        )
        db.update_status("ord-man-1", "manual_completed")

        db.create_or_get_afk_delivery(
            external_ref="PLK-AFK-1",
            marketplace="playerok",
            chat_id="c1",
            buyer_username="b1",
            lot_description="Duolingo Super",
            product_alias="duolingo_super_1m",
            product_name="Duolingo Super 1 месяц",
            mode="shared",
            quantity=1,
            sale_price_rub=90.0,
            cost_rub=15.0,
            net_payout_rub=69.93,
            profit_rub=35.93,
            status="sent",
        )

        s = db.summary()
        self.assertEqual(s["total_sales_count"], 2)
        self.assertAlmostEqual(s["total_sales_rub"], 240.0, places=2)
        self.assertAlmostEqual(s["total_net_payout_rub"], 197.88, places=2)
        self.assertAlmostEqual(s["total_profit_rub"], 78.62, places=2)
        self.assertEqual(s["by_marketplace"]["funpay"]["count"], 1)
        self.assertEqual(s["by_marketplace"]["playerok"]["count"], 1)

        events = db.recent_financial_events(10)
        self.assertEqual(len(events), 2)

        refunded = db.mark_order_refunded_by_ref("FP-MAN-1")
        self.assertIsNotNone(refunded)
        self.assertEqual(refunded["status"], "refunded")
        s_after = db.summary()
        self.assertEqual(s_after["total_sales_count"], 1)
        self.assertEqual(s_after["refunded_count"], 1)
        self.assertAlmostEqual(s_after["refunded_rub"], 150.0, places=2)
        self.assertAlmostEqual(s_after["total_profit_rub"], 35.93, places=2)


if __name__ == "__main__":
    unittest.main()
