import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from config import Config, load_config, load_products
from db import OrderDB
from funpay_listener import FunPayBridge, extract_order_buyer_params
from order_service import OrderService
from tg_bot import (
    AdminOnlyMiddleware,
    _handle_recovery_result,
    build_dispatcher,
    create_bot,
    get_manual_budget_usd,
    get_sleep_mode,
    handle_manual_budget_for_order,
    is_background_sleep_level,
    mask_proxy_url,
    recover_processing_orders_once,
    render_order_card,
    run_processing_recovery_loop,
    set_sleep_mode_setting,
)


class TestTelegramBotHelpers(unittest.IsolatedAsyncioTestCase):
    async def test_admin_only_middleware_filters_strangers(self) -> None:
        mw = AdminOnlyMiddleware(admin_id=100500)
        called = []

        async def handler(event, data):
            called.append(event.from_user.id)
            return "ok"

        stranger_msg = SimpleNamespace(from_user=SimpleNamespace(id=999999))
        admin_msg = SimpleNamespace(from_user=SimpleNamespace(id=100500))
        no_user_cb = SimpleNamespace(from_user=None)
        admin_cb = SimpleNamespace(from_user=SimpleNamespace(id=100500))

        self.assertIsNone(await mw(handler, stranger_msg, {}))
        self.assertIsNone(await mw(handler, no_user_cb, {}))
        self.assertEqual(await mw(handler, admin_msg, {}), "ok")
        self.assertEqual(await mw(handler, admin_cb, {}), "ok")
        self.assertEqual(called, [100500, 100500])

    async def test_multi_admin_config_and_middleware(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / ".env"
            env_path.write_text(
                "S2T_API_KEY=k.s\n"
                "TELEGRAM_ADMIN_ID=5279272374,6556613912\n",
                encoding="utf-8",
            )
            cfg = load_config(env_path)
            self.assertEqual(cfg.telegram_admin_id, 5279272374)
            self.assertEqual(cfg.telegram_admin_ids, (5279272374, 6556613912))
            self.assertEqual(cfg.get_telegram_admin_ids(), (5279272374, 6556613912))

        mw = AdminOnlyMiddleware([111, 222])
        called = []

        async def handler(event, data):
            called.append(event.from_user.id)
            return "ok"

        self.assertEqual(await mw(handler, SimpleNamespace(from_user=SimpleNamespace(id=111)), {}), "ok")
        self.assertEqual(await mw(handler, SimpleNamespace(from_user=SimpleNamespace(id=222)), {}), "ok")
        self.assertIsNone(await mw(handler, SimpleNamespace(from_user=SimpleNamespace(id=333)), {}))
        self.assertEqual(called, [111, 222])

    def test_render_order_card_escapes_html_and_builds_buttons(self) -> None:
        products = load_products()

        pending_unknown = {
            "id": 1,
            "external_ref": "FP-1",
            "marketplace": "funpay",
            "buyer_username": "<script>alert(1)</script> & Co",
            "lot_description": "<b>Test</b> & lot",
            "quantity": 1,
            "sale_price_rub": 200.0,
            "state": "awaiting_product",
            "required_fields": [],
            "requirements": {},
        }
        text, kb = render_order_card(pending_unknown, dry_run=True, products=products)
        self.assertNotIn("<script>", text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; Co", text)
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertIn("pick:1:mlbb_ru_weekly", callbacks)
        self.assertIn("cancel:1", callbacks)

        pending_ready = {
            "id": 2,
            "external_ref": "FP-2",
            "marketplace": "funpay",
            "buyer_username": "buyer2",
            "lot_description": "Weekly Diamond Pass",
            "quantity": 1,
            "sale_price_rub": 220.0,
            "product_alias": "mlbb_ru_weekly",
            "item_id": 294,
            "item_name": "Weekly Diamond Pass (RU)",
            "required_fields": ["player_id", "zone_id"],
            "requirements": {"player_id": "123456789", "zone_id": "1234"},
            "player_name": "Player<1>",
            "player_region": "RU",
            "unit_cost_usd": 1.80,
            "net_payout_rub": 194.7,
            "profit_rub": 41.7,
            "roi_pct": 27.2,
            "state": "ready",
        }
        text_r, kb_r = render_order_card(pending_ready, dry_run=False, products=products)
        self.assertIn("Player&lt;1&gt;", text_r)
        callbacks_r = [btn.callback_data for row in kb_r.inline_keyboard for btn in row]
        self.assertIn("exec:2", callbacks_r)
        self.assertIn("editid:2", callbacks_r)
        self.assertIn("cancel:2", callbacks_r)

    def test_mask_proxy_url_and_load_config_proxy(self) -> None:
        self.assertEqual(
            mask_proxy_url("socks5://user:secret@1.2.3.4:1080"),
            "socks5://***@1.2.3.4:1080",
        )
        self.assertEqual(
            mask_proxy_url("http://127.0.0.1:10808"),
            "http://127.0.0.1:10808",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / ".env"
            env_path.write_text(
                "TELEGRAM_BOT_TOKEN=123456:ABC\n"
                "TELEGRAM_ADMIN_ID=777\n"
                "TELEGRAM_PROXY=socks5://u:p@10.0.0.1:1080\n",
                encoding="utf-8",
            )
            cfg = load_config(env_path)
            self.assertEqual(cfg.telegram_proxy, "socks5://u:p@10.0.0.1:1080")

    async def test_create_bot_proxy_session(self) -> None:
        base_kwargs = dict(
            s2t_api_key="",
            funpay_golden_key="",
            usdt_rub_rate=85.0,
            dry_run=True,
            telegram_bot_token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
            telegram_admin_id=777,
            funpay_poll_delay=5.0,
            auto_ask_buyer=True,
            withdraw_batch_rub=1000.0,
        )
        bot_proxy = create_bot(Config(**base_kwargs, telegram_proxy="http://127.0.0.1:10808"))
        try:
            self.assertEqual(bot_proxy.session.proxy, "http://127.0.0.1:10808")
        finally:
            await bot_proxy.session.close()

        bot_direct = create_bot(Config(**base_kwargs, telegram_proxy=""))
        try:
            self.assertIsNone(bot_direct.session.proxy)
        finally:
            await bot_direct.session.close()

    def test_extract_order_buyer_params_and_chat_buttons(self) -> None:
        html_doc = """
        <div class="param-item"><h5>Краткое описание</h5><div>Weekly Pass</div></div>
        <div class="param-item"><h5>Сумма</h5><div><span>220</span></div></div>
        <div class="param-item"><h5>ID игрока</h5><div>123456789</div></div>
        <div class="param-item"><h5>Zone ID</h5><div>1234</div></div>
        """
        self.assertEqual(
            extract_order_buyer_params(html_doc),
            {"ID игрока": "123456789", "Zone ID": "1234"},
        )
        products = load_products()
        pending = {
            "id": 9,
            "external_ref": "FP-9",
            "marketplace": "funpay",
            "chat_id": "998877",
            "buyer_username": "buyer9",
            "lot_description": "Weekly Diamond Pass",
            "quantity": 1,
            "sale_price_rub": 220.0,
            "product_alias": "mlbb_ru_weekly",
            "item_id": 294,
            "item_name": "Weekly Diamond Pass (RU)",
            "required_fields": ["player_id", "zone_id"],
            "requirements": {},
            "buyer_note": "привет, ща скину",
            "state": "awaiting_id",
        }
        text, kb = render_order_card(pending, dry_run=True, products=products)
        self.assertIn("привет, ща скину", text)
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertIn("msgbuyer:9", callbacks)
        self.assertIn("askid:9", callbacks)

    def test_render_order_card_processing_and_terminal_buttons(self) -> None:
        products = load_products()
        base = {
            "id": 12,
            "external_ref": "FP-12",
            "marketplace": "funpay",
            "buyer_username": "b12",
            "lot_description": "Weekly",
            "quantity": 1,
            "sale_price_rub": 220.0,
            "required_fields": ["player_id", "zone_id"],
            "requirements": {"player_id": "123456789", "zone_id": "1234"},
        }
        _, kb_proc = render_order_card({**base, "state": "processing"}, dry_run=False, products=products)
        proc_cbs = [btn.callback_data for row in kb_proc.inline_keyboard for btn in row]
        self.assertEqual(proc_cbs, ["recheck:12"])

        for terminal in ("completed", "cancelled"):
            _, kb_term = render_order_card({**base, "state": terminal}, dry_run=False, products=products)
            self.assertEqual(kb_term.inline_keyboard, [])

    async def test_recover_processing_orders_once_notifies_buyer_and_admin(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tg_rec.db")
            products = load_products()
            cfg = Config(
                s2t_api_key="k.s",
                funpay_golden_key="",
                usdt_rub_rate=85.0,
                dry_run=False,
                telegram_bot_token="123:abc",
                telegram_admin_id=777,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=1000.0,
            )

            class _SlowThenDoneClient:
                def __init__(self) -> None:
                    self.status = "pending"
                    self.vouchers: list[str] = []

                def get_item_price(self, item_id: int) -> dict:
                    return {"data": {"unit_price": "1.80"}}

                def validate_player(self, item_id: int, requirements: dict[str, str]) -> dict:
                    return {"data": {"player_name": "RecTester", "region": "RU"}}

                def create_order(self, **kwargs) -> dict:
                    return {"order": {"order_id": kwargs["order_id"], "status": "pending"}}

                def get_order(self, order_id: str) -> dict:
                    return {
                        "order": {
                            "order_id": order_id,
                            "status": self.status,
                            "vouchers": self.vouchers,
                        }
                    }

            fake_client = _SlowThenDoneClient()
            service = OrderService(db, cfg, products, client_factory=lambda: fake_client)
            p, _ = service.create_incoming_order(
                external_ref="FP-TG-REC-1",
                marketplace="funpay",
                chat_id="555111",
                buyer_username="tg_buyer",
                lot_description="Weekly Diamond Pass RU",
                sale_price_rub=230.0,
            )
            service.apply_buyer_text(p["id"], "123456789 1234")
            db.update_pending(p["id"], tg_message_id=42)
            stuck = service.execute_pending_order(p["id"], poll_attempts=1, poll_interval_s=0)
            self.assertEqual(stuck["pending"]["state"], "processing")

            fake_client.status = "completed"
            fake_client.vouchers = ["CODE-123"]

            mock_bot = SimpleNamespace(
                edit_message_text=AsyncMock(),
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=99)),
            )
            mock_bridge = SimpleNamespace(
                is_connected=True,
                send_chat_message=AsyncMock(return_value=True),
            )

            results = await recover_processing_orders_once(
                bot=mock_bot,
                admin_id=777,
                config=cfg,
                service=service,
                funpay_bridge=mock_bridge,
            )
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["ok"])
            mock_bridge.send_chat_message.assert_awaited_once()
            chat_arg, text_arg = mock_bridge.send_chat_message.call_args.args
            self.assertEqual(chat_arg, "555111")
            self.assertIn("Готово!", text_arg)
            self.assertIn("CODE-123", text_arg)
            mock_bot.edit_message_text.assert_awaited_once()
            mock_bot.send_message.assert_awaited_once()

            # Second pass must not duplicate buyer notification
            second_results = await recover_processing_orders_once(
                bot=mock_bot,
                admin_id=777,
                config=cfg,
                service=service,
                funpay_bridge=mock_bridge,
            )
            self.assertEqual(second_results, [])
            self.assertEqual(mock_bridge.send_chat_message.await_count, 1)

            # Terminal failure notifies admin only and transitions to error
            p2, _ = service.create_incoming_order(
                external_ref="FP-TG-REC-2",
                marketplace="funpay",
                chat_id="555222",
                buyer_username="tg_buyer2",
                lot_description="Weekly Diamond Pass RU",
                sale_price_rub=230.0,
            )
            service.apply_buyer_text(p2["id"], "123456789 1234")
            db.update_pending(p2["id"], tg_message_id=43)
            fake_client.status = "pending"
            fake_client.vouchers = []
            service.execute_pending_order(p2["id"], poll_attempts=1, poll_interval_s=0)

            fake_client.status = "failed"
            fail_results = await recover_processing_orders_once(
                bot=mock_bot,
                admin_id=777,
                config=cfg,
                service=service,
                funpay_bridge=mock_bridge,
            )
            self.assertEqual(len(fail_results), 1)
            self.assertFalse(fail_results[0]["ok"])
            self.assertEqual(fail_results[0]["pending"]["state"], "error")
            self.assertEqual(mock_bridge.send_chat_message.await_count, 1)
            self.assertEqual(mock_bot.send_message.await_count, 2)

    async def test_recovery_disconnected_warns_admin_and_loop_waits_for_funpay(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tg_disc.db")
            products = load_products()
            cfg = Config(
                s2t_api_key="k.s",
                funpay_golden_key="gk_test",
                usdt_rub_rate=85.0,
                dry_run=False,
                telegram_bot_token="123:abc",
                telegram_admin_id=777,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=1000.0,
            )
            fake_client = SimpleNamespace(
                get_item_price=lambda _id: {"data": {"unit_price": "1.80"}},
                validate_player=lambda _id, _req: {"data": {"player_name": "P", "region": "RU"}},
            )
            service = OrderService(db, cfg, products, client_factory=lambda: fake_client)
            p, _ = service.create_incoming_order(
                external_ref="FP-DISC-1",
                marketplace="funpay",
                chat_id="555333",
                buyer_username="disc_buyer",
                lot_description="Weekly Diamond Pass RU",
                sale_price_rub=230.0,
                initial_buyer_text="123456789 1234",
            )
            db.update_pending(p["id"], state="completed", tg_message_id=50)
            latest_p = db.get_pending(p["id"])

            mock_bot = SimpleNamespace(
                edit_message_text=AsyncMock(),
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=51)),
            )
            bridge = FunPayBridge("gk_test")
            with self.assertLogs("tg_bot", level="WARNING") as logs:
                await _handle_recovery_result(
                    bot=mock_bot,
                    admin_id=777,
                    config=cfg,
                    service=service,
                    funpay_bridge=bridge,
                    res={
                        "ok": True,
                        "done": True,
                        "transitioned": True,
                        "status": "completed",
                        "pending": latest_p,
                        "vouchers": [],
                        "error": None,
                    },
                )
            self.assertTrue(any("FunPay не подключён" in m for m in logs.output))
            admin_msg = mock_bot.send_message.call_args.kwargs["text"]
            self.assertIn("FunPay не подключён", admin_msg)
            self.assertIn("НЕ уведомлён", admin_msg)

            # Loop waits for wait_until_connected before first recovery call
            call_order: list[str] = []
            ran_once = asyncio.Event()

            async def fake_wait(timeout: float = 15.0) -> bool:
                call_order.append("wait")
                return True

            async def fake_recover(**_kwargs):
                call_order.append("recover")
                ran_once.set()
                return []

            with patch.object(bridge, "wait_until_connected", side_effect=fake_wait):
                with patch("tg_bot.recover_processing_orders_once", side_effect=fake_recover):
                    ev = asyncio.Event()
                    task = asyncio.create_task(
                        run_processing_recovery_loop(
                            bot=mock_bot,
                            admin_id=777,
                            config=cfg,
                            service=service,
                            funpay_bridge=bridge,
                            in_flight_exec_ids=set(),
                            recovery_event=ev,
                            interval_s=10.0,
                        )
                    )
                    await asyncio.wait_for(ran_once.wait(), timeout=2.0)
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            self.assertEqual(call_order[:2], ["wait", "recover"])

    async def test_tg_concurrent_execute_guard_and_state_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tg_guards.db")
            products = load_products()
            cfg = Config(
                s2t_api_key="k.s",
                funpay_golden_key="",
                usdt_rub_rate=85.0,
                dry_run=False,
                telegram_bot_token="123:abc",
                telegram_admin_id=777,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=1000.0,
            )
            fake_client = SimpleNamespace(
                get_item_price=lambda _id: {"data": {"unit_price": "1.80"}},
                validate_player=lambda _id, _req: {"data": {"player_name": "P", "region": "RU"}},
                create_order=lambda **kw: {"order": {"order_id": kw["order_id"], "status": "pending"}},
                get_order=lambda oid: {"order": {"order_id": oid, "status": "completed"}},
            )
            service = OrderService(db, cfg, products, client_factory=lambda: fake_client)
            bridge = FunPayBridge("")
            bridge._connected = True
            bridge._account = SimpleNamespace(is_initiated=True)
            bridge.send_chat_message = AsyncMock(return_value=True)

            active_exec_ids: set[int] = set()
            dp = build_dispatcher(cfg, service, bridge, in_flight_exec_ids=active_exec_ids)

            p, _ = service.create_incoming_order(
                external_ref="FP-TG-CONC-1",
                marketplace="funpay",
                chat_id="666111",
                buyer_username="tg_conc",
                lot_description="Weekly Diamond Pass RU",
                sale_price_rub=230.0,
                initial_buyer_text="123456789 1234",
            )

            answers: list[AnswerCallbackQuery] = []

            async def fake_bot_call(method, **_kwargs):
                if isinstance(method, AnswerCallbackQuery):
                    answers.append(method)
                    return True
                if isinstance(method, (SendMessage, EditMessageText)):
                    return SimpleNamespace(message_id=101)
                return True

            mock_bot = AsyncMock(side_effect=fake_bot_call)
            mock_bot.id = 123
            mock_bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=101))
            mock_bot.edit_message_text = AsyncMock()

            def make_cb_update(cb_id: str, data: str) -> Update:
                user = User(id=777, is_bot=False, first_name="Admin")
                chat = Chat(id=777, type="private")
                msg = Message(message_id=55, date=1700000000, chat=chat, from_user=user, text="card")
                cb = CallbackQuery(
                    id=cb_id,
                    from_user=user,
                    chat_instance="ci",
                    message=msg,
                    data=data,
                )
                return Update(update_id=1, callback_query=cb)

            entered = threading.Event()
            release = threading.Event()
            orig_execute = service.execute_pending_order

            def blocking_execute(pid: int, **kwargs):
                entered.set()
                release.wait(timeout=5.0)
                return orig_execute(pid, poll_interval_s=0, **kwargs)

            with patch.object(service, "execute_pending_order", side_effect=blocking_execute):
                t1 = asyncio.create_task(dp.feed_update(mock_bot, make_cb_update("cb1", f"exec:{p['id']}")))
                await asyncio.to_thread(entered.wait, 5.0)
                self.assertIn(p["id"], active_exec_ids)

                await dp.feed_update(mock_bot, make_cb_update("cb2", f"exec:{p['id']}"))
                # Second call must be rejected with alert and must NOT discard active_exec_ids
                self.assertIn(p["id"], active_exec_ids)
                last_ans = answers[-1]
                self.assertTrue(last_ans.show_alert)
                self.assertIn("уже выполняется", last_ans.text or "")

                release.set()
                await t1

            self.assertNotIn(p["id"], active_exec_ids)
            bridge.send_chat_message.assert_awaited_once()

            # cb_change_product and cb_edit_id reject completed/processing/cancelled states
            for st in ("processing", "completed", "cancelled"):
                db.update_pending(p["id"], state=st)
                for prefix in ("chprod", "editid"):
                    answers.clear()
                    await dp.feed_update(mock_bot, make_cb_update("cb_g", f"{prefix}:{p['id']}"))
                    self.assertEqual(len(answers), 1)
                    self.assertTrue(answers[0].show_alert)
                    fsm_state = await dp.storage.get_state(
                        StorageKey(bot_id=123, chat_id=777, user_id=777)
                    )
                    self.assertIsNone(fsm_state)

            # If execute returns transitioned=False, cb_execute_order must not duplicate buyer notification
            p2, _ = service.create_incoming_order(
                external_ref="FP-TG-CONC-2",
                marketplace="funpay",
                chat_id="666222",
                buyer_username="tg_conc2",
                lot_description="Weekly Diamond Pass RU",
                sale_price_rub=230.0,
                initial_buyer_text="123456789 1234",
            )
            with patch.object(
                service,
                "execute_pending_order",
                return_value={
                    "ok": True,
                    "dry_run": False,
                    "transitioned": False,
                    "vouchers": ["NO-DUP"],
                    "pending": p2,
                    "message": "done",
                },
            ):
                await dp.feed_update(mock_bot, make_cb_update("cb3", f"exec:{p2['id']}"))
            self.assertEqual(bridge.send_chat_message.await_count, 1)

    async def test_stats_summary_and_manual_non_afk_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "stats.db")
            cfg = Config(
                s2t_api_key="k.s",
                funpay_golden_key="gk",
                usdt_rub_rate=87.0,
                dry_run=False,
                telegram_bot_token="123:tok",
                telegram_admin_id=777,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=1000.0,
                s2t_auto_buy=False,
                rub_kzt_rate=6.0,
            )
            products = load_products()
            service = OrderService(db, cfg, products)
            # Mock S2T calls during incoming non-AFK order creation
            service._get_client = lambda: SimpleNamespace(  # type: ignore[method-assign]
                get_item_price=lambda item_id: {"data": {"unit_price": "1.95"}},
                validate_player=lambda item_id, reqs: {"data": {"player_name": "ManualNick", "region": "RU"}},
            )

            # Seed AFK records (sent, FunPay native ignored, refunded)
            db.create_or_get_afk_delivery(
                external_ref="FP-AFK-1",
                marketplace="funpay",
                chat_id="c1",
                buyer_username="b1",
                lot_description="Cyberpunk 2077",
                product_alias="cp2077",
                product_name="Cyberpunk 2077",
                mode="shared",
                quantity=1,
                sale_price_rub=10.0,
                status="sent",
            )
            db.create_or_get_afk_delivery(
                external_ref="FP-AFK-2",
                marketplace="funpay",
                chat_id="c2",
                buyer_username="b2",
                lot_description="Elden Ring",
                product_alias="elden",
                product_name="Elden Ring",
                mode="shared",
                quantity=1,
                sale_price_rub=15.0,
                status="ignored",
                error_text="FunPay native auto_delivery enabled",
            )
            db.create_or_get_afk_delivery(
                external_ref="FP-AFK-REF",
                marketplace="funpay",
                chat_id="c3",
                buyer_username="b3",
                lot_description="Bad Lot",
                product_alias="bad",
                product_name="Bad Lot",
                mode="shared",
                quantity=1,
                sale_price_rub=50.0,
                status="refunded",
            )

            # Non-AFK order card with s2t_auto_buy=False must show manualdone: and NO exec:
            p, created = service.create_incoming_order(
                external_ref="FP-NONAFK-1",
                marketplace="funpay",
                chat_id="777111",
                buyer_username="donor",
                lot_description="Weekly Diamond Pass RU",
                sale_price_rub=220.0,
                initial_buyer_text="123456789 1234",
            )
            self.assertTrue(created)
            card_text, card_kb = render_order_card(
                p, dry_run=False, products=products, s2t_auto_buy=False
            )
            self.assertIn("Ручная отправка", card_text)
            btn_data = [btn.callback_data for row in card_kb.inline_keyboard for btn in row]
            self.assertIn(f"manualdone:{p['id']}", btn_data)
            self.assertFalse(any(str(d).startswith("exec:") for d in btn_data))

            # Before completion -> active_pending_count = 1
            st_before = db.stats_summary("today")
            self.assertEqual(st_before["active_pending_count"], 1)
            self.assertEqual(st_before["afk_bot_count"], 1)
            self.assertEqual(st_before["afk_native_count"], 1)
            self.assertEqual(st_before["afk_refunded_count"], 1)

            bridge = SimpleNamespace(
                is_configured=True,
                is_connected=True,
                username="XSELLL",
                send_chat_message=AsyncMock(return_value=True),
            )
            dp = build_dispatcher(cfg, service, bridge)
            sent_messages = []

            async def fake_bot_call(method, **_kwargs):
                if isinstance(method, AnswerCallbackQuery):
                    return True
                if isinstance(method, EditMessageText):
                    return True
                if isinstance(method, SendMessage):
                    sent_messages.append(method.text)
                    return Message(
                        message_id=len(sent_messages),
                        date=1700000000,
                        chat=Chat(id=777, type="private"),
                        text=method.text,
                    )
                return True

            mock_bot = AsyncMock(side_effect=fake_bot_call)
            mock_bot.id = 123
            mock_bot.send_message = AsyncMock(
                side_effect=lambda chat_id=None, text="", **_kw: (
                    sent_messages.append(text),
                    Message(message_id=len(sent_messages), date=1700000000, chat=Chat(id=777, type="private"), text=text),
                )[1]
            )
            mock_bot.edit_message_text = AsyncMock(return_value=True)
            admin_user = User(id=777, is_bot=False, first_name="Admin")
            chat = Chat(id=777, type="private")

            cb_upd = Update(
                update_id=1,
                callback_query=CallbackQuery(
                    id="cbm1",
                    from_user=admin_user,
                    chat_instance="ci",
                    message=Message(message_id=50, date=1700000000, chat=chat, text="card"),
                    data=f"manualdone:{p['id']}",
                ),
            )
            await dp.feed_update(mock_bot, cb_upd)

            stats_upd = Update(
                update_id=2,
                message=Message(message_id=51, date=1700000000, chat=chat, from_user=admin_user, text="/stats"),
            )
            await dp.feed_update(mock_bot, stats_upd)

            bridge.send_chat_message.assert_awaited_once()
            st_after = db.stats_summary("all")
            self.assertEqual(st_after["active_pending_count"], 0)
            self.assertEqual(st_after["manual_count"], 1)
            self.assertEqual(st_after["total_sales_count"], 3)
            self.assertAlmostEqual(st_after["total_sales_rub"], 245.0, places=2)
            self.assertTrue(any("245 ₽" in t and "1470 ₸" in t for t in sent_messages))

    async def test_set_funpay_key_command_deletes_message_persists_and_handles_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "fpkey.db")
            cfg = Config(
                s2t_api_key="k.s",
                funpay_golden_key="old_gk_1234567890123456",
                usdt_rub_rate=87.0,
                dry_run=False,
                telegram_bot_token="123:tok",
                telegram_admin_id=777,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=1000.0,
            )
            service = OrderService(db, cfg, load_products())
            bridge = SimpleNamespace(
                is_configured=True,
                is_connected=True,
                username="DemoShop",
                update_golden_key=AsyncMock(
                    side_effect=[
                        {"ok": False, "error": "403 Forbidden"},
                        {"ok": True, "username": "DemoShop", "account_id": 10000001},
                    ]
                ),
            )
            dp = build_dispatcher(cfg, service, bridge)
            sent_messages: list[str] = []
            deleted_ids: list[int] = []

            async def fake_bot_call(method, **_kwargs):
                if type(method).__name__ == "DeleteMessage":
                    deleted_ids.append(int(method.message_id))
                    return True
                if isinstance(method, SendMessage):
                    sent_messages.append(method.text)
                    return Message(
                        message_id=len(sent_messages),
                        date=1700000000,
                        chat=Chat(id=777, type="private"),
                        text=method.text,
                    )
                return True

            mock_bot = AsyncMock(side_effect=fake_bot_call)
            mock_bot.id = 123
            admin_user = User(id=777, is_bot=False, first_name="Admin")
            chat = Chat(id=777, type="private")

            bad_secret = "bad_secret_value_1234567890"
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=1,
                    message=Message(
                        message_id=101,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text=f"/set_funpay_key {bad_secret}",
                    ),
                ),
            )
            self.assertEqual(deleted_ids, [101])
            self.assertIsNone(db.get_setting("funpay_golden_key"))
            self.assertIn("не прошёл проверку", sent_messages[-1])
            self.assertNotIn(bad_secret, sent_messages[-1])

            good_secret = "good_secret_value_1234567890"
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=2,
                    message=Message(
                        message_id=102,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text=f"/set_funpay_key {good_secret}",
                    ),
                ),
            )
            self.assertEqual(deleted_ids, [101, 102])
            self.assertEqual(db.get_setting("funpay_golden_key"), good_secret)
            self.assertIn("обновлён и проверен", sent_messages[-1])
            self.assertIn("DemoShop", sent_messages[-1])
            self.assertNotIn(good_secret, sent_messages[-1])

    async def test_manual_budget_command_auto_hide_and_auto_refund(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "budget.db")
            cfg = Config(
                s2t_api_key="k.s",
                funpay_golden_key="gk_1234567890123456",
                usdt_rub_rate=87.0,
                dry_run=False,
                telegram_bot_token="123:tok",
                telegram_admin_id=777,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=1000.0,
                s2t_auto_buy=False,
            )
            products = [
                {"alias": "wos_99", "name": "99 Frost Stars", "enabled": True, "manual_cost_usd": 1.10},
                {"alias": "tarisland_asia_monthly", "name": "Monthly", "enabled": True, "manual_cost_usd": 3.32},
            ]
            service = OrderService(db, cfg, products)
            bridge = SimpleNamespace(
                is_configured=True,
                is_connected=True,
                username="DemoShop",
                send_chat_message=AsyncMock(return_value=True),
                refund_order=AsyncMock(return_value={"ok": True, "order_id": "ORD999"}),
                deactivate_lots_by_aliases=AsyncMock(
                    return_value=[{"alias": "tarisland_asia_monthly", "ok": True}]
                ),
            )
            dp = build_dispatcher(cfg, service, bridge)
            sent_messages: list[str] = []

            async def fake_bot_call(method, **_kwargs):
                if isinstance(method, SendMessage):
                    sent_messages.append(method.text)
                    return Message(
                        message_id=len(sent_messages),
                        date=1700000000,
                        chat=Chat(id=777, type="private"),
                        text=method.text,
                    )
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
                        message_id=201,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text="/budget 4.00",
                    ),
                ),
            )
            self.assertEqual(get_manual_budget_usd(db), 4.0)
            self.assertIn("$4.00", sent_messages[-1])

            # Buying 1x wos_99 ($1.10) leaves $2.90 -> hides tarisland_asia_monthly ($3.32)
            r1 = await handle_manual_budget_for_order(
                db=db,
                bridge=bridge,
                products=products,
                product=products[0],
                quantity=1,
                external_ref="FP-ORD100",
                chat_id="chat1",
            )
            self.assertFalse(r1["blocked"])
            self.assertTrue(r1["deducted"])
            self.assertEqual(get_manual_budget_usd(db), 2.90)
            bridge.deactivate_lots_by_aliases.assert_awaited_with(
                ["tarisland_asia_monthly"], products, is_afk=False
            )

            # Buying 1x monthly ($3.32) with $2.90 remaining -> blocked + buyer msg + refund + hide
            r2 = await handle_manual_budget_for_order(
                db=db,
                bridge=bridge,
                products=products,
                product=products[1],
                quantity=1,
                external_ref="FP-ORD999",
                chat_id="chat2",
            )
            self.assertTrue(r2["blocked"])
            self.assertEqual(get_manual_budget_usd(db), 2.90)
            bridge.send_chat_message.assert_awaited_once()
            bridge.refund_order.assert_awaited_with("FP-ORD999")

            # /budget off disables guard
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=2,
                    message=Message(
                        message_id=202,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text="/budget off",
                    ),
                ),
            )
            self.assertIsNone(get_manual_budget_usd(db))

    async def test_sleep_and_wake_commands_persist_and_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "sleep.db")
            cfg = Config(
                s2t_api_key="k.s",
                funpay_golden_key="gk_1234567890123456",
                usdt_rub_rate=87.0,
                dry_run=False,
                telegram_bot_token="123:tok",
                telegram_admin_id=777,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=1000.0,
                s2t_auto_buy=False,
            )
            service = OrderService(db, cfg, [])
            fp_bridge = FunPayBridge("gk_1234567890123456")
            dp = build_dispatcher(cfg, service, fp_bridge)
            sent_messages: list[str] = []

            async def fake_bot_call(method, **_kwargs):
                if isinstance(method, SendMessage):
                    sent_messages.append(method.text)
                    return Message(
                        message_id=len(sent_messages),
                        date=1700000000,
                        chat=Chat(id=777, type="private"),
                        text=method.text,
                    )
                return True

            mock_bot = AsyncMock(side_effect=fake_bot_call)
            mock_bot.id = 123
            admin_user = User(id=777, is_bot=False, first_name="Admin")
            chat = Chat(id=777, type="private")

            self.assertFalse(get_sleep_mode(db))
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=1,
                    message=Message(
                        message_id=301,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text="/sleep",
                    ),
                ),
            )
            self.assertTrue(get_sleep_mode(db))
            self.assertTrue(fp_bridge.is_sleeping)
            self.assertIn("Спящий режим включён", sent_messages[-1])

            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=2,
                    message=Message(
                        message_id=302,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text="/wake",
                    ),
                ),
            )
            self.assertFalse(get_sleep_mode(db))
            self.assertFalse(fp_bridge.is_sleeping)
            self.assertIn("проснулся", sent_messages[-1])

            set_sleep_mode_setting(db, True)
            self.assertTrue(get_sleep_mode(db))

    async def test_eco_sleep_command_and_auto_schedule(self) -> None:
        from datetime import datetime, timedelta, timezone

        from tg_bot import (
            evaluate_auto_eco_sleep,
            get_sleep_level,
            set_sleep_level_setting,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "eco_sleep.db")
            cfg = Config(
                s2t_api_key="k.s",
                funpay_golden_key="gk_1234567890123456",
                usdt_rub_rate=87.0,
                dry_run=False,
                telegram_bot_token="123:tok",
                telegram_admin_id=777,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=1000.0,
                s2t_auto_buy=False,
            )
            service = OrderService(db, cfg, [])
            fp_bridge = FunPayBridge("gk_1234567890123456")
            dp = build_dispatcher(cfg, service, fp_bridge)
            sent_messages: list[str] = []

            async def fake_bot_call(method, **_kwargs):
                if isinstance(method, SendMessage):
                    sent_messages.append(method.text)
                    return Message(
                        message_id=len(sent_messages),
                        date=1700000000,
                        chat=Chat(id=777, type="private"),
                        text=method.text,
                    )
                return True

            mock_bot = AsyncMock(side_effect=fake_bot_call)
            mock_bot.id = 123
            admin_user = User(id=777, is_bot=False, first_name="Admin")
            chat = Chat(id=777, type="private")

            # Manual /sleep eco
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=10,
                    message=Message(
                        message_id=310,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text="/sleep eco",
                    ),
                ),
            )
            self.assertEqual(get_sleep_level(db), "eco")
            self.assertFalse(fp_bridge.is_sleeping)
            self.assertTrue(fp_bridge.is_eco_sleeping)
            self.assertIn("Щадящий", sent_messages[-1])

            # Manual eco is NOT overridden by morning auto-wake
            tz5 = timezone(timedelta(hours=5))
            ts_morning = datetime(2026, 12, 8, 10, 0, tzinfo=tz5).timestamp()
            self.assertIsNone(
                evaluate_auto_eco_sleep(db, cfg, {"funpay": fp_bridge}, now_ts=ts_morning)
            )
            self.assertEqual(get_sleep_level(db), "eco")

            # /wake returns to active
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=11,
                    message=Message(
                        message_id=311,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text="/wake",
                    ),
                ),
            )
            self.assertEqual(get_sleep_level(db), "off")
            self.assertFalse(fp_bridge.is_eco_sleeping)

            # Auto-eco activates at night when seller is idle, skips if seller recently replied
            ts_night = datetime(2026, 12, 8, 2, 0, tzinfo=tz5).timestamp()
            db.record_chat_seller_reply("funpay:123", ts=ts_night - 300.0)
            self.assertIsNone(
                evaluate_auto_eco_sleep(db, cfg, {"funpay": fp_bridge}, now_ts=ts_night)
            )
            self.assertEqual(get_sleep_level(db), "off")

            ts_night_idle = ts_night + 3600.0
            self.assertEqual(
                evaluate_auto_eco_sleep(db, cfg, {"funpay": fp_bridge}, now_ts=ts_night_idle),
                "eco",
            )
            self.assertEqual(get_sleep_level(db), "eco")
            self.assertTrue(fp_bridge.is_eco_sleeping)

            # Morning wakes auto-eco back to off
            self.assertEqual(
                evaluate_auto_eco_sleep(db, cfg, {"funpay": fp_bridge}, now_ts=ts_morning),
                "off",
            )
            self.assertEqual(get_sleep_level(db), "off")
            self.assertFalse(fp_bridge.is_eco_sleeping)

            # Manual full sleep is untouched by auto scheduler
            set_sleep_level_setting(db, "full")
            fp_bridge.set_sleep_level("full")
            self.assertIsNone(
                evaluate_auto_eco_sleep(db, cfg, {"funpay": fp_bridge}, now_ts=ts_morning)
            )
            self.assertEqual(get_sleep_level(db), "full")

            # /start renders dashboard with inline navigation buttons
            await dp.feed_update(
                mock_bot,
                Update(
                    update_id=12,
                    message=Message(
                        message_id=312,
                        date=1700000000,
                        chat=chat,
                        from_user=admin_user,
                        text="/start",
                    ),
                ),
            )
            self.assertIn("Панель управления магазином", sent_messages[-1])

    def test_is_background_sleep_level_allows_eco_and_pauses_full(self) -> None:
        self.assertFalse(is_background_sleep_level("off"))
        self.assertFalse(is_background_sleep_level("eco"))
        self.assertFalse(is_background_sleep_level(None))
        self.assertTrue(is_background_sleep_level("full"))


if __name__ == "__main__":
    unittest.main()
