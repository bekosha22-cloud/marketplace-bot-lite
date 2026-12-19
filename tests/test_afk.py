import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aioFunPayAPI.common import exceptions

from afk_service import (
    AfkDeliveryService,
    auto_hide_afk_lot,
    is_account_issue_message,
    maybe_reply_afk_issue,
)
from config import Config, load_afk_products, match_afk_product_by_lot
from db import OrderDB
from funpay_listener import FunPayBridge
from order_service import OrderService


def _make_config(*, dry_run: bool = False, ignore_unknown_lots: bool = False) -> Config:
    return Config(
        s2t_api_key="k.s",
        funpay_golden_key="",
        usdt_rub_rate=85.0,
        dry_run=dry_run,
        telegram_bot_token="",
        telegram_admin_id=None,
        funpay_poll_delay=5.0,
        auto_ask_buyer=True,
        withdraw_batch_rub=1000.0,
        afk_enabled=True,
        ignore_unknown_lots=ignore_unknown_lots,
    )


class TestAfkDelivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db = OrderDB(self.tmp_dir / "afk_test.db")
        self.afk_file = self.tmp_dir / "afk_products.json"
        self.afk_products = [
            {
                "alias": "steam_shared",
                "enabled": True,
                "mode": "shared",
                "name": "Общий аккаунт Steam",
                "keywords": ["общий акк стим", "steam offline"],
                "delivery_text": "Привет, {buyer}! Логин: user Пароль: p{a}ss{123}",
            },
            {
                "alias": "twitch_drops",
                "enabled": True,
                "mode": "stock",
                "name": "Twitch Drops",
                "keywords": ["twitch drops", "твич дропс"],
                "low_stock_threshold": 2,
                "delivery_template": "Заказ {order_ref} (x{qty}):\n{items}",
            },
            {
                "alias": "xbox_disabled",
                "enabled": False,
                "mode": "shared",
                "name": "Xbox Game Pass",
                "keywords": ["xbox pass"],
                "delivery_text": "secret",
            },
            {
                "alias": "custom_ignore",
                "enabled": True,
                "mode": "ignore",
                "name": "Игнорируемый лот",
                "keywords": ["аренда аккаунта"],
            },
        ]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_match_afk_product_longest_disabled_and_tie(self) -> None:
        self.assertIsNone(match_afk_product_by_lot("Xbox Pass 1 month", self.afk_products))
        matched_disabled = match_afk_product_by_lot(
            "Xbox Pass 1 month",
            self.afk_products,
            include_disabled=True,
        )
        self.assertIsNotNone(matched_disabled)
        self.assertEqual(matched_disabled["alias"], "xbox_disabled")

        matched = match_afk_product_by_lot("Продам Твич дропс быстро", self.afk_products)
        self.assertIsNotNone(matched)
        self.assertEqual(matched["alias"], "twitch_drops")

        tied = [
            {"alias": "a", "enabled": True, "keywords": ["steam key"]},
            {"alias": "b", "enabled": True, "keywords": ["steam key"]},
        ]
        self.assertIsNone(match_afk_product_by_lot("steam key global", tied))

    def test_db_atomic_stock_claim_release_and_clear(self) -> None:
        added = self.db.add_afk_stock_items("twitch_drops", ["acc1:pw1", "  ", "acc2:pw2"])
        self.assertEqual(added, 2)
        self.assertEqual(self.db.count_afk_stock("twitch_drops")["twitch_drops"], 2)

        # Insufficient stock must leave all items available
        self.assertIsNone(self.db.claim_afk_stock_items("twitch_drops", 3, "FP-1"))
        self.assertEqual(self.db.count_afk_stock("twitch_drops")["twitch_drops"], 2)

        claimed = self.db.claim_afk_stock_items("twitch_drops", 2, "FP-1")
        self.assertIsNotNone(claimed)
        self.assertEqual([c["payload"] for c in claimed], ["acc1:pw1", "acc2:pw2"])
        self.assertEqual(self.db.count_afk_stock("twitch_drops")["twitch_drops"], 0)

        released = self.db.release_afk_stock_items("FP-1")
        self.assertEqual(released, 2)
        self.assertEqual(self.db.count_afk_stock("twitch_drops")["twitch_drops"], 2)

        deleted = self.db.clear_afk_stock("twitch_drops")
        self.assertEqual(deleted, 2)
        self.assertEqual(self.db.count_afk_stock("twitch_drops")["twitch_drops"], 0)

    def test_afk_service_shared_stock_ignore_dry_run_and_mutations(self) -> None:
        cfg = _make_config(dry_run=False)
        svc = AfkDeliveryService(self.db, cfg, self.afk_products, products_path=self.afk_file)

        # Shared mode preserves literal braces in password
        res_shared = svc.prepare_delivery(
            external_ref="FP-100",
            marketplace="funpay",
            chat_id="c1",
            buyer_username="Ivan",
            lot_description="Общий акк стим Cyber",
            sale_price_rub=99.0,
        )
        self.assertTrue(res_shared["handled"])
        self.assertTrue(res_shared["ready_to_send"])
        self.assertEqual(res_shared["message_text"], "Привет, Ivan! Логин: user Пароль: p{a}ss{123}")

        # Duplicate external_ref is idempotent
        dup = svc.prepare_delivery(
            external_ref="FP-100",
            marketplace="funpay",
            chat_id="c1",
            buyer_username="Ivan",
            lot_description="Общий акк стим Cyber",
            sale_price_rub=99.0,
        )
        self.assertTrue(dup["duplicate"])

        # Ignore mode
        res_ign = svc.prepare_delivery(
            external_ref="FP-101",
            marketplace="funpay",
            chat_id="c2",
            buyer_username="Bob",
            lot_description="Аренда аккаунта на день",
            sale_price_rub=50.0,
        )
        self.assertTrue(res_ign["handled"])
        self.assertTrue(res_ign["ignored"])

        # Stock mode: out of stock -> refill -> retry -> low stock
        res_oos = svc.prepare_delivery(
            external_ref="PLK-200",
            marketplace="playerok",
            chat_id="pc1",
            buyer_username="Olga",
            lot_description="Twitch Drops Rust",
            sale_price_rub=69.0,
            quantity=2,
        )
        self.assertTrue(res_oos["out_of_stock"])
        delivery_id = res_oos["delivery"]["id"]

        added, total = svc.add_stock_from_text("twitch_drops", "drop1\ndrop2\ndrop3\n")
        self.assertEqual((added, total), (3, 3))

        # Dry run does not consume remaining stock
        res_dry = svc.prepare_delivery(
            external_ref="PLK-201",
            marketplace="playerok",
            chat_id="pc2",
            buyer_username="Max",
            lot_description="Twitch Drops Rust",
            sale_price_rub=69.0,
            quantity=1,
            dry_run=True,
        )
        self.assertTrue(res_dry["dry_run"])
        self.assertEqual(self.db.count_afk_stock("twitch_drops")["twitch_drops"], 3)

        retried = svc.retry_delivery(delivery_id, dry_run=False)
        self.assertTrue(retried["ready_to_send"])
        self.assertEqual(retried["remaining_stock"], 1)
        self.assertTrue(retried["low_stock"])
        self.assertIn("drop1\ndrop2", retried["message_text"])

        # Mutations save to file
        svc.set_shared_text("steam_shared", "Новый логин: abc")
        svc.toggle_product("steam_shared")
        reloaded = load_afk_products(self.afk_file)
        self.assertEqual(reloaded[0]["delivery_text"], "Новый логин: abc")
        self.assertFalse(reloaded[0]["enabled"])

    async def test_funpay_raise_all_lots_cooldown_skip_and_force(self) -> None:
        bridge = FunPayBridge("golden")
        cat1 = SimpleNamespace(id=10, name="Steam")
        cat2 = SimpleNamespace(id=20, name="Twitch")
        lots = [
            SimpleNamespace(id=1, subcategory=SimpleNamespace(id=101, category=cat1)),
            SimpleNamespace(id=2, subcategory=SimpleNamespace(id=102, category=cat1)),
            SimpleNamespace(id=3, subcategory=SimpleNamespace(id=201, category=cat2)),
        ]
        fake_acc = SimpleNamespace(
            is_initiated=True,
            get_user=AsyncMock(return_value=SimpleNamespace(get_lots=lambda: lots)),
            raise_lots=AsyncMock(
                side_effect=[
                    True,
                    exceptions.RaiseError(SimpleNamespace(status_code=200), cat2, "Подождите", 1200),
                ]
            ),
        )
        bridge._account = fake_acc
        bridge._connected = True
        bridge.account_id = 777

        res1 = await bridge.raise_all_lots(force=False, sleep_between_s=0.0)
        self.assertEqual([r["status"] for r in res1], ["raised", "cooldown"])
        self.assertEqual(res1[1]["wait_s"], 1200)
        fake_acc.raise_lots.assert_any_await(10, subcategories=[101, 102])
        fake_acc.raise_lots.assert_any_await(20, subcategories=[201])

        # Second non-forced call skips both categories due to cooldown
        res2 = await bridge.raise_all_lots(force=False, sleep_between_s=0.0)
        self.assertEqual([r["status"] for r in res2], ["skipped", "skipped"])
        self.assertEqual(fake_acc.raise_lots.await_count, 2)

        # Forced call raises again
        fake_acc.raise_lots = AsyncMock(return_value=True)
        res3 = await bridge.raise_all_lots(force=True, sleep_between_s=0.0)
        self.assertEqual([r["status"] for r in res3], ["raised", "raised"])

    async def test_account_issue_auto_reply_requests_10s_video_with_cooldown(self) -> None:
        cfg = _make_config(dry_run=False)
        self.assertTrue(is_account_issue_message("акк не работает, неверный пароль"))
        self.assertTrue(is_account_issue_message("пороль не подходит"))
        self.assertTrue(is_account_issue_message("неработает, гвард просит"))
        self.assertTrue(is_account_issue_message("невалид акк, выкидывает кто-то играет"))
        self.assertFalse(is_account_issue_message("спасибо, возврат не нужен, всё ок!"))
        self.assertFalse(is_account_issue_message("замену не надо, зашел"))
        self.assertFalse(is_account_issue_message("привет, ты тут?"))
        self.assertFalse(is_account_issue_message("возврат сделаете случайно 2 раза купил"))
        self.assertFalse(is_account_issue_message("случайно второй заказ оплатил, верните деньги"))

        bridge = SimpleNamespace(
            is_connected=True,
            send_chat_message=AsyncMock(return_value=True),
        )
        ts_map: dict[str, float] = {}

        # No recent AFK delivery -> should NOT reply
        replied_none = await maybe_reply_afk_issue(
            db=self.db,
            config=cfg,
            bridge=bridge,
            marketplace="funpay",
            chat_id="fp-chat-99",
            buyer_name="Buyer99",
            msg_text="акк не рабочий",
            issue_reply_ts=ts_map,
            now_mono=100.0,
        )
        self.assertFalse(replied_none)
        bridge.send_chat_message.assert_not_awaited()

        # With recent AFK delivery (even status='ignored' from FunPay native auto_delivery) -> replies with 10s video instruction
        self.db.create_or_get_afk_delivery(
            external_ref="FP-AFK-99",
            marketplace="funpay",
            chat_id="fp-chat-99",
            buyer_username="Buyer99",
            lot_description="Cyberpunk 2077",
            product_alias="steam_cyberpunk_2077",
            product_name="Cyberpunk 2077",
            mode="shared",
            quantity=1,
            sale_price_rub=0.8,
            status="ignored",
        )
        replied = await maybe_reply_afk_issue(
            db=self.db,
            config=cfg,
            bridge=bridge,
            marketplace="funpay",
            chat_id="fp-chat-99",
            buyer_name="Buyer99",
            msg_text="акк не рабочий, не заходит",
            issue_reply_ts=ts_map,
            now_mono=100.0,
        )
        self.assertTrue(replied)
        bridge.send_chat_message.assert_awaited_once()
        sent_text = bridge.send_chat_message.await_args.args[1]
        self.assertIn("видео от 10 секунд", sent_text)

        # Second complaint within cooldown for SAME delivery -> skipped
        replied_again = await maybe_reply_afk_issue(
            db=self.db,
            config=cfg,
            bridge=bridge,
            marketplace="funpay",
            chat_id="fp-chat-99",
            buyer_name="Buyer99",
            msg_text="поменяли пароль",
            issue_reply_ts=ts_map,
            now_mono=200.0,
        )
        self.assertFalse(replied_again)
        self.assertEqual(bridge.send_chat_message.await_count, 1)

        # Second purchase by the same buyer in the same chat gets a fresh reply once
        self.db.create_or_get_afk_delivery(
            external_ref="FP-AFK-100",
            marketplace="funpay",
            chat_id="fp-chat-99",
            buyer_username="Buyer99",
            lot_description="Elden Ring",
            product_alias="steam_elden_ring",
            product_name="Elden Ring",
            mode="shared",
            quantity=1,
            sale_price_rub=0.8,
            status="sent",
        )
        replied_second_order = await maybe_reply_afk_issue(
            db=self.db,
            config=cfg,
            bridge=bridge,
            marketplace="funpay",
            chat_id="fp-chat-99",
            buyer_name="Buyer99",
            msg_text="тут пороль не подходит",
            issue_reply_ts=ts_map,
            now_mono=250.0,
        )
        self.assertTrue(replied_second_order)
        self.assertEqual(bridge.send_chat_message.await_count, 2)
        self.assertIn("Elden Ring", bridge.send_chat_message.await_args.args[1])

    async def test_deactivate_lot_by_alias_and_auto_hide_afk_lot(self) -> None:
        cfg = _make_config(dry_run=False)
        svc = AfkDeliveryService(self.db, cfg, self.afk_products, products_path=self.afk_file)

        bridge = FunPayBridge("golden")
        lots = [
            SimpleNamespace(id=101, description="Общий акк стим Cyber"),
            SimpleNamespace(id=202, description="Twitch Drops Rust"),
        ]
        saved_payloads: list[dict] = []

        async def fake_method(req_method, api_method, headers, payload, raise_not_200=False):
            if req_method == "get" and api_method == "lots/offerEdit?offer=202":
                html_form = (
                    '<form>'
                    '<input type="hidden" name="offer_id" value="202">'
                    '<input type="checkbox" name="active" checked>'
                    '<input type="text" name="price" value="69">'
                    '</form>'
                )
                return SimpleNamespace(status_code=200, text=html_form)
            if req_method == "post" and api_method == "lots/offerSave":
                saved_payloads.append(dict(payload))
                return SimpleNamespace(status_code=200, text='{"done":true,"error":false}', json=lambda: {"done": True, "error": False})
            return SimpleNamespace(status_code=404, text="", json=lambda: {"error": "not found"})

        bridge._account = SimpleNamespace(
            is_initiated=True,
            get_user=AsyncMock(return_value=SimpleNamespace(get_lots=lambda: lots)),
            method=AsyncMock(side_effect=fake_method),
        )
        bridge._connected = True
        bridge.account_id = 777

        res = await auto_hide_afk_lot(
            alias="twitch_drops",
            afk_service=svc,
            funpay_bridge=bridge,
            marketplace="funpay",
        )
        self.assertTrue(res["disabled_local"])
        self.assertTrue(res["funpay_hidden"])
        self.assertEqual(res["offer_id"], 202)
        self.assertEqual(len(saved_payloads), 1)
        self.assertEqual(saved_payloads[0]["active"], "")
        self.assertFalse(load_afk_products(self.afk_file)[1]["enabled"])

    def test_multi_funpay_config_and_routing(self) -> None:
        from pathlib import Path

        from config import load_config
        from tg_bot import _bridge_for, _market_label

        env_file = Path(self.tmp.name) / ".env"
        env_file.write_text(
            "FUNPAY_GOLDEN_KEY=key1\nFUNPAY_GOLDEN_KEY_2=key2\nFUNPAY_GOLDEN_KEYS=key2,key3\n",
            encoding="utf-8",
        )
        cfg = load_config(env_file)
        self.assertEqual(cfg.funpay_golden_key, "key1")
        self.assertEqual(cfg.get_funpay_golden_keys(), ("key1", "key2", "key3"))

        b1 = FunPayBridge("key1", marketplace_id="funpay", ref_prefix="FP")
        b1.username = "AccOne"
        b2 = FunPayBridge("key2", marketplace_id="funpay2", ref_prefix="FP2")
        b2.username = "AccTwo"
        plk = SimpleNamespace(username="Plk")
        bridges = {"funpay": b1, "funpay2": b2}

        self.assertIs(_bridge_for("funpay", b1, plk, bridges), b1)
        self.assertIs(_bridge_for("funpay2", b1, plk, bridges), b2)
        self.assertIs(_bridge_for("playerok", b1, plk, bridges), plk)
        self.assertEqual(_market_label("funpay2", bridges), "FunPay (AccTwo)")

    async def test_tg_afk_confirm_button_for_shared_playerok_order(self) -> None:
        from aiogram.types import CallbackQuery, Chat, Message, Update, User

        from tg_bot import _format_afk_delivery_notice, build_dispatcher

        cfg = Config(
            s2t_api_key="k.s",
            funpay_golden_key="",
            usdt_rub_rate=87.0,
            dry_run=False,
            telegram_bot_token="123:abc",
            telegram_admin_id=777,
            funpay_poll_delay=5.0,
            auto_ask_buyer=True,
            withdraw_batch_rub=1000.0,
            funpay_enabled=False,
            playerok_enabled=True,
            playerok_token="tok",
            playerok_auto_confirm=True,
            afk_enabled=True,
        )
        rec, _ = self.db.create_or_get_afk_delivery(
            external_ref="PLK-SH-1",
            marketplace="playerok",
            chat_id="chat-sh-1",
            buyer_username="Buyer1",
            lot_description="Duolingo Super 1 месяц",
            product_alias="duolingo_super_1m",
            product_name="Duolingo Super 1 месяц",
            mode="shared",
            quantity=1,
            sale_price_rub=90.0,
            status="sent",
        )
        notice_text, notice_kb = _format_afk_delivery_notice(
            {"delivery": rec},
            delivery_outcome={"ok": True, "buyer_notified": True, "confirmed": False, "delivery": rec},
        )
        self.assertIn("нажмите после выдачи", notice_text)
        self.assertIsNotNone(notice_kb)
        self.assertEqual(notice_kb.inline_keyboard[0][0].callback_data, f"afkconfirm:{rec['id']}")

        plk_bridge = SimpleNamespace(
            is_configured=True,
            is_connected=True,
            username="DemoStore",
            confirm_deal=AsyncMock(return_value=True),
        )
        afk_svc = AfkDeliveryService(self.db, cfg, self.afk_products, products_path=self.afk_file)
        dp = build_dispatcher(cfg, OrderService(self.db, cfg, []), FunPayBridge(""), playerok_bridge=plk_bridge, afk_service=afk_svc)

        class DummyBot:
            id = 1

            async def __call__(self, method, **_kw):
                return True

        cb_msg = Message(
            message_id=10,
            date=1_700_000_000,
            chat=Chat(id=777, type="private"),
            from_user=User(id=1, is_bot=True, first_name="Bot"),
            text=notice_text,
        )
        upd = Update(
            update_id=1,
            callback_query=CallbackQuery(
                id="cb1",
                from_user=User(id=777, is_bot=False, first_name="Admin"),
                chat_instance="ci",
                message=cb_msg,
                data=f"afkconfirm:{rec['id']}",
            ),
        )
        await dp.feed_update(DummyBot(), upd)
        plk_bridge.confirm_deal.assert_awaited_once_with("PLK-SH-1")
        await dp.storage.close()

    def test_afk_delivery_persists_cost_net_and_profit(self) -> None:
        cfg = _make_config(dry_run=False)
        cfg.withdraw_batch_rub = 2000
        products = [
            {
                "alias": "duolingo_super_1m",
                "enabled": True,
                "mode": "shared",
                "name": "Duolingo Super 1 месяц",
                "keywords": ["duolingo super"],
                "delivery_text": "Инвайт {order_ref}",
                "cost_rub": 15.0,
                "playerok_fee_pct": 0.10,
            }
        ]
        svc = AfkDeliveryService(self.db, cfg, products, products_path=self.afk_file)
        prep = svc.prepare_delivery(
            external_ref="PLK-AFK-FIN-1",
            marketplace="playerok",
            chat_id="plk-c1",
            buyer_username="puser",
            lot_description="Duolingo Super 1 месяц",
            sale_price_rub=90.0,
            quantity=1,
        )
        self.assertTrue(prep["handled"])
        rec = prep["delivery"]
        self.assertAlmostEqual(rec["cost_rub"], 15.0, places=2)
        self.assertAlmostEqual(rec["net_payout_rub"], 74.52, places=2)
        self.assertAlmostEqual(rec["profit_rub"], 40.52, places=2)

    async def test_perplexity_code_relay_and_parser(self) -> None:
        from afk_service import (
            is_perplexity_code_trigger,
            maybe_relay_perplexity_code,
            parse_perplexity_code_reply,
            set_perplexity_relay_config,
        )

        self.assertTrue(is_perplexity_code_trigger("!код"))
        self.assertTrue(is_perplexity_code_trigger("Готово, ввёл почту"))
        self.assertFalse(is_perplexity_code_trigger("Код не работает, возврат!"))

        p_num = parse_perplexity_code_reply("Ваш одноразовый код: 482910 @anonimus2331 !per")
        self.assertEqual(p_num["kind"], "code")
        self.assertEqual(p_num["value"], "482910")
        self.assertNotIn("anonimus", p_num["buyer_text"].lower())

        p_link = parse_perplexity_code_reply("Ссылка: https://www.perplexity.ai/api/auth/callback?token=abc")
        self.assertEqual(p_link["kind"], "link")
        self.assertIn("https://www.perplexity.ai/api/auth/callback?token=abc", p_link["buyer_text"])

        set_perplexity_relay_config(
            self.db,
            enabled=True,
            supplier_marketplace="funpay",
            supplier_chat_id="307779749",
            supplier_command="!per",
            product_alias="perplexity_pro_1m",
        )
        self.db.create_or_get_afk_delivery(
            external_ref="PLK-PERP-1",
            marketplace="playerok",
            chat_id="plk-chat-99",
            buyer_username="Kingbv",
            lot_description="Perplexity Pro 1 месяц",
            product_alias="perplexity_pro_1m",
            product_name="Perplexity Pro 1 месяц",
            mode="shared",
            quantity=1,
            sale_price_rub=149.0,
            status="sent",
        )

        hist_calls = {"n": 0}

        async def fake_supplier_history(_cid, limit=12):
            hist_calls["n"] += 1
            base = [
                {"role": "buyer", "text": "buyer@example.com"},
                {"role": "seller", "text": "!per"},
                {"role": "buyer", "text": "111111"},
            ]
            if hist_calls["n"] == 1:
                return base
            if hist_calls["n"] == 2:
                return base + [{"role": "seller", "text": "!per"}]
            return base + [
                {"role": "seller", "text": "!per"},
                {"role": "buyer", "text": "Код для входа: 739204"},
            ]

        buyer_bridge = SimpleNamespace(is_connected=True, send_chat_message=AsyncMock(return_value=True))
        supplier_bridge = SimpleNamespace(
            is_connected=True,
            send_chat_message=AsyncMock(return_value=True),
            get_chat_history=fake_supplier_history,
        )
        res = await maybe_relay_perplexity_code(
            db=self.db,
            buyer_bridge=buyer_bridge,
            supplier_bridge=supplier_bridge,
            marketplace="playerok",
            chat_id="plk-chat-99",
            buyer_name="Kingbv",
            msg_text="!код",
            relay_ts={},
            poll_interval_s=0.01,
            timeout_s=0.5,
        )
        self.assertTrue(res["handled"])
        self.assertTrue(res["relayed"])
        self.assertEqual(res["parsed"]["value"], "739204")
        supplier_bridge.send_chat_message.assert_awaited_once_with("307779749", "!per")
        self.assertEqual(buyer_bridge.send_chat_message.await_count, 2)
        self.assertIn("739204", buyer_bridge.send_chat_message.await_args_list[-1].args[1])

    async def test_shared_delivery_skips_duplicate_when_recent_dialog_or_native_fp_msg(self) -> None:
        from afk_service import deliver_afk_result

        cfg = _make_config()
        products = [
            {
                "alias": "steam_profile_design",
                "enabled": True,
                "mode": "shared",
                "name": "Оформление профиля Steam",
                "keywords": ["оформление профиля steam"],
                "delivery_text": "Шаблон 1-2-3",
                "funpay_lot": {"payment_msg_ru": "Встроенное сообщение FunPay"},
            }
        ]
        svc = AfkDeliveryService(self.db, cfg, products, products_path=self.afk_file)
        prep = svc.prepare_delivery(
            external_ref="FP-NODUP-1",
            marketplace="funpay",
            chat_id="307773405",
            buyer_username="Sasha",
            lot_description="Оформление профиля Steam",
            sale_price_rub=450.0,
            quantity=1,
        )
        bridge = SimpleNamespace(is_connected=True, send_chat_message=AsyncMock(return_value=True))
        out = await deliver_afk_result(prep, bridge=bridge, market="funpay", config=cfg, afk_service=svc)
        self.assertTrue(out["ok"])
        self.assertTrue(out["skipped_duplicate"])
        self.assertFalse(out["buyer_notified"])
        bridge.send_chat_message.assert_not_awaited()

    async def test_twitch_post_purchase_help_vs_hard_complaint(self) -> None:
        from afk_service import handle_afk_issue_message

        cfg = _make_config(dry_run=False)
        self.db.create_or_get_afk_delivery(
            external_ref="FP-RUST-1",
            marketplace="funpay",
            chat_id="fp-rust-1",
            buyer_username="RustBuyer",
            lot_description="Twitch Drops Rust",
            product_alias="twitch_drops_rust",
            product_name="Twitch Drops — Rust",
            mode="stock",
            quantity=1,
            sale_price_rub=3.0,
            status="ignored",
        )
        bridge = SimpleNamespace(is_connected=True, send_chat_message=AsyncMock(return_value=True))
        ts_map: dict[str, float] = {}

        help_res = await handle_afk_issue_message(
            db=self.db,
            config=cfg,
            bridge=bridge,
            marketplace="funpay",
            chat_id="fp-rust-1",
            buyer_name="RustBuyer",
            msg_text="при входе просит код с почты, куда auth-token вводить?",
            issue_reply_ts=ts_map,
            now_mono=100.0,
        )
        self.assertTrue(help_res["replied"])
        self.assertTrue(help_res["is_help"])
        sent_help = bridge.send_chat_message.await_args.args[1]
        self.assertIn("auth-token", sent_help)
        self.assertIn("twitch.facepunch.com", sent_help)
        self.assertIn("нажмите Claim", sent_help)

        # Hard complaint on a Twitch delivery still sends the 10s video request
        hard_res = await handle_afk_issue_message(
            db=self.db,
            config=cfg,
            bridge=bridge,
            marketplace="funpay",
            chat_id="fp-rust-1",
            buyer_name="RustBuyer",
            msg_text="аккаунт забанен, дайте замену",
            issue_reply_ts=ts_map,
            now_mono=105.0,
        )
        self.assertTrue(hard_res["replied"])
        self.assertFalse(hard_res["is_help"])
        self.assertIn("видео от 10", bridge.send_chat_message.await_args.args[1])


if __name__ == "__main__":
    unittest.main()
