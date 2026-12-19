#!/usr/bin/env python3
"""Safe rate-limited publisher for mass 1-RUB auto-delivery guide lots on FunPay."""
from __future__ import annotations

import argparse
import asyncio
import random
import sys
from typing import Any

import aiohttp
from bs4 import BeautifulSoup

from config import load_afk_products, load_config
from funpay_listener import CookieAwareAccount, extract_funpay_form_fields


def _normalize_text(text: str | None) -> str:
    return " ".join(str(text or "").strip().lower().split())


def _pick_select_option(
    html_text: str,
    field_name: str,
    preferred: tuple[str, ...],
) -> str | None:
    soup = BeautifulSoup(html_text, "html.parser")
    sel = soup.find("select", attrs={"name": field_name})
    if sel is None:
        return None
    options: list[tuple[str, str]] = []
    for opt in sel.find_all("option"):
        val = (opt.get("value") or "").strip()
        if not val:
            continue
        lbl = _normalize_text(opt.get_text(" ", strip=True))
        options.append((val, lbl))
    if not options:
        return None
    for needle in preferred:
        n = _normalize_text(needle)
        if not n:
            continue
        for val, lbl in options:
            if n == lbl or n == val.lower():
                return val
        for val, lbl in options:
            if n in lbl or n in val.lower():
                return val
    return None


def _lot_exists_on_profile(
    existing_lots: list[Any],
    *,
    node_id: int,
    summary_ru: str,
) -> bool:
    target_prefix = _normalize_text(summary_ru[:60])
    for lot in existing_lots:
        sub = getattr(lot, "subcategory", None)
        lot_node = int(getattr(sub, "id", 0) or 0)
        desc = _normalize_text(getattr(lot, "description", ""))
        if lot_node == node_id and target_prefix and target_prefix in desc:
            return True
    return False


async def publish_mass_guides(
    *,
    dry_run: bool = False,
    only_alias: str = "",
    only_node: int = 0,
    limit: int = 0,
    delay_min: float = 9.0,
    delay_max: float = 14.0,
    copies: int = 300,
) -> int:
    cfg = load_config()
    keys = cfg.get_funpay_golden_keys()
    if not keys:
        print("Ошибка: FUNPAY_GOLDEN_KEY не задан в .env.")
        return 1

    delay_lo = max(3.0, float(delay_min))
    delay_hi = max(delay_lo, float(delay_max))
    copies = max(1, min(9999, int(copies)))

    products = [
        p
        for p in load_afk_products()
        if p.get("enabled", True)
        and isinstance(p.get("funpay_lot"), dict)
        and isinstance(p["funpay_lot"].get("nodes"), list)
        and p["funpay_lot"].get("nodes")
    ]
    if only_alias:
        products = [p for p in products if p.get("alias") == only_alias]
    if not products:
        print("Нет подходящих массовых товаров с funpay_lot.nodes.")
        return 1

    acc = CookieAwareAccount(golden_key=keys[0])
    try:
        await acc.get()
        print(f"FunPay аккаунт: {acc.username} (id={acc.id})")
        user = await acc.get_user(acc.id)
        existing_lots = user.get_lots()
        print(f"Текущих лотов на профиле: {len(existing_lots)}")

        get_headers = {"accept": "*/*", "x-requested-with": "XMLHttpRequest"}
        post_headers = {
            "accept": "*/*",
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
            "x-requested-with": "XMLHttpRequest",
        }

        async def _req_retry(method: str, url: str, headers: dict[str, str], payload: dict[str, str]) -> Any:
            last_exc: Exception | None = None
            for wait_s in (0.0, 30.0, 60.0, 120.0):
                if wait_s > 0:
                    print(f"  [429/NET] Пауза {int(wait_s)} сек для защиты от лимитов...", flush=True)
                    await asyncio.sleep(wait_s)
                try:
                    resp = await acc.method(method, url, dict(headers), payload, raise_not_200=False)
                except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                    last_exc = exc
                    continue
                if resp.status_code != 429:
                    return resp
            if last_exc is not None:
                raise last_exc
            return resp

        plan: list[tuple[dict[str, Any], int]] = []
        for prod in products:
            lot_cfg = prod["funpay_lot"]
            summary_ru = str(lot_cfg["summary_ru"])[:95]
            for raw_nid in lot_cfg["nodes"]:
                nid = int(raw_nid)
                if only_node and nid != only_node:
                    continue
                if _lot_exists_on_profile(existing_lots, node_id=nid, summary_ru=summary_ru):
                    continue
                plan.append((prod, nid))
                if limit > 0 and len(plan) >= limit:
                    break
            if limit > 0 and len(plan) >= limit:
                break

        print(f"К публикации запланировано лотов: {len(plan)} (delay={delay_lo:.1f}-{delay_hi:.1f}с, copies={copies})", flush=True)
        if not plan:
            print("Все запланированные лоты уже опубликованы!")
            return 0

        created_ok = 0
        failed = 0
        for idx, (prod, nid) in enumerate(plan, 1):
            alias = prod["alias"]
            lot_cfg = prod["funpay_lot"]
            summary_ru = str(lot_cfg["summary_ru"])[:95]
            summary_en = str(lot_cfg["summary_en"])[:95]

            if dry_run:
                print(f"[{idx}/{len(plan)}] DRY_RUN {alias} -> node={nid} | {summary_ru[:55]}", flush=True)
                continue

            resp = await _req_retry("get", f"lots/offerEdit?node={nid}", get_headers, {})
            if "/account/blocked" in resp.text:
                print(f"ABORT: аккаунт заблокирован FunPay (/account/blocked) на {alias} node={nid}!", flush=True)
                return 2
            if resp.status_code != 200:
                print(f"[{idx}/{len(plan)}] SKIP {alias} node={nid}: HTTP {resp.status_code}", flush=True)
                failed += 1
                await asyncio.sleep(random.uniform(delay_lo, delay_hi))
                continue

            raw_html = resp.text
            fields = extract_funpay_form_fields(raw_html)
            if fields is None:
                msg = BeautifulSoup(raw_html, "html.parser").get_text(" ", strip=True)[:120]
                print(f"[{idx}/{len(plan)}] SKIP {alias} node={nid}: {msg}", flush=True)
                failed += 1
                await asyncio.sleep(random.uniform(delay_lo, delay_hi))
                continue

            pref_type = str(lot_cfg.get("preferred_type") or "").strip()
            pref_candidates = tuple(
                x for x in (pref_type, "Гайды", "Прочее", "Другое", "Услуги", "Дизайн", "Аватарки") if x
            )
            picked_type = _pick_select_option(raw_html, "fields[type]", pref_candidates)
            if picked_type:
                fields["fields[type]"] = picked_type

            secret_line = " ".join(str(lot_cfg.get("secret") or prod["delivery_text"]).splitlines()).strip()
            fields["location"] = "trade"
            fields["price"] = str(prod.get("target_funpay_net_rub") or 1)
            fields["fields[summary][ru]"] = summary_ru
            fields["fields[summary][en]"] = summary_en
            fields["fields[desc][ru]"] = str(lot_cfg["desc_ru"])
            fields["fields[desc][en]"] = str(lot_cfg["desc_en"])
            fields["fields[payment_msg][ru]"] = str(lot_cfg.get("payment_msg_ru") or "")
            fields["fields[payment_msg][en]"] = str(lot_cfg.get("payment_msg_en") or "")
            fields["deactivate_after_sale"] = ""
            fields["active"] = "on"
            fields["auto_delivery"] = "on"
            fields["secrets"] = "\n".join([secret_line] * copies)
            fields["amount"] = str(copies)

            # Small natural pause between opening form and saving it
            await asyncio.sleep(random.uniform(1.2, 2.2))

            save_resp = await _req_retry("post", "lots/offerSave", post_headers, fields)
            try:
                save_json = save_resp.json()
            except Exception:
                save_json = {"error": f"HTTP {save_resp.status_code}: {save_resp.text[:160]}"}

            if save_resp.status_code != 200 or save_json.get("error"):
                print(
                    f"[{idx}/{len(plan)}] ERR {alias} node={nid}: {save_json.get('error') or save_resp.status_code} | {save_json.get('errors')}",
                    flush=True,
                )
                failed += 1
            else:
                created_ok += 1
                print(f"[{idx}/{len(plan)}] OK {alias} node={nid} (copies={copies})", flush=True)

            if idx < len(plan):
                wait_s = random.uniform(delay_lo, delay_hi)
                await asyncio.sleep(wait_s)

        print(f"\nГотово: создано {created_ok}, ошибок/пропусков {failed}.", flush=True)
        return 0 if failed == 0 else 1
    finally:
        await acc.close()


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Безопасная публикация сетки 1-рублёвых гайдов с КД на FunPay")
    parser.add_argument("--dry-run", action="store_true", help="Показать план публикации без создания лотов")
    parser.add_argument("--only", type=str, default="", help="Только один alias товара")
    parser.add_argument("--node", type=int, default=0, help="Только один node_id категории")
    parser.add_argument("--limit", type=int, default=0, help="Ограничить количество создаваемых лотов за запуск")
    parser.add_argument("--delay-min", type=float, default=9.0, help="Мин. КД между лотами в сек (по умолчанию 9)")
    parser.add_argument("--delay-max", type=float, default=14.0, help="Макс. КД между лотами в сек (по умолчанию 14)")
    parser.add_argument("--copies", type=int, default=300, help="Количество копий в автовыдаче secrets (по умолчанию 300)")
    args = parser.parse_args()
    raise SystemExit(
        asyncio.run(
            publish_mass_guides(
                dry_run=args.dry_run,
                only_alias=args.only,
                only_node=args.node,
                limit=args.limit,
                delay_min=args.delay_min,
                delay_max=args.delay_max,
                copies=args.copies,
            )
        )
    )


if __name__ == "__main__":
    main()
