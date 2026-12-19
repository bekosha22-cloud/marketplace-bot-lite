import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from funpay_listener import (
    CookieAwareAccount,
    FunPayBridge,
    SafeRunner,
    run_funpay_auto_raise_loop,
)


class TestFunPayListenerSession(unittest.IsolatedAsyncioTestCase):
    async def test_cookie_aware_account_reuses_session_and_closes(self) -> None:
        seen_cookies: list[str] = []

        async def handle_one(request: web.Request) -> web.Response:
            seen_cookies.append(request.headers.get("cookie", ""))
            resp = web.Response(text="ok1")
            resp.set_cookie("golden_seal", "seal_abc")
            return resp

        async def handle_two(request: web.Request) -> web.Response:
            seen_cookies.append(request.headers.get("cookie", ""))
            return web.Response(text="ok2")

        app = web.Application()
        app.router.add_get("/one", handle_one)
        app.router.add_get("/two", handle_two)

        server = TestServer(app)
        await server.start_server()
        try:
            acc = CookieAwareAccount(golden_key="gk_test")
            acc.phpsessid = "php_1"
            session = acc._get_session()
            self.assertIs(acc._get_session(), session)
            self.assertFalse(session.closed)

            # Intercept session.get to redirect https://funpay.com/... to local TestServer URL
            orig_get = session.get

            def local_get(url: str, **kwargs):
                if url.startswith("https://funpay.com/"):
                    path = "/" + url.removeprefix("https://funpay.com/")
                    url = str(server.make_url(path))
                return orig_get(url, **kwargs)

            with patch.object(session, "get", side_effect=local_get):
                r1 = await acc.method("get", "one", {}, {})
                r2 = await acc.method("get", "two", {}, {})

            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            self.assertIs(acc._session, session)
            self.assertEqual(acc._extra_cookies.get("golden_seal"), "seal_abc")
            self.assertIn("golden_key=gk_test", seen_cookies[0])
            self.assertIn("golden_seal=seal_abc", seen_cookies[1])

            bridge = FunPayBridge("gk_test")
            bridge._account = acc
            bridge._connected = True
            await bridge.close()
            self.assertTrue(session.closed)
            self.assertFalse(bridge.is_connected)
            self.assertIsNone(bridge._account)
        finally:
            await server.close()

    async def test_wait_until_connected_handles_states_and_event(self) -> None:
        unconfigured = FunPayBridge("")
        self.assertFalse(await unconfigured.wait_until_connected(timeout=1.0))

        bridge = FunPayBridge("gk_test")
        self.assertFalse(await bridge.wait_until_connected(timeout=0.02))

        async def connect_soon() -> None:
            await asyncio.sleep(0.03)
            bridge._connected = True
            bridge._connected_event.set()

        t = asyncio.create_task(connect_soon())
        try:
            self.assertTrue(await bridge.wait_until_connected(timeout=1.0))
            self.assertTrue(await bridge.wait_until_connected(timeout=0.01))
        finally:
            await t

        await bridge.close()
        self.assertFalse(bridge._connected_event.is_set())
        self.assertFalse(await bridge.wait_until_connected(timeout=0.02))

    async def test_safe_runner_handles_bool_data(self) -> None:
        acc = CookieAwareAccount(golden_key="gk_test")
        acc._Account__initiated = True
        acc.id = 1
        acc.get_sells = AsyncMock(return_value=(None, []))  # type: ignore[method-assign]
        runner = SafeRunner(acc)
        payload = {
            "objects": [
                {"type": "orders_counters", "id": 1, "tag": "t1", "data": False},
                {"type": "chat_bookmarks", "id": 1, "tag": "t2", "data": False},
            ]
        }
        try:
            events1 = await runner.parse_updates(payload)
            events2 = await runner.parse_updates(payload)
            self.assertEqual(events1, [])
            self.assertEqual(events2, [])
        finally:
            await acc.close()

    async def test_safe_runner_handles_msk_timezone_messages(self) -> None:
        acc = CookieAwareAccount(golden_key="gk_test")
        acc._Account__initiated = True
        acc.id = 1
        msk_now = datetime.now(timezone(timedelta(hours=3))).replace(tzinfo=None)
        m1 = SimpleNamespace(
            id=100,
            text="привет",
            date=msk_now - timedelta(seconds=10),
            by_bot=False,
            author="Buyer1",
            author_id=501,
            chat_id=901,
            chat_name="Buyer1",
        )
        m2 = SimpleNamespace(
            id=101,
            text="не валид короче",
            date=msk_now + timedelta(seconds=1),
            by_bot=False,
            author="Buyer2",
            author_id=502,
            chat_id=902,
            chat_name="Buyer2",
        )
        acc.get_chats_histories = AsyncMock(side_effect=[{901: [m1]}, {902: [m2]}])  # type: ignore[method-assign]
        runner = SafeRunner(acc)
        # Simulate runner.last_check_messages being 2h ahead (e.g. UTC+5 vs FunPay MSK UTC+3)
        runner.last_check_messages = msk_now + timedelta(hours=2)
        try:
            res1 = await runner.generate_new_message_events({901: "Buyer1"})
            self.assertEqual(len(res1.get(901, [])), 1)
            self.assertLessEqual(runner.last_check_messages, msk_now)

            res2 = await runner.generate_new_message_events({902: "Buyer2"})
            self.assertEqual(len(res2.get(902, [])), 1)
            self.assertEqual(res2[902][0].message.text, "не валид короче")
        finally:
            await acc.close()

    async def test_update_golden_key_validates_and_triggers_reload(self) -> None:
        bridge = FunPayBridge("initial_valid_key_123456")

        bad_fmt = await bridge.update_golden_key("short")
        self.assertFalse(bad_fmt["ok"])
        self.assertEqual(bridge.golden_key, "initial_valid_key_123456")
        self.assertFalse(bridge._reload_event.is_set())

        failing_acc = SimpleNamespace(
            get=AsyncMock(side_effect=RuntimeError("403 Unauthorized")),
            close=AsyncMock(),
        )
        with patch("funpay_listener.CookieAwareAccount", return_value=failing_acc):
            bad_live = await bridge.update_golden_key("rejected_live_key_123456")
        self.assertFalse(bad_live["ok"])
        self.assertIn("403", bad_live["error"])
        self.assertEqual(bridge.golden_key, "initial_valid_key_123456")
        self.assertFalse(bridge._reload_event.is_set())
        failing_acc.close.assert_awaited_once()

        ok_acc = SimpleNamespace(
            username="DemoShop",
            id=10000001,
            get=AsyncMock(return_value=None),
            close=AsyncMock(),
        )
        with patch("funpay_listener.CookieAwareAccount", return_value=ok_acc):
            good = await bridge.update_golden_key("fresh_live_key_abcdef123456")
        self.assertTrue(good["ok"])
        self.assertEqual(good["username"], "DemoShop")
        self.assertEqual(good["account_id"], 10000001)
        self.assertEqual(bridge.golden_key, "fresh_live_key_abcdef123456")
        self.assertTrue(bridge._reload_event.is_set())
        ok_acc.close.assert_awaited_once()

    async def test_refund_order_and_deactivate_lots_by_aliases(self) -> None:
        bridge = FunPayBridge("gk_test")
        bridge._account = SimpleNamespace(
            is_initiated=True,
            refund=AsyncMock(side_effect=[None, RuntimeError("refund failed")]),
        )
        bridge._connected = True

        ok_res = await bridge.refund_order("FP-ABC123")
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["order_id"], "ABC123")
        bridge._account.refund.assert_awaited_with("ABC123")

        err_res = await bridge.refund_order("#XYZ789")
        self.assertFalse(err_res["ok"])
        self.assertIn("refund failed", err_res["error"])

        bridge.deactivate_lot_by_alias = AsyncMock(  # type: ignore[method-assign]
            side_effect=[{"ok": True, "offer_id": 1}, {"ok": False, "not_found": True}]
        )
        bulk = await bridge.deactivate_lots_by_aliases(
            ["wos_99", "wos_99", "soc_100"],
            [],
            is_afk=False,
            delay_s=0.0,
        )
        self.assertEqual(len(bulk), 2)
        self.assertEqual([b["alias"] for b in bulk], ["wos_99", "soc_100"])
        self.assertTrue(bulk[0]["ok"])

    async def test_sleep_mode_pauses_runner_and_wakes_cleanly(self) -> None:
        bridge = FunPayBridge("gk_sleep_test_123456")
        statuses: list[str] = []

        async def _on_status(st: str) -> None:
            statuses.append(st)

        connect_calls = 0

        class _FakeRunner:
            def __init__(self, acc):
                self.acc = acc

            async def listen(self, **_kwargs):
                while True:
                    await asyncio.sleep(5)
                    if False:
                        yield None

        def _make_acc(golden_key=""):
            nonlocal connect_calls
            connect_calls += 1
            return SimpleNamespace(
                username="DemoShop",
                id=10000001,
                is_initiated=True,
                get=AsyncMock(return_value=None),
                close=AsyncMock(return_value=None),
            )

        with (
            patch("funpay_listener.CookieAwareAccount", side_effect=_make_acc),
            patch("funpay_listener.SafeRunner", _FakeRunner),
        ):
            task = asyncio.create_task(
                bridge.run(
                    AsyncMock(),
                    AsyncMock(),
                    _on_status,
                )
            )
            try:
                ok = await bridge.wait_until_connected(timeout=2.0)
                self.assertTrue(ok)
                self.assertEqual(connect_calls, 1)

                self.assertTrue(bridge.set_sleep_mode(True))
                self.assertFalse(bridge.set_sleep_mode(True))
                for _ in range(30):
                    if "sleeping" in statuses:
                        break
                    await asyncio.sleep(0.02)
                self.assertIn("sleeping", statuses)
                self.assertFalse(bridge.is_connected)
                self.assertTrue(bridge.is_sleeping)

                self.assertTrue(bridge.set_sleep_mode(False))
                self.assertFalse(bridge.is_sleeping)
                reconnected = await bridge.wait_until_connected(timeout=2.0)
                self.assertTrue(reconnected)
                self.assertEqual(connect_calls, 2)
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    def test_eco_sleep_level_adjusts_poll_delay_without_full_sleep(self) -> None:
        bridge = FunPayBridge("gk_eco_test_123456", poll_delay=5.0, eco_poll_delay=25.0)
        self.assertEqual(bridge.sleep_level, "off")
        self.assertEqual(bridge.effective_poll_delay, 5.0)
        self.assertFalse(bridge.is_sleeping)
        self.assertFalse(bridge.is_eco_sleeping)

        self.assertEqual(bridge.set_sleep_level("eco"), "eco")
        self.assertTrue(bridge.is_eco_sleeping)
        self.assertFalse(bridge.is_sleeping)
        self.assertEqual(bridge.effective_poll_delay, 25.0)

        self.assertEqual(bridge.set_sleep_level("full"), "full")
        self.assertTrue(bridge.is_sleeping)
        self.assertFalse(bridge.is_eco_sleeping)

        self.assertEqual(bridge.set_sleep_level("off"), "off")
        self.assertFalse(bridge.is_sleeping)
        self.assertFalse(bridge.is_eco_sleeping)
        self.assertEqual(bridge.effective_poll_delay, 5.0)

    async def test_auto_raise_runs_in_eco_mode_but_pauses_in_full_sleep(self) -> None:
        bridge = FunPayBridge("gk_eco_raise_123456", poll_delay=5.0, eco_poll_delay=25.0)
        bridge._connected = True
        bridge._account = SimpleNamespace(is_initiated=True)
        bridge.wait_until_connected = AsyncMock(return_value=True)  # type: ignore[method-assign]

        bridge.set_sleep_level("eco")
        raise_calls = 0

        async def _fake_raise(*_args, **_kwargs):
            nonlocal raise_calls
            raise_calls += 1
            raise asyncio.CancelledError

        bridge.raise_all_lots = _fake_raise  # type: ignore[method-assign]
        with patch("funpay_listener.asyncio.sleep", new=AsyncMock(return_value=None)):
            with self.assertRaises(asyncio.CancelledError):
                await run_funpay_auto_raise_loop(bridge, interval_min=60, check_period_s=10.0)
        self.assertEqual(raise_calls, 1)

        # In full sleep, loop blocks on _wake_event and must NOT invoke raise_all_lots
        bridge.set_sleep_level("full")
        raise_full_calls = 0

        async def _fake_raise_full(*_args, **_kwargs):
            nonlocal raise_full_calls
            raise_full_calls += 1
            return []

        bridge.raise_all_lots = _fake_raise_full  # type: ignore[method-assign]
        task = asyncio.create_task(
            run_funpay_auto_raise_loop(bridge, interval_min=60, check_period_s=10.0)
        )
        await asyncio.sleep(0.05)
        self.assertEqual(raise_full_calls, 0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task


if __name__ == "__main__":
    unittest.main()
