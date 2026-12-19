import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from PlayerokAPI import EventType, ItemDealDirection

from auto_reply import (
    DEFAULT_PURCHASE_MUTE_HOURS,
    add_custom_rule,
    delete_custom_rule,
    get_auto_reply_settings,
    maybe_handle_pre_order_reply,
    set_auto_reply_cooldown_min,
    set_auto_reply_enabled,
    set_auto_reply_mode,
)
from config import Config
from db import OrderDB
from funpay_listener import FunPayBridge, is_own_purchase_system_message
from id_parser import (
    classify_pre_order_topic,
    format_pre_order_reply,
    is_online_check_message,
    is_pre_order_blocked,
    should_auto_reply_pre_order,
)
from order_service import OrderService
from playerok_listener import PlayerokBridge
from tg_bot import build_dispatcher


def _make_config(*, auto_online_reply: bool = True) -> Config:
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
        auto_online_reply=auto_online_reply,
    )


class TestAutoReply(unittest.IsolatedAsyncioTestCase):
    def test_topic_classification_and_ack_filtering(self) -> None:
        self.assertEqual(classify_pre_order_topic("Gemini Pro на 3 месяца по 2FA?"), "gemini_3m")
        self.assertEqual(classify_pre_order_topic("Сколько стоит сделать телеграм бота?"), "services")
        self.assertEqual(classify_pre_order_topic("Есть гарантия что не забанят?"), "warranty")
        self.assertEqual(classify_pre_order_topic("Сколько ждать выдачу?"), "timing")
        self.assertEqual(classify_pre_order_topic("Есть 60 UC на PUBG или алмазы MLBB?"), "topup_id")
        self.assertEqual(classify_pre_order_topic("Привет, ты тут?"), "online_general")

        # Pure acknowledgements should be skipped even without order history
        for ack in ("ок", "окей!", "понял", "понятно", "спасибо большое!", "спс", "+rep"):
            self.assertFalse(should_auto_reply_pre_order(ack, has_order_history=False), ack)

        # Greetings / pre-order questions still pass
        for msg in ("Дарова", "Привет!", "ты тута?", "Сколько ждать?"):
            self.assertTrue(should_auto_reply_pre_order(msg, has_order_history=False), msg)

        for topic in ("gemini_3m", "services", "warranty", "timing", "topup_id", "online_general"):
            reply = format_pre_order_reply(topic)
            low = reply.lower()
            self.assertNotIn("shop2topup", low)
            self.assertNotIn("s2t", low)
            self.assertNotIn("cheaptools", low)

    def test_slang_typos_and_mixed_script_matching(self) -> None:
        slang_greetings = (
            "КУ",
            "кууу",
            "Прив",
            "првиет",
            "приеет",
            "дароу",
            "салам",
            "qq",
            "tyt?",
            "пpивет",
            "тyт?",
            "роботаеш?",
            "онлаин?",
            "щяс выдаш?",
        )
        for msg in slang_greetings:
            self.assertTrue(is_online_check_message(msg), msg)
            self.assertTrue(should_auto_reply_pre_order(msg, has_order_history=True), msg)
            self.assertTrue(should_auto_reply_pre_order(msg, has_order_history=False), msg)

        # Typo-tolerant topic detection
        self.assertEqual(classify_pre_order_topic("гемени про через аунтификатор?"), "gemini_3m")
        self.assertEqual(classify_pre_order_topic("телеграм ботт под ключ"), "services")
        self.assertEqual(classify_pre_order_topic("горантия есть?"), "warranty")
        self.assertEqual(classify_pre_order_topic("сколко по времини ждать?"), "timing")
        self.assertEqual(classify_pre_order_topic("пубг олмазы паполнить"), "topup_id")

        # Typo-tolerant stop words and ack-only words
        for blocked in (
            "пароль неработат, вазврат?",
            "скитку сделаешь?",
            "замену можно?",
            "океи",
            "панял",
            "спасиба бальшое!",
            "сяб",
        ):
            self.assertFalse(should_auto_reply_pre_order(blocked, has_order_history=False), blocked)
            self.assertFalse(should_auto_reply_pre_order(blocked, has_order_history=True), blocked)

    async def test_custom_faq_rule_with_typos(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "faq_typo.db")
            cfg = _make_config()
            bridge = SimpleNamespace(send_chat_message=AsyncMock(return_value=True))
            add_custom_rule(db, ["плейстейшн", "стим"], "Подписки и коды выдаём за 2 минуты.")
            res = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="7701",
                msg_text="есть пополнение плейстейшен?",
                now_ts=time.time(),
            )
            self.assertTrue(res["replied"])
            self.assertEqual(res["topic"], "faq")

    async def test_persistent_cooldown_and_seller_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "ar.db"
            db1 = OrderDB(db_path)
            cfg1 = _make_config()
            bridge = SimpleNamespace(send_chat_message=AsyncMock(return_value=True))

            now = time.time()
            res1 = await maybe_handle_pre_order_reply(
                db=db1,
                config=cfg1,
                bridge=bridge,
                marketplace="funpay",
                chat_id="5001",
                msg_text="Привет, Gemini Pro 3 месяца работает?",
                now_ts=now,
            )
            self.assertTrue(res1["replied"])
            self.assertEqual(res1["topic"], "gemini_3m")
            self.assertIn("2FA", res1["reply_text"])

            # Simulate restart with a fresh OrderDB + Config instance
            db2 = OrderDB(db_path)
            cfg2 = _make_config()
            res2 = await maybe_handle_pre_order_reply(
                db=db2,
                config=cfg2,
                bridge=bridge,
                marketplace="funpay",
                chat_id="5001",
                msg_text="ты тут?",
                now_ts=now + 60.0,
            )
            self.assertFalse(res2["replied"])
            self.assertEqual(res2["skipped_reason"], "cooldown")

            # Another chat where seller just replied manually -> paused
            db2.record_chat_seller_reply("funpay:5002", ts=now)
            res3 = await maybe_handle_pre_order_reply(
                db=db2,
                config=cfg2,
                bridge=bridge,
                marketplace="funpay",
                chat_id="5002",
                msg_text="Привет, тут?",
                now_ts=now + 120.0,
            )
            self.assertFalse(res3["replied"])
            self.assertEqual(res3["skipped_reason"], "seller_active")

            # After seller pause expires, auto-reply resumes
            res4 = await maybe_handle_pre_order_reply(
                db=db2,
                config=cfg2,
                bridge=bridge,
                marketplace="funpay",
                chat_id="5002",
                msg_text="Привет, тут?",
                now_ts=now + 25 * 60.0,
            )
            self.assertTrue(res4["replied"])
            self.assertEqual(db2.get_auto_reply_stats()["total_replies"], 2)

    async def test_away_mode_and_custom_faq_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "faq.db")
            cfg = _make_config()
            bridge = SimpleNamespace(send_chat_message=AsyncMock(return_value=True))

            add_custom_rule(db, ["psn", "playstation"], "PSN коды выдаются за 2 минуты.")
            now = time.time()
            r_faq = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="6001",
                msg_text="Есть пополнение PSN?",
                now_ts=now,
            )
            self.assertTrue(r_faq["replied"])
            self.assertEqual(r_faq["topic"], "faq")
            self.assertEqual(r_faq["reply_text"], "PSN коды выдаются за 2 минуты.")

            # Stop-words still block custom FAQ rules
            r_stop = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="6002",
                msg_text="PSN код не работает, возврат",
                now_ts=now,
            )
            self.assertFalse(r_stop["replied"])

            # Away mode overrides general/topic replies
            set_auto_reply_mode(db, "away")
            db.set_setting("auto_reply_away_text", "Отошёл до утра, оформляйте заказ!")
            r_away = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="6003",
                msg_text="Привет, тут?",
                now_ts=now,
            )
            self.assertTrue(r_away["replied"])
            self.assertEqual(r_away["topic"], "away")
            self.assertEqual(r_away["reply_text"], "Отошёл до утра, оформляйте заказ!")

            rules_after = delete_custom_rule(db, 0)
            self.assertEqual(rules_after, [])

    async def test_telegram_autoreply_command_and_callbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tg_ar.db")
            cfg = _make_config()
            service = OrderService(db, cfg, [])
            fp_bridge = FunPayBridge("gk_1234567890123456")
            dp = build_dispatcher(cfg, service, fp_bridge)
            sent_messages: list[str] = []
            edited_messages: list[str] = []

            async def fake_bot_call(method, **_kwargs):
                if isinstance(method, SendMessage):
                    sent_messages.append(method.text)
                    return Message(
                        message_id=len(sent_messages),
                        date=1700000000,
                        chat=Chat(id=777, type="private"),
                        text=method.text,
                    )
                if isinstance(method, EditMessageText):
                    edited_messages.append(method.text)
                    return True
                if isinstance(method, AnswerCallbackQuery):
                    return True
                return True

            mock_bot = AsyncMock(side_effect=fake_bot_call)
            mock_bot.id = 123
            admin_user = User(id=777, is_bot=False, first_name="Admin")
            chat = Chat(id=777, type="private")

            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=1,
                    message=Message(
                        message_id=101,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text="/autoreply away",
                    ),
                ),
            )
            self.assertEqual(get_auto_reply_settings(db, cfg)["mode"], "away")
            self.assertIn("Отошёл", sent_messages[-1])

            panel_msg = Message(
                message_id=1,
                date=1700000000,
                chat=chat,
                text=sent_messages[-1],
            )
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=2,
                    callback_query=CallbackQuery(
                        id="cb1",
                        from_user=admin_user,
                        chat_instance="ci1",
                        message=panel_msg,
                        data="autoreply:toggle",
                    ),
                ),
            )
            self.assertFalse(cfg.auto_online_reply)
            self.assertIn("Выключен", edited_messages[-1])

            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=3,
                    callback_query=CallbackQuery(
                        id="cb2",
                        from_user=admin_user,
                        chat_instance="ci1",
                        message=panel_msg,
                        data="autoreply:add_rule",
                    ),
                ),
            )
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=4,
                    message=Message(
                        message_id=102,
                        date=1700000001,
                        chat=chat,
                        from_user=admin_user,
                        text="steam, стим :: Выдаём мгновенно!",
                    ),
                ),
            )
            rules = get_auto_reply_settings(db, cfg)["rules"]
            self.assertEqual(len(rules), 1)
            self.assertEqual(rules[0]["keywords"], ["steam", "стим"])

            set_auto_reply_enabled(db, cfg, True)
            set_auto_reply_cooldown_min(db, 45)
            self.assertEqual(get_auto_reply_settings(db, cfg)["cooldown_min"], 45)

    async def test_listener_bot_echo_filter_and_web_api_autoreply(self) -> None:
        fp = FunPayBridge("gk_test")
        fp._account = SimpleNamespace(is_initiated=True, send_message=AsyncMock(return_value=None))
        fp._connected = True
        await fp.send_chat_message("9001", "Привет от бота")
        self.assertTrue(fp._was_sent_by_bot("9001", "Привет от бота"))
        self.assertFalse(fp._was_sent_by_bot("9001", "Ручной ответ продавца"))

        seller_events: list[dict] = []
        plk = PlayerokBridge("tok_1", account_factory=lambda **_: None)
        plk.account_id = "seller-1"
        plk._account = SimpleNamespace(send_message=AsyncMock(return_value=None))
        plk._connected = True
        await plk.send_chat_message("chat-p1", "Автоответ")

        async def _on_seller(p):
            seller_events.append(p)

        # Bot echo ignored
        await plk._handle_event(
            SimpleNamespace(
                type="NEW_MESSAGE",
                message=SimpleNamespace(
                    is_system=False,
                    text="Автоответ",
                    author_id="seller-1",
                    chat_id="chat-p1",
                    user=None,
                ),
            ),
            on_new_order=AsyncMock(),
            on_buyer_message=AsyncMock(),
            on_order_status_changed=None,
            on_seller_message=_on_seller,
        )
        self.assertEqual(seller_events, [])

        # Manual seller message recorded
        await plk._handle_event(
            SimpleNamespace(
                type="NEW_MESSAGE",
                message=SimpleNamespace(
                    is_system=False,
                    text="Да, сейчас сделаю",
                    author_id="seller-1",
                    chat_id="chat-p1",
                    user=None,
                ),
            ),
            on_new_order=AsyncMock(),
            on_buyer_message=AsyncMock(),
            on_order_status_changed=None,
            on_seller_message=_on_seller,
        )
        self.assertEqual(len(seller_events), 1)
        self.assertEqual(seller_events[0]["chat_id"], "chat-p1")

    async def test_purchase_chat_and_seller_message_filters(self) -> None:
        # 1. Seller delivery/thank-you phrases blocked; real buyer inquiries pass
        seller_phrases = (
            "Спасибо за покупку! Сейчас выдам ваш ключ.",
            "Вот ваш заказ: ключ активации ABCD-1234",
            "Пришлите вашу почту для инвайта, пожалуйста",
            "Ожидайте выдачи, скоро выдам",
            "Заказ выполнен, подтвердите получение и оставьте отзыв!",
            "По вашему заказу всё готово, проверьте данные для входа.",
            "Привет! Я уже купил, жду",
            "Я оплатил заказ, жду выдачи",
        )
        for msg in seller_phrases:
            self.assertTrue(is_pre_order_blocked(msg), msg)
            self.assertFalse(should_auto_reply_pre_order(msg, has_order_history=False), msg)

        buyer_phrases = (
            "Привет, ты тут?",
            "На ваш аккаунт или на мой делается Gemini Pro 3 месяца?",
            "Можно сейчас купить подписку? Сколько ждать?",
        )
        for msg in buyer_phrases:
            self.assertFalse(is_pre_order_blocked(msg), msg)
            self.assertTrue(should_auto_reply_pre_order(msg, has_order_history=False), msg)

        # A known Playerok deal stays muted after the ordinary purchase cooldown.
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "purchase_mute.db")
            cfg = _make_config()
            bridge = SimpleNamespace(send_chat_message=AsyncMock(return_value=True))
            db.record_chat_purchase("playerok:chat-buy-1", ts=1_000_000.0)

            res_muted = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="playerok",
                chat_id="chat-buy-1",
                msg_text="Привет, вы тут?",
                now_ts=1_000_000.0 + 3600.0,
            )
            self.assertFalse(res_muted["replied"])
            self.assertEqual(res_muted["skipped_reason"], "purchase_chat")
            self.assertEqual(bridge.send_chat_message.call_count, 0)

            res_after = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="playerok",
                chat_id="chat-buy-1",
                msg_text="Привет, вы тут?",
                now_ts=1_000_000.0 + DEFAULT_PURCHASE_MUTE_HOURS * 3600.0 + 10.0,
            )
            self.assertFalse(res_after["replied"])
            self.assertEqual(res_after["skipped_reason"], "purchase_chat")

        # 3. FunPay system purchase messages
        self.assertTrue(
            is_own_purchase_system_message(
                "Покупатель DemoShop оплатил заказ #ABC123.",
                "DemoShop",
            )
        )
        self.assertTrue(
            is_own_purchase_system_message(
                "The buyer DemoShop has paid for order #ABC123.",
                "DemoShop",
            )
        )
        self.assertFalse(
            is_own_purchase_system_message(
                "Покупатель OtherBuyer оплатил заказ #ABC123.",
                "DemoShop",
            )
        )

        # 4. Playerok ItemDealDirection.IN fires on_purchase_chat
        plk = PlayerokBridge("tok")
        purchase_events: list[dict] = []

        async def _on_purchase(ev: dict) -> None:
            purchase_events.append(ev)

        await plk._handle_event(
            SimpleNamespace(
                type=EventType.NEW_DEAL.value,
                deal=SimpleNamespace(
                    id="deal-in-1",
                    direction=ItemDealDirection.IN,
                    status="PAID",
                    chat_id="chat-seller-77",
                    user=SimpleNamespace(username="SellerX"),
                ),
            ),
            on_new_order=AsyncMock(),
            on_buyer_message=AsyncMock(),
            on_order_status_changed=None,
            on_purchase_chat=_on_purchase,
        )
        self.assertEqual(len(purchase_events), 1)
        self.assertEqual(purchase_events[0]["marketplace"], "playerok")
        self.assertEqual(purchase_events[0]["chat_id"], "chat-seller-77")

    async def test_ai_prompt_sanitization_rotation_and_hybrid_modes(self) -> None:
        from ai_reply import (
            build_ai_system_prompt,
            generate_ai_pre_order_reply,
            sanitize_ai_reply,
        )
        from tg_bot import _AI_DRAFTS

        sys_prompt = build_ai_system_prompt(
            marketplace="funpay",
            custom_prompt="Отвечай на ты, если покупатель пишет на ты.",
            products=[{"alias": "gemini_3m", "enabled": True, "game": "Google Gemini", "name": "Gemini Pro 3м", "required_fields": ["email"]}],
            afk_products=[{"alias": "telegram_bot_custom", "enabled": True, "name": "Telegram-бот на Python под ключ", "target_funpay_net_rub": 590}],
        )
        self.assertIn("НЕ ПИШИ КОД", sys_prompt)
        self.assertIn("Telegram-бот на Python под ключ", sys_prompt)
        self.assertIn("Gemini Pro 3м", sys_prompt)
        self.assertIn("Отвечай на ты", sys_prompt)

        cleaned = sanitize_ai_reply(
            "Вот пример:\n```python\nprint('hi')\n```\nimport os\nМожем сделать бота под ключ без shop2topup."
        )
        self.assertNotIn("print('hi')", cleaned)
        self.assertNotIn("import os", cleaned)
        self.assertNotIn("shop2topup", cleaned.lower())
        self.assertIn("Можем сделать бота под ключ", cleaned)

        # Key rotation: key1 fails, key2 succeeds
        calls: list[str] = []

        def fake_client_factory(key: str):
            calls.append(key)
            if key == "bad-key":
                def _fail(**_kwargs):
                    raise RuntimeError("429 RESOURCE_EXHAUSTED")
                return SimpleNamespace(models=SimpleNamespace(generate_content=_fail))
            def _ok(**_kwargs):
                return SimpleNamespace(
                    text='{"action": "reply", "reply": "Привет! Подскажи, какого бота нужно сделать?", "reason": "уточнение ТЗ"}'
                )
            return SimpleNamespace(models=SimpleNamespace(generate_content=_ok))

        rot = await generate_ai_pre_order_reply(
            api_keys=("bad-key", "good-key"),
            msg_text="Ку",
            client_factory=fake_client_factory,
        )
        self.assertTrue(rot["ok"])
        self.assertEqual(calls, ["bad-key", "good-key"])
        self.assertEqual(rot["action"], "reply")

        # Multi-turn follow-up works without 30m blackout; draft mode does not send directly
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "ai_ar.db")
            cfg = _make_config()
            cfg.ai_api_keys = ("k1", "k2")
            bridge = SimpleNamespace(
                send_chat_message=AsyncMock(return_value=True),
                get_chat_history=AsyncMock(return_value=[{"role": "buyer", "text": "Ку"}]),
            )
            now = time.time()

            async def fake_gen(**kwargs):
                msg = kwargs["msg_text"]
                if "казик" in msg.lower():
                    return {"ok": True, "action": "draft", "reply": "На реальные деньги не делаю, но мини-игры в боте на виртуальную валюту могу.", "reason": "нужно решение по ТЗ"}
                return {"ok": True, "action": "reply", "reply": "Привет! Чем помочь по лотам?", "reason": "приветствие"}

            r1 = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="9100",
                msg_text="Ку",
                now_ts=now,
                ai_generator=fake_gen,
            )
            self.assertTrue(r1["replied"])
            self.assertEqual(r1["topic"], "ai")
            self.assertEqual(bridge.send_chat_message.call_count, 1)

            # 10 seconds later buyer asks follow-up -> NOT blocked by 30m cooldown, returns draft
            r2 = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="9100",
                msg_text="Казик сделать сможешь?",
                now_ts=now + 10.0,
                ai_generator=fake_gen,
            )
            self.assertFalse(r2["replied"])
            self.assertEqual(r2["skipped_reason"], "ai_draft")
            self.assertIn("виртуальную валюту", r2["draft_reply"])
            self.assertEqual(bridge.send_chat_message.call_count, 1)

            # Telegram /autoreply AI toggle & sendaidraft callback
            service = OrderService(db, cfg, [])
            fp_bridge = FunPayBridge("gk_1234567890123456")
            fp_bridge._account = SimpleNamespace(is_initiated=True, send_message=AsyncMock(return_value=None))
            fp_bridge._connected = True
            dp = build_dispatcher(cfg, service, fp_bridge)
            admin_user = User(id=777, is_bot=False, first_name="Admin")
            chat = Chat(id=777, type="private")
            mock_bot = AsyncMock(return_value=True)
            mock_bot.id = 123

            _AI_DRAFTS["testd1"] = {
                "marketplace": "funpay",
                "chat_id": "9100",
                "text": r2["draft_reply"],
            }
            draft_msg = Message(message_id=50, date=1700000000, chat=chat, text="Черновик")
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=10,
                    callback_query=CallbackQuery(
                        id="cb_draft",
                        from_user=admin_user,
                        chat_instance="ci1",
                        message=draft_msg,
                        data="sendaidraft:testd1",
                    ),
                ),
            )
            fp_bridge._account.send_message.assert_awaited_once_with(9100, r2["draft_reply"])
            st = db.get_chat_reply_state("funpay:9100")
            self.assertGreater(st["last_seller_reply_at"], 0.0)

    async def test_night_schedule_window_prompt_and_tg_toggle(self) -> None:
        from datetime import datetime, timedelta, timezone

        from ai_reply import build_ai_system_prompt
        from auto_reply import (
            is_night_window_active,
            set_auto_reply_night_enabled,
            set_auto_reply_night_hours,
        )

        tz5 = timezone(timedelta(hours=5))
        ts_night = datetime(2026, 12, 8, 2, 30, tzinfo=tz5).timestamp()
        ts_day = datetime(2026, 12, 8, 14, 0, tzinfo=tz5).timestamp()
        self.assertTrue(is_night_window_active(ts_night, start_hour=0, end_hour=9, tz_offset_hours=5))
        self.assertFalse(is_night_window_active(ts_day, start_hour=0, end_hour=9, tz_offset_hours=5))
        self.assertTrue(
            is_night_window_active(
                datetime(2026, 12, 8, 23, 15, tzinfo=tz5).timestamp(),
                start_hour=23,
                end_hour=8,
                tz_offset_hours=5,
            )
        )

        night_prompt = build_ai_system_prompt(night_mode=True, night_until_hour=9)
        self.assertIn("отошёл спать", night_prompt)
        self.assertIn("НЕ выдумывай поломки сервисов", night_prompt)
        self.assertIn("до утра выполнить не сможешь", night_prompt)
        self.assertIn("ЗАПРЕЩЕНО ограничиваться только фразой", night_prompt)

        fp_prompt = build_ai_system_prompt(marketplace="funpay")
        self.assertNotIn("Adobe Express Premium 12 месяцев", fp_prompt)
        self.assertNotIn("автовыдача готового аккаунта за 10 сек", fp_prompt)
        self.assertIn("Сверяй готовность со складом", fp_prompt)
        self.assertNotIn("Twitch Drops — Marvel Rivals (Аккаунт с дропами • Автовыдача) (базовый лот", fp_prompt)

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "night.db")
            cfg = _make_config()
            cfg.ai_api_keys = ("k1",)
            set_auto_reply_night_enabled(db, True)
            set_auto_reply_night_hours(db, 0, 9)
            bridge = SimpleNamespace(send_chat_message=AsyncMock(return_value=True))
            seen_night_flags: list[bool] = []

            async def fake_gen(**kwargs):
                seen_night_flags.append(bool(kwargs.get("night_mode")))
                return {"ok": True, "action": "reply", "reply": "Я уже отошёл спать, с утра посмотрю.", "reason": "ночь"}

            r_night = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="9201",
                msg_text="Привет, сможешь сейчас сделать?",
                now_ts=ts_night,
                ai_generator=fake_gen,
            )
            self.assertTrue(r_night["replied"])
            self.assertIn("Ночь", r_night["topic_label"])
            self.assertEqual(seen_night_flags[-1], True)

            r_day = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="9202",
                msg_text="Привет, ты тут?",
                now_ts=ts_day,
                ai_generator=fake_gen,
            )
            self.assertTrue(r_day["replied"])
            self.assertEqual(seen_night_flags[-1], False)

            service = OrderService(db, cfg, [])
            dp = build_dispatcher(cfg, service, FunPayBridge("gk_1234567890123456"))
            mock_bot = AsyncMock(return_value=True)
            mock_bot.id = 123
            admin_user = User(id=777, is_bot=False, first_name="Admin")
            chat = Chat(id=777, type="private")
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=1,
                    message=Message(
                        message_id=11,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text="/autoreply night 1 8",
                    ),
                ),
            )
            st = get_auto_reply_settings(db, cfg)
            self.assertTrue(st["night_enabled"])
            self.assertEqual((st["night_start_hour"], st["night_end_hour"]), (1, 8))

    async def test_skips_other_seller_autoreply_badge_and_system_purchase_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "purchase_guard.db")
            cfg = _make_config()
            cfg.ai_api_keys = ("k1",)
            bridge = SimpleNamespace(
                send_chat_message=AsyncMock(return_value=True),
                get_chat_history=AsyncMock(
                    return_value=[
                        {"role": "system_purchase", "author": "FunPay", "text": "Покупатель DemoShop оплатил заказ #RN39HXJZ"},
                        {"role": "buyer", "author": "anonimus2331", "text": "buyer@example.com"},
                    ]
                ),
            )
            fake_gen = AsyncMock()

            r_badge = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="307779749",
                msg_text="buyer@example.com",
                is_auto_reply_badge=True,
                ai_generator=fake_gen,
            )
            self.assertFalse(r_badge["replied"])
            self.assertEqual(r_badge["skipped_reason"], "other_bot_badge")
            fake_gen.assert_not_awaited()

            r_hist = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="307779749",
                msg_text="buyer@example.com",
                is_auto_reply_badge=False,
                ai_generator=fake_gen,
            )
            self.assertFalse(r_hist["replied"])
            self.assertEqual(r_hist["skipped_reason"], "purchase_chat")
            fake_gen.assert_not_awaited()
            st = db.get_chat_reply_state("funpay:307779749")
            self.assertIsNotNone(st)
            self.assertGreater(st["last_purchase_at"], 0.0)

    async def test_ai_uses_matched_faq_rule_as_hint_instead_of_overriding(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "ai_faq_hint.db")
            cfg = _make_config()
            cfg.ai_api_keys = ("k1",)
            add_custom_rule(db, ["gemini"], "Уточните срок подписки.")
            bridge = SimpleNamespace(send_chat_message=AsyncMock(return_value=True))
            seen_hints: list[str] = []

            async def fake_gen(**kwargs):
                seen_hints.append(str(kwargs.get("faq_hint") or ""))
                return {
                    "ok": True,
                    "action": "reply",
                    "reply": "Привет! На какой срок нужна подписка Gemini?",
                    "reason": "faq_hint",
                }

            res = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="9301",
                msg_text="Привет, что нужно для Gemini?",
                ai_generator=fake_gen,
            )
            self.assertTrue(res["replied"])
            self.assertEqual(res["topic"], "ai")
            self.assertEqual(seen_hints, ["Уточните срок подписки."])

    async def test_recent_seller_activity_suppresses_night_mode(self) -> None:
        from datetime import datetime, timedelta, timezone

        from auto_reply import set_auto_reply_night_enabled, set_auto_reply_night_hours

        tz5 = timezone(timedelta(hours=5))
        ts_night = datetime(2026, 12, 8, 1, 5, tzinfo=tz5).timestamp()
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "night_active_seller.db")
            cfg = _make_config()
            cfg.ai_api_keys = ("k1",)
            set_auto_reply_night_enabled(db, True)
            set_auto_reply_night_hours(db, 0, 9)
            # Seller replied in another chat 5 minutes ago -> still awake!
            db.record_chat_seller_reply("funpay:other_chat", ts=ts_night - 300.0)
            bridge = SimpleNamespace(send_chat_message=AsyncMock(return_value=True))
            seen_night: list[bool] = []

            async def fake_gen(**kwargs):
                seen_night.append(bool(kwargs.get("night_mode")))
                return {"ok": True, "action": "reply", "reply": "Обычно до 1 часа!", "reason": "ok"}

            res = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="new_buyer_chat",
                msg_text="Сколько занимает активация?",
                now_ts=ts_night,
                ai_generator=fake_gen,
            )
            self.assertTrue(res["replied"])
            self.assertEqual(seen_night, [False])

    async def test_ai_skips_active_order_chat_and_history_error(self) -> None:
        from ai_reply import DEFAULT_SYSTEM_RULES

        self.assertIn("НИКОГДА не пиши, что ты уже выполнил работу", DEFAULT_SYSTEM_RULES)
        self.assertTrue(
            is_pre_order_blocked(
                "Заказ выполнен. Пожалуйста, зайдите в раздел «Покупки», выберите его и нажмите Подтвердить выполнение заказа."
            )
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "active_order.db")
            cfg = _make_config()
            cfg.ai_api_keys = ("k1",)
            fake_gen = AsyncMock(
                return_value={"ok": True, "action": "reply", "reply": "Готово!", "reason": "ok"}
            )

            bridge_order = SimpleNamespace(
                send_chat_message=AsyncMock(return_value=True),
                get_chat_history=AsyncMock(
                    return_value=[
                        {"role": "system_order", "author": "FunPay", "text": "Покупатель Sasha оплатил заказ #123"},
                        {"role": "buyer", "author": "Sasha", "text": "Я не вижу меча в профиле"},
                    ]
                ),
            )
            res_order = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge_order,
                marketplace="funpay",
                chat_id="307773405",
                msg_text="Я не вижу меча в профиле",
                ai_generator=fake_gen,
            )
            self.assertFalse(res_order["replied"])
            self.assertEqual(res_order["skipped_reason"], "active_order_chat")
            fake_gen.assert_not_awaited()

            bridge_err = SimpleNamespace(
                send_chat_message=AsyncMock(return_value=True),
                get_chat_history=AsyncMock(side_effect=RuntimeError("network timeout")),
            )
            res_err = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge_err,
                marketplace="funpay",
                chat_id="307779749",
                msg_text="buyer@example.com",
                ai_generator=fake_gen,
            )
            self.assertFalse(res_err["replied"])
            self.assertEqual(res_err["skipped_reason"], "history_error")
            fake_gen.assert_not_awaited()

    async def test_playerok_deal_guard_covers_faq_generation_and_send(self) -> None:
        from ai_reply import generate_ai_pre_order_reply

        order = [{"role": "system_order", "author": "Playerok", "text": "{{ITEM_PAID}}"}]
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "playerok.db")
            cfg = _make_config()
            add_custom_rule(db, ["наличие"], "Есть в наличии")
            gen = AsyncMock(return_value={"ok": True, "action": "reply", "reply": "Да"})
            for chat, pages, generator, expected in (
                ("faq", [order], None, "active_order_chat"),
                ("ai", [order], gen, "active_order_chat"),
                ("timeout", [TimeoutError()], None, "history_error"),
                ("preorder", [[], []], None, None),
                ("paid_before_faq_send", [[], order], None, "active_order_chat"),
                ("faq_recheck_timeout", [[], TimeoutError()], None, "history_error"),
                ("paid_during_generation", [[], order], gen, "active_order_chat"),
            ):
                with self.subTest(chat=chat):
                    db.set_setting("auto_reply_ai_enabled", "1" if generator is not None else "0")
                    bridge = SimpleNamespace(get_chat_history=AsyncMock(side_effect=pages),
                                             send_chat_message=AsyncMock(return_value=True))
                    result = await maybe_handle_pre_order_reply(
                        db=db, config=cfg, bridge=bridge, marketplace="playerok", chat_id=chat,
                        msg_text="наличие", ai_generator=generator,
                    )
                    self.assertEqual(result.get("skipped_reason"), expected)
                    self.assertEqual(result["replied"], expected is None)
                    self.assertEqual(bridge.send_chat_message.await_count, int(expected is None))
                    if chat == "ai":
                        gen.assert_not_awaited()
            gen.assert_awaited_once()
        for role in ("system_purchase", "system_order"):
            result = await generate_ai_pre_order_reply(
                marketplace="playerok", msg_text="наличие", history=iter([{"role": role}]), api_keys=(),
            )
            self.assertEqual(result["action"], "skip")
        result = await generate_ai_pre_order_reply(
            marketplace="playerok", msg_text="наличие", api_keys=(),
        )
        self.assertEqual(result["action"], "skip")

    async def test_funpay_history_preserves_distant_own_purchase(self) -> None:
        fp = FunPayBridge("gk_1234567890123456")
        fp._connected = True
        many_msgs = [
            SimpleNamespace(
                author_id=0,
                author="FunPay",
                text="Покупатель DemoShop оплатил заказ #RN39HXJZ. Perplexity AI PRO.",
            )
        ] + [
            SimpleNamespace(author_id=2823307, author="anonimus2331", text=f"msg {i}")
            for i in range(25)
        ]
        fp._account = SimpleNamespace(
            id=10000001,
            username="DemoShop",
            is_initiated=True,
            get_chat_history=AsyncMock(return_value=many_msgs),
        )
        hist = await fp.get_chat_history("307779749", limit=8)
        self.assertTrue(any(item.get("role") == "system_purchase" for item in hist))

    async def test_long_order_question_with_word_sdelat_is_not_online_check(self) -> None:
        msg = "Можете пожалуйста фон иллюстрации с мечом сделать прозрачную или вы уже не можете работу сделать ?"
        self.assertFalse(is_online_check_message(msg))
        self.assertFalse(should_auto_reply_pre_order(msg, has_order_history=True))

    async def test_night_prompt_allows_24_7_autodelivery_and_model_fallback(self) -> None:
        from ai_reply import build_ai_system_prompt, generate_ai_pre_order_reply

        prompt = build_ai_system_prompt(night_mode=True, night_until_hour=9)
        self.assertIn("АВТОВЫДАЧУ 24/7", prompt)
        self.assertIn("24/7", prompt)

        seen_models: list[str] = []

        def fake_client_factory(key: str):
            def _gen(*, model: str, contents: str, config: object):
                seen_models.append(model)
                if model == "gemini-3.5-flash-lite":
                    raise RuntimeError("504 Deadline Exceeded")
                return SimpleNamespace(
                    text='{"action":"reply","reply":"Автовыдача работает 24/7!","reason":"ok"}'
                )

            return SimpleNamespace(models=SimpleNamespace(generate_content=_gen))

        res = await generate_ai_pre_order_reply(
            api_keys=("k1",),
            model="gemini-3.5-flash-lite",
            marketplace="funpay",
            msg_text="Привет, выдача сейчас работает?",
            client_factory=fake_client_factory,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["model"], "gemini-flash-lite-latest")
        self.assertEqual(seen_models, ["gemini-3.5-flash-lite", "gemini-flash-lite-latest"])

    async def test_ai_objections_order_chat_presence_and_stall_manager(self) -> None:
        from ai_reply import build_ai_system_prompt, generate_ai_stall_reply
        from auto_reply import (
            StallManager,
            evaluate_seller_presence,
            record_admin_presence,
            set_auto_reply_order_ai_enabled,
            set_auto_reply_stall_delay_min,
            set_auto_reply_stall_enabled,
        )

        # Prompt flags include order_chat & stall_mode guidance
        stall_prompt = build_ai_system_prompt(order_chat=True, stall_mode=True)
        self.assertIn("ЧАТ ПО УЖЕ ОФОРМЛЕННОМУ ЗАКАЗУ", stall_prompt)
        self.assertIn("ТЯНУТЬ ВРЕМЯ", stall_prompt)

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "stall_presence.db")
            cfg = _make_config()
            cfg.ai_api_keys = ("k1",)

            # 1. Presence check via Telegram admin activity
            now = 2_000_000.0
            record_admin_presence(db, ts=now - 120.0)
            p_here = evaluate_seller_presence(db, cfg, now_ts=now)
            self.assertTrue(p_here["present"])
            self.assertEqual(p_here["reason"], "recent_activity")

            p_idle = evaluate_seller_presence(db, cfg, now_ts=now + 30 * 60.0)
            self.assertFalse(p_idle["present"])
            self.assertEqual(p_idle["reason"], "idle")

            # 2. Objections / stop-words reach AI instead of being dropped
            bridge = SimpleNamespace(
                send_chat_message=AsyncMock(return_value=True),
                get_chat_history=AsyncMock(return_value=[]),
            )
            seen_stall_flags: list[bool] = []

            async def fake_ai(**kwargs):
                seen_stall_flags.append(bool(kwargs.get("stall_mode")))
                return {
                    "ok": True,
                    "action": "reply",
                    "reply": "По задаче уточните функционал — подберём оптимальный вариант по бюджету.",
                    "reason": "отработка торга",
                }

            res_obj = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="8100",
                msg_text="почему так дорого? скидку сделаешь?",
                now_ts=now + 30 * 60.0,
                ai_generator=fake_ai,
            )
            self.assertTrue(res_obj["replied"])
            self.assertEqual(seen_stall_flags, [True])
            self.assertIn("Удержание", res_obj["topic_label"])

            # 3. Order chat AI works when allow_order_chat=True, while system_purchase stays blocked
            plk_order_bridge = SimpleNamespace(
                send_chat_message=AsyncMock(return_value=True),
                get_chat_history=AsyncMock(
                    return_value=[
                        {"role": "system_order", "author": "Playerok", "text": "{{ITEM_PAID}}"},
                        {"role": "buyer", "author": "User1", "text": "Когда посмотрите ТЗ?"},
                    ]
                ),
            )
            res_order_ai = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=plk_order_bridge,
                marketplace="playerok",
                chat_id="plk-ord-1",
                msg_text="Когда посмотрите ТЗ?",
                now_ts=now + 30 * 60.0,
                ai_generator=fake_ai,
                allow_order_chat=True,
            )
            self.assertTrue(res_order_ai["replied"])
            self.assertEqual(res_order_ai["topic"], "ai_order")

            plk_purchase_bridge = SimpleNamespace(
                send_chat_message=AsyncMock(return_value=True),
                get_chat_history=AsyncMock(
                    return_value=[
                        {"role": "system_purchase", "author": "Playerok", "text": "Вы оплатили заказ"},
                    ]
                ),
            )
            res_purch = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=plk_purchase_bridge,
                marketplace="playerok",
                chat_id="plk-buy-1",
                msg_text="Жду код",
                now_ts=now + 30 * 60.0,
                ai_generator=fake_ai,
                allow_order_chat=True,
            )
            self.assertFalse(res_purch["replied"])
            self.assertEqual(res_purch["skipped_reason"], "purchase_chat")

            # 4. StallManager sends holding message on timeout, and respects cancel/ack
            stall_bridge = SimpleNamespace(
                is_connected=True,
                send_chat_message=AsyncMock(return_value=True),
                get_chat_history=AsyncMock(return_value=[]),
            )
            sent_notices: list[str] = []

            async def _on_sent(txt: str) -> None:
                sent_notices.append(txt)

            async def _fake_stall_gen(**_kwargs):
                return {"ok": True, "reply": "Скоро вернусь и уточню цену, расскажите пока про детали.", "source": "ai"}

            mgr = StallManager()
            scheduled = mgr.schedule(
                db=db,
                config=cfg,
                bridge=stall_bridge,
                marketplace="funpay",
                chat_id="9501",
                msg_text="Сколько стоит сложный бот с БД?",
                wait_seconds=0.05,
                on_sent=_on_sent,
                stall_generator=_fake_stall_gen,
            )
            self.assertTrue(scheduled)
            await asyncio.sleep(0.18)
            stall_bridge.send_chat_message.assert_awaited_once_with(
                "9501", "Скоро вернусь и уточню цену, расскажите пока про детали."
            )
            self.assertEqual(len(sent_notices), 1)

            # Cancelled by ack_here before timer fires
            stall_bridge2 = SimpleNamespace(
                is_connected=True,
                send_chat_message=AsyncMock(return_value=True),
                get_chat_history=AsyncMock(return_value=[]),
            )
            mgr.schedule(
                db=db,
                config=cfg,
                bridge=stall_bridge2,
                marketplace="funpay",
                chat_id="9502",
                msg_text="Торг?",
                wait_seconds=0.1,
                stall_generator=_fake_stall_gen,
            )
            mgr.cancel("funpay:9502", mark_ack=True)
            await asyncio.sleep(0.18)
            stall_bridge2.send_chat_message.assert_not_awaited()
            mgr.cancel_all()

            # Fallback stall reply without API keys
            fb_res = await generate_ai_stall_reply(api_keys=(), msg_text="Долго?", order_chat=True)
            self.assertTrue(fb_res["ok"])
            self.assertEqual(fb_res["source"], "fallback")
            self.assertIn("заказ", fb_res["reply"].lower())

            # 5. Telegram /autoreply stall/order toggles & ackhere callback
            service = OrderService(db, cfg, [])
            dp = build_dispatcher(cfg, service, FunPayBridge("gk_1234567890123456"), stall_manager=mgr)
            admin_user = User(id=777, is_bot=False, first_name="Admin")
            chat = Chat(id=777, type="private")
            mock_bot = AsyncMock(return_value=True)
            mock_bot.id = 123
            panel_msg = Message(message_id=20, date=1700000000, chat=chat, text="Панель")

            for idx, cb_data in enumerate(
                (
                    "autoreply:stall_toggle",
                    "autoreply:stall_delay",
                    "autoreply:order_ai_toggle",
                    "autoreply:im_here",
                    "autoreply:idle_min",
                    "autoreply:presence_check_toggle",
                    "presence:away",
                    "presence:here",
                    "presence:mute",
                    "ackhere:funpay:9503",
                ),
                start=30,
            ):
                await dp.feed_update(
                    mock_bot,
                    Update(
                        update_id=idx,
                        callback_query=CallbackQuery(
                            id=f"cb_{idx}",
                            from_user=admin_user,
                            chat_instance="ci1",
                            message=panel_msg,
                            data=cb_data,
                        ),
                    ),
                )
            st_after = get_auto_reply_settings(db, cfg)
            self.assertFalse(st_after["stall_enabled"])
            self.assertEqual(st_after["stall_delay_min"], 5)
            self.assertFalse(st_after["order_ai_enabled"])
            self.assertEqual(st_after["presence_idle_min"], 60)
            self.assertFalse(st_after["presence_check_enabled"])

            # /here command restores normal mode and updates presence
            set_auto_reply_mode(db, "away")
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=50,
                    message=Message(
                        message_id=50,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text="/here",
                    ),
                ),
            )
            st_here = get_auto_reply_settings(db, cfg)
            self.assertEqual(st_here["mode"], "normal")
            self.assertTrue(st_here["seller_present"])

            # Presence ping ("Ты ещё тут?") lifecycle
            from auto_reply import (
                evaluate_presence_ping,
                mark_presence_ping_sent,
                set_auto_reply_presence_check_enabled,
            )

            ping_db = OrderDB(Path(tmpdir) / "ping_check.db")
            set_auto_reply_presence_check_enabled(ping_db, True)
            base_t = 3_000_000.0
            record_admin_presence(ping_db, ts=base_t, force_persist=True)
            # Still active (10m < 30m)
            self.assertFalse(evaluate_presence_ping(ping_db, cfg, now_ts=base_t + 600.0)["should_ping"])
            # Crossed idle threshold (32m >= 30m) -> should ping once
            p1 = evaluate_presence_ping(ping_db, cfg, now_ts=base_t + 32 * 60.0)
            self.assertTrue(p1["should_ping"])
            self.assertEqual(p1["reason"], "idle_threshold_crossed")
            mark_presence_ping_sent(ping_db, last_ts=p1["last_presence_ts"], sent_at=base_t + 32 * 60.0)
            # Already pinged for same session -> no repeat spam
            p2 = evaluate_presence_ping(ping_db, cfg, now_ts=base_t + 65 * 60.0)
            self.assertFalse(p2["should_ping"])
            self.assertEqual(p2["reason"], "already_pinged")
            # Suppressed during sleep / night / away
            self.assertFalse(
                evaluate_presence_ping(ping_db, cfg, sleep_level="eco", now_ts=base_t + 35 * 60.0)["should_ping"]
            )
            # New activity resets session so next idle period will ping again
            new_act = base_t + 70 * 60.0
            record_admin_presence(ping_db, ts=new_act, force_persist=True)
            p3 = evaluate_presence_ping(ping_db, cfg, now_ts=new_act + 31 * 60.0)
            self.assertTrue(p3["should_ping"])
            # Stale (> 1h offline) doesn't ping unexpectedly on startup
            self.assertFalse(
                evaluate_presence_ping(ping_db, cfg, now_ts=new_act + 5 * 3600.0)["should_ping"]
            )
            set_auto_reply_stall_enabled(db, True)
            set_auto_reply_stall_delay_min(db, 3)
            set_auto_reply_order_ai_enabled(db, True)

    async def test_ai_404_skips_remaining_keys_and_falls_back_to_live_model(self) -> None:
        from ai_reply import generate_ai_pre_order_reply

        calls: list[tuple[str, str]] = []

        def fake_client_factory(key: str):
            def _gen(*, model: str, contents: str, config: object):
                calls.append((model, key))
                if model == "gemini-3.5-flash-lite":
                    raise RuntimeError("404 NOT_FOUND: model no longer available")
                return SimpleNamespace(
                    text='{"action":"reply","reply":"Да, автовыдача 24/7!","reason":"ok"}'
                )

            return SimpleNamespace(models=SimpleNamespace(generate_content=_gen))

        res = await generate_ai_pre_order_reply(
            api_keys=("k1", "k2"),
            model="gemini-3.5-flash-lite",
            marketplace="funpay",
            msg_text="Привет, товар в наличии?",
            client_factory=fake_client_factory,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["model"], "gemini-flash-lite-latest")
        self.assertEqual(
            calls,
            [("gemini-3.5-flash-lite", "k1"), ("gemini-flash-lite-latest", "k1")],
        )

    async def test_ai_duplicate_reply_becomes_skip_and_other_bot_blocked(self) -> None:
        from ai_reply import generate_ai_pre_order_reply
        from auto_reply import (
            maybe_handle_pre_order_reply,
            set_auto_reply_ai_enabled,
            set_auto_reply_enabled,
        )

        def fake_client_factory(key: str):
            def _gen(*, model: str, contents: str, config: object):
                return SimpleNamespace(
                    text='{"action":"reply","reply":"Автовыдача работает 24/7!","reason":"dup"}'
                )

            return SimpleNamespace(models=SimpleNamespace(generate_content=_gen))

        res_dup = await generate_ai_pre_order_reply(
            api_keys=("k1",),
            model="gemini-3.5-flash-lite",
            marketplace="funpay",
            msg_text="а точно работает?",
            history=[{"role": "seller", "text": "Автовыдача   работает 24/7!"}],
            client_factory=fake_client_factory,
        )
        self.assertTrue(res_dup["ok"])
        self.assertEqual(res_dup["action"], "skip")
        self.assertEqual(res_dup["reply"], "")
        self.assertEqual(res_dup["reason"], "duplicate_seller_reply")

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "bot_guard.db")
            cfg = _make_config()
            cfg.ai_api_keys = ("k1",)
            set_auto_reply_enabled(db, cfg, True)
            set_auto_reply_ai_enabled(db, True)
            bridge = SimpleNamespace(
                send_chat_message=AsyncMock(return_value=True),
                get_chat_history=AsyncMock(return_value=[]),
            )
            res_bot = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="55501",
                msg_text="Это автоматическое сообщение, ожидайте ответа оператора.",
                ai_generator=AsyncMock(return_value={"ok": True, "action": "reply", "reply": "Привет", "reason": "ok"}),
            )
            self.assertFalse(res_bot["replied"])
            self.assertEqual(res_bot["skipped_reason"], "other_bot_detected")
            bridge.send_chat_message.assert_not_called()

    async def test_ai_streak_forces_draft_even_in_auto_mode(self) -> None:
        from auto_reply import (
            _AI_STREAK,
            MAX_AI_CONSECUTIVE_REPLIES,
            maybe_handle_pre_order_reply,
            set_auto_reply_ai_enabled,
            set_auto_reply_ai_mode,
            set_auto_reply_enabled,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "streak.db")
            cfg = _make_config()
            cfg.ai_api_keys = ("k1",)
            set_auto_reply_enabled(db, cfg, True)
            set_auto_reply_ai_enabled(db, True)
            set_auto_reply_ai_mode(db, "auto")
            chat_id = "streak_chat_99"
            rate_key = f"funpay:{chat_id}"
            now_ts = 4_000_000.0
            db.record_chat_auto_reply(rate_key, topic="ai", ts=now_ts - 10.0)
            _AI_STREAK[rate_key] = (now_ts - 10.0, MAX_AI_CONSECUTIVE_REPLIES)
            try:
                bridge = SimpleNamespace(
                    send_chat_message=AsyncMock(return_value=True),
                    get_chat_history=AsyncMock(return_value=[{"role": "buyer", "text": "Привет"}]),
                )
                res = await maybe_handle_pre_order_reply(
                    db=db,
                    config=cfg,
                    bridge=bridge,
                    marketplace="funpay",
                    chat_id=chat_id,
                    msg_text="Ну подскажи ещё раз по цене?",
                    now_ts=now_ts,
                    ai_generator=AsyncMock(
                        return_value={"ok": True, "action": "reply", "reply": "Подсказываю!", "reason": "ok"}
                    ),
                )
                self.assertFalse(res["replied"])
                self.assertEqual(res["skipped_reason"], "ai_draft")
                self.assertEqual(res["draft_reply"], "Подсказываю!")
                bridge.send_chat_message.assert_not_called()
            finally:
                _AI_STREAK.pop(rate_key, None)

    def test_store_context_groups_mass_guides_and_includes_order_context(self) -> None:
        from ai_reply import build_ai_system_prompt, build_store_context

        afk = [
            {
                "alias": "guide_ping_boost",
                "enabled": True,
                "name": "Гайд по пингу",
                "funpay_lot": {"nodes": [101, 102], "summary_ru": "Пинг"},
            },
            {
                "alias": "guide_fps_boost_pc",
                "enabled": True,
                "name": "Гайд по FPS",
                "funpay_lot": {"nodes": [201, 202], "summary_ru": "FPS"},
            },
            {
                "alias": "duolingo_super_1m",
                "enabled": True,
                "name": "Duolingo Super 1 месяц",
                "target_funpay_net_rub": 50,
            },
        ]
        ctx_fp = build_store_context(products=[], afk_products=afk, marketplace="funpay")
        self.assertIn("1-рублёвые гайды и паки на FunPay (автовыдача 24/7 сразу после оплаты)", ctx_fp)
        self.assertNotIn("Гайд по пингу", ctx_fp)
        self.assertNotIn("Гайд по FPS", ctx_fp)
        self.assertIn("Duolingo Super 1 месяц", ctx_fp)

        ctx_plk = build_store_context(products=[], afk_products=afk, marketplace="playerok")
        self.assertNotIn("1-рублёвые гайды и паки на FunPay", ctx_plk)

        prompt = build_ai_system_prompt(
            products=[],
            afk_products=afk,
            order_chat=True,
            order_context="Товар: Duolingo Super 1 месяц | Статус: sent | Сумма: 90 ₽",
        )
        self.assertIn("ДАННЫЕ ТЕКУЩЕГО ЗАКАЗА ПОКУПАТЕЛЯ:", prompt)
        self.assertIn("Товар: Duolingo Super 1 месяц | Статус: sent | Сумма: 90 ₽", prompt)


if __name__ == "__main__":
    unittest.main()
