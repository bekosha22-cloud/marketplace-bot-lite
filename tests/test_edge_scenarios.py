"""Tests for unusual, adversarial and edge-case scenarios across bot modules."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from aioFunPayAPI.common.enums import OrderStatuses
from PlayerokAPI import ItemDealStatus

from afk_service import (
    AfkDeliveryService,
    auto_hide_afk_lot,
    maybe_send_afk_upsell,
)
from auto_dumping import (
    DEFAULT_COMPETITOR_FILTERS,
    compute_repriced_target,
    matches_competitor_title,
)
from config import Config, load_afk_products, load_products, save_afk_products
from confirm_reminder import (
    MAX_ORDER_AGE_HOURS,
    MAX_SENDS_PER_CYCLE,
    run_confirm_reminder_cycle,
)
from db import OrderDB
from funpay_listener import (
    FunPayBridge,
    _compact_funpay_secret_line,
    extract_funpay_form_fields,
    is_own_purchase_system_message,
)
from id_parser import (
    classify_pre_order_topic,
    has_partial_player_id_only,
    is_online_check_message,
    is_pre_order_blocked,
    parse_g3m_credentials,
    parse_partial_field,
    parse_requirements,
)
from order_service import OrderService
from shop2topup_client import Shop2TopupError
from twitch_gql import TwitchCampaignInfo, TwitchDropItem


def _make_config(*, dry_run: bool = False) -> Config:
    return Config(
        s2t_api_key="key.secret",
        funpay_golden_key="gk_1234567890abcdef",
        usdt_rub_rate=90.0,
        dry_run=dry_run,
        telegram_bot_token="12345:token",
        telegram_admin_id=777,
        funpay_poll_delay=5.0,
        auto_ask_buyer=True,
        withdraw_batch_rub=1000.0,
        playerok_enabled=True,
        funpay_enabled=True,
        playerok_token="plk_token",
    )


class TestUnusualBuyerInputsAndParsers(unittest.TestCase):
    def test_online_check_handles_homoglyphs_and_rejects_stopwords_or_long_chat(self) -> None:
        # Mixed Cyrillic/Latin homoglyphs and stretched letters should be recognized.
        self.assertTrue(is_online_check_message("ты тууут?"))
        self.assertTrue(is_online_check_message("ky, онлайн?"))
        self.assertTrue(is_online_check_message("aу?"))  # Latin 'a' + Cyrillic 'у'

        # Stop-words (error/refund/too long) must NOT trigger generic "I'm online!" reply.
        self.assertFalse(is_online_check_message("тут ошибка с заказом"))
        self.assertFalse(is_online_check_message("тут не работает аккаунт"))
        self.assertFalse(is_online_check_message("привет скидка будет?"))
        self.assertFalse(is_online_check_message("здравствуйте тут очень много разных слов в одном сообщении"))
        # Plain ack is ignored.
        self.assertFalse(is_online_check_message("ок спасибо"))

    def test_pre_order_blocking_and_topic_classification_edge_cases(self) -> None:
        self.assertTrue(is_pre_order_blocked("123456789 (3201)"))
        self.assertTrue(is_pre_order_blocked("x" * 305))
        self.assertTrue(is_pre_order_blocked("где мой возврат?!"))

        self.assertEqual(classify_pre_order_topic("Нужен Gemini Pro на 3 месяца без бана"), "gemini_3m")
        self.assertEqual(classify_pre_order_topic("Сможете настроить плагины Minecraft под заказ?"), "services")
        self.assertEqual(classify_pre_order_topic("За это точно не забанят аккаунт?"), "warranty")

    def test_split_and_reversed_player_id_zone_inputs(self) -> None:
        fields = ["player_id", "zone_id"]
        # Reversed order: server first, ID second.
        self.assertEqual(
            parse_requirements("(3201) 123456789", fields),
            {"player_id": "123456789", "zone_id": "3201"},
        )
        self.assertEqual(
            parse_requirements("EU 987654321", fields),
            {"player_id": "987654321", "zone_id": "Europe"},
        )
        # Split across two messages with alias normalization.
        part1 = parse_partial_field("мой айди 123456789 вот", fields)
        self.assertEqual(part1, {"player_id": "123456789"})
        self.assertTrue(has_partial_player_id_only("мой айди 123456789", fields))

        part2 = parse_partial_field("Америка", fields)
        self.assertEqual(part2, {"zone_id": "America"})
        # A 4-digit number alone is treated as zone_id, not player_id.
        self.assertFalse(has_partial_player_id_only("3201", fields))

    def test_g3m_parser_handles_spaced_secret_duplicate_backup_and_stop_passwords(self) -> None:
        # Authenticator secret split into 4-char blocks with spaces/dashes.
        parsed = parse_g3m_credentials(
            "почта: Buyer.Test+1@gmail.com\n"
            "пароль: S3cure!Pass\n"
            "секрет: abcd efgh ijkl mnop"
        )
        self.assertEqual(parsed["email"], "Buyer.Test+1@gmail.com")
        self.assertEqual(parsed["password"], "S3cure!Pass")
        self.assertEqual(parsed["verification_method"], "authenticator")
        self.assertEqual(parsed["secret_key"], "ABCDEFGHIJKLMNOP")

        # Duplicate identical 8-digit backup code must NOT count as 2 distinct backup codes.
        dup_codes = parse_g3m_credentials("user@gmail.com:Pass1234\n12345678 12345678")
        self.assertEqual(dup_codes["email"], "user@gmail.com")
        self.assertEqual(dup_codes["password"], "Pass1234")
        self.assertNotIn("backup_code_2", dup_codes)
        self.assertNotIn("verification_method", dup_codes)

        # Single non-code stop-word reply when awaiting password must not be accepted as password.
        stop = parse_g3m_credentials("позже", existing={"email": "user@gmail.com"})
        self.assertNotIn("password", stop)
        stop_q = parse_g3m_credentials("зачем?", existing={"email": "user@gmail.com"})
        self.assertNotIn("password", stop_q)


class TestOrderAndAfkEdgeCases(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = OrderDB(self.root / "edge.db")
        self.cfg = _make_config(dry_run=False)
        self.catalog = self.root / "afk.json"
        self.products = [
            {
                "alias": "rust55",
                "name": "Rust 55",
                "enabled": True,
                "mode": "stock",
                "keywords": ["rust 55"],
                "low_stock_threshold": 2,
                "delivery_template": "Заказ {order_ref} ({qty} шт):\n{items}",
                "funpay_lot": {"node_id": 100},
                "playerok_lot": {"title": "Rust 55"},
            },
            {
                "alias": "broken_tpl",
                "name": "Broken Template",
                "enabled": True,
                "mode": "stock",
                "keywords": ["broken template"],
                "delivery_template": "Здесь забыли плейсхолдер товаров!",
            },
            {
                "alias": "twitch_drops_arc_raiders",
                "name": "ARC Raiders",
                "enabled": True,
                "mode": "stock",
                "keywords": ["arc raiders"],
                "funpay_lot": {"node_id": 3890, "auto_delivery": True},
            },
        ]
        save_afk_products(self.products, self.catalog)
        self.afk = AfkDeliveryService(self.db, self.cfg, products_path=self.catalog)

    def test_multi_unit_stock_order_does_not_partially_consume_when_short(self) -> None:
        self.db.add_afk_stock_items("rust55", ["only_one_acc:pass"])
        res = self.afk.prepare_delivery(
            external_ref="PLK-MULTI-1",
            marketplace="playerok",
            chat_id="chat-1",
            buyer_username="buyer1",
            lot_description="Rust 55",
            sale_price_rub=180.0,
            quantity=2,
        )
        self.assertTrue(res["out_of_stock"])
        self.assertEqual(res["remaining_stock"], 1)
        self.assertEqual(self.db.count_afk_stock("rust55")["rust55"], 1)

        # Adding a second account enables retry to atomically claim both.
        self.db.add_afk_stock_items("rust55", ["second_acc:pass"])
        retry = self.afk.retry_delivery(res["delivery"]["id"])
        self.assertTrue(retry["ready_to_send"])
        self.assertIn("only_one_acc:pass", retry["message_text"])
        self.assertIn("second_acc:pass", retry["message_text"])
        self.assertEqual(self.db.count_afk_stock("rust55")["rust55"], 0)

    def test_stock_template_missing_items_placeholder_fails_safely(self) -> None:
        self.db.add_afk_stock_items("broken_tpl", ["acc1"])
        res = self.afk.prepare_delivery(
            external_ref="FP-BROKEN-1",
            marketplace="funpay",
            chat_id="chat-2",
            buyer_username="buyer2",
            lot_description="Broken Template",
            sale_price_rub=90.0,
            quantity=1,
        )
        self.assertTrue(res["out_of_stock"])
        self.assertIn("{items}", res["delivery"]["error_text"])
        # Stock item must remain untouched!
        self.assertEqual(self.db.count_afk_stock("broken_tpl")["broken_tpl"], 1)

    async def test_native_funpay_auto_delivery_upsell_and_cooldown(self) -> None:
        ignored = self.afk.prepare_delivery(
            external_ref="FP-NATIVE-1",
            marketplace="funpay",
            chat_id="chat-upsell",
            buyer_username="buyer3",
            lot_description="ARC Raiders",
            sale_price_rub=50.0,
            quantity=1,
        )
        self.assertTrue(ignored["ignored"])
        bridge = SimpleNamespace(is_connected=True, send_chat_message=AsyncMock(return_value=True))
        sent_ts: dict[str, float] = {}

        first = await maybe_send_afk_upsell(
            afk_res=ignored,
            bridge=bridge,
            market="funpay",
            config=self.cfg,
            db=self.db,
            upsell_sent_ts=sent_ts,
            now_mono=1000.0,
            cooldown_s=3600.0,
            delay_s=0.0,
        )
        self.assertTrue(first["sent"])
        bridge.send_chat_message.assert_awaited_once()

        # Second purchase by same buyer inside cooldown must skip upsell.
        ignored2 = self.afk.prepare_delivery(
            external_ref="FP-NATIVE-2",
            marketplace="funpay",
            chat_id="chat-upsell",
            buyer_username="buyer3",
            lot_description="ARC Raiders",
            sale_price_rub=50.0,
            quantity=1,
        )
        second = await maybe_send_afk_upsell(
            afk_res=ignored2,
            bridge=bridge,
            market="funpay",
            config=self.cfg,
            db=self.db,
            upsell_sent_ts=sent_ts,
            now_mono=2000.0,
            cooldown_s=3600.0,
            delay_s=0.0,
        )
        self.assertFalse(second["sent"])
        self.assertEqual(second["reason"], "cooldown")

        # After cooldown expiry, upsell can be sent again.
        third = await maybe_send_afk_upsell(
            afk_res=ignored2,
            bridge=bridge,
            market="funpay",
            config=self.cfg,
            db=self.db,
            upsell_sent_ts=sent_ts,
            now_mono=5000.0,
            cooldown_s=3600.0,
            delay_s=0.0,
        )
        self.assertTrue(third["sent"])
        self.assertEqual(bridge.send_chat_message.await_count, 2)

    async def test_auto_hide_aborts_if_stock_was_replenished_under_only_if_empty(self) -> None:
        self.db.add_afk_stock_items("rust55", ["restocked:acc"])
        plk = SimpleNamespace(is_connected=True, deactivate_lot_by_alias=AsyncMock())
        fp = SimpleNamespace(is_connected=True, deactivate_lot_by_alias=AsyncMock())
        res = await auto_hide_afk_lot(
            alias="rust55",
            afk_service=self.afk,
            funpay_bridge=fp,
            playerok_bridge=plk,
            only_if_empty=True,
        )
        self.assertTrue(res["skipped"])
        plk.deactivate_lot_by_alias.assert_not_awaited()
        fp.deactivate_lot_by_alias.assert_not_awaited()

    def test_order_service_split_fields_negative_margin_guard_and_duplicate_partial(self) -> None:
        prods = [
            {
                "alias": "mlbb_86",
                "name": "MLBB 86",
                "item_id": 42,
                "required_fields": ["player_id", "zone_id"],
                "keywords": ["mlbb 86"],
            },
            {
                "alias": "gemini_3m",
                "name": "Gemini Pro 3 мес",
                "item_id": 0,
                "provider": "gemini_3m",
                "manual_cost_usd": 2.33,
                "required_fields": ["email", "password"],
                "keywords": ["gemini pro"],
            },
        ]
        s2t = SimpleNamespace(
            get_item_price=MagicMock(return_value={"data": {"unit_price": "2.00"}}),
            validate_player=MagicMock(return_value={"data": {"player_name": "Hero", "region": "EU"}}),
            submit_order=MagicMock(side_effect=Shop2TopupError(402, "INSUFFICIENT_BALANCE", "insufficient balance")),
        )
        svc = OrderService(self.db, self.cfg, products=prods, client_factory=lambda: s2t)
        pending, created = svc.create_incoming_order(
            external_ref="FP-MLBB-1",
            marketplace="funpay",
            chat_id="c10",
            buyer_username="b10",
            lot_description="MLBB 86",
            quantity=1,
            sale_price_rub=100.0,  # 2 USD * 90 = 180 RUB cost -> negative profit!
        )
        self.assertTrue(created)
        p1, ready1 = svc.apply_buyer_text(pending["id"], "id 123456789")
        self.assertFalse(ready1)
        self.assertEqual(p1["state"], "awaiting_id")
        p2, ready2 = svc.apply_buyer_text(pending["id"], "сервер 3201")
        self.assertTrue(ready2)
        self.assertEqual(p2["state"], "ready")

        # Must block negative deal unless force_negative=True.
        blocked = svc.execute_pending_order(pending["id"])
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked["needs_force"])
        s2t.submit_order.assert_not_called()

        # If an active partial order already exists in orders table, execute_pending_order marks pending=error and skips submit.
        self.db.save_intent(
            order_id="S2T-PARTIAL-1",
            external_ref="FP-MLBB-1",
            marketplace="funpay",
            item_id=42,
            item_name="MLBB 86",
            quantity=1,
            requirements={"player_id": "123456789", "zone_id": "3201"},
            unit_cost_usd=1.0,
            usdt_rub_rate=90.0,
            sale_price_rub=250.0,
            net_payout_rub=240.0,
            profit_rub=150.0,
        )
        self.db.update_status("S2T-PARTIAL-1", "partial")
        dup = svc.execute_pending_order(pending["id"], force_negative=True)
        self.assertFalse(dup["ok"])
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["pending"]["state"], "error")
        s2t.submit_order.assert_not_called()

        # G3M verification method switch removes stale backup codes when switching to authenticator.
        g3m_p, _ = svc.create_incoming_order(
            external_ref="PLK-G3M-1",
            marketplace="playerok",
            chat_id="c11",
            buyer_username="b11",
            lot_description="Gemini Pro 3 мес",
            quantity=1,
            sale_price_rub=500.0,
        )
        g1, c1 = svc.apply_buyer_text(g3m_p["id"], "test@gmail.com:MyPass99\n11112222\n33334444")
        self.assertTrue(c1)
        self.assertEqual(g1["requirements"]["verification_method"], "backup_code")
        g2, c2 = svc.apply_buyer_text(g3m_p["id"], "секрет: JBSWY3DPEHPK3PXP")
        self.assertTrue(c2)
        self.assertEqual(g2["requirements"]["verification_method"], "authenticator")
        self.assertNotIn("backup_code_1", g2["requirements"])


class TestDumpingAndFunPayEdgeCases(unittest.IsolatedAsyncioTestCase):
    def test_compute_repriced_target_bounds_and_gradual_drop(self) -> None:
        # Competitor below floor -> stop at floor (90).
        low = compute_repriced_target(
            our_price=110, competitor_price=70, min_price=90, max_price=200, step_rub=1,
        )
        self.assertEqual(low["action"], "lower")
        self.assertEqual(low["target_price"], 90)

        # Already at floor with cheaper competitor -> at_floor.
        at_floor = compute_repriced_target(
            our_price=90, competitor_price=60, min_price=90, max_price=200, step_rub=1,
        )
        self.assertEqual(at_floor["action"], "at_floor")

        # Gradual drop cap: 150 -> competitor 95 with max_drop_rub=10 -> 140.
        grad = compute_repriced_target(
            our_price=150, competitor_price=95, min_price=90, max_price=200, step_rub=1, max_drop_rub=10,
        )
        self.assertEqual(grad["action"], "lower")
        self.assertEqual(grad["target_price"], 140)

        # Raise back bounded by max_price.
        up = compute_repriced_target(
            our_price=95, competitor_price=250, min_price=90, max_price=180, step_rub=1, raise_back=True,
        )
        self.assertEqual(up["action"], "raise")
        self.assertEqual(up["target_price"], 180)

        # Raise disabled -> ok.
        no_up = compute_repriced_target(
            our_price=95, competitor_price=150, min_price=90, max_price=180, step_rub=1, raise_back=False,
        )
        self.assertEqual(no_up["action"], "ok")

        # No competitor -> no_competitor.
        none_res = compute_repriced_target(
            our_price=120, competitor_price=None, min_price=90, max_price=180, step_rub=1,
        )
        self.assertEqual(none_res["action"], "no_competitor")

    def test_competitor_filters_reject_wrong_rounds_and_boost_services(self) -> None:
        rust_flt = DEFAULT_COMPETITOR_FILTERS["twitch_drops_rust"]
        self.assertTrue(
            matches_competitor_title("Rust Twitch Drops 56 Round аккаунт", rust_flt["match"], rust_flt["exclude"])
        )
        self.assertFalse(
            matches_competitor_title("Rust Twitch Drops 55 Round аккаунт", rust_flt["match"], rust_flt["exclude"])
        )
        self.assertFalse(
            matches_competitor_title("Rust Twitch Drops 51 Round аккаунт", rust_flt["match"], rust_flt["exclude"])
        )
        self.assertFalse(
            matches_competitor_title("Rust Twitch Drops 56 способ без аккаунта", rust_flt["match"], rust_flt["exclude"])
        )

        sm2_flt = DEFAULT_COMPETITOR_FILTERS["twitch_drops_warhammer_40_000_space_marine_ii"]
        self.assertTrue(
            matches_competitor_title("Space Marine 2 Astartes II Twitch Drops", sm2_flt["match"], sm2_flt["exclude"])
        )
        self.assertFalse(
            matches_competitor_title("Space Marine 2 предзаказ Astartes II", sm2_flt["match"], sm2_flt["exclude"])
        )

    def test_funpay_form_parsing_and_own_purchase_detection(self) -> None:
        # JSON-wrapped HTML form + unselected select picking preferred option ("Steam").
        payload = json.dumps({
            "html": (
                '<form>'
                '<input type="hidden" name="csrf_token" value="tok123">'
                '<input type="checkbox" name="active" checked>'
                '<input type="checkbox" name="auto_delivery">'
                '<select name="platform">'
                '  <option value="ps5">PlayStation 5</option>'
                '  <option value="steam">Steam PC</option>'
                '</select>'
                '<textarea name="secrets">a:b</textarea>'
                '</form>'
            )
        })
        fields = extract_funpay_form_fields(payload)
        self.assertIsNotNone(fields)
        assert fields is not None
        self.assertEqual(fields["csrf_token"], "tok123")
        self.assertEqual(fields["active"], "on")
        self.assertEqual(fields["auto_delivery"], "")
        self.assertEqual(fields["platform"], "steam")
        self.assertEqual(fields["secrets"], "a:b")
        self.assertIsNone(extract_funpay_form_fields("<div>no form here</div>"))

        # Own purchase detection must match exact username only.
        self.assertTrue(is_own_purchase_system_message("Покупатель DemoShop оплатил заказ #ABC123.", "demoshop"))
        self.assertFalse(is_own_purchase_system_message("Покупатель DemoShop2 оплатил заказ #ABC123.", "demoshop"))

        # Compact secret line trims verbose drops suffix while preserving credentials.
        compact = _compact_funpay_secret_line("Логин: u1 Пароль: p1 | Дропы: " + ("x" * 150), max_len=60)
        self.assertEqual(compact, "Логин: u1 Пароль: p1")

    async def test_funpay_publish_blocked_empty_secrets_and_dedup_lines(self) -> None:
        bridge = FunPayBridge("gk_1234567890abcdef")
        acc = MagicMock()
        acc.get_user = AsyncMock(return_value=SimpleNamespace(get_lots=list))
        bridge._account = acc
        bridge.account_id = 1
        bridge._connected = True

        catalog = [
            {
                "alias": "poe2",
                "target_funpay_net_rub": 9,
                "funpay_lot": {
                    "node_id": 3002,
                    "summary_ru": "PoE 2",
                    "summary_en": "PoE 2",
                    "desc_ru": "Desc RU",
                    "desc_en": "Desc EN",
                    "auto_delivery": True,
                },
            }
        ]

        # Blocked FunPay account stops before attempting POST.
        acc.method = AsyncMock(return_value=SimpleNamespace(status_code=200, text="redirect /account/blocked"))
        blocked = await bridge.publish_lot_by_alias("poe2", catalog, secrets_lines=["a:1"])
        self.assertFalse(blocked["ok"])
        self.assertIn("заблокирован", blocked["error"])

        # Empty secrets returns explicit error without POST.
        form_html = '<form><input name="price" value=""><textarea name="secrets"></textarea></form>'
        acc.method = AsyncMock(return_value=SimpleNamespace(status_code=200, text=form_html))
        empty = await bridge.publish_lot_by_alias("poe2", catalog, secrets_lines=[])
        self.assertFalse(empty["ok"])
        self.assertEqual(acc.method.await_count, 1)

        # Deduplicates existing + incoming lines and appends cleanly.
        form_existing = '<form><input name="price" value="10"><textarea name="secrets">old:1</textarea></form>'
        acc.method = AsyncMock(side_effect=[
            SimpleNamespace(status_code=200, text=form_existing),
            SimpleNamespace(status_code=200, json=lambda: {"done": True}),
        ])
        ok_res = await bridge.publish_lot_by_alias("poe2", catalog, secrets_lines=["old:1", "new:2", "new:2"])
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["secrets_count"], 3 - 1)  # old:1 + new:2
        post_data = acc.method.await_args_list[1].args[3]
        self.assertEqual(post_data["secrets"], "old:1\nnew:2")
        self.assertEqual(post_data["amount"], "2")


class TestConfirmReminderAndTwitchEdgeCases(unittest.IsolatedAsyncioTestCase):
    async def test_reminder_anti_spam_guards_age_seller_active_and_chat_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "rem.db")
            cfg = _make_config(dry_run=True)
            base_now = time.time()
            # 1) Too old (>72h when checked at future_now = base_now + 74h) -> marked stopped.
            db.create_or_get_pending(
                external_ref="PLK-OLD", marketplace="playerok", chat_id="c-old",
                buyer_username="b1", lot_description="L1", quantity=1, sale_price_rub=100,
                product_alias="p1", item_id=1, item_name="I1", required_fields=[],
                state="completed",
            )

            plk_acc = SimpleNamespace(
                deals=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status=ItemDealStatus.SENT))),
            )
            plk_bridge = SimpleNamespace(
                is_connected=True,
                _account=plk_acc,
                send_chat_message=AsyncMock(return_value=True),
            )
            old_res = await run_confirm_reminder_cycle(
                db, cfg, None, plk_bridge,
                dry_run=False, now_ts=base_now + (MAX_ORDER_AGE_HOURS + 2) * 3600, send_delay_s=0.0,
            )
            self.assertEqual([x["external_ref"] for x in old_res["resolved"]], ["PLK-OLD"])
            self.assertEqual(db.get_confirm_reminder("PLK-OLD")["status"], "stopped")

            # 2) Seller replied 20m before check -> muted (seller_active).
            check_now = base_now + 5 * 3600
            db.create_or_get_pending(
                external_ref="PLK-MUTE", marketplace="playerok", chat_id="c-mute",
                buyer_username="b2", lot_description="L2", quantity=1, sale_price_rub=100,
                product_alias="p1", item_id=1, item_name="I1", required_fields=[],
                state="completed",
            )
            db.record_chat_seller_reply("playerok:c-mute", ts=check_now - 20 * 60)

            # 3) Own purchase chat -> muted (purchase_chat).
            db.create_or_get_pending(
                external_ref="PLK-PURCH", marketplace="playerok", chat_id="c-purch",
                buyer_username="b3", lot_description="L3", quantity=1, sale_price_rub=100,
                product_alias="p1", item_id=1, item_name="I1", required_fields=[],
                state="completed",
            )
            db.record_chat_purchase("playerok:c-purch", ts=check_now - 3600)

            # 4 & 5) Two orders in same chat eligible at once -> second hit chat_cooldown_12h.
            for ref in ("PLK-SAME-1", "PLK-SAME-2"):
                db.create_or_get_pending(
                    external_ref=ref, marketplace="playerok", chat_id="c-same",
                    buyer_username="b4", lot_description="L4", quantity=1, sale_price_rub=100,
                    product_alias="p1", item_id=1, item_name="I1", required_fields=[],
                    state="completed",
                )

            res = await run_confirm_reminder_cycle(
                db, cfg, None, plk_bridge, dry_run=False, now_ts=check_now, send_delay_s=0.0,
            )
            self.assertEqual([x["external_ref"] for x in res["sent"]], ["PLK-SAME-1"])
            reasons = {x["external_ref"]: x["reason"] for x in res["skipped"]}
            self.assertEqual(reasons["PLK-MUTE"], "seller_active")
            self.assertEqual(reasons["PLK-PURCH"], "purchase_chat")
            self.assertEqual(reasons["PLK-SAME-2"], "chat_cooldown_12h")

            # Verify cycle cap (MAX_SENDS_PER_CYCLE=5).
            for idx in range(MAX_SENDS_PER_CYCLE + 2):
                ref = f"FP-CAP-{idx}"
                db.create_or_get_pending(
                    external_ref=ref, marketplace="funpay", chat_id=f"c-cap-{idx}",
                    buyer_username=f"bc{idx}", lot_description="L", quantity=1, sale_price_rub=100,
                    product_alias="p1", item_id=1, item_name="I1", required_fields=[],
                    state="completed",
                )

            fp_acc = SimpleNamespace(
                get_order=AsyncMock(return_value=SimpleNamespace(status=OrderStatuses.PAID)),
            )
            fp_bridge = SimpleNamespace(
                is_connected=True,
                _account=fp_acc,
                send_chat_message=AsyncMock(return_value=True),
            )
            cap_res = await run_confirm_reminder_cycle(
                db, cfg, fp_bridge, None, dry_run=False, now_ts=check_now + 60, send_delay_s=0.0,
            )
            self.assertEqual(len(cap_res["sent"]), MAX_SENDS_PER_CYCLE)
            self.assertEqual(sum(1 for s in cap_res["skipped"] if s["reason"] == "cycle_cap"), 2)

    def test_twitch_campaign_is_finished_sub_only_vs_mixed_and_real_catalog_sanity(self) -> None:
        # Pure 0-minute sub-only campaign cannot finish via watch minutes.
        sub_only = TwitchCampaignInfo(
            campaign_id="c1",
            name="Sub Only",
            game_id="1",
            game_name="Game",
            game_slug="game",
            status="ACTIVE",
            starts_at="2026-01-01T00:00:00Z",
            ends_at="2027-01-01T00:00:00Z",
            is_account_connected=False,
            drops=[
                TwitchDropItem(
                    drop_id="d1",
                    name="Duck",
                    required_minutes=0,
                    current_minutes=0,
                    starts_at="2026-01-01T00:00:00Z",
                    ends_at="2027-01-01T00:00:00Z",
                    is_claimed=False,
                    claim_id=None,
                )
            ],
        )
        self.assertFalse(sub_only.is_finished)

        # Mixed campaign finishes once watchable drop is claimed, even if 0-min sub drop stays unclaimed.
        mixed = TwitchCampaignInfo(
            campaign_id="c2",
            name="Mixed",
            game_id="1",
            game_name="Game",
            game_slug="game",
            status="ACTIVE",
            starts_at="2026-01-01T00:00:00Z",
            ends_at="2027-01-01T00:00:00Z",
            is_account_connected=False,
            drops=[
                TwitchDropItem(
                    drop_id="d1",
                    name="Logo",
                    required_minutes=30,
                    current_minutes=30,
                    starts_at="2026-01-01T00:00:00Z",
                    ends_at="2027-01-01T00:00:00Z",
                    is_claimed=True,
                    claim_id="cl1",
                ),
                TwitchDropItem(
                    drop_id="d2",
                    name="Sub Duck",
                    required_minutes=0,
                    current_minutes=0,
                    starts_at="2026-01-01T00:00:00Z",
                    ends_at="2027-01-01T00:00:00Z",
                    is_claimed=False,
                    claim_id=None,
                ),
            ],
        )
        self.assertTrue(mixed.is_finished)

        # Validate production JSON catalogs preserve structural invariants.
        prods = load_products()
        afk_prods = load_afk_products()
        self.assertEqual(len({p["alias"] for p in prods}), len(prods))
        self.assertEqual(len({p["alias"] for p in afk_prods}), len(afk_prods))
        for p in afk_prods:
            if p.get("enabled") is not False and p.get("mode") == "stock":
                self.assertIn("{items}", str(p.get("delivery_template") or "{items}"))
            lot_fp = p.get("funpay_lot") or {}
            if isinstance(lot_fp, dict) and lot_fp:
                self.assertLessEqual(len(str(lot_fp.get("summary_ru") or "")), 120)
                self.assertLessEqual(len(str(lot_fp.get("summary_en") or "")), 120)
            lot_plk = p.get("playerok_lot") or {}
            if p.get("enabled") and isinstance(lot_plk, dict) and lot_plk.get("image_path"):
                self.assertTrue(
                    Path(lot_plk["image_path"]).exists(),
                    f"Missing cover image for {p['alias']}: {lot_plk['image_path']}",
                )

    def test_rust_round_56_filters_and_preassigned_wave_isolation(self) -> None:
        from datetime import datetime, timedelta, timezone

        from twitch_farmer import TwitchFarmService
        from twitch_gql import TwitchCampaignInfo, TwitchDropItem

        rf = DEFAULT_COMPETITOR_FILTERS["twitch_drops_rust"]
        self.assertTrue(matches_competitor_title("Twitch Drops Rust Round 56 | Rustmas 2026 (6/6)", rf["match"], rf["exclude"]))
        self.assertFalse(matches_competitor_title("Twitch Drops Rust 55 Раунд | Twitch Rivals 15/15", rf["match"], rf["exclude"]))
        for required_key in (
            "twitch_drops_genshin_impact",
            "twitch_drops_rainbow_six_siege",
            "cs2_fps_pack",
            "rust_pvp_pack",
            "ai_prompts_pack",
            "valorant_fps_pack",
            "fortnite_fps_pack",
            "gta5_fps_pack",
            "dota2_fps_pack",
        ):
            self.assertIn(required_key, DEFAULT_COMPETITOR_FILTERS)

        now = datetime.now(timezone.utc)
        st, en = (now - timedelta(hours=1)).isoformat(), (now + timedelta(hours=24)).isoformat()
        gi = TwitchCampaignInfo(
            campaign_id="camp_gi",
            name="V7.3 Genshin",
            game_id="1",
            game_name="Genshin Impact",
            game_slug="gi",
            status="ACTIVE",
            starts_at=st,
            ends_at=en,
            is_account_connected=False,
            drops=[TwitchDropItem(drop_id="dg1", name="D", required_minutes=90, current_minutes=0, starts_at=st, ends_at=en, is_claimed=False, claim_id=None)],
        )
        r56 = TwitchCampaignInfo(
            campaign_id="camp_rust56",
            name="Rustmas Round 56",
            game_id="2",
            game_name="Rust",
            game_slug="rust",
            status="ACTIVE",
            starts_at=st,
            ends_at=en,
            is_account_connected=False,
            drops=[TwitchDropItem(drop_id="dr1", name="Snowman AR", required_minutes=360, current_minutes=0, starts_at=st, ends_at=en, is_claimed=False, claim_id=None)],
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "preassign.db")
            afk_file = Path(tmpdir) / "afk.json"
            save_afk_products(
                [
                    {
                        "alias": "twitch_drops_genshin_impact",
                        "enabled": True,
                        "mode": "stock",
                        "name": "GI",
                        "keywords": ["gi"],
                        "twitch_initial_batch": 3,
                        "twitch_wave_size": 1,
                        "twitch_restock_threshold": 1,
                        "twitch_max_total_accounts": 4,
                        "twitch_min_unpinned_reserve": 0,
                    },
                    {
                        "alias": "twitch_drops_rust",
                        "enabled": True,
                        "mode": "stock",
                        "name": "Rust 56",
                        "keywords": ["rust"],
                        "twitch_initial_batch": 2,
                        "twitch_wave_size": 1,
                        "twitch_restock_threshold": 1,
                        "twitch_max_total_accounts": 2,
                        "twitch_min_unpinned_reserve": 10,
                    },
                ],
                afk_file,
            )
            cfg = Config(
                s2t_api_key="",
                funpay_golden_key="",
                usdt_rub_rate=87.0,
                dry_run=True,
                telegram_bot_token="",
                telegram_admin_id=0,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=10000.0,
            )
            db.upsert_twitch_campaign({**gi.to_db_dict(), "farm_enabled": True, "product_alias": "twitch_drops_genshin_impact"})
            db.upsert_twitch_accounts(
                [
                    {"username": "rust_wait_1", "auth_token": "t1", "proxy": "http://127.0.0.1:8080"},
                    {"username": "rust_wait_2", "auth_token": "t2", "proxy": "http://127.0.0.1:8080"},
                ]
            )
            for acc in db.list_twitch_accounts():
                db.update_twitch_account(int(acc["id"]), assigned_product_alias="twitch_drops_rust")

            farm = TwitchFarmService(db, cfg, products_path=afk_file)
            accounts = db.list_twitch_accounts()
            db_camps_before = db.list_twitch_campaigns()
            db_camps_map = {c["campaign_id"]: c for c in db_camps_before}

            # Before Round 56 exists, Genshin wave must NOT steal pre-assigned Rust accounts
            prods_cfg = load_afk_products(afk_file)
            waves_before = farm._allocate_dynamic_campaign_waves(
                accounts, db_camps_before, prods_cfg, {}, require_proxy=True,
            )
            self.assertEqual(waves_before, [])
            self.assertEqual(
                farm._plan_active_account_ids(
                    accounts, db_camps_before, require_proxy=True, max_direct=0, afk_products=prods_cfg,
                ),
                [],
            )
            self.assertEqual(farm._select_candidate_campaigns(accounts[0], [gi], db_camps_map), [])

            # Once Round 56 starts, all pre-assigned Rust accounts allocate despite min_reserve=10
            db.upsert_twitch_campaign({**r56.to_db_dict(), "farm_enabled": True, "product_alias": "twitch_drops_rust"})
            waves_after = farm._allocate_dynamic_campaign_waves(
                db.list_twitch_accounts(),
                db.list_twitch_campaigns(),
                prods_cfg,
                {},
                require_proxy=True,
            )
            self.assertEqual(len(waves_after), 1)
            self.assertEqual(waves_after[0]["alias"], "twitch_drops_rust")
            self.assertEqual(waves_after[0]["added"], 2)
