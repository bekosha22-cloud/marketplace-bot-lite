#!/usr/bin/env python3
"""Publish, update, or pause catalog lots on FunPay from products.json."""
from __future__ import annotations

import argparse
import asyncio
import sys
from typing import Any

import aiohttp
from bs4 import BeautifulSoup

from config import (
    load_afk_products,
    load_config,
    load_products,
    match_afk_product_by_lot,
    match_product_by_lot,
)
from funpay_listener import CookieAwareAccount, FunPayBridge
from funpay_listener import extract_funpay_form_fields as _extract_form_fields


async def publish_all(
    *,
    dry_run: bool = False,
    deactivate: bool = False,
    include_disabled: bool = False,
    afk: bool = False,
    raise_lots: bool = False,
    only_alias: str = "",
    golden_key: str = "",
    delay_s: float | None = None,
    skip_existing: bool = False,
    start_from: str = "",
) -> int:
    cfg = load_config()
    effective_key = (golden_key or "").strip() or cfg.funpay_golden_key
    if not effective_key:
        print("Ошибка: FUNPAY_GOLDEN_KEY не задан в .env.")
        return 1
    step_delay_s = max(1.0, float(cfg.funpay_publish_delay if delay_s is None else delay_s))

    products = load_afk_products() if afk else load_products()
    matcher = (
        (lambda desc, items: match_afk_product_by_lot(desc, items, include_disabled=True))
        if afk
        else match_product_by_lot
    )
    acc = CookieAwareAccount(golden_key=effective_key)
    try:
        await acc.get()
        print(f"FunPay аккаунт: {acc.username} (id={acc.id})")

        if raise_lots:
            bridge = FunPayBridge(cfg.funpay_golden_key)
            bridge._account = acc
            bridge._connected = True
            bridge.account_id = acc.id
            bridge.username = acc.username
            res_list = await bridge.raise_all_lots(force=True)
            if not res_list:
                print("Активные лоты для поднятия не найдены.")
            for item in res_list:
                st = item["status"]
                if st == "raised":
                    print(f"OK RAISE [{item['category_name']}]: лоты подняты")
                elif st == "cooldown":
                    print(f"WAIT RAISE [{item['category_name']}]: подождите ~{item.get('wait_s')} сек")
                else:
                    print(f"ERR RAISE [{item['category_name']}]: {item.get('error') or st}")
            return 0

        user = await acc.get_user(acc.id)
        existing_lots = user.get_lots()
        existing_by_alias: dict[str, int] = {}
        for lot in existing_lots:
            matched = matcher(lot.description or "", products)
            if matched and matched["alias"] not in existing_by_alias:
                existing_by_alias[matched["alias"]] = int(lot.id)

        get_headers = {"accept": "*/*", "x-requested-with": "XMLHttpRequest"}
        post_headers = {
            "accept": "*/*",
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
            "x-requested-with": "XMLHttpRequest",
        }

        async def _request_with_429_retry(
            req_method: str,
            url: str,
            headers: dict[str, str],
            payload: dict[str, str],
        ) -> Any:
            last_exc: Exception | None = None
            for delay_step in (0.0, 4.0, 8.0, 15.0):
                if delay_step > 0:
                    await asyncio.sleep(delay_step)
                try:
                    resp = await acc.method(req_method, url, dict(headers), payload, raise_not_200=False)
                except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                    last_exc = exc
                    continue
                if resp.status_code != 429:
                    return resp
            if last_exc is not None:
                raise last_exc
            return resp

        only_target = (only_alias or "").strip()
        start_target = (start_from or "").strip()
        started = not bool(start_target)
        for prod in products:
            alias = prod["alias"]
            if not started:
                if alias == start_target:
                    started = True
                else:
                    continue
            if only_target and alias != only_target:
                continue
            if not only_target and not include_disabled and not deactivate and prod.get("enabled") is False:
                print(f"SKIP {alias}: отключён (enabled=false, добавьте --all чтобы опубликовать)")
                continue
            lot_cfg: dict[str, Any] | None = prod.get("funpay_lot")
            if not lot_cfg:
                print(f"SKIP {alias}: нет секции funpay_lot в products.json")
                continue

            offer_id = existing_by_alias.get(alias)
            if skip_existing and not deactivate and offer_id is not None:
                print(f"SKIP {alias}: уже выставлен (offer_id={offer_id})")
                continue
            if deactivate and offer_id is None:
                print(f"SKIP {alias}: активный лот не найден, отключать нечего")
                continue

            node_id = int(lot_cfg.get("node_id") or 0)
            if node_id <= 0 and offer_id is None:
                print(f"SKIP {alias}: не задан node_id в funpay_lot")
                continue
            edit_url = f"lots/offerEdit?offer={offer_id}" if offer_id else f"lots/offerEdit?node={node_id}"
            resp = await _request_with_429_retry("get", edit_url, get_headers, {})
            if "/account/blocked" in resp.text:
                print(f"ABORT {alias}: аккаунт заблокирован FunPay (/account/blocked)!")
                return 2
            if resp.status_code != 200:
                print(f"SKIP {alias} (node={node_id}): HTTP {resp.status_code}")
                continue

            fields = _extract_form_fields(resp.text)
            if fields is None:
                msg = BeautifulSoup(resp.text, "html.parser").get_text(" ", strip=True)[:140]
                print(f"SKIP {alias} (node={node_id}): {msg}")
                continue

            fields["location"] = "trade"
            fields["price"] = str(prod["target_funpay_net_rub"])
            fields["fields[summary][ru]"] = str(lot_cfg["summary_ru"])[:95]
            fields["fields[summary][en]"] = str(lot_cfg["summary_en"])[:95]
            fields["fields[desc][ru]"] = str(lot_cfg["desc_ru"])
            fields["fields[desc][en]"] = str(lot_cfg["desc_en"])
            fields["fields[payment_msg][ru]"] = str(lot_cfg.get("payment_msg_ru") or "")
            fields["fields[payment_msg][en]"] = str(lot_cfg.get("payment_msg_en") or "")
            fields["deactivate_after_sale"] = ""
            fields["active"] = "" if deactivate else "on"
            if lot_cfg.get("auto_delivery") and not deactivate:
                fields["auto_delivery"] = "on"
                if lot_cfg.get("secrets"):
                    fields["secrets"] = str(lot_cfg["secrets"])
            else:
                fields["auto_delivery"] = ""
            if "amount" in lot_cfg:
                fields["amount"] = str(lot_cfg["amount"])
            for k, v in (lot_cfg.get("extra_fields") or {}).items():
                fields[str(k)] = str(v)

            action_label = "DEACTIVATE" if deactivate else ("UPDATE" if offer_id else "CREATE")
            if dry_run:
                print(f"DRY_RUN {action_label} {alias} -> node={node_id}, price={fields['price']} ₽, auto={fields['auto_delivery'] == 'on'}")
                await asyncio.sleep(1.0)
                continue

            save_resp = await _request_with_429_retry("post", "lots/offerSave", post_headers, fields)
            try:
                save_json = save_resp.json()
            except Exception:
                save_json = {"error": f"HTTP {save_resp.status_code}: {save_resp.text[:160]}"}

            if save_resp.status_code != 200 or save_json.get("error"):
                err_extra = save_json.get("errors")
                print(
                    f"ERR {action_label} {alias}: {save_json.get('error') or save_resp.status_code}"
                    + (f" | errors={err_extra}" if err_extra else "")
                )
            else:
                print(f"OK {action_label} {alias}: node={node_id}, price={fields['price']} ₽")

            await asyncio.sleep(step_delay_s)

        user_after = await acc.get_user(acc.id)
        final_lots = user_after.get_lots()
        print(f"\nИтого на профиле {acc.username} активных лотов: {len(final_lots)}")
        for lot in final_lots:
            print(f"  id={lot.id} | {lot.price} ₽ | {lot.description}")
        return 0
    finally:
        await acc.close()


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Публикация лотов из products.json / afk_products.json на FunPay")
    parser.add_argument("--dry-run", action="store_true", help="Проверить без сохранения на FunPay")
    parser.add_argument("--deactivate", action="store_true", help="Скрыть/отключить существующие лоты")
    parser.add_argument("--all", action="store_true", help="Включить также товары с enabled=false")
    parser.add_argument("--afk", action="store_true", help="Использовать afk_products.json вместо products.json")
    parser.add_argument("--raise", dest="raise_lots", action="store_true", help="Поднять все активные категории лотов на FunPay")
    parser.add_argument("--only", type=str, default="", help="Обработать только один товар по alias")
    parser.add_argument("--golden-key", type=str, default="", help="Переопределить FUNPAY_GOLDEN_KEY из .env")
    parser.add_argument("--delay", type=float, default=None, help="Пауза в секундах между лотами (по умолчанию из FUNPAY_PUBLISH_DELAY)")
    parser.add_argument("--skip-existing", action="store_true", help="Пропускать уже выставленные лоты")
    parser.add_argument("--start-from", type=str, default="", help="Начать обработку с указанного alias")
    args = parser.parse_args()
    raise SystemExit(
        asyncio.run(
            publish_all(
                dry_run=args.dry_run,
                deactivate=args.deactivate,
                include_disabled=args.all,
                afk=args.afk,
                raise_lots=args.raise_lots,
                only_alias=args.only,
                golden_key=args.golden_key,
                delay_s=args.delay,
                skip_existing=args.skip_existing,
                start_from=args.start_from,
            )
        )
    )


if __name__ == "__main__":
    main()
