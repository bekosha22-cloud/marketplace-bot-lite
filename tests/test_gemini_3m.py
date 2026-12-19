import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from config import Config, load_products, match_product_by_lot
from db import OrderDB
from gemini_3m_client import Gemini3MClient, Gemini3MError, translate_g3m_error
from id_parser import (
    format_g3m_completed_message,
    format_g3m_confirm_message,
    format_g3m_queue_message,
    is_g3m_confirmation_message,
    is_g3m_credentials_complete,
    parse_g3m_credentials,
)
from order_service import OrderService
from tg_bot import _handle_recovery_result, build_dispatcher


class _FakeHttpResp:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._data = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> "_FakeHttpResp":
        return self

    def __exit__(self, *_args) -> None:
        return None


class FakeGemini3MClient:
    def __init__(self) -> None:
        self.balance_uses = 5
        self.submitted: list[dict] = []
        self.task_responses: list[dict] = []
        self.fail_submit: Gemini3MError | None = None

    def get_balance(self, cdk: str) -> dict:
        return {
            "success": True,
            "product": "gemini_3_months",
            "total_uses": 5,
            "used_uses": 5 - self.balance_uses,
            "remaining_uses": self.balance_uses,
            "queue": {"queued": 12, "subscribing": 2, "updated_at": 1795140000},
        }

    def submit_task(self, cdk: str, **kwargs) -> dict:
        if self.fail_submit is not None:
            raise self.fail_submit
        self.submitted.append({"cdk": cdk, **kwargs})
        self.balance_uses = max(0, self.balance_uses - 1)
        return {
            "success": True,
            "task": {
                "task_id": 1421,
                "email": kwargs["email"],
                "status": "pending",
                "remaining_uses": self.balance_uses,
                "queue_position": 18,
                "queue_total": 30,
            },
        }

    def get_task(self, cdk: str, task_id) -> dict:
        if self.task_responses:
            return self.task_responses.pop(0)
        return {
            "success": True,
            "task": {
                "task_id": task_id,
                "email": "user@gmail.com",
                "status": "success",
                "message": "Activation completed",
                "error_code": "",
                "refunded": False,
                "remaining_uses": self.balance_uses,
                "queue_position": None,
                "queue_total": 0,
            },
        }


class TestGemini3MIntegration(unittest.IsolatedAsyncioTestCase):
    def test_lot_matching_and_credentials_parser(self) -> None:
        products = load_products()
        prod = match_product_by_lot("Gemini Pro 3 месяца (Google AI Pro) | Активация по CDK", products)
        self.assertIsNotNone(prod)
        self.assertEqual(prod["alias"], "gemini_3m")

        # 1. Authenticator secret in multiline message
        parsed = parse_g3m_credentials("testuser@gmail.com\nMySecretPass!9\nJBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
        self.assertEqual(parsed["email"], "testuser@gmail.com")
        self.assertEqual(parsed["password"], "MySecretPass!9")
        self.assertEqual(parsed["verification_method"], "authenticator")
        self.assertEqual(parsed["secret_key"], "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
        self.assertTrue(is_g3m_credentials_complete(parsed))

        # 2. Backup codes split across messages
        p1 = parse_g3m_credentials("Почта: buyer@gmail.com Пароль: Pass1234!")
        self.assertFalse(is_g3m_credentials_complete(p1))
        p2 = parse_g3m_credentials("12345678 87654321", existing=p1)
        merged = {**p1, **p2}
        self.assertEqual(merged["verification_method"], "backup_code")
        self.assertTrue(is_g3m_credentials_complete(merged))

        # 3. Confirmation words & messages
        self.assertTrue(is_g3m_confirmation_message("Да, всё верно!"))
        self.assertTrue(is_g3m_confirmation_message("Подтверждаю"))
        self.assertFalse(is_g3m_confirmation_message("а сколько ждать по времени?"))

        confirm_msg = format_g3m_confirm_message(merged)
        self.assertIn("buyer@gmail.com", confirm_msg)
        self.assertIn("Точно ли указаны пароль", confirm_msg)
        self.assertNotIn("Pass1234!", confirm_msg)  # password must be masked

        q_msg = format_g3m_queue_message(5, 20)
        self.assertIn("№5 из 20", q_msg)
        self.assertIn("НЕ закрывайте платёжный профиль", format_g3m_completed_message())

    def test_client_retries_202_and_translates_errors(self) -> None:
        client = Gemini3MClient()
        resp_202 = _FakeHttpResp({"success": False, "error_code": "submission_outcome_unknown"}, status=202)
        resp_ok = _FakeHttpResp({"success": True, "task": {"task_id": 77, "status": "pending"}})
        with patch("urllib.request.urlopen", side_effect=[resp_202, resp_ok]):
            with patch("time.sleep"):
                res = client.submit_task(
                    "G3M-TEST",
                    email="a@gmail.com",
                    password="pw",
                    verification_method="authenticator",
                    secret_key="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
                    idempotency_key="idem-key-12345678",
                )
        self.assertEqual(res["task"]["task_id"], 77)
        self.assertIn("пароль", translate_g3m_error("wrong_password").lower())

        err_401 = urllib.error.HTTPError(
            url="https://subcription.online/api/v1/gemini-3m/balance",
            code=401,
            msg="Unauthorized",
            hdrs={},
            fp=io.BytesIO(b'{"success":false,"error_code":"invalid_cdk","message":"Bad key"}'),
        )
        with patch("urllib.request.urlopen", side_effect=err_401):
            with self.assertRaises(Gemini3MError) as ctx:
                client.get_balance("BAD")
        self.assertEqual(ctx.exception.error_code, "invalid_cdk")

    def test_order_service_gemini_3m_lifecycle_and_secret_scrubbing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "g3m.db")
            cfg = Config(
                s2t_api_key="",
                funpay_golden_key="",
                usdt_rub_rate=87.0,
                dry_run=False,
                telegram_bot_token="123:abc",
                telegram_admin_id=100,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=10000.0,
            )
            fake_g3m = FakeGemini3MClient()
            service = OrderService(
                db,
                cfg,
                load_products(),
                g3m_client_factory=lambda: fake_g3m,
            )

            # 1. Order created -> awaiting_id
            p, created = service.create_incoming_order(
                external_ref="PLK-G3M-1",
                marketplace="playerok",
                chat_id="chat-1",
                buyer_username="alice",
                lot_description="Gemini Pro 3 месяца (Google AI Pro)",
                sale_price_rub=449.0,
            )
            self.assertTrue(created)
            self.assertEqual(p["state"], "awaiting_id")
            self.assertGreater(p["profit_rub"], 150.0)

            # 2. Buyer sends credentials -> awaiting_confirm (confirmation step!)
            p_conf, matched = service.apply_buyer_text(
                p["id"],
                "alice@gmail.com\nStrongPass99!\nJBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
            )
            self.assertTrue(matched)
            self.assertEqual(p_conf["state"], "awaiting_confirm")
            self.assertEqual(p_conf["requirements"]["g3m_confirmed"], "false")

            # 3. Buyer confirms -> ready
            p_ready, matched_conf = service.apply_buyer_text(p["id"], "Да, всё точно")
            self.assertTrue(matched_conf)
            self.assertEqual(p_ready["state"], "ready")
            self.assertEqual(p_ready["requirements"]["g3m_confirmed"], "true")

            # 4. Execute without CDK -> needs_cdk=True
            no_cdk = service.execute_gemini_3m_order(p["id"])
            self.assertFalse(no_cdk["ok"])
            self.assertTrue(no_cdk["needs_cdk"])

            # 5. Execute with CDK -> queued (processing)
            db.set_setting("g3m_cdk", "G3M-LIVE-KEY-1234")
            queued = service.execute_gemini_3m_order(p["id"])
            self.assertTrue(queued["ok"])
            self.assertTrue(queued["queued"])
            self.assertEqual(queued["queue_position"], 18)
            self.assertEqual(queued["queue_total"], 30)
            self.assertEqual(queued["pending"]["state"], "processing")

            # 6. Poll queue update (dropped from 18 -> 5 => should_notify_queue=True)
            fake_g3m.task_responses.append(
                {
                    "success": True,
                    "task": {
                        "task_id": 1421,
                        "status": "pending",
                        "queue_position": 5,
                        "queue_total": 30,
                    },
                }
            )
            upd = service.poll_processing_order(p["id"])
            self.assertFalse(upd["done"])
            self.assertTrue(upd["should_notify_queue"])
            self.assertEqual(upd["queue_position"], 5)

            # 7. Poll completion -> completed & secrets scrubbed
            done = service.poll_processing_order(p["id"])
            self.assertTrue(done["ok"])
            self.assertTrue(done["done"])
            self.assertTrue(done["transitioned"])
            final_row = db.get_pending(p["id"])
            self.assertEqual(final_row["state"], "completed")
            self.assertEqual(final_row["requirements"]["password"], "***")
            self.assertEqual(final_row["requirements"]["secret_key"], "***")
            self.assertEqual(final_row["requirements"]["g3m_cdk"], "***")

    async def test_tg_bot_g3m_command_launches_fifo_queue_and_notifies_buyer(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tg_g3m.db")
            cfg = Config(
                s2t_api_key="",
                funpay_golden_key="",
                usdt_rub_rate=87.0,
                dry_run=False,
                telegram_bot_token="123:abc",
                telegram_admin_id=777,
                funpay_poll_delay=5.0,
                auto_ask_buyer=True,
                withdraw_batch_rub=10000.0,
                playerok_enabled=True,
                playerok_token="plk",
            )
            fake_g3m = FakeGemini3MClient()
            service = OrderService(db, cfg, load_products(), g3m_client_factory=lambda: fake_g3m)

            p, _ = service.create_incoming_order(
                external_ref="PLK-Q1",
                marketplace="playerok",
                chat_id="plk-chat-1",
                buyer_username="bob",
                lot_description="Gemini Pro 3 месяца",
                sale_price_rub=449.0,
            )
            service.apply_buyer_text(p["id"], "bob@gmail.com\nPass123!\n12345678 87654321")
            service.apply_buyer_text(p["id"], "Подтверждаю")

            sent_chat_msgs: list[tuple[str, str]] = []
            plk_bridge = SimpleNamespace(
                is_configured=True,
                is_connected=True,
                username="seller",
                last_error=None,
                send_chat_message=AsyncMock(side_effect=lambda cid, txt: sent_chat_msgs.append((cid, txt)) or True),
                confirm_deal=AsyncMock(return_value=True),
            )
            fp_bridge = SimpleNamespace(is_configured=False, is_connected=False, username=None, last_error=None)

            dp = build_dispatcher(
                cfg,
                service,
                fp_bridge,
                playerok_bridge=plk_bridge,
            )

            # Find cmd_g3m and invoke it
            cmd_g3m = None
            for h in dp.sub_routers[0].message.handlers:
                if h.callback.__name__ == "cmd_g3m":
                    cmd_g3m = h.callback
                    break
            self.assertIsNotNone(cmd_g3m)

            fake_bot = MagicMock()
            fake_bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=999))
            fake_bot.edit_message_text = AsyncMock()
            msg = SimpleNamespace(
                text="/g3m G3M-NEW-KEY-9999",
                chat=SimpleNamespace(id=777),
                bot=fake_bot,
                delete=AsyncMock(),
                answer=AsyncMock(),
            )
            state = MagicMock()
            await cmd_g3m(msg, state)

            # CDK saved, task submitted, buyer notified with queue position
            self.assertEqual(db.get_setting("g3m_cdk"), "G3M-NEW-KEY-9999")
            self.assertEqual(len(fake_g3m.submitted), 1)
            self.assertTrue(any("№18 из 30" in txt for _, txt in sent_chat_msgs))
            msg.answer.assert_awaited()
            self.assertIn("Запущено подтверждённых заказов из очереди: <b>1</b>", msg.answer.call_args.args[0])

            # Test recovery completion sends warning not to close payment profile and confirms PLK deal
            poll_res = service.poll_processing_order(p["id"])
            await _handle_recovery_result(
                bot=fake_bot,
                admin_id=777,
                config=cfg,
                service=service,
                funpay_bridge=fp_bridge,
                res=poll_res,
                playerok_bridge=plk_bridge,
            )
            self.assertTrue(any("НЕ закрывайте платёжный профиль" in txt for _, txt in sent_chat_msgs))
            plk_bridge.confirm_deal.assert_awaited_with("PLK-Q1")


if __name__ == "__main__":
    unittest.main()
