import io
import sqlite3
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from config import Config, load_products, match_product_by_lot
from db import OrderDB
from order_service import OrderService, is_invalid_player_error
from shop2topup_client import Shop2TopupClient, Shop2TopupError


class FakeShop2TopupClient:
    def __init__(self, *, unit_price: str = "1.80", fail_validate: bool = False):
        self.unit_price = unit_price
        self.fail_validate = fail_validate
        self.created_orders: list[dict] = []
        self.poll_count = 0

    def get_item_price(self, item_id: int) -> dict:
        return {"data": {"unit_price": self.unit_price}}

    def validate_player(self, item_id: int, requirements: dict[str, str]) -> dict:
        if self.fail_validate:
            raise Shop2TopupError(400, "INVALID_PLAYER", "Player not found")
        return {"data": {"player_name": "ProGamer", "region": "RU"}}

    def create_order(
        self,
        order_id: str,
        item_id: int,
        quantity: int,
        requirements: dict[str, str],
        expected_unit_price: str,
    ) -> dict:
        self.created_orders.append(
            {
                "order_id": order_id,
                "item_id": item_id,
                "quantity": quantity,
                "requirements": requirements,
                "expected_unit_price": expected_unit_price,
            }
        )
        return {"order": {"order_id": order_id, "status": "pending"}}

    def get_order(self, order_id: str) -> dict:
        self.poll_count += 1
        return {"order": {"order_id": order_id, "status": "completed"}}


class TestOrderService(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = OrderDB(Path(self.tmp.name) / "test.db")
        self.products = load_products()
        self.config = Config(
            s2t_api_key="test.secret",
            funpay_golden_key="",
            usdt_rub_rate=85.0,
            dry_run=True,
            telegram_bot_token="123:abc",
            telegram_admin_id=777,
            funpay_poll_delay=5.0,
            auto_ask_buyer=True,
            withdraw_batch_rub=1000.0,
        )
        self.fake_client = FakeShop2TopupClient()
        self.service = OrderService(
            self.db,
            self.config,
            self.products,
            client_factory=lambda: self.fake_client,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_lot_matching(self) -> None:
        mlbb = match_product_by_lot("Weekly Diamond Pass Mobile Legends RU быстро", self.products)
        self.assertIsNotNone(mlbb)
        self.assertEqual(mlbb["alias"], "mlbb_ru_weekly")

        wos99 = match_product_by_lot("Whiteout Survival 99 Frost Stars", self.products)
        wos299 = match_product_by_lot("Whiteout Survival 299 Frost Stars", self.products)
        self.assertEqual(wos99["alias"], "wos_99")
        self.assertEqual(wos299["alias"], "wos_299")

        unknown = match_product_by_lot("Случайный аккаунт Steam", self.products)
        self.assertIsNone(unknown)

    def test_incoming_order_idempotency_and_buyer_text(self) -> None:
        p1, created1 = self.service.create_incoming_order(
            external_ref="FP-1001",
            marketplace="funpay",
            chat_id="555",
            buyer_username="vasya",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=220.0,
        )
        p2, created2 = self.service.create_incoming_order(
            external_ref="FP-1001",
            marketplace="funpay",
            chat_id="555",
            buyer_username="vasya",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=220.0,
        )
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(p1["id"], p2["id"])
        self.assertEqual(p1["state"], "awaiting_id")

        unchanged, matched_noise = self.service.apply_buyer_text(p1["id"], "привет, 2 мин")
        self.assertFalse(matched_noise)
        self.assertEqual(unchanged["state"], "awaiting_id")

        ready, matched_id = self.service.apply_buyer_text(p1["id"], "123456789 (1234)")
        self.assertTrue(matched_id)
        self.assertEqual(ready["state"], "ready")
        self.assertEqual(ready["player_name"], "ProGamer")
        self.assertGreater(ready["profit_rub"], 0)

    def test_validate_error_handled_cleanly(self) -> None:
        self.fake_client.fail_validate = True
        p, _ = self.service.create_incoming_order(
            external_ref="FP-1002",
            marketplace="funpay",
            chat_id="556",
            buyer_username="petya",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=220.0,
        )
        updated, matched = self.service.apply_buyer_text(p["id"], "123456789 1234")
        self.assertTrue(matched)
        self.assertEqual(updated["state"], "error")
        self.assertIn("INVALID_PLAYER", updated["last_error"])

    def test_dry_run_does_not_spend_or_write_orders(self) -> None:
        p, _ = self.service.create_incoming_order(
            external_ref="FP-1003",
            marketplace="funpay",
            chat_id="557",
            buyer_username="ivan",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=220.0,
        )
        self.service.apply_buyer_text(p["id"], "123456789 1234")
        res = self.service.execute_pending_order(p["id"])
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertEqual(len(self.fake_client.created_orders), 0)
        self.assertIsNone(self.db.find_by_external_ref("FP-1003"))

    def test_negative_margin_requires_force(self) -> None:
        self.config.dry_run = False
        self.fake_client.unit_price = "5.00"
        p, _ = self.service.create_incoming_order(
            external_ref="FP-1004",
            marketplace="funpay",
            chat_id="558",
            buyer_username="olga",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=100.0,
        )
        self.service.apply_buyer_text(p["id"], "123456789 1234")
        blocked = self.service.execute_pending_order(p["id"], poll_interval_s=0)
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked.get("needs_force"))
        self.assertEqual(len(self.fake_client.created_orders), 0)

        forced = self.service.execute_pending_order(
            p["id"], force_negative=True, poll_interval_s=0
        )
        self.assertTrue(forced["ok"])
        self.assertEqual(len(self.fake_client.created_orders), 1)

    def test_claim_guard_and_live_execution_prevents_duplicates(self) -> None:
        self.config.dry_run = False
        p, _ = self.service.create_incoming_order(
            external_ref="FP-1005",
            marketplace="funpay",
            chat_id="559",
            buyer_username="dima",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=230.0,
        )
        self.service.apply_buyer_text(p["id"], "123456789 1234")

        self.assertTrue(self.db.claim_pending_for_processing(p["id"]))
        self.assertFalse(self.db.claim_pending_for_processing(p["id"]))

        self.db.update_pending(p["id"], state="ready")
        create_order = self.fake_client.create_order

        def assert_saved_before_purchase(**kwargs):
            reopened_db = OrderDB(self.db.db_path)
            saved = reopened_db.get_pending(p["id"])
            intent = reopened_db.find_active_by_external_ref("FP-1005")
            self.assertEqual(saved["state"], "processing")
            self.assertEqual(saved["s2t_order_id"], kwargs["order_id"])
            self.assertEqual(intent["order_id"], kwargs["order_id"])
            self.assertEqual(intent["status"], "intent")
            return create_order(**kwargs)

        with patch.object(self.fake_client, "create_order", side_effect=assert_saved_before_purchase):
            live = self.service.execute_pending_order(p["id"], poll_interval_s=0)
        self.assertTrue(live["ok"])
        self.assertEqual(live["status"], "completed")
        self.assertEqual(len(self.fake_client.created_orders), 1)
        order_row = self.db.find_by_external_ref("FP-1005")
        self.assertIsNotNone(order_row)
        self.assertEqual(order_row["status"], "completed")

        dup = self.service.execute_pending_order(p["id"], poll_interval_s=0)
        self.assertFalse(dup["ok"])
        self.assertTrue(dup.get("duplicate"))
        self.assertEqual(len(self.fake_client.created_orders), 1)

    def test_failed_intent_insert_rolls_back_pending_claim(self) -> None:
        self.config.dry_run = False
        for ref in ("FP-ATOMIC-1", "FP-ATOMIC-2"):
            pending, _ = self.service.create_incoming_order(
                external_ref=ref,
                marketplace="funpay",
                chat_id=ref,
                buyer_username="buyer",
                lot_description="Weekly Diamond Pass RU",
                sale_price_rub=230.0,
            )
            self.service.apply_buyer_text(pending["id"], "123456789 1234")

        with patch("order_service.uuid.uuid4", return_value="same-order-id"):
            first = self.db.get_pending_by_ref("FP-ATOMIC-1")
            self.assertTrue(self.service.execute_pending_order(first["id"], poll_interval_s=0)["ok"])
            with self.assertRaises(sqlite3.IntegrityError):
                self.service.execute_pending_order(pending["id"], poll_interval_s=0)

        restored = self.db.get_pending(pending["id"])
        self.assertEqual(restored["state"], "ready")
        self.assertIsNone(restored["s2t_order_id"])
        self.assertIsNone(self.db.find_by_external_ref("FP-ATOMIC-2"))
        self.assertEqual(len(self.fake_client.created_orders), 1)

    def test_initial_buyer_text_note_carryover_and_error_classification(self) -> None:
        p, created = self.service.create_incoming_order(
            external_ref="FP-2001",
            marketplace="funpay",
            chat_id="777",
            buyer_username="alex",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=230.0,
            initial_buyer_text="ID игрока: 123456789\nZone ID: 1234",
        )
        self.assertTrue(created)
        self.assertEqual(p["state"], "ready")
        self.assertEqual(p["requirements"], {"player_id": "123456789", "zone_id": "1234"})
        self.assertEqual(p["player_name"], "ProGamer")

        p_unk, _ = self.service.create_incoming_order(
            external_ref="FP-2002",
            marketplace="funpay",
            chat_id="778",
            buyer_username="max",
            lot_description="Непонятный лот",
            sale_price_rub=230.0,
        )
        self.service.apply_buyer_text(p_unk["id"], "123456789 1234")
        assigned = self.service.assign_product(p_unk["id"], "mlbb_ru_weekly")
        self.assertEqual(assigned["state"], "ready")
        self.assertEqual(assigned["requirements"], {"player_id": "123456789", "zone_id": "1234"})

        self.assertTrue(is_invalid_player_error("[400] INVALID_PLAYER: Player not found"))
        self.assertFalse(is_invalid_player_error("[403] IP_NOT_ALLOWED: IP address not in allowlist"))
        self.assertFalse(is_invalid_player_error("[400] INSUFFICIENT_BALANCE: Not enough funds"))

    def test_split_messages_zone_first_player_first_and_correction(self) -> None:
        p1, _ = self.service.create_incoming_order(
            external_ref="FP-3001",
            marketplace="funpay",
            chat_id="801",
            buyer_username="zfirst",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=230.0,
        )
        step1, matched1 = self.service.apply_buyer_text(p1["id"], "1234")
        self.assertFalse(matched1)
        self.assertEqual(step1["state"], "awaiting_id")
        self.assertEqual(step1["requirements"], {"zone_id": "1234"})

        step2, matched2 = self.service.apply_buyer_text(p1["id"], "123456789")
        self.assertTrue(matched2)
        self.assertEqual(step2["state"], "ready")
        self.assertEqual(step2["requirements"], {"player_id": "123456789", "zone_id": "1234"})

        p2, _ = self.service.create_incoming_order(
            external_ref="FP-3002",
            marketplace="funpay",
            chat_id="802",
            buyer_username="pfirst",
            lot_description="Lunite Subscription Wuthering Waves",
            sale_price_rub=490.0,
        )
        s1, m1 = self.service.apply_buyer_text(p2["id"], "901234567")
        self.assertFalse(m1)
        self.assertEqual(s1["requirements"], {"player_id": "901234567"})
        s2, m2 = self.service.apply_buyer_text(p2["id"], "Европа")
        self.assertTrue(m2)
        self.assertEqual(s2["state"], "ready")
        self.assertEqual(s2["requirements"], {"player_id": "901234567", "zone_id": "Europe"})

        # Buyer corrects typo before execution
        fixed, m_fix = self.service.apply_buyer_text(p1["id"], "ой ошибся 222222222 2222")
        self.assertTrue(m_fix)
        self.assertEqual(fixed["requirements"], {"player_id": "222222222", "zone_id": "2222"})

        # Completed order ignores subsequent messages
        self.db.update_pending(p1["id"], state="completed")
        after_done, m_done = self.service.apply_buyer_text(p1["id"], "333333333 3333")
        self.assertFalse(m_done)
        self.assertEqual(after_done["requirements"], {"player_id": "222222222", "zone_id": "2222"})

    def test_funpay_lot_summaries_match_their_own_product(self) -> None:
        for prod in self.products:
            lot_cfg = prod.get("funpay_lot")
            if not lot_cfg:
                continue
            matched = match_product_by_lot(lot_cfg["summary_ru"], self.products)
            self.assertIsNotNone(matched, f"No match for {prod['alias']}")
            self.assertEqual(matched["alias"], prod["alias"])

    def test_retry_after_error_status_allowed_while_active_duplicates_blocked(self) -> None:
        self.config.dry_run = False
        p, _ = self.service.create_incoming_order(
            external_ref="FP-RETRY-100",
            marketplace="funpay",
            chat_id="901",
            buyer_username="retrier",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=230.0,
        )
        self.service.apply_buyer_text(p["id"], "123456789 1234")

        def fail_once(**_kwargs):
            raise Shop2TopupError(400, "INSUFFICIENT_BALANCE", "Low balance")

        with patch.object(self.fake_client, "create_order", side_effect=fail_once):
            first = self.service.execute_pending_order(p["id"], poll_interval_s=0)

        self.assertFalse(first["ok"])
        self.assertEqual(first["pending"]["state"], "error")
        err_row = self.db.find_by_external_ref("FP-RETRY-100")
        self.assertIsNotNone(err_row)
        self.assertEqual(err_row["status"], "error:INSUFFICIENT_BALANCE")
        self.assertIsNone(self.db.find_active_by_external_ref("FP-RETRY-100"))

        # Second attempt succeeds and writes a second row in orders
        second = self.service.execute_pending_order(p["id"], poll_interval_s=0)
        self.assertTrue(second["ok"])
        self.assertEqual(second["status"], "completed")
        self.assertEqual(len(self.fake_client.created_orders), 1)
        self.assertEqual(len(self.db.recent_orders(10)), 2)
        self.assertEqual(self.db.find_active_by_external_ref("FP-RETRY-100")["status"], "completed")
        self.assertEqual(self.db.find_by_external_ref("FP-RETRY-100")["status"], "completed")

        # Duplicate check still blocks when an order is in 'processing' or 'completed'
        self.db.update_pending(p["id"], state="ready")
        dup_completed = self.service.execute_pending_order(p["id"], poll_interval_s=0)
        self.assertFalse(dup_completed["ok"])
        self.assertTrue(dup_completed.get("duplicate"))

        # Also test protection when orders table has an active 'processing' row
        p_proc, _ = self.service.create_incoming_order(
            external_ref="FP-PROC-DUP",
            marketplace="funpay",
            chat_id="902",
            buyer_username="procuser",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=230.0,
        )
        self.service.apply_buyer_text(p_proc["id"], "123456789 1234")
        self.db.save_intent(
            order_id="existing-proc-id",
            external_ref="FP-PROC-DUP",
            marketplace="funpay",
            item_id=294,
            item_name="Weekly Diamond Pass (RU)",
            quantity=1,
            requirements={"player_id": "123456789", "zone_id": "1234"},
            unit_cost_usd=1.8,
            usdt_rub_rate=85.0,
            sale_price_rub=230.0,
            net_payout_rub=203.0,
            profit_rub=50.0,
        )
        self.db.update_status("existing-proc-id", "processing")
        dup_proc = self.service.execute_pending_order(p_proc["id"], poll_interval_s=0)
        self.assertFalse(dup_proc["ok"])
        self.assertTrue(dup_proc.get("duplicate"))
        self.assertEqual(dup_proc["pending"]["state"], "processing")

    def test_network_errors_caught_in_client_and_order_service(self) -> None:
        self.config.dry_run = False
        real_client_service = OrderService(
            self.db,
            self.config,
            self.products,
            client_factory=lambda: Shop2TopupClient("test.secret"),
        )

        class _PriceOkResp:
            status = 200

            def read(self) -> bytes:
                return b'{"data":{"unit_price":"1.80"}}'

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with patch("urllib.request.urlopen", return_value=_PriceOkResp()):
            p, _ = real_client_service.create_incoming_order(
                external_ref="FP-NET-1",
                marketplace="funpay",
                chat_id="903",
                buyer_username="netuser",
                lot_description="Weekly Diamond Pass RU",
                sale_price_rub=230.0,
            )

        # 1. URLError / TimeoutError / OSError via real Shop2TopupClient._request on validate/price
        for idx, exc in enumerate(
            [
                urllib.error.URLError("dns fail"),
                TimeoutError("timed out"),
                OSError("conn reset"),
            ]
        ):
            with self.subTest(exc=type(exc).__name__):
                with patch("urllib.request.urlopen", side_effect=exc):
                    updated, matched = real_client_service.apply_buyer_text(p["id"], "123456789 1234")
                    self.assertTrue(matched)
                    self.assertEqual(updated["state"], "error")
                    self.assertFalse(is_invalid_player_error(updated["last_error"]))

                    exec_res = real_client_service.execute_pending_order(p["id"], poll_interval_s=0)
                    self.assertFalse(exec_res["ok"])
                    self.assertEqual(exec_res["pending"]["state"], "error")

                    report = real_client_service.get_prices_report()
                    self.assertTrue(all(r.get("error") for r in report))

        # 2. HTTPError still raises Shop2TopupError with HTTP status & code and closes stream
        http_err = urllib.error.HTTPError(
            url="https://shop2topup.com/api/endpoints/v1/player/validate",
            code=400,
            msg="Bad Request",
            hdrs={},
            fp=io.BytesIO(b'{"error":{"code":"INVALID_PLAYER","message":"Bad ID"}}'),
        )
        with patch.object(http_err, "close", wraps=http_err.close) as close_spy:
            with patch("urllib.request.urlopen", side_effect=http_err):
                with self.assertRaises(Shop2TopupError) as ctx:
                    Shop2TopupClient("test.secret").validate_player(294, {"player_id": "1", "zone_id": "2"})
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(ctx.exception.code, "INVALID_PLAYER")
            self.assertEqual(close_spy.call_count, 1)

        # 2b. HTTPError 429 with hdrs=None safely retries, closes stream, and does not raise AttributeError
        err_429 = urllib.error.HTTPError(
            url="https://shop2topup.com/api/endpoints/v1/account",
            code=429,
            msg="Too Many Requests",
            hdrs=None,
            fp=io.BytesIO(b'{"error":{"code":"RATE_LIMIT","message":"Slow down"}}'),
        )
        with patch.object(err_429, "close", wraps=err_429.close) as close_429_spy:
            with patch("urllib.request.urlopen", side_effect=[err_429, _PriceOkResp()]):
                with patch("time.sleep") as sleep_mock:
                    res_after_429 = Shop2TopupClient("test.secret").get_item_price(294)
            self.assertEqual(res_after_429["data"]["unit_price"], "1.80")
            sleep_mock.assert_called_once_with(5)
            self.assertEqual(close_429_spy.call_count, 1)

        # 3. A timed-out purchase remains active until its original ID is reconciled.
        self.db.update_pending(p["id"], state="ready")
        with patch(
            "urllib.request.urlopen",
            side_effect=[_PriceOkResp(), TimeoutError("create timed out")],
        ):
            exec_create_err = real_client_service.execute_pending_order(p["id"], poll_interval_s=0)
        self.assertFalse(exec_create_err["ok"])
        order_id = exec_create_err["order_id"]
        self.assertEqual(exec_create_err["pending"]["state"], "processing")
        self.assertEqual(exec_create_err["pending"]["s2t_order_id"], order_id)
        self.assertEqual(self.db.find_active_by_external_ref("FP-NET-1")["status"], "processing")

        with patch("urllib.request.urlopen") as request:
            retry = real_client_service.execute_pending_order(p["id"], poll_interval_s=0)
        self.assertTrue(retry["duplicate"])
        request.assert_not_called()

        with patch.object(
            Shop2TopupClient,
            "get_order",
            side_effect=[
                Shop2TopupError(404, "ORDER_NOT_FOUND", "Not yet visible"),
                {"order": {"order_id": order_id, "status": "completed"}},
            ],
        ) as get_order:
            self.assertFalse(real_client_service.poll_processing_order(p["id"])["done"])
            checked = self.db.get_pending(p["id"])
            self.assertIsNotNone(checked["last_s2t_check_at"])
            self.assertIn("ORDER_NOT_FOUND", checked["last_error"])
            self.assertTrue(real_client_service.poll_processing_order(p["id"])["done"])
        self.assertEqual([call.args for call in get_order.call_args_list], [(order_id,), (order_id,)])
        self.assertEqual(self.db.get_pending(p["id"])["state"], "completed")

    def test_processing_order_recovery_after_restart_and_state_guards(self) -> None:
        self.config.dry_run = False
        p, _ = self.service.create_incoming_order(
            external_ref="FP-RECOVER-1",
            marketplace="funpay",
            chat_id="904",
            buyer_username="slowbuyer",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=230.0,
        )
        self.service.apply_buyer_text(p["id"], "123456789 1234")

        with patch.object(
            self.fake_client,
            "get_order",
            return_value={"order": {"order_id": "x", "status": "pending"}},
        ):
            stuck = self.service.execute_pending_order(
                p["id"], poll_attempts=1, poll_interval_s=0
            )
        self.assertFalse(stuck["ok"])
        self.assertEqual(stuck["pending"]["state"], "processing")
        self.assertEqual(stuck["pending"]["s2t_order_id"], stuck["order_id"])

        # Guards prevent mutating a 'processing' order
        self.assertEqual(self.service.assign_product(p["id"], "mlbb_ru_55")["state"], "processing")
        self.assertEqual(self.service.refresh_quote_and_validate(p["id"])["state"], "processing")

        # Simulate restart with fresh OrderDB + OrderService
        db2 = OrderDB(self.db.db_path)
        service2 = OrderService(
            db2,
            self.config,
            self.products,
            client_factory=lambda: self.fake_client,
        )

        # Excluded while in-flight
        self.assertEqual(
            service2.poll_all_processing_orders(exclude_pending_ids={p["id"]}),
            [],
        )

        with patch.object(
            self.fake_client,
            "get_order",
            return_value={
                "order": {
                    "order_id": stuck["order_id"],
                    "status": "completed",
                    "vouchers": ["CODE-123"],
                }
            },
        ):
            results = service2.poll_all_processing_orders()

        self.assertEqual(len(results), 1)
        res = results[0]
        self.assertTrue(res["ok"])
        self.assertTrue(res["done"])
        self.assertTrue(res["transitioned"])
        self.assertEqual(res["vouchers"], ["CODE-123"])
        self.assertEqual(res["pending"]["state"], "completed")
        self.assertEqual(db2.find_active_by_external_ref("FP-RECOVER-1")["status"], "completed")

        # Second poll is idempotent (no further transitions)
        self.assertEqual(service2.poll_all_processing_orders(), [])
        second_single = service2.poll_processing_order(p["id"])
        self.assertFalse(second_single["transitioned"])

        # Partial status maps cleanly to error rather than staying processing
        p_part, _ = self.service.create_incoming_order(
            external_ref="FP-PARTIAL-1",
            marketplace="funpay",
            chat_id="905",
            buyer_username="partbuyer",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=230.0,
        )
        self.service.apply_buyer_text(p_part["id"], "123456789 1234")
        with patch.object(
            self.fake_client,
            "get_order",
            return_value={"order": {"order_id": "y", "status": "partial"}},
        ):
            part_res = self.service.execute_pending_order(
                p_part["id"], poll_attempts=1, poll_interval_s=0
            )
        self.assertFalse(part_res["ok"])
        self.assertEqual(part_res["pending"]["state"], "error")

    def test_execute_guards_terminal_and_processing_states_and_atomic_transition(self) -> None:
        self.config.dry_run = False
        p_cancel, _ = self.service.create_incoming_order(
            external_ref="FP-CANCEL-GUARD",
            marketplace="funpay",
            chat_id="906",
            buyer_username="cuser",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=230.0,
        )
        self.service.apply_buyer_text(p_cancel["id"], "123456789 1234")
        self.service.cancel_pending_order(p_cancel["id"])

        with patch.object(self.fake_client, "get_item_price", side_effect=AssertionError("must not quote")):
            cancel_res = self.service.execute_pending_order(p_cancel["id"], poll_interval_s=0)
        self.assertFalse(cancel_res["ok"])
        self.assertTrue(cancel_res.get("cancelled"))
        self.assertEqual(self.db.get_pending(p_cancel["id"])["state"], "cancelled")

        for state, flag in (("processing", "already_processing"), ("completed", "duplicate")):
            self.db.update_pending(p_cancel["id"], state=state)
            with patch.object(self.fake_client, "get_item_price", side_effect=AssertionError("must not quote")):
                res = self.service.execute_pending_order(p_cancel["id"], poll_interval_s=0)
            self.assertFalse(res["ok"])
            self.assertTrue(res.get(flag))

        # If another caller transitions the pending row while execute_pending_order is polling,
        # execute_pending_order returns transitioned=False and preserves the winning state.
        p_race, _ = self.service.create_incoming_order(
            external_ref="FP-EXEC-RACE",
            marketplace="funpay",
            chat_id="907",
            buyer_username="ruser",
            lot_description="Weekly Diamond Pass RU",
            sale_price_rub=230.0,
        )
        self.service.apply_buyer_text(p_race["id"], "123456789 1234")

        def get_order_after_external_transition(order_id: str) -> dict:
            self.db.transition_processing_pending(p_race["id"], target_state="completed", last_error=None)
            return {"order": {"order_id": order_id, "status": "completed"}}

        with patch.object(self.fake_client, "get_order", side_effect=get_order_after_external_transition):
            race_res = self.service.execute_pending_order(p_race["id"], poll_interval_s=0)
        self.assertTrue(race_res["ok"])
        self.assertFalse(race_res["transitioned"])

    def test_funpay_usdt_trc20_default_fee_6_pct_plus_85_rub(self) -> None:
        from pricing import calc_funpay, recommend_funpay_price

        fb = calc_funpay(1.0, 1000.0, usdt_rub_rate=87.0, withdraw_batch_rub=1000.0)
        # 1000 RUB minus 6% and a fixed 85 RUB, regardless of the USDT rate.
        self.assertAlmostEqual(fb.net_payout_rub, 855.0, places=2)
        self.assertAlmostEqual(fb.profit_rub, 768.0, places=2)
        rec = recommend_funpay_price(1.0, 10.0, usdt_rub_rate=87.0, withdraw_batch_rub=1000.0)
        self.assertAlmostEqual(rec, round((87.0 * 1.10) / 0.855, 2), places=2)

    def test_complete_pending_manually_applies_cost_and_fees(self) -> None:
        self.config.s2t_auto_buy = False
        p, _ = self.service.create_incoming_order(
            external_ref="FP-MAN-COST-1",
            marketplace="funpay",
            chat_id="990",
            buyer_username="mbuyer",
            lot_description="60 UC",
            sale_price_rub=150.0,
            product_alias="pubg_60",
        )
        res = self.service.complete_pending_manually(p["id"])
        self.assertTrue(res["ok"])
        ord_row = self.db.find_active_by_external_ref("FP-MAN-COST-1")
        self.assertIsNotNone(ord_row)
        self.assertEqual(ord_row["status"], "manual_completed")
        # pubg_60 manual_cost_usd=0.98, rate=85.0 (test config), retention=1-0.06-0.085=0.855
        self.assertAlmostEqual(ord_row["unit_cost_usd"], 0.98, places=4)
        self.assertAlmostEqual(ord_row["net_payout_rub"], 150.0 * 0.855, places=2)
        self.assertAlmostEqual(ord_row["profit_rub"], 150.0 * 0.855 - 0.98 * 85.0, places=2)
        self.assertAlmostEqual(res["pending"]["profit_rub"], ord_row["profit_rub"], places=2)


if __name__ == "__main__":
    unittest.main()
