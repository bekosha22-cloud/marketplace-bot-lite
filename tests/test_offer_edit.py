from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from types import SimpleNamespace
from auto_dumping import _read_offer_edit


class TestOfferEdit(IsolatedAsyncioTestCase):
    async def test_retry_form(self):
        valid = '<form><input name="offer_id" value="8"><input name="price" value="1"></form>'
        for first in [TimeoutError(), SimpleNamespace(status_code=503), SimpleNamespace(status_code=200, text="")]:
            acc = SimpleNamespace(method=AsyncMock(side_effect=[first, SimpleNamespace(status_code=200, text=valid)]))
            fields, reason = await _read_offer_edit(acc, 8, 9, {}, 0)
            self.assertEqual((fields["price"], reason), ("1", ""))
            self.assertIn("node=9", acc.method.await_args.args[1])

    async def test_do_not_retry_or_submit(self):
        other = '<form><input name="offer_id" value="7"><input name="price" value="1"></form>'
        for status in (200, 403, 429):
            acc = SimpleNamespace(method=AsyncMock(return_value=SimpleNamespace(status_code=status, text=other)))
            fields, reason = await _read_offer_edit(acc, 8, 9, {}, 0)
            self.assertIsNone(fields)
            self.assertTrue(reason)
            acc.method.assert_awaited_once()
