"""Anti-spam automatic order confirmation reminders for Playerok and FunPay."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from aioFunPayAPI.common.enums import OrderStatuses
from PlayerokAPI import ItemDealStatus

from config import Config
from db import OrderDB

logger = logging.getLogger(__name__)

DEFAULT_FIRST_MIN = 180
DEFAULT_SECOND_MIN = 1440
DEFAULT_MAX_COUNT = 2
MAX_ORDER_AGE_HOURS = 72
PER_CHAT_COOLDOWN_HOURS = 12
SELLER_ACTIVE_MUTE_MIN = 60
PURCHASE_CHAT_MUTE_HOURS = 24
MAX_SENDS_PER_CYCLE = 5

# Polite, varied templates without caps, external links, or review demands.
FIRST_REMINDER_TEMPLATES: tuple[str, ...] = (
    "Здравствуйте! Подскажите, пожалуйста, всё ли хорошо с заказом? Если уже проверили и всё работает, подтвердите, пожалуйста, получение заказа в чате сделки.",
    "Добрый день! Проверьте, пожалуйста, всё ли в порядке по вашему заказу — если всё прошло успешно, будем благодарны за подтверждение получения.",
    "Здравствуйте! Всё ли получилось проверить по заказу? Если всё работает корректно, закройте, пожалуйста, заказ подтверждением получения.",
)

SECOND_REMINDER_TEMPLATES: tuple[str, ...] = (
    "Здравствуйте! Напоминаем на всякий случай: если с заказом всё в порядке и вопросов нет, подтвердите, пожалуйста, получение, чтобы сделка завершилась.",
    "Добрый день! Если заказ уже проверен и всё работает отлично, не забудьте, пожалуйста, подтвердить получение в удобное время. Спасибо!",
)


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on", "да"):
        return True
    if val in ("0", "false", "no", "off", "нет"):
        return False
    return default


def _parse_int(raw: str | None, default: int, *, min_val: int, max_val: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        val = int(float(raw.strip().replace(",", ".")))
    except ValueError:
        return default
    return max(min_val, min(max_val, val))


def get_reminder_settings(db: OrderDB) -> dict[str, Any]:
    return {
        "enabled": _parse_bool(db.get_setting("confirm_reminder_enabled"), True),
        "first_min": _parse_int(
            db.get_setting("confirm_reminder_first_min"),
            DEFAULT_FIRST_MIN,
            min_val=30,
            max_val=1440,
        ),
        "second_min": _parse_int(
            db.get_setting("confirm_reminder_second_min"),
            DEFAULT_SECOND_MIN,
            min_val=360,
            max_val=4320,
        ),
        "max_count": _parse_int(
            db.get_setting("confirm_reminder_max_count"),
            DEFAULT_MAX_COUNT,
            min_val=1,
            max_val=2,
        ),
    }


def set_reminder_setting(db: OrderDB, key: str, value: Any) -> dict[str, Any]:
    if key == "enabled":
        db.set_setting("confirm_reminder_enabled", "1" if bool(value) else "0")
    elif key == "first_min":
        val = max(30, min(1440, int(value)))
        db.set_setting("confirm_reminder_first_min", str(val))
    elif key == "second_min":
        val = max(360, min(4320, int(value)))
        db.set_setting("confirm_reminder_second_min", str(val))
    elif key == "max_count":
        val = max(1, min(2, int(value)))
        db.set_setting("confirm_reminder_max_count", str(val))
    else:
        raise ValueError(f"Unknown reminder setting: {key}")
    return get_reminder_settings(db)


def pick_reminder_text(external_ref: str, attempt: int) -> str:
    """Deterministically rotate polite reminder copy so adjacent buyers get varied wording."""
    pool = FIRST_REMINDER_TEMPLATES if int(attempt) <= 1 else SECOND_REMINDER_TEMPLATES
    digest = hashlib.sha256(f"{external_ref}:{attempt}".encode()).digest()
    idx = int.from_bytes(digest[:4], "big") % len(pool)
    return pool[idx]


def _parse_iso_ts(raw: str | None) -> float:
    txt = str(raw or "").strip()
    if not txt:
        return 0.0
    try:
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def _strip_ref_prefix(external_ref: str) -> str:
    raw = str(external_ref or "").strip()
    if "-" in raw:
        return raw.split("-", 1)[1].lstrip("#")
    return raw.lstrip("#")


def _bridge_for_market(
    marketplace: str,
    funpay_bridge: Any,
    playerok_bridge: Any,
    funpay_bridges: dict[str, Any] | None,
) -> Any:
    if marketplace == "playerok":
        return playerok_bridge
    if funpay_bridges and marketplace in funpay_bridges:
        return funpay_bridges[marketplace]
    if marketplace == "funpay":
        return funpay_bridge
    return None


async def run_confirm_reminder_cycle(
    db: OrderDB,
    config: Config,
    funpay_bridge: Any,
    playerok_bridge: Any,
    *,
    funpay_bridges: dict[str, Any] | None = None,
    dry_run: bool = False,
    now_ts: float | None = None,
    send_delay_s: float = 10.0,
) -> dict[str, Any]:
    """Scan delivered orders and gently remind buyers with strict anti-spam guards."""
    settings = await asyncio.to_thread(get_reminder_settings, db)
    if not settings["enabled"]:
        return {
            "sent": [],
            "skipped": [],
            "resolved": [],
            "errors": [],
            "dry_run": dry_run,
            "disabled": True,
        }
    ts = float(now_ts if now_ts is not None else time.time())
    orders = await asyncio.to_thread(
        db.list_delivered_orders_for_reminder,
        max_age_hours=MAX_ORDER_AGE_HOURS,
    )

    sent_items: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = []
    resolved_items: list[dict[str, Any]] = []
    errors: list[str] = []
    sent_count = 0
    reminded_chats_in_cycle: set[tuple[str, str]] = set()

    for order in orders:
        if sent_count >= MAX_SENDS_PER_CYCLE:
            skipped_items.append({"external_ref": order["external_ref"], "reason": "cycle_cap"})
            continue

        ext_ref = str(order["external_ref"])
        marketplace = str(order.get("marketplace") or "funpay")
        chat_id = str(order.get("chat_id") or "").strip()
        rem_count = int(order.get("reminder_count") or 0)
        last_rem_at = float(order.get("last_reminded_at") or 0.0)
        delivered_ts = _parse_iso_ts(order.get("delivered_at"))

        if not chat_id or delivered_ts <= 0:
            skipped_items.append({"external_ref": ext_ref, "reason": "missing_data"})
            continue

        elapsed_s = max(0.0, ts - delivered_ts)
        if elapsed_s > float(MAX_ORDER_AGE_HOURS) * 3600.0:
            if not dry_run:
                await asyncio.to_thread(db.mark_confirm_reminder_status, ext_ref, "stopped")
            resolved_items.append({"external_ref": ext_ref, "status": "stopped"})
            continue

        if rem_count >= int(settings["max_count"]):
            if not dry_run:
                await asyncio.to_thread(db.mark_confirm_reminder_status, ext_ref, "stopped")
            resolved_items.append({"external_ref": ext_ref, "status": "stopped"})
            continue

        next_attempt = rem_count + 1
        if next_attempt == 1:
            if elapsed_s < float(settings["first_min"]) * 60.0:
                skipped_items.append({"external_ref": ext_ref, "reason": "too_early"})
                continue
        else:
            if elapsed_s < float(settings["second_min"]) * 60.0:
                skipped_items.append({"external_ref": ext_ref, "reason": "too_early_second"})
                continue
            if last_rem_at > 0 and (ts - last_rem_at) < float(PER_CHAT_COOLDOWN_HOURS) * 3600.0:
                skipped_items.append({"external_ref": ext_ref, "reason": "cooldown_12h"})
                continue

        # Anti-spam: do not message the same buyer chat within 12 hours across any orders.
        if (marketplace, chat_id) in reminded_chats_in_cycle:
            skipped_items.append({"external_ref": ext_ref, "reason": "chat_cooldown_12h"})
            continue
        last_chat_rem = await asyncio.to_thread(db.get_last_chat_reminder_at, marketplace, chat_id)
        if last_chat_rem > 0 and (ts - last_chat_rem) < float(PER_CHAT_COOLDOWN_HOURS) * 3600.0:
            skipped_items.append({"external_ref": ext_ref, "reason": "chat_cooldown_12h"})
            continue

        # Anti-spam: skip if seller replied manually within 60m or this is our own purchase chat.
        chat_state = await asyncio.to_thread(db.get_chat_reply_state, f"{marketplace}:{chat_id}")
        if chat_state is not None:
            last_purchase = float(chat_state.get("last_purchase_at") or 0.0)
            if last_purchase > 0 and (ts - last_purchase) < float(PURCHASE_CHAT_MUTE_HOURS) * 3600.0:
                skipped_items.append({"external_ref": ext_ref, "reason": "purchase_chat"})
                continue
            last_seller = float(chat_state.get("last_seller_reply_at") or 0.0)
            if last_seller > 0 and (ts - last_seller) < float(SELLER_ACTIVE_MUTE_MIN) * 60.0:
                skipped_items.append({"external_ref": ext_ref, "reason": "seller_active"})
                continue

        bridge = _bridge_for_market(marketplace, funpay_bridge, playerok_bridge, funpay_bridges)
        if (
            bridge is None
            or not getattr(bridge, "is_connected", False)
            or getattr(bridge, "_account", None) is None
        ):
            skipped_items.append({"external_ref": ext_ref, "reason": "disconnected"})
            continue

        acc = bridge._account
        clean_id = _strip_ref_prefix(ext_ref)

        # Live marketplace status check before messaging.
        if marketplace == "playerok":
            try:
                deal = await acc.deals.get(clean_id)
                st_val = getattr(getattr(deal, "status", None), "value", getattr(deal, "status", None))
            except Exception as exc:
                errors.append(f"{ext_ref}: {exc}")
                continue
            if st_val in (ItemDealStatus.CONFIRMED.value, "CONFIRMED"):
                if not dry_run:
                    await asyncio.to_thread(db.mark_confirm_reminder_status, ext_ref, "confirmed")
                resolved_items.append({"external_ref": ext_ref, "status": "confirmed"})
                continue
            if st_val in (
                ItemDealStatus.ROLLED_BACK.value,
                ItemDealStatus.FAILED.value,
                "ROLLED_BACK",
                "FAILED",
            ):
                if not dry_run:
                    await asyncio.to_thread(db.mark_confirm_reminder_status, ext_ref, "stopped")
                resolved_items.append({"external_ref": ext_ref, "status": "stopped"})
                continue
            if st_val not in (ItemDealStatus.SENT.value, "SENT"):
                skipped_items.append({"external_ref": ext_ref, "reason": f"status_{st_val}"})
                continue
        else:
            try:
                fp_order = await acc.get_order(clean_id)
                fp_st = getattr(fp_order, "status", None)
            except Exception as exc:
                errors.append(f"{ext_ref}: {exc}")
                continue
            if fp_st == OrderStatuses.CLOSED:
                if not dry_run:
                    await asyncio.to_thread(db.mark_confirm_reminder_status, ext_ref, "confirmed")
                resolved_items.append({"external_ref": ext_ref, "status": "confirmed"})
                continue
            if fp_st == OrderStatuses.REFUNDED:
                if not dry_run:
                    await asyncio.to_thread(db.mark_confirm_reminder_status, ext_ref, "stopped")
                resolved_items.append({"external_ref": ext_ref, "status": "stopped"})
                continue
            if fp_st != OrderStatuses.PAID:
                skipped_items.append({"external_ref": ext_ref, "reason": f"status_{fp_st}"})
                continue

        msg_text = pick_reminder_text(ext_ref, next_attempt)
        entry = {
            "external_ref": ext_ref,
            "marketplace": marketplace,
            "chat_id": chat_id,
            "buyer_username": order.get("buyer_username"),
            "product_name": order.get("product_name"),
            "attempt": next_attempt,
            "text": msg_text,
        }
        if dry_run:
            reminded_chats_in_cycle.add((marketplace, chat_id))
            sent_items.append(entry)
            sent_count += 1
            continue

        if sent_count > 0 and send_delay_s > 0:
            await asyncio.sleep(send_delay_s)

        ok = await bridge.send_chat_message(chat_id, msg_text)
        if not ok:
            errors.append(f"{ext_ref}: не удалось отправить сообщение в чат")
            continue
        await asyncio.to_thread(
            db.record_confirm_reminder_sent,
            ext_ref,
            marketplace,
            chat_id,
            ts=ts,
        )
        sent_items.append(entry)
        sent_count += 1

    return {
        "dry_run": dry_run,
        "checked": len(orders),
        "sent": sent_items,
        "skipped": skipped_items,
        "resolved": resolved_items,
        "errors": errors,
    }


async def run_confirm_reminder_loop(
    *,
    db: OrderDB,
    config: Config,
    funpay_bridge: Any,
    playerok_bridge: Any,
    funpay_bridges: dict[str, Any] | None = None,
    is_sleeping_fn: Callable[[], Awaitable[bool]] | None = None,
    on_sent: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    on_error: Callable[[str], Awaitable[None]] | None = None,
    tick_seconds: float = 60.0,
    interval_min: int = 15,
) -> None:
    """Periodic background scheduler for polite unconfirmed-order reminders."""
    last_run_mono = 0.0
    while True:
        try:
            await asyncio.sleep(tick_seconds)
            settings = await asyncio.to_thread(get_reminder_settings, db)
            if not settings["enabled"]:
                continue
            if is_sleeping_fn is not None and await is_sleeping_fn():
                continue
            now_mono = time.monotonic()
            if last_run_mono > 0 and (now_mono - last_run_mono) < float(interval_min) * 60.0:
                continue
            last_run_mono = now_mono
            report = await run_confirm_reminder_cycle(
                db=db,
                config=config,
                funpay_bridge=funpay_bridge,
                playerok_bridge=playerok_bridge,
                funpay_bridges=funpay_bridges,
                dry_run=False,
            )
            if report["sent"] and on_sent is not None:
                await on_sent(report)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Ошибка в цикле авто-напоминания")
            if on_error is not None:
                try:
                    await on_error(f"{type(exc).__name__}: {exc}")
                except Exception as alert_error:
                    logger.warning("Could not send error notification (%s)", type(alert_error).__name__)
            await asyncio.sleep(30.0)
