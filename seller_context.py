"""Read-only buyer-facing facts. Never return stock payloads or internal prices."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass

import stock_guard
from config import load_afk_products, match_afk_product_by_lot

log = logging.getLogger(__name__)
STOCK = re.compile(r"налич|есть\b|остал|склад|сток|доступн|комплект|полны[йе]|готов|фарм|попол|автовыдач|можно купить|\d+\s*/\s*\d+", re.I)
PRICE = re.compile(r"цен[ауые]|поч[её]м|стоимост|стоит|сколько .*руб|прайс|сколько (?:штук|остал|акк)", re.I)
MONEY = re.compile(r"скид|торг|дешевле|уступ|возврат|верни|замен|компенсац|оплачу|куплю для вас|закуп", re.I)
ISSUE = re.compile(r"не (?:работа|заход|вход|получ|приш)|неверн|ошибк|проблем|спор\b|обман|слетел", re.I)
PRIVATE = re.compile(
    r"@|https?://|(?:логин|пароль|почта|код|pass(?:word)?|login|token|twitch|email|2fa)\s*[:=|]"
    r"|\b\d{5,}\b|[a-zA-Z0-9_-]{22,}|\S{3,}[:|]\S{4,}|(?:себестоим|прибыль|закупочн)"
    r"|(?:пароль|логин|password|login|токен|token|2fa|код входа)\s+\S*\d\S*"
    r"|\b(?=[a-z0-9]{7,}\b)(?=[a-z0-9]*\d)(?=[a-z0-9]*[a-z])[a-z0-9]+\b", re.I)
GAMES = {
    "rust": r"rust(?:mas)?|раст(?:у|а|е)?",
    "dead_by_daylight": r"dbd|дбд|dead by daylight",
    "world_of_warcraft": r"wow|вов|world of warcraft",
    "marvel_rivals": r"marvel(?: rivals)?|марвел",
    "genshin_impact": r"genshin(?: impact)?|геншин",
    "rainbow_six_siege": r"r6s?|rainbow six(?: siege)?",
    "zenless_zone_zero": r"zzz|zenless zone zero",
}


def public_text(value):
    text = str(value or "").strip()
    return "[данные скрыты]" if PRIVATE.search(text) else text[:1200]


def public_history(history):
    return [{"role": item.get("role", ""), "text": public_text(item.get("text"))}
            for item in history[-8:]]


def needs_review(message, reply, direct=""):
    if PRIVATE.search(reply):
        return True
    if direct and reply == direct:
        return False
    if re.search(r"скидк|сниж[уа]|уступлю|возвращ(?!усь)|верн[уё](?!сь)|заменю|закуп|куплю|оплатил|"
                 r"подтверждаю оплату|отправил|выдал|пароль|код из|[0-9]\s*%", reply, re.I):
        return True
    if MONEY.search(message) and re.search(r"₽|руб|\bда\b|согласен|договорились", reply, re.I):
        return True
    return bool(re.search(r"в наличии|готов[оы]? к выдаче|автовыдач|можете оплачивать|"
                          r"можно оплачивать|есть на складе|сразу после оплаты", reply, re.I))


def choose(text, products):
    if re.search(r"pvp|fps|бинд|конфиг", text, re.I):
        return match_afk_product_by_lot(text, products)
    found = []
    for p in products:
        if p.get("mode") != "stock":
            continue
        game = p["alias"].removeprefix("twitch_drops_")
        pattern = GAMES.get(game, re.escape(game.replace("_", " ")))
        if re.search(rf"\b(?:{pattern})\b", text, re.I):
            found.append(p)
    if found:
        return found[0] if len(found) == 1 else None
    return match_afk_product_by_lot(text, products)


def snapshot(db):
    products = [p for p in load_afk_products() if p.get("enabled", True) or p.get("mode") == "stock"]
    counts = db.count_afk_stock()
    rules = json.loads(db.get_setting(stock_guard.SETTING) or "{}")
    with db._connect() as con:
        progress = dict(con.execute("""
            SELECT a.assigned_product_alias, max(min(a.campaign_minutes,c.max_minutes))
            FROM twitch_accounts a JOIN twitch_campaigns c ON c.campaign_id=a.target_campaign_id
            WHERE a.status='farming' AND c.status='ACTIVE' AND c.max_minutes>0
            AND c.product_alias=a.assigned_product_alias AND c.farm_enabled=1
            AND julianday('now') BETWEEN julianday(c.starts_at) AND julianday(c.ends_at)
            AND julianday(a.last_heartbeat_at) >= julianday('now','-5 minutes')
            GROUP BY a.assigned_product_alias
        """))
    stocks = {}
    for prod in products:
        alias = prod["alias"]
        if prod.get("mode") != "stock":
            continue
        rule = rules.get(alias)
        total = 6 if alias == stock_guard.RUST and rule == "rust56" else (
            sum(len(ids) for ids in rule.values()) if isinstance(rule, dict) else 0)
        n = counts.get(alias, 0) if total else None
        stocks[alias] = (n if prod.get("enabled", True) else 0, total, progress.get(alias))
    return products, stocks


def label(prod):
    return prod["name"].split(" (")[0].replace("Twitch Drops — ", "")


async def prices(bridge, market, products):
    account = getattr(bridge, "_account", None)
    if not account or not getattr(bridge, "is_connected", False) or not getattr(bridge, "account_id", None):
        return {}
    rows = []
    if market == "playerok":
        after = None
        for _ in range(5):
            page = await account.items.search(user_id=bridge.account_id, status="APPROVED",
                                              first=20, after=after)
            rows.extend((item.name, item.price) for item in page.items
                        if str(getattr(item.status, "value", item.status)) == "APPROVED")
            if not page.has_next_page or not page.end_cursor:
                break
            after = page.end_cursor
    else:
        user = await account.get_user(account.id)
        rows = [(lot.description, lot.price) for lot in user.get_lots()]
    result = {}
    for title, price in rows:
        p = match_afk_product_by_lot(title, products)
        if not p or not price or float(price) <= 0:
            continue
        if p["alias"] == stock_guard.RUST and not re.search(r"\b56\b", title):
            continue
        result.setdefault(p["alias"], set()).add(round(float(price), 2))
    return {alias: next(iter(values)) for alias, values in result.items() if len(values) == 1}


async def order_status(db, bridge, market, chat):
    """Use only an order belonging to this seller, marketplace and conversation."""
    acc = getattr(bridge, "_account", None)
    if not acc or not getattr(bridge, "is_connected", False):
        return ""
    if market == "playerok":
        room = await acc.chats.get(str(chat))
        if str(room.id) != str(chat) or not room.deals:
            return ""
        order = await acc.deals.get(room.deals[0].id)
        if str(order.direction) != "OUT" or str((order.raw.get("chat") or {}).get("id")) != str(chat):
            return ""
        if order.has_problem:
            return "Открыта проблема по сделке. Передай продавцу."
    else:
        with db._connect() as con:
            row = con.execute("""
                SELECT external_ref,created_at FROM afk_deliveries WHERE marketplace=? AND chat_id=?
                UNION ALL SELECT external_ref,created_at FROM pending_orders WHERE marketplace=? AND chat_id=?
                ORDER BY created_at DESC LIMIT 1
            """, (market, str(chat))*2).fetchone()
        if not row or not row[0].startswith(bridge.ref_prefix + "-"):
            return ""
        order = await acc.get_order(row[0].split("-", 1)[1])
        if order.seller_id != acc.id or str(await bridge._resolve_chat_id(
                acc, order.buyer_username, order.html)) != str(chat):
            return ""
    status = str(getattr(order.status, "name", order.status))
    return {"PAID": "оплачен", "SENT": "отмечен отправленным", "CLOSED": "закрыт",
            "CONFIRMED": "получение подтверждено", "REFUNDED": "возврат",
            "ROLLED_BACK": "возврат"}.get(status, "")


@dataclass
class Facts:
    text: str
    direct: str = ""
    alias: str = ""
    count: int = 0
    admin: str = ""
    suggested: tuple = ()


async def collect(db, bridge, market, chat, message, history, order_chat, config=None):
    try:
        products, stocks = await asyncio.to_thread(snapshot, db)
    except Exception as exc:
        log.warning("Stock check unavailable (%s)", type(exc).__name__)
        return Facts("Склад недоступен. Не подтверждай наличие и сроки.",
                     "Сейчас не могу проверить остаток. Уточню наличие перед оплатой."
                     if STOCK.search(message) and not order_chat else "")
    lines = ["Остатки по проверенным комплектам. Не считай фарм готовым товаром."]
    prod = choose(message, products)
    bargain = re.search(r"скид|уступ|торг|дешевле", message, re.I)
    question = STOCK.search(message) or PRICE.search(message) or bargain
    if not prod and question and re.match(r"^(?:а |и )?(?:есть|в наличии|сколько|цена|поч[её]м|а когда)\b", message, re.I):
        for item in reversed(history[-4:]):
            if item.get("role") == "buyer" and item.get("text") != message:
                prod = choose(str(item.get("text") or ""), products)
                break
    for p in products:
        if p["alias"] in stocks:
            n, total, minutes = stocks[p["alias"]]
            availability = f"готово {n} шт., состав {total}/{total}" if n else (
                "нет готовых" if n == 0 else "комплект не проверен")
            if minutes is not None:
                availability += f", идёт фарм ({minutes} мин, срок не гарантирован)"
            lines.append(f"{label(p)} — {availability}")
    if order_chat:
        try:
            status = await asyncio.wait_for(order_status(db, bridge, market, chat), 6)
        except Exception:
            status = ""
        lines.append("Статус на площадке — " + (status or "не подтверждён"))
    result = Facts("\n".join(lines))
    if not prod and re.search(r"дроп|drops", message, re.I) and re.search(
            r"каки|что есть|что в наличии|порекоменд|посовет", message, re.I) and not order_chat:
        try:
            offers = await asyncio.wait_for(prices(bridge, market, products), 8)
        except Exception:
            offers = {}
        selected = [p for p in products if p["alias"] in offers and stocks.get(p["alias"], (0,))[0]][:3]
        result.suggested = tuple(p["alias"] for p in selected)
        options = [f"{label(p)} ({offers[p['alias']]:g} ₽)" for p in selected]
        result.direct = ("Сейчас есть " + ", ".join(options) + ". Какая игра вас интересует?"
                         if options else "Уточните игру, пожалуйста. Проверю, есть ли готовый комплект.")
        return result
    if not prod or not question or (MONEY.search(message) and not bargain) or ISSUE.search(message):
        return result
    alias = prod["alias"]
    name = label(prod)
    if alias in stocks:
        count, total, minutes = stocks[alias]
        if alias == stock_guard.RUST and re.search(r"\b(?:5[0-57-9]|15/15)\b", message):
            result.direct = "Уточните, пожалуйста, какой раунд Rust вам нужен? Сейчас проверяю только 56-й."
            return result
        if not count:
            result.direct = (f"Готовых комплектов {name} сейчас нет." if count == 0
                             else f"Пока не могу подтвердить полный комплект {name}.")
            if minutes is not None:
                result.direct += " Сбор наград ещё идёт, точного срока пока нет."
            return result
    try:
        current = (await asyncio.wait_for(prices(bridge, market, products), 8)).get(alias)
    except Exception:
        current = None
    if current:
        result.text += f"\nЦена активного лота {name} — {current:g} ₽. Скидки только через продавца."
    if bargain:
        result.admin = "Скидка требует согласования."
        if config:
            from auto_dumping import build_lot_rules
            try:
                rules = await asyncio.to_thread(build_lot_rules, db, config, products=[], afk_products=[prod])
            except Exception:
                return result
            platform = "playerok" if market == "playerok" else "funpay"
            floor = next((r["min_price_rub"] for r in rules if r["marketplace"] == platform), None)
            if floor is not None:
                result.admin += f" Нижний порог {floor:g} ₽" + (" продавцу." if platform == "funpay" else ".")
                if current and platform == "playerok":
                    result.admin += f" Запас для скидки до {max(0, current - floor):g} ₽."
        return result
    if alias in stocks:
        if current:
            result.alias, result.count = alias, count
            result.direct = f"{name} есть в наличии. Полный комплект {total}/{total}, цена за один — {current:g} ₽."
            if re.search(r"сколько (?:штук|остал|акк)", message, re.I):
                result.direct += f" Доступно {count} шт."
        else:
            result.direct = f"Комплект {name} на складе есть, но активный лот и цену пока не могу подтвердить."
    elif alias.endswith(("_1m", "_7d", "_12m", "_clean_acc")):
        result.direct = (f"{name} стоит {current:g} ₽. " if current else "") + "Перед оплатой нужно уточнить наличие у продавца."
    return result
