"""Order orchestration service shared by Telegram bot and tests."""
from __future__ import annotations

import sqlite3
import time
import urllib.error
import uuid
from collections.abc import Callable
from typing import Any

from config import Config, find_product_by_alias, match_product_by_lot
from db import OrderDB
from gemini_3m_client import (
    Gemini3MClient,
    Gemini3MError,
    mask_cdk,
    translate_g3m_error,
)
from id_parser import (
    is_g3m_confirmation_message,
    is_g3m_credentials_complete,
    parse_g3m_credentials,
    parse_partial_field,
    parse_requirements,
)
from pricing import FeeBreakdown, calc_funpay, calc_playerok, recommend_funpay_price
from shop2topup_client import Shop2TopupClient, Shop2TopupError

TERMINAL_S2T_STATUSES = ("completed", "partial", "refunded", "failed")
_MUTABLE_PENDING_STATES = (
    "awaiting_product",
    "awaiting_id",
    "awaiting_confirm",
    "ready",
    "error",
)

_NON_PLAYER_ERROR_MARKERS = (
    "IP_NOT_ALLOWED",
    "INSUFFICIENT_BALANCE",
    "BALANCE",
    "PRICE",
    "RATE_LIMIT",
    "UNAUTHORIZED",
    "FORBIDDEN",
    "[401]",
    "[403]",
    "[429]",
    "[500]",
    "[502]",
    "[503]",
    "[504]",
    "TIMEOUT",
    "NETWORK_ERROR",
    "INVALID_JSON",
    "S2T_API_KEY",
)

_PLAYER_ERROR_MARKERS = (
    "INVALID_PLAYER",
    "PLAYER_NOT_FOUND",
    "USER_NOT_FOUND",
    "INVALID_SERVER",
    "INVALID_ZONE",
    "ZONE_NOT_FOUND",
    "ACCOUNT_NOT_FOUND",
)


def is_invalid_player_error(error_text: str | None) -> bool:
    """True only when S2T reports the player ID/zone is invalid (not auth/balance/IP/network errors)."""
    if not error_text:
        return False
    upper = error_text.upper()
    if any(marker in upper for marker in _NON_PLAYER_ERROR_MARKERS):
        return False
    if any(marker in upper for marker in _PLAYER_ERROR_MARKERS):
        return True
    return "[400]" in upper or "[404]" in upper or "[422]" in upper


def _append_buyer_note(existing_note: str | None, new_text: str) -> str:
    chunk = (new_text or "").strip()
    if not chunk:
        return existing_note or ""
    if not existing_note:
        return chunk[-1000:]
    if chunk in existing_note:
        return existing_note
    return f"{existing_note}\n{chunk}"[-1000:]


def extract_unit_price(price_resp: dict[str, Any]) -> str:
    data = price_resp.get("price") or price_resp.get("data") or price_resp
    for key in ("unit_price", "price", "reseller_price"):
        if key in data and data[key] is not None:
            return str(data[key])
    raise RuntimeError(f"Не удалось прочитать цену из ответа: {price_resp}")


class OrderService:
    def __init__(
        self,
        db: OrderDB,
        config: Config,
        products: list[dict[str, Any]],
        client_factory: Callable[[], Shop2TopupClient] | None = None,
        g3m_client_factory: Callable[[], Gemini3MClient] | None = None,
    ):
        self.db = db
        self.config = config
        self.products = products
        self._client_factory = client_factory
        self._g3m_client_factory = g3m_client_factory

    def _get_client(self) -> Shop2TopupClient:
        if self._client_factory is not None:
            return self._client_factory()
        if not self.config.s2t_api_key:
            raise RuntimeError("Не задан S2T_API_KEY в .env.")
        return Shop2TopupClient(self.config.s2t_api_key)

    def _get_g3m_client(self) -> Gemini3MClient:
        if self._g3m_client_factory is not None:
            return self._g3m_client_factory()
        return Gemini3MClient()

    def _is_g3m(self, pending: dict[str, Any] | None) -> bool:
        if not pending:
            return False
        alias = str(pending.get("product_alias") or "").strip()
        if not alias:
            return False
        prod = find_product_by_alias(alias, self.products)
        if prod and prod.get("provider") == "gemini_3m":
            return True
        return alias == "gemini_3m"

    def get_g3m_cdk(self, pending: dict[str, Any] | None = None) -> str:
        if pending:
            reqs = dict(pending.get("requirements") or {})
            local_cdk = str(reqs.get("g3m_cdk") or "").strip()
            if local_cdk:
                return local_cdk
        saved = str(self.db.get_setting("g3m_cdk") or "").strip()
        if saved:
            return saved
        return str(getattr(self.config, "g3m_cdk", "") or "").strip()

    @staticmethod
    def _scrub_g3m_secrets(reqs: dict[str, Any]) -> dict[str, Any]:
        cleaned = dict(reqs or {})
        for secret_field in ("password", "secret_key", "backup_code_1", "backup_code_2", "g3m_cdk"):
            if cleaned.get(secret_field):
                cleaned[secret_field] = "***"
        return cleaned

    def _calc_breakdown(
        self,
        marketplace: str,
        total_usd: float,
        sale_rub: float,
        *,
        sale_fee_pct: float | None = None,
    ) -> FeeBreakdown:
        mkt = str(marketplace or "").strip().lower()
        if mkt.startswith("playerok"):
            kwargs: dict[str, Any] = {
                "usdt_rub_rate": self.config.usdt_rub_rate,
                "withdraw_batch_rub": self.config.withdraw_batch_rub,
                "withdraw_method": self.config.playerok_withdraw_method,
            }
            if sale_fee_pct is not None:
                kwargs["sale_fee_pct"] = float(sale_fee_pct)
            return calc_playerok(total_usd, sale_rub, **kwargs)
        return calc_funpay(
            total_usd,
            sale_rub,
            usdt_rub_rate=self.config.usdt_rub_rate,
            withdraw_batch_rub=self.config.withdraw_batch_rub,
        )

    @staticmethod
    def _has_all_required_fields(pending: dict[str, Any]) -> bool:
        reqs = dict(pending.get("requirements") or {})
        if str(pending.get("product_alias") or "") == "gemini_3m":
            return is_g3m_credentials_complete(reqs)
        if not pending.get("item_id"):
            return False
        req_fields = list(pending.get("required_fields") or [])
        return all(bool(str(reqs.get(field, "")).strip()) for field in req_fields)

    def create_incoming_order(
        self,
        *,
        external_ref: str,
        marketplace: str,
        chat_id: str | None,
        buyer_username: str | None,
        lot_description: str,
        sale_price_rub: float,
        quantity: int = 1,
        product_alias: str | None = None,
        initial_buyer_text: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        product = (
            find_product_by_alias(product_alias, self.products)
            if product_alias
            else match_product_by_lot(lot_description, self.products)
        )

        if product is None:
            initial_state = "awaiting_product"
            item_id = None
            item_name = None
            req_fields: list[str] = []
            alias = None
        else:
            alias = product["alias"]
            item_id = int(product["item_id"])
            item_name = str(product["name"])
            req_fields = list(product.get("required_fields") or [])
            initial_state = "awaiting_id" if req_fields else "ready"

        pending, created = self.db.create_or_get_pending(
            external_ref=external_ref,
            marketplace=marketplace,
            chat_id=chat_id,
            buyer_username=buyer_username,
            lot_description=lot_description,
            sale_price_rub=float(sale_price_rub),
            quantity=max(1, int(quantity)),
            product_alias=alias,
            item_id=item_id,
            item_name=item_name,
            required_fields=req_fields,
            state=initial_state,
        )
        if created:
            note = (initial_buyer_text or "").strip()
            if note:
                updated_note = self.db.update_pending(pending["id"], buyer_note=note[-1000:])
                if updated_note is not None:
                    pending = updated_note
            if product is not None:
                if note and req_fields:
                    pending, matched = self.apply_buyer_text(pending["id"], note)
                    if not matched:
                        pending = self.refresh_quote_and_validate(pending["id"])
                else:
                    pending = self.refresh_quote_and_validate(pending["id"])
        return pending, created

    def assign_product(self, pending_id: int, alias: str) -> dict[str, Any]:
        pending = self.db.get_pending(pending_id)
        if pending is None:
            raise ValueError(f"Заказ #{pending_id} не найден.")
        if pending["state"] in ("completed", "cancelled", "processing"):
            return pending
        product = find_product_by_alias(alias, self.products)
        if product is None:
            raise ValueError(f"Товар '{alias}' не найден в products.json.")

        req_fields = list(product.get("required_fields") or [])
        existing_reqs = dict(pending.get("requirements") or {})
        if product.get("provider") == "gemini_3m":
            kept_reqs = dict(existing_reqs)
            if not is_g3m_credentials_complete(kept_reqs) and pending.get("buyer_note"):
                parsed_g3m = parse_g3m_credentials(str(pending["buyer_note"]), existing=kept_reqs)
                if parsed_g3m:
                    kept_reqs.update(parsed_g3m)
            next_state = "awaiting_confirm" if is_g3m_credentials_complete(kept_reqs) else "awaiting_id"
        else:
            kept_reqs = {f: existing_reqs[f] for f in req_fields if existing_reqs.get(f)}
            if not all(f in kept_reqs for f in req_fields) and pending.get("buyer_note"):
                note_str = str(pending["buyer_note"])
                parsed_from_note = parse_requirements(note_str, req_fields)
                if parsed_from_note is not None:
                    kept_reqs = parsed_from_note
                else:
                    for line in note_str.splitlines():
                        partial = parse_partial_field(line, req_fields)
                        if partial:
                            kept_reqs.update(partial)
            all_filled = all(f in kept_reqs for f in req_fields)
            next_state = "ready" if all_filled else "awaiting_id"

        self.db.update_pending(
            pending_id,
            product_alias=product["alias"],
            item_id=int(product["item_id"]),
            item_name=str(product["name"]),
            required_fields=req_fields,
            requirements=kept_reqs,
            player_name=None,
            player_region=None,
            last_error=None,
            state=next_state,
        )
        return self.refresh_quote_and_validate(pending_id)

    def apply_buyer_text(self, pending_id: int, text: str) -> tuple[dict[str, Any], bool]:
        pending = self.db.get_pending(pending_id)
        if pending is None:
            raise ValueError(f"Заказ #{pending_id} не найден.")
        if pending["state"] in ("completed", "cancelled", "processing"):
            return pending, False

        note = _append_buyer_note(pending.get("buyer_note"), text)
        if note != (pending.get("buyer_note") or ""):
            saved = self.db.update_pending(pending_id, buyer_note=note)
            if saved is not None:
                pending = saved

        if not pending.get("item_id") and not self._is_g3m(pending):
            return pending, False

        if self._is_g3m(pending):
            reqs = dict(pending.get("requirements") or {})
            if pending["state"] == "awaiting_confirm" and is_g3m_confirmation_message(text):
                reqs["g3m_confirmed"] = "true"
                self.db.update_pending(
                    pending_id,
                    requirements=reqs,
                    last_error=None,
                    state="ready",
                )
                updated = self.refresh_quote_and_validate(pending_id)
                return updated, True

            parsed_g3m = parse_g3m_credentials(text, existing=reqs)
            if not parsed_g3m:
                return pending, False

            merged = {**reqs, **parsed_g3m}
            if parsed_g3m.get("verification_method") == "authenticator":
                merged.pop("backup_code_1", None)
                merged.pop("backup_code_2", None)
            elif parsed_g3m.get("verification_method") == "backup_code":
                merged.pop("secret_key", None)
            merged["g3m_confirmed"] = "false"

            # Avoid leaving plaintext password/2FA in buyer_note
            if "password" in parsed_g3m or "secret_key" in parsed_g3m or "backup_code_1" in parsed_g3m:
                self.db.update_pending(pending_id, buyer_note="[данные Google получены]")

            complete = is_g3m_credentials_complete(merged)
            self.db.update_pending(
                pending_id,
                requirements=merged,
                last_error=None,
                state="awaiting_confirm" if complete else "awaiting_id",
            )
            updated = self.refresh_quote_and_validate(pending_id)
            return updated, complete

        req_fields = list(pending.get("required_fields") or [])
        if not req_fields:
            return pending, False

        parsed = parse_requirements(text, req_fields)
        if parsed is None:
            partial = parse_partial_field(text, req_fields)
            if not partial:
                return pending, False
            merged = {**dict(pending.get("requirements") or {}), **partial}
            if not all(bool(str(merged.get(f, "")).strip()) for f in req_fields):
                updated_partial = self.db.update_pending(
                    pending_id,
                    requirements=merged,
                    player_name=None,
                    player_region=None,
                    last_error=None,
                    state="awaiting_id",
                )
                return (updated_partial or pending), False
            parsed = {f: merged[f] for f in req_fields}

        self.db.update_pending(
            pending_id,
            requirements=parsed,
            player_name=None,
            player_region=None,
            last_error=None,
            state="ready",
        )
        updated = self.refresh_quote_and_validate(pending_id)
        return updated, True

    def set_manual_requirements(self, pending_id: int, text: str) -> tuple[dict[str, Any], bool]:
        return self.apply_buyer_text(pending_id, text)

    def refresh_quote_and_validate(
        self,
        pending_id: int,
        *,
        skip_validate: bool = False,
    ) -> dict[str, Any]:
        pending = self.db.get_pending(pending_id)
        if pending is None:
            raise ValueError(f"Заказ #{pending_id} не найден.")
        if pending["state"] in ("completed", "cancelled", "processing"):
            return pending
        if self._is_g3m(pending):
            prod = find_product_by_alias(str(pending.get("product_alias") or ""), self.products) or {}
            unit_usd = float(prod.get("manual_cost_usd") or 2.33)
            qty = max(1, int(pending.get("quantity") or 1))
            fb = self._calc_breakdown(
                pending["marketplace"],
                unit_usd * qty,
                float(pending["sale_price_rub"]),
            )
            reqs = dict(pending.get("requirements") or {})
            complete = is_g3m_credentials_complete(reqs)
            if not complete:
                next_state = "awaiting_id"
            elif reqs.get("g3m_confirmed") == "true":
                next_state = "ready"
            else:
                next_state = "awaiting_confirm"
            updated = self.db.update_pending(
                pending_id,
                unit_cost_usd=unit_usd,
                net_payout_rub=fb.net_payout_rub,
                profit_rub=fb.profit_rub,
                roi_pct=fb.roi_pct,
                state=next_state,
            )
            assert updated is not None
            return updated
        if not pending.get("item_id"):
            return pending

        has_reqs = self._has_all_required_fields(pending)
        item_id = int(pending["item_id"])
        qty = max(1, int(pending.get("quantity") or 1))

        try:
            client = self._get_client()
            price_str = extract_unit_price(client.get_item_price(item_id))
            unit_usd = float(price_str)
            fb = self._calc_breakdown(
                pending["marketplace"],
                unit_usd * qty,
                float(pending["sale_price_rub"]),
            )
        except (Shop2TopupError, RuntimeError, ValueError, urllib.error.URLError, TimeoutError, OSError) as exc:
            next_state = "error" if has_reqs else "awaiting_id"
            updated = self.db.update_pending(
                pending_id,
                expected_states=_MUTABLE_PENDING_STATES,
                last_error=str(exc),
                state=next_state,
            )
            assert updated is not None
            return updated

        updates: dict[str, Any] = {
            "unit_cost_usd": unit_usd,
            "net_payout_rub": fb.net_payout_rub,
            "profit_rub": fb.profit_rub,
            "roi_pct": fb.roi_pct,
        }

        if not has_reqs:
            updates["player_name"] = None
            updates["player_region"] = None
            updates["last_error"] = None
            updates["state"] = "awaiting_id"
            updated = self.db.update_pending(
                pending_id,
                expected_states=_MUTABLE_PENDING_STATES,
                **updates,
            )
            assert updated is not None
            return updated

        if skip_validate:
            updates["last_error"] = None
            updates["state"] = "ready"
            updated = self.db.update_pending(
                pending_id,
                expected_states=_MUTABLE_PENDING_STATES,
                **updates,
            )
            assert updated is not None
            return updated

        try:
            val = client.validate_player(item_id, pending["requirements"])
            pdata = val.get("data") or val.get("player") or {}
            updates["player_name"] = pdata.get("player_name")
            updates["player_region"] = pdata.get("region")
            updates["last_error"] = None
            updates["state"] = "ready"
        except (Shop2TopupError, RuntimeError, urllib.error.URLError, TimeoutError, OSError) as exc:
            updates["player_name"] = None
            updates["player_region"] = None
            updates["last_error"] = str(exc)
            updates["state"] = "error"

        updated = self.db.update_pending(
            pending_id,
            expected_states=_MUTABLE_PENDING_STATES,
            **updates,
        )
        assert updated is not None
        return updated

    def execute_pending_order(
        self,
        pending_id: int,
        *,
        force_negative: bool = False,
        dry_run: bool | None = None,
        poll_interval_s: float = 15.0,
        poll_attempts: int = 12,
    ) -> dict[str, Any]:
        pending = self.db.get_pending(pending_id)
        if pending is None:
            return {"ok": False, "message": "Заказ не найден."}

        ext_ref = pending["external_ref"]
        existing = self.db.find_active_by_external_ref(ext_ref)
        if existing:
            if existing["status"] == "completed":
                target_state = "completed"
            elif existing["status"] == "partial":
                target_state = "error"
            elif existing["status"] in ("intent", "pending", "processing") and pending["state"] != "completed":
                target_state = "processing"
            else:
                target_state = pending["state"]
            updated = self.db.update_pending(pending_id, state=target_state)
            return {
                "ok": False,
                "duplicate": True,
                "existing": existing,
                "pending": updated or pending,
                "message": (
                    f"Заказ {ext_ref} уже обработан ранее "
                    f"(order_id={existing['order_id']}, status={existing['status']})."
                ),
            }

        if pending["state"] in ("completed", "cancelled", "processing"):
            state = pending["state"]
            if state == "processing":
                return {
                    "ok": False,
                    "already_processing": True,
                    "pending": pending,
                    "message": "Заказ уже выполняется или был обработан.",
                }
            if state == "cancelled":
                return {
                    "ok": False,
                    "cancelled": True,
                    "pending": pending,
                    "message": "Заказ отменён и не может быть выполнен.",
                }
            return {
                "ok": False,
                "duplicate": True,
                "pending": pending,
                "message": "Заказ уже выполнен.",
            }

        if not self._has_all_required_fields(pending):
            return {
                "ok": False,
                "pending": pending,
                "message": "Не выбран товар или не заполнены данные игрока.",
            }

        if self._is_g3m(pending):
            return self.execute_gemini_3m_order(
                pending_id,
                force_negative=force_negative,
                dry_run=dry_run,
            )

        item_id = int(pending["item_id"])
        qty = max(1, int(pending.get("quantity") or 1))
        sale_rub = float(pending["sale_price_rub"])

        try:
            client = self._get_client()
            price_str = extract_unit_price(client.get_item_price(item_id))
            unit_usd = float(price_str)
            fb = self._calc_breakdown(pending["marketplace"], unit_usd * qty, sale_rub)
        except (Shop2TopupError, RuntimeError, ValueError, urllib.error.URLError, TimeoutError, OSError) as exc:
            updated = self.db.update_pending(
                pending_id,
                expected_states=_MUTABLE_PENDING_STATES,
                state="error",
                last_error=str(exc),
            )
            return {"ok": False, "pending": updated or pending, "message": str(exc)}

        quoted = self.db.update_pending(
            pending_id,
            unit_cost_usd=unit_usd,
            net_payout_rub=fb.net_payout_rub,
            profit_rub=fb.profit_rub,
            roi_pct=fb.roi_pct,
        )
        assert quoted is not None

        if fb.profit_rub <= 0 and not force_negative:
            return {
                "ok": False,
                "needs_force": True,
                "pending": quoted,
                "message": (
                    f"Сделка уходит в минус ({fb.profit_rub:+.1f} ₽ / {fb.roi_pct:+.1f}%). "
                    "Нажмите принудительное выполнение, если нужно прогнать в минус."
                ),
            }

        effective_dry_run = self.config.dry_run if dry_run is None else dry_run
        if effective_dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "status": "dry_run",
                "pending": quoted,
                "message": (
                    "DRY_RUN=true: расчёт и проверка прошли, деньги НЕ списаны, "
                    "заказ в SHOP2TOPUP не отправлен."
                ),
            }

        order_id = str(uuid.uuid4())
        claimed = self.db.save_intent(
            order_id=order_id,
            external_ref=ext_ref,
            marketplace=quoted["marketplace"],
            item_id=item_id,
            item_name=str(quoted.get("item_name") or f"item_{item_id}"),
            quantity=qty,
            requirements=quoted["requirements"],
            unit_cost_usd=unit_usd,
            usdt_rub_rate=self.config.usdt_rub_rate,
            sale_price_rub=sale_rub,
            net_payout_rub=fb.net_payout_rub,
            profit_rub=fb.profit_rub,
            player_name=quoted.get("player_name"),
            pending_id=pending_id,
        )
        if not claimed:
            latest = self.db.get_pending(pending_id)
            return {
                "ok": False,
                "already_processing": True,
                "pending": latest or quoted,
                "message": "Заказ уже выполняется или был обработан.",
            }

        try:
            resp = client.create_order(
                order_id=order_id,
                item_id=item_id,
                quantity=qty,
                requirements=quoted["requirements"],
                expected_unit_price=price_str,
            )
        except (Shop2TopupError, RuntimeError, urllib.error.URLError, TimeoutError, OSError) as exc:
            if isinstance(exc, Shop2TopupError) and not exc.outcome_unknown:
                self.db.update_status(order_id, f"error:{exc.code}", {"error": str(exc)})
                updated, _ = self.db.transition_processing_pending(
                    pending_id,
                    target_state="error",
                    last_error=str(exc),
                )
                return {
                    "ok": False,
                    "order_id": order_id,
                    "pending": updated or quoted,
                    "message": f"Ошибка создания заказа {order_id}: {exc}",
                }

            message = f"SHOP2TOPUP не подтвердил создание заказа {order_id}. Проверяем статус: {exc}"
            self.db.update_status(order_id, "processing", {"error": str(exc)})
            updated, _ = self.db.transition_processing_pending(
                pending_id,
                target_state="processing",
                last_error=message,
            )
            return {
                "ok": False,
                "order_id": order_id,
                "status": "processing",
                "pending": updated or quoted,
                "message": message,
            }

        order_obj = resp.get("order") or resp.get("data") or resp
        status = str(order_obj.get("status", "pending"))
        self.db.update_status(order_id, status, resp)

        for _ in range(poll_attempts):
            if status in TERMINAL_S2T_STATUSES:
                break
            if poll_interval_s > 0:
                time.sleep(poll_interval_s)
            try:
                st_resp = client.get_order(order_id)
            except (Shop2TopupError, RuntimeError, urllib.error.URLError, TimeoutError, OSError) as exc:
                self.db.record_s2t_check(pending_id, order_id, last_error=str(exc))
                continue
            order_obj = st_resp.get("order") or st_resp.get("data") or st_resp
            status = str(order_obj.get("status", status))
            self.db.update_status(order_id, status, st_resp)
            self.db.record_s2t_check(pending_id, order_id, last_error=None)

        vouchers = order_obj.get("vouchers")
        if status == "completed":
            final_state = "completed"
            last_error = None
        elif status in ("failed", "refunded", "partial"):
            final_state = "error"
            last_error = f"SHOP2TOPUP вернул статус: {status}"
        else:
            final_state = "processing"
            last_error = f"Текущий статус SHOP2TOPUP: {status}"

        final_pending, transitioned = self.db.transition_processing_pending(
            pending_id,
            target_state=final_state,
            last_error=last_error,
        )
        return {
            "ok": status == "completed",
            "dry_run": False,
            "transitioned": transitioned,
            "order_id": order_id,
            "status": status,
            "vouchers": vouchers,
            "pending": final_pending or quoted,
            "message": f"Заказ {order_id}: статус {status}",
        }

    def execute_gemini_3m_order(
        self,
        pending_id: int,
        *,
        cdk: str | None = None,
        force_negative: bool = False,
        force_confirm: bool = False,
        dry_run: bool | None = None,
    ) -> dict[str, Any]:
        pending = self.db.get_pending(pending_id)
        if pending is None:
            return {"ok": False, "message": "Заказ не найден."}

        ext_ref = pending["external_ref"]
        existing = self.db.find_active_by_external_ref(ext_ref)
        if existing:
            return {
                "ok": False,
                "duplicate": True,
                "existing": existing,
                "pending": pending,
                "message": f"Заказ {ext_ref} уже обработан (status={existing['status']}).",
            }

        if pending["state"] in ("completed", "cancelled", "processing"):
            return {
                "ok": False,
                "already_processing": pending["state"] == "processing",
                "pending": pending,
                "message": f"Заказ в статусе {pending['state']}.",
            }

        reqs = dict(pending.get("requirements") or {})
        if not is_g3m_credentials_complete(reqs):
            return {
                "ok": False,
                "pending": pending,
                "message": "Не заполнены Gmail, пароль и 2FA / резервные коды.",
            }

        if reqs.get("g3m_confirmed") != "true" and not force_confirm:
            return {
                "ok": False,
                "needs_confirm": True,
                "pending": pending,
                "message": "Покупатель ещё не подтвердил точность данных в чате.",
            }

        active_cdk = (cdk or "").strip() or self.get_g3m_cdk(pending)
        if not active_cdk:
            return {
                "ok": False,
                "needs_cdk": True,
                "pending": pending,
                "message": "Не задан G3M CDK. Отправьте /g3m <CDK> или нажмите «🔑 Вставить CDK».",
            }

        prod = find_product_by_alias(str(pending.get("product_alias") or ""), self.products) or {}
        unit_usd = float(prod.get("manual_cost_usd") or 2.33)
        qty = max(1, int(pending.get("quantity") or 1))
        sale_rub = float(pending["sale_price_rub"])
        fb = self._calc_breakdown(pending["marketplace"], unit_usd * qty, sale_rub)

        quoted = self.db.update_pending(
            pending_id,
            unit_cost_usd=unit_usd,
            net_payout_rub=fb.net_payout_rub,
            profit_rub=fb.profit_rub,
            roi_pct=fb.roi_pct,
        )
        assert quoted is not None

        if fb.profit_rub <= 0 and not force_negative:
            return {
                "ok": False,
                "needs_force": True,
                "pending": quoted,
                "message": (
                    f"Сделка уходит в минус ({fb.profit_rub:+.1f} ₽ / {fb.roi_pct:+.1f}%). "
                    "Нажмите принудительное выполнение, если нужно прогнать в минус."
                ),
            }

        effective_dry_run = self.config.dry_run if dry_run is None else dry_run
        if effective_dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "status": "dry_run",
                "provider": "gemini_3m",
                "pending": quoted,
                "message": "DRY_RUN=true: расчёт прошёл, запрос в subcription.online НЕ отправлялся.",
            }

        # Ensure state is eligible for claim_pending_for_processing (ready/error)
        if quoted["state"] == "awaiting_confirm" and force_confirm:
            reqs["g3m_confirmed"] = "true"
            self.db.update_pending(pending_id, requirements=reqs, state="ready")

        if not self.db.claim_pending_for_processing(pending_id):
            latest = self.db.get_pending(pending_id)
            return {
                "ok": False,
                "already_processing": True,
                "pending": latest or quoted,
                "message": "Заказ уже выполняется или обработан.",
            }

        idempotency_key = str(reqs.get("g3m_idempotency_key") or uuid.uuid4().hex)
        order_id = f"g3m-{idempotency_key[:20]}"
        reqs["g3m_idempotency_key"] = idempotency_key
        reqs["g3m_cdk"] = active_cdk
        reqs["g3m_cdk_mask"] = mask_cdk(active_cdk)
        self.db.update_pending(pending_id, requirements=reqs, s2t_order_id=order_id)

        safe_reqs = {"email": reqs.get("email", ""), "verification_method": reqs.get("verification_method", "")}
        try:
            self.db.save_intent(
                order_id=order_id,
                external_ref=ext_ref,
                marketplace=quoted["marketplace"],
                item_id=0,
                item_name=str(quoted.get("item_name") or "Gemini Pro 3 месяца"),
                quantity=qty,
                requirements=safe_reqs,
                unit_cost_usd=unit_usd,
                usdt_rub_rate=self.config.usdt_rub_rate,
                sale_price_rub=sale_rub,
                net_payout_rub=fb.net_payout_rub,
                profit_rub=fb.profit_rub,
                player_name=str(reqs.get("email") or ""),
            )
        except Exception as exc:
            reqs_clean = dict(reqs)
            reqs_clean.pop("g3m_cdk", None)
            self.db.update_pending(pending_id, requirements=reqs_clean)
            err_pending, _ = self.db.transition_processing_pending(
                pending_id,
                target_state="error",
                last_error=f"Ошибка сохранения намерения G3M: {exc}",
            )
            return {
                "ok": False,
                "provider": "gemini_3m",
                "pending": err_pending or quoted,
                "message": f"Ошибка сохранения заказа: {exc}",
            }

        client = self._get_g3m_client()
        try:
            resp = client.submit_task(
                active_cdk,
                email=str(reqs["email"]),
                password=str(reqs["password"]),
                verification_method=str(reqs["verification_method"]),
                secret_key=reqs.get("secret_key"),
                backup_code_1=reqs.get("backup_code_1"),
                backup_code_2=reqs.get("backup_code_2"),
                idempotency_key=idempotency_key,
            )
        except (Gemini3MError, RuntimeError, ValueError, urllib.error.URLError, TimeoutError, OSError) as exc:
            err_code = exc.error_code if isinstance(exc, Gemini3MError) else "runtime_error"
            http_status = exc.status if isinstance(exc, Gemini3MError) else 0
            ru_msg = translate_g3m_error(err_code, str(exc))
            is_unknown = (
                isinstance(exc, Gemini3MError) and exc.outcome_unknown
            ) or isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))
            if is_unknown:
                self.db.update_status(
                    order_id,
                    "processing",
                    {"error": str(exc), "outcome_unknown": True},
                )
                upd_pending = self.db.update_pending(
                    pending_id,
                    last_error=f"Исход отправки неизвестен: {ru_msg}",
                )
                return {
                    "ok": False,
                    "outcome_unknown": True,
                    "provider": "gemini_3m",
                    "error_code": err_code,
                    "order_id": order_id,
                    "pending": upd_pending or quoted,
                    "message": f"Исход отправки неизвестен (проверим повторно с тем же ключом): {ru_msg}",
                }

            self.db.update_status(order_id, f"error:{err_code}", {"error": str(exc)})

            needs_cdk = http_status in (401, 403, 409) or err_code in ("invalid_cdk", "no_remaining_uses")
            if needs_cdk:
                reqs.pop("g3m_cdk", None)
                reqs.pop("g3m_idempotency_key", None)
                err_pending = self.db.update_pending(
                    pending_id,
                    requirements=reqs,
                    state="ready",
                    last_error=f"Нужен новый CDK: {ru_msg}",
                )
            else:
                reqs["g3m_confirmed"] = "false"
                reqs.pop("g3m_idempotency_key", None)
                err_pending = self.db.update_pending(
                    pending_id,
                    requirements=reqs,
                    state="error",
                    last_error=ru_msg,
                )
            return {
                "ok": False,
                "provider": "gemini_3m",
                "needs_cdk": needs_cdk,
                "error_code": err_code,
                "buyer_error_msg": ru_msg,
                "order_id": order_id,
                "pending": err_pending or quoted,
                "message": ru_msg,
            }

        task_obj = resp.get("task") or resp
        task_id = task_obj.get("task_id")
        status = str(task_obj.get("status") or "pending")
        q_pos = task_obj.get("queue_position")
        q_tot = task_obj.get("queue_total")
        rem_uses = task_obj.get("remaining_uses")

        reqs["g3m_task_id"] = str(task_id or "")
        reqs["g3m_api_status"] = status
        if q_pos is not None:
            reqs["g3m_queue_position"] = int(q_pos)
            reqs["g3m_last_notified_pos"] = int(q_pos)
        if q_tot is not None:
            reqs["g3m_queue_total"] = int(q_tot)
        reqs["g3m_last_notified_ts"] = time.time()

        if status == "success":
            self.db.update_status(order_id, "completed", resp)
            scrubbed = self._scrub_g3m_secrets(reqs)
            self.db.update_pending(pending_id, requirements=scrubbed, buyer_note=None)
            final_pending, transitioned = self.db.transition_processing_pending(
                pending_id,
                target_state="completed",
                last_error=None,
            )
            return {
                "ok": True,
                "dry_run": False,
                "provider": "gemini_3m",
                "transitioned": transitioned,
                "order_id": order_id,
                "task_id": task_id,
                "status": "completed",
                "remaining_uses": rem_uses,
                "queue_position": q_pos,
                "queue_total": q_tot,
                "pending": final_pending or quoted,
                "message": "Gemini Pro 3 месяца успешно активирован!",
            }

        self.db.update_status(order_id, "pending", resp)
        pos_label = f"№{q_pos}/{q_tot}" if q_pos is not None and q_tot else (f"всего {q_tot}" if q_tot else "в очереди")
        status_note = f"API G3M #{task_id}: {status} ({pos_label})"
        updated_pending = self.db.update_pending(
            pending_id,
            requirements=reqs,
            last_error=status_note,
        )
        return {
            "ok": True,
            "queued": True,
            "dry_run": False,
            "provider": "gemini_3m",
            "transitioned": False,
            "order_id": order_id,
            "task_id": task_id,
            "status": status,
            "remaining_uses": rem_uses,
            "queue_position": q_pos,
            "queue_total": q_tot,
            "pending": updated_pending or quoted,
            "message": f"Задача #{task_id} поставлена в очередь API ({pos_label}).",
        }

    def check_g3m_balance(self, cdk: str | None = None) -> dict[str, Any]:
        active_cdk = (cdk or "").strip() or self.get_g3m_cdk()
        if not active_cdk:
            raise RuntimeError("Не задан G3M CDK.")
        client = self._get_g3m_client()
        return client.get_balance(active_cdk)

    def check_legacy_s2t_order(self, order_id: str) -> str:
        if not self.db.list_legacy_s2t_errors(limit=1, order_id=order_id):
            raise ValueError("Старая запись SHOP2TOPUP не найдена.")
        resp = self._get_client().get_order(order_id)
        order = resp.get("order") or resp.get("data") or resp
        return str(order.get("status") or "статус отсутствует в ответе")

    def poll_processing_order(self, pending_id: int) -> dict[str, Any]:
        pending = self.db.get_pending(pending_id)
        if pending is None:
            return {
                "ok": False,
                "done": False,
                "transitioned": False,
                "status": "not_found",
                "pending": None,
                "vouchers": [],
                "error": "Заказ не найден.",
            }
        if pending["state"] != "processing":
            return {
                "ok": pending["state"] == "completed",
                "done": pending["state"] in ("completed", "cancelled"),
                "transitioned": False,
                "status": str(pending["state"]),
                "pending": pending,
                "vouchers": [],
                "error": pending.get("last_error"),
            }

        if self._is_g3m(pending):
            return self._poll_g3m_processing_order(pending)

        order_id = pending.get("s2t_order_id")
        if not order_id:
            order_row = self.db.find_active_by_external_ref(
                pending["external_ref"]
            ) or self.db.find_by_external_ref(pending["external_ref"])
            if order_row:
                order_id = str(order_row["order_id"])
                self.db.update_pending(pending_id, s2t_order_id=order_id)

        if not order_id:
            err_msg = "Не найден order_id для проверки статуса SHOP2TOPUP."
            updated, transitioned = self.db.transition_processing_pending(
                pending_id,
                target_state="error",
                last_error=err_msg,
            )
            return {
                "ok": False,
                "done": True,
                "transitioned": transitioned,
                "status": "missing_order_id",
                "pending": updated or pending,
                "vouchers": [],
                "error": err_msg,
            }

        try:
            client = self._get_client()
            st_resp = client.get_order(str(order_id))
        except (Shop2TopupError, RuntimeError, urllib.error.URLError, TimeoutError, OSError) as exc:
            if isinstance(exc, Shop2TopupError) and exc.status == 404:
                prev_err = str(pending.get("last_error") or "")
                prev_checked = bool(pending.get("last_s2t_check_at"))
                if prev_checked and ("404" in prev_err or "ORDER_NOT_FOUND" in prev_err):
                    self.db.update_status(str(order_id), "error:ORDER_NOT_FOUND", {"error": str(exc)})
                    err_msg = f"Заказ не найден в SHOP2TOPUP (404): {exc}"
                    updated, transitioned = self.db.transition_processing_pending(
                        pending_id,
                        target_state="error",
                        last_error=err_msg,
                    )
                    return {
                        "ok": False,
                        "done": True,
                        "transitioned": transitioned,
                        "status": "not_found",
                        "pending": updated or pending,
                        "vouchers": [],
                        "error": err_msg,
                    }
            error = f"Не удалось проверить статус SHOP2TOPUP: {exc}"
            updated = self.db.record_s2t_check(pending_id, str(order_id), last_error=error)
            return {
                "ok": False,
                "done": False,
                "transitioned": False,
                "status": "processing",
                "pending": updated or pending,
                "vouchers": [],
                "error": error,
            }

        order_obj = st_resp.get("order") or st_resp.get("data") or st_resp
        status = str(order_obj.get("status") or "processing")
        self.db.update_status(str(order_id), status, st_resp)
        pending = self.db.record_s2t_check(
            pending_id, str(order_id), last_error=f"Текущий статус SHOP2TOPUP: {status}"
        ) or pending
        raw_vouchers = order_obj.get("vouchers")
        vouchers = [str(v) for v in raw_vouchers] if isinstance(raw_vouchers, list) else []

        if status == "completed":
            updated, transitioned = self.db.transition_processing_pending(
                pending_id,
                target_state="completed",
                last_error=None,
            )
            return {
                "ok": True,
                "done": True,
                "transitioned": transitioned,
                "status": status,
                "pending": updated or pending,
                "vouchers": vouchers,
                "error": None,
            }

        if status in ("failed", "refunded", "partial"):
            err_msg = f"SHOP2TOPUP вернул статус: {status}"
            updated, transitioned = self.db.transition_processing_pending(
                pending_id,
                target_state="error",
                last_error=err_msg,
            )
            return {
                "ok": False,
                "done": True,
                "transitioned": transitioned,
                "status": status,
                "pending": updated or pending,
                "vouchers": vouchers,
                "error": err_msg,
            }

        last_err = f"Текущий статус SHOP2TOPUP: {status}"
        return {
            "ok": False,
            "done": False,
            "transitioned": False,
            "status": status,
            "pending": pending,
            "vouchers": [],
            "error": last_err,
        }

    def poll_all_processing_orders(
        self,
        *,
        exclude_pending_ids: set[int] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        excluded = exclude_pending_ids or set()
        items = self.db.list_processing_pending(limit=limit)
        results: list[dict[str, Any]] = []
        for item in items:
            pid = int(item["id"])
            if pid in excluded:
                continue
            results.append(self.poll_processing_order(pid))
        return results

    def _poll_g3m_processing_order(self, pending: dict[str, Any]) -> dict[str, Any]:
        pending_id = int(pending["id"])
        reqs = dict(pending.get("requirements") or {})
        task_id = str(reqs.get("g3m_task_id") or "").strip()
        cdk = self.get_g3m_cdk(pending)
        order_id = str(pending.get("s2t_order_id") or f"g3m-{pending_id}")

        idem_key = str(reqs.get("g3m_idempotency_key") or "").strip()
        if not task_id and cdk and idem_key and is_g3m_credentials_complete(reqs):
            try:
                client = self._get_g3m_client()
                resp = client.submit_task(
                    cdk,
                    email=str(reqs["email"]),
                    password=str(reqs["password"]),
                    verification_method=str(reqs["verification_method"]),
                    secret_key=reqs.get("secret_key"),
                    backup_code_1=reqs.get("backup_code_1"),
                    backup_code_2=reqs.get("backup_code_2"),
                    idempotency_key=idem_key,
                )
            except (Gemini3MError, RuntimeError, ValueError, urllib.error.URLError, TimeoutError, OSError) as exc:
                err_code = exc.error_code if isinstance(exc, Gemini3MError) else "runtime_error"
                http_status = exc.status if isinstance(exc, Gemini3MError) else 0
                ru_msg = translate_g3m_error(err_code, str(exc))
                is_unknown = (
                    isinstance(exc, Gemini3MError) and exc.outcome_unknown
                ) or isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))
                if is_unknown:
                    return {
                        "ok": False,
                        "done": False,
                        "transitioned": False,
                        "provider": "gemini_3m",
                        "status": "processing",
                        "pending": pending,
                        "vouchers": [],
                        "error": ru_msg,
                    }
                self.db.update_status(order_id, f"error:{err_code}", {"error": str(exc)})
                needs_cdk = http_status in (401, 403, 409) or err_code in ("invalid_cdk", "no_remaining_uses")
                if needs_cdk:
                    reqs.pop("g3m_cdk", None)
                    reqs.pop("g3m_idempotency_key", None)
                    self.db.update_pending(pending_id, requirements=reqs)
                    updated, transitioned = self.db.transition_processing_pending(
                        pending_id,
                        target_state="ready",
                        last_error=f"Нужен новый CDK: {ru_msg}",
                    )
                else:
                    reqs["g3m_confirmed"] = "false"
                    reqs.pop("g3m_idempotency_key", None)
                    self.db.update_pending(pending_id, requirements=reqs)
                    updated, transitioned = self.db.transition_processing_pending(
                        pending_id,
                        target_state="error",
                        last_error=ru_msg,
                    )
                return {
                    "ok": False,
                    "done": True,
                    "transitioned": transitioned,
                    "provider": "gemini_3m",
                    "needs_cdk": needs_cdk,
                    "error_code": err_code,
                    "buyer_error_msg": ru_msg,
                    "status": err_code,
                    "pending": updated or pending,
                    "vouchers": [],
                    "error": ru_msg,
                }
            task_obj = resp.get("task") or resp
            task_id = str(task_obj.get("task_id") or "").strip()
            if task_id:
                reqs["g3m_task_id"] = task_id
                reqs["g3m_api_status"] = str(task_obj.get("status") or "pending")
                if task_obj.get("queue_position") is not None:
                    reqs["g3m_queue_position"] = int(task_obj["queue_position"])
                if task_obj.get("queue_total") is not None:
                    reqs["g3m_queue_total"] = int(task_obj["queue_total"])
                self.db.update_pending(pending_id, requirements=reqs)
                self.db.update_status(order_id, "pending", resp)

        if not task_id or not cdk:
            err_msg = "Не найден task_id или CDK для проверки Gemini 3M."
            updated, transitioned = self.db.transition_processing_pending(
                pending_id,
                target_state="error",
                last_error=err_msg,
            )
            return {
                "ok": False,
                "done": True,
                "transitioned": transitioned,
                "provider": "gemini_3m",
                "status": "missing_task_id",
                "pending": updated or pending,
                "vouchers": [],
                "error": err_msg,
            }

        try:
            client = self._get_g3m_client()
            st_resp = client.get_task(cdk, task_id)
        except (Gemini3MError, RuntimeError, urllib.error.URLError, TimeoutError, OSError) as exc:
            return {
                "ok": False,
                "done": False,
                "transitioned": False,
                "provider": "gemini_3m",
                "status": "processing",
                "pending": pending,
                "vouchers": [],
                "error": str(exc),
            }

        task_obj = st_resp.get("task") or st_resp
        status = str(task_obj.get("status") or "pending")
        q_pos = task_obj.get("queue_position")
        q_tot = task_obj.get("queue_total")
        rem_uses = task_obj.get("remaining_uses")
        error_code = str(task_obj.get("error_code") or "")
        message = str(task_obj.get("message") or "")
        refunded = bool(task_obj.get("refunded"))

        if status == "success":
            self.db.update_status(order_id, "completed", st_resp)
            scrubbed = self._scrub_g3m_secrets(reqs)
            scrubbed["g3m_api_status"] = "success"
            self.db.update_pending(pending_id, requirements=scrubbed, buyer_note=None)
            updated, transitioned = self.db.transition_processing_pending(
                pending_id,
                target_state="completed",
                last_error=None,
            )
            return {
                "ok": True,
                "done": True,
                "transitioned": transitioned,
                "provider": "gemini_3m",
                "status": "completed",
                "task_id": task_id,
                "remaining_uses": rem_uses,
                "pending": updated or pending,
                "vouchers": [],
                "error": None,
            }

        if status in ("failed", "cancelled"):
            ru_msg = translate_g3m_error(error_code, message)
            self.db.update_status(order_id, f"error:{error_code or status}", st_resp)
            reqs["g3m_api_status"] = status
            reqs["g3m_confirmed"] = "false"
            reqs.pop("g3m_idempotency_key", None)
            self.db.update_pending(pending_id, requirements=reqs)
            updated, transitioned = self.db.transition_processing_pending(
                pending_id,
                target_state="error",
                last_error=ru_msg,
            )
            return {
                "ok": False,
                "done": True,
                "transitioned": transitioned,
                "provider": "gemini_3m",
                "status": status,
                "task_id": task_id,
                "refunded": refunded,
                "remaining_uses": rem_uses,
                "error_code": error_code,
                "buyer_error_msg": ru_msg,
                "pending": updated or pending,
                "vouchers": [],
                "error": ru_msg,
            }

        # Still pending or running — check if queue notification is warranted
        prev_status = str(reqs.get("g3m_api_status") or "")
        last_notified_pos = reqs.get("g3m_last_notified_pos")
        last_notified_ts = float(reqs.get("g3m_last_notified_ts") or 0.0)
        now_ts = time.time()

        should_notify_queue = False
        if status == "running" and prev_status != "running":
            should_notify_queue = True
        elif q_pos is not None:
            pos_int = int(q_pos)
            if last_notified_pos is None:
                should_notify_queue = True
            elif pos_int < int(last_notified_pos):
                dropped = int(last_notified_pos) - pos_int
                if (pos_int <= 3 and int(last_notified_pos) > 3) or dropped >= 5 or (now_ts - last_notified_ts >= 45.0):
                    should_notify_queue = True

        reqs["g3m_api_status"] = status
        if q_pos is not None:
            reqs["g3m_queue_position"] = int(q_pos)
        if q_tot is not None:
            reqs["g3m_queue_total"] = int(q_tot)
        if should_notify_queue:
            if q_pos is not None:
                reqs["g3m_last_notified_pos"] = int(q_pos)
            reqs["g3m_last_notified_ts"] = now_ts

        pos_label = f"№{q_pos}/{q_tot}" if q_pos is not None and q_tot else (f"всего {q_tot}" if q_tot else "в очереди")
        last_err = f"API G3M #{task_id}: {status} ({pos_label})"
        updated_row = self.db.update_pending(
            pending_id,
            requirements=reqs,
            last_error=last_err,
        ) or pending
        return {
            "ok": False,
            "done": False,
            "transitioned": False,
            "provider": "gemini_3m",
            "status": status,
            "task_id": task_id,
            "queue_position": q_pos,
            "queue_total": q_tot,
            "should_notify_queue": should_notify_queue,
            "pending": updated_row,
            "vouchers": [],
            "error": last_err,
        }

    def cancel_pending_order(self, pending_id: int) -> dict[str, Any] | None:
        pending = self.db.get_pending(pending_id)
        if pending is None:
            return None
        if pending["state"] in ("completed", "processing"):
            return pending
        if self._is_g3m(pending):
            scrubbed = self._scrub_g3m_secrets(dict(pending.get("requirements") or {}))
            return self.db.update_pending(pending_id, state="cancelled", requirements=scrubbed, buyer_note=None)
        return self.db.update_pending(pending_id, state="cancelled")

    def complete_pending_manually(
        self,
        pending_id: int,
        *,
        actual_cost_usd: float | None = None,
        actual_cost_rub: float | None = None,
    ) -> dict[str, Any]:
        """Mark a non-AFK pending order as manually fulfilled with cost and fee breakdown."""
        pending = self.db.get_pending(pending_id)
        if pending is None:
            return {"ok": False, "error": "Заказ не найден."}
        if pending["state"] == "completed":
            return {"ok": False, "already_completed": True, "pending": pending}
        if pending["state"] == "processing":
            return {"ok": False, "error": "Заказ сейчас выполняется в API — дождитесь результата.", "pending": pending}
        if pending["state"] == "cancelled":
            return {"ok": False, "error": "Заказ уже отменён.", "pending": pending}

        ext_ref = pending.get("external_ref")
        existing_order = self.db.find_active_by_external_ref(ext_ref) if ext_ref else None
        is_g3m = self._is_g3m(pending)
        reqs_for_order = self._scrub_g3m_secrets(dict(pending.get("requirements") or {})) if is_g3m else dict(pending.get("requirements") or {})
        prod = find_product_by_alias(str(pending.get("product_alias") or ""), self.products)
        qty = max(1, int(pending.get("quantity") or 1))
        rate = max(1.0, float(self.config.usdt_rub_rate or 87.0))
        sale_rub = float(pending.get("sale_price_rub") or 0.0)
        marketplace = str(pending.get("marketplace") or "funpay")

        manual_usd = float(prod.get("manual_cost_usd") or 0.0) if prod else 0.0
        quoted_usd = float(pending.get("unit_cost_usd") or 0.0)
        if actual_cost_usd is not None:
            unit_cost_usd = max(0.0, float(actual_cost_usd)) / qty
        elif actual_cost_rub is not None:
            unit_cost_usd = max(0.0, float(actual_cost_rub)) / rate / qty
        elif not self.config.s2t_auto_buy and manual_usd > 0:
            unit_cost_usd = manual_usd
        elif quoted_usd > 0:
            unit_cost_usd = quoted_usd
        elif manual_usd > 0:
            unit_cost_usd = manual_usd
        else:
            unit_cost_usd = 0.0

        sale_fee_pct = (
            float(prod["playerok_fee_pct"])
            if prod and prod.get("playerok_fee_pct") is not None
            else None
        )
        fb = self._calc_breakdown(
            marketplace,
            unit_cost_usd * qty,
            sale_rub,
            sale_fee_pct=sale_fee_pct,
        )

        if existing_order is None:
            manual_order_id = f"manual-{uuid.uuid4().hex[:12]}"
            try:
                self.db.save_intent(
                    order_id=manual_order_id,
                    external_ref=ext_ref,
                    marketplace=marketplace,
                    item_id=int(pending.get("item_id") or 0),
                    item_name=str(
                        pending.get("item_name") or pending.get("lot_description") or "Ручной заказ"
                    )[:120],
                    quantity=qty,
                    requirements=reqs_for_order,
                    unit_cost_usd=unit_cost_usd,
                    usdt_rub_rate=rate,
                    sale_price_rub=sale_rub,
                    net_payout_rub=fb.net_payout_rub,
                    profit_rub=fb.profit_rub,
                    player_name=pending.get("player_name"),
                )
            except sqlite3.IntegrityError as exc:
                latest = self.db.get_pending(pending_id)
                return {
                    "ok": False,
                    "error": f"Заказ уже выполняется или обработан ({exc}).",
                    "pending": latest or pending,
                }
            self.db.update_status(manual_order_id, "manual_completed")

        extra = {"requirements": reqs_for_order, "buyer_note": None} if is_g3m else {}
        updated = self.db.update_pending(
            pending_id,
            expected_states=_MUTABLE_PENDING_STATES,
            unit_cost_usd=unit_cost_usd,
            net_payout_rub=fb.net_payout_rub,
            profit_rub=fb.profit_rub,
            roi_pct=fb.roi_pct,
            state="completed",
            last_error=None,
            **extra,
        )
        if updated and updated["state"] != "completed":
            return {
                "ok": False,
                "error": f"Не удалось завершить заказ в статусе {updated['state']}.",
                "pending": updated,
            }
        return {"ok": True, "pending": updated}

    def check_account(self) -> dict[str, Any]:
        client = self._get_client()
        acc = client.get_account().get("account") or {}
        return {
            "email": acc.get("email"),
            "wallet": float(acc.get("wallet") or 0.0),
        }

    def get_prices_report(self) -> list[dict[str, Any]]:
        client = self._get_client()
        rows: list[dict[str, Any]] = []
        for prod in self.products:
            if prod.get("provider") == "gemini_3m":
                continue
            item_id = int(prod["item_id"])
            qty = int(prod.get("default_qty", 1))
            try:
                unit_usd = float(extract_unit_price(client.get_item_price(item_id)))
                cost_usd = unit_usd * qty
                rec_fp = recommend_funpay_price(
                    cost_usd,
                    25.0,
                    usdt_rub_rate=self.config.usdt_rub_rate,
                    withdraw_batch_rub=self.config.withdraw_batch_rub,
                )
                fp = calc_funpay(
                    cost_usd,
                    float(prod["target_funpay_net_rub"]),
                    usdt_rub_rate=self.config.usdt_rub_rate,
                    withdraw_batch_rub=self.config.withdraw_batch_rub,
                )
                plk = calc_playerok(
                    cost_usd,
                    float(prod["target_playerok_price_rub"]),
                    withdraw_method=self.config.playerok_withdraw_method,
                    usdt_rub_rate=self.config.usdt_rub_rate,
                    withdraw_batch_rub=self.config.withdraw_batch_rub,
                )
                rows.append(
                    {
                        "alias": prod["alias"],
                        "name": prod["name"],
                        "cost_usd": cost_usd,
                        "cost_rub": cost_usd * self.config.usdt_rub_rate,
                        "rec_fp_rub": rec_fp,
                        "fp_profit_rub": fp.profit_rub,
                        "plk_profit_rub": plk.profit_rub,
                        "error": None,
                    }
                )
            except (Shop2TopupError, RuntimeError, ValueError, urllib.error.URLError, TimeoutError, OSError) as exc:
                rows.append(
                    {
                        "alias": prod["alias"],
                        "name": prod["name"],
                        "error": str(exc),
                    }
                )
        return rows
