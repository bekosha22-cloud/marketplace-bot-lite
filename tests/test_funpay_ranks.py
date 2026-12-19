import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch

from funpay_listener import FunPayBridge, exceptions
from funpay_ranks import RankHistory


class TestRankHistory(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.bridge = FunPayBridge("test")
        cat = Obj(id=1, name="Test")
        self.lot = Obj(id=7, subcategory=Obj(category=cat, id=8))
        self.acc = Obj(is_initiated=True,
                       get_user=AsyncMock(return_value=Obj(get_lots=lambda: [self.lot])),
                       get_subcategory_public_lots=AsyncMock(),
                       raise_lots=AsyncMock(return_value=True))
        self.bridge._account = self.acc
        self.bridge._connected = True
        self.bridge.account_id = 123
        self.hist = self.bridge.rank_history = RankHistory(123, self.folder)

    async def test_capture_without_extra_raises(self):
        self.acc.get_subcategory_public_lots.side_effect = [
            [Obj(id=6), self.lot], [self.lot], [Obj(id=9)], [Obj(id=8), self.lot]]
        with patch("funpay_ranks.asyncio.sleep", new_callable=AsyncMock):
            await self.bridge.raise_all_lots()
            cycle = self.hist.data["1"]["cycles"][0]
            self.assertEqual(cycle["before"]["7"][:2], [2, 2])
            self.assertEqual(cycle["after"]["7"][:2], [1, 1])
            for offset in (1802, 7203):
                cycle["at"] = time.time() - offset
                await self.bridge.raise_all_lots()
                await self.bridge.raise_all_lots()
        self.assertIsNone(cycle["30"]["7"][0])
        self.assertEqual(cycle["120"]["7"][0], 2)
        self.assertEqual(self.acc.raise_lots.await_count, 1)
        self.assertEqual(self.acc.get_subcategory_public_lots.await_count, 4)
        loaded = RankHistory(123, self.folder)
        self.assertIn("?/", " ".join(loaded.lines()))
        self.assertEqual(RankHistory(124, self.folder).data, {})

    async def test_wait_restored(self):
        self.acc.get_subcategory_public_lots.return_value = [self.lot]
        self.acc.raise_lots.side_effect = exceptions.RaiseError(Obj(status_code=200), None, "wait", 900)
        await self.bridge.raise_all_lots()
        restored = RankHistory(123, self.folder)
        self.assertEqual(restored.data["1"]["cycles"], [])
        self.assertAlmostEqual(restored.data["1"]["allowed"], time.time()+900, delta=2)
        self.bridge._raise_next_at.clear()
        restored.restore(self.bridge._raise_next_at)
        self.assertGreater(self.bridge._raise_next_at[1], time.monotonic()+925)
        await self.bridge.raise_all_lots()
        self.assertEqual(self.acc.raise_lots.await_count, 1)

    async def test_scan_failure_does_not_repeat_raise(self):
        self.acc.get_subcategory_public_lots.side_effect = RuntimeError("429")
        await self.bridge.raise_all_lots()
        self.assertEqual(self.acc.raise_lots.await_count, 1)
        self.assertEqual(self.acc.get_subcategory_public_lots.await_count, 1)
        self.assertEqual(self.hist.data["1"]["status"], "raised")
        self.assertIsNone(self.hist.due(1, time.time()+980))
        self.assertIsNone(self.hist.due(1, time.time()+9999))
