#!/usr/bin/env python3
"""
SHOP2TOPUP + FunPay / Playerok Reseller CLI Bot.
Standard library only (Python 3.10+).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from typing import Any

from config import load_config, load_dotenv, load_products
from db import OrderDB
from pricing import calc_funpay, calc_playerok, recommend_funpay_price
from shop2topup_client import Shop2TopupClient, Shop2TopupError


def get_client() -> Shop2TopupClient:
    key = os.environ.get("S2T_API_KEY", "").strip()
    if not key:
        sys.exit("Ошибка: задай S2T_API_KEY в .env или переменных окружения.")
    return Shop2TopupClient(key)


def get_rate() -> float:
    return float(os.environ.get("USDT_RUB_RATE", "85.0"))


def parse_req_pairs(pairs: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for pair in pairs:
        if "=" not in pair:
            sys.exit(f"Неверный формат поля '{pair}'. Используй key=value (например player_id=12345).")
        k, v = pair.split("=", 1)
        result[k.strip()] = v.strip()
    return result


def extract_unit_price(price_resp: dict[str, Any]) -> str:
    data = price_resp.get("price") or price_resp.get("data") or price_resp
    for k in ("unit_price", "price", "reseller_price"):
        if k in data and data[k] is not None:
            return str(data[k])
    raise RuntimeError(f"Не удалось прочитать цену из ответа: {price_resp}")


def cmd_check(_args: argparse.Namespace) -> None:
    client = get_client()
    acc = client.get_account().get("account") or {}
    print(f"OK | email: {acc.get('email')} | баланс: ${float(acc.get('wallet', 0)):.4f} USD")


def cmd_prices(args: argparse.Namespace) -> None:
    method = load_config().playerok_withdraw_method
    client = get_client()
    rate = args.rate or get_rate()
    products = load_products()
    print(
        f"{'Alias':16} | {'Товар':26} | {'Опт $':>6} | {'Опт ₽':>6} | "
        f"{'FunPay +25%':>11} | {'FP чист.':>9} | {'PLK чист.':>9}"
    )
    print("-" * 102)
    for prod in products:
        item_id = int(prod["item_id"])
        qty = int(prod.get("default_qty", 1))
        try:
            unit_usd = float(extract_unit_price(client.get_item_price(item_id)))
        except Shop2TopupError as exc:
            print(f"{prod['alias']:16} | Ошибка API: {exc}")
            continue
        cost_usd = unit_usd * qty
        rec_fp = recommend_funpay_price(cost_usd, 25.0, usdt_rub_rate=rate, withdraw_batch_rub=args.batch)
        fp = calc_funpay(cost_usd, float(prod["target_funpay_net_rub"]), usdt_rub_rate=rate, withdraw_batch_rub=args.batch)
        plk = calc_playerok(cost_usd, float(prod["target_playerok_price_rub"]), usdt_rub_rate=rate,
                            withdraw_batch_rub=args.batch, withdraw_method=method)
        print(
            f"{prod['alias']:16} | {prod['name'][:26]:26} | ${cost_usd:5.2f} | {cost_usd*rate:5.0f}₽ | "
            f"{rec_fp:9.0f} ₽ | {fp.profit_rub:+7.0f} ₽ | {plk.profit_rub:+7.0f} ₽"
        )


def cmd_catalog(args: argparse.Namespace) -> None:
    client = get_client()
    rate = args.rate or get_rate()
    if args.category_id:
        reqs = client.get_category_requirements(args.category_id)
        req_names = [f"{r.get('field_name')}({r.get('data_type')})" for r in reqs]
        print(f"Поля категории {args.category_id}: {', '.join(req_names) or 'нет (код/ваучер)'}")
        items = client.list_subcategories(args.category_id)
        items.sort(key=lambda x: float(x.get("price") or 999999))
        for it in items:
            price = float(it.get("price") or 0)
            if args.max_usd and price > args.max_usd:
                continue
            stock = "OK" if it.get("in_stock", True) else "OUT"
            iid = it.get("id") or it.get("item_id")
            print(f"  id={iid:<5} | {stock:3} | ${price:6.2f} ({price*rate:6.0f}₽) | {it.get('name')}")
        return

    cats = client.list_categories()
    q = (args.search or "").lower()
    for c in cats:
        label = f"{c.get('big_category_name', '')} — {c.get('name', '')}"
        if q and q not in label.lower():
            continue
        print(f"cat_id={c['id']:<5} | {label}")


def cmd_validate(args: argparse.Namespace) -> None:
    client = get_client()
    reqs = parse_req_pairs(args.req)
    res = client.validate_player(args.item_id, reqs)
    print(json.dumps(res, ensure_ascii=False, indent=2))


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    val = str(raw or "").strip().lower()
    if not val:
        return default
    if val in ("1", "true", "yes", "on", "да"):
        return True
    if val in ("0", "false", "no", "off", "нет"):
        return False
    return default


def cmd_fulfill(args: argparse.Namespace) -> None:
    dry_env = _parse_bool(os.environ.get("DRY_RUN"), True)
    live = getattr(args, "live", False) or (not dry_env)
    dry_run = args.dry_run or not live
    ref = (args.ref or "").strip()
    if not dry_run and not ref:
        sys.exit("Для боевого заказа обязателен --ref с ID заказа FunPay/Playerok.")

    client = get_client()
    db = OrderDB()
    rate = args.rate or get_rate()

    if ref:
        existing = db.find_active_by_external_ref(ref)
        if existing:
            sys.exit(
                f"Стоп (идемпотентность): заказ с ref={ref} уже есть "
                f"(order_id={existing['order_id']}, status={existing['status']})."
            )

    reqs = parse_req_pairs(args.req)
    price_str = extract_unit_price(client.get_item_price(args.item_id))
    unit_usd = float(price_str)
    total_usd = unit_usd * args.qty

    if args.market == "funpay":
        fb = calc_funpay(total_usd, args.sale_rub, usdt_rub_rate=rate, withdraw_batch_rub=args.batch)
    else:
        fb = calc_playerok(total_usd, args.sale_rub, usdt_rub_rate=rate, withdraw_batch_rub=args.batch,
                           withdraw_method=load_config().playerok_withdraw_method)

    print(
        f"Проверка PnL ({fb.marketplace}): опт ${total_usd:.4f} ({fb.cost_rub:.1f}₽) | "
        f"продажа {fb.sale_price_rub:.0f}₽ | чистыми {fb.profit_rub:+.1f}₽ ({fb.roi_pct:+.1f}%)"
    )
    if fb.profit_rub <= 0 and not args.force:
        sys.exit("Отменено: сделка уходит в минус. Если нужно прогнать принудительно — добавь --force.")

    player_name = None
    if not args.skip_validate:
        try:
            val = client.validate_player(args.item_id, reqs)
            pdata = val.get("data") or val.get("player") or {}
            player_name = pdata.get("player_name")
            print(f"Игрок подтверждён: {player_name} | регион: {pdata.get('region')}")
        except Shop2TopupError as exc:
            sys.exit(f"Ошибка проверки игрока: {exc}")

    if dry_run:
        print("DRY_RUN=true: заказ НЕ отправлен, деньги НЕ списаны. Для боевого заказа укажи --live (и DRY_RUN=false).")
        return

    order_id = str(uuid.uuid4())
    db.save_intent(
        order_id=order_id,
        external_ref=ref,
        marketplace=args.market,
        item_id=args.item_id,
        item_name=args.name or f"item_{args.item_id}",
        quantity=args.qty,
        requirements=reqs,
        unit_cost_usd=unit_usd,
        usdt_rub_rate=rate,
        sale_price_rub=args.sale_rub,
        net_payout_rub=fb.net_payout_rub,
        profit_rub=fb.profit_rub,
        player_name=player_name,
    )
    try:
        resp = client.create_order(
            order_id=order_id,
            item_id=args.item_id,
            quantity=args.qty,
            requirements=reqs,
            expected_unit_price=price_str,
        )
    except Shop2TopupError as exc:
        if exc.outcome_unknown:
            db.update_status(order_id, "processing", {"error": str(exc)})
            sys.exit(
                f"SHOP2TOPUP не подтвердил создание заказа {order_id}. "
                f"Проверьте его через order-status --ref {ref}. Причина: {exc}"
            )
        db.update_status(order_id, f"error:{exc.code}", {"error": str(exc)})
        sys.exit(f"Ошибка создания заказа {order_id}: {exc}")

    order_obj = resp.get("order") or resp.get("data") or resp
    status = str(order_obj.get("status", "pending"))
    db.update_status(order_id, status, resp)
    print(f"Заказ создан: order_id={order_id} | status={status}")

    if args.wait:
        for _ in range(10):
            if status in ("completed", "partial", "refunded", "failed"):
                break
            time.sleep(20)
            st_resp = client.get_order(order_id)
            order_obj = st_resp.get("order") or st_resp.get("data") or st_resp
            status = str(order_obj.get("status", status))
            db.update_status(order_id, status, st_resp)
            print(f"Статус {order_id}: {status}")
        if order_obj.get("vouchers"):
            print("Коды/ваучеры:", json.dumps(order_obj["vouchers"], ensure_ascii=False))


def cmd_order_status(args: argparse.Namespace) -> None:
    ref = args.ref.strip()
    row = OrderDB().find_by_external_ref(ref)
    if row is None:
        sys.exit(f"Заказ с ref={ref} не найден.")
    order_id = row["order_id"]
    try:
        uuid.UUID(order_id)
    except ValueError:
        sys.exit(f"Заказ с ref={ref} не относится к SHOP2TOPUP.")
    try:
        resp = get_client().get_order(order_id)
    except Shop2TopupError as exc:
        sys.exit(f"Не удалось проверить SHOP2TOPUP order_id={order_id}: {exc}")
    order = resp.get("order") or resp.get("data") or resp
    status = order.get("status") or "статус отсутствует в ответе"
    print(f"ref={ref} | order_id={order_id} | status={status}")


def cmd_history(args: argparse.Namespace) -> None:
    db = OrderDB()
    summary = db.summary()
    print(
        f"Продаж (все каналы): {summary.get('total_sales_count', 0)} | "
        f"Оборот: {summary.get('total_sales_rub', 0):.0f} ₽ | "
        f"Себест.: {summary.get('total_cost_rub', 0):.0f} ₽ (${summary.get('total_spent_usd', 0):.2f}) | "
        f"Чистая прибыль: {summary.get('total_profit_rub', 0):+.1f} ₽"
    )
    for row in db.recent_financial_events(args.limit):
        print(
            f"{str(row['created_at'])[:19]} | {row['marketplace']!s:8} | {row['status']!s:16} | "
            f"{str(row['item_name'])[:24]:24} | {float(row.get('sale_price_rub') or 0):.0f}₽ "
            f"(PnL {float(row.get('profit_rub') or 0):+.0f}₽) | ref={row.get('external_ref')}"
        )


def build_parser() -> argparse.ArgumentParser:
    default_batch = load_config().withdraw_batch_rub
    p = argparse.ArgumentParser(description="SHOP2TOPUP + FunPay/Playerok Reseller Bot")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("check", help="Проверить API-ключ и баланс кошелька SHOP2TOPUP").set_defaults(func=cmd_check)

    pr = sub.add_parser("prices", help="Выгрузить живые цены из products.json и посчитать маржу")
    pr.add_argument("--rate", type=float, default=None, help="Курс USDT/RUB (по умолчанию из .env)")
    pr.add_argument("--batch", type=float, default=default_batch, help="Сумма вывода на один круг (₽)")
    pr.set_defaults(func=cmd_prices)

    cat = sub.add_parser("catalog", help="Поиск категорий или просмотр товаров по category_id")
    cat.add_argument("--search", type=str, default="", help="Поиск игры по названию")
    cat.add_argument("--category-id", type=int, default=None, help="ID категории для вывода товаров и полей")
    cat.add_argument("--max-usd", type=float, default=None, help="Фильтр по максимальной цене ($)")
    cat.add_argument("--rate", type=float, default=None)
    cat.set_defaults(func=cmd_catalog)

    val = sub.add_parser("validate", help="Проверить ID игрока до создания заказа")
    val.add_argument("--item-id", type=int, required=True)
    val.add_argument("--req", action="append", required=True, help="Поле вида player_id=12345 (можно несколько)")
    val.set_defaults(func=cmd_validate)

    ful = sub.add_parser("fulfill", help="Проверить PnL и отправить заказ в SHOP2TOPUP")
    ful.add_argument("--market", choices=["funpay", "playerok"], default="funpay")
    ful.add_argument("--item-id", type=int, required=True)
    ful.add_argument("--name", type=str, default="")
    ful.add_argument("--qty", type=int, default=1)
    ful.add_argument("--sale-rub", type=float, required=True, help="Сумма к получению на FunPay (или цена на Playerok)")
    ful.add_argument("--ref", type=str, default=None, help="ID заказа на FunPay/Playerok, обязателен в LIVE")
    ful.add_argument("--req", action="append", required=True, help="Поля игрока: --req player_id=... --req zone_id=...")
    ful.add_argument("--batch", type=float, default=default_batch, help="Размер круга вывода (₽)")
    ful.add_argument("--rate", type=float, default=None)
    ful.add_argument("--skip-validate", action="store_true")
    ful.add_argument("--force", action="store_true", help="Разрешить заказ даже при отрицательном PnL")
    ful.add_argument("--wait", action="store_true", help="Ждать итоговый статус заказа (интервал 20с)")
    ful.add_argument("--dry-run", action="store_true", help="Тестовый прогон без списания денег")
    ful.add_argument("--live", action="store_true", help="Боевой режим (перекрывает DRY_RUN=true в .env)")
    ful.set_defaults(func=cmd_fulfill)

    status = sub.add_parser("order-status", help="Проверить статус сохранённого заказа в SHOP2TOPUP")
    status.add_argument("--ref", required=True, help="ID заказа на FunPay/Playerok")
    status.set_defaults(func=cmd_order_status)

    hist = sub.add_parser("history", help="Показать историю заказов и чистую прибыль")
    hist.add_argument("--limit", type=int, default=20)
    hist.set_defaults(func=cmd_history)

    return p


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
