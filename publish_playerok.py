#!/usr/bin/env python3
"""Publish, inspect, or promote catalog items on Playerok from products.json."""
from __future__ import annotations

import argparse
import asyncio
import json
import struct
import sys
import zlib
from functools import partial
from pathlib import Path
from typing import Any

from PlayerokAPI import Account, ItemPriority, ItemStatus, PlayerokError
from PlayerokAPI.common.endpoints import DEFAULT_USER_AGENT
from PlayerokAPI.transport import Upload

from config import (
    load_afk_products,
    load_config,
    load_products,
    match_afk_product_by_lot,
    match_product_by_lot,
)

_OBTAINING_TYPES_SHA = "15b0991414821528251930b4c8161c299eb39882fd635dd5adb1a81fb0570aea"
_DATA_FIELDS_SHA = "6fdadfb9b05880ce2d307a1412bc4f2e383683061c281e2b65a93f7266ea4a49"


async def _persisted_gql(acc: Account, op: str, sha: str, variables: dict[str, Any]) -> dict[str, Any]:
    return await acc.http.request(
        "GET",
        "https://playerok.com/graphql",
        params={
            "operationName": op,
            "variables": json.dumps(variables),
            "extensions": json.dumps({"persistedQuery": {"version": 1, "sha256Hash": sha}}),
        },
        headers={"apollo-require-preflight": "true", "x-apollo-operation-name": op},
    )


_PREFERRED_ATTR_VALUES = (
    "pc",
    "steam",
    "with-progress",
    "other",
    "global",
    "ru",
    "standard",
)


async def _call_with_retry(coro_factory: Any, *, label: str = "") -> Any:
    last_exc: Exception | None = None
    for wait_s in (0.0, 20.0, 40.0, 60.0):
        if wait_s > 0:
            print(f"WAIT {label}: пауза {int(wait_s)} сек из-за лимита Playerok...")
            await asyncio.sleep(wait_s)
        try:
            return await coro_factory()
        except PlayerokError as exc:
            msg = str(exc).upper()
            if any(marker in msg for marker in ("429", "TOO_MANY_REQUESTS", "СЛИШКОМ МНОГО", "500", "INTERNAL_SERVER_ERROR", "502", "503", "504")):
                last_exc = exc
                continue
            raise
    assert last_exc is not None
    raise last_exc


async def _resolve_default_attributes(
    acc: Account,
    cat_id: str,
    lot: dict[str, Any],
    cache: dict[str, list[Any]],
) -> dict[str, Any]:
    attrs: dict[str, Any] = dict(lot.get("attributes") or {})
    if not hasattr(acc, "games") or not hasattr(acc.games, "get_category"):
        return attrs
    if cat_id not in cache:
        try:
            full_cat = await acc.games.get_category(category_id=cat_id)
            cache[cat_id] = list(getattr(full_cat, "options", None) or [])
        except Exception:
            cache[cat_id] = []
    def _opt_get(o: Any, key: str, default: Any = None) -> Any:
        return o.get(key, default) if isinstance(o, dict) else getattr(o, key, default)

    by_field: dict[str, list[Any]] = {}
    for opt in cache[cat_id]:
        f = _opt_get(opt, "field")
        if f:
            by_field.setdefault(str(f), []).append(opt)
    for field_name, opts in by_field.items():
        if field_name in attrs:
            continue
        opt0 = opts[0]
        otype = str(_opt_get(opt0, "type", "") or "").upper()
        if otype == "RANGE":
            raw_val = _opt_get(opt0, "value", "0")
            try:
                attrs[field_name] = int(raw_val)
            except (TypeError, ValueError):
                attrs[field_name] = 0
        else:
            picked = next(
                (
                    o
                    for pref in _PREFERRED_ATTR_VALUES
                    for o in opts
                    if str(_opt_get(o, "value", "") or "").lower() == pref
                ),
                opt0,
            )
            val = _opt_get(picked, "value")
            if val is not None:
                attrs[field_name] = [val] if _opt_get(picked, "multiple") else val
    return attrs


async def _resolve_obtaining_and_data_fields(
    acc: Account,
    cat_id: str,
    lot: dict[str, Any],
) -> tuple[str | None, list[dict[str, str]]]:
    obt_id = str(lot.get("obtainingTypeId") or "").strip() or None
    if obt_id is None:
        resp = await _persisted_gql(
            acc,
            "gameCategoryObtainingTypes",
            _OBTAINING_TYPES_SHA,
            {"pagination": {"first": 24, "after": None}, "filter": {"gameCategoryId": cat_id}},
        )
        edges = ((resp.get("data") or {}).get("gameCategoryObtainingTypes") or {}).get("edges") or []
        nodes = [e["node"] for e in edges if isinstance(e, dict) and isinstance(e.get("node"), dict)]
        wanted = str(lot.get("obtaining_query") or "id").lower()
        if wanted in ("офлайн", "оффлайн", "offline"):
            offline_markers = ("офлайн", "оффлайн", "общий", "совмест", "offline")
            picked = next(
                (
                    n
                    for n in nodes
                    if any(m in str(n.get("name") or "").lower() for m in offline_markers)
                    or any(m in str(n.get("description") or "").lower() for m in offline_markers)
                ),
                nodes[0] if nodes else None,
            )
        else:
            picked = next(
                (
                    n
                    for n in nodes
                    if wanted in str(n.get("name") or "").lower()
                    or wanted in str(n.get("description") or "").lower()
                ),
                nodes[0] if nodes else None,
            )
        if picked is not None:
            obt_id = str(picked["id"])

    if lot.get("dataFields") is not None:
        return obt_id, list(lot["dataFields"])

    if obt_id is None:
        return None, []

    df_resp = await _persisted_gql(
        acc,
        "gameCategoryDataFields",
        _DATA_FIELDS_SHA,
        {
            "pagination": {"first": 24, "after": None},
            "filter": {"gameCategoryId": cat_id, "obtainingTypeId": obt_id, "type": "ITEM_DATA"},
        },
    )
    df_edges = ((df_resp.get("data") or {}).get("gameCategoryDataFields") or {}).get("edges") or []
    data_fields: list[dict[str, str]] = []
    default_comment = str(lot.get("comment") or "После оплаты отправьте ваш игровой ID в чат заказа.")
    creds_text = str(lot.get("credentials_text") or "").strip()
    for edge in df_edges:
        node = edge.get("node") if isinstance(edge, dict) else None
        if not isinstance(node, dict) or not node.get("id"):
            continue
        lbl = str(node.get("label") or "").lower()
        if creds_text and any(k in lbl for k in ("данные для входа", "логин", "парол", "информац")):
            data_fields.append({"fieldId": str(node["id"]), "value": creds_text})
        elif node.get("required") or "коммент" in lbl:
            data_fields.append({"fieldId": str(node["id"]), "value": default_comment})
    return obt_id, data_fields


def _build_solid_png(width: int = 800, height: int = 800, rgb: tuple[int, int, int] = (22, 42, 74)) -> bytes:
    """Create a valid minimal RGB PNG image in memory for item cover uploads."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    r, g, b = rgb
    row = b"\x00" + bytes((r, g, b)) * width
    raw = row * height
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, level=6))
        + _chunk(b"IEND", b"")
    )


def _resolve_image_path(lot: dict[str, Any]) -> Path | None:
    raw = str(lot.get("image_path") or "").strip()
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = Path(__file__).resolve().parent / p
    return p if p.exists() else None


def _build_attachments(alias: str, lot: dict[str, Any]) -> list[Upload]:
    img = _resolve_image_path(lot)
    if img is not None:
        return [Upload.from_path(str(img))]
    return [
        Upload(
            content=_build_solid_png(),
            filename=f"{alias}.png",
            content_type="image/png",
        )
    ]

_ACTIVE_STATUS_ORDER = (
    ItemStatus.APPROVED,
    ItemStatus.PENDING_MODERATION,
    ItemStatus.PENDING_APPROVAL,
)
_ACTIVE_STATUSES = set(_ACTIVE_STATUS_ORDER)


async def _fetch_active_items(acc: Account, user_id: str) -> list[Any]:
    seen: set[str] = set()
    active: list[Any] = []
    for st in _ACTIVE_STATUS_ORDER:
        after: str | None = None
        visited: set[str] = set()
        while True:
            page = await acc.items.search(
                user_id=user_id, status=st, first=20, after=after
            )
            for it in page.items:
                if it.id in seen or it.status not in _ACTIVE_STATUSES:
                    continue
                seen.add(it.id)
                active.append(it)
            if not getattr(page, "has_next_page", False):
                break
            after = getattr(page, "end_cursor", None)
            if not after or after in visited:
                raise RuntimeError("Playerok вернул неполный список лотов. Публикация остановлена.")
            visited.add(after)
    return active


def _pick_priority_status(statuses: list[Any], priority_mode: str) -> Any | None:
    if priority_mode == "premium":
        for st in statuses:
            if getattr(st, "type", None) == ItemPriority.PREMIUM:
                return st
    for st in statuses:
        if getattr(st, "type", None) != ItemPriority.DEFAULT:
            continue
        try:
            if float(st.price) == 0:
                return st
        except (AttributeError, ValueError, TypeError, OverflowError):
            continue
    return None


async def _find_game_and_category(
    acc: Account,
    game_query: str,
    category_query: str,
) -> tuple[Any | None, Any | None]:
    games_page = await acc.games.search(name=game_query, first=20)
    games = list(games_page.items)
    if not games:
        return None, None
    q_low = game_query.lower()
    game = next(
        (g for g in games if (g.name or "").lower() == q_low),
        games[0],
    )
    cats = await acc.games.categories(game_id=game.id)
    if not cats:
        return game, None
    cq = (category_query or "").lower()
    cat = next(
        (c for c in cats if cq and cq in (c.name or "").lower()),
        cats[0],
    )
    return game, cat


async def run_cli(args: argparse.Namespace) -> int:
    cfg = load_config()
    use_afk = bool(getattr(args, "afk", False))
    products = load_afk_products() if use_afk else load_products()
    matcher = (
        (lambda desc, items: match_afk_product_by_lot(desc, items, include_disabled=True))
        if use_afk
        else match_product_by_lot
    )

    if args.dry_run and not cfg.playerok_token:
        print("Режим DRY_RUN (PLAYEROK_TOKEN не задан — предпросмотр по products.json):")
        for prod in products:
            alias = prod["alias"]
            if not args.all and prod.get("enabled") is False:
                print(f"  SKIP {alias}: enabled=false (добавьте --all для показа)")
                continue
            lot = prod.get("playerok_lot") or {}
            title = lot.get("title") or prod["name"]
            price = prod["target_playerok_price_rub"]
            print(
                f"  DRY_RUN {alias} | {price} руб. | tariff={args.priority} | "
                f"game='{lot.get('game_query', prod.get('game', ''))}' | {title}"
            )
        return 0

    if not cfg.playerok_token:
        print(
            "Ошибка: PLAYEROK_TOKEN не задан в .env.\n"
            "Как получить токен:\n"
            "  1. Войдите на https://playerok.com в браузере.\n"
            "  2. Нажмите F12 -> Application -> Cookies -> https://playerok.com.\n"
            "  3. Скопируйте значение cookie 'token' и вставьте в PLAYEROK_TOKEN= в .env."
        )
        return 1

    acc = Account(
        token=cfg.playerok_token,
        user_agent=cfg.playerok_user_agent or DEFAULT_USER_AGENT,
        proxy=cfg.playerok_proxy or None,
    )
    try:
        me = await acc.get_me()
        print(f"Playerok аккаунт: {me.username} (id={me.id})")

        if args.list_games:
            page = await acc.games.search(name=args.search or None, first=30)
            for game in page.items:
                print(f"game_id={game.id} | slug={game.slug} | {game.name}")
                if args.search:
                    cats = await acc.games.categories(game_id=game.id)
                    for cat in cats:
                        print(f"    cat_id={cat.id} | {cat.name} (obtaining={cat.obtaining})")
            return 0

        my_items = await _fetch_active_items(acc, me.id)

        if args.list_my_items:
            print(f"Найдено активных лотов на аккаунте: {len(my_items)}")
            for it in my_items:
                print(
                    f"  id={it.id} | {it.status} | {it.price} руб. | {it.name} | {it.url}"
                )
            return 0

        active_by_alias: dict[str, Any] = {}
        for it in my_items:
            if it.status not in _ACTIVE_STATUSES:
                continue
            matched = matcher(it.name or "", products)
            if matched and matched["alias"] not in active_by_alias:
                active_by_alias[matched["alias"]] = it

        only_alias = (getattr(args, "only", "") or "").strip()
        start_from = (getattr(args, "start_from", "") or "").strip()
        started = not bool(start_from)
        step_delay = max(0.5, float(getattr(args, "delay", 1.5) or 1.5))
        cat_options_cache: dict[str, list[Any]] = {}
        for prod in products:
            alias = prod["alias"]
            if not started:
                if alias == start_from:
                    started = True
                else:
                    continue
            if only_alias and alias != only_alias:
                continue
            if not only_alias and not args.all and prod.get("enabled") is False:
                print(f"SKIP {alias}: enabled=false (добавьте --all для публикации)")
                continue

            lot = prod.get("playerok_lot")
            if not lot:
                print(f"SKIP {alias}: нет секции playerok_lot в products.json")
                continue

            price = float(prod["target_playerok_price_rub"])
            title = str(lot["title"])
            description = str(lot["description"])
            existing = active_by_alias.get(alias)

            if existing is not None:
                if not args.update_active:
                    print(
                        f"SKIP {alias}: уже есть активный лот item_id={existing.id} "
                        f"(status={existing.status}, старые/другие лоты не трогаются)"
                    )
                    continue
                if args.dry_run:
                    print(
                        f"DRY_RUN UPDATE_ACTIVE {alias} (item_id={existing.id}, "
                        f"status={existing.status}, price={price} руб.)"
                    )
                    continue
                changes: dict[str, Any] = {
                    "name": title,
                    "description": description,
                    "price": int(round(price)),
                }
                added_attachments: list[Upload] = []
                if _resolve_image_path(lot) is not None:
                    full = await acc.items.get(item_id=existing.id)
                    if full.attachments:
                        changes["removedAttachments"] = [a.id for a in full.attachments]
                    added_attachments = _build_attachments(alias, lot)
                try:
                    updated = await _call_with_retry(
                        partial(
                            acc.items.update,
                            existing.id,
                            changes,
                            added_attachments=added_attachments,
                        ),
                        label=f"UPDATE {alias}",
                    )
                except PlayerokError as exc:
                    print(f"ERR UPDATE {alias} (item_id={existing.id}): {type(exc).__name__}")
                    await asyncio.sleep(step_delay)
                    continue
                print(
                    f"OK UPDATE_ACTIVE {alias}: item_id={updated.id}, price={price} руб., "
                    f"attachments={len(updated.attachments)}"
                )
                await asyncio.sleep(step_delay)
                continue

            cat_id_override = str(lot.get("category_id") or "").strip()
            if cat_id_override:
                game = type("_Game", (), {"name": str(lot.get("game_query") or prod.get("game") or "")})()
                cat = type("_Cat", (), {"id": cat_id_override, "name": str(lot.get("category_query") or "")})()
            else:
                game_q = str(lot.get("game_query") or prod.get("game") or "")
                cat_q = str(lot.get("category_query") or "")
                game, cat = await _find_game_and_category(acc, game_q, cat_q)
            if game is None or cat is None:
                print(f"SKIP {alias}: не найдена игра/категория '{lot.get('game_query')}' / '{lot.get('category_query')}' на Playerok")
                continue

            if args.dry_run:
                print(
                    f"DRY_RUN CREATE {alias} -> game='{game.name}', "
                    f"category='{cat.name}' ({cat.id}), price={price} руб., tariff={args.priority}"
                )
                continue

            extra_fields: dict[str, Any] = {}
            resolved_attrs = await _resolve_default_attributes(acc, cat.id, lot, cat_options_cache)
            if resolved_attrs:
                extra_fields["attributes"] = resolved_attrs
            if hasattr(acc, "http"):
                obt_id, df_list = await _resolve_obtaining_and_data_fields(acc, cat.id, lot)
                if obt_id:
                    extra_fields["obtainingTypeId"] = obt_id
                if df_list:
                    extra_fields["dataFields"] = df_list
            else:
                if lot.get("dataFields"):
                    extra_fields["dataFields"] = list(lot["dataFields"])
                if lot.get("obtainingTypeId"):
                    extra_fields["obtainingTypeId"] = str(lot["obtainingTypeId"])

            try:
                # A timeout or 5xx can follow a committed creation. Never replay it blindly.
                created = await acc.items.create(
                    game_category_id=cat.id,
                    name=title,
                    description=description,
                    price=int(round(price)),
                    fields=extra_fields or None,
                    attachments=_build_attachments(alias, lot),
                )
            except PlayerokError as exc:
                print(f"ERR CREATE {alias}: {type(exc).__name__}")
                continue
            price_int = int(round(price))
            try:
                statuses = await _call_with_retry(
                    partial(acc.items.priority_statuses, price_int, item_id=created.id),
                    label=f"STATUSES {alias}",
                )
            except PlayerokError:
                await asyncio.sleep(1.0)
                statuses = await _call_with_retry(
                    partial(acc.items.priority_statuses, price_int),
                    label=f"STATUSES_FALLBACK {alias}",
                )
            picked = _pick_priority_status(statuses, args.priority)
            if picked is None:
                print(f"WARN CREATE {alias}: создан черновик {created.id}, но тариф не найден")
                continue
            try:
                published = await acc.items.publish(created.id, priority_statuses=[picked.id])
            except PlayerokError as exc:
                print(f"ERR PUBLISH {alias} (draft={created.id}): {type(exc).__name__}")
                continue
            print(
                f"OK CREATE {alias}: item_id={published.id}, status={published.status}, "
                f"price={price} руб., tariff={picked.type} ({picked.price} руб.), url={getattr(published, 'url', '')}"
            )
            await asyncio.sleep(step_delay)

        return 0
    finally:
        await acc.aclose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Управление лотами на Playerok из products.json")
    parser.add_argument("--list-games", action="store_true", help="Найти игры и категории Playerok")
    parser.add_argument("--search", type=str, default="", help="Поиск игры по названию для --list-games")
    parser.add_argument("--list-my-items", action="store_true", help="Показать текущие лоты на аккаунте")
    parser.add_argument("--dry-run", action="store_true", help="Предпросмотр без создания/публикации")
    parser.add_argument(
        "--priority",
        choices=["free", "premium"],
        default="free",
        help="Тариф публикации: free (бесплатный DEFAULT) или premium (+25 руб.)",
    )
    parser.add_argument(
        "--update-active",
        action="store_true",
        help="Обновить название/описание/цену у уже активных лотов (старые/снятые не поднимаются)",
    )
    parser.add_argument(
        "--only",
        type=str,
        default="",
        help="Опубликовать только один товар по alias (например: wos_99)",
    )
    parser.add_argument("--all", action="store_true", help="Включить товары с enabled=false")
    parser.add_argument("--afk", action="store_true", help="Использовать afk_products.json вместо products.json")
    parser.add_argument("--delay", type=float, default=2.0, help="Пауза в секундах между лотами (по умолчанию 2.0)")
    parser.add_argument("--start-from", type=str, default="", help="Начать публикацию с указанного alias")
    return parser


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args()
    raise SystemExit(asyncio.run(run_cli(args)))


if __name__ == "__main__":
    main()
