import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import seller_context as seller
from ai_reply import _format_history_prompt, build_ai_system_prompt
from auto_reply import maybe_handle_pre_order_reply, set_auto_reply_ai_enabled, set_auto_reply_ai_mode
from config import load_config
from db import OrderDB


class SellerFactsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = OrderDB(Path(tmp.name) / "shop.db")
        self.cfg = load_config(Path(tmp.name) / ".env")
        self.db.set_setting("auto_online_reply", "1")
        set_auto_reply_ai_enabled(self.db, True)
        set_auto_reply_ai_mode(self.db, "auto")
        self.rust = dict(alias="twitch_drops_rust", name="Rust 56", mode="stock",
                         keywords=["twitch drops rust"])
        self.items = NS(search=AsyncMock(return_value=NS(has_next_page=False, items=[
            NS(name="Twitch Drops Rust 56", price=98, status="APPROVED"),
            NS(name="Twitch Drops Rust 55", price=1, status="APPROVED")])))
        self.bridge = NS(is_connected=True, account_id="seller", _account=NS(items=self.items),
                         get_chat_history=AsyncMock(return_value=[]), send_chat_message=AsyncMock(return_value=True))

    async def facts(self, count, msg="Есть Rust 56?"):
        with patch.object(seller, "snapshot", return_value=([self.rust], {self.rust["alias"]: (count, 6, 331)})):
            return await seller.collect(self.db, self.bridge, "playerok", "7", msg, [], False)

    async def test_empty_pending_and_unverified(self):
        self.assertIn("сейчас нет", (await self.facts(0)).direct)
        self.assertIn("331 мин", (await self.facts(0)).text)
        self.assertIn("не могу подтвердить", (await self.facts(None)).direct)
        self.items.search.assert_not_called()

    async def test_price_only_from_current_round(self):
        facts = await self.facts(3)
        self.assertIn("6/6", facts.direct)
        self.assertIn("98 ₽", facts.direct)
        self.items.search.assert_awaited_once_with(user_id="seller", status="APPROVED", first=20, after=None)
        self.assertNotIn("6/6", (await self.facts(3, "Есть Rust 55?")).direct)

    async def test_no_price_when_ambiguous(self):
        self.items.search.return_value.items.append(NS(name="Twitch Drops Rust 56", price=100, status="APPROVED"))
        self.assertNotIn("₽", (await self.facts(3)).direct)

    async def test_price_and_stock_race(self):
        with patch.object(seller, "snapshot", return_value=([self.rust], {self.rust["alias"]: (1, 6, 0)})):
            result = await maybe_handle_pre_order_reply(
                db=self.db, config=self.cfg, bridge=self.bridge, marketplace="playerok",
                chat_id="race", msg_text="Есть Rust 56?", ai_generator=AsyncMock())
        self.assertTrue(result["replied"], result)
        self.assertIn("Остаток изменился", self.bridge.send_chat_message.await_args.args[1])

    async def test_seller_only_discount(self):
        gen = AsyncMock(return_value=dict(ok=True, action="reply", reply="Дам скидку 5%."))
        with patch.object(seller, "snapshot", return_value=([self.rust], {self.rust["alias"]: (1, 6, 0)})), \
                patch("auto_dumping.build_lot_rules", return_value=[dict(marketplace="playerok", min_price_rub=91)]):
            result = await maybe_handle_pre_order_reply(
                db=self.db, config=self.cfg, bridge=self.bridge, marketplace="playerok",
                chat_id="discount", msg_text="Rust 56 есть скидка?", ai_generator=gen)
        self.assertIn("7 ₽", result["seller_note"])
        self.assertNotIn("91", gen.await_args.kwargs["store_facts"])
        self.bridge.send_chat_message.assert_not_called()

    async def test_order_bound_to_chat(self):
        self.bridge._account.chats = NS(get=AsyncMock(return_value=NS(id="7", deals=[NS(id="sale")])))
        sale = NS(raw={"chat": {"id": "8"}}, direction="OUT", status="ROLLED_BACK", has_problem=False)
        self.bridge._account.deals = NS(get=AsyncMock(return_value=sale))
        self.assertFalse(await seller.order_status(self.db, self.bridge, "playerok", "7"))
        sale.raw["chat"]["id"] = "7"
        self.assertEqual(await seller.order_status(self.db, self.bridge, "playerok", "7"), "возврат")
        sale.direction = "IN"
        self.assertFalse(await seller.order_status(self.db, self.bridge, "playerok", "7"))

    def test_private_fields_and_night_prompt(self):
        history = [dict(role="seller", text="Почта: user@example.com\nПароль: hidden123")]
        prompt = _format_history_prompt(history, "код: 123456")
        for secret in ("user@example.com", "hidden123", "123456"):
            self.assertNotIn(secret, prompt)
        system = build_ai_system_prompt(afk_products=[self.rust], products=[], night_mode=True,
                                        store_facts="Rust 56 — нет готовых")
        self.assertIn("Rust 56 — нет готовых", system)
        self.assertNotIn("за 10 сек", system)
        self.assertTrue(seller.needs_review("Верни деньги", "Верну через пять минут"))
