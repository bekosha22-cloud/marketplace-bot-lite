#!/usr/bin/env python3
"""Telegram handlers for AFK delivery products, stock, and confirmations."""
from __future__ import annotations

import asyncio
import html
from collections.abc import Awaitable, Callable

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

from afk_service import (
    AfkDeliveryService,
    auto_hide_afk_lot,
    deliver_afk_result,
    format_auto_hide_status,
)
from config import Config, find_afk_product_by_alias
from db import OrderDB
from funpay_listener import FunPayBridge
from playerok_listener import PlayerokBridge
from tg_views import (
    AfkEditStates,
    _bridge_for,
    _format_afk_delivery_notice,
    _format_afk_overview,
    _market_label,
)


def register_afk_handlers(
    router: Router,
    *,
    db: OrderDB,
    config: Config,
    afk: AfkDeliveryService,
    funpay_bridge: FunPayBridge,
    fp_bridges: dict[str, FunPayBridge],
    playerok_bridge: PlayerokBridge | None,
) -> Callable[[Message], Awaitable[None]]:
    async def _start_afk_edit(message: Message, state: FSMContext, alias: str) -> None:
        prod = find_afk_product_by_alias(alias, afk.afk_products)
        if prod is None:
            await message.answer(f"АФК-товар <code>{html.escape(alias)}</code> не найден.")
            return
        mode = str(prod.get("mode") or "shared").lower()
        name = html.escape(str(prod.get("name") or alias))
        if mode == "ignore":
            await message.answer(f"Товар <b>{name}</b> в режиме <code>ignore</code>.")
            return
        if mode == "stock":
            await state.set_state(AfkEditStates.waiting_stock)
            await state.update_data(afk_alias=alias)
            cnt = await asyncio.to_thread(lambda: db.count_afk_stock(alias).get(alias, 0))
            await message.answer(
                f"➕ <b>Пополнение стока для {name}</b> (сейчас: <b>{cnt} шт.</b>)\n"
                "Отправьте строки аккаунтов/ключей (каждая строка = 1 выдача) или прикрепите <code>.txt</code> файл.\n"
                "Для отмены отправьте /cancel."
            )
            return
        await state.set_state(AfkEditStates.waiting_shared_text)
        await state.update_data(afk_alias=alias)
        cur = str(prod.get("delivery_text") or "")
        preview = f"\n\nТекущий текст:\n<pre>{html.escape(cur[:800])}</pre>" if cur else ""
        await message.answer(
            f"✏️ <b>Новый текст автовыдачи для {name}</b>\n"
            f"Отправьте сообщение с логином/паролем и инструкцией (поддерживаются <code>{{buyer}}</code>, <code>{{order_ref}}</code>, <code>{{qty}}</code>).{preview}\n"
            "Для отмены отправьте /cancel."
        )

    @router.message(Command("afk"))
    async def cmd_afk(message: Message) -> None:
        await asyncio.to_thread(afk.reload_products)
        counts = await asyncio.to_thread(db.count_afk_stock)
        text, kb = _format_afk_overview(afk, counts)
        await message.answer(text, reply_markup=kb)

    @router.message(Command("afk_add"))
    async def cmd_afk_add(message: Message, state: FSMContext) -> None:
        await asyncio.to_thread(afk.reload_products)
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) > 1 and parts[1].strip():
            await _start_afk_edit(message, state, parts[1].strip())
            return
        rows = [
            [
                InlineKeyboardButton(
                    text=f"{'➕' if str(p.get('mode') or 'shared').lower() == 'stock' else '✏️'} {p.get('name') or p['alias']}",
                    callback_data=f"afkedit:{p['alias']}",
                )
            ]
            for p in afk.afk_products
            if str(p.get("mode") or "shared").lower() != "ignore"
        ]
        if not rows:
            await message.answer("В <code>afk_products.json</code> нет настроенных АФК-товаров.")
            return
        await message.answer(
            "Выберите АФК-товар для пополнения стока или изменения текста:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.message(Command("afk_stock"))
    async def cmd_afk_stock(message: Message) -> None:
        await asyncio.to_thread(afk.reload_products)
        counts = await asyncio.to_thread(db.count_afk_stock)
        deliveries = await asyncio.to_thread(db.list_afk_deliveries, 10)
        lines = ["<b>📦 Остатки АФК-стока</b>"]
        stock_prods = [p for p in afk.afk_products if str(p.get("mode") or "shared").lower() == "stock"]
        if not stock_prods:
            lines.append("Нет товаров в режиме <code>stock</code>.")
        for p in stock_prods:
            alias = str(p["alias"])
            cnt = int(counts.get(alias, 0))
            lines.append(f"• <b>{html.escape(str(p.get('name') or alias))}</b> (<code>{html.escape(alias)}</code>): <b>{cnt} шт.</b>")
        lines.append("\n<b>Последние АФК-выдачи:</b>")
        if not deliveries:
            lines.append("Пока не было.")
        for d in deliveries:
            lines.append(
                f"• <code>{html.escape(str(d['external_ref']))}</code> | {html.escape(_market_label(d.get('marketplace')))} | "
                f"<b>{html.escape(str(d['status']))}</b> | {html.escape(str(d['product_name']))} (x{int(d.get('quantity') or 1)})"
            )
        await message.answer("\n".join(lines))

    @router.callback_query(F.data.startswith("afkhidelot:"))
    async def cb_afk_hide_lot(callback: CallbackQuery) -> None:
        alias = callback.data.split(":", 1)[1]
        await callback.answer("Скрываю лот на FunPay...")
        msgs: list[str] = []
        connected = [fp_b for fp_b in fp_bridges.values() if fp_b.is_connected] or [funpay_bridge]
        for idx, fp_b in enumerate(connected):
            hide_res = await auto_hide_afk_lot(
                alias=alias,
                afk_service=afk,
                funpay_bridge=fp_b,
                marketplace="funpay",
            )
            prefix = f"[{html.escape(fp_b.username or fp_b.marketplace_id)}] " if len(connected) > 1 else ""
            if idx == 0 or hide_res.get("funpay_hidden") or hide_res.get("error"):
                msgs.append(prefix + format_auto_hide_status(hide_res, "ручное скрытие из Telegram"))
        await callback.message.answer("\n".join(msgs))

    @router.callback_query(F.data.startswith("afktoggle:"))
    async def cb_afk_toggle(callback: CallbackQuery) -> None:
        alias = callback.data.split(":", 1)[1]
        try:
            prod = await asyncio.to_thread(afk.toggle_product, alias)
        except ValueError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        counts = await asyncio.to_thread(db.count_afk_stock)
        idx = next((i for i, p in enumerate(afk.afk_products) if p.get("alias") == alias), 0)
        text, kb = _format_afk_overview(afk, counts, page=idx // 12)
        state_lbl = "включён" if prod.get("enabled") else "отключён"
        await callback.answer(f"{alias}: {state_lbl}")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("afkpage:"))
    async def cb_afk_page(callback: CallbackQuery) -> None:
        try:
            page = int(callback.data.split(":", 1)[1])
        except ValueError:
            page = 0
        await asyncio.to_thread(afk.reload_products)
        counts = await asyncio.to_thread(db.count_afk_stock)
        text, kb = _format_afk_overview(afk, counts, page=page)
        await callback.answer()
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("afkedit:"))
    async def cb_afk_edit(callback: CallbackQuery, state: FSMContext) -> None:
        alias = callback.data.split(":", 1)[1]
        await callback.answer()
        await _start_afk_edit(callback.message, state, alias)

    @router.callback_query(F.data.startswith("afkretry:"))
    async def cb_afk_retry(callback: CallbackQuery) -> None:
        try:
            did = int(callback.data.split(":", 1)[1])
        except ValueError:
            await callback.answer("Некорректный ID", show_alert=True)
            return
        await callback.answer("Повторяю автовыдачу...")
        res = await asyncio.to_thread(afk.retry_delivery, did)
        if not res.get("handled"):
            await callback.message.answer(f"⚠️ {html.escape(str(res.get('error') or 'Ошибка'))}")
            return
        if res.get("ignored"):
            await callback.message.answer("Этот заказ исключён из автовыдачи ботом.")
            return
        if res.get("already_sent"):
            await callback.message.answer("ℹ️ Этот заказ уже был успешно выдан ранее.")
            return
        delivery = res.get("delivery") or {}
        market = str(delivery.get("marketplace") or "funpay")
        bridge = _bridge_for(market, funpay_bridge, playerok_bridge, fp_bridges)
        outcome = None
        if res.get("ready_to_send"):
            outcome = await deliver_afk_result(
                res,
                bridge=bridge,
                market=market,
                config=config,
                afk_service=afk,
            )
        notice_text, notice_kb = _format_afk_delivery_notice(res, delivery_outcome=outcome)
        await callback.message.answer(notice_text, reply_markup=notice_kb)

    @router.callback_query(F.data.startswith("afkconfirm:"))
    async def cb_afk_confirm(callback: CallbackQuery) -> None:
        try:
            did = int(callback.data.split(":", 1)[1])
        except ValueError:
            await callback.answer("Некорректный ID", show_alert=True)
            return
        rec = await asyncio.to_thread(db.get_afk_delivery, did)
        if rec is None:
            await callback.answer("Заказ не найден", show_alert=True)
            return
        if rec.get("status") != "sent":
            await callback.answer("Подтверждение доступно только после выдачи.", show_alert=True)
            return
        raw_ref = str(rec.get("external_ref") or "")
        if str(rec.get("marketplace") or "") != "playerok" or not raw_ref.startswith("PLK-"):
            await callback.answer("Подтверждение доступно только для Playerok", show_alert=True)
            return
        if playerok_bridge is None or not playerok_bridge.is_connected:
            await callback.answer("Playerok не подключён", show_alert=True)
            return
        confirmed = await playerok_bridge.confirm_deal(raw_ref)
        if not confirmed:
            await callback.answer("Не удалось подтвердить на Playerok", show_alert=True)
            return
        await callback.answer("Сделка на Playerok отмечена выполненной!")
        base_html = str(callback.message.html_text or "")
        marker = "⏳ <i>Сделка на Playerok ещё не отмечена выполненной — нажмите после выдачи.</i>"
        if marker in base_html:
            new_html = base_html.replace(marker, "✅ Сделка на Playerok отмечена выполненной.")
        else:
            new_html = base_html + "\n✅ Сделка на Playerok отмечена выполненной."
        try:
            await callback.message.edit_text(new_html, reply_markup=None)
        except TelegramBadRequest:
            await callback.message.answer("✅ Сделка на Playerok отмечена выполненной.")

    @router.message(AfkEditStates.waiting_stock)
    async def msg_afk_stock_upload(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        alias = str(data.get("afk_alias") or "")
        raw_text = ""
        if message.document is not None:
            buf = await message.bot.download(message.document)
            if buf is not None:
                raw_bytes = buf.read()
                try:
                    raw_text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    raw_text = raw_bytes.decode("cp1251", errors="replace")
        elif message.text:
            raw_text = message.text
        if not raw_text.strip():
            await message.answer("Отправьте непустой список строк или <code>.txt</code> файл (или /cancel).")
            return
        try:
            added, total = await asyncio.to_thread(afk.add_stock_from_text, alias, raw_text)
        except ValueError as exc:
            await state.clear()
            await message.answer(f"⚠️ {html.escape(str(exc))}")
            return
        await state.clear()
        await message.answer(
            f"✅ Сток для <code>{html.escape(alias)}</code> пополнен: <b>+{added} шт.</b> (всего доступно: <b>{total} шт.</b>)."
        )

    @router.message(AfkEditStates.waiting_shared_text)
    async def msg_afk_shared_text(message: Message, state: FSMContext) -> None:
        raw_text = (message.text or "").strip()
        if not raw_text:
            await message.answer("Отправьте непустой текст выдачи или /cancel.")
            return
        data = await state.get_data()
        alias = str(data.get("afk_alias") or "")
        try:
            await asyncio.to_thread(afk.set_shared_text, alias, raw_text)
        except ValueError as exc:
            await state.clear()
            await message.answer(f"⚠️ {html.escape(str(exc))}")
            return
        await state.clear()
        await message.answer(f"✅ Текст автовыдачи для <code>{html.escape(alias)}</code> обновлён.")

    return cmd_afk_stock
