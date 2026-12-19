"""Shop financial, per-product, daily, inventory, and pricing analytics."""
from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone
from typing import Any

from config import Config, load_afk_products
from db import OrderDB

VALID_PERIODS = ("today", "7d", "30d", "all")


def _period_cutoff_iso(period: str) -> tuple[str, str | None]:
    norm = period if period in VALID_PERIODS else "7d"
    if norm == "today":
        local_midnight = (
            datetime.now()
            .astimezone()
            .replace(hour=0, minute=0, second=0, microsecond=0)
        )
        return norm, local_midnight.astimezone(timezone.utc).isoformat()
    if norm == "7d":
        return norm, (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    if norm == "30d":
        return norm, (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    return "all", None


def _local_date_str(iso_ts: str | None) -> str:
    raw = str(iso_ts or "").strip()
    if not raw:
        return "неизв."
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%Y-%m-%d")
    except ValueError:
        return raw[:10]


def _is_afk_sale_row(row: dict[str, Any]) -> bool:
    st = str(row.get("status") or "")
    err = str(row.get("error_text") or "")
    return st == "sent" or (st == "ignored" and err == "FunPay native auto_delivery enabled")


def build_shop_analytics(
    db: OrderDB,
    config: Config,
    *,
    afk_products: list[dict[str, Any]] | None = None,
    products: list[dict[str, Any]] | None = None,
    period: str = "7d",
) -> dict[str, Any]:
    """Aggregate daily PnL, per-product breakdown, stock coverage, and pricing hints."""
    norm_period, cutoff_iso = _period_cutoff_iso(period)
    summary = db.stats_summary(norm_period)

    where_clause = "WHERE created_at >= ?" if cutoff_iso else ""
    params: tuple[Any, ...] = (cutoff_iso,) if cutoff_iso else ()

    with db._connect() as conn:
        afk_rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT product_alias, product_name, marketplace, status, error_text,
                       quantity, sale_price_rub, cost_rub, net_payout_rub, profit_rub, created_at
                FROM afk_deliveries
                {where_clause}
                """,
                params,
            ).fetchall()
        ]
        ord_rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT item_id, item_name, marketplace, status, quantity,
                       sale_price_rub, total_cost_usd, usdt_rub_rate, net_payout_rub, profit_rub, created_at
                FROM orders
                {where_clause}
                """,
                params,
            ).fetchall()
        ]
        stock_avail = db.count_afk_stock()
        secrets_rows = dict(
            conn.execute(
                "SELECT product_alias, COUNT(*) FROM afk_stock_items WHERE status = 'funpay_secrets' GROUP BY product_alias"
            ).fetchall()
        )
        farming_by_alias: dict[str, int] = {}
        for row in conn.execute(
            """
            SELECT COALESCE(NULLIF(a.assigned_product_alias, ''), c.product_alias, '') AS alias,
                   COUNT(*) AS cnt
            FROM twitch_accounts a
            LEFT JOIN twitch_campaigns c ON c.campaign_id = COALESCE(NULLIF(a.active_campaign_id, ''), a.target_campaign_id)
            WHERE a.status = 'farming'
            GROUP BY alias
            """
        ).fetchall():
            alias_k = str(row[0] or "").strip()
            if alias_k:
                farming_by_alias[alias_k] = int(row[1] or 0)

    daily_map: dict[str, dict[str, Any]] = {}
    prod_map: dict[str, dict[str, Any]] = {}

    def _day_bucket(day_key: str) -> dict[str, Any]:
        return daily_map.setdefault(
            day_key,
            {
                "date": day_key,
                "sales_count": 0,
                "refunds_count": 0,
                "gross_rub": 0.0,
                "net_rub": 0.0,
                "cost_rub": 0.0,
                "profit_rub": 0.0,
            },
        )

    def _prod_bucket(key: str, name: str, channel: str) -> dict[str, Any]:
        return prod_map.setdefault(
            key,
            {
                "alias": key,
                "name": name,
                "channel": channel,
                "sales_count": 0,
                "refunds_count": 0,
                "gross_rub": 0.0,
                "net_rub": 0.0,
                "cost_rub": 0.0,
                "profit_rub": 0.0,
            },
        )

    for r in afk_rows:
        st = str(r.get("status") or "")
        is_sale = _is_afk_sale_row(r)
        is_refund = st == "refunded"
        if not (is_sale or is_refund):
            continue
        day = _day_bucket(_local_date_str(r.get("created_at")))
        alias = str(r.get("product_alias") or "afk")
        name = str(r.get("product_name") or alias)
        prod = _prod_bucket(f"afk:{alias}", name, "АФК")
        sale_rub = float(r.get("sale_price_rub") or 0.0)
        net_rub = float(r.get("net_payout_rub") or 0.0)
        cost_rub = float(r.get("cost_rub") or 0.0)
        profit_rub = float(r.get("profit_rub") or 0.0)
        if is_sale:
            for b in (day, prod):
                b["sales_count"] += 1
                b["gross_rub"] += sale_rub
                b["net_rub"] += net_rub
                b["cost_rub"] += cost_rub
                b["profit_rub"] += profit_rub
        elif is_refund:
            day["refunds_count"] += 1
            prod["refunds_count"] += 1

    for r in ord_rows:
        st = str(r.get("status") or "")
        is_sale = st in ("completed", "manual_completed")
        is_refund = st == "refunded"
        if not (is_sale or is_refund):
            continue
        day = _day_bucket(_local_date_str(r.get("created_at")))
        alias = str(r.get("item_name") or f"item#{r.get('item_id') or 0}")
        name = str(r.get("item_name") or alias)
        prod = _prod_bucket(f"ord:{alias}", name, "API/Ручн.")
        sale_rub = float(r.get("sale_price_rub") or 0.0)
        net_rub = float(r.get("net_payout_rub") or 0.0)
        cost_rub = float(r.get("total_cost_usd") or 0.0) * float(r.get("usdt_rub_rate") or config.usdt_rub_rate)
        profit_rub = float(r.get("profit_rub") or 0.0)
        if is_sale:
            for b in (day, prod):
                b["sales_count"] += 1
                b["gross_rub"] += sale_rub
                b["net_rub"] += net_rub
                b["cost_rub"] += cost_rub
                b["profit_rub"] += profit_rub
        elif is_refund:
            day["refunds_count"] += 1
            prod["refunds_count"] += 1

    daily = sorted(daily_map.values(), key=lambda x: x["date"], reverse=True)
    product_rows = []
    for p in prod_map.values():
        cnt = int(p["sales_count"])
        gross = float(p["gross_rub"])
        profit = float(p["profit_rub"])
        p["avg_price_rub"] = (gross / cnt) if cnt else 0.0
        p["avg_profit_rub"] = (profit / cnt) if cnt else 0.0
        p["margin_pct"] = (profit / gross * 100.0) if gross > 0 else 0.0
        product_rows.append(p)
    product_rows.sort(
        key=lambda x: (-x["profit_rub"], -x["sales_count"], -x["gross_rub"], x["name"])
    )

    afk_list = afk_products if afk_products is not None else load_afk_products()
    del products  # Reserved for future non-AFK S2T analytics extensions.

    inventory: list[dict[str, Any]] = []
    recommendations: list[str] = []
    sold_by_alias = {
        p["alias"].removeprefix("afk:"): p
        for p in product_rows
        if p["alias"].startswith("afk:")
    }

    for prod_cfg in afk_list:
        if prod_cfg.get("enabled") is False:
            continue
        alias = str(prod_cfg.get("alias") or "")
        if not alias:
            continue
        mode = str(prod_cfg.get("mode") or "shared").lower()
        plk_lot = prod_cfg.get("playerok_lot") or {}
        if mode == "stock":
            avail = int(stock_avail.get(alias, 0))
            sec = int(secrets_rows.get(alias, 0))
            farm_cnt = int(farming_by_alias.get(alias, 0))
            inventory.append(
                {
                    "alias": alias,
                    "name": str(prod_cfg.get("name") or alias),
                    "available": avail,
                    "funpay_secrets": sec,
                    "farming": farm_cnt,
                    "target_plk": float(prod_cfg.get("target_playerok_price_rub") or 0),
                    "min_fp": float(prod_cfg.get("min_funpay_net_rub") or 0),
                    "has_plk": bool(plk_lot),
                    "category_query": str(plk_lot.get("category_query") or ""),
                }
            )
            sold_stat = sold_by_alias.get(alias)
            safe_name = html.escape(str(prod_cfg.get("name") or alias))
            if avail == 0 and farm_cnt == 0 and sold_stat and sold_stat["sales_count"] > 0:
                recommendations.append(
                    f"📦 <b>{safe_name}</b>: был спрос ({sold_stat['sales_count']} шт.), сток 0 и не фармится."
                )
            elif avail == 0 and farm_cnt > 0:
                recommendations.append(
                    f"⏳ <b>{safe_name}</b>: в стоке 0, но фармят <b>{farm_cnt} акк.</b>"
                )
        if (
            isinstance(plk_lot, dict)
            and str(plk_lot.get("category_query") or "") == "Аккаунты"
            and alias.startswith("twitch_drops_")
            and str(plk_lot.get("game_query") or "") == "Twitch"
        ):
            safe_name = html.escape(str(prod_cfg.get("name") or alias))
            recommendations.append(
                f"🎯 <b>{safe_name}</b>: на Playerok указана общая категория <code>Twitch/Аккаунты</code> — лучше профильный раздел игры."
            )

    for p in product_rows:
        safe_p_name = html.escape(str(p["name"]))
        if p["sales_count"] > 0 and p["profit_rub"] < 0:
            recommendations.append(
                f"🛑 <b>{safe_p_name}</b>: убыток <b>{p['profit_rub']:+.1f} ₽</b> за период — поднимите цену или проверьте себестоимость."
            )
        elif p["sales_count"] > 0 and p["avg_price_rub"] <= 2.0 and p["refunds_count"] > 0:
            recommendations.append(
                f"💬 <b>{safe_p_name}</b>: на FunPay низкий чек (~{p['avg_price_rub']:.1f} ₽) и есть возвраты ({p['refunds_count']}) — рассмотрите повышение цены на 1–3 ₽."
            )
        elif p["sales_count"] >= 2 and p["avg_profit_rub"] >= 25.0:
            recommendations.append(
                f"🚀 <b>{safe_p_name}</b>: стабильная маржа (<b>+{p['avg_profit_rub']:.0f} ₽/шт.</b>, {p['sales_count']} прод.) — держите в наличии."
            )

    inventory.sort(key=lambda r: (-(r["available"] + r["funpay_secrets"]), -r["farming"], r["name"]))

    total_sales = int(summary.get("total_sales_count") or 0)
    total_gross = float(summary.get("total_sales_rub") or 0.0)
    total_profit = float(summary.get("total_profit_rub") or 0.0)
    return {
        "period": norm_period,
        "summary": summary,
        "avg_check_rub": (total_gross / total_sales) if total_sales else 0.0,
        "margin_pct": (total_profit / total_gross * 100.0) if total_gross > 0 else 0.0,
        "daily": daily,
        "products": product_rows,
        "inventory": inventory,
        "recommendations": recommendations[:8],
    }
