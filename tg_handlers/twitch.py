#!/usr/bin/env python3
"""Telegram handlers for Twitch Drops farming & stock publishing."""
from __future__ import annotations

import asyncio
import html
from collections.abc import Awaitable, Callable

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from afk_service import AfkDeliveryService
from config import Config
from db import OrderDB
from tg_views import (
    TwitchImportStates,
    _format_twitch_campaigns_view,
    _format_twitch_dashboard,
    _format_twitch_farming_accounts_view,
)
from twitch_farmer import (
    TwitchFarmService,
    ensure_twitch_afk_product,
    parse_proxies_text,
    parse_twitch_accounts_text,
)


def register_twitch_handlers(
    router: Router,
    *,
    db: OrderDB,
    config: Config,
    afk: AfkDeliveryService,
    tw_farm: TwitchFarmService,
    on_afk_stock: Callable[[Message], Awaitable[None]],
) -> None:
    @router.message(Command("twitch"))
    async def cmd_twitch(message: Message, state: FSMContext) -> None:
        await state.clear()
        text, kb = await asyncio.to_thread(_format_twitch_dashboard, tw_farm, db, config)
        await message.answer(text, reply_markup=kb)

    @router.message(Command("twitch_login"))
    async def cmd_twitch_login(message: Message) -> None:
        if (not message.from_user or message.chat.type != "private"
                or message.from_user.id not in config.get_telegram_admin_ids()):
            return
        args = (message.text or "").split()[1:]
        if not args:
            accounts = await asyncio.to_thread(db.list_twitch_accounts, limit=500)
            rows = [f"#{a['id']} · {html.escape(a['username'])} · "
                    + ("подтверждено" if a.get("login_verified_at") else "требуется вход")
                    for a in accounts if a["status"] in ("idle", "farming")
                    and a["assigned_product_alias"] != "manual_owner"]
            await message.answer("После успешного входа в Twitch отправьте /twitch_login ID ok. "
                                 "Для отмены используйте /twitch_login ID reset. Пароли и коды не отправляйте.")
            for i in range(0, len(rows), 40):
                await message.answer("\n".join(rows[i:i+40]))
            return
        if len(args) != 2 or not args[0].isdecimal() or len(args[0]) > 12 or args[1] not in ("ok", "reset"):
            await message.answer("Формат команды — /twitch_login ID ok или /twitch_login ID reset")
            return
        ok = args[1] == "ok"
        if not await asyncio.to_thread(db.mark_twitch_login, int(args[0]), ok):
            await message.answer("Аккаунт недоступен для фарма или данные входа неполные.")
            return
        tw_farm.trigger_resync()
        await message.answer(f"№{args[0]} · " + ("вход подтверждён вручную" if ok else "подтверждение снято"))

    @router.message(Command("twitch_campaigns"))
    async def cmd_twitch_campaigns(message: Message, state: FSMContext) -> None:
        await state.clear()
        text, kb = await asyncio.to_thread(_format_twitch_campaigns_view, db)
        await message.answer(text, reply_markup=kb)

    @router.message(Command("twitch_add"))
    async def cmd_twitch_add(message: Message, state: FSMContext) -> None:
        await state.set_state(TwitchImportStates.waiting_accounts)
        await message.answer(
            "➕ <b>Загрузка Twitch-аккаунтов в ферму</b>\n"
            "Отправьте список строками или <code>.txt</code> файлом.\n"
            "Поддерживаемые форматы:\n"
            "• <code>login:password:email:email_pass:auth_token</code>\n"
            "• <code>login:password:auth_token</code>\n"
            "• <code>auth_token</code>\n"
            "Опционально в конце строки прокси: <code>...|socks5://user:pass@ip:port</code>\n"
            "Для отмены: /cancel"
        )

    @router.message(Command("twitch_proxies"))
    async def cmd_twitch_proxies(message: Message, state: FSMContext) -> None:
        await state.set_state(TwitchImportStates.waiting_proxies)
        await message.answer(
            "🌐 <b>Загрузка прокси для Twitch-фермы</b>\n"
            "Отправьте список прокси строками или <code>.txt</code> файлом:\n"
            "• <code>socks5://user:pass@ip:port</code>\n"
            "• <code>http://ip:port</code> или <code>ip:port:user:pass</code>\n"
            "После загрузки прокси автоматически распределятся по аккаунтам без прокси.\n"
            "Для отмены: /cancel"
        )

    @router.message(TwitchImportStates.waiting_accounts)
    async def msg_twitch_accounts_upload(message: Message, state: FSMContext) -> None:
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
        parsed = parse_twitch_accounts_text(raw_text)
        if not parsed:
            await message.answer("Не удалось распознать ни одного аккаунта с токеном. Попробуйте ещё раз или /cancel.")
            return
        res = await asyncio.to_thread(db.upsert_twitch_accounts, parsed)
        assigned = await asyncio.to_thread(
            db.assign_twitch_proxies, config.twitch_max_accounts_per_proxy
        )
        tw_farm.trigger_resync()
        await state.clear()
        await message.answer(
            f"✅ <b>Аккаунты Twitch загружены:</b> +{res['added']} новых, "
            f"{res['updated']} обновлено, {res['skipped']} пропущено.\n"
            f"🌐 Прокси назначено автоматически: <b>{assigned}</b>.\n"
            "Перед фармом подтвердите успешный вход через /twitch_login."
        )

    @router.message(TwitchImportStates.waiting_proxies)
    async def msg_twitch_proxies_upload(message: Message, state: FSMContext) -> None:
        raw_text = ""
        if message.document is not None:
            buf = await message.bot.download(message.document)
            if buf is not None:
                raw_bytes = buf.read()
                raw_text = raw_bytes.decode("utf-8", errors="replace")
        elif message.text:
            raw_text = message.text
        proxies = parse_proxies_text(raw_text)
        if not proxies:
            await message.answer("Не найдено ни одного прокси. Отправьте список или /cancel.")
            return
        added = await asyncio.to_thread(db.add_twitch_proxies, proxies)
        assigned = await asyncio.to_thread(
            db.assign_twitch_proxies, config.twitch_max_accounts_per_proxy
        )
        await state.clear()
        await message.answer(
            f"✅ <b>Прокси добавлены:</b> +{added} новых (всего распознано {len(proxies)}).\n"
            f"🔗 Распределено на аккаунты без прокси: <b>{assigned}</b>."
        )

    @router.callback_query(F.data == "tw:dash")
    async def cb_tw_dash(callback: CallbackQuery) -> None:
        text, kb = await asyncio.to_thread(_format_twitch_dashboard, tw_farm, db, config)
        await callback.answer()
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "tw:accs")
    @router.callback_query(F.data.startswith("tw:accs:"))
    async def cb_tw_accs(callback: CallbackQuery) -> None:
        raw = str(callback.data or "")
        page = 0
        if raw.startswith("tw:accs:"):
            try:
                page = max(0, int(raw.split(":", 2)[2]))
            except ValueError:
                page = 0
        text, kb = await asyncio.to_thread(_format_twitch_farming_accounts_view, db, page=page)
        await callback.answer()
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "tw:toggle")
    async def cb_tw_toggle(callback: CallbackQuery) -> None:
        if tw_farm.is_running:
            await tw_farm.stop(persist=True)
            await callback.answer("Ферма остановлена")
        else:
            tw_farm.start(persist=True)
            await callback.answer("Ферма запущена")
        text, kb = await asyncio.to_thread(_format_twitch_dashboard, tw_farm, db, config)
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "tw:auto_all")
    async def cb_tw_auto_all(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(tw_farm.get_auto_enable_all)
        await asyncio.to_thread(tw_farm.set_auto_enable_all, not cur)
        await callback.answer("Авто-включение кампаний: " + ("ВКЛ" if not cur else "ВЫКЛ"))
        text, kb = await asyncio.to_thread(_format_twitch_dashboard, tw_farm, db, config)
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "tw:auto_pub")
    async def cb_tw_auto_pub(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(tw_farm.get_auto_publish)
        await asyncio.to_thread(tw_farm.set_auto_publish, not cur)
        await callback.answer("Автопубликация лотов: " + ("ВКЛ" if not cur else "ВЫКЛ"))
        text, kb = await asyncio.to_thread(_format_twitch_dashboard, tw_farm, db, config)
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "tw:scan")
    async def cb_tw_scan(callback: CallbackQuery) -> None:
        await callback.answer("Сканирую активные кампании Twitch Drops...")
        res = await tw_farm.scan_campaigns_once()
        if not res.get("ok"):
            await callback.message.answer(f"⚠️ {html.escape(str(res.get('error') or 'Ошибка сканирования'))}")
            return
        text, kb = await asyncio.to_thread(_format_twitch_campaigns_view, db)
        await callback.message.answer(
            f"✅ Найдено кампаний: <b>{int(res.get('total') or 0)}</b> (активных: <b>{int(res.get('active') or 0)}</b>).\n\n{text}",
            reply_markup=kb,
        )

    @router.callback_query(F.data == "tw:camps")
    async def cb_tw_camps(callback: CallbackQuery) -> None:
        text, kb = await asyncio.to_thread(_format_twitch_campaigns_view, db)
        await callback.answer()
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("tw:ctog:"))
    async def cb_tw_camp_toggle(callback: CallbackQuery) -> None:
        cid = callback.data.split(":", 2)[2]
        camp = await asyncio.to_thread(db.get_twitch_campaign, cid)
        if camp is None:
            await callback.answer("Кампания не найдена", show_alert=True)
            return
        new_en = not bool(camp.get("farm_enabled"))
        alias = str(camp.get("product_alias") or "").strip()
        if new_en and not alias:
            prod = await asyncio.to_thread(
                ensure_twitch_afk_product,
                str(camp.get("game_name") or "Twitch Drops"),
                campaign_name=str(camp.get("name") or ""),
            )
            alias = str(prod["alias"])
            await asyncio.to_thread(afk.reload_products)
        await asyncio.to_thread(
            db.update_twitch_campaign,
            cid,
            farm_enabled=new_en,
            product_alias=alias,
        )
        tw_farm.trigger_resync()
        await callback.answer("Фарм включён" if new_en else "Фарм выключен")
        text, kb = await asyncio.to_thread(_format_twitch_campaigns_view, db)
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("tw:clot:"))
    async def cb_tw_camp_lot(callback: CallbackQuery) -> None:
        cid = callback.data.split(":", 2)[2]
        camp = await asyncio.to_thread(db.get_twitch_campaign, cid)
        if camp is None:
            await callback.answer("Кампания не найдена", show_alert=True)
            return
        prod = await asyncio.to_thread(
            ensure_twitch_afk_product,
            str(camp.get("game_name") or "Twitch Drops"),
            campaign_name=str(camp.get("name") or ""),
            alias=str(camp.get("product_alias") or ""),
        )
        await asyncio.to_thread(afk.reload_products)
        await asyncio.to_thread(db.update_twitch_campaign, cid, product_alias=str(prod["alias"]))
        await callback.answer(f"Лот {prod['alias']} готов!")
        text, kb = await asyncio.to_thread(_format_twitch_campaigns_view, db)
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "tw:stock")
    async def cb_tw_stock(callback: CallbackQuery) -> None:
        await callback.answer()
        await on_afk_stock(callback.message)

    @router.callback_query(F.data == "tw:add_acc")
    async def cb_tw_add_acc(callback: CallbackQuery, state: FSMContext) -> None:
        await callback.answer()
        await cmd_twitch_add(callback.message, state)

    @router.callback_query(F.data == "tw:add_px")
    async def cb_tw_add_px(callback: CallbackQuery, state: FSMContext) -> None:
        await callback.answer()
        await cmd_twitch_proxies(callback.message, state)
