#!/usr/bin/env python3
"""Telegram handlers for FunPay auto-reply & AI assistant."""
from __future__ import annotations

import asyncio
import html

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

from afk_service import get_perplexity_relay_config, set_perplexity_relay_config
from auto_reply import (
    StallManager,
    add_custom_rule,
    delete_custom_rule,
    get_auto_reply_settings,
    record_admin_presence,
    set_auto_reply_ai_enabled,
    set_auto_reply_ai_mode,
    set_auto_reply_ai_prompt,
    set_auto_reply_cooldown_min,
    set_auto_reply_enabled,
    set_auto_reply_mode,
    set_auto_reply_night_enabled,
    set_auto_reply_night_hours,
    set_auto_reply_order_ai_enabled,
    set_auto_reply_presence_check_enabled,
    set_auto_reply_presence_idle_min,
    set_auto_reply_stall_delay_min,
    set_auto_reply_stall_enabled,
)
from config import Config
from db import OrderDB
from tg_views import AutoReplyEditStates, _format_autoreply_panel


def register_autoreply_handlers(
    router: Router,
    *,
    db: OrderDB,
    config: Config,
    stall_manager: StallManager | None = None,
) -> None:
    @router.message(Command("here", "imhere"))
    async def cmd_here(message: Message, state: FSMContext) -> None:
        await state.clear()
        await asyncio.to_thread(record_admin_presence, db, force_persist=True)
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        if cur["mode"] == "away":
            await asyncio.to_thread(set_auto_reply_mode, db, "normal")
            cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        pending_stalls = stall_manager.pending_count() if stall_manager is not None else 0
        extra = f"\n⏳ Чатов в ожидании отбивки: <b>{pending_stalls}</b>" if pending_stalls > 0 else ""
        limit_m = int(cur.get("presence_idle_min", 30))
        await message.answer(
            f"🙋 <b>Принял, ты на месте!</b>\n"
            f"Статус обновлён (порог тишины: <b>{limit_m} мин</b>).{extra}",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🤖 Автоответчик", callback_data="autoreply:back")],
                ]
            ),
        )
    @router.message(Command("autoreply"))
    async def cmd_autoreply(message: Message, state: FSMContext) -> None:
        await state.clear()
        parts = (message.text or "").split()
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg in ("on", "1", "вкл", "да"):
            await asyncio.to_thread(set_auto_reply_enabled, db, config, True)
        elif arg in ("off", "0", "выкл", "нет"):
            await asyncio.to_thread(set_auto_reply_enabled, db, config, False)
        elif arg in ("away", "ночь", "отошел", "отошёл"):
            await asyncio.to_thread(set_auto_reply_mode, db, "away")
        elif arg in ("normal", "online", "наместе"):
            await asyncio.to_thread(set_auto_reply_mode, db, "normal")
        elif arg == "cooldown" and len(parts) > 2:
            try:
                mins = int(parts[2])
                await asyncio.to_thread(set_auto_reply_cooldown_min, db, mins)
            except ValueError:
                await message.answer("Укажите число минут, например: <code>/autoreply cooldown 30</code>")
                return
        elif arg == "night" and len(parts) > 2:
            sub = parts[2].strip().lower()
            if len(parts) > 3:
                try:
                    s_hr = int(parts[2])
                    e_hr = int(parts[3])
                    await asyncio.to_thread(set_auto_reply_night_enabled, db, True)
                    await asyncio.to_thread(set_auto_reply_night_hours, db, s_hr, e_hr)
                except ValueError:
                    await message.answer("Пример: <code>/autoreply night 0 9</code> или <code>/autoreply night off</code>")
                    return
            elif sub in ("on", "1", "вкл", "да"):
                await asyncio.to_thread(set_auto_reply_night_enabled, db, True)
            elif sub in ("off", "0", "выкл", "нет"):
                await asyncio.to_thread(set_auto_reply_night_enabled, db, False)
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await message.answer(text, reply_markup=kb)

    @router.message(Command("perplexity"))
    async def cmd_perplexity_relay(message: Message, state: FSMContext) -> None:
        await state.clear()
        parts = (message.text or "").split(maxsplit=2)
        arg1 = parts[1].strip() if len(parts) > 1 else ""
        arg2 = parts[2].strip() if len(parts) > 2 else ""
        if arg1.lower() in ("off", "0", "выкл", "нет"):
            cfg_r = await asyncio.to_thread(set_perplexity_relay_config, db, enabled=False)
        elif arg1.lower() in ("on", "1", "вкл", "да"):
            cfg_r = await asyncio.to_thread(set_perplexity_relay_config, db, enabled=True)
        elif arg1.isdigit():
            cfg_r = await asyncio.to_thread(
                set_perplexity_relay_config,
                db,
                enabled=True,
                supplier_chat_id=arg1,
                supplier_command=arg2 or None,
            )
        else:
            cfg_r = await asyncio.to_thread(get_perplexity_relay_config, db)
        status_txt = "🟢 Включён" if cfg_r["enabled"] else "⏸ Выключен"
        await message.answer(
            "🔑 <b>Ретранслятор кодов Perplexity (!код → !per)</b>\n"
            f"Статус: {status_txt}\n"
            f"Чат поставщика ({html.escape(str(cfg_r['supplier_marketplace']))}): <code>{html.escape(str(cfg_r['supplier_chat_id'] or 'не задан'))}</code>\n"
            f"Команда поставщику: <code>{html.escape(str(cfg_r['supplier_command']))}</code>\n"
            f"Лот покупателя: <code>{html.escape(str(cfg_r['product_alias']))}</code>\n\n"
            "Настроить: <code>/perplexity 307779749 !per</code> или <code>/perplexity off</code>."
        )

    @router.callback_query(F.data == "autoreply:toggle")
    async def cb_autoreply_toggle(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        new_val = await asyncio.to_thread(set_auto_reply_enabled, db, config, not cur["enabled"])
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer("Автоответчик включён" if new_val else "Автоответчик выключен")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("autoreply:mode:"))
    async def cb_autoreply_mode(callback: CallbackQuery) -> None:
        want = callback.data.split(":", 2)[2]
        mode = await asyncio.to_thread(set_auto_reply_mode, db, want)
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer("Режим: Отошёл" if mode == "away" else "Режим: На месте")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:cooldown")
    async def cb_autoreply_cooldown(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        cycle = (15, 30, 60, 120)
        cur_min = int(cur["cooldown_min"])
        nxt = next((x for x in cycle if x > cur_min), cycle[0])
        await asyncio.to_thread(set_auto_reply_cooldown_min, db, nxt)
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer(f"Кулдаун: {nxt} мин")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:reset_texts")
    async def cb_autoreply_reset_texts(callback: CallbackQuery) -> None:
        await asyncio.to_thread(db.set_setting, "auto_reply_custom_greeting", "")
        await asyncio.to_thread(db.set_setting, "auto_reply_away_text", "")
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer("Тексты сброшены к стандартным")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:back")
    async def cb_autoreply_back(callback: CallbackQuery) -> None:
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer()
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:ai_toggle")
    async def cb_autoreply_ai_toggle(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        new_val = await asyncio.to_thread(set_auto_reply_ai_enabled, db, not cur["ai_enabled"])
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer("ИИ-автоответ включён" if new_val else "ИИ-автоответ выключен")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:night_toggle")
    async def cb_autoreply_night_toggle(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        new_val = await asyncio.to_thread(
            set_auto_reply_night_enabled, db, not cur["night_enabled"]
        )
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer("Ночной режим по расписанию включён" if new_val else "Ночной режим выключен")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:night_hours")
    async def cb_autoreply_night_hours(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        presets = ((0, 9), (1, 9), (23, 8), (23, 9))
        cur_pair = (int(cur["night_start_hour"]), int(cur["night_end_hour"]))
        nxt = presets[(presets.index(cur_pair) + 1) % len(presets)] if cur_pair in presets else presets[0]
        await asyncio.to_thread(set_auto_reply_night_hours, db, nxt[0], nxt[1])
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer(f"Ночь: {nxt[0]:02d}:00–{nxt[1]:02d}:00")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:ai_mode")
    async def cb_autoreply_ai_mode(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        order = ("hybrid", "draft", "auto")
        cur_mode = str(cur.get("ai_mode") or "hybrid")
        nxt = order[(order.index(cur_mode) + 1) % len(order)] if cur_mode in order else "hybrid"
        await asyncio.to_thread(set_auto_reply_ai_mode, db, nxt)
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer(f"Режим ИИ: {nxt}")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:stall_toggle")
    async def cb_autoreply_stall_toggle(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        new_val = await asyncio.to_thread(
            set_auto_reply_stall_enabled, db, not cur["stall_enabled"]
        )
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer("Удержание (тянуть время) включено" if new_val else "Удержание выключено")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:stall_delay")
    async def cb_autoreply_stall_delay(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        cycle = (1, 3, 5, 10)
        cur_min = int(cur.get("stall_delay_min", 3))
        nxt = next((x for x in cycle if x > cur_min), cycle[0])
        await asyncio.to_thread(set_auto_reply_stall_delay_min, db, nxt)
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer(f"Ожидание перед отбивкой: {nxt} мин")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:order_ai_toggle")
    async def cb_autoreply_order_ai_toggle(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        await asyncio.to_thread(set_auto_reply_order_ai_enabled, db, not cur["order_ai_enabled"])
        new_val = not cur["order_ai_enabled"]
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer("ИИ в чатах заказов включён" if new_val else "ИИ в чатах заказов выключен")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:im_here")
    async def cb_autoreply_im_here(callback: CallbackQuery) -> None:
        await asyncio.to_thread(record_admin_presence, db, force_persist=True)
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        if cur["mode"] == "away":
            await asyncio.to_thread(set_auto_reply_mode, db, "normal")
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer("🙋 Отлично, статус: На месте!")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:idle_min")
    async def cb_autoreply_idle_min(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        cycle = (5, 10, 15, 30, 60)
        cur_min = int(cur.get("presence_idle_min", 30))
        nxt = next((x for x in cycle if x > cur_min), cycle[0])
        await asyncio.to_thread(set_auto_reply_presence_idle_min, db, nxt)
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer(f"Порог тишины: {nxt} мин")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:presence_check_toggle")
    async def cb_autoreply_presence_check_toggle(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        new_val = await asyncio.to_thread(
            set_auto_reply_presence_check_enabled,
            db,
            not cur.get("presence_check_enabled", True),
        )
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer("Пинг «Ты тут?» включён" if new_val else "Пинг «Ты тут?» выключен")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "presence:here")
    async def cb_presence_here(callback: CallbackQuery) -> None:
        await asyncio.to_thread(record_admin_presence, db, force_persist=True)
        cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        if cur["mode"] == "away":
            await asyncio.to_thread(set_auto_reply_mode, db, "normal")
            cur = await asyncio.to_thread(get_auto_reply_settings, db, config)
        limit_m = int(cur.get("presence_idle_min", 30))
        await callback.answer("🙋 Отлично, ты на месте!")
        try:
            old_markup = getattr(callback.message, "reply_markup", None)
            kept_rows: list[list[InlineKeyboardButton]] = []
            if old_markup and getattr(old_markup, "inline_keyboard", None):
                for row in old_markup.inline_keyboard:
                    new_row = [
                        btn
                        for btn in row
                        if not str(getattr(btn, "callback_data", "") or "").startswith("presence:")
                    ]
                    if new_row:
                        kept_rows.append(new_row)
            old_html = getattr(callback.message, "html_text", None) or getattr(callback.message, "text", "") or ""
            is_ping_msg = "Ты ещё тут?" in old_html or "Включён режим «Отошёл»" in old_html
            if is_ping_msg:
                await callback.message.edit_text(
                    f"🙋 <b>Принял, ты на месте!</b>\nСтатус обновлён (порог тишины: <b>{limit_m} мин</b>).",
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[[InlineKeyboardButton(text="🤖 Автоответчик", callback_data="autoreply:back")]]
                    ),
                )
            elif old_html:
                await callback.message.edit_text(
                    f"{old_html}\n\n🙋 <i>Продавец на месте (активность подтверждена).</i>",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=kept_rows) if kept_rows else None,
                )
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "presence:away")
    async def cb_presence_away(callback: CallbackQuery) -> None:
        await asyncio.to_thread(set_auto_reply_mode, db, "away")
        await callback.answer("🌙 Включён режим «Отошёл»")
        try:
            await callback.message.edit_text(
                "🌙 <b>Включён режим «Отошёл».</b>\n"
                "Бот будет сразу мягко принимать вопросы и удерживать покупателей до твоего возвращения.",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="☀️ Я вернулся", callback_data="presence:here")],
                    ]
                ),
            )
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "presence:mute")
    async def cb_presence_mute(callback: CallbackQuery) -> None:
        await asyncio.to_thread(set_auto_reply_presence_check_enabled, db, False)
        await callback.answer("🔕 Пинг «Ты тут?» отключён")
        try:
            await callback.message.edit_text(
                "🔕 <b>Пинг «Ты тут?» отключён.</b>\nВключить обратно можно в /autoreply.",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="🤖 Автоответчик", callback_data="autoreply:back")],
                    ]
                ),
            )
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "autoreply:reset_ai_prompt")
    async def cb_autoreply_reset_ai_prompt(callback: CallbackQuery) -> None:
        await asyncio.to_thread(set_auto_reply_ai_prompt, db, "")
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await callback.answer("Дополнительный ИИ-промпт очищен")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("autoreply:edit:"))
    async def cb_autoreply_edit(callback: CallbackQuery, state: FSMContext) -> None:
        kind = callback.data.split(":", 2)[2]
        await callback.answer()
        if kind == "away":
            await state.set_state(AutoReplyEditStates.waiting_away_text)
            await callback.message.answer(
                "🌙 Отправьте новый текст для режима <b>«Отошёл»</b> (или /cancel):"
            )
        elif kind == "ai_prompt":
            await state.set_state(AutoReplyEditStates.waiting_ai_prompt)
            await callback.message.answer(
                "📝 Отправьте дополнительные инструкции для ИИ (добавятся к базовому промпту магазина "
                "«не пиши код, отвечай по проекту», или /cancel):"
            )
        else:
            await state.set_state(AutoReplyEditStates.waiting_greeting)
            await callback.message.answer(
                "✏️ Отправьте свой текст приветствия для общих вопросов до заказа (или /cancel):"
            )

    @router.message(AutoReplyEditStates.waiting_ai_prompt)
    async def msg_autoreply_ai_prompt(message: Message, state: FSMContext) -> None:
        txt = (message.text or "").strip()
        if not txt:
            await message.answer("Отправьте непустой текст или /cancel.")
            return
        await asyncio.to_thread(set_auto_reply_ai_prompt, db, txt)
        await state.clear()
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await message.answer(f"✅ Доп. промпт ИИ обновлён.\n\n{text}", reply_markup=kb)

    @router.message(AutoReplyEditStates.waiting_greeting)
    async def msg_autoreply_greeting(message: Message, state: FSMContext) -> None:
        txt = (message.text or "").strip()
        if not txt:
            await message.answer("Отправьте непустой текст или /cancel.")
            return
        await asyncio.to_thread(db.set_setting, "auto_reply_custom_greeting", txt)
        await state.clear()
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await message.answer(f"✅ Приветствие обновлено.\n\n{text}", reply_markup=kb)

    @router.message(AutoReplyEditStates.waiting_away_text)
    async def msg_autoreply_away(message: Message, state: FSMContext) -> None:
        txt = (message.text or "").strip()
        if not txt:
            await message.answer("Отправьте непустой текст или /cancel.")
            return
        await asyncio.to_thread(db.set_setting, "auto_reply_away_text", txt)
        await state.clear()
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await message.answer(f"✅ Текст «Отошёл» обновлён.\n\n{text}", reply_markup=kb)

    @router.callback_query(F.data == "autoreply:add_rule")
    async def cb_autoreply_add_rule(callback: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(AutoReplyEditStates.waiting_rule)
        await callback.answer()
        await callback.message.answer(
            "➕ Отправьте FAQ-правило в формате:\n"
            "<code>ключевое1, ключевое2 :: текст ответа</code>\n\n"
            "Например:\n"
            "<code>psn, playstation :: Пополнение PSN работает по коду, доставка за 2 минуты!</code>\n"
            "Для отмены отправьте /cancel."
        )

    @router.message(AutoReplyEditStates.waiting_rule)
    async def msg_autoreply_rule(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").strip()
        if "::" not in raw:
            await message.answer("Используйте разделитель <code>::</code> между ключевыми словами и ответом.")
            return
        left, right = raw.split("::", 1)
        keywords = [k.strip() for k in left.split(",") if k.strip()]
        reply_txt = right.strip()
        if not keywords or not reply_txt:
            await message.answer("Укажите хотя бы одно ключевое слово и непустой ответ (или /cancel).")
            return
        await asyncio.to_thread(add_custom_rule, db, keywords, reply_txt)
        await state.clear()
        text, kb = await asyncio.to_thread(_format_autoreply_panel, db, config)
        await message.answer(f"✅ FAQ-правило добавлено.\n\n{text}", reply_markup=kb)

    @router.callback_query(F.data == "autoreply:rules")
    async def cb_autoreply_rules(callback: CallbackQuery) -> None:
        st = await asyncio.to_thread(get_auto_reply_settings, db, config)
        rules = list(st["rules"])
        await callback.answer()
        if not rules:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="➕ Добавить правило", callback_data="autoreply:add_rule")],
                    [InlineKeyboardButton(text="⬅️ Назад", callback_data="autoreply:back")],
                ]
            )
            try:
                await callback.message.edit_text("📋 Свои FAQ-правила пока не добавлены.", reply_markup=kb)
            except TelegramBadRequest:
                pass
            return
        lines = ["📋 <b>Свои FAQ-правила:</b>\n"]
        rows: list[list[InlineKeyboardButton]] = []
        for idx, rule in enumerate(rules):
            kws = ", ".join(rule.get("keywords") or [])
            rep = str(rule.get("reply") or "")
            lines.append(f"{idx + 1}. <code>{html.escape(kws)}</code> → {html.escape(rep[:80])}")
            rows.append([InlineKeyboardButton(text=f"🗑 Удалить #{idx + 1}", callback_data=f"autoreply:del_rule:{idx}")])
        rows.append([InlineKeyboardButton(text="➕ Добавить", callback_data="autoreply:add_rule"), InlineKeyboardButton(text="⬅️ Назад", callback_data="autoreply:back")])
        try:
            await callback.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("autoreply:del_rule:"))
    async def cb_autoreply_del_rule(callback: CallbackQuery) -> None:
        try:
            idx = int(callback.data.split(":", 2)[2])
        except ValueError:
            await callback.answer("Неверный индекс", show_alert=True)
            return
        await asyncio.to_thread(delete_custom_rule, db, idx)
        await callback.answer("Правило удалено")
        await cb_autoreply_rules(callback)
