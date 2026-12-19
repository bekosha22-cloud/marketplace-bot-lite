#!/usr/bin/env python3
"""Sleep mode, budget, marketplace keys, stats, and mode handlers."""
from __future__ import annotations

import asyncio
import html
import logging
import math
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from auto_reply import SELLER_ACTIVE_NIGHT_SUPPRESS_MIN, is_night_window_active
from config import ENV_FILE, Config
from db import DEFAULT_DB_PATH, OrderDB, parse_manual_budget
from error_alerts import redact_sensitive
from funpay_listener import FunPayBridge
from order_service import OrderService
from playerok_listener import PlayerokBridge
from tg_views import _format_analytics_view, _format_mode_view, _format_stats_view

logger = logging.getLogger(__name__)


def get_manual_budget_usd(db: OrderDB) -> float | None:
    return parse_manual_budget(db.get_setting("manual_budget_usd"))


def set_manual_budget_usd(db: OrderDB, amount: float | None) -> None:
    if amount is not None and not math.isfinite(amount):
        raise ValueError("Budget must be finite")
    db.set_setting(
        "manual_budget_usd",
        "" if amount is None else f"{max(0.0, float(amount)):.2f}",
    )


def normalize_sleep_level(raw: str | bool | None) -> str:
    if isinstance(raw, bool):
        return "full" if raw else "off"
    val = str(raw or "").strip().lower()
    if val in ("eco", "soft", "gentle", "light", "щадящий", "мягкий"):
        return "eco"
    if val in ("1", "true", "on", "yes", "да", "full", "полный"):
        return "full"
    return "off"


def get_sleep_level(db: OrderDB) -> str:
    return normalize_sleep_level(db.get_setting("bot_sleep_mode"))


def set_sleep_level_setting(db: OrderDB, level: str) -> str:
    norm = normalize_sleep_level(level)
    stored = "1" if norm == "full" else ("eco" if norm == "eco" else "0")
    db.set_setting("bot_sleep_mode", stored)
    return norm


def get_sleep_mode(db: OrderDB) -> bool:
    return get_sleep_level(db) == "full"


def set_sleep_mode_setting(db: OrderDB, enabled: bool) -> None:
    set_sleep_level_setting(db, "full" if enabled else "off")


def get_auto_eco_settings(db: OrderDB, config: Config) -> dict[str, Any]:
    raw_en = (db.get_setting("bot_auto_eco_enabled") or "").strip().lower()
    enabled = True if not raw_en else raw_en in ("1", "true", "yes", "on", "да")

    def _int_pref(key: str, fallback_key: str | None, default: int, lo: int, hi: int) -> int:
        raw = (db.get_setting(key) or "").strip()
        if not raw and fallback_key:
            raw = (db.get_setting(fallback_key) or "").strip()
        if not raw:
            return default
        try:
            return max(lo, min(hi, int(float(raw))))
        except ValueError:
            return default

    start_hour = _int_pref("bot_auto_eco_start_hour", "auto_reply_night_start_hour", 0, 0, 23)
    end_hour = _int_pref("bot_auto_eco_end_hour", "auto_reply_night_end_hour", 9, 0, 23)
    idle_min = _int_pref("bot_auto_eco_idle_min", None, SELLER_ACTIVE_NIGHT_SUPPRESS_MIN, 5, 240)
    tz_offset = _int_pref(
        "auto_reply_tz_offset_hours",
        None,
        int(getattr(config, "auto_reply_tz_offset_hours", 5) or 5),
        -12,
        14,
    )
    auto_active = (db.get_setting("bot_sleep_auto_active") or "").strip() == "1"
    return {
        "enabled": enabled,
        "start_hour": start_hour,
        "end_hour": end_hour,
        "idle_min": idle_min,
        "tz_offset_hours": tz_offset,
        "auto_active": auto_active,
    }


def set_auto_eco_enabled(db: OrderDB, enabled: bool) -> bool:
    want = bool(enabled)
    db.set_setting("bot_auto_eco_enabled", "1" if want else "0")
    return want


def set_auto_eco_hours(db: OrderDB, start_hour: int, end_hour: int) -> tuple[int, int]:
    s_hr = max(0, min(23, int(start_hour)))
    e_hr = max(0, min(23, int(end_hour)))
    db.set_setting("bot_auto_eco_start_hour", str(s_hr))
    db.set_setting("bot_auto_eco_end_hour", str(e_hr))
    return s_hr, e_hr


def _apply_sleep_level_to_bridges(fp_bridges: dict[str, FunPayBridge], level: str) -> None:
    for fp_b in fp_bridges.values():
        setter_lvl = getattr(fp_b, "set_sleep_level", None)
        if callable(setter_lvl):
            setter_lvl(level)
            continue
        setter = getattr(fp_b, "set_sleep_mode", None)
        if callable(setter):
            setter(level == "full")


def evaluate_auto_eco_sleep(
    db: OrderDB,
    config: Config,
    fp_bridges: dict[str, FunPayBridge],
    *,
    now_ts: float | None = None,
) -> str | None:
    """Auto-toggle gentle eco sleep during night window when seller is idle, and wake up on morning/activity."""
    cur_level = get_sleep_level(db)
    if cur_level == "full":
        return None
    eco_cfg = get_auto_eco_settings(db, config)
    ts = float(now_ts if now_ts is not None else time.time())
    in_window = is_night_window_active(
        ts,
        start_hour=eco_cfg["start_hour"],
        end_hour=eco_cfg["end_hour"],
        tz_offset_hours=eco_cfg["tz_offset_hours"],
    )
    last_seller = float(db.get_last_seller_activity_at() or 0.0)
    seller_active = (
        last_seller > 0.0 and 0.0 <= (ts - last_seller) < (float(eco_cfg["idle_min"]) * 60.0)
    )
    should_eco = bool(eco_cfg["enabled"] and in_window and not seller_active)

    if should_eco and cur_level == "off":
        set_sleep_level_setting(db, "eco")
        db.set_setting("bot_sleep_auto_active", "1")
        _apply_sleep_level_to_bridges(fp_bridges, "eco")
        return "eco"
    if not should_eco and cur_level == "eco" and eco_cfg["auto_active"]:
        set_sleep_level_setting(db, "off")
        db.set_setting("bot_sleep_auto_active", "0")
        _apply_sleep_level_to_bridges(fp_bridges, "off")
        return "off"
    return None


_ENV_LOCK = threading.Lock()


def _is_single_line(value: str) -> bool:
    return bool(value) and value.splitlines() == [value] and "\x00" not in value


def _persist_env_value(key: str, value: str, env_path: Path = ENV_FILE) -> None:
    """Serialize local updates and replace only after a complete write."""
    if not key.isascii() or not key.isidentifier() or not _is_single_line(value):
        raise ValueError("Invalid environment entry")
    with _ENV_LOCK:
        if not env_path.exists():
            return
        original = env_path.read_bytes()
        encoding = "utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8"
        newline = "\r\n" if b"\r\n" in original else "\n"
        lines = original.decode(encoding).splitlines()
        replaced = False
        for i, line in enumerate(lines):
            name, sep, _ = line.partition("=")
            if sep and name.strip() == key:
                lines[i] = f"{key}={value}"
                replaced = True
        if not replaced:
            lines.append(f"{key}={value}")
        data = (newline.join(lines) + newline).encode(encoding)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=env_path.parent, prefix=".env.", delete=False) as f:
                temp_path = Path(f.name)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, env_path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)


async def _sync_env_setting(message: Message, db: OrderDB, key: str, value: str) -> None:
    if os.path.abspath(str(db.db_path)) != os.path.abspath(str(DEFAULT_DB_PATH)):
        return
    try:
        await asyncio.to_thread(_persist_env_value, key, value)
    except (OSError, ValueError) as exc:
        logger.warning("Could not sync settings to .env (%s)", type(exc).__name__)
        await message.answer("Настройка сохранена в базе, но файл .env обновить не удалось. Проверьте доступ к файлу.")


def register_settings_handlers(
    router: Router,
    *,
    db: OrderDB,
    config: Config,
    products: list[dict[str, Any]],
    service: OrderService,
    funpay_bridge: FunPayBridge,
    fp_bridges: dict[str, FunPayBridge],
    playerok_bridge: PlayerokBridge | None,
    afk_service: Any | None = None,
) -> None:
    @router.message(Command("prices"))
    async def cmd_prices(message: Message) -> None:
        wait_msg = await message.answer("Запрашиваю актуальные цены в SHOP2TOPUP...")
        try:
            rows = await asyncio.to_thread(service.get_prices_report)
        except Exception as exc:
            await wait_msg.edit_text(
                f"⚠️ Не удалось получить цены SHOP2TOPUP: <code>{html.escape(str(exc))}</code>"
            )
            return
        lines = [f"Курс: {config.usdt_rub_rate:.2f} ₽/USDT | Вывод: {config.withdraw_batch_rub:.0f} ₽\n"]
        for r in rows:
            if r.get("error"):
                lines.append(f"{r['alias']}: ошибка — {r['error']}")
            else:
                lines.append(
                    f"{r['alias']:14} | ${r['cost_usd']:5.2f} ({r['cost_rub']:4.0f}₽) | "
                    f"FP+25%: {r['rec_fp_rub']:4.0f}₽ | "
                    f"FP {r['fp_profit_rub']:+.0f}₽ | PLK {r['plk_profit_rub']:+.0f}₽"
                )
        body = html.escape("\n".join(lines))
        await wait_msg.edit_text(f"<pre>{body}</pre>")

    @router.message(Command("stats"))
    async def cmd_stats(message: Message) -> None:
        text, kb = await asyncio.to_thread(_format_stats_view, db, config, "today")
        await message.answer(text, reply_markup=kb)

    @router.callback_query(F.data.startswith("stats:"))
    async def cb_stats_period(callback: CallbackQuery) -> None:
        period = callback.data.split(":", 1)[1]
        text, kb = await asyncio.to_thread(_format_stats_view, db, config, period)
        await callback.answer("Обновлено")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.message(Command("analytics"))
    async def cmd_analytics(message: Message) -> None:
        text, kb = await asyncio.to_thread(
            _format_analytics_view, db, config, afk_service, tab="overview", period="7d"
        )
        await message.answer(text, reply_markup=kb)

    @router.callback_query(F.data.startswith("analytics:"))
    async def cb_analytics(callback: CallbackQuery) -> None:
        parts = callback.data.split(":")
        tab = parts[1] if len(parts) > 1 else "overview"
        period = parts[2] if len(parts) > 2 else "7d"
        text, kb = await asyncio.to_thread(
            _format_analytics_view, db, config, afk_service, tab=tab, period=period
        )
        await callback.answer("Обновлено")
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass

    @router.message(Command("history"))
    async def cmd_history(message: Message) -> None:
        summary = await asyncio.to_thread(db.summary)
        recent = await asyncio.to_thread(db.recent_financial_events, 12)
        lines = [
            "<b>История продаж (все каналы)</b>",
            f"Продаж (успешных): <b>{int(summary.get('total_sales_count') or 0)}</b> | Возвратов: <b>{int(summary.get('refunded_count') or 0)}</b>",
            f"Оборот: <b>{float(summary.get('total_sales_rub') or 0):.0f} ₽</b> → К выводу: <b>{float(summary.get('total_net_payout_rub') or 0):.0f} ₽</b>",
            f"Себестоимость: <b>{float(summary.get('total_cost_rub') or 0):.0f} ₽</b> (закупки USD: <b>${float(summary.get('total_spent_usd') or 0):.2f}</b>)",
            f"Чистая прибыль: <b>{float(summary.get('total_profit_rub') or 0):+.1f} ₽</b>",
            "",
        ]
        for row in recent:
            lines.append(
                f"• <code>{html.escape(str(row['created_at'])[:16])}</code> | "
                f"{html.escape(str(row['marketplace']))} | "
                f"<b>{html.escape(str(row['status']))}</b> | "
                f"{html.escape(str(row['item_name']))} | "
                f"{float(row.get('sale_price_rub') or 0):.0f}₽ → PnL <b>{float(row.get('profit_rub') or 0):+.0f} ₽</b> | "
                f"ref=<code>{html.escape(str(row.get('external_ref') or '—'))}</code>"
            )
        await message.answer("\n".join(lines))

    @router.message(Command("mode"))
    async def cmd_mode(message: Message) -> None:
        text, kb = _format_mode_view(config.dry_run)
        await message.answer(text, reply_markup=kb)

    @router.callback_query(F.data == "mode:ask_live")
    async def cb_mode_ask_live(callback: CallbackQuery) -> None:
        await callback.answer()
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="⚠️ Да, включить LIVE", callback_data="mode:live_confirm")],
                [InlineKeyboardButton(text="Отмена", callback_data="mode:cancel")],
            ]
        )
        await callback.message.edit_text(
            "Вы уверены, что хотите переключиться в <b>🔴 LIVE</b>?\n"
            "После подтверждения карточки заказов будут списывать реальный баланс SHOP2TOPUP.",
            reply_markup=kb,
        )

    @router.callback_query(F.data == "mode:live_confirm")
    async def cb_mode_live_confirm(callback: CallbackQuery) -> None:
        config.dry_run = False
        await asyncio.to_thread(db.set_setting, "dry_run", "false")
        text, kb = _format_mode_view(config.dry_run)
        await callback.answer("Режим LIVE включён")
        await callback.message.edit_text(text, reply_markup=kb)

    @router.callback_query(F.data.in_({"mode:dry", "mode:cancel"}))
    async def cb_mode_dry(callback: CallbackQuery) -> None:
        if callback.data == "mode:dry":
            config.dry_run = True
            await asyncio.to_thread(db.set_setting, "dry_run", "true")
            await callback.answer("Включён DRY_RUN")
        else:
            await callback.answer("Отменено")
        text, kb = _format_mode_view(config.dry_run)
        await callback.message.edit_text(text, reply_markup=kb)

    async def _run_raise_all_accounts() -> list[str]:
        connected = [fp_b for fp_b in fp_bridges.values() if fp_b.is_connected]
        if not connected:
            return []
        lines: list[str] = ["<b>📈 Результат поднятия лотов FunPay:</b>"]
        for fp_b in connected:
            acc_title = html.escape(fp_b.username or fp_b.marketplace_id)
            results = await fp_b.raise_all_lots(
                force=True,
                default_interval_s=config.funpay_auto_raise_interval_min * 60.0,
            )
            lines.append(f"\n<b>Аккаунт {acc_title}:</b>")
            if not results:
                lines.append("• Активные лоты не найдены.")
                continue
            for r in results:
                cname = html.escape(str(r["category_name"]))
                st = r["status"]
                if st == "raised":
                    lines.append(f"✅ <b>{cname}</b> — поднято")
                elif st == "cooldown":
                    lines.append(f"⏳ <b>{cname}</b> — кд ~{int(r.get('wait_s') or 0)} сек")
                else:
                    lines.append(f"⚠️ <b>{cname}</b> — <code>{html.escape(str(r.get('error') or st))}</code>")
        return lines

    @router.message(Command("ranks"))
    async def cmd_ranks(message: Message) -> None:
        for bridge in fp_bridges.values():
            history = getattr(bridge, "rank_history", None)
            if not history or not history.data:
                await message.answer("Позиции FunPay появятся после первой проверки автоподнятия.")
                continue
            chunk = str(bridge.username or bridge.marketplace_id)
            for line in list(history.lines()):
                if len(chunk) + len(line) > 3600:
                    await message.answer(chunk, parse_mode=None)
                    chunk = ""
                chunk += "\n" + line
            await message.answer(chunk, parse_mode=None)

    @router.message(Command("raise"))
    async def cmd_raise_lots(message: Message) -> None:
        if not any(fp_b.is_connected for fp_b in fp_bridges.values()):
            await message.answer("⚠️ FunPay сейчас не подключён.")
            return
        wait_msg = await message.answer("📈 Поднимаю лоты на FunPay...")
        lines = await _run_raise_all_accounts()
        await wait_msg.edit_text("\n".join(lines) if lines else "Активные лоты на FunPay не найдены.")

    @router.message(Command("set_funpay_key", "fp_key", "set_funpay_token", "fp_token"))
    async def cmd_set_funpay_key(message: Message) -> None:
        raw_text = message.text or ""
        try:
            await message.delete()
        except Exception as exc:
            logger.warning("Could not delete a sensitive Telegram command (%s)", type(exc).__name__)
            await message.answer("Не удалось удалить команду с секретными данными. Удалите её из чата вручную.")
        parts = raw_text.split(maxsplit=1)
        raw_key = parts[1].strip() if len(parts) > 1 else ""
        if not _is_single_line(raw_key):
            await message.answer(
                "Отправьте команду с новым ключом:\n"
                "<code>/set_funpay_key &lt;новый_golden_key&gt;</code>\n\n"
                "Сообщение с ключом удаляется из чата автоматически."
            )
            return

        res = await funpay_bridge.update_golden_key(raw_key)
        if res.get("ok"):
            await asyncio.to_thread(service.db.set_setting, "funpay_golden_key", raw_key)
            config.funpay_golden_key = raw_key
            await _sync_env_setting(message, service.db, "FUNPAY_GOLDEN_KEY", raw_key)
            uname = html.escape(str(res.get("username") or "аккаунт"))
            uid = html.escape(str(res.get("account_id") or "?"))
            await message.answer(
                f"✅ <b>FunPay ключ обновлён и проверен!</b>\n"
                f"Аккаунт: <code>{uname}</code> (id=<code>{uid}</code>)\n"
                "Сессия переподключается без перезапуска бота."
            )
        else:
            err = html.escape(redact_sensitive(str(res.get("error") or "неизвестная ошибка")))
            await message.answer(
                f"❌ <b>Новый ключ не прошёл проверку FunPay:</b> <code>{err}</code>\n"
                "Текущая сессия не изменена."
            )

    @router.message(Command("set_playerok_token", "plk_token", "set_playerok_key", "playerok_token"))
    async def cmd_set_playerok_token(message: Message) -> None:
        raw_text = message.text or ""
        try:
            await message.delete()
        except Exception as exc:
            logger.warning("Could not delete a sensitive Telegram command (%s)", type(exc).__name__)
            await message.answer("Не удалось удалить команду с секретными данными. Удалите её из чата вручную.")
        if playerok_bridge is None:
            await message.answer("Playerok мост не инициализирован.")
            return
        parts = raw_text.split(maxsplit=1)
        raw_token = parts[1].strip() if len(parts) > 1 else ""
        if not _is_single_line(raw_token):
            await message.answer(
                "Отправьте команду с новым cookie <code>token</code> Playerok:\n"
                "<code>/set_playerok_token &lt;новый_токен&gt;</code>\n\n"
                "Сообщение с токеном удаляется из чата автоматически."
            )
            return

        res = await playerok_bridge.update_token(raw_token)
        if res.get("ok"):
            await asyncio.to_thread(service.db.set_setting, "playerok_token", raw_token)
            config.playerok_token = raw_token
            await _sync_env_setting(message, service.db, "PLAYEROK_TOKEN", raw_token)
            uname = html.escape(str(res.get("username") or "аккаунт"))
            uid = html.escape(str(res.get("account_id") or "?"))
            await message.answer(
                f"✅ <b>Токен Playerok обновлён и проверен!</b>\n"
                f"Аккаунт: <code>{uname}</code> (id=<code>{uid}</code>)\n"
                "Сессия переподключается без перезапуска бота."
            )
        else:
            err = html.escape(redact_sensitive(str(res.get("error") or "неизвестная ошибка")))
            await message.answer(
                f"❌ <b>Новый токен не прошёл проверку Playerok:</b> <code>{err}</code>\n"
                "Текущая сессия не изменена."
            )

    @router.message(Command("budget", "balance"))
    async def cmd_budget(message: Message) -> None:
        parts = (message.text or "").split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        if not arg:
            budget = await asyncio.to_thread(get_manual_budget_usd, db)
            lines = [
                f"💵 <b>Ручной бюджет:</b> <code>${budget:.2f}</code>"
                if budget is not None
                else "💵 <b>Ручной бюджет:</b> ⏸ выключен"
            ]
            for prod in products:
                if prod.get("enabled") is False:
                    continue
                cost = float(prod.get("manual_cost_usd") or 0.0)
                if budget is None:
                    mark = "⚪️"
                elif cost <= budget + 1e-6:
                    mark = "✅"
                else:
                    mark = "🚫"
                lines.append(
                    f"{mark} <code>{html.escape(str(prod['alias']))}</code> — <b>${cost:.2f}</b> ({html.escape(str(prod.get('name') or ''))})"
                )
            lines.append("\nКоманды: <code>/budget 10</code> | <code>/budget off</code>")
            await message.answer("\n".join(lines))
            return

        if arg.lower() in ("off", "выкл", "none", "0ff"):
            await asyncio.to_thread(set_manual_budget_usd, db, None)
            await message.answer("⏸ Контроль ручного бюджета отключён.")
            return

        try:
            new_val = round(float(arg.replace(",", ".")), 2)
            if not math.isfinite(new_val):
                raise ValueError
        except ValueError:
            await message.answer("❌ Укажите сумму числом или <code>off</code>. Пример: <code>/budget 10</code>")
            return

        if new_val < 0:
            await message.answer("❌ Бюджет не может быть отрицательным.")
            return

        await asyncio.to_thread(set_manual_budget_usd, db, new_val)
        await message.answer(f"✅ Ручной бюджет установлен: <b>${new_val:.2f}</b>")

    async def _apply_sleep_mode(target: str | bool, *, auto_active: bool = False) -> str:
        level = normalize_sleep_level(target)
        await asyncio.to_thread(set_sleep_level_setting, db, level)
        await asyncio.to_thread(db.set_setting, "bot_sleep_auto_active", "1" if (level == "eco" and auto_active) else "0")
        _apply_sleep_level_to_bridges(fp_bridges, level)
        if level == "full":
            return (
                "💤 <b>Спящий режим включён (полный).</b>\n"
                "Опрос и автоподнятие FunPay полностью остановлены — нагрузка на ПК и сеть минимальная (~0%).\n"
                "Telegram остаётся на связи: чтобы вернуть работу, нажмите /wake или /sleep off."
            )
        if level == "eco":
            return (
                "🌿 <b>Щадящий спящий режим включён.</b>\n"
                "FunPay остаётся на связи с редким опросом (25 сек), АФК-автовыдача и ночной ИИ работают, "
                "а автодемпинг, автоподнятие и напоминания поставлены на паузу.\n"
                "Вернуть обычный режим: /wake или /sleep off."
            )
        return (
            "☀️ <b>Бот проснулся!</b>\n"
            "Обычный опрос FunPay (5 сек), автоподнятие и фоновые задачи возобновлены."
        )

    @router.message(Command("sleep"))
    async def cmd_sleep(message: Message) -> None:
        parts = (message.text or "").split(maxsplit=2)
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if arg in ("eco", "soft", "gentle", "light", "щадящий", "мягкий"):
            await message.answer(await _apply_sleep_mode("eco"))
            return
        if arg in ("on", "1", "вкл", "да", "full", "полный"):
            await message.answer(await _apply_sleep_mode("full"))
            return
        if arg in ("off", "0", "выкл", "нет"):
            await message.answer(await _apply_sleep_mode("off"))
            return
        if arg == "auto":
            sub = parts[2].strip().lower() if len(parts) > 2 else ""
            sub_parts = sub.split()
            if len(sub_parts) == 2:
                try:
                    s_hr = int(sub_parts[0])
                    e_hr = int(sub_parts[1])
                    await asyncio.to_thread(set_auto_eco_enabled, db, True)
                    s_hr, e_hr = await asyncio.to_thread(set_auto_eco_hours, db, s_hr, e_hr)
                    await message.answer(
                        f"🌙 Авто-щадящий режим включён на окно <b>{s_hr:02d}:00–{e_hr:02d}:00</b>."
                    )
                    return
                except ValueError:
                    pass
            if sub in ("on", "1", "вкл", "да"):
                await asyncio.to_thread(set_auto_eco_enabled, db, True)
            elif sub in ("off", "0", "выкл", "нет"):
                await asyncio.to_thread(set_auto_eco_enabled, db, False)
                await asyncio.to_thread(evaluate_auto_eco_sleep, db, config, fp_bridges)
            else:
                cur_eco = await asyncio.to_thread(get_auto_eco_settings, db, config)
                await asyncio.to_thread(set_auto_eco_enabled, db, not cur_eco["enabled"])
                await asyncio.to_thread(evaluate_auto_eco_sleep, db, config, fp_bridges)
            cur_eco = await asyncio.to_thread(get_auto_eco_settings, db, config)
            await message.answer(
                f"🌙 Авто-щадящий режим: <b>{'ВКЛ' if cur_eco['enabled'] else 'ВЫКЛ'}</b> "
                f"({cur_eco['start_hour']:02d}:00–{cur_eco['end_hour']:02d}:00, простой {cur_eco['idle_min']} мин)."
            )
            return
        currently = await asyncio.to_thread(get_sleep_level, db)
        await message.answer(await _apply_sleep_mode("off" if currently != "off" else "full"))

    @router.message(Command("wake"))
    async def cmd_wake(message: Message) -> None:
        await message.answer(await _apply_sleep_mode("off"))

    @router.callback_query(F.data.startswith("botsleep:"))
    async def cb_bot_sleep(callback: CallbackQuery) -> None:
        action = callback.data.split(":", 1)[1]
        if action == "auto":
            cur_eco = await asyncio.to_thread(get_auto_eco_settings, db, config)
            new_val = await asyncio.to_thread(set_auto_eco_enabled, db, not cur_eco["enabled"])
            await asyncio.to_thread(evaluate_auto_eco_sleep, db, config, fp_bridges)
            await callback.answer("Авто-щадящий включён" if new_val else "Авто-щадящий выключен")
            await callback.message.answer(
                f"🌙 Авто-щадящий режим: <b>{'ВКЛ' if new_val else 'ВЫКЛ'}</b> "
                f"({cur_eco['start_hour']:02d}:00–{cur_eco['end_hour']:02d}:00)."
            )
            return
        text = await _apply_sleep_mode(action)
        level = normalize_sleep_level(action)
        toast = (
            "Полный спящий режим включён"
            if level == "full"
            else ("Щадящий режим включён" if level == "eco" else "Бот проснулся")
        )
        await callback.answer(toast)
        await callback.message.answer(text)

    @router.callback_query(F.data == "fpraise")
    async def cb_raise_lots(callback: CallbackQuery) -> None:
        if not any(fp_b.is_connected for fp_b in fp_bridges.values()):
            await callback.answer("FunPay не подключён", show_alert=True)
            return
        await callback.answer("Поднимаю лоты FunPay...")
        lines = await _run_raise_all_accounts()
        await callback.message.answer("\n".join(lines) if lines else "Активные лоты на FunPay не найдены.")
