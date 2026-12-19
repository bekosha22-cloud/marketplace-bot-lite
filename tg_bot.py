#!/usr/bin/env python3
"""Telegram control bot + FunPay semi-auto listener."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import sys
import time
import uuid
import order_sync
import missed_orders
from collections.abc import Awaitable, Callable, Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import rust_trial
import rust_claim_only
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from afk_service import (
    AfkDeliveryService,
    auto_hide_afk_lot,
    auto_publish_afk_lot,
    auto_republish_playerok_lot,
    deliver_afk_result,
    format_auto_hide_status,
    format_auto_publish_status,
    format_playerok_republish_status,
    get_perplexity_relay_config,
    handle_afk_issue_message,
    maybe_send_afk_upsell,
)
from auto_dumping import (
    get_dumping_settings,
    run_auto_dumping_loop,
)
from auto_reply import (
    StallManager,
    _is_ai_blocked,
    evaluate_presence_ping,
    get_auto_reply_settings,
    mark_presence_ping_sent,
    maybe_handle_pre_order_reply,
    record_admin_presence,
    sync_auto_reply_config,
)
from config import (
    Config,
    find_product_by_alias,
    load_afk_products,
    load_config,
    load_products,
    match_product_by_lot,
)
from confirm_reminder import (
    get_reminder_settings,
    run_confirm_reminder_loop,
)
from db import OrderDB
from error_alerts import ErrorAlertManager, redact_sensitive
from funpay_listener import FunPayBridge, run_funpay_auto_raise_loop
from gemini_3m_client import mask_cdk
from id_parser import (
    format_ask_message,
    format_completed_buyer_message,
    format_g3m_ask_message,
    format_g3m_completed_message,
    format_g3m_confirm_message,
    format_g3m_missing_message,
    format_g3m_queue_message,
    format_invalid_player_message,
    format_missing_player_id_message,
    format_missing_zone_message,
    format_received_id_message,
    has_partial_player_id_only,
    is_g3m_credentials_complete,
)
from order_service import OrderService, is_invalid_player_error
from playerok_listener import PlayerokBridge
from tg_handlers import (
    register_afk_handlers,
    register_autoreply_handlers,
    register_dumping_handlers,
    register_orders_handlers,
    register_settings_handlers,
    register_twitch_handlers,
)
from tg_handlers import settings as _settings
from tg_handlers.settings import (
    _apply_sleep_level_to_bridges,
    evaluate_auto_eco_sleep,
    get_auto_eco_settings,
    get_sleep_level,
)
from tg_views import (
    _bridge_for,
    _format_afk_delivery_notice,
    _format_afk_overview,
    _format_analytics_view,
    _format_autoreply_panel,
    _format_dumping_panel,
    _format_dumping_report,
    _format_reminder_panel,
    _format_reminder_report,
    _format_stats_view,
    _format_twitch_dashboard,
    _market_label,
    render_order_card,
)
from twitch_farmer import (
    TwitchFarmService,
)

logger = logging.getLogger(__name__)

# Public compatibility helpers from before the Telegram handlers were split.
_persist_env_value = _settings._persist_env_value
get_manual_budget_usd = _settings.get_manual_budget_usd
set_manual_budget_usd = _settings.set_manual_budget_usd
get_sleep_mode = _settings.get_sleep_mode
set_sleep_level_setting = _settings.set_sleep_level_setting
set_sleep_mode_setting = _settings.set_sleep_mode_setting

def estimate_manual_order_cost_usd(product: dict[str, Any] | None, quantity: int) -> float:
    if not product:
        return 0.0
    unit = float(product.get("manual_cost_usd") or 0.0)
    if unit <= 0:
        return 0.0
    return round(unit * max(1, int(quantity)), 2)


def unaffordable_enabled_aliases(products: list[dict[str, Any]], remaining_usd: float) -> list[str]:
    return [
        str(p["alias"])
        for p in products
        if p.get("enabled") is not False
        and p.get("alias")
        and float(p.get("manual_cost_usd") or 0.0) > remaining_usd + 1e-6
    ]


async def handle_manual_budget_for_order(
    *,
    db: OrderDB,
    bridge: Any,
    products: list[dict[str, Any]],
    product: dict[str, Any] | None,
    quantity: int,
    external_ref: str,
    chat_id: str | None,
) -> dict[str, Any]:
    """Track manual USD budget on incoming orders; refund and hide lots when depleted."""
    cost = estimate_manual_order_cost_usd(product, quantity)
    result = await asyncio.to_thread(db.apply_manual_budget, external_ref, cost)
    if result.get("duplicate") or "budget_after" not in result:
        return result

    if result["blocked"]:
        try:
            refund = (
                await bridge.refund_order(external_ref)
                if bridge is not None and hasattr(bridge, "refund_order")
                else {"ok": False, "error": "FunPay не подключён"}
            )
        except Exception as exc:
            refund = {"ok": False, "error": type(exc).__name__}
        result["refund"] = refund
        if chat_id and getattr(bridge, "is_connected", False):
            notice = (
                "Товар закончился. Мы оформили полный возврат на FunPay. Извините за неудобства!"
                if refund.get("ok") else
                "Товар закончился. Возврат пока не подтверждён. Продавец проверит заказ."
            )
            try:
                await bridge.send_chat_message(chat_id, notice)
            except Exception as exc:
                logger.warning("Budget notice failed (%s)", type(exc).__name__)

    to_hide = unaffordable_enabled_aliases(products, result["budget_after"])
    result["hidden"] = []
    if to_hide and getattr(bridge, "is_connected", False) and hasattr(bridge, "deactivate_lots_by_aliases"):
        try:
            result["hidden"] = await bridge.deactivate_lots_by_aliases(to_hide, products, is_afk=False)
        except Exception as exc:
            logger.warning("Budget lot deactivation failed (%s)", type(exc).__name__)
            result["hide_failed"] = True
    return result


_AI_DRAFTS: dict[str, dict[str, str]] = {}


class AdminOnlyMiddleware(BaseMiddleware):
    def __init__(
        self,
        admin_id: int | Iterable[int],
        *,
        on_admin_activity: Callable[[], None] | None = None,
    ):
        if isinstance(admin_id, int):
            ids = [int(admin_id)]
        else:
            ids = [int(aid) for aid in admin_id]
        if not ids:
            raise ValueError("AdminOnlyMiddleware requires at least one admin_id.")
        self.admin_id = ids[0]
        self.admin_ids = set(ids)
        self.on_admin_activity = on_admin_activity

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None) or data.get("event_from_user")
        if user is None or user.id not in self.admin_ids:
            return None
        if self.on_admin_activity is not None:
            try:
                self.on_admin_activity()
            except Exception as exc:
                logger.debug("Admin activity callback failed (%s)", type(exc).__name__)
        return await handler(event, data)


async def _broadcast_admins(
    bot: Bot,
    admin_ids: Iterable[int],
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    """Send a notification to every configured admin; return the primary admin's Message if sent."""
    ids = tuple(dict.fromkeys(int(aid) for aid in admin_ids))
    primary_sent: Message | None = None
    for idx, aid in enumerate(ids):
        try:
            sent = await bot.send_message(chat_id=aid, text=text, reply_markup=reply_markup)
            if idx == 0:
                primary_sent = sent
        except Exception as exc:
            logger.warning("Не удалось отправить уведомление админу %s: %s", aid, exc)
    return primary_sent


async def run_processing_recovery_loop(
    *,
    bot: Bot,
    admin_id: int,
    config: Config,
    service: OrderService,
    funpay_bridge: FunPayBridge,
    in_flight_exec_ids: set[int],
    recovery_event: asyncio.Event,
    interval_s: float = 20.0,
    connect_timeout_s: float = 15.0,
    playerok_bridge: PlayerokBridge | None = None,
    funpay_bridges: dict[str, FunPayBridge] | None = None,
    error_alerts: ErrorAlertManager | None = None,
) -> None:
    waiters = []
    fp_list = list((funpay_bridges or {"funpay": funpay_bridge}).values())
    for fp_b in fp_list:
        if fp_b.is_configured and not getattr(fp_b, "is_sleeping", False):
            waiters.append(fp_b.wait_until_connected(timeout=connect_timeout_s))
    if playerok_bridge is not None and playerok_bridge.is_configured:
        waiters.append(playerok_bridge.wait_until_connected(timeout=connect_timeout_s))
    if waiters:
        await asyncio.gather(*waiters)
    while True:
        all_fp_sleeping = bool(fp_list) and all(
            getattr(fp_b, "is_sleeping", False) or not fp_b.is_configured for fp_b in fp_list
        )
        if all_fp_sleeping and (playerok_bridge is None or not playerok_bridge.is_configured):
            try:
                await asyncio.wait_for(recovery_event.wait(), timeout=max(60.0, interval_s * 3))
            except asyncio.TimeoutError:
                pass
            recovery_event.clear()
            continue
        last_results: list[dict[str, Any]] = []
        try:
            last_results = await recover_processing_orders_once(
                bot=bot,
                admin_id=admin_id,
                config=config,
                service=service,
                funpay_bridge=funpay_bridge,
                exclude_pending_ids=set(in_flight_exec_ids),
                playerok_bridge=playerok_bridge,
                funpay_bridges=funpay_bridges,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Ошибка фоновой допроверки processing-заказов: %s", exc)
            if error_alerts is not None:
                await error_alerts.report(
                    "orders:recovery",
                    "Сбой фоновой допроверки заказов",
                    f"{type(exc).__name__}: {exc}",
                    cooldown_s=1800.0,
                )
        has_g3m_active = any(
            not r.get("done") and str((r.get("pending") or {}).get("product_alias") or "") == "gemini_3m"
            for r in last_results
        )
        wait_timeout = min(interval_s, 10.0) if has_g3m_active else interval_s
        try:
            await asyncio.wait_for(recovery_event.wait(), timeout=wait_timeout)
        except asyncio.TimeoutError:
            pass
        recovery_event.clear()


async def _handle_recovery_result(
    *,
    bot: Bot,
    admin_id: int,
    config: Config,
    service: OrderService,
    funpay_bridge: FunPayBridge,
    res: dict[str, Any],
    fallback_message_id: int | None = None,
    playerok_bridge: PlayerokBridge | None = None,
    funpay_bridges: dict[str, FunPayBridge] | None = None,
) -> None:
    pending = res.get("pending")
    if not res.get("done"):
        if (
            res.get("provider") == "gemini_3m"
            and res.get("should_notify_queue")
            and pending is not None
        ):
            market = pending.get("marketplace")
            bridge = _bridge_for(market, funpay_bridge, playerok_bridge, funpay_bridges)
            chat_id = pending.get("chat_id")
            if chat_id and bridge is not None and bridge.is_connected:
                q_msg = format_g3m_queue_message(
                    res.get("queue_position"),
                    res.get("queue_total"),
                    status=str(res.get("status") or "pending"),
                    is_update=True,
                )
                await bridge.send_chat_message(chat_id, q_msg)
            tg_msg_id = pending.get("tg_message_id") or fallback_message_id
            if tg_msg_id:
                text, kb = render_order_card(
                    pending,
                    dry_run=config.dry_run,
                    products=service.products,
                    s2t_auto_buy=config.s2t_auto_buy,
                )
                try:
                    await bot.edit_message_text(
                        chat_id=admin_id,
                        message_id=int(tg_msg_id),
                        text=text,
                        reply_markup=kb,
                    )
                except TelegramBadRequest:
                    pass
        return

    if not res.get("transitioned"):
        return
    if not pending:
        return

    is_g3m = res.get("provider") == "gemini_3m" or str(pending.get("product_alias") or "") == "gemini_3m"
    text, kb = render_order_card(
        pending,
        dry_run=config.dry_run,
        products=service.products,
        s2t_auto_buy=config.s2t_auto_buy,
    )
    is_primary_admin = int(admin_id) == int(config.telegram_admin_id)
    tg_msg_id = (pending.get("tg_message_id") if is_primary_admin else None) or fallback_message_id
    if tg_msg_id:
        try:
            await bot.edit_message_text(
                chat_id=admin_id,
                message_id=int(tg_msg_id),
                text=text,
                reply_markup=kb,
            )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                sent = await bot.send_message(chat_id=admin_id, text=text, reply_markup=kb)
                if is_primary_admin:
                    await asyncio.to_thread(
                        service.db.update_pending, pending["id"], tg_message_id=sent.message_id
                    )

    ext_ref = html.escape(str(pending.get("external_ref") or f"#{pending['id']}"))
    market = pending.get("marketplace")
    market_name = _market_label(market, funpay_bridges)
    bridge = _bridge_for(market, funpay_bridge, playerok_bridge, funpay_bridges)
    chat_id = pending.get("chat_id")
    if res.get("ok"):
        vouchers = res.get("vouchers") or []
        if is_g3m:
            rem_line = (
                f"\n🔑 Остаток активаций на CDK: <b>{res['remaining_uses']}</b>"
                if res.get("remaining_uses") is not None
                else ""
            )
            details = [f"✔️ <b>Заказ {ext_ref} (Gemini Pro 3M) успешно активирован!</b>{rem_line}"]
        else:
            details = [f"✔️ <b>Заказ {ext_ref} завершён в SHOP2TOPUP!</b>"]
            if vouchers:
                details.append(f"Коды/ваучеры: <code>{html.escape(str(vouchers))}</code>")
        if chat_id and bridge is not None and bridge.is_connected:
            reply_text = format_g3m_completed_message() if is_g3m else format_completed_buyer_message(vouchers)
            sent_msg = await bridge.send_chat_message(chat_id, reply_text)
            details.append(
                f"💬 Покупатель уведомлён в чате {market_name}."
                if sent_msg
                else f"⚠️ Не удалось отправить сообщение покупателю в чат {market_name}."
            )
        elif chat_id:
            logger.warning(
                "Заказ %s завершён при восстановлении, но %s не подключён — покупатель (chat_id=%s) не уведомлён.",
                pending.get("external_ref") or pending.get("id"),
                market_name,
                chat_id,
            )
            details.append(
                f"⚠️ <b>{market_name} не подключён</b> — покупатель НЕ уведомлён автоматически, отправьте подтверждение вручную."
            )
        raw_ref = str(pending.get("external_ref") or "")
        if (
            market == "playerok"
            and config.playerok_auto_confirm
            and raw_ref.startswith("PLK-")
            and bridge is not None
            and bridge.is_connected
        ):
            confirmed = await bridge.confirm_deal(raw_ref)
            details.append(
                "✅ Сделка на Playerok отмечена выполненной."
                if confirmed
                else "⚠️ Не удалось отметить сделку выполненной на Playerok."
            )
        done_text = "\n".join(details)
        await bot.send_message(chat_id=admin_id, text=done_text)
        co_owners = [aid for aid in config.get_telegram_admin_ids() if aid != admin_id]
        if co_owners:
            await _broadcast_admins(bot, co_owners, done_text)
    else:
        err = html.escape(str(res.get("error") or "Неизвестная ошибка"))
        if is_g3m:
            buyer_err = str(res.get("buyer_error_msg") or res.get("error") or "Ошибка активации")
            if chat_id and bridge is not None and bridge.is_connected:
                await bridge.send_chat_message(
                    chat_id,
                    f"⚠️ Не удалось выполнить активацию Gemini Pro: {buyer_err}\n"
                    "Пожалуйста, проверьте/исправьте проблему и пришлите данные аккаунта заново.",
                )
            refund_note = (
                " (✅ 1 активация возвращена на CDK)"
                if res.get("refunded")
                else ""
            )
            err_text = f"⚠️ <b>Заказ {ext_ref} (Gemini 3M) завершился ошибкой{refund_note}:</b>\n<code>{err}</code>"
        else:
            err_text = f"⚠️ <b>Заказ {ext_ref} завершился ошибкой:</b>\n<code>{err}</code>"
        await bot.send_message(chat_id=admin_id, text=err_text)
        co_owners = [aid for aid in config.get_telegram_admin_ids() if aid != admin_id]
        if co_owners:
            await _broadcast_admins(bot, co_owners, err_text)


async def recover_processing_orders_once(
    *,
    bot: Bot,
    admin_id: int,
    config: Config,
    service: OrderService,
    funpay_bridge: FunPayBridge,
    exclude_pending_ids: set[int] | None = None,
    playerok_bridge: PlayerokBridge | None = None,
    funpay_bridges: dict[str, FunPayBridge] | None = None,
) -> list[dict[str, Any]]:
    results = await asyncio.to_thread(
        service.poll_all_processing_orders,
        exclude_pending_ids=exclude_pending_ids,
    )
    for res in results:
        await _handle_recovery_result(
            bot=bot,
            admin_id=admin_id,
            config=config,
            service=service,
            funpay_bridge=funpay_bridge,
            res=res,
            playerok_bridge=playerok_bridge,
            funpay_bridges=funpay_bridges,
        )
    return results


async def execute_g3m_and_notify(
    *,
    bot: Bot,
    admin_ids: Iterable[int],
    config: Config,
    service: OrderService,
    funpay_bridge: FunPayBridge,
    playerok_bridge: PlayerokBridge | None,
    funpay_bridges: dict[str, FunPayBridge] | None,
    active_exec_ids: set[int],
    recovery_event: asyncio.Event | None,
    pid: int,
    cdk: str | None = None,
    force_neg: bool = False,
    force_confirm: bool = False,
    reply_target_chat_id: int | None = None,
    card_message_id: int | None = None,
) -> dict[str, Any]:
    ids = tuple(dict.fromkeys(int(aid) for aid in admin_ids))
    primary_admin = ids[0]
    active_exec_ids.add(pid)
    try:
        res = await asyncio.to_thread(
            service.execute_gemini_3m_order,
            pid,
            cdk=cdk,
            force_negative=force_neg,
            force_confirm=force_confirm,
        )
    finally:
        active_exec_ids.discard(pid)

    pending = res.get("pending") or await asyncio.to_thread(service.db.get_pending, pid)
    if pending is not None:
        t_chat = reply_target_chat_id or primary_admin
        t_msg = card_message_id or pending.get("tg_message_id")
        text, kb = render_order_card(
            pending,
            dry_run=config.dry_run,
            products=service.products,
            s2t_auto_buy=config.s2t_auto_buy,
        )
        if t_msg:
            try:
                await bot.edit_message_text(
                    chat_id=int(t_chat),
                    message_id=int(t_msg),
                    text=text,
                    reply_markup=kb,
                )
            except TelegramBadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    sent = await bot.send_message(chat_id=int(t_chat), text=text, reply_markup=kb)
                    await asyncio.to_thread(
                        service.db.update_pending, pending["id"], tg_message_id=sent.message_id
                    )
        else:
            sent = await bot.send_message(chat_id=int(t_chat), text=text, reply_markup=kb)
            await asyncio.to_thread(
                service.db.update_pending, pending["id"], tg_message_id=sent.message_id
            )
    if pending is not None and pending.get("state") == "processing" and recovery_event is not None:
        recovery_event.set()

    if res.get("dry_run"):
        await _broadcast_admins(bot, ids, f"🧪 {html.escape(str(res.get('message') or ''))}")
        return res

    market = pending.get("marketplace") if pending else "funpay"
    market_name = _market_label(market, funpay_bridges)
    bridge = _bridge_for(market, funpay_bridge, playerok_bridge, funpay_bridges)
    buyer_chat_id = pending.get("chat_id") if pending else None
    ext_ref = html.escape(str((pending or {}).get("external_ref") or f"#{pid}"))

    if res.get("ok"):
        if res.get("queued"):
            q_pos = res.get("queue_position")
            q_tot = res.get("queue_total")
            if buyer_chat_id and bridge is not None and bridge.is_connected:
                await bridge.send_chat_message(
                    buyer_chat_id,
                    format_g3m_queue_message(q_pos, q_tot, status=str(res.get("status") or "pending")),
                )
            rem_str = (
                f" | Остаток на CDK: <b>{res['remaining_uses']}</b>"
                if res.get("remaining_uses") is not None
                else ""
            )
            await _broadcast_admins(
                bot,
                ids,
                f"🚀 <b>Заказ {ext_ref} поставлен в очередь Gemini 3M API!</b>\n"
                f"Задача: <code>#{res.get('task_id')}</code> | "
                f"Позиция: <b>{q_pos or '—'}/{q_tot or '—'}</b>{rem_str}",
            )
        elif res.get("status") == "completed":
            if buyer_chat_id and bridge is not None and bridge.is_connected:
                await bridge.send_chat_message(buyer_chat_id, format_g3m_completed_message())
            raw_ref = str((pending or {}).get("external_ref") or "")
            if (
                market == "playerok"
                and config.playerok_auto_confirm
                and raw_ref.startswith("PLK-")
                and bridge is not None
                and bridge.is_connected
            ):
                await bridge.confirm_deal(raw_ref)
            await _broadcast_admins(
                bot,
                ids,
                f"✔️ <b>Заказ {ext_ref} (Gemini 3M) выполнен сразу!</b> Покупатель уведомлён в {market_name}.",
            )
    else:
        if res.get("needs_cdk"):
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🔑 Вставить CDK и запустить", callback_data=f"g3mcdk:{pid}")]
                ]
            )
            await _broadcast_admins(
                bot,
                ids,
                f"🔑 <b>Для заказа {ext_ref} нужен рабочий G3M CDK!</b>\n"
                f"{html.escape(str(res.get('message') or ''))}",
                reply_markup=kb,
            )
        elif not res.get("needs_confirm") and not res.get("needs_force"):
            buyer_err = str(res.get("buyer_error_msg") or res.get("message") or "Ошибка активации")
            if buyer_chat_id and bridge is not None and bridge.is_connected and res.get("error_code"):
                await bridge.send_chat_message(
                    buyer_chat_id,
                    f"⚠️ Не удалось запустить активацию: {buyer_err}\n"
                    "Проверьте данные и отправьте их ещё раз.",
                )
            await _broadcast_admins(
                bot,
                ids,
                f"⚠️ <b>Ошибка запуска Gemini 3M по {ext_ref}:</b>\n<code>{html.escape(buyer_err)}</code>",
            )
    return res


def build_dispatcher(
    config: Config,
    service: OrderService,
    funpay_bridge: FunPayBridge,
    *,
    in_flight_exec_ids: set[int] | None = None,
    recovery_event: asyncio.Event | None = None,
    playerok_bridge: PlayerokBridge | None = None,
    afk_service: AfkDeliveryService | None = None,
    funpay_bridges: dict[str, FunPayBridge] | None = None,
    twitch_farm: TwitchFarmService | None = None,
    stall_manager: StallManager | None = None,
    error_alerts: ErrorAlertManager | None = None,
) -> Dispatcher:
    admin_ids = config.get_telegram_admin_ids()
    if not admin_ids:
        raise ValueError("TELEGRAM_ADMIN_ID не задан.")

    dp = Dispatcher(storage=MemoryStorage())
    db = service.db
    admin_mw = AdminOnlyMiddleware(
        admin_ids,
        on_admin_activity=lambda: record_admin_presence(db),
    )
    dp.message.outer_middleware(admin_mw)
    dp.callback_query.outer_middleware(admin_mw)

    router = Router()
    products = service.products
    afk = afk_service or AfkDeliveryService(db, config, load_afk_products())
    tw_farm = twitch_farm or TwitchFarmService(db, config, afk_service=afk)
    fp_bridges: dict[str, FunPayBridge] = dict(funpay_bridges or {"funpay": funpay_bridge})
    active_exec_ids = in_flight_exec_ids if in_flight_exec_ids is not None else set()

    async def sync_card_message(
        bot: Bot,
        pending: dict[str, Any],
        *,
        chat_id: int,
        message_id: int | None = None,
        show_product_picker: bool = False,
        prefix: str = "",
    ) -> int:
        text, kb = render_order_card(
            pending,
            dry_run=config.dry_run,
            products=products,
            show_product_picker=show_product_picker,
            s2t_auto_buy=config.s2t_auto_buy,
        )
        full_text = f"{prefix}\n\n{text}" if prefix else text
        if message_id is not None:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=full_text,
                    reply_markup=kb,
                )
                return message_id
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return message_id
                logger.debug("Не удалось отредактировать карточку %s: %s", message_id, exc)
        sent = await bot.send_message(chat_id=chat_id, text=full_text, reply_markup=kb)
        await asyncio.to_thread(db.update_pending, pending["id"], tg_message_id=sent.message_id)
        return sent.message_id

    def _platform_summary() -> tuple[str, str]:
        if not config.funpay_enabled:
            fp_line = "⏸ отключён (<code>FUNPAY_ENABLED=false</code>)"
        else:
            fp_parts = []
            for m_key, fp_b in fp_bridges.items():
                lbl = _market_label(m_key, fp_bridges)
                if getattr(fp_b, "is_sleeping", False):
                    fp_parts.append(f"💤 {html.escape(lbl)} (сон)")
                elif getattr(fp_b, "is_eco_sleeping", False):
                    fp_parts.append(f"🌿 {html.escape(fp_b.username or lbl)} (щадящий 25с)")
                elif fp_b.is_connected:
                    fp_parts.append(f"🟢 {html.escape(fp_b.username or lbl)}")
                elif fp_b.is_configured:
                    err = fp_b.last_error or "подключение..."
                    fp_parts.append(f"⚠️ {html.escape(lbl)}: <code>{html.escape(str(err)[:40])}</code>")
            fp_line = " · ".join(fp_parts) if fp_parts else "⚪ ключ не задан"

        if not config.playerok_enabled:
            plk_line = "⏸ отключён (<code>PLAYEROK_ENABLED=false</code>)"
        elif playerok_bridge is not None and playerok_bridge.is_connected:
            plk_line = f"🟢 {html.escape(playerok_bridge.username or 'подключён')}"
        elif playerok_bridge is not None and playerok_bridge.is_configured:
            err = playerok_bridge.last_error or "подключение..."
            plk_line = f"⚠️ <code>{html.escape(str(err)[:40])}</code>"
        else:
            plk_line = "⚪ токен не задан"
        return fp_line, plk_line

    async def _render_home_view() -> tuple[str, InlineKeyboardMarkup]:
        fp_line, plk_line = _platform_summary()
        sleep_lvl = await asyncio.to_thread(get_sleep_level, db)
        eco_cfg = await asyncio.to_thread(get_auto_eco_settings, db, config)
        ar_st = await asyncio.to_thread(sync_auto_reply_config, db, config)
        dmp_st = await asyncio.to_thread(get_dumping_settings, db)
        rem_st = await asyncio.to_thread(get_reminder_settings, db)
        tw_stats = await asyncio.to_thread(db.get_twitch_account_stats)
        active_orders = await asyncio.to_thread(db.list_active_pending, 50)
        tw_farming = int(tw_stats.get("farming") or 0)

        mode_badge = "🧪 DRY_RUN" if config.dry_run else "🔴 LIVE"
        if sleep_lvl == "full":
            sleep_badge = "💤 Полный сон"
        elif sleep_lvl == "eco":
            sleep_badge = "🌿 Щадящий (авто)" if eco_cfg["auto_active"] else "🌿 Щадящий"
        else:
            sleep_badge = "☀️ Активен"

        ar_badge = "🟢 ИИ" if (ar_st["enabled"] and ar_st.get("ai_enabled")) else ("🟢 Шаблон" if ar_st["enabled"] else "⏸ Выкл")
        if ar_st.get("seller_present"):
            presence_badge = "🟢 На месте"
        elif ar_st.get("presence_reason") in ("away_mode", "night_mode"):
            presence_badge = "🌙 Отошёл"
        else:
            idle_age = ar_st.get("presence_idle_age_min")
            age_part = f" {int(round(float(idle_age)))}м" if idle_age is not None else ""
            presence_badge = f"💤 Отошёл{age_part}"
        dmp_badge = f"🟢 {dmp_st['interval_min']}м" if dmp_st["enabled"] else "⏸ Выкл"
        rem_badge = "🟢 Вкл" if rem_st["enabled"] else "⏸ Выкл"
        tw_badge = f"🟢 {tw_farming} в работе" if tw_farming > 0 else ("🟢 Вкл" if tw_farm and getattr(tw_farm, "is_running", False) else "⏸ Стоп")
        orders_badge = f"🔥 {len(active_orders)} актив." if active_orders else "0 актив."

        text = (
            "⚡ <b>SShop Control · Панель управления магазином</b>\n"
            "<i>DemoShop (FunPay) × DemoStore (Playerok)</i>\n"
            "──────────────────────\n"
            f"<b>FunPay:</b> {fp_line}\n"
            f"<b>Playerok:</b> {plk_line}\n"
            f"<b>Режим:</b> {mode_badge}  ·  <b>Сон:</b> {sleep_badge}\n"
            f"<b>Присутствие:</b> {presence_badge}  ·  <b>Заказы:</b> {orders_badge}\n"
            "──────────────────────\n"
            f"🤖 Автоответ: <b>{ar_badge}</b>  ·  📉 Демпинг: <b>{dmp_badge}</b>\n"
            f"🔔 Напоминания: <b>{rem_badge}</b>  ·  🎮 Twitch: <b>{tw_badge}</b>"
        )
        sleep_btn_lbl = "☀️ Разбудить" if sleep_lvl != "off" else "🌿 Щадящий / Сон"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="📊 Статус", callback_data="nav:status"),
                    InlineKeyboardButton(text="💰 Статистика", callback_data="nav:stats"),
                    InlineKeyboardButton(text="📈 Аналитика", callback_data="nav:analytics"),
                ],
                [
                    InlineKeyboardButton(text="📦 АФК-товары", callback_data="nav:afk"),
                    InlineKeyboardButton(text="🎮 Twitch-ферма", callback_data="nav:twitch"),
                ],
                [
                    InlineKeyboardButton(text="🤖 Автоответчик", callback_data="nav:autoreply"),
                    InlineKeyboardButton(text="📉 Автодемпинг", callback_data="nav:dumping"),
                ],
                [
                    InlineKeyboardButton(text="🔔 Напоминания", callback_data="nav:remind"),
                    InlineKeyboardButton(text="🚀 Поднять лоты", callback_data="fpraise"),
                ],
                [
                    InlineKeyboardButton(text=sleep_btn_lbl, callback_data="nav:sleep"),
                    InlineKeyboardButton(text="⚙️ Сервис", callback_data="nav:settings"),
                ],
                [
                    InlineKeyboardButton(text="📜 История", callback_data="nav:history"),
                    InlineKeyboardButton(text="🔄 Обновить", callback_data="nav:home"),
                ],
            ]
        )
        return text, kb

    async def _render_sleep_view() -> tuple[str, InlineKeyboardMarkup]:
        sleep_lvl = await asyncio.to_thread(get_sleep_level, db)
        eco_cfg = await asyncio.to_thread(get_auto_eco_settings, db, config)
        if sleep_lvl == "full":
            cur_txt = "💤 <b>Полный сон</b> (FunPay отключён, нагрузка ~0%)"
        elif sleep_lvl == "eco":
            auto_tag = " (включён автоматически)" if eco_cfg["auto_active"] else ""
            cur_txt = f"🌿 <b>Щадящий режим</b>{auto_tag} — опрос 25с, АФК-выдача работает, демпинг/автоподнятие на паузе"
        else:
            cur_txt = "☀️ <b>Активный режим</b> (опрос 5с, все модули работают)"
        auto_line = (
            f"🟢 ВКЛ (<code>{eco_cfg['start_hour']:02d}:00–{eco_cfg['end_hour']:02d}:00</code>, простой <b>{eco_cfg['idle_min']} мин</b>)"
            if eco_cfg["enabled"]
            else "⏸ ВЫКЛ"
        )
        text = (
            "🌙 <b>Управление сном</b>\n"
            "──────────────────────\n"
            f"Сейчас: {cur_txt}\n"
            f"Авто-щадящий ночью: {auto_line}\n\n"
            "<i>В щадящем режиме бот сам засыпает ночью при простое и мгновенно просыпается утром или при твоём ответе в чате.</i>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=f"{'✅ ' if sleep_lvl == 'eco' else ''}🌿 Щадящий (25с)",
                        callback_data="botsleep:eco",
                    ),
                    InlineKeyboardButton(
                        text=f"{'✅ ' if sleep_lvl == 'full' else ''}💤 Полный сон",
                        callback_data="botsleep:full",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text=f"{'✅ ' if sleep_lvl == 'off' else ''}☀️ Активный (разбудить)",
                        callback_data="botsleep:off",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text=f"🌙 Авто-щадящий: {'ВКЛ' if eco_cfg['enabled'] else 'ВЫКЛ'}",
                        callback_data="botsleep:auto",
                    ),
                    InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"),
                ],
            ]
        )
        return text, kb

    async def _render_settings_view() -> tuple[str, InlineKeyboardMarkup]:
        mode_line = "🧪 DRY_RUN" if config.dry_run else "🔴 LIVE"
        cfg_r = await asyncio.to_thread(get_perplexity_relay_config, db)
        px_line = f"🟢 <code>{html.escape(str(cfg_r.get('supplier_chat_id') or '—'))}</code>" if cfg_r.get("enabled") else "⏸ Выкл"
        text = (
            "⚙️ <b>Сервисные настройки</b>\n"
            "──────────────────────\n"
            f"Режим работы: <b>{mode_line}</b>\n"
            f"Perplexity ретранслятор: {px_line}\n\n"
            "<b>Скрытые команды (если нужны вручную):</b>\n"
            "• <code>/set_funpay_key</code> — обновить golden_key FunPay\n"
            "• <code>/set_playerok_token</code> — обновить токен Playerok\n"
            "• <code>/mode</code> — переключить DRY_RUN ↔ LIVE\n"
            "• <code>/perplexity</code> — настроить ретранслятор кодов\n"
            "• <code>/history</code> — подробная история продаж и PnL"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="📜 История продаж", callback_data="nav:history"),
                    InlineKeyboardButton(text="🔄 Обновить статус", callback_data="nav:status"),
                ],
                [
                    InlineKeyboardButton(text="🏠 В меню", callback_data="nav:home"),
                ],
            ]
        )
        return text, kb

    async def _render_status_view() -> tuple[str, InlineKeyboardMarkup]:
        active = await asyncio.to_thread(db.list_active_pending, 50)
        fp_line, plk_line = _platform_summary()

        sleep_lvl = await asyncio.to_thread(get_sleep_level, db)
        eco_cfg = await asyncio.to_thread(get_auto_eco_settings, db, config)
        if sleep_lvl == "full":
            sleep_status_txt = "💤 Полный сон"
        elif sleep_lvl == "eco":
            auto_tag = " (авто)" if eco_cfg["auto_active"] else ""
            sleep_status_txt = f"🌿 Щадящий{auto_tag} (25с)"
        else:
            sleep_status_txt = "☀️ Выключен (активен)"
        auto_eco_txt = (
            f"🟢 {eco_cfg['start_hour']:02d}:00–{eco_cfg['end_hour']:02d}:00 (простой {eco_cfg['idle_min']}м)"
            if eco_cfg["enabled"]
            else "⏸ выкл"
        )
        sleep_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="☀️ Разбудить" if sleep_lvl != "off" else "🌿 Щадящий",
                        callback_data="botsleep:off" if sleep_lvl != "off" else "botsleep:eco",
                    ),
                    InlineKeyboardButton(
                        text="🌿 Щадящий" if sleep_lvl == "full" else "💤 Полный сон",
                        callback_data="botsleep:eco" if sleep_lvl == "full" else "botsleep:full",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text=(
                            "🌙 Авто-щадящий: ВКЛ"
                            if eco_cfg["enabled"]
                            else "🌙 Авто-щадящий: ВЫКЛ"
                        ),
                        callback_data="botsleep:auto",
                    ),
                    InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"),
                ],
            ]
        )

        s2t_line = "✅ задан" if config.s2t_api_key else "⏸ пуст"
        tg_proxy_line = (
            f"прокси (<code>{html.escape(mask_proxy_url(config.telegram_proxy))}</code>)"
            if config.telegram_proxy
            else "напрямую"
        )
        mode_line = "🧪 DRY_RUN" if config.dry_run else "🔴 LIVE"
        ar_st = await asyncio.to_thread(sync_auto_reply_config, db, config)
        if not ar_st["enabled"]:
            ar_line = "⏸ выключен"
        elif ar_st["mode"] == "away":
            ar_line = "🌙 Отошёл"
        else:
            ai_tag = f"ИИ ({ar_st['ai_mode']})" if ar_st.get("ai_enabled") else "шаблон"
            ar_line = f"🟢 {ai_tag}, FAQ: {len(ar_st['rules'])}"
        dmp_st = await asyncio.to_thread(get_dumping_settings, db)
        dmp_line = (
            f"🟢 {dmp_st['interval_min']}м, -{dmp_st['step_rub']}₽"
            if dmp_st["enabled"]
            else "⏸ выключен"
        )
        rem_st = await asyncio.to_thread(get_reminder_settings, db)
        rem_line = (
            f"🟢 через {rem_st['first_min']}м (макс {rem_st['max_count']})"
            if rem_st["enabled"]
            else "⏸ выключено"
        )
        active_errs = error_alerts.get_active_errors() if error_alerts is not None else {}
        err_line = (
            f"\n🚨 <b>Активные ошибки:</b> {len(active_errs)} (подробнее: /alerts)"
            if active_errs
            else ""
        )
        text = (
            "📊 <b>Статус бота</b>\n"
            "──────────────────────\n"
            f"<b>Playerok:</b> {plk_line}\n"
            f"<b>FunPay:</b> {fp_line}\n"
            f"<b>Режим:</b> {mode_line}  ·  <b>Telegram:</b> {tg_proxy_line}\n"
            "──────────────────────\n"
            f"🤖 <b>Автоответчик:</b> {ar_line}\n"
            f"📉 <b>Автодемпинг:</b> {dmp_line}\n"
            f"🔔 <b>Напоминания:</b> {rem_line}\n"
            f"🌙 <b>Спящий режим:</b> {sleep_status_txt} · Авто: {auto_eco_txt}\n"
            "──────────────────────\n"
            f"🔑 <b>S2T:</b> {s2t_line}  ·  <b>USDT:</b> {config.usdt_rub_rate:.2f} ₽  ·  <b>В работе:</b> {len(active)}"
            f"{err_line}"
        )
        return text, sleep_kb

    def _render_alerts_view() -> tuple[str, InlineKeyboardMarkup]:
        if error_alerts is None:
            enabled = (db.get_setting(ErrorAlertManager.SETTING_ENABLED) or "1").strip().lower() not in (
                "0",
                "false",
                "off",
                "no",
                "нет",
            )
            active_errs: dict[str, dict[str, Any]] = {}
        else:
            enabled = error_alerts.is_enabled()
            active_errs = error_alerts.get_active_errors()
        status_txt = "🟢 Включены" if enabled else "⏸ Выключены"
        lines = [
            "🚨 <b>Уведомления об ошибках</b>",
            f"Статус: <b>{status_txt}</b>",
            "",
        ]
        if active_errs:
            lines.append(f"<b>Активные сбои ({len(active_errs)}):</b>")
            for info in list(active_errs.values())[:10]:
                icon = "🚨" if info.get("severity") == "error" else "⚠️"
                lines.append(f"{icon} <b>{html.escape(str(info.get('title') or ''))}</b>")
                det = str(info.get("detail") or "").strip()
                if det:
                    lines.append(f"<code>{html.escape(det[:220])}</code>")
        else:
            lines.append("✅ Активных ошибок нет — все системы в норме.")
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="⏸ Выключить алерты" if enabled else "🟢 Включить алерты",
                        callback_data="alerts:toggle",
                    ),
                    InlineKeyboardButton(text="🔄 Обновить", callback_data="alerts:refresh"),
                ],
                [InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home")],
            ]
        )
        return "\n".join(lines), kb

    @router.message(Command("alerts"))
    async def cmd_alerts(message: Message) -> None:
        text, kb = await asyncio.to_thread(_render_alerts_view)
        await message.answer(text, reply_markup=kb)

    @router.callback_query(F.data.in_({"alerts:toggle", "alerts:refresh"}))
    async def cb_alerts_action(callback: CallbackQuery) -> None:
        if callback.data == "alerts:toggle":
            if error_alerts is not None:
                cur_en = await asyncio.to_thread(error_alerts.is_enabled)
                new_en = await asyncio.to_thread(error_alerts.set_enabled, not cur_en)
            else:
                cur_en = (await asyncio.to_thread(db.get_setting, ErrorAlertManager.SETTING_ENABLED) or "1").strip().lower() not in (
                    "0",
                    "false",
                    "off",
                    "no",
                    "нет",
                )
                new_en = not cur_en
                await asyncio.to_thread(
                    db.set_setting,
                    ErrorAlertManager.SETTING_ENABLED,
                    "1" if new_en else "0",
                )
            await callback.answer("Алерты включены" if new_en else "Алерты выключены")
        else:
            await callback.answer("Обновлено")
        text, kb = await asyncio.to_thread(_render_alerts_view)
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.message(Command("start", "help"))
    async def cmd_start(message: Message, state: FSMContext) -> None:
        await state.clear()
        text, kb = await _render_home_view()
        await message.answer(text, reply_markup=kb)

    @router.message(Command("cancel"))
    async def cmd_cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("Текущее действие отменено.")

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        text, kb = await _render_status_view()
        await message.answer(text, reply_markup=kb)

    @router.callback_query(F.data.startswith("nav:"))
    async def cb_nav(callback: CallbackQuery, state: FSMContext) -> None:
        target = callback.data.split(":", 1)[1]
        await state.clear()
        kb: InlineKeyboardMarkup | None = None
        if target == "home":
            text, kb = await _render_home_view()
        elif target == "status":
            text, kb = await _render_status_view()
        elif target == "stats":
            text, kb = await asyncio.to_thread(_format_stats_view, db, config, "today")
        elif target == "analytics":
            text, kb = await asyncio.to_thread(
                _format_analytics_view, db, config, afk, tab="overview", period="7d"
            )
        elif target == "afk":
            await asyncio.to_thread(afk.reload_products)
            counts = await asyncio.to_thread(db.count_afk_stock)
            text, kb = _format_afk_overview(afk, counts)
        elif target == "twitch":
            text, kb = await asyncio.to_thread(_format_twitch_dashboard, tw_farm, db, config)
        elif target == "autoreply":
            text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        elif target == "dumping":
            text, kb = await asyncio.to_thread(_format_dumping_panel, db, config)
        elif target == "remind":
            text, kb = await asyncio.to_thread(_format_reminder_panel, db)
        elif target == "sleep":
            text, kb = await _render_sleep_view()
        elif target == "settings":
            text, kb = await _render_settings_view()
        elif target == "history":
            summary = await asyncio.to_thread(db.summary)
            recent = await asyncio.to_thread(db.recent_financial_events, 12)
            lines = [
                "📜 <b>История продаж (все каналы)</b>",
                f"Продаж: <b>{int(summary.get('total_sales_count') or 0)}</b> | Возвратов: <b>{int(summary.get('refunded_count') or 0)}</b>",
                f"Оборот: <b>{float(summary.get('total_sales_rub') or 0):.0f} ₽</b> → К выводу: <b>{float(summary.get('total_net_payout_rub') or 0):.0f} ₽</b>",
                f"Чистая прибыль: <b>{float(summary.get('total_profit_rub') or 0):+.1f} ₽</b>",
                "",
            ]
            for row in recent:
                lines.append(
                    f"• <code>{html.escape(str(row['created_at'])[:16])}</code> | "
                    f"{html.escape(str(row['marketplace']))} | "
                    f"<b>{html.escape(str(row['status']))}</b> | "
                    f"{html.escape(str(row['item_name']))} | "
                    f"{float(row.get('sale_price_rub') or 0):.0f}₽ (PnL <b>{float(row.get('profit_rub') or 0):+.0f} ₽</b>)"
                )
            text = "\n".join(lines)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="📊 Статистика", callback_data="nav:stats"), InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home")]]
            )
        else:
            await callback.answer()
            return
        await callback.answer()
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                await callback.message.answer(text, reply_markup=kb)

    register_orders_handlers(
        router,
        db=db,
        config=config,
        products=products,
        service=service,
        funpay_bridge=funpay_bridge,
        fp_bridges=fp_bridges,
        funpay_bridges=funpay_bridges,
        playerok_bridge=playerok_bridge,
        admin_ids=admin_ids,
        active_exec_ids=active_exec_ids,
        recovery_event=recovery_event,
        ai_drafts=_AI_DRAFTS,
        stall_manager=stall_manager,
        on_sync_card=sync_card_message,
        on_execute_g3m=execute_g3m_and_notify,
        on_handle_recovery=_handle_recovery_result,
    )
    register_settings_handlers(
        router,
        db=db,
        config=config,
        products=products,
        service=service,
        funpay_bridge=funpay_bridge,
        fp_bridges=fp_bridges,
        playerok_bridge=playerok_bridge,
        afk_service=afk,
    )
    cmd_afk_stock = register_afk_handlers(
        router,
        db=db,
        config=config,
        afk=afk,
        funpay_bridge=funpay_bridge,
        fp_bridges=fp_bridges,
        playerok_bridge=playerok_bridge,
    )
    register_autoreply_handlers(router, db=db, config=config, stall_manager=stall_manager)
    register_dumping_handlers(
        router,
        db=db,
        config=config,
        funpay_bridge=funpay_bridge,
        fp_bridges=fp_bridges,
        playerok_bridge=playerok_bridge,
    )
    register_twitch_handlers(
        router,
        db=db,
        config=config,
        afk=afk,
        tw_farm=tw_farm,
        on_afk_stock=cmd_afk_stock,
    )

    dp.include_router(router)
    return dp


def mask_proxy_url(proxy_url: str) -> str:
    raw = (proxy_url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return "***"
    if not parts.scheme or not parts.hostname:
        return "***"
    if parts.username is None and parts.password is None:
        return urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    host_port = f"{host}:{port}" if port else host
    return urlunsplit((parts.scheme, f"***@{host_port}", "", "", ""))


def is_background_sleep_level(level: str | None) -> bool:
    """Pause heavy background loops only in full sleep, keeping eco mode active."""
    return str(level or "off").strip().lower() == "full"


def create_bot(config: Config) -> Bot:
    session: AiohttpSession | None = None
    if config.telegram_proxy:
        session = AiohttpSession(proxy=config.telegram_proxy)
        logger.info("Telegram использует прокси: %s", mask_proxy_url(config.telegram_proxy))
    return Bot(
        token=config.telegram_bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


async def run_bot_app() -> None:
    config = load_config()
    admin_ids = config.get_telegram_admin_ids()
    if not config.telegram_bot_token or not admin_ids:
        print(
            "Ошибка конфигурации Telegram-бота:\n"
            "Заполните в файле .env:\n"
            "  TELEGRAM_BOT_TOKEN=<токен от @BotFather>\n"
            "  TELEGRAM_ADMIN_ID=<ваш числовой Telegram ID от @userinfobot>\n"
            "Подробная инструкция находится в README.md."
        )
        sys.exit(1)

    products = load_products()
    afk_products = load_afk_products()
    db = OrderDB()
    saved_mode = db.get_setting("dry_run")
    if saved_mode is not None:
        config.dry_run = saved_mode.strip().lower() in ("1", "true", "yes", "on")
    sync_auto_reply_config(db, config)
    service = OrderService(db, config, products)
    afk_service = AfkDeliveryService(db, config, afk_products)
    fp_keys_list = list(config.get_funpay_golden_keys()) if config.funpay_enabled else []
    saved_fp_key = (db.get_setting("funpay_golden_key") or "").strip()
    if config.funpay_enabled and saved_fp_key:
        if fp_keys_list:
            fp_keys_list[0] = saved_fp_key
        else:
            fp_keys_list = [saved_fp_key]
    funpay_bridges: dict[str, FunPayBridge] = {}
    for idx, fp_key in enumerate(fp_keys_list):
        m_id = "funpay" if idx == 0 else f"funpay{idx + 1}"
        ref_pref = "FP" if idx == 0 else f"FP{idx + 1}"
        funpay_bridges[m_id] = FunPayBridge(
            fp_key,
            poll_delay=config.funpay_poll_delay,
            marketplace_id=m_id,
            ref_prefix=ref_pref,
        )
    if "funpay" not in funpay_bridges:
        funpay_bridges["funpay"] = FunPayBridge("", poll_delay=config.funpay_poll_delay)
    funpay_bridge = funpay_bridges["funpay"]
    saved_plk_token = (db.get_setting("playerok_token") or "").strip()
    if config.playerok_enabled and saved_plk_token:
        config.playerok_token = saved_plk_token
    playerok_bridge = PlayerokBridge(
        config.playerok_token,
        user_agent=config.playerok_user_agent,
        poll_delay=config.playerok_poll_delay,
        proxy=config.playerok_proxy,
        enabled=config.playerok_enabled,
    )

    in_flight_exec_ids: set[int] = set()
    recovery_event = asyncio.Event()
    bot = create_bot(config)
    admin_ids_list = list(admin_ids)

    async def _on_twitch_notify(msg_text: str) -> None:
        await _broadcast_admins(bot, admin_ids_list, msg_text)

    error_alerts = ErrorAlertManager(
        _on_twitch_notify,
        db=db,
        default_cooldown_s=900.0,
    )

    twitch_farm: TwitchFarmService

    async def _on_twitch_stock_ready(product_alias: str, total_stock: int) -> None:
        if config.dry_run:
            return
        if not await asyncio.to_thread(twitch_farm.get_auto_publish):
            return
        fp_primary_pub = funpay_bridges.get("funpay", funpay_bridge)
        pub_res = await auto_publish_afk_lot(
            alias=product_alias,
            afk_service=afk_service,
            funpay_bridge=fp_primary_pub,
            playerok_bridge=playerok_bridge,
            stock_count=total_stock,
            check_stock=True,
        )
        if pub_res.get("skipped"):
            return
        await _broadcast_admins(bot, admin_ids_list, format_auto_publish_status(pub_res))

    twitch_farm = TwitchFarmService(
        db,
        config,
        afk_service=afk_service,
        on_notify=_on_twitch_notify,
        on_stock_ready=_on_twitch_stock_ready,
        error_alerts=error_alerts,
    )
    stall_manager = StallManager()
    dp = build_dispatcher(
        config,
        service,
        funpay_bridge,
        in_flight_exec_ids=in_flight_exec_ids,
        recovery_event=recovery_event,
        playerok_bridge=playerok_bridge,
        afk_service=afk_service,
        funpay_bridges=funpay_bridges,
        twitch_farm=twitch_farm,
        stall_manager=stall_manager,
        error_alerts=error_alerts,
    )

    admin_id = admin_ids[0]
    issue_reply_ts: dict[str, float] = {}
    upsell_sent_ts: dict[str, float] = {}
    issue_alias_refs: dict[str, set[str]] = {}
    hidden_issue_aliases: set[str] = set()
    missing_zone_hinted: set[int] = set()
    missing_pid_hinted: set[int] = set()

    async def handle_new_order(payload: dict[str, Any]) -> None:
        marketplace = str(payload.get("marketplace") or "funpay")
        bridge = _bridge_for(marketplace, funpay_bridge, playerok_bridge, funpay_bridges)

        # Request Desk is a manually delivered ZIP, separate from custom development.
        if "request desk" in str(payload["lot_description"]).casefold():
            ref = html.escape(str(payload["external_ref"]))
            await _broadcast_admins(
                bot, admin_ids,
                f"📦 <b>Request Desk</b> · {html.escape(marketplace)} · <code>{ref}</code>\n"
                "Проверьте оплату и передайте <code>reports/RequestDesk.zip</code> вручную "
                "через чат заказа. Бот не отправлял файлы и не подтверждал выполнение.",
            )
            return

        afk_res = await asyncio.to_thread(
            afk_service.prepare_delivery,
            external_ref=payload["external_ref"],
            marketplace=marketplace,
            chat_id=payload.get("chat_id"),
            buyer_username=payload.get("buyer_username"),
            lot_description=payload["lot_description"],
            sale_price_rub=float(payload["sale_price_rub"]),
            quantity=int(payload.get("quantity") or 1),
        )
        if afk_res.get("handled"):
            if afk_res.get("duplicate"):
                return
            if afk_res.get("ignored"):
                await maybe_send_afk_upsell(
                    afk_res=afk_res,
                    bridge=bridge,
                    market=marketplace,
                    config=config,
                    db=db,
                    upsell_sent_ts=upsell_sent_ts,
                )
                return
            outcome = None
            if afk_res.get("ready_to_send"):
                outcome = await deliver_afk_result(
                    afk_res,
                    bridge=bridge,
                    market=marketplace,
                    config=config,
                    afk_service=afk_service,
                )
            upsell_res = (
                await maybe_send_afk_upsell(
                    afk_res=afk_res,
                    bridge=bridge,
                    market=marketplace,
                    config=config,
                    db=db,
                    upsell_sent_ts=upsell_sent_ts,
                    delivery_outcome=outcome,
                )
                if outcome and outcome.get("ok")
                else {"sent": False}
            )
            notice_text, notice_kb = _format_afk_delivery_notice(afk_res, delivery_outcome=outcome)
            if upsell_res.get("sent"):
                notice_text += "\n📣 <i>В чат отправлен upsell услуг со скидкой 15%.</i>"
            prod = afk_res.get("product") or {}
            alias = str(prod.get("alias") or (afk_res.get("delivery") or {}).get("product_alias") or "")
            mode = str(prod.get("mode") or (afk_res.get("delivery") or {}).get("mode") or "")
            rem = afk_res.get("remaining_stock")
            should_hide_oos = bool(afk_res.get("out_of_stock"))
            should_hide_depleted = bool(
                outcome and outcome.get("ok") and mode == "stock" and rem is not None and int(rem) <= 0
            )
            if alias and not config.dry_run and (should_hide_oos or should_hide_depleted):
                reason = "закончился сток" if should_hide_oos else "выдан последний товар из стока"
                fp_hide_bridge = bridge if marketplace.startswith("funpay") else funpay_bridges.get("funpay", funpay_bridge)
                hide_res = await auto_hide_afk_lot(
                    alias=alias,
                    afk_service=afk_service,
                    funpay_bridge=fp_hide_bridge,
                    marketplace=marketplace,
                    playerok_bridge=playerok_bridge,
                    only_if_empty=mode == "stock",
                )
                notice_text += "\n\n" + format_auto_hide_status(hide_res, reason)
            elif (
                alias and marketplace == "playerok" and prod.get("enabled") is not False
                and outcome and outcome.get("ok") and not config.dry_run
            ):
                repub_res = await auto_republish_playerok_lot(
                    alias=alias,
                    afk_service=afk_service,
                    playerok_bridge=playerok_bridge or bridge,
                )
                repub_note = format_playerok_republish_status(repub_res)
                if repub_note:
                    notice_text += "\n\n" + repub_note
            await _broadcast_admins(bot, admin_ids, notice_text, reply_markup=notice_kb)
            return

        if (
            config.ignore_unknown_lots
            and match_product_by_lot(payload["lot_description"], products) is None
        ):
            ext_ref = html.escape(str(payload["external_ref"]))
            lot_desc = html.escape(str(payload["lot_description"]))
            market_name = _market_label(marketplace, funpay_bridges)
            await _broadcast_admins(
                bot,
                admin_ids,
                f"ℹ️ Заказ <code>{ext_ref}</code> [{market_name}] пропущен (нераспознанный лот: {lot_desc}).",
            )
            return

        ext_ref_str = str(payload["external_ref"])
        matched_prod = match_product_by_lot(payload["lot_description"], products)
        if (
            marketplace.startswith("funpay")
            and not config.s2t_auto_buy
            and not (matched_prod and matched_prod.get("provider") == "gemini_3m")
            and not config.dry_run
            and await asyncio.to_thread(db.get_pending_by_ref, ext_ref_str) is None
        ):
            b_res = await handle_manual_budget_for_order(
                db=db,
                bridge=bridge,
                products=products,
                product=matched_prod,
                quantity=int(payload.get("quantity") or 1),
                external_ref=ext_ref_str,
                chat_id=payload.get("chat_id"),
            )
            if b_res.get("duplicate") and b_res["blocked"]:
                return
            hidden_ok = [h["alias"] for h in (b_res.get("hidden") or []) if h.get("ok")]
            hidden_line = (
                f"\n🔒 Скрыты лоты: <code>{', '.join(hidden_ok)}</code>"
                if hidden_ok
                else ""
            )
            if b_res.get("hide_failed") or any(not h.get("ok") for h in b_res.get("hidden", [])):
                hidden_line += "\n⚠️ Не все лоты удалось скрыть. Проверьте FunPay."
            if b_res.get("blocked"):
                refund_info = b_res.get("refund") or {}
                refund_line = (
                    "✅ Возврат на FunPay оформлен автоматически."
                    if refund_info.get("ok")
                    else f"⚠️ Автовозврат не удался: <code>{html.escape(str(refund_info.get('error') or 'ошибка'))}</code>"
                )
                await _broadcast_admins(
                    bot,
                    admin_ids,
                    f"🛑 <b>Заказ {html.escape(ext_ref_str)} отклонён: не хватает ручного бюджета!</b>\n"
                    f"Остаток был: <b>${b_res['budget_before']:.2f}</b> | Нужно: <b>${b_res['order_cost']:.2f}</b>\n"
                    f"{refund_line}{hidden_line}",
                )
                return
            if b_res.get("deducted"):
                await _broadcast_admins(
                    bot,
                    admin_ids,
                    f"💵 <b>Списано из ручного бюджета по {html.escape(ext_ref_str)}:</b> "
                    f"<code>-${b_res['order_cost']:.2f}</code> → остаток <b>${b_res['budget_after']:.2f}</b>{hidden_line}",
                )

        pending, created = await asyncio.to_thread(
            service.create_incoming_order,
            external_ref=payload["external_ref"],
            marketplace=marketplace,
            chat_id=payload.get("chat_id"),
            buyer_username=payload.get("buyer_username"),
            lot_description=payload["lot_description"],
            sale_price_rub=float(payload["sale_price_rub"]),
            quantity=int(payload.get("quantity") or 1),
            initial_buyer_text=payload.get("initial_buyer_text"),
        )
        if not created:
            return
        is_g3m_order = str(pending.get("product_alias") or "") == "gemini_3m"
        text, kb = render_order_card(
            pending,
            dry_run=config.dry_run,
            products=products,
            s2t_auto_buy=config.s2t_auto_buy,
        )
        if is_g3m_order:
            cur_cdk = await asyncio.to_thread(service.get_g3m_cdk, pending)
            cdk_hint = (
                f"🔑 Текущий CDK задан (<code>{html.escape(mask_cdk(cur_cdk))}</code>)."
                if cur_cdk
                else "🔑 CDK не задан! Купите на CheapTools ($2.33) и нажмите «🔑 Вставить / сменить CDK» или <code>/g3m &lt;ключ&gt;</code>."
            )
            text = f"🤖 <b>Новый заказ Gemini 3M!</b>\n{cdk_hint}\n\n{text}"
        elif not config.s2t_auto_buy:
            header = (
                "🔔 <b>Новый НЕ-АФК заказ — ID готов к ручной отправке!</b>\n\n"
                if pending["state"] == "ready"
                else "🔔 <b>Новый НЕ-АФК заказ (требует ручной отправки):</b>\n\n"
            )
            text = header + text
        sent = await _broadcast_admins(bot, admin_ids, text, reply_markup=kb)
        if sent is not None:
            await asyncio.to_thread(db.update_pending, pending["id"], tg_message_id=sent.message_id)

        chat_id = pending.get("chat_id")
        if config.auto_ask_buyer and chat_id and bridge is not None:
            if is_g3m_order:
                if pending["state"] == "awaiting_confirm":
                    await bridge.send_chat_message(
                        chat_id,
                        format_g3m_confirm_message(pending.get("requirements") or {}),
                    )
                else:
                    await bridge.send_chat_message(chat_id, format_g3m_ask_message())
            elif pending["state"] == "ready":
                await bridge.send_chat_message(
                    chat_id,
                    format_received_id_message(pending["requirements"], pending.get("player_name")),
                )
            elif pending["state"] == "error" and is_invalid_player_error(pending.get("last_error")):
                await bridge.send_chat_message(
                    chat_id,
                    format_invalid_player_message(pending["requirements"]),
                )
            elif pending["state"] == "error" and pending.get("requirements"):
                await bridge.send_chat_message(
                    chat_id,
                    format_received_id_message(pending["requirements"], None),
                )
            elif pending["state"] in ("awaiting_id", "awaiting_product"):
                prod = find_product_by_alias(pending.get("product_alias") or "", products)
                await bridge.send_chat_message(chat_id, format_ask_message(prod))

    async def _build_ai_note_and_buttons(
        *,
        ar_res: dict[str, Any],
        marketplace: str,
        market_name: str,
        chat_id: str,
        sender_label: str,
        msg_text: str,
        bridge: Any,
        order_chat: bool = False,
    ) -> tuple[str, list[InlineKeyboardButton]]:
        btn_row: list[InlineKeyboardButton] = []
        draft_reply = str(ar_res.get("draft_reply") or "").strip()
        if ar_res.get("replied"):
            lbl = html.escape(str(ar_res.get("topic_label") or "на месте"))
            reply_preview = html.escape(str(ar_res.get("reply_text") or "")[:350])
            note = (
                f"\n<i>(бот автоответил [{lbl}]:</i>\n"
                f"<code>{reply_preview}</code><i>)</i>"
                if reply_preview
                else f"\n<i>(бот автоответил: {lbl})</i>"
            )
            if ar_res.get("presence_reason") == "idle":
                idle_age = ar_res.get("presence_idle_age_min")
                age_txt = f" ({int(round(float(idle_age)))}м)" if idle_age is not None else ""
                note += f"\n<i>💤 Бот считает, что вы отошли{age_txt}.</i>"
                btn_row.append(InlineKeyboardButton(text="🙋 Я тут", callback_data="presence:here"))
            return note, btn_row

        stall_scheduled = False
        should_stall = bool(draft_reply) or (
            ar_res.get("skipped_reason") == "ai_failed" and bool(ar_res.get("stall_enabled"))
        )
        if should_stall and bridge is not None:
            async def _on_stall_sent(stall_txt: str) -> None:
                stall_kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(text="🙋 Я тут", callback_data="presence:here"),
                            InlineKeyboardButton(
                                text="💬 Ответить",
                                callback_data=f"replychat:{marketplace}:{chat_id}",
                            ),
                        ]
                    ]
                )
                await _broadcast_admins(
                    bot,
                    admin_ids,
                    (
                        f"⏳ <b>Авто-отбивка (тянем время) → {market_name} ({sender_label}):</b>\n"
                        f"<blockquote>{html.escape(stall_txt)}</blockquote>"
                    ),
                    reply_markup=stall_kb,
                )

            stall_settings = await asyncio.to_thread(get_auto_reply_settings, db, config)
            stall_scheduled = stall_manager.schedule(
                db=db,
                config=config,
                bridge=bridge,
                marketplace=marketplace,
                chat_id=chat_id,
                msg_text=msg_text,
                order_chat=bool(ar_res.get("order_chat", order_chat)),
                history=ar_res.get("history"),
                on_sent=_on_stall_sent,
                settings=stall_settings,
            )

        if draft_reply:
            draft_id = uuid.uuid4().hex[:8]
            while len(_AI_DRAFTS) >= 200:
                _AI_DRAFTS.pop(next(iter(_AI_DRAFTS)))
            _AI_DRAFTS[draft_id] = {
                "marketplace": marketplace,
                "chat_id": chat_id,
                "text": draft_reply,
            }
            reason = str(ar_res.get("ai_reason") or "").strip()
            reason_html = f" <i>({html.escape(reason)})</i>" if reason else ""
            if ar_res.get("seller_note"):
                reason_html += "\n" + html.escape(ar_res["seller_note"])
            presence_hint = ""
            if stall_scheduled:
                if ar_res.get("seller_present"):
                    delay_m = int(ar_res.get("stall_delay_min") or 3)
                    presence_hint = f"\n<i>⏳ Если не ответите за {delay_m} мин, бот сам потянет время с покупателем.</i>"
                else:
                    presence_hint = "\n<i>⏳ Вы не в сети — бот скоро отправит мягкую отбивку, чтобы удержать покупателя.</i>"
            note = (
                f"\n\n🤖 <b>Черновик ИИ</b>{reason_html}:\n"
                f"<blockquote>{html.escape(draft_reply)}</blockquote>{presence_hint}"
            )
            btn_row.append(
                InlineKeyboardButton(
                    text="✅ Отправить ИИ-ответ",
                    callback_data=f"sendaidraft:{draft_id}",
                )
            )
        elif stall_scheduled:
            note = "\n<i>⏳ Бот поставил таймер удержания (если не ответите — сам потянет время).</i>"
        elif ar_res.get("skipped_reason") == "seller_active":
            note = "\n<i>(бот промолчал: вы недавно отвечали в этом чате)</i>"
        else:
            note = ""

        if stall_scheduled:
            btn_row.append(
                InlineKeyboardButton(
                    text="🙋 Я тут",
                    callback_data=f"ackhere:{marketplace}:{chat_id}",
                )
            )
        elif ar_res.get("presence_reason") == "idle":
            if not note:
                note = "\n<i>💤 Бот считает, что вы отошли (давно не было активности).</i>"
            btn_row.append(
                InlineKeyboardButton(
                    text="🙋 Я тут",
                    callback_data="presence:here",
                )
            )
        return note, btn_row

    supplier_watch = rust_trial.SupplierWatch(
        db, funpay_bridge, lambda text: bot.send_message(admin_id, text)
    )

    async def on_buyer_message(payload: dict[str, Any]) -> None:
        marketplace = str(payload.get("marketplace") or "funpay")
        if supplier_watch.incoming(marketplace, payload.get("chat_id")):
            return
        market_name = _market_label(marketplace, funpay_bridges)
        bridge = _bridge_for(marketplace, funpay_bridge, playerok_bridge, funpay_bridges)
        chat_id = str(payload["chat_id"])
        msg_text = str(payload.get("text") or "").strip()
        if not msg_text:
            return

        pending = await asyncio.to_thread(db.find_active_pending_by_chat, chat_id, marketplace)
        if pending is None:
            buyer_name = payload.get("author") or payload.get("chat_name")
            if buyer_name:
                pending = await asyncio.to_thread(
                    db.find_active_pending_by_buyer, str(buyer_name), marketplace, unbound_only=True
                )
                if pending is not None:
                    pending = await asyncio.to_thread(
                        db.bind_pending_chat, pending["id"], marketplace, chat_id
                    )

        if pending is None:
            auto_replied = False
            rate_key = f"{marketplace}:{chat_id}"
            buyer_name = payload.get("author") or payload.get("chat_name")
            now_mono = time.monotonic()
            issue_res = await handle_afk_issue_message(
                db=db,
                config=config,
                bridge=bridge,
                marketplace=marketplace,
                chat_id=chat_id,
                buyer_name=str(buyer_name) if buyer_name else None,
                msg_text=msg_text,
                issue_reply_ts=issue_reply_ts,
                now_mono=now_mono,
            )
            issue_replied = bool(issue_res.get("replied"))
            issue_is_help = bool(issue_res.get("is_help"))
            issue_delivery = issue_res.get("delivery")
            auto_hide_note = ""
            hide_alias_btn = ""
            if issue_replied and issue_delivery and not issue_is_help:
                d_alias = str(issue_delivery.get("product_alias") or "")
                d_ref = str(issue_delivery.get("external_ref") or issue_delivery.get("id") or chat_id)
                if d_alias:
                    refs = issue_alias_refs.setdefault(d_alias, set())
                    refs.add(d_ref)
                    thr = int(config.afk_auto_hide_issue_threshold or 0)
                    if (
                        marketplace.startswith("funpay")
                        and thr > 0
                        and len(refs) >= thr
                        and d_alias not in hidden_issue_aliases
                    ):
                        hidden_issue_aliases.add(d_alias)
                        hide_res = await auto_hide_afk_lot(
                            alias=d_alias,
                            afk_service=afk_service,
                            funpay_bridge=bridge,
                            marketplace="funpay",
                        )
                        auto_hide_note = "\n" + format_auto_hide_status(
                            hide_res, f"жалобы на вход ({len(refs)})"
                        )
                    elif marketplace.startswith("funpay") and d_alias not in hidden_issue_aliases:
                        hide_alias_btn = d_alias

            ar_res: dict[str, Any] = {"replied": False}
            if not issue_replied and bridge is not None:
                ar_cfg = await asyncio.to_thread(sync_auto_reply_config, db, config)
                ar_res = await maybe_handle_pre_order_reply(
                    db=db,
                    config=config,
                    bridge=bridge,
                    marketplace=marketplace,
                    chat_id=chat_id,
                    msg_text=msg_text,
                    is_auto_reply_badge=bool(payload.get("is_auto_reply")),
                    allow_order_chat=bool(ar_cfg.get("order_ai_enabled", True)),
                )
                if ar_res.get("skipped_reason") == "ai_failed":
                    await error_alerts.report(
                        "ai:gemini",
                        "Сбой ИИ-автоответчика (Gemini)",
                        str(ar_res.get("ai_error") or "AI call failed"),
                        hint="Проверь AI_API_KEYS и лимиты в Google AI Studio.",
                        cooldown_s=1800.0,
                    )
            auto_replied = bool(ar_res.get("replied"))
            if auto_replied or issue_replied:
                stall_manager.cancel(rate_key)

            if config.forward_all_chats:
                sender = html.escape(
                    str(payload.get("author") or payload.get("chat_name") or chat_id)
                )
                if issue_replied and issue_is_help:
                    note = "\n<i>(бот автоответил подсказкой по auth-token / привязке)</i>"
                    btn_row: list[InlineKeyboardButton] = []
                elif issue_replied:
                    note = "\n<i>(бот автоответил с запросом видео от 10 сек)</i>" + auto_hide_note
                    btn_row = []
                else:
                    note, btn_row = await _build_ai_note_and_buttons(
                        ar_res=ar_res,
                        marketplace=marketplace,
                        market_name=market_name,
                        chat_id=chat_id,
                        sender_label=sender,
                        msg_text=msg_text,
                        bridge=bridge,
                        order_chat=bool(ar_res.get("order_chat")),
                    )
                btn_row.append(
                    InlineKeyboardButton(
                        text="💬 Ответить",
                        callback_data=f"replychat:{marketplace}:{chat_id}",
                    )
                )
                if hide_alias_btn:
                    btn_row.append(
                        InlineKeyboardButton(
                            text="🛑 Скрыть лот",
                            callback_data=f"afkhidelot:{hide_alias_btn}",
                        )
                    )
                kb = InlineKeyboardMarkup(inline_keyboard=[btn_row])
                await _broadcast_admins(
                    bot,
                    admin_ids,
                    (
                        f"💬 <b>Сообщение на {market_name} от {sender}:</b>\n"
                        f"<blockquote>{html.escape(msg_text)}</blockquote>{note}"
                    ),
                    reply_markup=kb,
                )
            return

        is_g3m = str(pending.get("product_alias") or "") == "gemini_3m"
        prev_reqs = dict(pending.get("requirements") or {})
        had_full_reqs = (
            is_g3m_credentials_complete(prev_reqs)
            if is_g3m
            else bool(pending.get("item_id")) and all(
                bool(str(prev_reqs.get(f, "")).strip())
                for f in (pending.get("required_fields") or [])
            )
        )

        updated, matched = await asyncio.to_thread(
            service.apply_buyer_text,
            pending["id"],
            msg_text,
        )
        if not matched:
            if is_g3m and (updated.get("requirements") or {}) != prev_reqs:
                if config.auto_ask_buyer and bridge is not None:
                    await bridge.send_chat_message(
                        chat_id,
                        format_g3m_missing_message(updated.get("requirements") or {}),
                    )
                text, kb = render_order_card(
                    updated,
                    dry_run=config.dry_run,
                    products=products,
                    s2t_auto_buy=config.s2t_auto_buy,
                )
                tg_msg_id = updated.get("tg_message_id")
                if tg_msg_id:
                    try:
                        await bot.edit_message_text(
                            chat_id=admin_id,
                            message_id=int(tg_msg_id),
                            text=text,
                            reply_markup=kb,
                        )
                    except TelegramBadRequest:
                        pass
                return

            prod = find_product_by_alias(updated.get("product_alias") or "", products)
            reqs = updated.get("requirements") or {}
            req_fields = updated.get("required_fields") or []
            sent_hint = False
            if config.auto_ask_buyer and req_fields == ["player_id", "zone_id"] and bridge is not None:
                if (
                    reqs.get("zone_id")
                    and not reqs.get("player_id")
                    and updated["id"] not in missing_pid_hinted
                ):
                    missing_pid_hinted.add(updated["id"])
                    await bridge.send_chat_message(
                        chat_id,
                        format_missing_player_id_message(str(reqs["zone_id"]), prod),
                    )
                    sent_hint = True
                elif (
                    (reqs.get("player_id") or has_partial_player_id_only(msg_text, req_fields))
                    and not reqs.get("zone_id")
                    and updated["id"] not in missing_zone_hinted
                ):
                    missing_zone_hinted.add(updated["id"])
                    await bridge.send_chat_message(
                        chat_id,
                        format_missing_zone_message(prod),
                    )
                    sent_hint = True

            order_ar_res: dict[str, Any] = {"replied": False}
            if not sent_hint and bridge is not None and not _is_ai_blocked(msg_text):
                ar_cfg = await asyncio.to_thread(sync_auto_reply_config, db, config)
                if ar_cfg.get("enabled") and ar_cfg.get("order_ai_enabled", True):
                    order_ar_res = await maybe_handle_pre_order_reply(
                        db=db,
                        config=config,
                        bridge=bridge,
                        marketplace=marketplace,
                        chat_id=chat_id,
                        msg_text=msg_text,
                        is_auto_reply_badge=bool(payload.get("is_auto_reply")),
                        allow_order_chat=True,
                    )
                    if order_ar_res.get("skipped_reason") == "ai_failed":
                        await error_alerts.report(
                            "ai:gemini",
                            "Сбой ИИ-автоответчика (Gemini)",
                            str(order_ar_res.get("ai_error") or "AI call failed"),
                            hint="Проверь AI_API_KEYS и лимиты в Google AI Studio.",
                            cooldown_s=1800.0,
                        )
                    if order_ar_res.get("replied"):
                        stall_manager.cancel(f"{marketplace}:{chat_id}")

            if config.forward_all_chats:
                sender = html.escape(
                    str(payload.get("author") or updated.get("buyer_username") or chat_id)
                )
                ref = html.escape(str(updated.get("external_ref") or f"#{updated['id']}"))
                note, btn_row = await _build_ai_note_and_buttons(
                    ar_res=order_ar_res,
                    marketplace=marketplace,
                    market_name=market_name,
                    chat_id=chat_id,
                    sender_label=sender,
                    msg_text=msg_text,
                    bridge=bridge,
                    order_chat=True,
                )
                btn_row.append(
                    InlineKeyboardButton(
                        text="💬 Ответить покупателю",
                        callback_data=f"replychat:{marketplace}:{chat_id}",
                    )
                )
                kb = InlineKeyboardMarkup(inline_keyboard=[btn_row])
                await _broadcast_admins(
                    bot,
                    admin_ids,
                    (
                        f"💬 <b>Сообщение по заказу {ref} ({market_name}) от {sender}:</b>\n"
                        f"<blockquote>{html.escape(msg_text)}</blockquote>{note}"
                    ),
                    reply_markup=kb,
                )
            return

        if is_g3m:
            if updated["state"] == "awaiting_confirm":
                if config.auto_ask_buyer and bridge is not None:
                    await bridge.send_chat_message(
                        chat_id,
                        format_g3m_confirm_message(updated.get("requirements") or {}),
                    )
                text, kb = render_order_card(
                    updated,
                    dry_run=config.dry_run,
                    products=products,
                    s2t_auto_buy=config.s2t_auto_buy,
                )
                full_text = f"👀 <b>Покупатель прислал данные Google ({market_name}) — ждём подтверждения:</b>\n\n{text}"
                tg_msg_id = updated.get("tg_message_id")
                if tg_msg_id:
                    try:
                        await bot.edit_message_text(
                            chat_id=admin_id,
                            message_id=int(tg_msg_id),
                            text=full_text,
                            reply_markup=kb,
                        )
                        if len(admin_ids) > 1:
                            await _broadcast_admins(bot, admin_ids[1:], full_text, reply_markup=kb)
                        return
                    except TelegramBadRequest:
                        pass
                sent = await _broadcast_admins(bot, admin_ids, full_text, reply_markup=kb)
                if sent is not None:
                    await asyncio.to_thread(db.update_pending, updated["id"], tg_message_id=sent.message_id)
                return

            if updated["state"] == "ready":
                has_cdk = bool(await asyncio.to_thread(service.get_g3m_cdk, updated))
                if has_cdk and not config.dry_run:
                    await execute_g3m_and_notify(
                        bot=bot,
                        admin_ids=admin_ids,
                        config=config,
                        service=service,
                        funpay_bridge=funpay_bridge,
                        playerok_bridge=playerok_bridge,
                        funpay_bridges=funpay_bridges,
                        active_exec_ids=in_flight_exec_ids,
                        recovery_event=recovery_event,
                        pid=int(updated["id"]),
                    )
                    return

                if config.auto_ask_buyer and bridge is not None:
                    await bridge.send_chat_message(
                        chat_id,
                        "✅ Данные подтверждены! Заказ поставлен в очередь на активацию — скоро начнём.",
                    )
                text, kb = render_order_card(
                    updated,
                    dry_run=config.dry_run,
                    products=products,
                    s2t_auto_buy=config.s2t_auto_buy,
                )
                prefix = (
                    f"🧪 <b>Покупатель подтвердил данные ({market_name}), режим DRY_RUN:</b>"
                    if config.dry_run
                    else f"🟢 <b>Покупатель ПОДТВЕРДИЛ данные ({market_name})! Вставьте CDK для запуска:</b>"
                )
                full_text = f"{prefix}\n\n{text}"
                tg_msg_id = updated.get("tg_message_id")
                if tg_msg_id:
                    try:
                        await bot.edit_message_text(
                            chat_id=admin_id,
                            message_id=int(tg_msg_id),
                            text=full_text,
                            reply_markup=kb,
                        )
                        if len(admin_ids) > 1:
                            await _broadcast_admins(bot, admin_ids[1:], full_text, reply_markup=kb)
                        return
                    except TelegramBadRequest:
                        pass
                sent = await _broadcast_admins(bot, admin_ids, full_text, reply_markup=kb)
                if sent is not None:
                    await asyncio.to_thread(db.update_pending, updated["id"], tg_message_id=sent.message_id)
                return

        if config.auto_ask_buyer and bridge is not None:
            if updated["state"] == "error" and is_invalid_player_error(updated.get("last_error")):
                await bridge.send_chat_message(
                    chat_id,
                    format_invalid_player_message(updated["requirements"]),
                )
            else:
                await bridge.send_chat_message(
                    chat_id,
                    format_received_id_message(
                        updated["requirements"], updated.get("player_name")
                    ),
                )

        text, kb = render_order_card(
            updated,
            dry_run=config.dry_run,
            products=products,
            s2t_auto_buy=config.s2t_auto_buy,
        )
        prefix = (
            f"⚠️ <b>Покупатель ИЗМЕНИЛ ID в чате {market_name}! Проверьте новый ник:</b>"
            if had_full_reqs
            else (
                f"📩 <b>Покупатель прислал ID в чат {market_name} — можно отправлять вручную!</b>"
                if not config.s2t_auto_buy
                else f"📩 <b>Покупатель прислал ID в чат {market_name}!</b>"
            )
        )
        full_text = f"{prefix}\n\n{text}"
        tg_msg_id = updated.get("tg_message_id")
        if tg_msg_id and not had_full_reqs:
            try:
                await bot.edit_message_text(
                    chat_id=admin_id,
                    message_id=int(tg_msg_id),
                    text=full_text,
                    reply_markup=kb,
                )
                if len(admin_ids) > 1:
                    await _broadcast_admins(bot, admin_ids[1:], full_text, reply_markup=kb)
                return
            except TelegramBadRequest:
                pass
        sent = await _broadcast_admins(bot, admin_ids, full_text, reply_markup=kb)
        if sent is not None:
            await asyncio.to_thread(db.update_pending, updated["id"], tg_message_id=sent.message_id)

    async def on_order_status_changed(payload: dict[str, Any]) -> None:
        if payload.get("status") != "refunded":
            return
        market_name = _market_label(payload.get("marketplace"), funpay_bridges)
        ext_ref = str(payload.get("external_ref") or "")
        refunded_order = None
        if ext_ref:
            await asyncio.to_thread(db.mark_confirm_reminder_status, ext_ref, "stopped")
            refunded_order = await asyncio.to_thread(db.mark_order_refunded_by_ref, ext_ref)
        afk_rec = await asyncio.to_thread(db.get_afk_delivery_by_ref, ext_ref)
        if afk_rec is not None and afk_rec.get("status") != "refunded":
            await asyncio.to_thread(db.update_afk_delivery, afk_rec["id"], status="refunded")
            await _broadcast_admins(
                bot,
                admin_ids,
                f"🔴 <b>По АФК-заказу {html.escape(ext_ref)} оформлен возврат на {market_name}.</b> Сумма исключена из статистики.",
            )
            return
        pending = await asyncio.to_thread(db.get_pending_by_ref, ext_ref)
        restored = await asyncio.to_thread(
            db.close_manual_budget, ext_ref,
            restore=pending is None or pending["state"] not in ("completed", "cancelled"),
        )
        if pending is None:
            if refunded_order is not None:
                await _broadcast_admins(
                    bot,
                    admin_ids,
                    f"🔴 <b>По заказу {html.escape(ext_ref)} оформлен возврат на {market_name}.</b> Заказ помечен refunded и исключён из прибыли.",
                )
            return
        was_completed = pending["state"] == "completed"
        if pending["state"] == "cancelled" or (was_completed and refunded_order is None):
            if refunded_order is not None:
                await _broadcast_admins(
                    bot,
                    admin_ids,
                    f"🔴 <b>По заказу {html.escape(ext_ref)} оформлен возврат на {market_name}.</b> Заказ помечен refunded и исключён из прибыли.",
                )
            return
        restored_line = ""
        if restored is not None:
            restore_cost, new_b = restored
            restored_line = f"\n💵 Бюджет восстановлен (+${restore_cost:.2f}) → <b>${new_b:.2f}</b>."
        updated = await asyncio.to_thread(
            db.update_pending,
            pending["id"],
            state="cancelled",
            last_error=f"Возврат на {market_name}",
        )
        if updated and updated.get("tg_message_id"):
            text, kb = render_order_card(
                updated,
                dry_run=config.dry_run,
                products=products,
                s2t_auto_buy=config.s2t_auto_buy,
            )
            try:
                await bot.edit_message_text(
                    chat_id=admin_id,
                    message_id=int(updated["tg_message_id"]),
                    text=text,
                    reply_markup=kb,
                )
            except TelegramBadRequest:
                pass
        suffix = " Запись в бухгалтерии переведена в refunded." if refunded_order is not None else ""
        await _broadcast_admins(
            bot,
            admin_ids,
            f"🔴 <b>По заказу {html.escape(ext_ref)} оформлен возврат на {market_name}.</b> Карточка автоматически отменена.{suffix}{restored_line}",
        )

    async def on_seller_message(payload: dict[str, Any]) -> None:
        marketplace = str(payload.get("marketplace") or "funpay")
        chat_id = str(payload.get("chat_id") or "").strip()
        if chat_id:
            stall_manager.cancel(f"{marketplace}:{chat_id}")
            await asyncio.to_thread(db.record_chat_seller_reply, f"{marketplace}:{chat_id}")
        changed = await asyncio.to_thread(evaluate_auto_eco_sleep, db, config, funpay_bridges)
        if changed == "off":
            logger.info("Авто-выход из щадящего режима по активности продавца (%s:%s).", marketplace, chat_id)

    async def on_purchase_chat(payload: dict[str, Any]) -> None:
        marketplace = str(payload.get("marketplace") or "funpay")
        chat_id = str(payload.get("chat_id") or "").strip()
        if chat_id:
            await asyncio.to_thread(db.record_chat_purchase, f"{marketplace}:{chat_id}")

    def _is_auth_connection_error(raw_err: str) -> bool:
        low = str(raw_err or "").lower()
        return any(
            tok in low
            for tok in ("401", "403", "unauthorized", "golden_key", "token", "blocked", "заблок")
        )

    fp_last_err_ts: dict[str, float] = {}
    fp_err_streak: dict[str, int] = {}

    async def _make_fp_status_cb(fp_label: str) -> Callable[[str], Awaitable[None]]:
        async def _cb(status: str) -> None:
            if status.startswith("connected:"):
                fp_last_err_ts.pop(fp_label, None)
                fp_err_streak.pop(fp_label, None)
                return
            if status.startswith("error:"):
                raw_err = status.split(":", 1)[1]
                is_auth = _is_auth_connection_error(raw_err)
                streak = fp_err_streak.get(fp_label, 0) + 1
                fp_err_streak[fp_label] = streak
                # Ignore single transient SSL/network blips that self-heal within seconds.
                if not is_auth and streak < 2:
                    return
                now = time.monotonic()
                if fp_label in fp_last_err_ts and now - fp_last_err_ts[fp_label] < 600.0:
                    return
                fp_last_err_ts[fp_label] = now
                err_msg = html.escape(raw_err)
                hint = (
                    "\n💡 Похоже, сессия истекла. Обновите ключ: <code>/set_funpay_key &lt;новый_ключ&gt;</code>"
                    if is_auth
                    else ""
                )
                await _broadcast_admins(
                    bot,
                    admin_ids,
                    f"⚠️ <b>Проблема с подключением FunPay ({html.escape(fp_label)}):</b> <code>{err_msg}</code>{hint}",
                )
        return _cb

    plk_last_err_ts = 0.0
    plk_err_streak = 0

    async def on_plk_status(status: str) -> None:
        nonlocal plk_last_err_ts, plk_err_streak
        if status.startswith("connected:"):
            plk_last_err_ts = 0.0
            plk_err_streak = 0
            return
        if status.startswith("error:"):
            raw_err = status.split(":", 1)[1]
            is_auth = _is_auth_connection_error(raw_err)
            plk_err_streak += 1
            if not is_auth and plk_err_streak < 2:
                return
            now = time.monotonic()
            if plk_last_err_ts > 0.0 and (now - plk_last_err_ts) < 600.0:
                return
            plk_last_err_ts = now
            err_msg = html.escape(raw_err)
            hint = (
                "\n💡 Похоже, сессия истекла. Обновите токен: <code>/set_playerok_token &lt;новый_токен&gt;</code>"
                if is_auth
                else ""
            )
            await _broadcast_admins(
                bot,
                admin_ids,
                f"⚠️ <b>Проблема с подключением Playerok:</b> <code>{err_msg}</code>{hint}",
            )

    startup_sleep_lvl = await asyncio.to_thread(get_sleep_level, db)
    if startup_sleep_lvl != "off":
        _apply_sleep_level_to_bridges(funpay_bridges, startup_sleep_lvl)
    await asyncio.to_thread(evaluate_auto_eco_sleep, db, config, funpay_bridges)

    fp_tasks: list[asyncio.Task[None]] = []
    missed = missed_orders.Recovery(
        db, afk_service, handle_new_order, lambda text: _broadcast_admins(bot, admin_ids, text),
        supplier=funpay_bridge, player=playerok_bridge,
    )
    on_new_order = missed.live
    for m_key, fp_b in funpay_bridges.items():
        if fp_b.is_configured:
            fp_cb = await _make_fp_status_cb(m_key)
            fp_tasks.append(
                asyncio.create_task(
                    fp_b.run(
                        on_new_order,
                        on_buyer_message,
                        fp_cb,
                        on_order_status_changed,
                        on_seller_message,
                        on_purchase_chat,
                    )
                )
            )
    plk_task: asyncio.Task[None] | None = None
    if playerok_bridge.is_configured:
        plk_task = asyncio.create_task(
            playerok_bridge.run(
                on_new_order,
                on_buyer_message,
                on_plk_status,
                on_order_status_changed,
                on_seller_message,
                on_purchase_chat,
            )
        )
    recovery_task = asyncio.create_task(
        run_processing_recovery_loop(
            bot=bot,
            admin_id=admin_id,
            config=config,
            service=service,
            funpay_bridge=funpay_bridge,
            in_flight_exec_ids=in_flight_exec_ids,
            recovery_event=recovery_event,
            playerok_bridge=playerok_bridge,
            funpay_bridges=funpay_bridges,
            error_alerts=error_alerts,
        )
    )

    async def _is_bot_sleeping() -> bool:
        return is_background_sleep_level(await asyncio.to_thread(get_sleep_level, db))

    async def _run_auto_eco_sleep_loop() -> None:
        while True:
            try:
                await asyncio.sleep(60.0)
                changed = await asyncio.to_thread(evaluate_auto_eco_sleep, db, config, funpay_bridges)
                if changed == "eco":
                    logger.info("Авто-включён щадящий спящий режим (ночное окно / простой продавца).")
                elif changed == "off":
                    logger.info("Авто-выход из щадящего режима (утро / активность продавца).")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Ошибка планировщика щадящего режима: %s", exc)
                await error_alerts.report(
                    "sleep:auto_eco",
                    "Сбой планировщика щадящего режима",
                    f"{type(exc).__name__}: {exc}",
                    cooldown_s=1800.0,
                )

    auto_eco_task = asyncio.create_task(_run_auto_eco_sleep_loop())

    async def _run_presence_ping_loop() -> None:
        while True:
            try:
                await asyncio.sleep(60.0)
                sleep_lvl = await asyncio.to_thread(get_sleep_level, db)
                ping = await asyncio.to_thread(
                    evaluate_presence_ping,
                    db,
                    config,
                    sleep_level=sleep_lvl,
                )
                if ping.get("should_ping"):
                    await asyncio.to_thread(
                        mark_presence_ping_sent,
                        db,
                        last_ts=float(ping["last_presence_ts"]),
                    )
                    age_m = int(round(float(ping.get("idle_age_min") or 0)))
                    limit_m = int(ping.get("idle_limit_min") or 30)
                    pending_stalls = stall_manager.pending_count()
                    extra = (
                        f"\n⏳ Чатов в ожидании авто-отбивки: <b>{pending_stalls}</b>"
                        if pending_stalls > 0
                        else ""
                    )
                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(text="🙋 Да, я тут", callback_data="presence:here"),
                                InlineKeyboardButton(text="🌙 Отошёл", callback_data="presence:away"),
                            ],
                            [
                                InlineKeyboardButton(text="🔕 Не спрашивать", callback_data="presence:mute"),
                            ],
                        ]
                    )
                    await _broadcast_admins(
                        bot,
                        admin_ids,
                        (
                            f"👀 <b>Ты ещё тут?</b>\n"
                            f"Активности не было уже <b>{age_m} мин</b> (порог {limit_m} мин).\n"
                            f"Если не подтвердить, бот считает, что ты отошёл, и быстрее включает мягкое удержание покупателей.{extra}"
                        ),
                        reply_markup=kb,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Ошибка проверки присутствия: %s", exc)
                await error_alerts.report(
                    "presence:ping",
                    "Сбой проверки присутствия «Ты ещё тут?»",
                    f"{type(exc).__name__}: {exc}",
                    cooldown_s=1800.0,
                )

    presence_task = asyncio.create_task(_run_presence_ping_loop())

    async def _on_dumping_report(report: dict[str, Any]) -> None:
        if report.get("changed"):
            await _broadcast_admins(bot, admin_ids, _format_dumping_report(dict(report, results=report["changed"], errors=[])))
        errs = report.get("errors") or []
        if errs:
            await error_alerts.report(
                "dumping:cycle",
                "Ошибки автодемпинга",
                "; ".join(str(e) for e in errs[:5]),
                cooldown_s=1800.0,
            )
        else:
            await error_alerts.resolve("dumping:cycle")

    async def _on_dumping_error(err_msg: str) -> None:
        await error_alerts.report(
            "dumping:loop",
            "Сбой цикла автодемпинга",
            err_msg,
            cooldown_s=1800.0,
        )

    fp_primary = funpay_bridges.get("funpay", funpay_bridge)
    dumping_task = asyncio.create_task(
        run_auto_dumping_loop(
            db=db,
            config=config,
            funpay_bridge=fp_primary,
            playerok_bridge=playerok_bridge,
            is_sleeping_fn=_is_bot_sleeping,
            on_report=_on_dumping_report,
            on_error=_on_dumping_error,
        )
    )

    async def _on_reminder_sent(report: dict[str, Any]) -> None:
        if report.get("sent"):
            await _broadcast_admins(bot, admin_ids, _format_reminder_report(report))

    async def _on_reminder_error(err_msg: str) -> None:
        await error_alerts.report(
            "reminder:loop",
            "Сбой цикла напоминаний покупателям",
            err_msg,
            cooldown_s=1800.0,
        )

    reminder_task = asyncio.create_task(
        run_confirm_reminder_loop(
            db=db,
            config=config,
            funpay_bridge=fp_primary,
            playerok_bridge=playerok_bridge,
            funpay_bridges=funpay_bridges,
            is_sleeping_fn=_is_bot_sleeping,
            on_sent=_on_reminder_sent,
            on_error=_on_reminder_error,
        )
    )

    raise_tasks: list[asyncio.Task[None]] = []
    if config.funpay_auto_raise:
        for m_key, fp_b in funpay_bridges.items():
            if fp_b.is_configured:
                async def _on_raise_err(err_msg: str, mk: str = m_key) -> None:
                    await error_alerts.report(
                        f"raise:{mk}",
                        f"Сбой автоподнятия лотов FunPay ({mk})",
                        err_msg,
                        cooldown_s=1800.0,
                    )

                raise_tasks.append(
                    asyncio.create_task(
                        run_funpay_auto_raise_loop(
                            fp_b,
                            interval_min=config.funpay_auto_raise_interval_min,
                            on_error=_on_raise_err,
                        )
                    )
                )

    recovery_tasks = [
        asyncio.create_task(missed.watch(market, bridge))
        for market, bridge in {**funpay_bridges, "playerok": playerok_bridge}.items()
    ]
    recovery_tasks.append(asyncio.create_task(supplier_watch.run()))
    recovery_tasks.append(asyncio.create_task(rust_claim_only.run(
        db, lambda text: bot.send_message(admin_id, text))))
    sync_task = asyncio.create_task(order_sync.sync_loop(
        db, {**funpay_bridges, "playerok": playerok_bridge},
        lambda text: _broadcast_admins(bot, admin_ids, text),
    ))
    await twitch_farm.restore_if_enabled()

    try:
        while True:
            try:
                me = await bot.me()
                logger.info("Telegram бот подключён: @%s (id=%s)", me.username, me.id)
                break
            except TelegramRetryAfter as exc:
                wait_s = max(1, int(exc.retry_after) + 1)
                logger.warning("Telegram flood control на getMe, жду %s сек...", wait_s)
                await asyncio.sleep(wait_s)
            except (TelegramNetworkError, aiohttp.ClientError, TimeoutError, OSError) as exc:
                logger.warning("Сетевая ошибка Telegram getMe (%s), повтор через 5 сек...", exc)
                await asyncio.sleep(5.0)

        try:
            await bot.set_my_commands(
                [
                    BotCommand(command="start", description="🏠 Главное меню"),
                    BotCommand(command="status", description="📊 Статус площадок и систем"),
                    BotCommand(command="pending", description="📋 Активные заказы"),
                    BotCommand(command="new", description="➕ Создать ручной заказ"),
                    BotCommand(command="queue", description="⏳ Очередь Gemini 3M"),
                    BotCommand(command="stats", description="💰 Статистика и PnL"),
                    BotCommand(command="analytics", description="📈 Аналитика магазина"),
                    BotCommand(command="prices", description="🏷 Прайс и маржа S2T"),
                    BotCommand(command="budget", description="💳 Ручной бюджет и баланс"),
                    BotCommand(command="afk", description="📦 АФК-товары и сток"),
                    BotCommand(command="twitch", description="🎮 Ферма Twitch Drops"),
                    BotCommand(command="autoreply", description="🤖 Автоответчик и ИИ"),
                    BotCommand(command="here", description="🙋 Отметиться «Я тут»"),
                    BotCommand(command="dumping", description="📉 Автодемпинг цен"),
                    BotCommand(command="remind", description="🔔 Напоминания покупателям"),
                    BotCommand(command="sleep", description="🌙 Спящий режим"),
                    BotCommand(command="raise", description="🚀 Поднять лоты FunPay"),
                    BotCommand(command="mode", description="🧪 Режим DRY_RUN / LIVE"),
                    BotCommand(command="alerts", description="🚨 Ошибки и уведомления"),
                ]
            )
        except Exception as exc:
            logger.warning("Не удалось обновить список команд Telegram (не критично): %s", exc)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        sync_task.cancel()
        for task in recovery_tasks:
            task.cancel()
        await asyncio.gather(sync_task, *recovery_tasks, return_exceptions=True)
        stall_manager.cancel_all()
        await twitch_farm.stop(persist=False)
        recovery_task.cancel()
        try:
            await recovery_task
        except asyncio.CancelledError:
            pass
        for rt in raise_tasks:
            rt.cancel()
            try:
                await rt
            except asyncio.CancelledError:
                pass
        dumping_task.cancel()
        try:
            await dumping_task
        except asyncio.CancelledError:
            pass
        auto_eco_task.cancel()
        try:
            await auto_eco_task
        except asyncio.CancelledError:
            pass
        presence_task.cancel()
        try:
            await presence_task
        except asyncio.CancelledError:
            pass
        reminder_task.cancel()
        try:
            await reminder_task
        except asyncio.CancelledError:
            pass
        for ft in fp_tasks:
            ft.cancel()
            try:
                await ft
            except asyncio.CancelledError:
                pass
        if plk_task is not None:
            plk_task.cancel()
            try:
                await plk_task
            except asyncio.CancelledError:
                pass
        for mkt_id, fp_b in funpay_bridges.items():
            try:
                await fp_b.close()
            except Exception as exc:
                logger.warning("Ошибка закрытия FunPay [%s]: %s", mkt_id, exc)
        try:
            await playerok_bridge.close()
        except Exception as exc:
            logger.warning("Ошибка закрытия Playerok: %s", exc)
        try:
            await bot.session.close()
        except Exception as exc:
            logger.warning("Ошибка закрытия сессии Telegram-бота: %s", exc)


class RedactingFormatter(logging.Formatter):
    """Mask secrets after interpolating log arguments and exception tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_sensitive(super().format(record))


def setup_logging(log_path: Path | None = None) -> Path:
    """Configure console and rotating UTF-8 file logging into bot.log."""
    target = (
        Path(log_path)
        if log_path is not None
        else (Path(__file__).resolve().parent / "bot.log")
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception as exc:
                logger.debug("Stream reconfiguration failed (%s)", type(exc).__name__)
    handlers: list[logging.Handler] = [
        logging.StreamHandler(),
        RotatingFileHandler(
            target,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        ),
    ]
    formatter = RedactingFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    for handler in handlers:
        handler.setFormatter(formatter)
    logging.basicConfig(
        level=logging.INFO,
        handlers=handlers,
        force=True,
    )
    return target


def acquire_single_instance_lock(lock_path: Path | None = None) -> Any | None:
    """Acquire an exclusive non-blocking process lock so duplicate bot instances exit cleanly."""
    target = (
        Path(lock_path)
        if lock_path is not None
        else (Path(__file__).resolve().parent / "bot.lock")
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    fh = open(target, "a+", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            if target.stat().st_size == 0:
                fh.write(" ")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            fh.close()
        except Exception as exc:
            logger.debug("Closing failed lock handle failed (%s)", type(exc).__name__)
        return None
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
    except OSError:
        pass
    return fh


def release_single_instance_lock(handle: Any | None) -> None:
    if handle is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        handle.close()
    except Exception as exc:
        logger.debug("Closing bot lock failed (%s)", type(exc).__name__)


def main() -> None:
    setup_logging()
    lock_handle = acquire_single_instance_lock()
    if lock_handle is None:
        logger.warning("Бот уже запущен в другом процессе (bot.lock занят) — завершаю дубль.")
        return
    try:
        asyncio.run(run_bot_app())
    except KeyboardInterrupt:
        logger.info("Бот остановлен (KeyboardInterrupt).")
    except Exception:
        logger.exception("Критическая ошибка запуска/работы бота")
        raise SystemExit(1) from None
    finally:
        release_single_instance_lock(lock_handle)


if __name__ == "__main__":
    main()
