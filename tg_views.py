#!/usr/bin/env python3
"""FSM states, HTML view formatters, and UI helpers for the Telegram bot."""
from __future__ import annotations

import html
import drop_status
import finance_review
from datetime import datetime
from typing import Any

from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from afk_service import AfkDeliveryService
from auto_dumping import build_lot_rules, get_dumping_settings, get_dumping_state
from auto_reply import get_auto_reply_settings
from config import Config
from confirm_reminder import get_reminder_settings
from db import OrderDB
from funpay_listener import FunPayBridge
from id_parser import format_requirements, is_g3m_credentials_complete
from playerok_listener import PlayerokBridge
from shop_analytics import build_shop_analytics
from twitch_farmer import TwitchFarmService


def join_lines_bounded(lines: list[str], limit: int = 3900) -> str:
    """Join lines up to `limit` chars without cutting inside an HTML tag."""
    if not lines:
        return ""
    out: list[str] = []
    total = 0
    for idx, raw in enumerate(lines):
        line = str(raw)
        sep = 1 if out else 0
        if total + sep + len(line) <= limit:
            out.append(line)
            total += sep + len(line)
        else:
            if not out:
                return line[:limit]
            if idx < len(lines) and total + 2 <= limit:
                out.append("…")
            break
    return "\n".join(out)

_STATE_LABELS = {
    "awaiting_product": "🆕 Выберите товар",
    "awaiting_id": "⏳ Ждёт данные",
    "awaiting_confirm": "👀 Ждёт подтверждения данных",
    "ready": "✅ Готов к отправке",
    "processing": "⚙️ В работе API",
    "completed": "✔️ Выполнен",
    "cancelled": "❌ Отменён",
    "error": "⚠️ Ошибка / требует внимания",
}


class OrderEditStates(StatesGroup):
    waiting_id = State()


class ManualOrderStates(StatesGroup):
    choosing_market = State()
    choosing_product = State()
    entering_price = State()
    entering_id = State()


class ChatReplyStates(StatesGroup):
    waiting_text = State()


class AfkEditStates(StatesGroup):
    waiting_stock = State()
    waiting_shared_text = State()


class G3mCdkStates(StatesGroup):
    waiting_cdk = State()


class AutoReplyEditStates(StatesGroup):
    waiting_greeting = State()
    waiting_away_text = State()
    waiting_rule = State()
    waiting_ai_prompt = State()


_AI_MODE_LABELS: dict[str, str] = {
    "hybrid": "🤝 Гибрид (простые сам, сложные черновиком)",
    "draft": "📝 Только черновики в ТГ",
    "auto": "⚡ Полный автоответ",
}


class DumpingEditStates(StatesGroup):
    waiting_limits = State()
    waiting_step = State()


class TwitchImportStates(StatesGroup):
    waiting_accounts = State()
    waiting_proxies = State()


def _format_twitch_dashboard(
    farm: TwitchFarmService,
    db: OrderDB,
    config: Config,
) -> tuple[str, InlineKeyboardMarkup]:
    st = db.get_twitch_account_stats()
    proxies = db.list_twitch_proxies(status="active")
    camps = db.list_twitch_campaigns(active_only=True, limit=200)
    enabled_camps = [c for c in camps if c.get("farm_enabled")]
    farming_accs = db.list_twitch_accounts(status="farming", limit=500)
    pinned_camp_ids = {
        str(a.get("target_campaign_id") or "").strip()
        for a in farming_accs
        if str(a.get("target_campaign_id") or "").strip()
    }
    auto_all = farm.get_auto_enable_all()
    auto_pub = farm.get_auto_publish()
    running = farm.is_running

    camp_txt = f"<b>{len(enabled_camps)}</b> вкл / <b>{len(camps)}</b> активных"
    if pinned_camp_ids:
        extra_pinned = len(pinned_camp_ids - {str(c.get("campaign_id") or "") for c in enabled_camps})
        if extra_pinned > 0:
            camp_txt += f" (точечно: <b>{extra_pinned}</b>)"

    proxy_txt = (
        f"Прокси: <b>{len(proxies)}</b> (до {config.twitch_max_accounts_per_proxy} акк/прокси)"
        if proxies
        else f"Прямой IP: лимит <b>{int(getattr(config, 'twitch_max_direct_accounts', 5))}</b> акк."
    )

    lines = [
        f"🎮 <b>Ферма Twitch Drops</b> — {'🟢 <b>РАБОТАЕТ</b>' if running else '⏸ <b>ОСТАНОВЛЕНА</b>'}",
        f"• Аккаунты: <b>{st['total']}</b> (фармят: <b>{st['farming']}</b>, ждут: <b>{st['idle']}</b>, готовы: <b>{st['ready']}</b>, в стоке: <b>{st['promoted']}</b>, битых: <b>{st['bad_token']}</b>)",
        f"• Кампании: {camp_txt} | {proxy_txt}",
        f"• Авто-включение новых кампаний: <b>{'ВКЛ' if auto_all else 'ВЫКЛ'}</b> | Авто-публикация лотов: <b>{'ВКЛ' if auto_pub else 'ВЫКЛ'}</b>",
    ]
    pool = farming_accs + db.list_twitch_accounts(status="reserve", limit=500)
    if pool:
        lines.append("Фарм и резерв • 🟢 получено  🟡 ждут привязки  🔴 без подтверждения")
        lines.append(drop_status.summary({"claimed_drops": [d for a in pool for d in a.get("claimed_drops", [])]}))
    if farming_accs:
        lines.append(f"\n<b>Сейчас фармят ({len(farming_accs)}):</b>")
        if len(farming_accs) <= 6:
            for acc in farming_accs:
                uname = html.escape(str(acc.get("username") or f"#{acc['id']}"))
                game = html.escape(str(acc.get("active_game") or "?"))
                ch = html.escape(str(acc.get("active_channel") or "поиск..."))
                mins = int(acc.get("minutes_watched") or 0)
                drops_cnt = drop_status.summary(acc, acc.get("active_campaign_id"))
                lines.append(f"  • <code>{uname}</code> | {game} (@{ch}) | {mins} мин | дропов: {drops_cnt}")
        else:
            groups: dict[str, list[dict[str, Any]]] = {}
            for acc in farming_accs:
                g = str(acc.get("active_game") or "подбор...").strip() or "подбор..."
                groups.setdefault(g, []).append(acc)
            for g, items in groups.items():
                mins_list = [int(a.get("minutes_watched") or 0) for a in items]
                min_m, max_m = min(mins_list), max(mins_list)
                min_txt = str(min_m) if min_m == max_m else f"{min_m}–{max_m}"
                drops_sum = sum(drop_status.counts(a, a.get("active_campaign_id"))["confirmed"] for a in items)
                channels = []
                for a in items:
                    ch = str(a.get("active_channel") or "").strip()
                    if ch and ch not in channels:
                        channels.append(ch)
                ch_txt = (
                    " (" + ", ".join(f"@{html.escape(c)}" for c in channels[:2])
                    + (f" +{len(channels) - 2}" if len(channels) > 2 else "")
                    + ")"
                ) if channels else ""
                lines.append(
                    f"  • <b>{html.escape(g)}</b> — <b>{len(items)} акк.</b> | {min_txt} мин | дропов: {drops_sum}{ch_txt}"
                )

    kb_rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="⏹ Остановить ферму" if running else "▶️ Запустить ферму",
                callback_data="tw:toggle",
            ),
            InlineKeyboardButton(text="🔄 Обновить", callback_data="tw:dash"),
        ],
        [
            InlineKeyboardButton(text="📋 Кампании", callback_data="tw:camps"),
            InlineKeyboardButton(text="🔍 Скан кампаний", callback_data="tw:scan"),
        ],
        [
            InlineKeyboardButton(text=f"👥 Кто фармит ({len(farming_accs)})", callback_data="tw:accs"),
            InlineKeyboardButton(text="📦 АФК-сток", callback_data="tw:stock"),
        ],
        [
            InlineKeyboardButton(text="➕ Загрузить аккаунты", callback_data="tw:add_acc"),
            InlineKeyboardButton(text="🌐 Добавить прокси", callback_data="tw:add_px"),
        ],
        [
            InlineKeyboardButton(
                text=f"🤖 Авто-все кампании: {'ВКЛ' if auto_all else 'ВЫКЛ'}",
                callback_data="tw:auto_all",
            ),
            InlineKeyboardButton(
                text=f"📢 Автопубликация: {'ВКЛ' if auto_pub else 'ВЫКЛ'}",
                callback_data="tw:auto_pub",
            ),
        ],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


def _format_twitch_farming_accounts_view(
    db: OrderDB,
    *,
    page: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    farming_accs = db.list_twitch_accounts(status="farming", limit=500)
    camps_by_id = {
        str(c.get("campaign_id") or ""): c
        for c in db.list_twitch_campaigns(limit=500)
        if c.get("campaign_id")
    }

    entry_lines: list[str] = []
    for idx, acc in enumerate(farming_accs, start=1):
        uname = html.escape(str(acc.get("username") or f"#{acc['id']}"))
        game = html.escape(str(acc.get("active_game") or "?"))
        ch = html.escape(str(acc.get("active_channel") or "поиск..."))
        cur_cid = str(acc.get("active_campaign_id") or acc.get("target_campaign_id") or "").strip()
        camp_cfg = camps_by_id.get(cur_cid)
        camp_mins = int(acc.get("campaign_minutes") or 0)

        max_mins = 0
        total_drops = 0
        if camp_cfg is not None:
            raw_drops = camp_cfg.get("drops") or []
            watchable_drops = [
                d for d in raw_drops
                if isinstance(d, dict) and int(d.get("required_minutes") or 0) > 0
            ]
            if watchable_drops:
                max_mins = max(int(d.get("required_minutes") or 0) for d in watchable_drops)
                total_drops = len(watchable_drops)
            else:
                max_mins = int(camp_cfg.get("max_minutes") or 0)
                total_drops = int(camp_cfg.get("total_drops") or 0)

        mins_txt = f"{camp_mins}/{max_mins}" if max_mins > 0 else f"{camp_mins}"
        counts = drop_status.counts(acc, cur_cid)
        drops_txt = f"{sum(counts.values())}/{total_drops}" if total_drops else str(sum(counts.values()))
        badges = drop_status.summary(acc, cur_cid)
        entry_lines.append(
            f"{idx}. <code>{uname}</code> — {game} (@{ch}) | {mins_txt} мин | {drops_txt} др. | {badges}"
        )

    # Pack as many entries per page as safely fit Telegram's 4096-char limit without truncation
    pages: list[list[str]] = []
    cur_page_lines: list[str] = []
    cur_len = 0
    for line in entry_lines:
        add_len = len(line) + 1
        if cur_page_lines and (cur_len + add_len > 3800):
            pages.append(cur_page_lines)
            cur_page_lines = [line]
            cur_len = add_len
        else:
            cur_page_lines.append(line)
            cur_len += add_len
    if cur_page_lines:
        pages.append(cur_page_lines)

    total_pages = max(1, len(pages))
    cur_page = max(0, min(int(page), total_pages - 1))
    header = f"<b>👥 Аккаунты в работе ({len(farming_accs)})</b>"
    if total_pages > 1:
        header += f" — стр. {cur_page + 1}/{total_pages}"

    lines = [header]
    if not farming_accs:
        lines.append("Сейчас ни один аккаунт не фармит.")
    else:
        lines.extend(pages[cur_page])

    kb_rows: list[list[InlineKeyboardButton]] = []
    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if cur_page > 0:
            nav_row.append(InlineKeyboardButton(text="⬅️ Пред.", callback_data=f"tw:accs:{cur_page - 1}"))
        nav_row.append(InlineKeyboardButton(text=f"{cur_page + 1}/{total_pages}", callback_data=f"tw:accs:{cur_page}"))
        if cur_page + 1 < total_pages:
            nav_row.append(InlineKeyboardButton(text="След. ➡️", callback_data=f"tw:accs:{cur_page + 1}"))
        kb_rows.append(nav_row)
    kb_rows.append(
        [
            InlineKeyboardButton(text="🔄 Обновить", callback_data=f"tw:accs:{cur_page}" if total_pages > 1 else "tw:accs"),
            InlineKeyboardButton(text="⬅️ Назад к ферме", callback_data="tw:dash"),
        ]
    )
    kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    return "\n".join(lines), kb


def _format_twitch_campaigns_view(db: OrderDB) -> tuple[str, InlineKeyboardMarkup]:
    camps = db.list_twitch_campaigns(limit=12)
    counts = db.count_afk_stock()
    lines = ["<b>📋 Кампании Twitch Drops</b>"]
    rows: list[list[InlineKeyboardButton]] = []
    if not camps:
        lines.append("Кампаний пока нет. Загрузите хотя бы 1 аккаунт (/twitch_add) и нажмите «Скан кампаний».")
    for c in camps[:10]:
        cid = str(c["campaign_id"])
        en = bool(c.get("farm_enabled"))
        mark = "🟢" if en else "⚪️"
        gname = html.escape(str(c.get("game_name") or "?"))
        cname = html.escape(str(c.get("name") or cid))
        alias = str(c.get("product_alias") or "").strip()
        stock_txt = f" | лот <code>{html.escape(alias)}</code> (сток: {counts.get(alias, 0)})" if alias else ""
        lines.append(
            f"{mark} <b>{gname}</b> — {cname} ({int(c.get('total_drops') or 0)} др., ~{int(c.get('max_minutes') or 0)} мин){stock_txt}"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{'⏸ Выкл' if en else '🟢 Фармить'}: {str(c.get('game_name') or cid)[:18]}",
                    callback_data=f"tw:ctog:{cid}",
                ),
                InlineKeyboardButton(
                    text="📦 Лот" if alias else "➕ Создать лот",
                    callback_data=f"tw:clot:{cid}",
                ),
            ]
        )
    rows.append([InlineKeyboardButton(text="🔄 Обновить скан", callback_data="tw:scan")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад к ферме", callback_data="tw:dash")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _format_dumping_panel(
    db: OrderDB,
    config: Config,
) -> tuple[str, InlineKeyboardMarkup]:
    st = get_dumping_settings(db)
    rules = build_lot_rules(db, config)
    state = get_dumping_state(db)
    enabled = bool(st["enabled"])
    plk_on = bool(st["playerok_enabled"])
    fp_on = bool(st["funpay_enabled"])
    raise_on = bool(st["raise_back"])
    interval_min = int(st["interval_min"])
    step_rub = float(st["step_rub"])
    step_str = f"{step_rub:g}"
    max_drop_rub = int(st.get("max_drop_rub", 5))
    cooldown_min = int(st["lot_cooldown_min"])
    active_rules = sum(1 for r in rules if r.get("enabled", True))

    status_line = "🟢 <b>Включён</b>" if enabled else "⏸ <b>Выключен</b>"
    plk_line = "🟢 Вкл" if plk_on else "⏸ Выкл"
    fp_line = "🟢 Вкл" if fp_on else "⏸ Выкл"
    raise_line = "📈 Да (поднимает к потолку)" if raise_on else "📉 Нет (только вниз)"
    drop_line = f"-{max_drop_rub} ₽" if max_drop_rub > 0 else "без лимита"

    text = (
        "📉 <b>Автодемпинг цен</b>\n"
        f"Статус: {status_line}\n"
        f"Площадки: Playerok <b>{plk_line}</b> | FunPay <b>{fp_line}</b>\n"
        f"Интервал: <b>{interval_min} мин</b> | Шаг: <b>-{step_str} ₽</b> | Сброс/цикл: <b>{drop_line}</b>\n"
        f"Кулдаун лота: <b>{cooldown_min} мин</b> | Откат вверх: <b>{raise_line}</b>\n"
        f"Отслеживается правил: <b>{active_rules}/{len(rules)}</b> | Обновлений в истории: <b>{len(state)}</b>"
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⏸ Выключить" if enabled else "🟢 Включить",
                    callback_data="dmp:toggle",
                ),
                InlineKeyboardButton(
                    text="🧪 Тест (без изменений)",
                    callback_data="dmp:dryrun",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⚡️ Прогнать сейчас",
                    callback_data="dmp:run_now",
                ),
                InlineKeyboardButton(
                    text=f"📋 Лоты и пороги ({len(rules)})",
                    callback_data="dmp:lots",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"Playerok: {'🟢' if plk_on else '⏸'}",
                    callback_data="dmp:toggle_plk",
                ),
                InlineKeyboardButton(
                    text=f"FunPay: {'🟢' if fp_on else '⏸'}",
                    callback_data="dmp:toggle_fp",
                ),
                InlineKeyboardButton(
                    text=f"Вверх: {'🟢' if raise_on else '⏸'}",
                    callback_data="dmp:toggle_raise",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"{'✅ ' if interval_min == m else ''}{m}м",
                    callback_data=f"dmp:interval:{m}",
                )
                for m in (5, 15, 30, 60)
            ],
            [
                *[
                    InlineKeyboardButton(
                        text=f"{'✅ ' if abs(step_rub - s) < 1e-6 else ''}-{s:g}₽",
                        callback_data=f"dmp:step:{s:g}",
                    )
                    for s in (0.2, 1, 2, 5)
                ],
                InlineKeyboardButton(
                    text=f"{'✅ ' if all(abs(step_rub - s) >= 1e-6 for s in (0.2, 1, 2, 5)) else ''}✏️ Свой",
                    callback_data="dmp:custom_step",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"{'✅ ' if max_drop_rub == d else ''}" + (f"Плавн -{d}₽" if d > 0 else "Сразу"),
                    callback_data=f"dmp:maxdrop:{d}",
                )
                for d in (5, 10, 20, 0)
            ],
        ]
    )
    return text, kb


def _format_dumping_report(report: dict[str, Any]) -> str:
    dry = bool(report.get("dry_run"))
    header = "🧪 <b>Тест автодемпинга (без изменений)</b>" if dry else "📉 <b>Отчёт автодемпинга</b>"
    lines = [header, f"<i>{html.escape(str(report.get('checked_at') or ''))}</i>"]
    results = list(report.get("results") or [])
    if not results:
        lines.append("\nПодходящих активных лотов не найдено.")
    else:
        lines.append("")
        for item in results[:20]:
            mkt = "PLK" if item.get("marketplace") == "playerok" else "FP"
            name = html.escape(str(item.get("name") or item.get("alias") or ""))
            our_p = item.get("our_price")
            comp_p = item.get("competitor_price")
            tgt_p = item.get("target_price")
            act = str(item.get("action") or "ok")
            comp_str = f"{comp_p} ₽" if comp_p is not None else "нет"
            if act in ("lower", "raise"):
                arrow = "⬇️" if act == "lower" else "⬆️"
                if item.get("applied"):
                    badge = f"{arrow} <b>{our_p} → {tgt_p} ₽</b> ✅"
                elif dry:
                    badge = f"{arrow} план <b>{our_p} → {tgt_p} ₽</b>"
                elif item.get("skipped_reason") == "cooldown":
                    badge = f"⏳ {our_p} ₽ (кулдаун, цель {tgt_p} ₽)"
                else:
                    badge = f"⚠️ {our_p} ₽ → {tgt_p} ₽ ({html.escape(str(item.get('skipped_reason') or 'skip'))})"
            elif act == "at_floor":
                badge = f"🧱 {our_p} ₽ (на полу {item.get('min_price')} ₽)"
            elif act == "no_competitor":
                badge = f"— {our_p} ₽ (конкурентов нет)"
            else:
                badge = f"✅ {our_p} ₽ (ок)"
            lines.append(f"• <b>[{mkt}]</b> {name}: {badge} | конк: {comp_str}")
        if len(results) > 20:
            lines.append(f"<i>... и ещё {len(results) - 20} лот(ов)</i>")
    errors = list(report.get("errors") or [])
    if errors:
        lines.append("\n⚠️ <b>Ошибки:</b>")
        for err in errors[:5]:
            lines.append(f"• <code>{html.escape(str(err))}</code>")
    return join_lines_bounded(lines, 3900)


def _format_reminder_panel(db: OrderDB) -> tuple[str, InlineKeyboardMarkup]:
    st = get_reminder_settings(db)
    stats = db.get_confirm_reminder_stats()
    enabled = bool(st["enabled"])
    first_h = round(int(st["first_min"]) / 60, 1)
    first_lbl = f"{int(first_h)}ч" if first_h == int(first_h) else f"{int(st['first_min'])}м"
    max_cnt = int(st["max_count"])

    text = (
        "🔔 <b>Авто-напоминание о подтверждении заказа</b>\n"
        f"Статус: {'🟢 <b>Включено</b>' if enabled else '⏸ <b>Выключено</b>'}\n"
        f"1-е напоминание через: <b>{first_lbl}</b> | 2-е (если нужно): через <b>24ч</b>\n"
        f"Макс. напоминаний на заказ: <b>{max_cnt}</b> (пауза на чат ≥ 12ч, авто-стоп при ответе)\n"
        f"Отправлено всего: <b>{stats['total_sent']}</b> | Подтверждено: <b>{stats['confirmed']}</b>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⏸ Выключить" if enabled else "🟢 Включить",
                    callback_data="rem:toggle",
                ),
                InlineKeyboardButton(
                    text="🧪 Проверить сейчас",
                    callback_data="rem:dryrun",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"{'✅ ' if st['first_min'] == 60 else ''}Через 1ч",
                    callback_data="rem:first:60",
                ),
                InlineKeyboardButton(
                    text=f"{'✅ ' if st['first_min'] == 180 else ''}Через 3ч",
                    callback_data="rem:first:180",
                ),
                InlineKeyboardButton(
                    text=f"{'✅ ' if st['first_min'] == 360 else ''}Через 6ч",
                    callback_data="rem:first:360",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"{'✅ ' if max_cnt == 1 else ''}Макс 1 раз",
                    callback_data="rem:max:1",
                ),
                InlineKeyboardButton(
                    text=f"{'✅ ' if max_cnt == 2 else ''}Макс 2 раза",
                    callback_data="rem:max:2",
                ),
            ],
        ]
    )
    return text, kb


def _format_reminder_report(report: dict[str, Any]) -> str:
    dry = bool(report.get("dry_run"))
    header = "🧪 <b>Проверка авто-напоминаний (без отправки)</b>" if dry else "🔔 <b>Отправлены напоминания о подтверждении</b>"
    lines = [header, f"Проверено выданных заказов (≤72ч): <b>{report.get('checked', 0)}</b>"]
    sent = list(report.get("sent") or [])
    if not sent:
        lines.append("Подходящих неподтверждённых заказов сейчас нет.")
    else:
        lines.append("")
        for item in sent[:10]:
            mkt = "PLK" if item.get("marketplace") == "playerok" else "FP"
            ref = html.escape(str(item.get("external_ref") or ""))
            buyer = html.escape(str(item.get("buyer_username") or "покупатель"))
            att = int(item.get("attempt") or 1)
            badge = "готово к отправке" if dry else "отправлено ✅"
            lines.append(f"• <b>[{mkt}]</b> <code>{ref}</code> ({buyer}) — попытка #{att} ({badge})")
    if report.get("resolved"):
        lines.append(f"\nЗакрыто (уже подтверждены/отменены): <b>{len(report['resolved'])}</b>")
    errors = list(report.get("errors") or [])
    if errors:
        lines.append("\n⚠️ <b>Ошибки:</b>")
        for err in errors[:5]:
            lines.append(f"• <code>{html.escape(str(err))}</code>")
    return join_lines_bounded(lines, 3900)


def _format_autoreply_panel(
    db: OrderDB,
    config: Config,
) -> tuple[str, InlineKeyboardMarkup]:
    st = get_auto_reply_settings(db, config)
    stats = db.get_auto_reply_stats()
    enabled = bool(st["enabled"])
    mode = str(st["mode"])
    cooldown_min = int(st["cooldown_min"])
    pause_min = int(st["seller_pause_min"])
    rules = list(st["rules"])

    status_line = "🟢 <b>Включён</b>" if enabled else "⏸ <b>Выключен</b>"
    mode_line = "🌙 <b>Отошёл / Ночь</b>" if mode == "away" else "☀️ <b>На месте (умный по темам)</b>"
    greeting_preview = (
        f"<code>{html.escape(st['custom_greeting'][:120])}</code>"
        if st["custom_greeting"]
        else "<i>по умолчанию (универсальный)</i>"
    )
    away_preview = (
        f"<code>{html.escape(st['away_text'][:120])}</code>"
        if st["away_text"]
        else "<i>по умолчанию</i>"
    )
    ai_cfg = bool(st.get("ai_configured"))
    ai_on = bool(st.get("ai_enabled"))
    ai_mode = str(st.get("ai_mode") or "hybrid")
    ai_model = str(st.get("ai_model") or "gemini-3.5-flash-lite")
    ai_prompt = str(st.get("ai_prompt") or "")
    ai_status = (
        ("🟢 Включён" if ai_on else "⏸ Выключен")
        if ai_cfg
        else "⚪ Нет ключа (AI_API_KEYS в .env)"
    )
    ai_mode_lbl = _AI_MODE_LABELS.get(ai_mode, ai_mode)
    ai_prompt_preview = (
        f"<code>{html.escape(ai_prompt[:120])}</code>"
        if ai_prompt
        else "<i>базовый промпт магазина (без кода, по проекту)</i>"
    )
    night_on = bool(st.get("night_enabled"))
    night_s = int(st.get("night_start_hour", 0))
    night_e = int(st.get("night_end_hour", 9))
    tz_off = int(st.get("tz_offset_hours", 5))
    night_active = bool(st.get("night_active"))
    tz_sign = f"+{tz_off}" if tz_off >= 0 else str(tz_off)
    if night_on:
        night_badge = "🌙 <b>Сейчас активен</b>" if night_active else "🕒 По расписанию (днём ждёт)"
        night_line = f"{night_badge} ({night_s:02d}:00–{night_e:02d}:00 UTC{tz_sign})"
    else:
        night_line = f"⏸ Выключен ({night_s:02d}:00–{night_e:02d}:00 UTC{tz_sign})"

    stall_on = bool(st.get("stall_enabled", True))
    stall_delay = int(st.get("stall_delay_min", 3))
    order_ai_on = bool(st.get("order_ai_enabled", True))
    idle_limit = int(st.get("presence_idle_min", 30))
    ping_on = bool(st.get("presence_check_enabled", True))
    seller_here = bool(st.get("seller_present", False))
    idle_age = st.get("presence_idle_age_min")
    age_txt = f"{int(round(float(idle_age)))}м назад" if idle_age is not None else "не было"
    if seller_here:
        presence_line = f"🟢 <b>На месте</b> (активность: {age_txt} · порог {idle_limit}м)"
    elif st.get("presence_reason") == "away_mode":
        presence_line = "🌙 <b>Отошёл (ручной режим)</b>"
    elif st.get("presence_reason") == "night_mode":
        presence_line = "🌙 <b>Отошёл (ночь)</b>"
    else:
        presence_line = f"💤 <b>Отошёл (нет активности {age_txt} / порог {idle_limit}м)</b>"

    text = (
        "🤖 <b>Автоответчик и ИИ-ассистент</b>\n"
        f"Статус: {status_line}\n"
        f"Режим: {mode_line}\n"
        f"Присутствие: {presence_line}\n"
        f"👀 Пинг «Ты тут?»: <b>{'🟢 Вкл' if ping_on else '⏸ Выкл'}</b>\n"
        f"Ночной авторежим: {night_line}\n"
        f"⏳ Тянуть время (если молчишь): <b>{'🟢 Через ' + str(stall_delay) + 'м' if stall_on else '⏸ Выкл'}</b>\n"
        f"💬 ИИ в чатах заказов: <b>{'🟢 Вкл' if order_ai_on else '⏸ Выкл'}</b>\n"
        f"Кулдаун шаблона: <b>{cooldown_min} мин</b> | Пауза после твоего ответа: <b>{pause_min} мин</b>\n"
        f"Приветствие: {greeting_preview}\n"
        f"Текст «Отошёл»: {away_preview}\n"
        f"Свои FAQ-правила: <b>{len(rules)} шт.</b>\n"
        f"Отправлено автоответов: <b>{stats['total_replies']}</b> (чатов: {stats['chats']})\n\n"
        f"🧠 <b>ИИ-автоответ ({html.escape(ai_model)}):</b> {ai_status}\n"
        f"Режим ИИ: {ai_mode_lbl}\n"
        f"Доп. промпт: {ai_prompt_preview}"
    )

    next_mode = "normal" if mode == "away" else "away"
    mode_btn_txt = "☀️ Включить «На месте»" if mode == "away" else "🌙 Режим «Отошёл»"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⏸ Выключить" if enabled else "🟢 Включить",
                    callback_data="autoreply:toggle",
                ),
                InlineKeyboardButton(
                    text=mode_btn_txt,
                    callback_data=f"autoreply:mode:{next_mode}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🙋 Я тут",
                    callback_data="autoreply:im_here",
                ),
                InlineKeyboardButton(
                    text=f"⏱ Порог: {idle_limit}м",
                    callback_data="autoreply:idle_min",
                ),
                InlineKeyboardButton(
                    text=f"👀 Пинг: {'🟢' if ping_on else '⏸'}",
                    callback_data="autoreply:presence_check_toggle",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"⏳ Тянуть: {'🟢' if stall_on else '⏸'}",
                    callback_data="autoreply:stall_toggle",
                ),
                InlineKeyboardButton(
                    text=f"⏱ Ожидание: {stall_delay}м",
                    callback_data="autoreply:stall_delay",
                ),
                InlineKeyboardButton(
                    text=f"💬 В заказах: {'🟢' if order_ai_on else '⏸'}",
                    callback_data="autoreply:order_ai_toggle",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🌙 Ночь: Вкл" if not night_on else "🌙 Ночь: Выкл",
                    callback_data="autoreply:night_toggle",
                ),
                InlineKeyboardButton(
                    text=f"🕒 Ночь {night_s:02d}–{night_e:02d}",
                    callback_data="autoreply:night_hours",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🧠 ИИ: Выключить" if ai_on else "🧠 ИИ: Включить",
                    callback_data="autoreply:ai_toggle",
                ),
                InlineKeyboardButton(
                    text=f"🎛 ИИ: {ai_mode}",
                    callback_data="autoreply:ai_mode",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📝 ИИ-промпт",
                    callback_data="autoreply:edit:ai_prompt",
                ),
                InlineKeyboardButton(
                    text="🔄 Сбросить ИИ-промпт",
                    callback_data="autoreply:reset_ai_prompt",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Своё приветствие",
                    callback_data="autoreply:edit:greeting",
                ),
                InlineKeyboardButton(
                    text="✏️ Текст «Отошёл»",
                    callback_data="autoreply:edit:away",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="➕ FAQ-правило",
                    callback_data="autoreply:add_rule",
                ),
                InlineKeyboardButton(
                    text=f"📋 Правила ({len(rules)})",
                    callback_data="autoreply:rules",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"⏱ Кулдаун: {cooldown_min}м",
                    callback_data="autoreply:cooldown",
                ),
                InlineKeyboardButton(
                    text="🔄 Сбросить тексты",
                    callback_data="autoreply:reset_texts",
                ),
            ],
        ]
    )
    return text, kb


def render_order_card(
    pending: dict[str, Any],
    *,
    dry_run: bool,
    products: list[dict[str, Any]],
    show_product_picker: bool = False,
    s2t_auto_buy: bool = True,
) -> tuple[str, InlineKeyboardMarkup]:
    pid = int(pending["id"])
    state = str(pending.get("state") or "awaiting_id")
    state_label = _STATE_LABELS.get(state, html.escape(state))
    market = "FunPay" if pending.get("marketplace") == "funpay" else "Playerok"
    ext_ref = html.escape(str(pending.get("external_ref") or f"#{pid}"))
    buyer = html.escape(str(pending.get("buyer_username") or "ручной заказ"))
    lot_desc = html.escape(str(pending.get("lot_description") or ""))
    qty = int(pending.get("quantity") or 1)
    sale_rub = float(pending.get("sale_price_rub") or 0.0)
    item_name = pending.get("item_name")
    alias = pending.get("product_alias")
    is_g3m = str(alias or "") == "gemini_3m"
    if is_g3m:
        mode_badge = "🧪 DRY_RUN (без списания)" if dry_run else "🔴 LIVE (Gemini 3M API)"
    elif not s2t_auto_buy:
        mode_badge = "✋ Ручная отправка (без S2T API)"
    else:
        mode_badge = "🧪 DRY_RUN (без списания)" if dry_run else "🔴 LIVE (реальное списание)"

    if item_name:
        prod_line = f"{html.escape(str(item_name))} (<code>{html.escape(str(alias or ''))}</code>)"
    else:
        prod_line = "<i>не распознан — выберите кнопкой ниже</i>"

    reqs = dict(pending.get("requirements") or {})
    req_fields = list(pending.get("required_fields") or [])
    if is_g3m:
        g_email = str(reqs.get("email") or "").strip()
        g_pwd = "✅" if str(reqs.get("password") or "").strip() else "❌"
        g_method = str(reqs.get("verification_method") or "").strip()
        g_2fa = "✅ 2FA" if g_method == "authenticator" and reqs.get("secret_key") else (
            "✅ 2 кода" if g_method == "backup_code" and reqs.get("backup_code_1") and reqs.get("backup_code_2") else "❌ 2FA"
        )
        g_conf = "✅ подтвердил" if reqs.get("g3m_confirmed") == "true" else "⏳ не подтвердил"
        if g_email:
            req_line = f"<code>{html.escape(g_email)}</code> | Пароль {g_pwd} | {g_2fa} | {g_conf}"
        else:
            req_line = "<i>ожидаются Gmail, пароль и 2FA</i>"
    elif not req_fields and item_name:
        req_line = "не требуются (код/ваучер)"
    elif reqs:
        req_line = f"<code>{html.escape(format_requirements(reqs))}</code>"
    else:
        need = ", ".join(req_fields) if req_fields else "ID игрока"
        req_line = f"<i>ожидается ({html.escape(need)})</i>"

    player_name = pending.get("player_name")
    player_region = pending.get("player_region")
    if is_g3m:
        q_pos = reqs.get("g3m_queue_position")
        q_tot = reqs.get("g3m_queue_total")
        cdk_mask = reqs.get("g3m_cdk_mask")
        if reqs.get("g3m_task_id"):
            pos_txt = f"очередь {q_pos}/{q_tot}" if q_pos is not None and q_tot else (f"очередь {q_tot}" if q_tot else "в работе")
            nick_line = f"API task <code>#{html.escape(str(reqs['g3m_task_id']))}</code> ({pos_txt})"
        elif cdk_mask:
            nick_line = f"CDK <code>{html.escape(str(cdk_mask))}</code>"
        else:
            nick_line = "CDK пока не задан"
    elif player_name:
        nick_line = f"✅ <b>{html.escape(str(player_name))}</b>"
        if player_region:
            nick_line += f" ({html.escape(str(player_region))})"
    elif reqs and req_fields:
        nick_line = "не проверен"
    else:
        nick_line = "—"

    unit_usd = pending.get("unit_cost_usd")
    profit_rub = pending.get("profit_rub")
    roi_pct = pending.get("roi_pct")
    if unit_usd is not None and profit_rub is not None:
        total_usd = float(unit_usd) * qty
        roi_str = f"{float(roi_pct):+.1f}%" if roi_pct is not None else "—"
        cost_lbl = "Опт CDK" if is_g3m else "Опт S2T"
        finance_line = (
            f"{cost_lbl}: <b>${total_usd:.2f}</b> | "
            f"Чистая прибыль: <b>{float(profit_rub):+.1f} ₽</b> ({roi_str})"
        )
    else:
        finance_line = "Опт и прибыль: <i>пока не рассчитаны</i>"

    lines = [
        f"🛒 <b>Заказ {ext_ref}</b> [{market}] — {state_label}",
        f"Покупатель: <b>{buyer}</b> | К получению: <b>{sale_rub:.0f} ₽</b> (x{qty})",
        f"Лот: {lot_desc}",
        f"Товар: {prod_line}",
        f"Данные: {req_line}",
        f"Очередь/CDK: {nick_line}" if is_g3m else f"Ник (S2T): {nick_line}",
        finance_line,
        f"Режим: {mode_badge}",
    ]
    if pending.get("buyer_note"):
        note_str = str(pending["buyer_note"]).strip()
        if len(note_str) > 200:
            note_str = note_str[:197] + "..."
        lines.append(f"💬 <b>От покупателя:</b> <i>{html.escape(note_str)}</i>")
    if pending.get("last_error"):
        lines.append(f"⚠️ <b>Статус/ошибка:</b> <code>{html.escape(str(pending['last_error']))}</code>")
    if state == "processing" and not is_g3m and pending.get("s2t_order_id"):
        order_id = html.escape(str(pending["s2t_order_id"]))
        checked_at = pending.get("last_s2t_check_at")
        checked = (
            datetime.fromisoformat(checked_at).strftime("%d.%m.%Y %H:%M:%S UTC")
            if checked_at
            else "ещё не проверяли"
        )
        lines.append(f"SHOP2TOPUP ID: <code>{order_id}</code>\nПоследняя проверка: {checked}")

    rows: list[list[InlineKeyboardButton]] = []
    if state in ("completed", "cancelled"):
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)
    if state == "processing":
        btn_txt = "🔄 Проверить очередь G3M" if is_g3m else "🔄 Проверить сейчас"
        rows.append(
            [InlineKeyboardButton(text=btn_txt, callback_data=f"recheck:{pid}")]
        )
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    if state == "awaiting_product" or show_product_picker:
        for prod in products:
            max_alias_len = max(1, 64 - len(f"pick:{pid}:"))
            p_alias = str(prod["alias"])[:max_alias_len]
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"📦 {prod['name']}",
                        callback_data=f"pick:{pid}:{p_alias}",
                    )
                ]
            )
        if show_product_picker and state != "awaiting_product":
            rows.append([InlineKeyboardButton(text="🔙 Назад", callback_data=f"back:{pid}")])
        else:
            if not s2t_auto_buy:
                rows.append(
                    [InlineKeyboardButton(text="✔️ Отметить выполненным", callback_data=f"manualdone:{pid}")]
                )
            if pending.get("chat_id"):
                rows.append(
                    [InlineKeyboardButton(text="💬 Написать покупателю", callback_data=f"msgbuyer:{pid}")]
                )
            rows.append([InlineKeyboardButton(text="❌ Отменить", callback_data=f"cancel:{pid}")])
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    all_reqs_ok = (
        is_g3m_credentials_complete(reqs)
        if is_g3m
        else bool(pending.get("item_id")) and all(bool(str(reqs.get(f, "")).strip()) for f in req_fields)
    )
    if is_g3m:
        rows.append([InlineKeyboardButton(text="🔑 Вставить / сменить CDK", callback_data=f"g3mcdk:{pid}")])
        if all_reqs_ok:
            if profit_rub is not None and float(profit_rub) <= 0:
                rows.append([InlineKeyboardButton(text="⚠️ Запустить G3M в минус", callback_data=f"force:{pid}")])
            else:
                exec_label = "🧪 Тест G3M (DRY_RUN)" if dry_run else "🚀 Запустить в G3M API"
                rows.append([InlineKeyboardButton(text=exec_label, callback_data=f"exec:{pid}")])
    elif not s2t_auto_buy:
        rows.append(
            [InlineKeyboardButton(text="✔️ Отметить выполненным", callback_data=f"manualdone:{pid}")]
        )
    elif all_reqs_ok:
        if profit_rub is not None and float(profit_rub) <= 0:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="⚠️ Выполнить в минус",
                        callback_data=f"force:{pid}",
                    )
                ]
            )
        else:
            exec_label = "🧪 Тест (DRY_RUN)" if dry_run else "✅ Выполнить в S2T"
            rows.append([InlineKeyboardButton(text=exec_label, callback_data=f"exec:{pid}")])

    if pending.get("chat_id"):
        chat_row = [
            InlineKeyboardButton(text="💬 Написать покупателю", callback_data=f"msgbuyer:{pid}")
        ]
        if state == "awaiting_id":
            chat_row.append(
                InlineKeyboardButton(text="📩 Запросить ID", callback_data=f"askid:{pid}")
            )
        rows.append(chat_row)

    rows.append(
        [
            InlineKeyboardButton(text="✏️ Ввести / поправить ID", callback_data=f"editid:{pid}"),
            InlineKeyboardButton(text="🔄 Обновить цену/ник", callback_data=f"refresh:{pid}"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="📦 Сменить товар", callback_data=f"chprod:{pid}"),
            InlineKeyboardButton(text="❌ Отменить", callback_data=f"cancel:{pid}"),
        ]
    )
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _format_mode_view(dry_run: bool) -> tuple[str, InlineKeyboardMarkup]:
    if dry_run:
        text = (
            "Текущий режим: <b>🧪 DRY_RUN (безопасный)</b>\n"
            "Деньги в SHOP2TOPUP не списываются, покупателям на FunPay отчёты о выдаче не отправляются."
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔴 Переключить в LIVE", callback_data="mode:ask_live")]
            ]
        )
    else:
        text = (
            "Текущий режим: <b>🔴 LIVE (боевой)</b>\n"
            "При подтверждении заказа в ТГ деньги будут реально списаны в SHOP2TOPUP."
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🟢 Включить DRY_RUN", callback_data="mode:dry")]
            ]
        )
    return text, kb


def _market_label(
    marketplace: str | None,
    funpay_bridges: dict[str, FunPayBridge] | None = None,
) -> str:
    if marketplace == "playerok":
        return "Playerok"
    m = (marketplace or "funpay").strip() or "funpay"
    if funpay_bridges and m in funpay_bridges:
        uname = funpay_bridges[m].username
        if uname:
            return f"FunPay ({uname})"
    if m.startswith("funpay") and m != "funpay":
        suffix = m.removeprefix("funpay")
        return f"FunPay #{suffix}"
    return "FunPay"


def _bridge_for(
    marketplace: str | None,
    funpay_bridge: FunPayBridge,
    playerok_bridge: PlayerokBridge | None,
    funpay_bridges: dict[str, FunPayBridge] | None = None,
) -> Any:
    if marketplace == "playerok":
        return playerok_bridge
    if funpay_bridges and marketplace in funpay_bridges:
        return funpay_bridges[str(marketplace)]
    if marketplace and marketplace.startswith("funpay") and marketplace != "funpay":
        return None
    return funpay_bridge


def _format_stats_view(
    db: OrderDB,
    config: Config,
    period: str = "today",
) -> tuple[str, InlineKeyboardMarkup]:
    st = db.stats_summary(period)
    norm_period = str(st.get("period") or "today")
    period_labels = {
        "today": "Сегодня",
        "7d": "За 7 дней",
        "30d": "За 30 дней",
        "all": "За всё время",
    }
    period_label = period_labels.get(norm_period, norm_period)
    rate = float(config.rub_kzt_rate or 5.8)

    total_cnt = int(st.get("total_sales_count") or 0)
    total_rub = float(st.get("total_sales_rub") or 0.0)
    total_net_rub = float(st.get("total_net_payout_rub") or 0.0)
    total_cost_rub = float(st.get("total_cost_rub") or 0.0)
    total_spent_usd = float(st.get("total_spent_usd") or 0.0)
    total_profit_rub = float(st.get("total_profit_rub") or 0.0)
    total_kzt = total_rub * rate
    profit_kzt = total_profit_rub * rate

    afk_bot_cnt = int(st.get("afk_bot_count") or 0)
    afk_bot_rub = float(st.get("afk_bot_rub") or 0.0)
    afk_bot_profit = float(st.get("afk_bot_profit_rub") or 0.0)
    afk_nat_cnt = int(st.get("afk_native_count") or 0)
    afk_nat_rub = float(st.get("afk_native_rub") or 0.0)
    afk_nat_profit = float(st.get("afk_native_profit_rub") or 0.0)
    afk_err_cnt = int(st.get("afk_error_count") or 0)
    ref_cnt = int(st.get("refunded_count") or 0)
    ref_rub = float(st.get("refunded_rub") or 0.0)

    man_cnt = int(st.get("manual_count") or 0)
    man_rub = float(st.get("manual_rub") or 0.0)
    man_profit = float(st.get("manual_profit_rub") or 0.0)
    s2t_cnt = int(st.get("s2t_count") or 0)
    s2t_rub = float(st.get("s2t_rub") or 0.0)
    s2t_pnl = float(st.get("s2t_profit_rub") or 0.0)
    pending_cnt = int(st.get("active_pending_count") or 0)

    cost_usd_suffix = f" (${total_spent_usd:.2f})" if total_spent_usd > 0 else ""
    lines = [
        f"📊 <b>Бухгалтерия магазина — {period_label}</b>",
        f"По {total_cnt} заказам с расчётом — <b>{total_rub:.2f} ₽</b> (~<b>{total_kzt:.0f} ₸</b>, курс {rate:.2f})",
        f"После комиссий по модели — <b>{total_net_rub:.2f} ₽</b>",
        f"Себестоимость: <b>{total_cost_rub:.0f} ₽</b>{cost_usd_suffix}",
        f"Расчётная прибыль — <b>{total_profit_rub:+.2f} ₽</b> (~<b>{profit_kzt:+.0f} ₸</b>)",
        "",
        *finance_review.lines(st),
        f"🤖 <b>АФК-товары:</b> {afk_bot_cnt + afk_nat_cnt} шт. ({afk_bot_rub + afk_nat_rub:.0f} ₽, чист. {afk_bot_profit + afk_nat_profit:+.0f} ₽)",
        f"  • Выдано ботом: <b>{afk_bot_cnt}</b> ({afk_bot_rub:.0f} ₽ | {afk_bot_profit:+.0f} ₽)",
        f"  • Автовыдача FunPay: <b>{afk_nat_cnt}</b> ({afk_nat_rub:.0f} ₽ | {afk_nat_profit:+.0f} ₽)",
        "",
        f"✋ <b>Не-АФК (ручные / API):</b> {man_cnt + s2t_cnt} шт. ({man_rub + s2t_rub:.0f} ₽, чист. {man_profit + s2t_pnl:+.0f} ₽)",
        f"  • Выполнено вручную: <b>{man_cnt}</b> ({man_rub:.0f} ₽ | {man_profit:+.0f} ₽)",
    ]
    if s2t_cnt:
        lines.append(f"  • Через S2T / G3M API: <b>{s2t_cnt}</b> ({s2t_rub:.0f} ₽ | {s2t_pnl:+.0f} ₽)")
    lines.append(f"  • Ожидают отправки (pending): <b>{pending_cnt}</b>")
    if ref_cnt or afk_err_cnt:
        lines.append(
            f"\n↩️ Возвраты: <b>{ref_cnt}</b> ({ref_rub:.0f} ₽) | Ошибки АФК: <b>{afk_err_cnt}</b>"
        )

    by_mkt = dict(st.get("by_marketplace") or {})
    if by_mkt:
        lines.append("\n🏪 <b>По площадкам:</b>")
        for mkt_key, label in (("funpay", "FunPay"), ("playerok", "Playerok")):
            b = by_mkt.get(mkt_key)
            if not b or not b.get("count"):
                continue
            lines.append(
                f"  • {label}: <b>{int(b['count'])} шт.</b> | {float(b['gross_rub']):.0f} ₽ → чист. <b>{float(b['profit_rub']):+.0f} ₽</b>"
            )

    top = list(st.get("top_products") or [])
    if top:
        lines.append("\n🏆 <b>Топ-5 товаров:</b>")
        for idx, item in enumerate(top, start=1):
            lines.append(
                f"  {idx}. {html.escape(str(item['name']))} — <b>{int(item['count'])} шт.</b> ({float(item['rub']):.0f} ₽ | {float(item.get('profit_rub') or 0.0):+.0f} ₽)"
            )

    def _btn(label: str, key: str) -> InlineKeyboardButton:
        prefix = "• " if norm_period == key else ""
        return InlineKeyboardButton(text=f"{prefix}{label}", callback_data=f"stats:{key}")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [_btn("Сегодня", "today"), _btn("7 дней", "7d"), _btn("30 дней", "30d"), _btn("Всё", "all")],
            [
                InlineKeyboardButton(text="📈 Аналитика", callback_data=f"analytics:overview:{norm_period}"),
                InlineKeyboardButton(text="🔄 Обновить", callback_data=f"stats:{norm_period}"),
            ],
            [
                InlineKeyboardButton(text="📜 История", callback_data="nav:history"),
                InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"),
            ],
        ]
    )
    return "\n".join(lines), kb


def _format_analytics_view(
    db: OrderDB,
    config: Config,
    afk_service: AfkDeliveryService | None = None,
    *,
    tab: str = "overview",
    period: str = "7d",
) -> tuple[str, InlineKeyboardMarkup]:
    norm_tab = tab if tab in ("overview", "products", "pricing") else "overview"
    prods = list(afk_service.afk_products or []) if afk_service is not None else None
    data = build_shop_analytics(db, config, afk_products=prods, period=period)
    norm_period = str(data["period"])
    st = data["summary"]

    period_labels = {
        "today": "Сегодня",
        "7d": "За 7 дней",
        "30d": "За 30 дней",
        "all": "За всё время",
    }
    p_lbl = period_labels.get(norm_period, norm_period)

    total_cnt = int(st.get("total_sales_count") or 0)
    gross_rub = float(st.get("total_sales_rub") or 0.0)
    net_rub = float(st.get("total_net_payout_rub") or 0.0)
    cost_rub = float(st.get("total_cost_rub") or 0.0)
    profit_rub = float(st.get("total_profit_rub") or 0.0)
    refunds_cnt = int(st.get("refunded_count") or 0)
    refunds_rub = float(st.get("refunded_rub") or 0.0)

    lines: list[str] = [
        f"📈 <b>Аналитика магазина — {p_lbl}</b>",
        (
            f"Продаж: <b>{total_cnt}</b> (возвр. <b>{refunds_cnt}</b> на {refunds_rub:.0f} ₽) | "
            f"Ср. чек: <b>{data['avg_check_rub']:.0f} ₽</b>"
        ),
        (
            f"Оборот с расчётом — <b>{gross_rub:.2f} ₽</b> → По модели после комиссий <b>{net_rub:.2f} ₽</b> | "
            f"Расходы: <b>{cost_rub:.0f} ₽</b>"
        ),
        f"Расчётная прибыль — <b>{profit_rub:+.2f} ₽</b> (маржа: <b>{data['margin_pct']:.1f}%</b>)",
        "",
    ]

    lines.extend(finance_review.lines(st))
    if norm_tab == "overview":
        daily = list(data.get("daily") or [])
        lines.append("<b>📅 По дням:</b>")
        if not daily:
            lines.append("  За выбранный период закрытых операций нет.")
        else:
            for d in daily[:10]:
                ref_part = f" / ↩️{int(d['refunds_count'])}" if d["refunds_count"] else ""
                lines.append(
                    f"  • <code>{html.escape(str(d['date']))}</code>: "
                    f"<b>{int(d['sales_count'])}</b> шт.{ref_part} | "
                    f"{float(d['gross_rub']):.0f}₽ (расх. {float(d['cost_rub']):.0f}₽) → "
                    f"<b>{float(d['profit_rub']):+.1f} ₽</b>"
                )
        top_p = list(data.get("products") or [])[:5]
        if top_p:
            lines.append("\n<b>🏆 Лидеры периода:</b>")
            for idx, item in enumerate(top_p, start=1):
                lines.append(
                    f"  {idx}. {html.escape(str(item['name']))} — <b>{int(item['sales_count'])} шт.</b> "
                    f"({float(item['gross_rub']):.0f}₽ → <b>{float(item['profit_rub']):+.1f} ₽</b>)"
                )
    elif norm_tab == "products":
        prows = list(data.get("products") or [])
        lines.append(f"<b>📦 Все товары ({len(prows)}):</b>")
        if not prows:
            lines.append("  Продаж за выбранный период не найдено.")
        else:
            for item in prows:
                ref_s = f" | ↩️{int(item['refunds_count'])}" if item["refunds_count"] else ""
                lines.append(
                    f"  • <b>{html.escape(str(item['name']))}</b> [{html.escape(str(item['channel']))}]: "
                    f"<b>{int(item['sales_count'])}</b> шт.{ref_s} | "
                    f"выр. {float(item['gross_rub']):.0f}₽, расх. {float(item['cost_rub']):.0f}₽ → "
                    f"<b>{float(item['profit_rub']):+.1f} ₽</b> ({float(item['margin_pct']):.0f}%)"
                )
    else:
        inv = list(data.get("inventory") or [])
        lines.append("<b>📦 Остатки и фарм (stock-товары):</b>")
        if not inv:
            lines.append("  Нет активных stock-товаров.")
        else:
            for r in inv[:12]:
                sec_part = f" | FP:{int(r['funpay_secrets'])}" if r["funpay_secrets"] else ""
                farm_part = f" | ⚙️{int(r['farming'])}" if r["farming"] else ""
                lines.append(
                    f"  • {html.escape(str(r['name']))}: <b>{int(r['available'])}</b> шт.{sec_part}{farm_part} "
                    f"(PLK {float(r['target_plk']):.0f}₽ / FP {float(r['min_fp']):.0f}₽)"
                )
        recs = list(data.get("recommendations") or [])
        lines.append("\n<b>💡 Рекомендации по ценам и стоку:</b>")
        if not recs:
            lines.append("  Отклонений и дефицита по активным товарам не обнаружено.")
        else:
            for rec in recs:
                lines.append(f"  • {rec}")

    def _pbtn(label: str, key: str) -> InlineKeyboardButton:
        prefix = "• " if norm_period == key else ""
        return InlineKeyboardButton(text=f"{prefix}{label}", callback_data=f"analytics:{norm_tab}:{key}")

    def _tbtn(label: str, key: str) -> InlineKeyboardButton:
        prefix = "• " if norm_tab == key else ""
        return InlineKeyboardButton(text=f"{prefix}{label}", callback_data=f"analytics:{key}:{norm_period}")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                _tbtn("📅 Дни и обзор", "overview"),
                _tbtn("📦 Товары", "products"),
                _tbtn("💡 Цены/сток", "pricing"),
            ],
            [
                _pbtn("Сегодня", "today"),
                _pbtn("7 дней", "7d"),
                _pbtn("30 дней", "30d"),
                _pbtn("Всё", "all"),
            ],
            [
                InlineKeyboardButton(text="🔄 Обновить", callback_data=f"analytics:{norm_tab}:{norm_period}"),
                InlineKeyboardButton(text="💰 Статистика", callback_data=f"stats:{norm_period}"),
                InlineKeyboardButton(text="🏠 Меню", callback_data="nav:home"),
            ],
        ]
    )
    return join_lines_bounded(lines, limit=3900), kb


def _format_afk_overview(
    afk_service: AfkDeliveryService,
    counts: dict[str, int],
    *,
    page: int = 0,
    page_size: int = 12,
) -> tuple[str, InlineKeyboardMarkup]:
    prods = list(afk_service.afk_products or [])
    per_page = max(1, int(page_size))
    total_pages = max(1, (len(prods) + per_page - 1) // per_page)
    cur_page = max(0, min(int(page), total_pages - 1))
    start = cur_page * per_page
    slice_prods = prods[start : start + per_page]

    header = "<b>🤖 АФК-товары (автовыдача)</b>"
    if total_pages > 1:
        header += f" <i>(стр. {cur_page + 1}/{total_pages})</i>"
    lines = [header, ""]
    rows: list[list[InlineKeyboardButton]] = []
    if not prods:
        lines.append("Список в <code>afk_products.json</code> пуст.")
    for prod in slice_prods:
        alias = str(prod["alias"])
        name = str(prod.get("name") or alias)
        mode = str(prod.get("mode") or "shared").lower()
        enabled = prod.get("enabled") is not False
        status_icon = "✅" if enabled else "⏸"
        if mode == "stock":
            cnt = int(counts.get(alias, 0))
            low_thr = int(prod.get("low_stock_threshold") or 3)
            warn = " ⚠️" if enabled and cnt <= low_thr else ""
            mode_info = f"сток: <b>{cnt} шт.</b>{warn}"
            edit_btn_text = f"➕ Сток: {name[:24]}"
        elif mode == "ignore":
            mode_info = "игнор"
            edit_btn_text = None
        else:
            has_text = bool(str(prod.get("delivery_text") or "").strip())
            mode_info = "общий текст ✅" if has_text else "текст не задан ⚠️"
            edit_btn_text = f"✏️ Текст: {name[:24]}"
        lines.append(
            f"{status_icon} <b>{html.escape(name)}</b> (<code>{html.escape(alias)}</code>) — {mode_info}"
        )
        btn_row = [
            InlineKeyboardButton(
                text=f"{'⏸ Выкл' if enabled else '✅ Вкл'} {alias[:16]}",
                callback_data=f"afktoggle:{alias}",
            )
        ]
        if edit_btn_text:
            btn_row.append(
                InlineKeyboardButton(
                    text=edit_btn_text,
                    callback_data=f"afkedit:{alias}",
                )
            )
        rows.append(btn_row)
    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if cur_page > 0:
            nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"afkpage:{cur_page - 1}"))
        if cur_page + 1 < total_pages:
            nav_row.append(InlineKeyboardButton(text="Вперёд ▶️", callback_data=f"afkpage:{cur_page + 1}"))
        if nav_row:
            rows.append(nav_row)
    rows.append([InlineKeyboardButton(text="📈 Поднять лоты FunPay", callback_data="fpraise")])
    return join_lines_bounded(lines, 3900), InlineKeyboardMarkup(inline_keyboard=rows)


def _format_afk_delivery_notice(
    res: dict[str, Any],
    *,
    delivery_outcome: dict[str, Any] | None = None,
) -> tuple[str, InlineKeyboardMarkup | None]:
    delivery = (delivery_outcome or {}).get("delivery") or res.get("delivery") or {}
    did = int(delivery.get("id") or 0)
    ext_ref = html.escape(str(delivery.get("external_ref") or f"#{did}"))
    market = _market_label(delivery.get("marketplace"))
    buyer = html.escape(str(delivery.get("buyer_username") or "покупатель"))
    name = html.escape(str(delivery.get("product_name") or delivery.get("product_alias") or "АФК"))
    qty = int(delivery.get("quantity") or 1)
    sale = float(delivery.get("sale_price_rub") or 0.0)
    mode = str(delivery.get("mode") or "shared")
    alias = str(delivery.get("product_alias") or "")

    kb_rows: list[list[InlineKeyboardButton]] = []
    if res.get("dry_run"):
        text = (
            f"🧪 <b>АФК DRY_RUN {ext_ref}</b> [{market}]\n"
            f"Товар: <b>{name}</b> (x{qty}) | Покупатель: <b>{buyer}</b> | {sale:.0f} ₽\n"
            "Автовыдача в чат не отправлялась (режим DRY_RUN)."
        )
        if did:
            kb_rows.append([InlineKeyboardButton(text="🔁 Повторить выдачу", callback_data=f"afkretry:{did}")])
    elif res.get("out_of_stock"):
        avail = res.get("remaining_stock")
        avail_line = f" (остаток: {avail})" if avail is not None else ""
        text = (
            f"⚠️ <b>АФК-автовыдача {ext_ref} [{market}] — НЕТ СТОКА{avail_line}!</b>\n"
            f"Товар: <b>{name}</b> (x{qty}) | Покупатель: <b>{buyer}</b>\n"
            f"Причина: <code>{html.escape(str(delivery.get('error_text') or 'нет данных'))}</code>"
        )
        row = []
        if alias:
            row.append(InlineKeyboardButton(text="➕ Пополнить / задать", callback_data=f"afkedit:{alias}"))
        if did:
            row.append(InlineKeyboardButton(text="🔁 Повторить выдачу", callback_data=f"afkretry:{did}"))
        if row:
            kb_rows.append(row)
    elif delivery_outcome and not delivery_outcome.get("ok"):
        err = html.escape(str(delivery_outcome.get("error") or "Ошибка отправки"))
        text = (
            f"⚠️ <b>АФК-автовыдача {ext_ref} [{market}] не отправлена!</b>\n"
            f"Товар: <b>{name}</b> (x{qty}) | Покупатель: <b>{buyer}</b>\n"
            f"Ошибка: <code>{err}</code>"
        )
        if did:
            kb_rows.append([InlineKeyboardButton(text="🔁 Повторить выдачу", callback_data=f"afkretry:{did}")])
    else:
        lines = [
            f"🤖✅ <b>АФК-выдача {ext_ref}</b> [{market}]",
            f"Товар: <b>{name}</b> (x{qty}) | Покупатель: <b>{buyer}</b> | {sale:.0f} ₽",
        ]
        if mode == "stock" and res.get("remaining_stock") is not None:
            rem = int(res["remaining_stock"])
            warn = " ⚠️ <b>МАЛО ОСТАТКА!</b>" if res.get("low_stock") else ""
            lines.append(f"Остаток стока: <b>{rem} шт.</b>{warn}")
        if delivery_outcome and delivery_outcome.get("confirmed"):
            lines.append("✅ Сделка на Playerok отмечена выполненной.")
        elif (
            delivery_outcome
            and delivery_outcome.get("ok")
            and str(delivery.get("marketplace") or "") == "playerok"
            and str(delivery.get("external_ref") or "").startswith("PLK-")
            and did
        ):
            lines.append("⏳ <i>Сделка на Playerok ещё не отмечена выполненной — нажмите после выдачи.</i>")
            kb_rows.append(
                [InlineKeyboardButton(text="✅ Выполнено на Playerok", callback_data=f"afkconfirm:{did}")]
            )
        text = "\n".join(lines)

    sup = (res.get("product") or {}).get("supplier")
    if isinstance(sup, dict) and str(sup.get("url") or "").startswith("https://"):
        sup_url = str(sup["url"]).strip()
        sup_name = html.escape(str(sup.get("name") or "Поставщик"))
        sup_price = sup.get("price_rub")
        sup_note = html.escape(str(sup.get("note") or "").strip())
        meta_parts = []
        if sup_price is not None:
            meta_parts.append(f"~{float(sup_price):.2f} ₽")
        if sup_note:
            meta_parts.append(sup_note)
        meta = f" ({', '.join(meta_parts)})" if meta_parts else ""
        text += f"\n🛒 <b>Закуп:</b> <a href=\"{html.escape(sup_url, quote=True)}\">{sup_name}</a>{meta}"
        kb_rows.append([InlineKeyboardButton(text=f"🛒 Выкупить ({sup_name})", url=sup_url)])

    return text, (InlineKeyboardMarkup(inline_keyboard=kb_rows) if kb_rows else None)
