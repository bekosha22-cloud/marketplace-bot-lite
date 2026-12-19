import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aioFunPayAPI.common.enums import OrderStatuses
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from PlayerokAPI import ItemDealStatus

from config import Config
from confirm_reminder import (
    FIRST_REMINDER_TEMPLATES,
    MAX_SENDS_PER_CYCLE,
    SECOND_REMINDER_TEMPLATES,
    get_reminder_settings,
    pick_reminder_text,
    run_confirm_reminder_cycle,
)
from db import OrderDB
from funpay_listener import FunPayBridge
from order_service import OrderService
from playerok_listener import PlayerokBridge
from tg_bot import build_dispatcher


def _make_config() -> Config:
    return Config(
        s2t_api_key="k.s",
        funpay_golden_key="gk_1234567890123456",
        usdt_rub_rate=87.0,
        dry_run=True,
        telegram_bot_token="123:tok",
        telegram_admin_id=777,
        funpay_poll_delay=5.0,
        auto_ask_buyer=True,
        withdraw_batch_rub=1000.0,
        playerok_enabled=True,
        funpay_enabled=True,
        playerok_token="plk_tok",
    )


class _FakeBot:
    def __init__(self) -> None:
        self.id = 123
        self.calls: list = []

    async def __call__(self, method, request_timeout=None):
        self.calls.append(method)
        if isinstance(method, SendMessage):
            return Message(
                message_id=900 + len(self.calls),
                date=1_700_000_000,
                chat=Chat(id=777, type="private"),
                text=method.text,
            )
        return True


def _make_text_update(uid: int, text: str, update_id: int = 1) -> Update:
    return Update(
        update_id=update_id,
        message=Message(
            message_id=update_id,
            date=1_700_000_000,
            chat=Chat(id=uid, type="private"),
            from_user=User(id=uid, is_bot=False, first_name="Admin"),
            text=text,
        ),
    )


def _make_cb_update(uid: int, data: str, update_id: int = 2) -> Update:
    msg = Message(
        message_id=50,
        date=1_700_000_000,
        chat=Chat(id=uid, type="private"),
        from_user=User(id=999, is_bot=True, first_name="Bot"),
        text="panel",
    )
    return Update(
        update_id=update_id,
        callback_query=CallbackQuery(
            id=f"cb_{update_id}",
            from_user=User(id=uid, is_bot=False, first_name="Admin"),
            chat_instance="inst",
            message=msg,
            data=data,
        ),
    )


class TestConfirmReminder(unittest.IsolatedAsyncioTestCase):
    def test_templates_are_polite_and_non_spam(self) -> None:
        all_msgs = list(FIRST_REMINDER_TEMPLATES) + list(SECOND_REMINDER_TEMPLATES)
        self.assertGreaterEqual(len(FIRST_REMINDER_TEMPLATES), 3)
        self.assertGreaterEqual(len(SECOND_REMINDER_TEMPLATES), 2)
        for text in all_msgs:
            low = text.lower()
            self.assertNotIn("http", low)
            self.assertNotIn("t.me", low)
            self.assertNotIn("отзыв", low)
            self.assertNotEqual(text, text.upper())
        # Deterministic rotation produces different variants across orders
        choices = {pick_reminder_text(f"PLK-order-{i}", 1) for i in range(25)}
        self.assertGreater(len(choices), 1)

    async def test_timing_gates_live_status_and_max_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "rem_timing.db")
            cfg = _make_config()

            db.create_or_get_pending(
                external_ref="PLK-deal-1",
                marketplace="playerok",
                chat_id="plk-chat-1",
                buyer_username="BuyerOne",
                lot_description="Gemini Pro 3 месяца",
                sale_price_rub=449.0,
                item_name="Gemini Pro",
                state="completed",
            )
            db.create_or_get_afk_delivery(
                external_ref="FP-fp1",
                marketplace="funpay",
                chat_id="fp-chat-1",
                buyer_username="BuyerTwo",
                lot_description="Canva Pro",
                product_alias="canva_pro_1m",
                product_name="Canva Pro 1 месяц",
                mode="stock",
                quantity=1,
                sale_price_rub=90.0,
                status="delivered",
            )
            db.create_or_get_afk_delivery(
                external_ref="PLK-shared-svc",
                marketplace="playerok",
                chat_id="plk-chat-shared",
                buyer_username="BuyerThree",
                lot_description="Discord bot",
                product_alias="discord_bot_custom",
                product_name="Discord-бот",
                mode="shared",
                quantity=1,
                sale_price_rub=606.0,
                status="delivered",
            )
            listed_refs = {r["external_ref"] for r in db.list_delivered_orders_for_reminder()}
            self.assertIn("PLK-deal-1", listed_refs)
            self.assertIn("FP-fp1", listed_refs)
            self.assertNotIn("PLK-shared-svc", listed_refs)

            plk_deal_status = ItemDealStatus.SENT
            fp_order_status = OrderStatuses.CLOSED  # already confirmed on FunPay!

            plk_acc = SimpleNamespace(
                deals=SimpleNamespace(get=AsyncMock(side_effect=lambda _: SimpleNamespace(status=plk_deal_status)))
            )
            plk_bridge = PlayerokBridge("plk_tok", enabled=True)
            plk_bridge._account = plk_acc
            plk_bridge._connected = True
            plk_bridge.send_chat_message = AsyncMock(return_value=True)

            fp_acc = SimpleNamespace(
                id=1,
                is_initiated=True,
                get_order=AsyncMock(side_effect=lambda _: SimpleNamespace(status=fp_order_status)),
            )
            fp_bridge = FunPayBridge("gk_1234567890123456")
            fp_bridge._account = fp_acc
            fp_bridge._connected = True
            fp_bridge.send_chat_message = AsyncMock(return_value=True)

            base_ts = time.time()

            # 1. Too early (+30 min < 3h default) -> nothing sent
            rep_early = await run_confirm_reminder_cycle(
                db, cfg, fp_bridge, plk_bridge, now_ts=base_ts + 1800.0, send_delay_s=0.0
            )
            self.assertEqual(len(rep_early["sent"]), 0)
            self.assertEqual(plk_bridge.send_chat_message.call_count, 0)

            # 2. Dry-run at +4h -> previews PLK-deal-1 without sending, skips FP-fp1 (already CLOSED)
            rep_dry = await run_confirm_reminder_cycle(
                db, cfg, fp_bridge, plk_bridge, dry_run=True, now_ts=base_ts + 4 * 3600.0, send_delay_s=0.0
            )
            self.assertEqual(len(rep_dry["sent"]), 1)
            self.assertEqual(rep_dry["sent"][0]["external_ref"], "PLK-deal-1")
            self.assertEqual(plk_bridge.send_chat_message.call_count, 0)

            # 3. Live at +4h -> sends attempt #1 to PLK-deal-1; resolves FP-fp1 as confirmed
            rep_1 = await run_confirm_reminder_cycle(
                db, cfg, fp_bridge, plk_bridge, now_ts=base_ts + 4 * 3600.0, send_delay_s=0.0
            )
            self.assertEqual(len(rep_1["sent"]), 1)
            self.assertEqual(rep_1["sent"][0]["attempt"], 1)
            self.assertEqual(plk_bridge.send_chat_message.call_count, 1)
            self.assertEqual(fp_bridge.send_chat_message.call_count, 0)
            self.assertEqual(db.get_confirm_reminder("FP-fp1")["status"], "confirmed")

            # 4. At +10h (< 24h) -> skips attempt #2
            rep_mid = await run_confirm_reminder_cycle(
                db, cfg, fp_bridge, plk_bridge, now_ts=base_ts + 10 * 3600.0, send_delay_s=0.0
            )
            self.assertEqual(len(rep_mid["sent"]), 0)

            # 5. At +25h (>= 24h and >= 12h since #1) -> sends attempt #2
            rep_2 = await run_confirm_reminder_cycle(
                db, cfg, fp_bridge, plk_bridge, now_ts=base_ts + 25 * 3600.0, send_delay_s=0.0
            )
            self.assertEqual(len(rep_2["sent"]), 1)
            self.assertEqual(rep_2["sent"][0]["attempt"], 2)
            self.assertEqual(plk_bridge.send_chat_message.call_count, 2)

            # 6. Never sends attempt #3; marks stopped
            rep_3 = await run_confirm_reminder_cycle(
                db, cfg, fp_bridge, plk_bridge, now_ts=base_ts + 45 * 3600.0, send_delay_s=0.0
            )
            self.assertEqual(len(rep_3["sent"]), 0)
            self.assertEqual(db.get_confirm_reminder("PLK-deal-1")["status"], "stopped")

    async def test_anti_spam_guards_and_cycle_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "rem_guards.db")
            cfg = _make_config()

            # Two orders in same chat (12h per-chat cooldown must prevent double ping)
            for idx in (1, 2):
                db.create_or_get_afk_delivery(
                    external_ref=f"PLK-same-{idx}",
                    marketplace="playerok",
                    chat_id="shared-chat",
                    buyer_username="RepeatBuyer",
                    lot_description="Canva",
                    product_alias="canva_pro_1m",
                    product_name="Canva Pro",
                    mode="stock",
                    quantity=1,
                    sale_price_rub=90.0,
                    status="delivered",
                )

            # Order where seller replied manually 20 min ago -> skip
            db.create_or_get_afk_delivery(
                external_ref="PLK-seller-active",
                marketplace="playerok",
                chat_id="active-chat",
                buyer_username="ActiveBuyer",
                lot_description="Canva",
                product_alias="canva_pro_1m",
                product_name="Canva Pro",
                mode="stock",
                quantity=1,
                sale_price_rub=90.0,
                status="delivered",
            )
            now_ts = time.time() + 4 * 3600.0
            db.record_chat_seller_reply("playerok:active-chat", ts=now_ts - 20 * 60.0)

            # Purchase chat -> skip
            db.create_or_get_afk_delivery(
                external_ref="PLK-purchase",
                marketplace="playerok",
                chat_id="buy-chat",
                buyer_username="SellerZ",
                lot_description="Canva",
                product_alias="canva_pro_1m",
                product_name="Canva Pro",
                mode="stock",
                quantity=1,
                sale_price_rub=90.0,
                status="delivered",
            )
            db.record_chat_purchase("playerok:buy-chat", ts=now_ts - 3600.0)

            # 6 extra eligible orders to verify MAX_SENDS_PER_CYCLE=5
            for idx in range(6):
                db.create_or_get_afk_delivery(
                    external_ref=f"PLK-bulk-{idx}",
                    marketplace="playerok",
                    chat_id=f"bulk-chat-{idx}",
                    buyer_username=f"Buyer{idx}",
                    lot_description="Canva",
                    product_alias="canva_pro_1m",
                    product_name="Canva Pro",
                    mode="stock",
                    quantity=1,
                    sale_price_rub=90.0,
                    status="delivered",
                )

            plk_acc = SimpleNamespace(
                deals=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status=ItemDealStatus.SENT)))
            )
            plk_bridge = PlayerokBridge("plk_tok", enabled=True)
            plk_bridge._account = plk_acc
            plk_bridge._connected = True
            plk_bridge.send_chat_message = AsyncMock(return_value=True)

            rep = await run_confirm_reminder_cycle(
                db, cfg, None, plk_bridge, now_ts=now_ts, send_delay_s=0.0
            )
            self.assertEqual(len(rep["sent"]), MAX_SENDS_PER_CYCLE)
            # Only 1 of the two orders in shared-chat should have been sent
            shared_sent = [x for x in rep["sent"] if x["chat_id"] == "shared-chat"]
            self.assertEqual(len(shared_sent), 1)
            reasons = {x["external_ref"]: x["reason"] for x in rep["skipped"]}
            self.assertEqual(reasons["PLK-seller-active"], "seller_active")
            self.assertEqual(reasons["PLK-purchase"], "purchase_chat")

    async def test_tg_remind_command_and_callbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tg_rem.db")
            cfg = _make_config()
            service = OrderService(db, cfg, [])
            fp_bridge = FunPayBridge(cfg.funpay_golden_key)
            plk_bridge = PlayerokBridge(cfg.playerok_token)
            dp = build_dispatcher(cfg, service, fp_bridge, playerok_bridge=plk_bridge)
            bot = _FakeBot()

            await dp.feed_update(bot, _make_text_update(777, "/remind", 1))
            sent = [c for c in bot.calls if isinstance(c, SendMessage)]
            self.assertTrue(sent)
            self.assertIn("Авто-напоминание", sent[-1].text)

            self.assertTrue(get_reminder_settings(db)["enabled"])
            await dp.feed_update(bot, _make_cb_update(777, "rem:toggle", 2))
            self.assertFalse(get_reminder_settings(db)["enabled"])

            await dp.feed_update(bot, _make_cb_update(777, "rem:first:360", 3))
            self.assertEqual(get_reminder_settings(db)["first_min"], 360)

            await dp.feed_update(bot, _make_cb_update(777, "rem:max:1", 4))
            self.assertEqual(get_reminder_settings(db)["max_count"], 1)

    def test_reminder_includes_sent_stock_and_ready_packs_but_excludes_custom_services(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "rem_afk_modes.db")
            db.create_or_get_afk_delivery(
                external_ref="FP-stock-sent",
                marketplace="funpay",
                chat_id="c1",
                buyer_username="B1",
                lot_description="Twitch Drops",
                product_alias="twitch_drops_marvel_rivals",
                product_name="Marvel Rivals",
                mode="stock",
                quantity=1,
                sale_price_rub=2.0,
                status="sent",
            )
            db.create_or_get_afk_delivery(
                external_ref="FP-pack-sent",
                marketplace="funpay",
                chat_id="c2",
                buyer_username="B2",
                lot_description="Пак конфигов Minecraft",
                product_alias="minecraft_ready_pack",
                product_name="Пак Minecraft",
                mode="shared",
                quantity=1,
                sale_price_rub=49.0,
                status="sent",
            )
            db.create_or_get_afk_delivery(
                external_ref="FP-svc-sent",
                marketplace="funpay",
                chat_id="c3",
                buyer_username="B3",
                lot_description="Оформление Steam",
                product_alias="steam_profile_design",
                product_name="Оформление Steam",
                mode="shared",
                quantity=1,
                sale_price_rub=450.0,
                status="sent",
            )
            refs = {r["external_ref"] for r in db.list_delivered_orders_for_reminder()}
            self.assertIn("FP-stock-sent", refs)
            self.assertIn("FP-pack-sent", refs)
            self.assertNotIn("FP-svc-sent", refs)


if __name__ == "__main__":
    unittest.main()
