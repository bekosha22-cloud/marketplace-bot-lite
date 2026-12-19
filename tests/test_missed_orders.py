import asyncio
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from db import OrderDB
from missed_orders import ACK, Recovery, paid, safe_history


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = OrderDB(Path(tmp.name) / "test.db")
        self.deal = NS(id="123", status="PAID", direction="OUT", has_problem=False,
                       raw={"chat": {"id": "room"}, "isAutomated": False},
                       item=NS(name="Test", price=100), user=NS(username="buyer"),
                       created_at=datetime.now(timezone.utc))
        self.history = [NS(author_id="buyer", text="{{ITEM_PAID}}", deal=self.deal)]
        self.acc = NS(deals=NS(get=AsyncMock(return_value=self.deal)),
                      chats=NS(messages=AsyncMock(return_value=NS(items=self.history))))
        self.bridge = NS(_account=self.acc, account_id="seller", send_chat_message=AsyncMock(return_value=True))
        self.prod = {"mode": "stock"}
        self.handle = AsyncMock()
        self.notify = AsyncMock(return_value=True)
        self.recovery = Recovery(self.db, NS(config=NS(dry_run=False), match_lot=lambda _: self.prod),
                                 self.handle, self.notify)

    async def scan(self):
        await self.recovery.recover(self.bridge, "playerok", "PLK-123", "123", self.deal)

    async def test_stock_once_after_restart(self):
        async def dispatch(p):
            self.assertEqual(p["chat_id"], "room")
            self.db.create_or_get_afk_delivery(
                external_ref=p["external_ref"], marketplace="playerok", chat_id="room",
                buyer_username="buyer", lot_description="Test", product_alias="test",
                product_name="Test", mode="stock", quantity=1, sale_price_rub=100, status="sent")
        self.handle.side_effect = dispatch
        await self.scan()
        await self.scan()
        self.handle.assert_awaited_once()
        self.notify.assert_not_awaited()

    async def test_manual_alert_survives_restart(self):
        self.prod["mode"] = "shared"
        await self.scan()
        self.recovery.db = OrderDB(self.db.db_path)
        await self.scan()
        self.notify.assert_awaited_once()
        self.handle.assert_not_awaited()
        self.bridge.send_chat_message.assert_awaited_once()
        self.assertEqual(self.bridge.send_chat_message.await_args.args[0], "room")

    async def test_current_paid_manual_order_never_marked_sent(self):
        self.prod.update(alias="capcut_pro_7d", mode="shared")
        self.recovery.player = self.bridge
        p = dict(external_ref="PLK-123", marketplace="playerok", lot_description="Test")
        await self.recovery.live(p)
        await self.scan()
        self.handle.assert_not_awaited()
        self.bridge.send_chat_message.assert_awaited_once()
        self.assertIn("lots/4151", self.notify.await_args.args[0])
        self.assertIsNone(self.db.get_afk_delivery_by_ref("PLK-123"))

    async def test_restart_after_ack_retries_only_admin_notice(self):
        self.prod.update(mode="shared", alias="capcut_pro_7d")
        self.notify.side_effect = [None, True]
        await self.scan()
        self.history.insert(0, NS(author_id="seller", text=ACK))
        self.recovery.db = OrderDB(self.db.db_path)
        await self.scan()
        await self.scan()
        self.bridge.send_chat_message.assert_awaited_once()
        self.assertEqual(self.notify.await_count, 2)
        self.assertIn("lots/4151", self.notify.await_args.args[0])
        self.handle.assert_not_awaited()

    async def test_no_automatic_spend_and_manual_approval(self):
        import supply_review
        from config import load_config
        from dataclasses import replace
        cfg = replace(load_config(), playerok_withdraw_method="usdt_trc20", withdraw_batch_rub=2000)
        def offer(uid, oid, title, price):
            return (f'<a class="tc-item" href="/lots/offer?id={oid}">'
                    f'<div class="tc-user"><span data-href="/users/{uid}/"></span></div>'
                    f'<div class="tc-desc">{title}</div><div class="tc-price">{price} ₽</div></a>')
        doc = (offer(1, 11, "CapCut Pro 7 дней", 9) + offer(2, 12, "Pro 5-7 дней", 5)
               + offer(3, 13, "Pro 7 дней &lt;x&gt;", 60) + offer(3, 14, "Pro 7 дней", 70)
               + offer(4, 15, "Pro 1 месяц гарантия 7 дней", 1))
        acc = NS(id=1, method=AsyncMock(return_value=NS(content=doc)))
        report = await supply_review.quotes(NS(_account=acc, is_connected=True),
            dict(alias="capcut_pro_7d", playerok_fee_pct=.1),
            dict(sale_price_rub=112, quantity=1), cfg)
        acc.method.assert_awaited_once_with("get", "lots/4151/", {}, None)
        self.assertEqual(report.count("offer?id="), 1)
        self.assertIn("offer?id=13", report)
        self.assertIn("+19.78", report)
        self.assertIn("&lt;x&gt;", report)

    async def test_seller_message_blocks_replay(self):
        self.history.insert(0, NS(author_id="seller"))
        await self.scan()
        self.handle.assert_not_awaited()
        self.bridge.send_chat_message.assert_not_awaited()
        self.notify.assert_awaited_once()

    async def test_refund_between_scan_and_detail(self):
        self.deal.status = "ROLLED_BACK"
        await self.scan()
        self.handle.assert_not_awaited()
        self.bridge.send_chat_message.assert_not_awaited()

    async def test_no_reentry_during_live_order(self):
        self.handle.side_effect = lambda p: None
        async def during(p):
            await self.scan()
        self.handle.side_effect = during
        await self.recovery.live({"external_ref": "PLK-123"})
        self.handle.assert_awaited_once()
        self.notify.assert_not_awaited()

    async def test_only_paid_sales_across_pages(self):
        self.acc.deals.search = AsyncMock(side_effect=[
            NS(items=[NS(status="PAID", direction="IN"), NS(status="SENT")],
               has_next_page=True, end_cursor="more"),
            NS(items=[self.deal], has_next_page=False)])
        refs = [r async for r, _, _ in paid(self.bridge, "playerok")]
        self.assertEqual(refs, ["PLK-123"])

    async def test_funpay_stock_and_seller(self):
        msg = NS(id=2, author_id=0, type="ORDER_PURCHASED", text="Заказ #ABC.")
        self.acc.get_chat_history = AsyncMock(return_value=[msg])
        self.acc.id = self.bridge.account_id
        self.bridge._resolve_chat_id = AsyncMock(return_value=42)
        order = NS(id="ABC", seller_id="seller", buyer_username="buyer", status="PAID",
                   short_description="Test", html="", sum=10)
        self.acc.get_order = AsyncMock(return_value=order)
        row = NS(amount=2, date=datetime.now())
        await self.recovery.recover(self.bridge, "funpay", "FP-ABC", "ABC", row)
        self.assertEqual(self.handle.await_args.args[0]["quantity"], 2)
        self.assertFalse(safe_history([NS(id=3, author_id="seller"), msg], "funpay", "ABC", "seller"))
        self.assertFalse(safe_history([msg], "funpay", "AB", "seller"))


@unittest.skipUnless(sys.platform == "win32", "Windows supervisor")
class SupervisorTests(unittest.TestCase):
    def test_restart_and_pause(self):
        import shop_watchdog as w
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tg_bot.py").write_text(
                "from pathlib import Path\np=Path('runs')\n"
                "with p.open('a') as f: f.write('x')\nraise SystemExit(1)\n")
            delays = []
            def step(delay):
                delays.append(delay)
                if len(delays) == 2:
                    (root / "watchdog.pause").touch()
                if len(delays) == 3:
                    raise StopIteration
            with self.assertRaises(StopIteration):
                w.supervise(root, sleep=step)
            self.assertEqual((root / "runs").read_text(), "xx")
            self.assertEqual(delays, [5, 10, 5])
