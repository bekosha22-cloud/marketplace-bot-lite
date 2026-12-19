"""Regression checks for stock safety, catalog edits and marketplace routing."""
from __future__ import annotations

import asyncio
import logging
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from afk_service import (
    AfkDeliveryService,
    auto_hide_afk_lot,
    auto_publish_afk_lot,
    auto_republish_playerok_lot,
    deliver_afk_result,
)
from config import (
    _parse_env_file,
    _parse_float,
    load_afk_products,
    match_afk_product_by_lot,
    save_afk_products,
)
from db import OrderDB
from error_alerts import ErrorAlertManager
from funpay_listener import funpay_save_error
from publish_playerok import ItemPriority, _fetch_active_items, _pick_priority_status
from tg_bot import RedactingFormatter, handle_manual_budget_for_order, mask_proxy_url
from tg_handlers.settings import (
    _persist_env_value,
    get_manual_budget_usd,
    set_manual_budget_usd,
)
from twitch_farmer import ensure_twitch_afk_product


class DeliverySafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.catalog = self.root / "items.json"
        self.db = OrderDB(self.root / "orders.db")
        self.cfg = SimpleNamespace(
            afk_enabled=True, dry_run=False, usdt_rub_rate=85, withdraw_batch_rub=1000,
            playerok_auto_confirm=True,
        )
        self.product = {
            "alias": "sample", "name": "Sample item", "enabled": True, "mode": "stock",
            "keywords": ["sample item"], "funpay_lot": {"node_id": 1},
            "playerok_lot": {"title": "Sample item"},
        }
        save_afk_products([self.product], self.catalog)
        self.svc = AfkDeliveryService(self.db, self.cfg, products_path=self.catalog)
        self.order = dict(
            marketplace="funpay", external_ref="FP-X", chat_id="42", buyer_username="buyer",
            lot_description="Sample item", sale_price_rub=50,
        )

    async def test_only_one_sender_can_use_a_prepared_delivery(self):
        self.db.add_afk_stock_items("sample", ["one"])
        prep = self.svc.prepare_delivery(**self.order)
        bridge = SimpleNamespace(is_connected=True, send_chat_message=AsyncMock(return_value=True))
        kwargs = dict(bridge=bridge, market="funpay", config=self.cfg, afk_service=self.svc)
        results = await asyncio.gather(*(deliver_afk_result(prep, **kwargs) for _ in range(4)))
        self.assertEqual(sum(item["ok"] for item in results), 1)
        bridge.send_chat_message.assert_awaited_once()
        self.assertEqual(self.db.get_afk_delivery_by_ref("FP-X")["status"], "sent")

    async def test_refund_before_send_blocks_delivery(self):
        self.db.add_afk_stock_items("sample", ["one"])
        prep = self.svc.prepare_delivery(**self.order)
        self.db.update_afk_delivery(prep["delivery"]["id"], status="refunded")
        bridge = SimpleNamespace(is_connected=True, send_chat_message=AsyncMock())
        result = await deliver_afk_result(
            prep, bridge=bridge, market="funpay", config=self.cfg, afk_service=self.svc
        )
        self.assertFalse(result["ok"])
        bridge.send_chat_message.assert_not_awaited()
        self.assertEqual(result["delivery"]["status"], "refunded")

    async def test_refund_during_send_prevents_automatic_confirmation(self):
        self.db.add_afk_stock_items("sample", ["one"])
        prep = self.svc.prepare_delivery(**{**self.order, "marketplace": "playerok", "external_ref": "PLK-X"})

        async def send(*args):
            self.db.update_afk_delivery(prep["delivery"]["id"], status="refunded")
            return True

        bridge = SimpleNamespace(is_connected=True, send_chat_message=send, confirm_deal=AsyncMock())
        result = await deliver_afk_result(
            prep, bridge=bridge, market="playerok", config=self.cfg, afk_service=self.svc
        )
        bridge.confirm_deal.assert_not_awaited()
        self.assertEqual(result["delivery"]["status"], "refunded")

    def test_manual_budget_is_atomic_across_reopens_and_refunds(self):
        set_manual_budget_usd(self.db, 7.09)
        other = OrderDB(self.db.db_path)
        self.assertEqual(get_manual_budget_usd(other), 7.09)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda db: db.apply_manual_budget("FP-A", 1.10), [self.db, other] * 2))
        self.assertEqual(sum(bool(row.get("deducted")) for row in results), 1)
        self.assertEqual(get_manual_budget_usd(other), 5.99)
        self.assertIsNone(self.db.close_manual_budget("unknown", restore=True))
        self.assertEqual(other.close_manual_budget("FP-A", restore=True), (1.1, 7.09))
        self.assertIsNone(self.db.close_manual_budget("FP-A", restore=True))
        self.assertTrue(other.apply_manual_budget("FP-A", 0.45)["blocked"])
        self.assertEqual(get_manual_budget_usd(self.db), 7.09)

    async def test_rejected_refund_is_not_announced_as_complete_or_repeated(self):
        set_manual_budget_usd(self.db, 0.50)
        bridge = SimpleNamespace(
            is_connected=True, refund_order=AsyncMock(return_value={"ok": False}),
            send_chat_message=AsyncMock(), deactivate_lots_by_aliases=AsyncMock(return_value=[]),
        )
        product = {"alias": "sample", "manual_cost_usd": 2.0}
        kwargs = dict(
            bridge=bridge, products=[product], product=product, quantity=1,
            external_ref="FP-B", chat_id="42",
        )
        result = await handle_manual_budget_for_order(db=self.db, **kwargs)
        self.assertTrue(result["blocked"])
        self.assertIn("не подтверждён", bridge.send_chat_message.await_args.args[1])
        set_manual_budget_usd(self.db, 10.00)
        duplicate = await handle_manual_budget_for_order(db=OrderDB(self.db.db_path), **kwargs)
        self.assertTrue(duplicate["blocked"])
        self.assertTrue(duplicate["duplicate"])
        bridge.refund_order.assert_awaited_once()
        bridge.send_chat_message.assert_awaited_once()
        self.assertEqual(get_manual_budget_usd(self.db), 10.00)

    def test_env_write_is_atomic_and_rejects_injected_lines(self):
        env = self.root / ".env"
        original = b"\xef\xbb\xbfFIRST = old\r\nSECOND=old\r\n"
        env.write_bytes(original)
        for invalid in ("first\nNEW=extra", "first\rSECOND=extra", "first\u2028NEW=extra", "\x00"):
            with self.assertRaises(ValueError):
                _persist_env_value("FIRST", invalid, env)
        with patch("tg_handlers.settings.os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                _persist_env_value("FIRST", "new", env)
        self.assertEqual(env.read_bytes(), original)
        self.assertFalse(list(self.root.glob(".env.*")))
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda key: _persist_env_value(key, "new", env), ("FIRST", "SECOND")))
        self.assertEqual(_parse_env_file(env), {"FIRST": "new", "SECOND": "new"})
        self.assertEqual(env.read_bytes().count(b"\r\n"), 2)

    def test_finite_numeric_settings(self):
        for invalid in ("nan", "-inf", "inf", "1e999"):
            self.assertEqual(_parse_float(invalid, 42), 42)
            with self.assertRaises(ValueError):
                set_manual_budget_usd(self.db, float(invalid))
        self.assertEqual(_parse_float("12,34", 0), 12.34)

    def test_funpay_save_needs_explicit_success(self):
        def check(status, data):
            return funpay_save_error(SimpleNamespace(status_code=status, json=lambda: data))

        for body in ({"done": True}, {"error": False}, {"error": 0}):
            self.assertIsNone(check(200, body))
        for body in (None, [], {}, {"unexpected": True}):
            self.assertTrue(check(200, body)["uncertain"])
        self.assertTrue(check(500, {"done": True})["uncertain"])
        self.assertTrue(check(408, {})["uncertain"])
        self.assertFalse(check(400, {})["uncertain"])
        self.assertFalse(check(200, {"done": False, "error": False})["uncertain"])
        self.assertNotIn("sensitive", str(check(200, {"error": "sensitive"})))

    def test_concurrent_event_charges_one_row_across_connections(self):
        self.db.add_afk_stock_items("sample", ["one", "two", "three"])
        services = [
            AfkDeliveryService(OrderDB(self.db.db_path), self.cfg, products_path=self.catalog)
            for _ in range(4)
        ]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda svc: svc.prepare_delivery(**self.order), services))
        self.assertEqual(sum(bool(r.get("ready_to_send")) for r in results), 1)
        self.assertEqual(sum(bool(r.get("duplicate")) for r in results), 3)
        self.assertEqual(self.db.count_afk_stock("sample")["sample"], 2)
        self.assertEqual(self.db.claim_afk_stock_items("sample", 1, "FP-X")[0]["payload"], "one")
        self.assertEqual(self.db.count_afk_stock("sample")["sample"], 2)

    def test_interrupted_save_rolls_back_stock(self):
        self.db.add_afk_stock_items("sample", ["one"])
        with patch.object(self.db, "create_or_get_afk_delivery", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.svc.prepare_delivery(**self.order)
        self.assertIsNone(self.db.get_afk_delivery_by_ref("FP-X"))
        self.assertEqual(self.db.count_afk_stock("sample")["sample"], 1)
        self.assertTrue(self.svc.prepare_delivery(**self.order)["ready_to_send"])

    def test_retry_concurrency_and_refund_are_terminal_for_new_claims(self):
        record = self.svc.prepare_delivery(**self.order)["delivery"]
        self.db.add_afk_stock_items("sample", ["one", "two"])
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(self.svc.retry_delivery, [record["id"]] * 3))
        self.assertEqual(sum(bool(r.get("ready_to_send")) for r in results), 1)
        self.db.update_afk_delivery(record["id"], status="refunded")
        self.assertFalse(self.svc.retry_delivery(record["id"]).get("ready_to_send"))
        self.assertEqual(self.svc.mark_sent(record["id"])["status"], "refunded")
        self.assertEqual(self.db.count_afk_stock("sample")["sample"], 1)

    async def test_failed_transport_reuses_original_payload(self):
        self.db.add_afk_stock_items("sample", ["original{qty}", "spare"])
        prep = self.svc.prepare_delivery(**self.order)
        bridge = SimpleNamespace(is_connected=True, send_chat_message=AsyncMock(side_effect=TimeoutError))
        result = await deliver_afk_result(
            prep, bridge=bridge, market="funpay", config=self.cfg, afk_service=self.svc,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["delivery"]["status"], "send_failed")
        retry = self.svc.retry_delivery(prep["delivery"]["id"])
        self.assertIn("original{qty}", retry["message_text"])
        self.assertEqual(retry["remaining_stock"], 1)

    async def test_upload_reserves_before_network_and_releases_on_rejection(self):
        self.product["funpay_lot"]["auto_delivery"] = True
        save_afk_products([self.product], self.catalog)
        self.db.add_afk_stock_items("sample", ["one"])
        called = asyncio.Event()
        finish = asyncio.Event()

        async def upload(*args, **kwargs):
            called.set()
            await finish.wait()
            return {"ok": False, "error": "HTTP 428"}

        bridge = SimpleNamespace(is_connected=True, publish_lot_by_alias=upload)
        task = asyncio.create_task(auto_publish_afk_lot(
            alias="sample", afk_service=self.svc, funpay_bridge=bridge,
        ))
        try:
            await asyncio.wait_for(called.wait(), timeout=5)
            self.assertIsNone(self.db.claim_afk_stock_items("sample", 1, "PLK-2"))
        finally:
            finish.set()
            await task
        self.assertEqual(self.db.count_afk_stock("sample")["sample"], 1)

    async def test_ambiguous_upload_retains_reservation(self):
        self.product["funpay_lot"]["auto_delivery"] = True
        save_afk_products([self.product], self.catalog)
        self.db.add_afk_stock_items("sample", ["one"])
        bridge = SimpleNamespace(is_connected=True, publish_lot_by_alias=AsyncMock(side_effect=TimeoutError))
        res = await auto_publish_afk_lot(alias="sample", afk_service=self.svc, funpay_bridge=bridge)
        self.assertFalse(res["ok"])
        self.assertEqual(self.db.count_pending_funpay_uploads("sample"), 1)
        self.assertIsNone(self.db.claim_afk_stock_items("sample", 1, "PLK-2"))

    async def test_failed_funpay_does_not_skip_independent_playerok_publication(self):
        self.db.add_afk_stock_items("sample", ["one"])
        fp = SimpleNamespace(is_connected=True, publish_lot_by_alias=AsyncMock(side_effect=TimeoutError))
        plk = SimpleNamespace(is_connected=True, publish_lot_by_alias=AsyncMock(return_value={"ok": True}))
        res = await auto_publish_afk_lot(
            alias="sample", afk_service=self.svc, funpay_bridge=fp, playerok_bridge=plk,
        )
        self.assertTrue(res["playerok"]["ok"])
        self.assertFalse(res["funpay"]["ok"])

    async def test_stock_changes_are_rechecked_before_hiding_and_republishing(self):
        self.db.add_afk_stock_items("sample", ["one"])
        result = await auto_hide_afk_lot(
            alias="sample", afk_service=self.svc, funpay_bridge=None, only_if_empty=True,
        )
        self.assertTrue(result["skipped"])
        self.assertTrue(load_afk_products(self.catalog)[0]["enabled"])
        self.db.claim_afk_stock_items("sample", 1, "PLK-1")
        bridge = SimpleNamespace(is_connected=True, publish_lot_by_alias=AsyncMock())
        result = await auto_republish_playerok_lot(
            alias="sample", afk_service=self.svc, playerok_bridge=bridge, delay_s=0,
        )
        self.assertTrue(result["skipped"])
        bridge.publish_lot_by_alias.assert_not_awaited()

    def test_stock_import_cannot_repeat_sold_or_exported_rows(self):
        self.assertEqual(self.db.add_afk_stock_items("sample", ["one", "one", "two"]), 2)
        self.db.claim_afk_stock_items("sample", 1, "FP-1")
        second = self.db.list_available_afk_stock_items("sample")[0]["id"]
        self.db.mark_afk_stock_funpay_secrets([second])
        self.assertEqual(self.db.release_afk_stock_items_by_ids([second]), 0)
        self.assertEqual(self.db.release_afk_stock_items("funpay_secrets"), 0)
        self.assertEqual(self.db.add_afk_stock_items("sample", ["one", "two"]), 0)

    def test_owner_reserve_stays_protected_even_with_stale_status(self):
        sample = {"username": "reserved", "auth_token": "fixture"}
        self.db.upsert_twitch_accounts([sample])
        account_id = self.db.list_twitch_accounts()[0]["id"]
        self.db.update_twitch_account(account_id, assigned_product_alias="manual_owner")
        self.assertEqual(self.db.upsert_twitch_accounts([sample])["skipped"], 1)
        self.db.update_twitch_account(account_id, assigned_product_alias="sample")
        self.assertFalse(self.db.delete_twitch_account(account_id))
        self.assertFalse(self.db.promote_twitch_account_to_afk_stock(
            account_id, product_alias="sample", delivery_payload="item",
        )["ok"])
        self.assertEqual(self.db.get_twitch_account(account_id)["assigned_product_alias"], "manual_owner")

    def test_catalog_edits_preserve_other_products_and_changes(self):
        stale = AfkDeliveryService(self.db, self.cfg, products_path=self.catalog)
        self.svc.set_enabled("sample", False)
        ensure_twitch_afk_product("Game", alias="new_game", products_path=self.catalog)
        stale.set_shared_text("sample", "updated")
        current = load_afk_products(self.catalog)
        self.assertEqual([p["alias"] for p in current], ["sample", "new_game"])
        self.assertFalse(current[0]["enabled"])
        self.assertEqual(current[0]["delivery_text"], "updated")

    def test_exact_title_disabled_collision_and_tie(self):
        item = {"alias": "a", "funpay_lot": {"summary_en": "Only this title"}}
        fallback = {"alias": "b", "keywords": ["title"]}
        self.assertIs(match_afk_product_by_lot("ONLY THIS TITLE", [item, fallback]), item)
        self.assertIsNone(match_afk_product_by_lot("Only this title", [item, dict(item, alias="c")]))
        item["enabled"] = False
        self.assertIsNone(match_afk_product_by_lot("Only this title", [item, fallback]))

    def test_marketplace_isolation_and_latest_order(self):
        self.svc.prepare_delivery(**self.order)
        pending, _ = self.db.create_or_get_pending(**dict(
            self.order, external_ref="PLK-1", marketplace="playerok", lot_description="Other title",
        ))
        self.assertIsNone(self.db.find_active_pending_by_chat("42", "funpay"))
        self.assertEqual(self.db.find_active_pending_by_chat("42", "playerok")["id"], pending["id"])
        self.assertIsNone(self.db.find_active_pending_by_buyer("buyer", "playerok", unbound_only=True))
        self.assertIn("Sample item", self.db.get_latest_order_context_for_chat("42", "funpay"))
        self.assertIn("Other title", self.db.get_latest_order_context_for_chat("42", "playerok"))
        self.assertFalse(self.db.has_chat_orders("42", "funpay2"))
        unbound, _ = self.db.create_or_get_pending(**dict(self.order, external_ref="FP-2", chat_id=None))
        self.assertIsNotNone(self.db.bind_pending_chat(unbound["id"], "funpay", "abc"))
        self.assertIsNone(self.db.bind_pending_chat(unbound["id"], "funpay", "xyz"))

    async def test_playerok_pending_publication_is_not_repeated_for_parallel_stock_updates(self):
        self.db.add_afk_stock_items("sample", ["one"])
        publish = AsyncMock(return_value={"ok": True})
        bridge = SimpleNamespace(is_connected=True, publish_lot_by_alias=publish)
        kwargs = dict(alias="sample", afk_service=self.svc, playerok_bridge=bridge, check_stock=True)
        await asyncio.gather(*(auto_publish_afk_lot(**kwargs) for _ in range(4)))
        publish.assert_awaited_once()
        self.db.claim_afk_stock_items("sample", 1, "PLK-out")
        result = await auto_publish_afk_lot(**kwargs, stock_count=9)
        self.assertTrue(result["skipped"])
        publish.assert_awaited_once()

    async def test_marketplace_failure_does_not_block_hiding_other_lots(self):
        fp = SimpleNamespace(is_connected=True, deactivate_lot_by_alias=AsyncMock(side_effect=TimeoutError))
        plk = SimpleNamespace(is_connected=True, deactivate_lot_by_alias=AsyncMock(return_value={"ok": True}))
        result = await auto_hide_afk_lot(
            alias="sample", afk_service=self.svc, funpay_bridge=fp, playerok_bridge=plk
        )
        self.assertFalse(result["funpay_hidden"])
        self.assertTrue(result["playerok_hidden"])
        self.assertIn("TimeoutError", result["error"])

    def test_free_publication_never_falls_back_to_paid(self):
        paid = SimpleNamespace(type=ItemPriority.PREMIUM, price=10)
        charged = SimpleNamespace(type=ItemPriority.DEFAULT, price=1)
        unknown = SimpleNamespace(type=ItemPriority.DEFAULT, price=None)
        free = SimpleNamespace(type=ItemPriority.DEFAULT, price="0.00")
        self.assertIsNone(_pick_priority_status([paid, charged, unknown], "free"))
        self.assertIs(_pick_priority_status([paid, free], "free"), free)
        self.assertIs(_pick_priority_status([paid, free], "premium"), paid)
        self.assertIs(_pick_priority_status([free], "premium"), free)

    async def test_partial_listing_cannot_trigger_duplicate_create(self):
        for cursor, expected_calls in [(None, 1), ("repeat", 2)]:
            page = SimpleNamespace(items=[], has_next_page=True, end_cursor=cursor)
            search = AsyncMock(return_value=page)
            acc = SimpleNamespace(items=SimpleNamespace(search=search))
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(_fetch_active_items(acc, "seller"), 1)
            self.assertEqual(search.await_count, expected_calls)

    async def test_error_alert_and_status_mask_sensitive_details(self):
        send = AsyncMock()
        manager = ErrorAlertManager(send)
        marker = "sample-private-value"
        await manager.report("unit", "test", "password=" + marker, hint="token=" + marker)
        await manager.report("backup", "test", "backup_code_1=" + marker, hint="secret_key=" + marker)
        self.assertNotIn(marker, str(manager.get_active_errors()))
        await manager.resolve("unit", "cookie=" + marker)
        self.assertNotIn(marker, str(send.await_args_list))
        self.assertEqual(send.await_count, 3)

    def test_logging_masks_arguments_urls_and_tracebacks(self):
        marker = "test-value-for-redaction"
        try:
            raise RuntimeError("auth_token=" + marker)
        except RuntimeError as exc:
            record = logging.LogRecord(
                "sample", logging.ERROR, __file__, 1, "socks5://user:%s@localhost:1080",
                (marker,), (type(exc), exc, exc.__traceback__),
            )
        formatted = RedactingFormatter().format(record)
        self.assertNotIn(marker, formatted)
        self.assertIn("localhost:1080", formatted)
        self.assertEqual(mask_proxy_url("socks5://bad:port"), "***")
