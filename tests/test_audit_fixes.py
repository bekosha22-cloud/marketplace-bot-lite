import tempfile
import rust_round56 as rust
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from ai_reply import (
    _COOLDOWN_GEMINI_KEYS,
    _DEAD_GEMINI_KEYS,
    _call_gemini_sync,
    generate_ai_stall_reply,
    sanitize_ai_reply,
)
from auto_reply import _playerok_history_guard
from bot import _parse_bool
from config import Config, load_afk_products, load_products, save_afk_products
from confirm_reminder import (
    _bridge_for_market,
    run_confirm_reminder_cycle,
    set_reminder_setting,
)
from db import OrderDB
from gemini_3m_client import Gemini3MClient, Gemini3MError
from id_parser import parse_g3m_credentials
from order_service import OrderService
from playerok_listener import (
    EventType,
    ItemDealDirection,
    ItemDealStatus,
    PlayerokBridge,
)
from shop2topup_client import Shop2TopupError, _parse_retry_after
from tg_views import join_lines_bounded
from twitch_gql import TwitchGQLClient, TwitchStreamInfo


class TestAuditFixes(unittest.IsolatedAsyncioTestCase):
    def test_db_immediate_release_by_ids_and_order_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "audit.db")
            db.add_afk_stock_items("duo", ["item1", "item2"])
            with db._connect(immediate=True) as conn:
                rows = conn.execute("SELECT id FROM afk_stock_items ORDER BY id").fetchall()
                id1, id2 = int(rows[0]["id"]), int(rows[1]["id"])
                conn.execute(
                    "UPDATE afk_stock_items SET status='delivered', delivered_ref='REF1' WHERE id IN (?, ?)",
                    (id1, id2),
                )
            released = db.release_afk_stock_items_by_ids([id1])
            self.assertEqual(released, 1)
            self.assertEqual(db.count_afk_stock("duo")["duo"], 1)

            db.create_or_get_afk_delivery(
                external_ref="PLK-1",
                marketplace="playerok",
                chat_id="chat-77",
                buyer_username="buyer1",
                lot_description="Duolingo Super",
                product_alias="duo",
                product_name="Duolingo Super",
                mode="stock",
                quantity=1,
                sale_price_rub=90.0,
                status="sent",
            )
            ctx = db.get_latest_order_context_for_chat("chat-77")
            self.assertIn("Duolingo Super", ctx)
            self.assertIn("90 ₽", ctx)

    def test_atomic_save_afk_products(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "afk.json"
            save_afk_products([{"alias": "a1", "name": "Test"}], p)
            loaded = load_afk_products(p)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["alias"], "a1")

    def test_parse_g3m_credentials_stop_words(self) -> None:
        res1 = parse_g3m_credentials("почта: test@gmail.com\nпароль: что это?")
        self.assertEqual(res1.get("email"), "test@gmail.com")
        self.assertNotIn("password", res1)

        res2 = parse_g3m_credentials("test@gmail.com\nнужен?", existing={"email": "test@gmail.com"})
        self.assertNotIn("password", res2)

        res3 = parse_g3m_credentials("test@gmail.com\nMyStrongPass123")
        self.assertEqual(res3.get("password"), "MyStrongPass123")

    def test_parse_bool_and_join_lines_bounded(self) -> None:
        self.assertFalse(_parse_bool("0", True))
        self.assertTrue(_parse_bool("1", False))
        self.assertFalse(_parse_bool("false", True))

        lines = ["<b>line1</b>", "<b>line2</b>", "<b>line3</b>"]
        bounded = join_lines_bounded(lines, limit=18)
        self.assertIn("<b>line1</b>", bounded)
        self.assertNotIn("<b>line2", bounded)

    def test_sanitize_ai_reply_and_dead_keys(self) -> None:
        raw = "Пиши @myhandle или https://evil.com/pay\n```python\nprint(1)"
        cleaned = sanitize_ai_reply(raw)
        self.assertNotIn("@myhandle", cleaned)
        self.assertNotIn("https://evil.com", cleaned)
        self.assertNotIn("print(1)", cleaned)

        email_kept = sanitize_ai_reply("Почта test@gmail.com готова")
        self.assertIn("test@gmail.com", email_kept)

        _DEAD_GEMINI_KEYS.discard("dead-k1")
        calls: list[str] = []

        def fake_factory(key: str):
            calls.append(key)
            if key == "dead-k1":
                def _fail(**_kw):
                    raise RuntimeError("401 API_KEY_INVALID")
                return SimpleNamespace(models=SimpleNamespace(generate_content=_fail))
            def _ok(**_kw):
                return SimpleNamespace(text='{"action":"reply","reply":"Ок!","reason":"ok"}')
            return SimpleNamespace(models=SimpleNamespace(generate_content=_ok))

        try:
            r1 = _call_gemini_sync(
                api_keys=("dead-k1", "good-k2"),
                model="gemini-3.5-flash-lite",
                system_instruction="sys",
                user_prompt="hi",
                client_factory=fake_factory,
            )
            self.assertTrue(r1["ok"])
            self.assertIn("dead-k1", _DEAD_GEMINI_KEYS)
            calls.clear()
            r2 = _call_gemini_sync(
                api_keys=("dead-k1", "good-k2"),
                model="gemini-3.5-flash-lite",
                system_instruction="sys",
                user_prompt="hi2",
                client_factory=fake_factory,
            )
            self.assertTrue(r2["ok"])
            self.assertEqual(calls, ["good-k2"])
        finally:
            _DEAD_GEMINI_KEYS.discard("dead-k1")

    async def test_stall_reply_preserves_playerok_guard_skip(self) -> None:
        res = await generate_ai_stall_reply(
            api_keys=("k1",),
            marketplace="playerok",
            msg_text="Где заказ?",
            history=None,
        )
        self.assertEqual(res.get("reply"), "")
        self.assertEqual(res.get("skipped_reason"), "history_error")

    async def test_confirm_reminder_guards_and_bridge_routing(self) -> None:
        fp_main = SimpleNamespace(name="main")
        plk = SimpleNamespace(name="plk")
        self.assertIsNone(_bridge_for_market("funpay:unknown_sub", fp_main, plk, {"funpay": fp_main}))
        self.assertIs(_bridge_for_market("funpay", fp_main, plk, {}), fp_main)

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "rem.db")
            set_reminder_setting(db, "enabled", False)
            cfg = SimpleNamespace()
            res = await run_confirm_reminder_cycle(db, cfg, fp_main, plk, dry_run=True)
            self.assertTrue(res.get("disabled"))

    def test_complete_pending_manually_blocks_processing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "ord.db")
            cfg = SimpleNamespace(usdt_rub_rate=87.0, s2t_auto_buy=True)
            svc = OrderService(db=db, config=cfg, products=[])
            rec, _ = db.create_or_get_pending(
                external_ref="PLK-PROC-1",
                marketplace="playerok",
                chat_id="c1",
                buyer_username="u1",
                lot_description="Gemini",
                quantity=1,
                sale_price_rub=377.0,
                product_alias="gemini_3m",
                item_id=0,
                item_name="Gemini",
                required_fields=["email"],
                state="processing",
            )
            res = svc.complete_pending_manually(int(rec["id"]))
            self.assertFalse(res["ok"])
            self.assertIn("выполняется в API", res["error"])

    def test_retry_after_and_gemini_non_dict_json(self) -> None:
        self.assertEqual(_parse_retry_after("12"), 12)
        self.assertGreaterEqual(_parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", default=7), 1)
        client = Gemini3MClient()
        with self.assertRaises(Gemini3MError):
            # Verify non-dict JSON handling helper via direct mock
            import urllib.request
            orig = urllib.request.urlopen

            class _FakeResp:
                status = 200
                def read(self):
                    return b"[1, 2, 3]"
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            urllib.request.urlopen = lambda req, timeout=25: _FakeResp()
            try:
                client.get_balance("G3M-TEST")
            finally:
                urllib.request.urlopen = orig

    async def test_playerok_out_deal_and_system_order_do_not_mark_purchase(self) -> None:
        bridge = PlayerokBridge("plk_tok_12345678901234567890")
        bridge._connected = True
        bridge.account_id = "seller-1"
        bridge._resolve_deal_chat_id = AsyncMock(return_value="chat-out-1")
        bridge._resolve_message_chat_id = AsyncMock(return_value="chat-out-1")

        purchases: list[dict] = []
        orders: list[dict] = []

        async def _on_purchase(p):
            purchases.append(p)

        async def _on_new_order(p):
            orders.append(p)

        await bridge._handle_event(
            SimpleNamespace(
                type=EventType.NEW_DEAL.value,
                deal=SimpleNamespace(
                    id="deal-out-1",
                    direction=ItemDealDirection.OUT.value,
                    status=ItemDealStatus.PAID.value,
                    user=SimpleNamespace(username="buyer1"),
                    item=SimpleNamespace(name="Gemini Pro", price=449.0),
                    transaction=None,
                    comment_from_buyer="test@gmail.com",
                ),
            ),
            on_new_order=_on_new_order,
            on_buyer_message=AsyncMock(),
            on_order_status_changed=None,
            on_purchase_chat=_on_purchase,
        )
        self.assertEqual(len(orders), 1)
        self.assertEqual(purchases, [])

        await bridge._handle_event(
            SimpleNamespace(
                type=EventType.NEW_MESSAGE.value,
                message=SimpleNamespace(
                    id="msg-out-1",
                    text="{{ITEM_PAID}}",
                    is_system=False,
                    chat_id="chat-out-1",
                    deal=SimpleNamespace(id="deal-out-1", direction=ItemDealDirection.OUT.value),
                    user=SimpleNamespace(id="buyer-id", username="buyer1"),
                ),
            ),
            on_new_order=AsyncMock(),
            on_buyer_message=AsyncMock(),
            on_order_status_changed=None,
            on_purchase_chat=_on_purchase,
        )
        self.assertEqual(purchases, [])

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "guard.db")
            plk_bridge = SimpleNamespace(
                get_chat_history=AsyncMock(
                    return_value=[{"role": "system_order", "author": "Playerok", "text": "{{ITEM_PAID}}"}]
                )
            )
            _, reason = await _playerok_history_guard(
                db, plk_bridge, "chat-out-1", "playerok:chat-out-1", 1000.0, allow_order_chat=False
            )
            self.assertEqual(reason, "active_order_chat")
            state = db.get_chat_reply_state("playerok:chat-out-1")
            self.assertIsNone((state or {}).get("last_purchase_at"))

    def test_g3m_timeout_preserves_idempotency_key_and_retries_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "g3m_timeout.db")
            cfg = Config(
                s2t_api_key="",
                funpay_golden_key="",
                usdt_rub_rate=87.0,
                dry_run=False,
                telegram_bot_token="",
                telegram_admin_id=0,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=10000.0,
            )

            submitted_keys: list[str] = []

            class _FlakyG3M:
                def __init__(self) -> None:
                    self.attempt = 0

                def submit_task(self, cdk: str, **kwargs):
                    self.attempt += 1
                    submitted_keys.append(kwargs["idempotency_key"])
                    if self.attempt == 1:
                        raise TimeoutError("read timed out")
                    return {
                        "task": {
                            "task_id": 555,
                            "status": "pending",
                            "queue_position": 2,
                            "queue_total": 10,
                            "remaining_uses": 4,
                        }
                    }

                def get_task(self, cdk: str, task_id: str):
                    return {"task": {"task_id": task_id, "status": "pending", "queue_position": 2, "queue_total": 10}}

            g3m = _FlakyG3M()
            service = OrderService(db, cfg, load_products(), g3m_client_factory=lambda: g3m)
            db.set_setting("g3m_cdk", "G3M-TEST-CDK-1111")
            p, _ = service.create_incoming_order(
                external_ref="FP-G3M-TMO",
                marketplace="funpay",
                chat_id="c-tmo",
                buyer_username="alice",
                lot_description="Gemini Pro 3 месяца",
                sale_price_rub=499.0,
            )
            service.apply_buyer_text(p["id"], "alice@gmail.com\nPass123!\n12345678 87654321")
            service.apply_buyer_text(p["id"], "Да")

            res = service.execute_gemini_3m_order(p["id"])
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("outcome_unknown"))
            mid_pending = db.get_pending(p["id"])
            assert mid_pending is not None
            self.assertEqual(mid_pending["state"], "processing")
            first_key = mid_pending["requirements"].get("g3m_idempotency_key")
            self.assertTrue(first_key)

            poll_res = service.poll_processing_order(p["id"])
            self.assertFalse(poll_res["done"])
            self.assertEqual(submitted_keys, [first_key, first_key])
            after_pending = db.get_pending(p["id"])
            assert after_pending is not None
            self.assertEqual(after_pending["requirements"].get("g3m_task_id"), "555")

    def test_s2t_404_transitions_processing_to_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "s2t_404.db")
            cfg = SimpleNamespace(usdt_rub_rate=87.0, s2t_auto_buy=True, dry_run=False, withdraw_batch_rub=10000.0)
            fake_s2t = SimpleNamespace(
                get_order=lambda oid: (_ for _ in ()).throw(
                    Shop2TopupError(404, "ORDER_NOT_FOUND", "Order not found")
                )
            )
            service = OrderService(db, cfg, load_products(), client_factory=lambda: fake_s2t)
            p, _ = db.create_or_get_pending(
                external_ref="FP-404-1",
                marketplace="funpay",
                chat_id="c-404",
                buyer_username="bob",
                lot_description="MLBB",
                quantity=1,
                sale_price_rub=200.0,
                product_alias="mlbb_86",
                item_id=101,
                item_name="86 Diamonds",
                required_fields=["player_id", "zone_id"],
                state="ready",
            )
            db.save_intent(
                order_id="s2t-missing-404",
                external_ref="FP-404-1",
                marketplace="funpay",
                item_id=101,
                item_name="86 Diamonds",
                quantity=1,
                requirements={"player_id": "1", "zone_id": "2"},
                unit_cost_usd=1.0,
                usdt_rub_rate=87.0,
                sale_price_rub=200.0,
                net_payout_rub=180.0,
                profit_rub=93.0,
                pending_id=p["id"],
            )
            db.update_pending(p["id"], s2t_order_id="s2t-missing-404")

            res1 = service.poll_processing_order(p["id"])
            self.assertFalse(res1["ok"])
            self.assertFalse(res1["done"])
            self.assertEqual(res1["status"], "processing")

            res2 = service.poll_processing_order(p["id"])
            self.assertFalse(res2["ok"])
            self.assertTrue(res2["done"])
            self.assertEqual(res2["status"], "not_found")
            updated = db.get_pending(p["id"])
            assert updated is not None
            self.assertEqual(updated["state"], "error")

    def test_ai_403_uses_cooldown_instead_of_permanent_dead_keys(self) -> None:
        key = "temp-403-k1"
        _DEAD_GEMINI_KEYS.discard(key)
        _COOLDOWN_GEMINI_KEYS.pop(key, None)

        def fake_factory(_k: str):
            def _fail(**_kw):
                raise RuntimeError("403 PERMISSION_DENIED")
            return SimpleNamespace(models=SimpleNamespace(generate_content=_fail))

        try:
            res = _call_gemini_sync(
                api_keys=(key,),
                model="gemini-3.5-flash-lite",
                system_instruction="sys",
                user_prompt="hi",
                client_factory=fake_factory,
            )
            self.assertFalse(res["ok"])
            self.assertNotIn(key, _DEAD_GEMINI_KEYS)
            self.assertIn(key, _COOLDOWN_GEMINI_KEYS)
        finally:
            _DEAD_GEMINI_KEYS.discard(key)
            _COOLDOWN_GEMINI_KEYS.pop(key, None)

    async def test_dumping_callback_data_fits_64_bytes_for_long_twitch_alias(self) -> None:
        from unittest.mock import patch

        from aiogram import Bot, Dispatcher, Router
        from aiogram.client.session.base import BaseSession
        from aiogram.methods import EditMessageText
        from aiogram.types import CallbackQuery, Update, User

        from tg_handlers.dumping import register_dumping_handlers

        class _CapSession(BaseSession):
            def __init__(self) -> None:
                super().__init__()
                self.calls: list = []

            async def make_request(self, bot, method, timeout=None):
                self.calls.append(method)
                return True

            async def stream_content(self, *args, **kwargs):
                return
                yield b""

            async def close(self) -> None:
                return None

        long_alias = "twitch_drops_" + "x" * 35  # 48 chars
        self.assertEqual(len(long_alias), 48)
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "dmp_cb.db")
            cfg = Config(
                s2t_api_key="",
                funpay_golden_key="",
                usdt_rub_rate=87.0,
                dry_run=True,
                telegram_bot_token="123:abc",
                telegram_admin_id=777,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=10000.0,
            )
            sess = _CapSession()
            bot = Bot("123:abc", session=sess)
            dp = Dispatcher()
            r = Router()
            register_dumping_handlers(
                r,
                db=db,
                config=cfg,
                funpay_bridge=SimpleNamespace(is_connected=False),
                fp_bridges={},
                playerok_bridge=None,
            )
            dp.include_router(r)

            fake_rule = {
                "marketplace": "playerok",
                "alias": long_alias,
                "name": "Long Twitch Lot",
                "enabled": True,
                "min_price_rub": 100.0,
                "max_price_rub": 300.0,
                "target_price_rub": 200.0,
                "match_keywords": ["rust"],
                "exclude_keywords": [],
            }
            cb_upd = Update(
                update_id=1,
                callback_query=CallbackQuery(
                    id="cb-1",
                    from_user=User(id=777, is_bot=False, first_name="A"),
                    chat_instance="ci",
                    data="dmp:lots",
                    message={"message_id": 10, "date": 1700000000, "chat": {"id": 777, "type": "private"}},
                ),
            )
            with patch("tg_handlers.dumping.build_lot_rules", return_value=[fake_rule]):
                await dp.feed_update(bot, cb_upd)
                edits = [c for c in sess.calls if isinstance(c, EditMessageText)]
                self.assertTrue(edits)
                btn_data = edits[-1].reply_markup.inline_keyboard[0][0].callback_data
                self.assertLessEqual(len(btn_data.encode("utf-8")), 64)

                detail_upd = Update(
                    update_id=2,
                    callback_query=CallbackQuery(
                        id="cb-2",
                        from_user=User(id=777, is_bot=False, first_name="A"),
                        chat_instance="ci",
                        data=btn_data,
                        message={"message_id": 10, "date": 1700000000, "chat": {"id": 777, "type": "private"}},
                    ),
                )
                await dp.feed_update(bot, detail_upd)
                edits = [c for c in sess.calls if isinstance(c, EditMessageText)]
                for row in edits[-1].reply_markup.inline_keyboard:
                    for btn in row:
                        self.assertLessEqual(len((btn.callback_data or "").encode("utf-8")), 64)

    async def test_twitch_heartbeat_heads_all_chunks(self) -> None:
        head_calls: list[str] = []

        class _FakeResp:
            def __init__(self, status: int, text_data: str = "") -> None:
                self.status = status
                self._text = text_data

            async def text(self) -> str:
                return self._text

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _FakeSession:
            closed = False

            def get(self, url: str, **_kw):
                return _FakeResp(
                    200,
                    "#EXTM3U\nhttps://edge.ttvnw.net/seg1.ts\nhttps://edge.ttvnw.net/seg2.ts\nhttps://edge.ttvnw.net/seg3.ts\n",
                )

            def head(self, url: str, **_kw):
                head_calls.append(url)
                return _FakeResp(200)

        client = TwitchGQLClient("tok_hb", session=_FakeSession())
        client._hls_cache["chan1"] = "https://edge.ttvnw.net/low.m3u8"
        stream = TwitchStreamInfo(
            channel_id="1",
            channel_login="chan1",
            display_name="Chan1",
            broadcast_id="b1",
            game_id="g1",
            game_name="Rust",
            viewers_count=100,
            title="Drops",
        )
        ok = await client.send_watch_heartbeat(stream)
        self.assertTrue(ok)
        self.assertEqual(
            head_calls,
            [
                "https://edge.ttvnw.net/seg1.ts",
                "https://edge.ttvnw.net/seg2.ts",
                "https://edge.ttvnw.net/seg3.ts",
            ],
        )

    async def test_twitch_heartbeat_clears_cache_on_segment_403_or_json_error(self) -> None:
        class _FakeResp:
            def __init__(self, status: int, text_data: str = "") -> None:
                self.status = status
                self._text = text_data

            async def text(self) -> str:
                return self._text

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _FailSegSession:
            closed = False

            def get(self, url: str, **_kw):
                return _FakeResp(200, "#EXTM3U\nhttps://edge.ttvnw.net/seg1.ts\n")

            def head(self, url: str, **_kw):
                return _FakeResp(403)

        stream = TwitchStreamInfo("1", "chan1", "Chan1", "b1", "g1", "Rust", 100, "Drops")
        client1 = TwitchGQLClient("tok1", session=_FailSegSession())
        client1._hls_cache["chan1"] = "https://edge.ttvnw.net/low.m3u8"
        self.assertFalse(await client1.send_watch_heartbeat(stream))
        self.assertNotIn("chan1", client1._hls_cache)

        class _JsonErrSession:
            closed = False

            def get(self, url: str, **_kw):
                return _FakeResp(200, '[{"type":"error","error":"offline"}]')

        client2 = TwitchGQLClient("tok2", session=_JsonErrSession())
        client2._hls_cache["chan1"] = "https://edge.ttvnw.net/low.m3u8"
        self.assertFalse(await client2.send_watch_heartbeat(stream))
        self.assertNotIn("chan1", client2._hls_cache)

    async def test_auto_mode_replies_to_close_and_stalls_only_on_draft(self) -> None:
        from auto_reply import (
            maybe_handle_pre_order_reply,
            set_auto_reply_ai_enabled,
            set_auto_reply_ai_mode,
            set_auto_reply_enabled,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "auto_stall.db")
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
                ai_api_keys=("k1",),
            )
            set_auto_reply_enabled(db, cfg, True)
            set_auto_reply_ai_enabled(db, True)
            set_auto_reply_ai_mode(db, "auto")

            bridge = SimpleNamespace(
                send_chat_message=AsyncMock(return_value=True),
                get_chat_history=AsyncMock(return_value=[]),
            )
            res_close = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="close-1",
                msg_text="Сколько стоит Gemini на 3 месяца?",
                ai_generator=AsyncMock(
                    return_value={"ok": True, "action": "reply", "reply": "499 ₽, можете оформлять заказ!", "reason": "ok"}
                ),
            )
            self.assertTrue(res_close["replied"])
            bridge.send_chat_message.assert_awaited_once()

            res_draft = await maybe_handle_pre_order_reply(
                db=db,
                config=cfg,
                bridge=bridge,
                marketplace="funpay",
                chat_id="draft-1",
                msg_text="Сделаешь сложного бота под ключ со скидкой?",
                ai_generator=AsyncMock(
                    return_value={"ok": True, "action": "draft", "reply": "Уточните детали ТЗ.", "reason": "нужна оценка"}
                ),
            )
            self.assertFalse(res_draft["replied"])
            self.assertEqual(res_draft["skipped_reason"], "ai_draft")
            self.assertTrue(res_draft["stall_enabled"])

    def test_setup_logging_writes_rotating_bot_log(self) -> None:
        import logging

        from tg_bot import setup_logging

        with tempfile.TemporaryDirectory() as tmpdir:
            log_file = Path(tmpdir) / "logs" / "bot.log"
            created = setup_logging(log_file)
            try:
                logging.getLogger("test_setup_logging").info("hello_bot_log_marker")
                for h in logging.getLogger().handlers:
                    h.flush()
                self.assertEqual(created, log_file)
                self.assertTrue(log_file.exists())
                self.assertIn("hello_bot_log_marker", log_file.read_text(encoding="utf-8"))
            finally:
                root = logging.getLogger()
                for h in list(root.handlers):
                    root.removeHandler(h)
                    h.close()
                logging.basicConfig(level=logging.WARNING, force=True)

    async def test_afk_upsell_for_guides_and_drops_guards_and_cooldown(self) -> None:
        from afk_service import (
            AfkDeliveryService,
            format_afk_upsell_message,
            maybe_send_afk_upsell,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "upsell.db")
            cfg = Config(
                s2t_api_key="",
                funpay_golden_key="",
                usdt_rub_rate=87.0,
                dry_run=False,
                telegram_bot_token="",
                telegram_admin_id=0,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=10000.0,
                afk_enabled=True,
            )
            products = [
                {
                    "alias": "guide_fps_boost_pc",
                    "enabled": True,
                    "mode": "shared",
                    "name": "Оптимизация FPS",
                    "keywords": ["буст fps"],
                    "delivery_text": "гайд",
                    "funpay_lot": {"auto_delivery": True},
                },
                {
                    "alias": "guide_ping_boost",
                    "enabled": True,
                    "mode": "shared",
                    "name": "Снизить пинг",
                    "keywords": ["понизить высокий пинг"],
                    "delivery_text": "гайд",
                    "funpay_lot": {"auto_delivery": True},
                },
                {
                    "alias": "steam_profile_design",
                    "enabled": True,
                    "mode": "shared",
                    "name": "Оформление профиля Steam",
                    "keywords": ["оформление профиля steam"],
                    "delivery_text": "ТЗ?",
                },
            ]
            svc = AfkDeliveryService(db, cfg, products)
            bridge = SimpleNamespace(is_connected=True, send_chat_message=AsyncMock(return_value=True))
            ts_map: dict[str, float] = {}

            # Native auto_delivery guide -> sends upsell once, does NOT touch seller_reply_at
            prep_guide = svc.prepare_delivery(
                external_ref="FP-GUIDE-1",
                marketplace="funpay",
                chat_id="fp-chat-1",
                buyer_username="Buyer1",
                lot_description="Буст FPS",
                sale_price_rub=1.2,
            )
            res1 = await maybe_send_afk_upsell(
                afk_res=prep_guide,
                bridge=bridge,
                market="funpay",
                config=cfg,
                db=db,
                upsell_sent_ts=ts_map,
                now_mono=100.0,
                delay_s=0.0,
            )
            self.assertTrue(res1["sent"])
            self.assertEqual(bridge.send_chat_message.await_count, 1)
            self.assertIn("15%", bridge.send_chat_message.await_args.args[1])
            state = db.get_chat_reply_state("funpay:fp-chat-1")
            self.assertIsNone(state)

            # Second guide in same chat hits cooldown -> skipped
            prep_ping = svc.prepare_delivery(
                external_ref="FP-GUIDE-2",
                marketplace="funpay",
                chat_id="fp-chat-1",
                buyer_username="Buyer1",
                lot_description="Понизить высокий пинг",
                sale_price_rub=1.2,
            )
            res2 = await maybe_send_afk_upsell(
                afk_res=prep_ping,
                bridge=bridge,
                market="funpay",
                config=cfg,
                db=db,
                upsell_sent_ts=ts_map,
                now_mono=120.0,
                delay_s=0.0,
            )
            self.assertFalse(res2["sent"])
            self.assertEqual(res2["reason"], "cooldown")

            # Custom services are never upsold
            self.assertEqual(format_afk_upsell_message("steam_profile_design"), "")
            self.assertIn("15%", format_afk_upsell_message("twitch_drops_rust"))

            # Send failure rolls back cooldown reservation
            fail_bridge = SimpleNamespace(is_connected=True, send_chat_message=AsyncMock(return_value=False))
            prep_fail = svc.prepare_delivery(
                external_ref="FP-GUIDE-3",
                marketplace="funpay",
                chat_id="fp-chat-fail",
                buyer_username="Buyer2",
                lot_description="Буст FPS",
                sale_price_rub=1.2,
            )
            res_fail = await maybe_send_afk_upsell(
                afk_res=prep_fail,
                bridge=fail_bridge,
                market="funpay",
                config=cfg,
                db=db,
                upsell_sent_ts=ts_map,
                now_mono=200.0,
                delay_s=0.0,
            )
            self.assertFalse(res_fail["sent"])
            self.assertNotIn("funpay:fp-chat-fail", ts_map)

    async def test_twitch_zero_minute_sub_campaign_does_not_block_promote(self) -> None:
        from datetime import datetime, timedelta, timezone

        from twitch_farmer import TwitchFarmService, is_watchable_campaign
        from twitch_gql import TwitchCampaignInfo, TwitchDropItem

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tw_zero.db")
            afk_file = Path(tmpdir) / "afk_products.json"
            afk_file.write_text("[]", encoding="utf-8")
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
            now = datetime.now(timezone.utc)
            st = (now - timedelta(hours=1)).isoformat()
            en = (now + timedelta(days=5)).isoformat()
            rivals = TwitchCampaignInfo(
                campaign_id="camp_rivals",
                name="Rivals",
                game_id="1",
                game_name="Rust",
                game_slug="rust",
                status="ACTIVE",
                starts_at=st,
                ends_at=en,
                is_account_connected=False,
                drops=[
                    TwitchDropItem(
                        drop_id=f"d{i}",
                        name=name,
                        required_minutes=60,
                        current_minutes=60,
                        starts_at=st,
                        ends_at=en,
                        is_claimed=True,
                        claim_id=None,
                    ) for i, name in enumerate(rust.REWARDS)
                ],
            )
            rustmas = TwitchCampaignInfo(
                campaign_id="camp_rustmas",
                name="Rustmas 2026",
                game_id="1",
                game_name="Rust",
                game_slug="rust",
                status="ACTIVE",
                starts_at=st,
                ends_at=en,
                is_account_connected=False,
                drops=[
                    TwitchDropItem(
                        drop_id="d_sub",
                        name="Sub Drop",
                        required_minutes=0,
                        current_minutes=0,
                        starts_at=st,
                        ends_at=en,
                        is_claimed=False,
                        claim_id=None,
                    )
                ],
            )
            self.assertTrue(is_watchable_campaign(rivals))
            self.assertFalse(is_watchable_campaign(rustmas))

            db.upsert_twitch_campaign({**rivals.to_db_dict(), "farm_enabled": True, "product_alias": "twitch_drops_rust"})
            db.upsert_twitch_campaign({**rustmas.to_db_dict(), "farm_enabled": True, "product_alias": "twitch_drops_rust"})
            db.upsert_twitch_accounts([
                {"username": "rust_done", "auth_token": "tok1"}
            ])
            db.update_twitch_account(db.list_twitch_accounts()[0]["id"],
                                     target_campaign_id="camp_rivals", assigned_product_alias=rust.ALIAS)
            acc = db.list_twitch_accounts()[0]
            farm = TwitchFarmService(db, cfg, products_path=afk_file)
            db_camps = {c["campaign_id"]: c for c in db.list_twitch_campaigns()}

            # Candidate selection skips 0-minute campaign
            self.assertEqual(farm._select_candidate_campaigns(acc, [rustmas], db_camps), [])
            # Unfinished 0-minute sibling does NOT block promotion of finished Rivals campaign
            await farm._claim_and_record_drops(acc, AsyncMock(), [rivals, rustmas])
            promoted = await farm._handle_completed_campaigns(acc, [rivals, rustmas], db_camps)
            self.assertTrue(promoted)
            self.assertEqual(db.get_twitch_account(acc["id"])["status"], "promoted")

    async def test_twitch_scan_does_not_auto_enable_disabled_product(self) -> None:
        from datetime import datetime, timedelta, timezone

        from config import save_afk_products
        from twitch_farmer import TwitchFarmService
        from twitch_gql import TwitchCampaignInfo

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tw_disabled_scan.db")
            afk_file = Path(tmpdir) / "afk_products.json"
            save_afk_products(
                [
                    {
                        "alias": "twitch_drops_escape_from_tarkov",
                        "enabled": False,
                        "mode": "stock",
                        "name": "Tarkov Drops",
                        "keywords": ["tarkov drops"],
                    }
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
            db.upsert_twitch_accounts([{"username": "scanner_dis", "auth_token": "tok_dis"}])
            now = datetime.now(timezone.utc)
            eft_camp = TwitchCampaignInfo(
                campaign_id="camp_eft_new",
                name="Hold The Point day 3",
                game_id="491931",
                game_name="Escape from Tarkov",
                game_slug="escape-from-tarkov",
                status="ACTIVE",
                starts_at=(now - timedelta(hours=1)).isoformat(),
                ends_at=(now + timedelta(hours=5)).isoformat(),
                is_account_connected=False,
            )

            class _ScanClient:
                def __init__(self, auth_token: str = "", *, proxy: str = ""):
                    self.login = "scanner_dis"
                    self.user_id = "888"

                async def validate_token(self) -> dict[str, Any]:
                    return {"login": "scanner_dis", "user_id": "888"}

                async def fetch_inventory_and_campaigns(self, *, include_details: bool = True):
                    return [eft_camp]

                async def close(self) -> None:
                    return None

            farm = TwitchFarmService(
                db,
                cfg,
                products_path=afk_file,
                client_factory=_ScanClient,  # type: ignore[arg-type]
            )
            res = await farm.scan_campaigns_once()
            self.assertTrue(res["ok"])
            saved = db.get_twitch_campaign("camp_eft_new")
            assert saved is not None
            self.assertFalse(saved["farm_enabled"])

    def test_single_instance_lock_blocks_second_process_and_releases(self) -> None:
        from tg_bot import acquire_single_instance_lock, release_single_instance_lock

        with tempfile.TemporaryDirectory() as tmpdir:
            lock_file = Path(tmpdir) / "bot.lock"
            h1 = acquire_single_instance_lock(lock_file)
            self.assertIsNotNone(h1)
            try:
                h2 = acquire_single_instance_lock(lock_file)
                self.assertIsNone(h2)
            finally:
                release_single_instance_lock(h1)
            h3 = acquire_single_instance_lock(lock_file)
            self.assertIsNotNone(h3)
            release_single_instance_lock(h3)

    def test_twitch_unassigned_expired_pin_allows_replanning_after_unpin(self) -> None:
        from datetime import datetime, timedelta, timezone

        from twitch_farmer import TwitchFarmService
        from twitch_gql import TwitchCampaignInfo, TwitchDropItem

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tw_expired_unpin.db")
            afk_file = Path(tmpdir) / "afk_products.json"
            afk_file.write_text("[]", encoding="utf-8")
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
                twitch_require_proxy=False,
                twitch_max_direct_accounts=5,
            )
            now = datetime.now(timezone.utc)
            expired_c = TwitchCampaignInfo(
                campaign_id="camp_old",
                name="Old Round",
                game_id="1",
                game_name="Rust",
                game_slug="rust",
                status="ACTIVE",
                starts_at=(now - timedelta(days=2)).isoformat(),
                ends_at=(now - timedelta(hours=1)).isoformat(),
                is_account_connected=False,
                drops=[TwitchDropItem("d1", "Skin", 60, 0, "", "", False, None)],
            )
            active_c = TwitchCampaignInfo(
                campaign_id="camp_new",
                name="DbD",
                game_id="2",
                game_name="Dead by Daylight",
                game_slug="dead-by-daylight",
                status="ACTIVE",
                starts_at=(now - timedelta(hours=1)).isoformat(),
                ends_at=(now + timedelta(days=2)).isoformat(),
                is_account_connected=False,
                drops=[TwitchDropItem("d2", "Badge", 60, 0, "", "", False, None)],
            )
            db.upsert_twitch_campaign({**expired_c.to_db_dict(), "farm_enabled": True})
            db.upsert_twitch_campaign({**active_c.to_db_dict(), "farm_enabled": True})
            db.upsert_twitch_accounts([
                {"username": "free_acc", "auth_token": "t_free", "target_campaign_id": "camp_old", "assigned_product_alias": ""},
                {"username": "sticky_acc", "auth_token": "t_sticky", "target_campaign_id": "camp_old", "assigned_product_alias": "twitch_drops_rust"},
            ])
            farm = TwitchFarmService(db, cfg, products_path=afk_file)
            accs = db.list_twitch_accounts()
            camps = db.list_twitch_campaigns()
            # Sticky rust account stays pinned; unassigned account once unpinned gets planned for active_c.
            self.assertEqual(farm._plan_active_account_ids(accs, camps, require_proxy=False, max_direct=5), [])
            db.update_twitch_account(accs[0]["id"], target_campaign_id="")
            accs2 = db.list_twitch_accounts()
            planned = farm._plan_active_account_ids(accs2, camps, require_proxy=False, max_direct=5)
            self.assertEqual(planned, [accs[0]["id"]])

    async def test_scan_campaigns_once_finds_active_account_beyond_first_50_promoted(self) -> None:
        from twitch_farmer import TwitchFarmService
        from twitch_gql import TwitchCampaignInfo, TwitchDropItem

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tw_scan50.db")
            afk_file = Path(tmpdir) / "afk_products.json"
            afk_file.write_text("[]", encoding="utf-8")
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
                twitch_require_proxy=False,
                twitch_max_direct_accounts=5,
            )
            rows = [{"username": f"prom_{i}", "auth_token": f"tok_{i}"} for i in range(55)]
            rows.append({"username": "active_scanner", "auth_token": "tok_active"})
            db.upsert_twitch_accounts(rows)
            for acc in db.list_twitch_accounts():
                if acc["username"] == "active_scanner":
                    db.update_twitch_account(acc["id"], status="farming")
                else:
                    db.update_twitch_account(acc["id"], status="promoted")

            used_tokens: list[str] = []

            class _ScanClient:
                def __init__(self, tok: str) -> None:
                    self.tok = tok
                    self.user_id = "u_active"
                    self.login = "active_scanner"

                async def validate_token(self) -> dict:
                    used_tokens.append(self.tok)
                    return {"login": self.login, "user_id": self.user_id}

                async def fetch_inventory_and_campaigns(self, *, include_details: bool = True):
                    return [
                        TwitchCampaignInfo(
                            campaign_id="camp_ok",
                            name="PoE 2",
                            game_id="10",
                            game_name="Path of Exile 2",
                            game_slug="path-of-exile-2",
                            status="ACTIVE",
                            starts_at="2026-12-11T00:00:00Z",
                            ends_at="2026-12-20T00:00:00Z",
                            is_account_connected=False,
                            drops=[TwitchDropItem("d1", "Hatchling", 180, 0, "", "", False, None)],
                        )
                    ]

                async def close(self) -> None:
                    return None

            farm = TwitchFarmService(
                db,
                cfg,
                products_path=afk_file,
                client_factory=lambda tok, proxy="": _ScanClient(tok),
            )
            res = await farm.scan_campaigns_once()
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(used_tokens, ["tok_active"])

    def test_twitch_farming_view_shows_current_campaign_and_all_accounts(self) -> None:
        from tg_views import _format_twitch_farming_accounts_view
        from twitch_gql import TwitchCampaignInfo, TwitchDropItem

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tw_view_all.db")
            camp_dbd = TwitchCampaignInfo(
                campaign_id="camp_dbd",
                name="DbD Terrifier",
                game_id="491487",
                game_name="Dead by Daylight",
                game_slug="dead-by-daylight",
                status="ACTIVE",
                starts_at="2026-12-01T00:00:00Z",
                ends_at="2026-12-22T00:00:00Z",
                is_account_connected=False,
                drops=[
                    TwitchDropItem("d1", "Badge", 60, 0, "", "", False, None),
                    TwitchDropItem("d2", "Charm", 180, 0, "", "", False, None),
                    TwitchDropItem("d3", "Banner", 360, 0, "", "", False, None),
                ],
            )
            db.upsert_twitch_campaign({**camp_dbd.to_db_dict(), "farm_enabled": True})
            rows = [{"username": f"farmer_{i:02d}", "auth_token": f"tok_{i}"} for i in range(60)]
            db.upsert_twitch_accounts(rows)
            for idx, acc in enumerate(db.list_twitch_accounts()):
                db.update_twitch_account(
                    acc["id"],
                    status="farming",
                    active_campaign_id="camp_dbd",
                    target_campaign_id="camp_dbd",
                    active_game="Dead by Daylight",
                    active_channel=f"ch_{idx:02d}",
                    minutes_watched=500 + idx,
                    campaign_minutes=12 if idx == 0 else 5,
                    claimed_drops=[
                        {"drop_id": "old_1", "campaign_id": "camp_old_tarkov"},
                        {"drop_id": "old_2", "campaign_id": "camp_old_tarkov"},
                    ]
                    + ([{"drop_id": "d1", "campaign_id": "camp_dbd"}] if idx == 0 else []),
                )

            text_p0, kb_p0 = _format_twitch_farming_accounts_view(db, page=0)
            self.assertIn("Аккаунты в работе (60)", text_p0)
            self.assertIn("12/360 мин | 1/3 др.", text_p0)
            self.assertNotIn("500 мин", text_p0)
            self.assertNotIn("…и ещё", text_p0)
            self.assertLessEqual(len(text_p0), 4096)

            callbacks_p0 = [btn.callback_data for row in kb_p0.inline_keyboard for btn in row]
            self.assertIn("tw:accs:1", callbacks_p0)

            text_p1, _ = _format_twitch_farming_accounts_view(db, page=1)
            self.assertIn("60. <code>farmer_59</code>", text_p1)
            self.assertIn("5/360 мин | 0/3 др.", text_p1)

    def test_campaign_is_finished_ignores_zero_minute_sub_only_drops(self) -> None:
        from twitch_gql import TwitchCampaignInfo, TwitchDropItem

        camp = TwitchCampaignInfo(
            campaign_id="arc_w26",
            name="ARC Raiders - Winter 2026",
            game_id="1",
            game_name="ARC Raiders",
            game_slug="arc-raiders",
            status="ACTIVE",
            starts_at="",
            ends_at="",
            is_account_connected=False,
            drops=[
                TwitchDropItem("d_watch", "ARC Logo", 30, 30, "", "", True, None),
                TwitchDropItem("d_sub", "ARC Duck", 0, 0, "", "", False, None),
            ],
        )
        self.assertTrue(camp.is_finished)

        camp_unclaimed = TwitchCampaignInfo(
            campaign_id="poe2_w1",
            name="PoE 2 1.0 Drops Week 1",
            game_id="2",
            game_name="Path of Exile 2",
            game_slug="path-of-exile-2",
            status="ACTIVE",
            starts_at="",
            ends_at="",
            is_account_connected=False,
            drops=[
                TwitchDropItem("d_sub", "Corruption Harvester Pet", 0, 0, "", "", False, None),
                TwitchDropItem("d_watch", "Caged Hatchling", 180, 120, "", "", False, None),
            ],
        )
        self.assertFalse(camp_unclaimed.is_finished)

    async def test_promote_account_serializes_on_stock_ready_per_alias(self) -> None:
        import asyncio

        from twitch_farmer import TwitchFarmService

        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tw_lock.db")
            afk_file = Path(tmpdir) / "afk_products.json"
            afk_file.write_text("[]", encoding="utf-8")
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
            db.upsert_twitch_accounts([
                {"username": "u1", "auth_token": "t1"},
                {"username": "u2", "auth_token": "t2"},
            ])
            accs = db.list_twitch_accounts()

            in_flight = 0
            max_concurrent = 0
            seen_totals: list[int] = []

            async def _on_ready(alias: str, total: int) -> None:
                nonlocal in_flight, max_concurrent
                in_flight += 1
                max_concurrent = max(max_concurrent, in_flight)
                await asyncio.sleep(0.05)
                seen_totals.append(total)
                in_flight -= 1

            farm = TwitchFarmService(db, cfg, products_path=afk_file, on_stock_ready=_on_ready)
            r1, r2 = await asyncio.gather(
                farm.promote_account(accs[0]["id"], product_alias="twitch_drops_arc_raiders", game_name="ARC Raiders"),
                farm.promote_account(accs[1]["id"], product_alias="twitch_drops_arc_raiders", game_name="ARC Raiders"),
            )
            self.assertTrue(r1["ok"] and r2["ok"])
            self.assertEqual(max_concurrent, 1)
            self.assertEqual(sorted(seen_totals), [1, 2])


if __name__ == "__main__":
    unittest.main()
