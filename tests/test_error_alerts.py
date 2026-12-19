"""Unit tests for unified ErrorAlertManager, Twitch health alerts, AI error propagation, and /alerts UI."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from auto_reply import (
    maybe_handle_pre_order_reply,
    set_auto_reply_ai_enabled,
    set_auto_reply_enabled,
)
from config import Config
from db import OrderDB
from error_alerts import ErrorAlertManager
from funpay_listener import FunPayBridge
from order_service import OrderService
from tg_bot import build_dispatcher
from twitch_farmer import TwitchFarmService


def _make_config() -> Config:
    return Config(
        s2t_api_key="s2t_secret",
        funpay_golden_key="gk_1234567890123456",
        usdt_rub_rate=95.0,
        dry_run=True,
        telegram_bot_token="123456:TESTTOKEN",
        telegram_admin_id=777,
        funpay_poll_delay=4.0,
        auto_ask_buyer=True,
        withdraw_batch_rub=1000.0,
        forward_all_chats=True,
        auto_online_reply=True,
        ai_api_keys=("k1",),
    )


class TestErrorAlerts(unittest.IsolatedAsyncioTestCase):
    async def test_alert_manager_throttling_suppressed_count_resolve_and_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "alerts.db")
            sent: list[str] = []
            clock_val = {"now": 1000.0}

            async def _send(text: str) -> None:
                sent.append(text)

            mgr = ErrorAlertManager(
                _send,
                db=db,
                default_cooldown_s=300.0,
                clock=lambda: clock_val["now"],
            )
            self.assertTrue(mgr.is_enabled())

            # First report sends immediately
            ok1 = await mgr.report("k1", "Ошибка сети", "502 Bad Gateway", hint="Проверь прокси")
            self.assertTrue(ok1)
            self.assertEqual(len(sent), 1)
            self.assertIn("Ошибка сети", sent[0])
            self.assertIn("502 Bad Gateway", sent[0])
            self.assertIn("Проверь прокси", sent[0])
            self.assertIn("k1", mgr.get_active_errors())

            # Next 2 calls within cooldown are throttled and counted
            clock_val["now"] = 1100.0
            self.assertFalse(await mgr.report("k1", "Ошибка сети", "502 Bad Gateway"))
            clock_val["now"] = 1200.0
            self.assertFalse(await mgr.report("k1", "Ошибка сети", "502 Bad Gateway"))
            self.assertEqual(len(sent), 1)

            # After cooldown expires, next report mentions suppressed count (2)
            clock_val["now"] = 1305.0
            ok2 = await mgr.report("k1", "Ошибка сети", "502 Bad Gateway")
            self.assertTrue(ok2)
            self.assertEqual(len(sent), 2)
            self.assertIn("2", sent[1])

            # Resolve clears active error and sends recovery message
            res = await mgr.resolve("k1", "✅ <b>Сеть восстановлена</b>")
            self.assertTrue(res)
            self.assertEqual(mgr.get_active_errors(), {})
            self.assertEqual(len(sent), 3)
            self.assertIn("восстановлена", sent[2])

            # Second resolve does nothing
            self.assertFalse(await mgr.resolve("k1", "duplicate"))
            self.assertEqual(len(sent), 3)

            # Disable persists in DB and suppresses alerts
            mgr.set_enabled(False)
            self.assertFalse(mgr.is_enabled())
            self.assertFalse(await mgr.report("k2", "Ignored", "detail", cooldown_s=0.0))
            self.assertEqual(len(sent), 3)

    async def test_twitch_farm_health_aggregation_stale_hb_and_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tw_health.db")
            cfg = _make_config()
            afk_file = Path(tmpdir) / "afk.json"
            afk_file.write_text(json.dumps({"products": []}), encoding="utf-8")

            alerts_sent: list[str] = []
            clock_val = {"now": 5000.0}

            async def _send(text: str) -> None:
                alerts_sent.append(text)

            err_mgr = ErrorAlertManager(
                _send,
                db=db,
                default_cooldown_s=900.0,
                clock=lambda: clock_val["now"],
            )
            farm = TwitchFarmService(db, cfg, products_path=afk_file, error_alerts=err_mgr)
            farm._started_mono = 100.0

            accounts = [
                {"id": i, "username": f"tw_{i}", "status": "farming", "last_error": "407 Proxy Authentication Required"}
                for i in range(1, 6)
            ]
            # 6th account has stale heartbeat > 12 min
            old_hb = (datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc) - timedelta(minutes=20)).isoformat()
            accounts.append(
                {
                    "id": 6,
                    "username": "tw_6",
                    "status": "farming",
                    "last_error": None,
                    "last_heartbeat_at": old_hb,
                }
            )
            planned = [1, 2, 3, 4, 5, 6]
            now_utc = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)

            res1 = await farm.check_health_and_alert(accounts, planned, now_mono=500.0, now_utc=now_utc)
            self.assertFalse(res1["ok"])
            self.assertEqual(res1["affected"], 6)
            self.assertTrue(res1["alert_sent"])
            self.assertEqual(len(alerts_sent), 1)
            self.assertIn("6 из 6", alerts_sent[0])
            self.assertIn("407 Proxy Authentication Required: 5 акк.", alerts_sent[0])
            self.assertIn("нет heartbeat", alerts_sent[0])

            # Repeat check within cooldown -> suppressed
            clock_val["now"] = 5100.0
            res2 = await farm.check_health_and_alert(accounts, planned, now_mono=600.0, now_utc=now_utc)
            self.assertFalse(res2["alert_sent"])
            self.assertEqual(len(alerts_sent), 1)

            # All accounts healthy -> recovery notice
            fresh_hb = (now_utc - timedelta(minutes=1)).isoformat()
            healthy = [
                {"id": i, "username": f"tw_{i}", "status": "farming", "last_error": None, "last_heartbeat_at": fresh_hb}
                for i in range(1, 7)
            ]
            res3 = await farm.check_health_and_alert(healthy, planned, now_mono=650.0, now_utc=now_utc)
            self.assertTrue(res3["ok"])
            self.assertTrue(res3["resolved"])
            self.assertEqual(len(alerts_sent), 2)
            self.assertIn("восстановилась", alerts_sent[1])

    async def test_ai_failed_propagates_error_and_tg_alerts_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "ai_err.db")
            cfg = _make_config()
            set_auto_reply_enabled(db, cfg, True)
            set_auto_reply_ai_enabled(db, True)

            async def _failing_ai(**_kwargs):
                return {"ok": False, "error": "429 RESOURCE_EXHAUSTED"}

            bridge = SimpleNamespace(
                send_chat_message=AsyncMock(return_value=True),
                get_chat_history=AsyncMock(return_value=[]),
            )
            res = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="5001",
                msg_text="сделай скидку пожалуйста",
                ai_generator=_failing_ai,
            )
            self.assertFalse(res["replied"])
            self.assertEqual(res["skipped_reason"], "ai_failed")
            self.assertEqual(res["ai_error"], "429 RESOURCE_EXHAUSTED")

            # Telegram /alerts command & alerts:toggle callback
            sent_texts: list[str] = []
            edited_texts: list[str] = []

            async def fake_bot_call(method, **_kwargs):
                if isinstance(method, SendMessage):
                    sent_texts.append(method.text)
                    return Message(
                        message_id=len(sent_texts),
                        date=1700000000,
                        chat=Chat(id=777, type="private"),
                        text=method.text,
                    )
                if isinstance(method, EditMessageText):
                    edited_texts.append(method.text)
                    return True
                if isinstance(method, AnswerCallbackQuery):
                    return True
                return True

            mock_bot = AsyncMock(side_effect=fake_bot_call)
            mock_bot.id = 123
            err_mgr = ErrorAlertManager(AsyncMock(), db=db)
            await err_mgr.report("test:key", "Тестовый сбой", "детали")

            service = OrderService(db, cfg, [])
            dp = build_dispatcher(cfg, service, FunPayBridge("gk_1234567890123456"), error_alerts=err_mgr)
            admin_user = User(id=777, is_bot=False, first_name="Admin")
            chat = Chat(id=777, type="private")

            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=1,
                    message=Message(
                        message_id=1,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text="/alerts",
                    ),
                ),
            )
            self.assertIn("Тестовый сбой", sent_texts[-1])

            panel_msg = Message(message_id=1, date=1700000000, chat=chat, text=sent_texts[-1])
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=2,
                    callback_query=CallbackQuery(
                        id="cb_alert_toggle",
                        from_user=admin_user,
                        chat_instance="ci1",
                        message=panel_msg,
                        data="alerts:toggle",
                    ),
                ),
            )
            self.assertFalse(err_mgr.is_enabled())
            self.assertIn("Выключены", edited_texts[-1])


if __name__ == "__main__":
    unittest.main()
