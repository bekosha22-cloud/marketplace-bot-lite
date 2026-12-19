#!/usr/bin/env python3
"""Telegram handlers for auto-dumping and confirmation reminders."""
from __future__ import annotations

import asyncio
import html
import math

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

from auto_dumping import (
    build_lot_rules,
    get_dumping_settings,
    run_dumping_cycle,
    set_dumping_setting,
    set_lot_override,
)
from config import Config
from confirm_reminder import (
    get_reminder_settings,
    run_confirm_reminder_cycle,
    set_reminder_setting,
)
from db import OrderDB
from funpay_listener import FunPayBridge
from playerok_listener import PlayerokBridge
from tg_views import (
    DumpingEditStates,
    _format_dumping_panel,
    _format_dumping_report,
    _format_reminder_panel,
    _format_reminder_report,
    join_lines_bounded,
)


def register_dumping_handlers(
    router: Router,
    *,
    db: OrderDB,
    config: Config,
    funpay_bridge: FunPayBridge,
    fp_bridges: dict[str, FunPayBridge],
    playerok_bridge: PlayerokBridge | None,
) -> None:
    @router.message(Command("dumping"))
    async def cmd_dumping(message: Message, state: FSMContext) -> None:
        await state.clear()
        parts = (message.text or "").split()
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg in ("on", "1", "вкл", "да"):
            await asyncio.to_thread(set_dumping_setting, db, "enabled", True)
        elif arg in ("off", "0", "выкл", "нет"):
            await asyncio.to_thread(set_dumping_setting, db, "enabled", False)
        elif arg in ("test", "dry", "dryrun"):
            await message.answer("🧪 Сканирую цены конкурентов (без изменений)...")
            fp_b = fp_bridges.get("funpay", funpay_bridge)
            report = await run_dumping_cycle(
                db, config, fp_b, playerok_bridge, dry_run=True, force=True
            )
            await message.answer(_format_dumping_report(report))
            return
        text, kb = await asyncio.to_thread(_format_dumping_panel, db, config)
        await message.answer(text, reply_markup=kb)

    @router.callback_query(F.data == "dmp:toggle")
    async def cb_dmp_toggle(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_dumping_settings, db)
        new_st = await asyncio.to_thread(
            set_dumping_setting, db, "enabled", not cur["enabled"]
        )
        text, kb = await asyncio.to_thread(_format_dumping_panel, db, config)
        await callback.answer("Автодемпинг включён" if new_st["enabled"] else "Автодемпинг выключен")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "dmp:toggle_plk")
    async def cb_dmp_toggle_plk(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_dumping_settings, db)
        new_st = await asyncio.to_thread(
            set_dumping_setting, db, "playerok_enabled", not cur["playerok_enabled"]
        )
        text, kb = await asyncio.to_thread(_format_dumping_panel, db, config)
        await callback.answer("Playerok включён" if new_st["playerok_enabled"] else "Playerok выключен")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "dmp:toggle_fp")
    async def cb_dmp_toggle_fp(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_dumping_settings, db)
        new_st = await asyncio.to_thread(
            set_dumping_setting, db, "funpay_enabled", not cur["funpay_enabled"]
        )
        text, kb = await asyncio.to_thread(_format_dumping_panel, db, config)
        await callback.answer("FunPay включён" if new_st["funpay_enabled"] else "FunPay выключен")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "dmp:toggle_raise")
    async def cb_dmp_toggle_raise(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_dumping_settings, db)
        new_st = await asyncio.to_thread(
            set_dumping_setting, db, "raise_back", not cur["raise_back"]
        )
        text, kb = await asyncio.to_thread(_format_dumping_panel, db, config)
        await callback.answer("Поднятие за рынком включено" if new_st["raise_back"] else "Только снижение")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("dmp:interval:"))
    async def cb_dmp_interval(callback: CallbackQuery) -> None:
        try:
            mins = int(callback.data.split(":", 2)[2])
        except ValueError:
            await callback.answer("Неверный интервал", show_alert=True)
            return
        new_st = await asyncio.to_thread(set_dumping_setting, db, "interval_min", mins)
        text, kb = await asyncio.to_thread(_format_dumping_panel, db, config)
        await callback.answer(f"Интервал: {new_st['interval_min']} мин")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("dmp:step:"))
    async def cb_dmp_step(callback: CallbackQuery) -> None:
        try:
            step = round(float(callback.data.split(":", 2)[2].replace(",", ".")), 2)
        except ValueError:
            await callback.answer("Неверный шаг", show_alert=True)
            return
        if not (0.01 <= step <= 10000):
            await callback.answer("Неверный шаг", show_alert=True)
            return
        new_st = await asyncio.to_thread(set_dumping_setting, db, "step_rub", step)
        text, kb = await asyncio.to_thread(_format_dumping_panel, db, config)
        await callback.answer(f"Шаг демпинга: -{float(new_st['step_rub']):g} ₽")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "dmp:custom_step")
    async def cb_dmp_custom_step(callback: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(DumpingEditStates.waiting_step)
        await callback.answer()
        await callback.message.answer(
            "✏️ Введите шаг демпинга в рублях (от <code>0.01</code> до <code>10000</code>, например <code>0.2</code>, <code>0.5</code>, <code>1</code> или <code>15</code>).\n"
            "Для отмены: /cancel"
        )

    @router.message(DumpingEditStates.waiting_step)
    async def msg_dmp_custom_step(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").strip().lstrip("-").replace(",", ".")
        try:
            val = round(float(raw), 2)
        except ValueError:
            await message.answer("Нужно число от <code>0.01</code> до <code>10000</code>, например <code>0.2</code> или <code>15</code>.")
            return
        if not (0.01 <= val <= 10000):
            await message.answer("Шаг должен быть от <code>0.01</code> до <code>10000</code> ₽.")
            return
        new_st = await asyncio.to_thread(set_dumping_setting, db, "step_rub", val)
        await state.clear()
        text, kb = await asyncio.to_thread(_format_dumping_panel, db, config)
        step_fmt = f"{float(new_st['step_rub']):g}"
        await message.answer(f"✅ Шаг демпинга установлен: <b>-{step_fmt} ₽</b>.\n\n{text}", reply_markup=kb)

    @router.callback_query(F.data.startswith("dmp:maxdrop:"))
    async def cb_dmp_maxdrop(callback: CallbackQuery) -> None:
        try:
            drop = int(callback.data.split(":", 2)[2])
        except ValueError:
            await callback.answer("Неверный лимит сброса", show_alert=True)
            return
        new_st = await asyncio.to_thread(set_dumping_setting, db, "max_drop_rub", drop)
        text, kb = await asyncio.to_thread(_format_dumping_panel, db, config)
        lbl = f"-{new_st['max_drop_rub']} ₽/цикл" if new_st["max_drop_rub"] > 0 else "сразу (без лимита)"
        await callback.answer(f"Сброс за цикл: {lbl}")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "dmp:dryrun")
    async def cb_dmp_dryrun(callback: CallbackQuery) -> None:
        await callback.answer("Сканирую конкурентов...")
        fp_b = fp_bridges.get("funpay", funpay_bridge)
        report = await run_dumping_cycle(
            db, config, fp_b, playerok_bridge, dry_run=True, force=True
        )
        await callback.message.answer(_format_dumping_report(report))

    @router.callback_query(F.data == "dmp:run_now")
    async def cb_dmp_run_now(callback: CallbackQuery) -> None:
        await callback.answer("Обновляю цены...")
        fp_b = fp_bridges.get("funpay", funpay_bridge)
        report = await run_dumping_cycle(
            db, config, fp_b, playerok_bridge, dry_run=False, force=True
        )
        await callback.message.answer(_format_dumping_report(report))

    @router.callback_query(F.data == "dmp:back")
    async def cb_dmp_back(callback: CallbackQuery) -> None:
        text, kb = await asyncio.to_thread(_format_dumping_panel, db, config)
        await callback.answer()
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    def _short_mkt(market: str) -> str:
        return "p" if market == "playerok" else "f"

    def _expand_mkt(code: str) -> str:
        return "playerok" if code in ("p", "playerok") else "funpay"

    @router.callback_query((F.data == "dmp:lots") | F.data.startswith("dmp:lots:"))
    async def cb_dmp_lots(callback: CallbackQuery) -> None:
        page = 0
        if callback.data.startswith("dmp:lots:"):
            try:
                page = int(callback.data.split(":", 2)[2])
            except ValueError:
                page = 0
        rules = await asyncio.to_thread(build_lot_rules, db, config)
        await callback.answer()
        if not rules:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="dmp:back")]]
            )
            try:
                await callback.message.edit_text("Активные правила для лотов не найдены.", reply_markup=kb)
            except TelegramBadRequest:
                pass
            return
        per_page = 15
        total_pages = max(1, (len(rules) + per_page - 1) // per_page)
        cur_page = max(0, min(page, total_pages - 1))
        page_rules = rules[cur_page * per_page : (cur_page + 1) * per_page]
        title = "📋 <b>Пороги цен по лотам:</b>"
        if total_pages > 1:
            title += f" <i>(стр. {cur_page + 1}/{total_pages})</i>"
        lines = [title + "\n"]
        rows: list[list[InlineKeyboardButton]] = []
        for rule in page_rules:
            mkt = "PLK" if rule["marketplace"] == "playerok" else "FP"
            mark = "🟢" if rule.get("enabled", True) else "⏸"
            lines.append(
                f"{mark} <b>[{mkt}]</b> {html.escape(rule['name'])}: "
                f"<b>{rule['min_price_rub']}–{rule['max_price_rub']} ₽</b>"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{mark} [{mkt}] {rule['name'][:26]} ({rule['min_price_rub']}–{rule['max_price_rub']}₽)",
                        callback_data=f"dmp:l:{_short_mkt(rule['marketplace'])}:{rule['alias']}",
                    )
                ]
            )
        if total_pages > 1:
            nav_row: list[InlineKeyboardButton] = []
            if cur_page > 0:
                nav_row.append(InlineKeyboardButton(text="◀️", callback_data=f"dmp:lots:{cur_page - 1}"))
            if cur_page + 1 < total_pages:
                nav_row.append(InlineKeyboardButton(text="▶️", callback_data=f"dmp:lots:{cur_page + 1}"))
            if nav_row:
                rows.append(nav_row)
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="dmp:back")])
        try:
            await callback.message.edit_text(
                join_lines_bounded(lines, 3900),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            )
        except TelegramBadRequest:
            pass

    def _render_lot_detail(market: str, alias: str) -> tuple[str, InlineKeyboardMarkup] | None:
        rules = build_lot_rules(db, config)
        rule = next(
            (r for r in rules if r["marketplace"] == market and r["alias"] == alias),
            None,
        )
        if rule is None:
            return None
        mkt_lbl = "Playerok" if market == "playerok" else "FunPay (на руки)"
        en = bool(rule.get("enabled", True))
        kws = ", ".join(rule["match_keywords"][:5]) or "—"
        excl = ", ".join(rule["exclude_keywords"][:5]) or "—"
        m_code = _short_mkt(market)
        text = (
            f"⚙️ <b>{html.escape(rule['name'])}</b>\n"
            f"Площадка: <b>{mkt_lbl}</b> | Alias: <code>{html.escape(alias)}</code>\n"
            f"Статус демпинга: <b>{'🟢 Вкл' if en else '⏸ Выкл'}</b>\n"
            f"Коридор цены: <b>{rule['min_price_rub']} – {rule['max_price_rub']} ₽</b> (база: {rule['target_price_rub']} ₽)\n"
            f"Фильтр (+): <code>{html.escape(kws)}</code>\n"
            f"Исключения (-): <code>{html.escape(excl)}</code>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="⏸ Выкл для лота" if en else "🟢 Вкл для лота",
                        callback_data=f"dmp:lt:{m_code}:{alias}",
                    ),
                    InlineKeyboardButton(
                        text="✏️ Мин / Макс",
                        callback_data=f"dmp:ll:{m_code}:{alias}",
                    ),
                ],
                [InlineKeyboardButton(text="⬅️ К списку лотов", callback_data="dmp:lots")],
            ]
        )
        return text, kb

    @router.callback_query(F.data.startswith("dmp:lot:") | F.data.startswith("dmp:l:"))
    async def cb_dmp_lot_detail(callback: CallbackQuery) -> None:
        parts = callback.data.split(":", 3)
        if len(parts) < 4:
            await callback.answer("Неверный формат", show_alert=True)
            return
        _, _, market_raw, alias = parts
        market = _expand_mkt(market_raw)
        rendered = await asyncio.to_thread(_render_lot_detail, market, alias)
        if rendered is None:
            await callback.answer("Лот не найден", show_alert=True)
            return
        text, kb = rendered
        await callback.answer()
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("dmp:lot_toggle:") | F.data.startswith("dmp:lt:"))
    async def cb_dmp_lot_toggle(callback: CallbackQuery) -> None:
        parts = callback.data.split(":", 3)
        if len(parts) < 4:
            await callback.answer("Неверный формат", show_alert=True)
            return
        _, _, market_raw, alias = parts
        market = _expand_mkt(market_raw)
        rules = await asyncio.to_thread(build_lot_rules, db, config)
        rule = next((r for r in rules if r["marketplace"] == market and r["alias"] == alias), None)
        if rule is None:
            await callback.answer("Лот не найден", show_alert=True)
            return
        new_en = not bool(rule.get("enabled", True))
        await asyncio.to_thread(set_lot_override, db, market, alias, {"enabled": new_en})
        await callback.answer("Включено для лота" if new_en else "Выключено для лота")
        rendered = await asyncio.to_thread(_render_lot_detail, market, alias)
        if rendered is not None:
            text, kb = rendered
            try:
                await callback.message.edit_text(text, reply_markup=kb)
            except TelegramBadRequest:
                pass

    @router.callback_query(F.data.startswith("dmp:lot_limits:") | F.data.startswith("dmp:ll:"))
    async def cb_dmp_lot_limits(callback: CallbackQuery, state: FSMContext) -> None:
        parts = callback.data.split(":", 3)
        if len(parts) < 4:
            await callback.answer("Неверный формат", show_alert=True)
            return
        _, _, market_raw, alias = parts
        market = _expand_mkt(market_raw)
        await state.set_state(DumpingEditStates.waiting_limits)
        await state.update_data(dmp_market=market, dmp_alias=alias)
        await callback.answer()
        await callback.message.answer(
            f"✏️ Отправьте новый коридор <b>мин макс</b> в рублях для <code>{html.escape(alias)}</code> ({html.escape(market)}).\n"
            "Например: <code>340 520</code>\nДля отмены: /cancel"
        )

    @router.message(DumpingEditStates.waiting_limits)
    async def msg_dmp_lot_limits(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").strip().replace(",", ".")
        nums = raw.split()
        if len(nums) != 2:
            await message.answer("Укажите два числа через пробел: <code>мин макс</code>, например <code>340 520</code>.")
            return
        try:
            min_p = float(nums[0])
            max_p = float(nums[1])
        except ValueError:
            await message.answer("Нужны числовые значения, например <code>340 520</code>.")
            return
        if not (math.isfinite(min_p) and math.isfinite(max_p) and 0 < min_p <= max_p):
            await message.answer("Минимум должен быть > 0, а максимум >= минимума.")
            return
        data = await state.get_data()
        market = str(data.get("dmp_market") or "playerok")
        alias = str(data.get("dmp_alias") or "")
        if market == "playerok":
            min_p = max(90.0, float(int(round(min_p))))
            max_p = max(min_p, float(int(round(max_p))))
        await asyncio.to_thread(
            set_lot_override,
            db,
            market,
            alias,
            {"min_price_rub": min_p, "max_price_rub": max_p},
        )
        await state.clear()
        rendered = await asyncio.to_thread(_render_lot_detail, market, alias)
        if rendered is not None:
            text, kb = rendered
            await message.answer(f"✅ Пороги обновлены.\n\n{text}", reply_markup=kb)
        else:
            await message.answer("✅ Пороги обновлены.")

    @router.message(Command("remind"))
    async def cmd_remind(message: Message, state: FSMContext) -> None:
        await state.clear()
        parts = (message.text or "").split()
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg in ("on", "1", "вкл", "да"):
            await asyncio.to_thread(set_reminder_setting, db, "enabled", True)
        elif arg in ("off", "0", "выкл", "нет"):
            await asyncio.to_thread(set_reminder_setting, db, "enabled", False)
        text, kb = await asyncio.to_thread(_format_reminder_panel, db)
        await message.answer(text, reply_markup=kb)

    @router.callback_query(F.data == "rem:toggle")
    async def cb_rem_toggle(callback: CallbackQuery) -> None:
        cur = await asyncio.to_thread(get_reminder_settings, db)
        new_st = await asyncio.to_thread(set_reminder_setting, db, "enabled", not cur["enabled"])
        text, kb = await asyncio.to_thread(_format_reminder_panel, db)
        await callback.answer("Авто-напоминание включено" if new_st["enabled"] else "Авто-напоминание выключено")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("rem:first:"))
    async def cb_rem_first(callback: CallbackQuery) -> None:
        try:
            mins = int(callback.data.split(":", 2)[2])
        except ValueError:
            await callback.answer("Неверное время", show_alert=True)
            return
        new_st = await asyncio.to_thread(set_reminder_setting, db, "first_min", mins)
        text, kb = await asyncio.to_thread(_format_reminder_panel, db)
        await callback.answer(f"Первое напоминание через {new_st['first_min']} мин")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data.startswith("rem:max:"))
    async def cb_rem_max(callback: CallbackQuery) -> None:
        try:
            cnt = int(callback.data.split(":", 2)[2])
        except ValueError:
            await callback.answer("Неверное число", show_alert=True)
            return
        new_st = await asyncio.to_thread(set_reminder_setting, db, "max_count", cnt)
        text, kb = await asyncio.to_thread(_format_reminder_panel, db)
        await callback.answer(f"Макс. напоминаний: {new_st['max_count']}")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.callback_query(F.data == "rem:dryrun")
    async def cb_rem_dryrun(callback: CallbackQuery) -> None:
        await callback.answer("Проверяю выданные заказы...")
        fp_b = fp_bridges.get("funpay", funpay_bridge)
        report = await run_confirm_reminder_cycle(
            db,
            config,
            fp_b,
            playerok_bridge,
            funpay_bridges=fp_bridges,
            dry_run=True,
        )
        await callback.message.answer(_format_reminder_report(report))
