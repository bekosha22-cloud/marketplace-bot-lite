#!/usr/bin/env python3
"""Telegram handlers for orders, manual creation, G3M queue, and buyer chat replies."""
from __future__ import annotations

import asyncio
import html
import logging
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from auto_reply import StallManager, record_admin_presence
from config import Config, find_product_by_alias
from db import OrderDB
from funpay_listener import FunPayBridge
from gemini_3m_client import mask_cdk
from id_parser import (
    format_ask_message,
    format_completed_buyer_message,
    format_g3m_ask_message,
)
from order_service import OrderService
from playerok_listener import PlayerokBridge
from tg_views import (
    ChatReplyStates,
    G3mCdkStates,
    ManualOrderStates,
    OrderEditStates,
    _bridge_for,
    _market_label,
    join_lines_bounded,
)

logger = logging.getLogger(__name__)


def register_orders_handlers(
    router: Router,
    *,
    db: OrderDB,
    config: Config,
    products: list[dict[str, Any]],
    service: OrderService,
    funpay_bridge: FunPayBridge,
    fp_bridges: dict[str, FunPayBridge],
    funpay_bridges: dict[str, FunPayBridge] | None,
    playerok_bridge: PlayerokBridge | None,
    admin_ids: set[int],
    active_exec_ids: set[int],
    recovery_event: asyncio.Event | None,
    ai_drafts: dict[str, dict[str, str]],
    stall_manager: StallManager | None = None,
    on_sync_card: Callable[[dict[str, Any]], Awaitable[None]],
    on_execute_g3m: Callable[..., Awaitable[None]],
    on_handle_recovery: Callable[..., Awaitable[str]],
) -> None:
    @router.message(Command("check"))
    async def cmd_check(message: Message) -> None:
        try:
            info = await asyncio.to_thread(service.check_account)
            email = html.escape(str(info.get("email") or "—"))
            wallet = float(info.get("wallet") or 0.0)
            await message.answer(
                f"✅ <b>SHOP2TOPUP OK</b>\nEmail: <code>{email}</code>\nБаланс: <b>${wallet:.4f} USD</b>"
            )
        except Exception as exc:
            await message.answer(f"❌ <b>Ошибка SHOP2TOPUP:</b>\n<code>{html.escape(str(exc))}</code>")

    async def _process_g3m_cdk_input(message: Message, cdk_raw: str, target_pid: int | None = None) -> None:
        cdk = cdk_raw.strip()
        if not cdk:
            await message.answer("Отправьте непустой CDK-ключ или /cancel.")
            return
        try:
            bal = await asyncio.to_thread(service.check_g3m_balance, cdk)
        except Exception as exc:
            await message.answer(
                f"❌ <b>CDK не прошёл проверку:</b>\n<code>{html.escape(str(exc))}</code>"
            )
            return

        await asyncio.to_thread(db.set_setting, "g3m_cdk", cdk)
        rem = int(bal.get("remaining_uses") or 0)
        tot = int(bal.get("total_uses") or 0)
        used = int(bal.get("used_uses") or 0)
        q_info = bal.get("queue") or {}
        q_wait = q_info.get("queued", "?")
        q_proc = q_info.get("subscribing", "?")

        lines = [
            f"✅ <b>G3M CDK сохранён:</b> <code>{html.escape(mask_cdk(cdk))}</code>",
            f"Активаций осталось: <b>{rem} из {tot}</b> (использовано: {used})",
            f"Общая очередь API: <b>{q_wait}</b> в ожидании, <b>{q_proc}</b> в работе",
        ]

        if rem > 0 and not config.dry_run:
            fifo = await asyncio.to_thread(db.list_active_pending_fifo, 50)
            ready_g3m = [
                item for item in fifo
                if str(item.get("product_alias") or "") == "gemini_3m"
                and item.get("state") == "ready"
                and dict(item.get("requirements") or {}).get("g3m_confirmed") == "true"
            ]
            if target_pid is not None:
                ready_g3m.sort(key=lambda x: (0 if int(x["id"]) == target_pid else 1, int(x["id"])))
            launched = 0
            for item in ready_g3m:
                if launched >= rem:
                    break
                r = await on_execute_g3m(
                    bot=message.bot,
                    admin_ids=admin_ids,
                    config=config,
                    service=service,
                    funpay_bridge=funpay_bridge,
                    playerok_bridge=playerok_bridge,
                    funpay_bridges=fp_bridges,
                    active_exec_ids=active_exec_ids,
                    recovery_event=recovery_event,
                    pid=int(item["id"]),
                    cdk=cdk,
                    reply_target_chat_id=message.chat.id,
                )
                if r.get("ok"):
                    launched += 1
            if launched:
                lines.append(f"🚀 Запущено подтверждённых заказов из очереди: <b>{launched}</b>")
            elif target_pid is not None:
                t_item = await asyncio.to_thread(db.get_pending, target_pid)
                if t_item and t_item.get("state") == "awaiting_confirm":
                    lines.append("ℹ️ Заказ ждёт подтверждения точности данных от покупателя в чате — сразу после его «Да» запустится автоматически.")
                elif t_item and t_item.get("state") == "awaiting_id":
                    lines.append("ℹ️ Заказ ждёт данные Google-аккаунта от покупателя.")
        elif config.dry_run:
            lines.append("🧪 Режим DRY_RUN: автозапуск очереди отключён.")

        await message.answer(join_lines_bounded(lines, 3900))

    @router.callback_query(F.data.startswith("g3mcdk:"))
    async def cb_g3m_cdk(callback: CallbackQuery, state: FSMContext) -> None:
        try:
            pid = int(callback.data.split(":", 1)[1])
        except ValueError:
            pid = None
        await state.set_state(G3mCdkStates.waiting_cdk)
        await state.update_data(target_pid=pid)
        await callback.answer()
        await callback.message.answer(
            "🔑 Отправьте CDK-ключ Gemini 3 месяца ответным сообщением "
            "(я проверю баланс, удалю сообщение с ключом и сразу запущу подтверждённые заказы в очереди).\n"
            "Для отмены нажмите /cancel."
        )

    @router.message(G3mCdkStates.waiting_cdk)
    async def msg_g3m_cdk_input(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        target_pid = data.get("target_pid")
        cdk_raw = (message.text or "").strip()
        if not cdk_raw:
            await message.answer("Отправьте текстовый CDK-ключ или /cancel.")
            return
        try:
            await message.delete()
        except Exception as exc:
            logger.warning("Could not delete a sensitive Telegram message (%s)", type(exc).__name__)
            await message.answer("Не удалось удалить сообщение с кодом. Удалите его вручную.")
        await state.clear()
        await _process_g3m_cdk_input(
            message,
            cdk_raw,
            target_pid=int(target_pid) if target_pid is not None else None,
        )

    @router.message(Command("g3m"))
    async def cmd_g3m(message: Message, state: FSMContext) -> None:
        raw_text = message.text or ""
        parts = raw_text.split(maxsplit=1)
        cdk_arg = parts[1].strip() if len(parts) > 1 else ""
        if cdk_arg:
            try:
                await message.delete()
            except Exception as exc:
                logger.warning("Could not delete a sensitive Telegram message (%s)", type(exc).__name__)
                await message.answer("Не удалось удалить сообщение с кодом. Удалите его вручную.")
            await _process_g3m_cdk_input(message, cdk_arg)
            return

        cur_cdk = await asyncio.to_thread(service.get_g3m_cdk)
        if not cur_cdk:
            await state.set_state(G3mCdkStates.waiting_cdk)
            await state.update_data(target_pid=None)
            await message.answer(
                "🔑 <b>G3M CDK пока не задан.</b>\n"
                "Отправьте CDK-ключ ответным сообщением (сообщение удалю для безопасности) или /cancel."
            )
            return
        try:
            bal = await asyncio.to_thread(service.check_g3m_balance, cur_cdk)
            q_info = bal.get("queue") or {}
            await message.answer(
                f"🔑 <b>Активный G3M CDK:</b> <code>{html.escape(mask_cdk(cur_cdk))}</code>\n"
                f"Осталось активаций: <b>{bal.get('remaining_uses', 0)} из {bal.get('total_uses', 0)}</b>\n"
                f"Очередь API: <b>{q_info.get('queued', '?')}</b> в ожидании, <b>{q_info.get('subscribing', '?')}</b> в работе\n\n"
                "Чтобы заменить ключ: <code>/g3m &lt;новый_CDK&gt;</code>"
            )
        except Exception as exc:
            await message.answer(
                f"🔑 <b>CDK:</b> <code>{html.escape(mask_cdk(cur_cdk))}</code>\n"
                f"⚠️ Ошибка проверки баланса: <code>{html.escape(str(exc))}</code>\n"
                "Чтобы заменить: <code>/g3m &lt;новый_CDK&gt;</code>"
            )

    @router.message(Command("queue"))
    async def cmd_queue(message: Message) -> None:
        items = await asyncio.to_thread(db.list_active_pending_fifo, 50)
        cur_cdk = await asyncio.to_thread(service.get_g3m_cdk)
        lines = [
            "<b>📋 Очередь клиентов (по порядку поступления)</b>",
            f"G3M CDK: <code>{html.escape(mask_cdk(cur_cdk))}</code>",
            "",
        ]
        if not items:
            lines.append("Активных заказов в очереди нет.")
            await message.answer(join_lines_bounded(lines, 3900))
            return

        groups: dict[str, list[dict[str, Any]]] = {
            "ready": [],
            "processing": [],
            "awaiting_confirm": [],
            "awaiting_id": [],
            "awaiting_product": [],
            "error": [],
        }
        for it in items:
            st = str(it.get("state") or "awaiting_id")
            groups.setdefault(st, []).append(it)

        titles = [
            ("ready", "🟢 Готовы к запуску (в очереди)"),
            ("processing", "⚙️ В работе API"),
            ("awaiting_confirm", "👀 Ждут «Да» от покупателя"),
            ("awaiting_id", "⏳ Ждут данные от покупателя"),
            ("error", "⚠️ Ошибки / требуют внимания"),
            ("awaiting_product", "🆕 Не распознан товар"),
        ]
        for key, title in titles:
            bucket = groups.get(key) or []
            if not bucket:
                continue
            lines.append(f"<b>{title} ({len(bucket)}):</b>")
            for idx, it in enumerate(bucket, 1):
                ref = html.escape(str(it.get("external_ref") or f"#{it['id']}"))
                buyer = html.escape(str(it.get("buyer_username") or "—"))
                prod = html.escape(str(it.get("item_name") or it.get("lot_description") or ""))[:28]
                extra = ""
                if key == "processing":
                    reqs = dict(it.get("requirements") or {})
                    if reqs.get("g3m_queue_position") is not None:
                        extra = f" | API №{reqs['g3m_queue_position']}/{reqs.get('g3m_queue_total') or '?'}"
                    elif reqs.get("g3m_task_id"):
                        extra = f" | task #{reqs['g3m_task_id']}"
                lines.append(f"  {idx}. <code>{ref}</code> — <b>{buyer}</b> ({prod}){extra}")
            lines.append("")
        await message.answer(join_lines_bounded(lines, 3900))

    @router.message(Command("pending"))
    async def cmd_pending(message: Message) -> None:
        items, legacy = await asyncio.gather(
            asyncio.to_thread(db.list_active_pending, 10),
            asyncio.to_thread(db.list_legacy_s2t_errors),
        )
        if not items and not legacy:
            await message.answer("Активных незавершённых заказов нет.")
            return
        for item in items:
            await on_sync_card(
                message.bot,
                item,
                chat_id=message.chat.id,
            )
        if legacy:
            lines = ["<b>Старые ошибки SHOP2TOPUP для ручной сверки</b>"]
            buttons = []
            for row in legacy:
                ref = str(row["external_ref"] or row["order_id"])
                order_id = row["order_id"]
                lines.append(f"{html.escape(ref[:80])} · <code>{html.escape(order_id)}</code>")
                buttons.append([InlineKeyboardButton(
                    text=f"Проверить {ref[:48]}", callback_data=f"s2tlegacy:{order_id}"
                )])
            await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

    @router.message(Command("new"))
    async def cmd_new_order(message: Message, state: FSMContext) -> None:
        await state.set_state(ManualOrderStates.choosing_market)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="FunPay", callback_data="newmkt:funpay"),
                    InlineKeyboardButton(text="Playerok", callback_data="newmkt:playerok"),
                ],
                [InlineKeyboardButton(text="Отмена", callback_data="newmkt:cancel")],
            ]
        )
        await message.answer("Выберите площадку для нового заказа:", reply_markup=kb)

    @router.callback_query(ManualOrderStates.choosing_market, F.data.startswith("newmkt:"))
    async def cb_new_market(callback: CallbackQuery, state: FSMContext) -> None:
        market = callback.data.split(":", 1)[1]
        if market == "cancel":
            await state.clear()
            await callback.answer("Отменено")
            await callback.message.edit_text("Создание заказа отменено.")
            return
        await state.update_data(marketplace=market)
        await state.set_state(ManualOrderStates.choosing_product)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=f"📦 {p['name']}", callback_data=f"newprod:{p['alias']}")]
                for p in products
            ]
            + [[InlineKeyboardButton(text="Отмена", callback_data="newprod:__cancel")]]
        )
        await callback.answer()
        await callback.message.edit_text(f"Площадка: <b>{market}</b>. Выберите товар:", reply_markup=kb)

    @router.callback_query(ManualOrderStates.choosing_product, F.data.startswith("newprod:"))
    async def cb_new_product(callback: CallbackQuery, state: FSMContext) -> None:
        alias = callback.data.split(":", 1)[1]
        if alias == "__cancel":
            await state.clear()
            await callback.answer("Отменено")
            await callback.message.edit_text("Создание заказа отменено.")
            return
        prod = find_product_by_alias(alias, products)
        if prod is None:
            await callback.answer("Товар не найден", show_alert=True)
            return
        data = await state.get_data()
        market = data.get("marketplace", "funpay")
        default_price = (
            prod.get("target_playerok_price_rub")
            if market == "playerok"
            else prod.get("target_funpay_net_rub")
        )
        try:
            default_price_num = float(default_price) if default_price is not None else 0.0
        except (TypeError, ValueError):
            default_price_num = 0.0
        has_valid_default = default_price_num > 0
        await state.update_data(
            product_alias=alias,
            default_price=default_price_num if has_valid_default else None,
        )
        await state.set_state(ManualOrderStates.entering_price)
        kb = (
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"Взять цену по умолчанию: {default_price} ₽",
                            callback_data=f"newprice:{default_price}",
                        )
                    ]
                ]
            )
            if has_valid_default
            else None
        )
        await callback.answer()
        prompt_suffix = " или нажмите кнопку ниже:" if has_valid_default else ":"
        await callback.message.edit_text(
            f"Товар: <b>{html.escape(prod['name'])}</b>\n"
            f"Введите сумму продажи в ₽ (число){prompt_suffix}",
            reply_markup=kb,
        )

    @router.callback_query(ManualOrderStates.entering_price, F.data.startswith("newprice:"))
    async def cb_new_price_btn(callback: CallbackQuery, state: FSMContext) -> None:
        raw_price = callback.data.split(":", 1)[1].strip().replace(",", ".")
        try:
            price = float(raw_price)
            if not math.isfinite(price) or price <= 0:
                raise ValueError
        except ValueError:
            await callback.answer("Некорректная цена по умолчанию", show_alert=True)
            return
        await state.update_data(sale_price_rub=price)
        data = await state.get_data()
        prod = find_product_by_alias(data["product_alias"], products)
        req_fields = list((prod or {}).get("required_fields") or [])
        await callback.answer()
        if not req_fields:
            await _finalize_manual_order(callback.message, state, req_text="")
            return
        await state.set_state(ManualOrderStates.entering_id)
        await callback.message.edit_text(
            f"Цена: <b>{price:.0f} ₽</b>.\n"
            f"Введите данные игрока ({', '.join(req_fields)}), например: <code>123456789 1234</code>"
        )

    @router.message(ManualOrderStates.entering_price)
    async def msg_new_price(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").strip().replace(",", ".")
        try:
            price = float(raw)
            if not math.isfinite(price) or price <= 0:
                raise ValueError
        except ValueError:
            await message.answer("Введите положительное число в рублях (например: 215) или /cancel.")
            return
        await state.update_data(sale_price_rub=price)
        data = await state.get_data()
        prod = find_product_by_alias(data["product_alias"], products)
        req_fields = list((prod or {}).get("required_fields") or [])
        if not req_fields:
            await _finalize_manual_order(message, state, req_text="")
            return
        await state.set_state(ManualOrderStates.entering_id)
        await message.answer(
            f"Введите данные игрока ({', '.join(req_fields)}), например: <code>123456789 1234</code>"
        )

    @router.message(ManualOrderStates.entering_id)
    async def msg_new_id(message: Message, state: FSMContext) -> None:
        await _finalize_manual_order(message, state, req_text=message.text or "")

    async def _finalize_manual_order(message: Message, state: FSMContext, req_text: str) -> None:
        data = await state.get_data()
        prod = find_product_by_alias(data["product_alias"], products)
        if prod is None:
            await state.clear()
            await message.answer("Товар не найден, начните заново /new.")
            return

        ext_ref = f"MAN-{int(time.time())}-{uuid.uuid4().hex[:4]}"
        pending, _ = await asyncio.to_thread(
            service.create_incoming_order,
            external_ref=ext_ref,
            marketplace=data.get("marketplace", "funpay"),
            chat_id=None,
            buyer_username="manual",
            lot_description=str(prod["name"]),
            sale_price_rub=float(data["sale_price_rub"]),
            quantity=1,
            product_alias=prod["alias"],
        )
        if req_text.strip():
            updated, matched = await asyncio.to_thread(
                service.set_manual_requirements,
                pending["id"],
                req_text,
            )
            if not matched:
                await message.answer(
                    "Не удалось распознать поля игрока. Карточка сохранена — нажмите «✏️ Ввести / поправить ID» или попробуйте снова."
                )
            pending = updated
        await state.clear()
        await on_sync_card(message.bot, pending, chat_id=message.chat.id)

    @router.callback_query(F.data.startswith("pick:"))
    async def cb_pick_product(callback: CallbackQuery) -> None:
        _, pid_s, alias = callback.data.split(":", 2)
        pid = int(pid_s)
        await callback.answer("Обновляю товар...")
        try:
            updated = await asyncio.to_thread(service.assign_product, pid, alias)
        except Exception as exc:
            await callback.message.answer(f"⚠️ Не удалось обновить товар: {html.escape(str(exc))}")
            return
        await on_sync_card(
            callback.message.bot,
            updated,
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
        )

    @router.callback_query(F.data.startswith("chprod:"))
    async def cb_change_product(callback: CallbackQuery) -> None:
        pid = int(callback.data.split(":", 1)[1])
        pending = await asyncio.to_thread(db.get_pending, pid)
        if pending is None:
            await callback.answer("Заказ не найден", show_alert=True)
            return
        if pending["state"] in ("processing", "completed", "cancelled"):
            await callback.answer(
                "Заказ уже завершён, отменён или выполняется в S2T.",
                show_alert=True,
            )
            return
        await callback.answer()
        await on_sync_card(
            callback.message.bot,
            pending,
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
            show_product_picker=True,
        )

    @router.callback_query(F.data.startswith("back:"))
    async def cb_back(callback: CallbackQuery) -> None:
        pid = int(callback.data.split(":", 1)[1])
        pending = await asyncio.to_thread(db.get_pending, pid)
        if pending is None:
            await callback.answer("Заказ не найден", show_alert=True)
            return
        await callback.answer()
        await on_sync_card(
            callback.message.bot,
            pending,
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
        )

    @router.callback_query(F.data.startswith("refresh:"))
    async def cb_refresh(callback: CallbackQuery) -> None:
        pid = int(callback.data.split(":", 1)[1])
        await callback.answer("Проверяю цену и ник...")
        try:
            updated = await asyncio.to_thread(service.refresh_quote_and_validate, pid)
        except Exception as exc:
            await callback.message.answer(f"⚠️ Не удалось проверить заказ: {html.escape(str(exc))}")
            return
        await on_sync_card(
            callback.message.bot,
            updated,
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
        )

    @router.callback_query(F.data.startswith("editid:"))
    async def cb_edit_id(callback: CallbackQuery, state: FSMContext) -> None:
        pid = int(callback.data.split(":", 1)[1])
        pending = await asyncio.to_thread(db.get_pending, pid)
        if pending is None:
            await callback.answer("Заказ не найден", show_alert=True)
            return
        if pending["state"] in ("processing", "completed", "cancelled"):
            await callback.answer(
                "Заказ уже завершён, отменён или выполняется в S2T.",
                show_alert=True,
            )
            return
        req_fields = list(pending.get("required_fields") or [])
        await state.set_state(OrderEditStates.waiting_id)
        await state.update_data(
            pending_id=pid,
            tg_message_id=callback.message.message_id,
            tg_chat_id=callback.message.chat.id,
        )
        await callback.answer()
        await callback.message.answer(
            f"Отправьте новые данные для заказа <b>{html.escape(pending['external_ref'])}</b> "
            f"({', '.join(req_fields) or 'ID игрока'}), например: <code>123456789 1234</code>.\n"
            "Для отмены ввода отправьте /cancel."
        )

    @router.message(OrderEditStates.waiting_id)
    async def msg_edit_id(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        pid = int(data["pending_id"])
        updated, matched = await asyncio.to_thread(
            service.set_manual_requirements,
            pid,
            message.text or "",
        )
        if updated is None:
            await state.clear()
            await message.answer("⚠️ Заказ не найден.")
            return
        if not matched:
            await message.answer(
                "Не получилось разобрать ID и сервер из сообщения. Попробуйте формат <code>123456789 1234</code> или /cancel."
            )
            return
        await state.clear()
        await on_sync_card(
            message.bot,
            updated,
            chat_id=int(data["tg_chat_id"]),
            message_id=int(data["tg_message_id"]),
        )
        await message.answer("✅ Данные обновлены в карточке заказа.")

    @router.callback_query(F.data.startswith("cancel:"))
    async def cb_cancel_order(callback: CallbackQuery) -> None:
        pid = int(callback.data.split(":", 1)[1])
        updated = await asyncio.to_thread(service.cancel_pending_order, pid)
        if updated is None:
            await callback.answer("Заказ не найден", show_alert=True)
            return
        await callback.answer("Заказ отменён")
        await on_sync_card(
            callback.message.bot,
            updated,
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
        )

    @router.callback_query(F.data.startswith("manualdone:"))
    async def cb_manual_done(callback: CallbackQuery) -> None:
        try:
            pid = int(callback.data.split(":", 1)[1])
        except ValueError:
            await callback.answer("Некорректный ID", show_alert=True)
            return
        res = await asyncio.to_thread(service.complete_pending_manually, pid)
        if res.get("already_completed"):
            await callback.answer("Заказ уже отмечен выполненным", show_alert=True)
            pending = res.get("pending")
            if pending is not None:
                await on_sync_card(
                    callback.message.bot,
                    pending,
                    chat_id=callback.message.chat.id,
                    message_id=callback.message.message_id,
                )
            return
        if not res.get("ok"):
            await callback.answer(str(res.get("error") or "Ошибка"), show_alert=True)
            return
        await callback.answer("Отмечено выполненным!")
        pending = res["pending"]
        await on_sync_card(
            callback.message.bot,
            pending,
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
        )
        ext_ref = html.escape(str(pending.get("external_ref") or f"#{pid}"))
        details = [f"✔️ <b>Заказ {ext_ref} отмечен выполненным вручную!</b>"]
        market = pending.get("marketplace") or "funpay"
        market_name = _market_label(market, fp_bridges)
        bridge = _bridge_for(market, funpay_bridge, playerok_bridge, fp_bridges)
        chat_id = pending.get("chat_id")
        if chat_id and bridge is not None and bridge.is_connected:
            sent_msg = await bridge.send_chat_message(chat_id, format_completed_buyer_message([]))
            details.append(
                f"💬 Покупатель уведомлён в чате {market_name}."
                if sent_msg
                else f"⚠️ Не удалось отправить сообщение покупателю в чат {market_name}."
            )
        elif chat_id:
            details.append(
                f"⚠️ <b>{market_name} не подключён</b> — отправьте подтверждение покупателю вручную."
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
        await callback.message.answer("\n".join(details))

    @router.callback_query(F.data.startswith(("exec:", "force:")))
    async def cb_execute_order(callback: CallbackQuery) -> None:
        action, pid_s = callback.data.split(":", 1)
        try:
            pid = int(pid_s)
        except ValueError:
            await callback.answer("Некорректный ID заказа", show_alert=True)
            return
        force_neg = action == "force"

        if pid in active_exec_ids:
            await callback.answer("Заказ уже выполняется...", show_alert=True)
            return

        active_exec_ids.add(pid)
        try:
            existing_pending = await asyncio.to_thread(db.get_pending, pid)
        except Exception:
            active_exec_ids.discard(pid)
            raise
        if existing_pending and str(existing_pending.get("product_alias") or "") == "gemini_3m":
            active_exec_ids.discard(pid)
            await callback.answer("Запускаю Gemini 3M API...")
            await on_execute_g3m(
                bot=callback.message.bot,
                admin_ids=admin_ids,
                config=config,
                service=service,
                funpay_bridge=funpay_bridge,
                playerok_bridge=playerok_bridge,
                funpay_bridges=fp_bridges,
                active_exec_ids=active_exec_ids,
                recovery_event=recovery_event,
                pid=pid,
                force_neg=force_neg,
                force_confirm=True,
                reply_target_chat_id=callback.message.chat.id,
                card_message_id=callback.message.message_id,
            )
            return

        try:
            await callback.answer("Обрабатываю заказ...")
            if not config.dry_run:
                try:
                    await callback.message.edit_text(
                        callback.message.html_text + "\n\n⏳ <i>Отправляю заказ в SHOP2TOPUP...</i>"
                    )
                except TelegramBadRequest:
                    pass

            res = await asyncio.to_thread(
                service.execute_pending_order,
                pid,
                force_negative=force_neg,
            )
        finally:
            active_exec_ids.discard(pid)
        pending = res.get("pending") or await asyncio.to_thread(db.get_pending, pid)
        if pending is not None:
            await on_sync_card(
                callback.message.bot,
                pending,
                chat_id=callback.message.chat.id,
                message_id=callback.message.message_id,
            )
        if pending is not None and pending.get("state") == "processing" and recovery_event is not None:
            recovery_event.set()

        msg_text = html.escape(str(res.get("message") or ""))
        if res.get("dry_run"):
            await callback.message.answer(f"🧪 {msg_text}")
            return

        if res.get("ok"):
            details = [f"✔️ <b>Заказ выполнен!</b>\n{msg_text}"]
            vouchers = res.get("vouchers")
            if vouchers:
                details.append(f"Коды/ваучеры: <code>{html.escape(str(vouchers))}</code>")
            market = pending.get("marketplace") if pending else "funpay"
            market_name = _market_label(market, fp_bridges)
            bridge = _bridge_for(market, funpay_bridge, playerok_bridge, fp_bridges)
            chat_id = pending.get("chat_id") if pending else None
            if res.get("transitioned", True):
                if chat_id and bridge is not None and bridge.is_connected:
                    reply_text = format_completed_buyer_message(vouchers)
                    sent_msg = await bridge.send_chat_message(chat_id, reply_text)
                    details.append(
                        f"💬 Покупатель уведомлён в чате {market_name}."
                        if sent_msg
                        else f"⚠️ Не удалось отправить сообщение покупателю в чат {market_name}."
                    )
                elif chat_id:
                    logger.warning(
                        "Заказ %s выполнен, но %s не подключён — покупатель (chat_id=%s) не уведомлён.",
                        pending.get("external_ref") or pending.get("id"),
                        market_name,
                        chat_id,
                    )
                    details.append(
                        f"⚠️ <b>{market_name} не подключён</b> — покупатель НЕ уведомлён автоматически."
                    )
                raw_ref = str((pending or {}).get("external_ref") or "")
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
            await callback.message.answer("\n".join(details))
        else:
            await callback.message.answer(f"⚠️ {msg_text}")

    @router.callback_query(F.data.startswith("recheck:"))
    async def cb_recheck_order(callback: CallbackQuery) -> None:
        try:
            pid = int(callback.data.split(":", 1)[1])
        except ValueError:
            await callback.answer("Некорректный ID заказа", show_alert=True)
            return
        if pid in active_exec_ids:
            await callback.answer("Заказ ещё в первичной обработке, подождите...", show_alert=True)
            return
        await callback.answer("Проверяю статус заказа...")
        res = await asyncio.to_thread(service.poll_processing_order, pid)
        if res.get("done") and res.get("transitioned"):
            await on_handle_recovery(
                bot=callback.message.bot,
                admin_id=callback.message.chat.id,
                config=config,
                service=service,
                funpay_bridge=funpay_bridge,
                res=res,
                fallback_message_id=callback.message.message_id,
                playerok_bridge=playerok_bridge,
                funpay_bridges=fp_bridges,
            )
            return
        pending = res.get("pending")
        if pending is not None:
            await on_sync_card(
                callback.message.bot,
                pending,
                chat_id=callback.message.chat.id,
                message_id=callback.message.message_id,
            )
        if not res.get("done"):
            if res.get("provider") == "gemini_3m":
                q_pos = res.get("queue_position")
                q_tot = res.get("queue_total")
                pos_txt = f"позиция №{q_pos}/{q_tot}" if q_pos is not None and q_tot else (f"всего в очереди {q_tot}" if q_tot else str(res.get("status") or "pending"))
                await callback.message.answer(
                    f"🔄 Очередь Gemini 3M для #{pid}: <code>{html.escape(pos_txt)}</code>"
                )
            else:
                status_text = html.escape(str(res.get("status") or "processing"))
                await callback.message.answer(
                    f"🔄 Статус заказа #{pid} в SHOP2TOPUP: <code>{status_text}</code>"
                )

    @router.callback_query(F.data.startswith("s2tlegacy:"))
    async def cb_check_legacy_s2t(callback: CallbackQuery) -> None:
        order_id = callback.data.split(":", 1)[1]
        await callback.answer("Проверяю статус заказа...")
        try:
            status = await asyncio.to_thread(service.check_legacy_s2t_order, order_id)
        except (RuntimeError, ValueError, OSError) as exc:
            await callback.message.answer(f"⚠️ Сверка SHOP2TOPUP: {html.escape(str(exc))}")
            return
        await callback.message.answer(
            f"SHOP2TOPUP <code>{html.escape(order_id)}</code> · <b>{html.escape(status)}</b>"
        )

    @router.callback_query(F.data.startswith("askid:"))
    async def cb_ask_buyer_id(callback: CallbackQuery) -> None:
        pid = int(callback.data.split(":", 1)[1])
        pending = await asyncio.to_thread(db.get_pending, pid)
        if pending is None or not pending.get("chat_id"):
            await callback.answer("Чат покупателя не найден", show_alert=True)
            return
        market = pending.get("marketplace")
        market_name = _market_label(market, funpay_bridges)
        bridge = _bridge_for(market, funpay_bridge, playerok_bridge, funpay_bridges)
        if bridge is None or not bridge.is_connected:
            await callback.answer(f"{market_name} не подключён", show_alert=True)
            return
        prod = find_product_by_alias(pending.get("product_alias") or "", products)
        ask_text = format_g3m_ask_message() if (prod and prod.get("provider") == "gemini_3m") else format_ask_message(prod)
        ok = await bridge.send_chat_message(pending["chat_id"], ask_text)
        await callback.answer("Запрос данных отправлен" if ok else "Ошибка отправки в чат", show_alert=not ok)

    @router.callback_query(F.data.startswith("msgbuyer:"))
    async def cb_msg_buyer(callback: CallbackQuery, state: FSMContext) -> None:
        pid = int(callback.data.split(":", 1)[1])
        pending = await asyncio.to_thread(db.get_pending, pid)
        if pending is None or not pending.get("chat_id"):
            await callback.answer("Чат покупателя не найден", show_alert=True)
            return
        market = pending.get("marketplace") or "funpay"
        market_name = _market_label(market, fp_bridges)
        await state.set_state(ChatReplyStates.waiting_text)
        await state.update_data(
            chat_id=str(pending["chat_id"]),
            buyer_name=pending.get("buyer_username") or "покупателю",
            marketplace=market,
        )
        await callback.answer()
        await callback.message.answer(
            f"Напишите сообщение для <b>{html.escape(str(pending.get('buyer_username') or 'покупателя'))}</b> "
            f"в чат {market_name} (или /cancel для отмены):"
        )

    @router.callback_query(F.data.startswith("replychat:"))
    async def cb_reply_chat(callback: CallbackQuery, state: FSMContext) -> None:
        raw_payload = callback.data.split(":", 1)[1]
        if ":" in raw_payload:
            market, chat_id = raw_payload.split(":", 1)
        else:
            market, chat_id = "funpay", raw_payload
        market_name = _market_label(market, fp_bridges)
        await state.set_state(ChatReplyStates.waiting_text)
        await state.update_data(
            chat_id=chat_id,
            buyer_name=f"чат {chat_id}",
            marketplace=market,
        )
        await callback.answer()
        await callback.message.answer(
            f"Введите ответ в чат {market_name} (<code>{html.escape(chat_id)}</code>) или /cancel для отмены:"
        )

    @router.message(ChatReplyStates.waiting_text)
    async def msg_chat_reply_send(message: Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        if not text:
            await message.answer("Отправьте текстовое сообщение или /cancel.")
            return
        data = await state.get_data()
        market = str(data.get("marketplace") or "funpay")
        market_name = _market_label(market, fp_bridges)
        bridge = _bridge_for(market, funpay_bridge, playerok_bridge, fp_bridges)
        if bridge is None or not bridge.is_connected:
            await state.clear()
            await message.answer(f"⚠️ {market_name} сейчас не подключён — сообщение не отправлено.")
            return
        chat_id = str(data.get("chat_id") or "")
        ok = await bridge.send_chat_message(chat_id, text)
        await state.clear()
        if ok:
            if stall_manager is not None:
                stall_manager.cancel(f"{market}:{chat_id}")
            await asyncio.to_thread(db.record_chat_seller_reply, f"{market}:{chat_id}")
            await message.answer(
                f"💬 Отправлено в {market_name} ({html.escape(str(data.get('buyer_name') or chat_id))})."
            )
        else:
            await message.answer(f"⚠️ Не удалось отправить сообщение в чат {market_name}.")

    @router.callback_query(F.data.startswith("sendaidraft:"))
    async def cb_send_ai_draft(callback: CallbackQuery) -> None:
        draft_id = callback.data.split(":", 1)[1]
        draft = ai_drafts.get(draft_id)
        if not draft:
            await callback.answer("Черновик устарел, нажмите «💬 Ответить».", show_alert=True)
            return
        market = str(draft.get("marketplace") or "funpay")
        market_name = _market_label(market, fp_bridges)
        bridge = _bridge_for(market, funpay_bridge, playerok_bridge, fp_bridges)
        if bridge is None or not bridge.is_connected:
            await callback.answer(f"{market_name} сейчас не подключён.", show_alert=True)
            return
        chat_id = str(draft.get("chat_id") or "")
        reply_txt = str(draft.get("text") or "")
        ok = await bridge.send_chat_message(chat_id, reply_txt)
        if not ok:
            await callback.answer(f"Не удалось отправить в {market_name}.", show_alert=True)
            return
        ai_drafts.pop(draft_id, None)
        if stall_manager is not None:
            stall_manager.cancel(f"{market}:{chat_id}")
        await asyncio.to_thread(db.record_chat_seller_reply, f"{market}:{chat_id}")
        await callback.answer("✅ Ответ отправлен")
        try:
            old_html = getattr(callback.message, "html_text", None) or getattr(callback.message, "text", "") or ""
            if old_html:
                await callback.message.edit_text(
                    f"{old_html}\n\n✅ <b>Отправлено в {market_name}!</b>",
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="💬 Написать ещё",
                                    callback_data=f"replychat:{market}:{chat_id}",
                                )
                            ]
                        ]
                    ),
                )
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("ackhere:"))
    async def cb_ack_here(callback: CallbackQuery) -> None:
        raw_payload = callback.data.split(":", 1)[1]
        if ":" in raw_payload:
            market, chat_id = raw_payload.split(":", 1)
        else:
            market, chat_id = "funpay", raw_payload
        rate_key = f"{market}:{chat_id}"
        await asyncio.to_thread(record_admin_presence, db, force_persist=True)
        if stall_manager is not None:
            stall_manager.cancel(rate_key, mark_ack=True)
        await callback.answer("🙋 Ок, авто-отбивку по этому чату отменил")
        try:
            old_html = getattr(callback.message, "html_text", None) or getattr(callback.message, "text", "") or ""
            old_markup = getattr(callback.message, "reply_markup", None)
            kept_rows: list[list[InlineKeyboardButton]] = []
            if old_markup and getattr(old_markup, "inline_keyboard", None):
                for row in old_markup.inline_keyboard:
                    new_row = [
                        btn
                        for btn in row
                        if not str(getattr(btn, "callback_data", "") or "").startswith("ackhere:")
                    ]
                    if new_row:
                        kept_rows.append(new_row)
            if not kept_rows:
                kept_rows = [
                    [
                        InlineKeyboardButton(
                            text="💬 Ответить",
                            callback_data=f"replychat:{market}:{chat_id}",
                        )
                    ]
                ]
            if old_html:
                await callback.message.edit_text(
                    f"{old_html}\n\n🙋 <i>Продавец на месте — авто-отбивка отменена.</i>",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=kept_rows),
                )
        except TelegramBadRequest:
            pass
