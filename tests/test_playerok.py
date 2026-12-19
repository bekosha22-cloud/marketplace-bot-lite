import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import CallbackQuery, Chat, Message, Update, User
from PlayerokAPI import (
    EventType,
    ItemDealDirection,
    ItemDealStatus,
    ItemPriority,
    ItemStatus,
)

from config import Config, load_config, load_products
from db import OrderDB
from funpay_listener import FunPayBridge
from order_service import OrderService
from playerok_listener import PlayerokBridge
from publish_playerok import build_parser, run_cli
from tg_bot import build_dispatcher


class TestPlayerokIntegration(unittest.IsolatedAsyncioTestCase):
    def test_load_config_playerok_fields_and_project_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / ".env"
            env_path.write_text(
                "S2T_API_KEY=k.s\n"
                "USDT_RUB_RATE=87.0\n"
                "WITHDRAW_BATCH_RUB=1000.0\n"
                "FUNPAY_ENABLED=false\n"
                "PLAYEROK_ENABLED=true\n"
                "PLAYEROK_TOKEN=tok_abc\n"
                "PLAYEROK_POLL_DELAY=7\n"
                "PLAYEROK_PROXY=http://127.0.0.1:8080\n"
                "PLAYEROK_AUTO_CONFIRM=false\n",
                encoding="utf-8",
            )
            cfg = load_config(env_path)
            self.assertFalse(cfg.funpay_enabled)
            self.assertTrue(cfg.playerok_enabled)
            self.assertEqual(cfg.playerok_token, "tok_abc")
            self.assertEqual(cfg.playerok_poll_delay, 7.0)
            self.assertEqual(cfg.playerok_proxy, "http://127.0.0.1:8080")
            self.assertFalse(cfg.playerok_auto_confirm)
            self.assertEqual(cfg.withdraw_batch_rub, 1000.0)
            self.assertEqual(cfg.usdt_rub_rate, 87.0)

        live_cfg = load_config()
        self.assertEqual(live_cfg.withdraw_batch_rub, 2000.0)
        self.assertEqual(live_cfg.usdt_rub_rate, 87.0)
        self.assertIsInstance(live_cfg.funpay_enabled, bool)
        self.assertIsInstance(live_cfg.playerok_enabled, bool)

    async def test_playerok_bridge_events_send_and_confirm(self) -> None:
        bridge_disabled = PlayerokBridge("tok", enabled=False)
        self.assertFalse(bridge_disabled.is_configured)

        fake_acc = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(id="seller-1", username="plk_shop")),
            send_message=AsyncMock(return_value=SimpleNamespace(id="msg-out")),
            deals=SimpleNamespace(update=AsyncMock(return_value=SimpleNamespace(id="deal-1"))),
            aclose=AsyncMock(),
        )

        paid_deal = SimpleNamespace(
            id="deal-101",
            status=ItemDealStatus.PAID,
            direction=ItemDealDirection.OUT,
            item=SimpleNamespace(name="99 Frost Stars", price=169.0),
            transaction=SimpleNamespace(value=169.0),
            user=SimpleNamespace(id="buyer-1", username="plk_buyer"),
            chat_id="chat-101",
            comment_from_buyer="123456789",
        )
        own_purchase = SimpleNamespace(
            id="deal-own",
            status=ItemDealStatus.PAID,
            direction=ItemDealDirection.IN,
            item=SimpleNamespace(name="Something", price=50.0),
            transaction=None,
            user=SimpleNamespace(id="other", username="other"),
            chat_id="chat-own",
            comment_from_buyer="",
        )
        refunded_deal = SimpleNamespace(
            id="deal-101",
            status=ItemDealStatus.ROLLED_BACK,
            direction=ItemDealDirection.OUT,
            user=SimpleNamespace(id="buyer-1", username="plk_buyer"),
        )
        own_msg = SimpleNamespace(
            id="m1",
            text="self",
            is_system=False,
            author_id="seller-1",
            user=SimpleNamespace(id="seller-1", username="plk_shop"),
            chat_id="chat-101",
        )
        sys_msg = SimpleNamespace(
            id="m2",
            text="system",
            is_system=True,
            author_id="sys",
            user=None,
            chat_id="chat-101",
        )
        buyer_msg = SimpleNamespace(
            id="m3",
            text="987654321",
            is_system=False,
            author_id="buyer-1",
            user=SimpleNamespace(id="buyer-1", username="plk_buyer"),
            chat_id="chat-101",
        )

        events_to_emit = [
            SimpleNamespace(type=EventType.NEW_DEAL, deal=own_purchase),
            SimpleNamespace(type=EventType.NEW_DEAL, deal=paid_deal),
            SimpleNamespace(type=EventType.NEW_MESSAGE, message=own_msg),
            SimpleNamespace(type=EventType.NEW_MESSAGE, message=sys_msg),
            SimpleNamespace(type=EventType.NEW_MESSAGE, message=buyer_msg),
            SimpleNamespace(type=EventType.DEAL_UPDATED, deal=refunded_deal),
        ]

        new_orders: list[dict] = []
        buyer_msgs: list[dict] = []
        status_changes: list[dict] = []
        done_signal = asyncio.Event()

        class FakeListener:
            def __init__(self) -> None:
                self._stop = asyncio.Event()

            async def events(self):
                for ev in events_to_emit:
                    yield ev
                done_signal.set()
                await self._stop.wait()

            async def stop(self) -> None:
                self._stop.set()

        bridge = PlayerokBridge(
            "tok_live",
            account_factory=lambda **_kw: fake_acc,
            listener_factory=lambda _acc: FakeListener(),
        )
        self.assertTrue(bridge.is_configured)

        async def on_new(payload):
            new_orders.append(payload)

        async def on_msg(payload):
            buyer_msgs.append(payload)

        async def on_deal_status(payload):
            status_changes.append(payload)

        task = asyncio.create_task(
            bridge.run(on_new, on_msg, on_order_status_changed=on_deal_status)
        )
        self.assertTrue(await bridge.wait_until_connected(timeout=2.0))
        await asyncio.wait_for(done_signal.wait(), timeout=2.0)

        self.assertTrue(await bridge.send_chat_message("chat-101", "Готово!"))
        fake_acc.send_message.assert_awaited_once_with("chat-101", "Готово!")

        self.assertTrue(await bridge.confirm_deal("PLK-deal-101"))
        fake_acc.deals.update.assert_awaited_once_with(
            "deal-101", {"status": ItemDealStatus.SENT.value}
        )

        await bridge.close()
        await asyncio.wait_for(task, timeout=2.0)

        self.assertEqual(len(new_orders), 1)
        self.assertEqual(new_orders[0]["external_ref"], "PLK-deal-101")
        self.assertEqual(new_orders[0]["marketplace"], "playerok")
        self.assertEqual(new_orders[0]["sale_price_rub"], 169.0)
        self.assertEqual(new_orders[0]["initial_buyer_text"], "123456789")

        self.assertEqual(len(buyer_msgs), 1)
        self.assertEqual(buyer_msgs[0]["marketplace"], "playerok")
        self.assertEqual(buyer_msgs[0]["text"], "987654321")

        self.assertEqual(len(status_changes), 1)
        self.assertEqual(status_changes[0]["external_ref"], "PLK-deal-101")
        self.assertEqual(status_changes[0]["status"], "refunded")

    async def test_tg_bot_routes_playerok_execute_askid_replychat_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "plk_tg.db")
            products = load_products()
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
                playerok_token="plk_tok",
                playerok_auto_confirm=True,
            )
            fake_s2t = SimpleNamespace(
                get_item_price=lambda _id: {"data": {"unit_price": "1.12"}},
                validate_player=lambda _id, _req: {"data": {"player_name": "FrostKing", "region": "Global"}},
                create_order=lambda **kw: {"data": {"order_id": kw["order_id"], "status": "completed"}},
                get_order=lambda oid: {"data": {"order_id": oid, "status": "completed"}},
            )
            service = OrderService(db, cfg, products, client_factory=lambda: fake_s2t)

            pending, _ = service.create_incoming_order(
                external_ref="PLK-777",
                marketplace="playerok",
                chat_id="plk-chat-9",
                buyer_username="plk_user",
                lot_description="99 Frost Stars",
                sale_price_rub=169.0,
                initial_buyer_text="123456789",
            )
            db.update_pending(pending["id"], tg_message_id=200)

            fp_bridge = FunPayBridge("")
            plk_bridge = SimpleNamespace(
                is_configured=True,
                is_connected=True,
                username="plk_seller",
                last_error=None,
                send_chat_message=AsyncMock(return_value=True),
                confirm_deal=AsyncMock(return_value=True),
            )
            dp = build_dispatcher(cfg, service, fp_bridge, playerok_bridge=plk_bridge)

            bot = SimpleNamespace(
                id=1,
                edit_message_text=AsyncMock(),
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=201)),
            )

            async def _fake_call(method, **_kw):
                name = type(method).__name__
                if name == "SendMessage":
                    return await bot.send_message(chat_id=method.chat_id, text=method.text)
                if name == "EditMessageText":
                    return await bot.edit_message_text(
                        chat_id=method.chat_id,
                        message_id=method.message_id,
                        text=method.text,
                    )
                return True

            bot.__call__ = _fake_call

            class DummyBot:
                id = 1

                async def __call__(self, method, **_kw):
                    return await _fake_call(method)

                async def edit_message_text(self, **kw):
                    return await bot.edit_message_text(**kw)

                async def send_message(self, **kw):
                    return await bot.send_message(**kw)

            dummy_bot = DummyBot()
            admin_user = User(id=777, is_bot=False, first_name="Admin")
            chat = Chat(id=777, type="private")

            # 1. Execute Playerok order -> sends buyer message & confirms deal on Playerok
            exec_cb = CallbackQuery(
                id="cb1",
                from_user=admin_user,
                chat_instance="ci",
                data=f"exec:{pending['id']}",
                message=Message(
                    message_id=200,
                    date=1700000000,
                    chat=chat,
                    text="card",
                ),
            )
            await dp.feed_update(dummy_bot, Update(update_id=1, callback_query=exec_cb))
            plk_bridge.send_chat_message.assert_awaited_once()
            self.assertEqual(plk_bridge.send_chat_message.call_args.args[0], "plk-chat-9")
            plk_bridge.confirm_deal.assert_awaited_once_with("PLK-777")

            # 2. askid: on second Playerok pending order routes to playerok_bridge
            p2, _ = service.create_incoming_order(
                external_ref="PLK-778",
                marketplace="playerok",
                chat_id="plk-chat-10",
                buyer_username="plk_user2",
                lot_description="99 Frost Stars",
                sale_price_rub=169.0,
            )
            ask_cb = CallbackQuery(
                id="cb2",
                from_user=admin_user,
                chat_instance="ci",
                data=f"askid:{p2['id']}",
                message=Message(message_id=202, date=1700000000, chat=chat, text="card2"),
            )
            await dp.feed_update(dummy_bot, Update(update_id=2, callback_query=ask_cb))
            self.assertEqual(plk_bridge.send_chat_message.await_count, 2)
            self.assertEqual(plk_bridge.send_chat_message.call_args.args[0], "plk-chat-10")

            # 3. replychat:playerok:chat-42 -> FSM -> sends via playerok_bridge
            reply_cb = CallbackQuery(
                id="cb3",
                from_user=admin_user,
                chat_instance="ci",
                data="replychat:playerok:chat-42",
                message=Message(message_id=203, date=1700000000, chat=chat, text="msg"),
            )
            await dp.feed_update(dummy_bot, Update(update_id=3, callback_query=reply_cb))
            reply_msg = Message(
                message_id=204,
                date=1700000000,
                chat=chat,
                from_user=admin_user,
                text="Привет с Playerok!",
            )
            await dp.feed_update(dummy_bot, Update(update_id=4, message=reply_msg))
            self.assertEqual(plk_bridge.send_chat_message.await_count, 3)
            self.assertEqual(
                plk_bridge.send_chat_message.call_args.args,
                ("chat-42", "Привет с Playerok!"),
            )

            # 4. /status mentions Playerok connected and FunPay disabled
            status_msg = Message(
                message_id=205,
                date=1700000000,
                chat=chat,
                from_user=admin_user,
                text="/status",
            )
            await dp.feed_update(dummy_bot, Update(update_id=5, message=status_msg))
            last_status_text = bot.send_message.call_args.kwargs["text"]
            self.assertIn("Playerok:", last_status_text)
            self.assertIn("plk_seller", last_status_text)
            self.assertIn("FUNPAY_ENABLED=false", last_status_text)
            await dp.storage.close()

    async def test_publish_playerok_never_touches_old_items(self) -> None:
        products = [
            {
                "alias": "wos_99",
                "enabled": True,
                "game": "Whiteout Survival",
                "name": "99 Frost Stars",
                "target_playerok_price_rub": 169,
                "funpay_keywords": ["99 frost"],
                "playerok_lot": {
                    "game_query": "Whiteout Survival",
                    "category_query": "Донат",
                    "title": "99 Frost Stars",
                    "description": "Desc",
                },
            }
        ]
        old_items = [
            SimpleNamespace(id="old-exp", status=ItemStatus.EXPIRED, name="99 Frost Stars", price=150, url="u1"),
            SimpleNamespace(id="old-sold", status=ItemStatus.SOLD, name="99 Frost Stars", price=150, url="u2"),
            SimpleNamespace(id="old-disc", status=ItemStatus.DISCONTINUED, name="99 Frost Stars", price=150, url="u3"),
            SimpleNamespace(id="old-draft", status=ItemStatus.DRAFT, name="99 Frost Stars", price=150, url="u4"),
        ]
        fake_acc = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(id="u1", username="seller")),
            items=SimpleNamespace(
                search=AsyncMock(return_value=SimpleNamespace(items=old_items)),
                update=AsyncMock(),
                republish=AsyncMock(),
                create=AsyncMock(return_value=SimpleNamespace(id="new-1")),
                priority_statuses=AsyncMock(
                    return_value=[SimpleNamespace(id="prio-free", type=ItemPriority.DEFAULT, price=0)]
                ),
                publish=AsyncMock(
                    return_value=SimpleNamespace(
                        id="new-1", status=ItemStatus.PENDING_MODERATION, price=169
                    )
                ),
            ),
            games=SimpleNamespace(
                search=AsyncMock(return_value=SimpleNamespace(items=[SimpleNamespace(id="g1", name="Whiteout Survival")])),
                categories=AsyncMock(return_value=[SimpleNamespace(id="c1", name="Донат")]),
            ),
            aclose=AsyncMock(),
        )
        cfg = Config(
            s2t_api_key="k.s",
            funpay_golden_key="",
            usdt_rub_rate=87.0,
            dry_run=True,
            telegram_bot_token="123:abc",
            telegram_admin_id=777,
            funpay_poll_delay=5.0,
            auto_ask_buyer=True,
            withdraw_batch_rub=1000.0,
            playerok_enabled=True,
            playerok_token="tok",
        )
        args = build_parser().parse_args([])
        with patch("publish_playerok.load_config", return_value=cfg):
            with patch("publish_playerok.load_products", return_value=products):
                with patch("publish_playerok.Account", return_value=fake_acc):
                    rc = await run_cli(args)
        self.assertEqual(rc, 0)
        fake_acc.items.update.assert_not_called()
        fake_acc.items.republish.assert_not_called()
        fake_acc.items.create.assert_awaited_once()
        fake_acc.items.publish.assert_awaited_once_with("new-1", priority_statuses=["prio-free"])

    async def test_update_token_and_tg_set_playerok_token_command(self) -> None:
        valid_acc = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(id="u-new", username="VortexNew")),
            aclose=AsyncMock(),
        )
        fake_listener = SimpleNamespace(stop=AsyncMock())
        bridge = PlayerokBridge(
            "old_token_01234567890123456789",
            account_factory=lambda **_: valid_acc,
        )
        bridge._listener = fake_listener

        bad = await bridge.update_token("short")
        self.assertFalse(bad["ok"])
        self.assertEqual(bridge.token, "old_token_01234567890123456789")

        new_tok = "new_valid_playerok_token_0123456789"
        ok = await bridge.update_token(new_tok)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["username"], "VortexNew")
        self.assertEqual(bridge.token, new_tok)
        self.assertTrue(bridge._get_reload_event().is_set())
        fake_listener.stop.assert_awaited_once()
        valid_acc.aclose.assert_awaited_once()

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "plk_tok.db")
            cfg = Config(
                s2t_api_key="k.s",
                funpay_golden_key="",
                usdt_rub_rate=87.0,
                dry_run=True,
                telegram_bot_token="123:abc",
                telegram_admin_id=777,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=1000.0,
                playerok_enabled=True,
                playerok_token="old_tok_01234567890123456789",
            )
            service = OrderService(db, cfg, [])
            fp_bridge = FunPayBridge("")
            dp = build_dispatcher(cfg, service, fp_bridge, playerok_bridge=bridge)
            sent_texts: list[str] = []

            class DummyBot:
                id = 123

                async def __call__(self, method, **_kw):
                    if type(method).__name__ == "SendMessage":
                        sent_texts.append(method.text)
                        return SimpleNamespace(message_id=302)
                    return True

            dummy_bot = DummyBot()
            admin_user = User(id=777, is_bot=False, first_name="Admin")
            chat = Chat(id=777, type="private")

            msg = Message(
                message_id=301,
                date=1700000000,
                chat=chat,
                from_user=admin_user,
                text="/set_playerok_token rotated_playerok_token_9876543210",
            )
            await dp.feed_update(dummy_bot, Update(update_id=10, message=msg))
            self.assertEqual(db.get_setting("playerok_token"), "rotated_playerok_token_9876543210")
            self.assertEqual(bridge.token, "rotated_playerok_token_9876543210")
            self.assertTrue(sent_texts)
            self.assertIn("Токен Playerok обновлён", sent_texts[-1])
            await dp.storage.close()

    async def test_playerok_bridge_reconnects_when_one_subscription_exits(self) -> None:
        fake_acc = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(id="seller-1", username="plk_shop")),
            aclose=AsyncMock(),
        )
        reconnected = asyncio.Event()
        listener_calls = 0
        stop_calls: list[int] = []

        async def _die_fast() -> None:
            return

        async def _hang_forever(ev: asyncio.Event) -> None:
            await ev.wait()

        class HangingPartialListener:
            def __init__(self, idx: int) -> None:
                self._idx = idx
                self._hang = asyncio.Event()
                if idx == 1:
                    self._tasks = [
                        asyncio.create_task(_die_fast(), name="playerok-sub-chatMessageCreated"),
                        asyncio.create_task(_hang_forever(self._hang), name="playerok-sub-dealCreated"),
                        asyncio.create_task(_hang_forever(self._hang), name="playerok-sub-dealUpdated"),
                    ]
                else:
                    self._tasks = [
                        asyncio.create_task(_hang_forever(self._hang), name="playerok-sub-chatMessageCreated"),
                        asyncio.create_task(_hang_forever(self._hang), name="playerok-sub-dealCreated"),
                        asyncio.create_task(_hang_forever(self._hang), name="playerok-sub-dealUpdated"),
                    ]

            async def events(self):
                if self._idx == 2:
                    reconnected.set()
                # Simulate PlayerokAPI.Listener.events() staying blocked on _queue.get()
                await asyncio.Event().wait()
                if False:  # pragma: no cover
                    yield None

            async def stop(self) -> None:
                stop_calls.append(self._idx)
                self._hang.set()
                for t in self._tasks:
                    t.cancel()

        def _listener_factory(_acc):
            nonlocal listener_calls
            listener_calls += 1
            return HangingPartialListener(listener_calls)

        bridge = PlayerokBridge(
            "tok_live_01234567890123456789",
            poll_delay=2.0,
            account_factory=lambda **_kw: fake_acc,
            listener_factory=_listener_factory,
        )

        async def _noop(_payload):
            return

        orig_sleep = asyncio.sleep

        async def _yield_sleep(_seconds: float) -> None:
            await orig_sleep(0.01)

        with patch("playerok_listener.asyncio.sleep", side_effect=_yield_sleep):
            task = asyncio.create_task(bridge.run(_noop, _noop))
            await asyncio.wait_for(reconnected.wait(), timeout=3.0)
            await bridge.close()
            await asyncio.wait_for(task, timeout=2.0)

        self.assertGreaterEqual(listener_calls, 2)
        self.assertIn(1, stop_calls)

    async def test_playerok_resolves_missing_chat_id_for_deal_message_and_history(self) -> None:
        bridge = PlayerokBridge("tok")
        bridge.account_id = "seller-1"
        bridge._connected = True
        bridge._account = SimpleNamespace(
            deals=SimpleNamespace(
                get=AsyncMock(
                    return_value=SimpleNamespace(
                        id="deal-no-chat",
                        chat_id="resolved-chat-deal",
                    )
                )
            ),
            chats=SimpleNamespace(
                search=AsyncMock(
                    return_value=SimpleNamespace(
                        items=[
                            SimpleNamespace(
                                id="resolved-chat-msg",
                                last_message=SimpleNamespace(
                                    id="msg-no-chat",
                                    text="Здравствуйте",
                                    user=SimpleNamespace(id="buyer-99", username="Kingbv"),
                                ),
                            )
                        ]
                    )
                ),
                messages=AsyncMock(
                    return_value=SimpleNamespace(
                        items=[
                            SimpleNamespace(
                                id="m2",
                                text="Здравствуйте",
                                is_system=False,
                                user=SimpleNamespace(id="buyer-99", username="Kingbv"),
                            ),
                            SimpleNamespace(
                                id="m1",
                                text="{{ITEM_PAID}}",
                                is_system=True,
                                user=None,
                            ),
                        ]
                    )
                ),
            ),
        )

        orders: list[dict] = []
        msgs: list[dict] = []

        async def _on_order(p):
            orders.append(p)

        async def _on_msg(p):
            msgs.append(p)

        await bridge._handle_event(
            SimpleNamespace(
                type=EventType.NEW_DEAL.value,
                deal=SimpleNamespace(
                    id="deal-no-chat",
                    direction=ItemDealDirection.OUT.value,
                    status=ItemDealStatus.PAID.value,
                    user=SimpleNamespace(id="buyer-99", username="Kingbv"),
                    item=SimpleNamespace(name="Perplexity Pro 1 месяц", price=149.0),
                    chat_id=None,
                ),
            ),
            on_new_order=_on_order,
            on_buyer_message=_on_msg,
            on_order_status_changed=None,
        )
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["chat_id"], "resolved-chat-deal")

        await bridge._handle_event(
            SimpleNamespace(
                type=EventType.NEW_MESSAGE.value,
                message=SimpleNamespace(
                    id="msg-no-chat",
                    text="Здравствуйте",
                    is_system=False,
                    chat_id=None,
                    deal=None,
                    user=SimpleNamespace(id="buyer-99", username="Kingbv"),
                ),
            ),
            on_new_order=_on_order,
            on_buyer_message=_on_msg,
            on_order_status_changed=None,
        )
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["chat_id"], "resolved-chat-msg")
        self.assertEqual(msgs[0]["author"], "Kingbv")

        hist = await bridge.get_chat_history("resolved-chat-msg", limit=5)
        self.assertEqual(
            hist,
            [
                {"role": "system_order", "author": "Playerok", "text": "{{ITEM_PAID}}"},
                {"role": "buyer", "author": "Kingbv", "text": "Здравствуйте"},
            ],
        )

    async def test_playerok_history_finds_old_confirmed_deal_and_propagates_failure(self) -> None:
        bridge = PlayerokBridge("tok")
        bridge._connected = True
        latest = SimpleNamespace(items=[SimpleNamespace(text="Здравствуйте")],
                                 has_next_page=True, end_cursor="older")
        messages = AsyncMock()
        bridge._account = SimpleNamespace(chats=SimpleNamespace(messages=messages))
        for evidence in (
            SimpleNamespace(text="{{DEAL_CONFIRMED}}"),
            SimpleNamespace(text="Спасибо", deal=SimpleNamespace(status=ItemDealStatus.SENT)),
        ):
            messages.side_effect = [latest, SimpleNamespace(items=[evidence])]
            history = await bridge.get_chat_history("chat", limit=1)
            self.assertEqual([m["role"] for m in history], ["system_order", "buyer"])
            self.assertEqual(history[1]["text"], "Здравствуйте")
            self.assertEqual(messages.await_args.kwargs["after"], "older")
        messages.side_effect = [latest, TimeoutError()]
        with self.assertRaises(TimeoutError):
            await bridge.get_chat_history("chat")

    async def test_history_checks_chat_deals_without_message_markers(self) -> None:
        bridge = PlayerokBridge("tok")
        bridge._connected = True
        chats = SimpleNamespace(
            messages=AsyncMock(return_value=SimpleNamespace(items=[SimpleNamespace(text="Привет")])),
            get=AsyncMock(),
        )
        bridge._account = SimpleNamespace(chats=chats)
        sale = SimpleNamespace(direction=ItemDealDirection.OUT, status=ItemDealStatus.CONFIRMED)
        purchase = SimpleNamespace(direction=ItemDealDirection.IN, status=ItemDealStatus.PAID)
        for active, deals, roles in (
            (None, [], ["buyer"]),
            (purchase, [], ["system_purchase", "buyer"]),
            (None, [sale], ["system_order", "buyer"]),
            (None, [sale, purchase], ["system_purchase", "buyer"]),
        ):
            with self.subTest(active=active, deals=deals):
                chats.get.return_value = SimpleNamespace(active_deal=active, deals=deals)
                history = await bridge.get_chat_history("chat")
                self.assertEqual([m["role"] for m in history], roles)
                chats.get.assert_awaited_with("chat")
        chats.get.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await bridge.get_chat_history("chat")

    async def test_playerok_filters_deal_markers_support_and_detects_own_purchase(self) -> None:
        bridge = PlayerokBridge("tok")
        bridge.account_id = "seller-1"
        bridge._connected = True
        bridge._account = SimpleNamespace(
            chats=SimpleNamespace(
                messages=AsyncMock(
                    return_value=SimpleNamespace(
                        items=[
                            SimpleNamespace(
                                id="m3",
                                text="{{DEAL_CONFIRMED}}",
                                is_system=False,
                                deal=SimpleNamespace(id="d-in", direction=ItemDealDirection.IN.value),
                                user=SimpleNamespace(id="other-seller", username="SellerX"),
                            ),
                            SimpleNamespace(
                                id="m2",
                                text="Спасибо!",
                                is_system=False,
                                deal=None,
                                user=SimpleNamespace(id="other-seller", username="SellerX"),
                            ),
                        ]
                    )
                )
            )
        )
        hist = await bridge.get_chat_history("chat-in-1", limit=5)
        self.assertTrue(any(item.get("role") == "system_purchase" for item in hist))
        self.assertFalse(
            any("DEAL_CONFIRMED" in item.get("text", "") for item in hist if item.get("role") in ("buyer", "seller"))
        )

        buyer_msgs: list[dict] = []
        purchase_events: list[dict] = []

        async def _on_msg(p):
            buyer_msgs.append(p)

        async def _on_purchase(p):
            purchase_events.append(p)

        # Marker with IN deal triggers on_purchase_chat and does not trigger on_buyer_message
        await bridge._handle_event(
            SimpleNamespace(
                type=EventType.NEW_MESSAGE.value,
                message=SimpleNamespace(
                    id="ev1",
                    text="{{ITEM_SENT}}",
                    is_system=False,
                    chat_id="chat-in-1",
                    deal=SimpleNamespace(id="d-in", direction=ItemDealDirection.IN.value),
                    user=SimpleNamespace(id="other-seller", username="SellerX"),
                ),
            ),
            on_new_order=AsyncMock(),
            on_buyer_message=_on_msg,
            on_order_status_changed=None,
            on_purchase_chat=_on_purchase,
        )
        self.assertEqual(len(purchase_events), 1)
        self.assertEqual(len(buyer_msgs), 0)

        # Official support/moderation bot is skipped
        await bridge._handle_event(
            SimpleNamespace(
                type=EventType.NEW_MESSAGE.value,
                message=SimpleNamespace(
                    id="ev2",
                    text="Ваш товар заблокирован.",
                    is_system=False,
                    chat_id="chat-sup-1",
                    deal=None,
                    user=SimpleNamespace(id="sup-1", username="Василий Ю."),
                ),
            ),
            on_new_order=AsyncMock(),
            on_buyer_message=_on_msg,
            on_order_status_changed=None,
        )
        self.assertEqual(len(buyer_msgs), 0)

    async def test_auto_republish_playerok_lot_respects_enabled_and_publishes(self) -> None:
        from afk_service import (
            auto_republish_playerok_lot,
            format_playerok_republish_status,
        )

        prods = [
            {
                "alias": "duolingo_super_1m",
                "enabled": True,
                "mode": "shared",
                "playerok_lot": {"title": "Duolingo Super"},
            },
            {
                "alias": "disabled_item",
                "enabled": False,
                "mode": "stock",
                "playerok_lot": {"title": "Disabled"},
            },
        ]
        fake_afk = SimpleNamespace(
            afk_products=prods,
            reload_products=lambda: prods,
        )
        fake_plk = SimpleNamespace(
            is_connected=True,
            publish_lot_by_alias=AsyncMock(return_value={"ok": True, "action": "created", "item_id": "new-duo-1"}),
        )

        res_ok = await auto_republish_playerok_lot(
            alias="duolingo_super_1m",
            afk_service=fake_afk,
            playerok_bridge=fake_plk,
            delay_s=0.0,
        )
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["item_id"], "new-duo-1")
        fake_plk.publish_lot_by_alias.assert_awaited_once_with(
            "duolingo_super_1m",
            prods,
            is_afk=True,
            priority="free",
        )
        self.assertIn("перевыставлен", format_playerok_republish_status(res_ok))

        fake_plk.publish_lot_by_alias.reset_mock()
        res_skip = await auto_republish_playerok_lot(
            alias="disabled_item",
            afk_service=fake_afk,
            playerok_bridge=fake_plk,
            delay_s=0.0,
        )
        self.assertTrue(res_skip["skipped"])
        fake_plk.publish_lot_by_alias.assert_not_awaited()
        self.assertEqual(format_playerok_republish_status(res_skip), "")
