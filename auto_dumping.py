"""Safe configurable Auto-Dumping (Auto-Repricer) for Playerok and FunPay."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from aioFunPayAPI.common.enums import SubCategoryTypes
from bs4 import BeautifulSoup
from PlayerokAPI import ItemPriority, ItemStatus, PlayerokError

from config import (
    Config,
    load_afk_products,
    load_products,
    match_afk_product_by_lot,
    match_product_by_lot,
)
from db import OrderDB
from funpay_listener import extract_funpay_form_fields, funpay_save_error
from pricing import recommend_funpay_price, recommend_playerok_price

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_MIN = 15
DEFAULT_STEP_RUB = 1
DEFAULT_MAX_DROP_RUB = 5
DEFAULT_LOT_COOLDOWN_MIN = 20
DEFAULT_FUNPAY_DISPLAY_RATIO = 1.10

# Smart category-specific title filters so we only compete against comparable offers.
DEFAULT_COMPETITOR_FILTERS: dict[str, dict[str, tuple[str, ...]]] = {
    "gemini_3m": {
        "match": ("3 мес", "3м", "3m", "3 month", "90 дн"),
        "exclude": ("1 мес", "12 мес", "год", "ultra", "ультра", "готовый акк", "новый акк", "выдача акк"),
    },
    "adobe_express_12m": {
        "match": ("express", "экспресс"),
        "exclude": ("photoshop", "creative cloud", "premiere", "illustrator"),
    },
    "canva_pro_1m": {
        "match": ("canva", "канва"),
        "exclude": ("12 мес", "год", "навсегда"),
    },
    "duolingo_super_1m": {
        "match": ("super", "супер"),
        "exclude": ("max", "макс", "12 мес", "год"),
    },
    "chatgpt_sub_1m": {
        "match": ("chatgpt", "gpt", "чатгпт"),
        "exclude": ("12 мес", "год", "200", "500"),
    },
    "capcut_pro_7d": {
        "match": ("capcut", "капкат"),
        "exclude": ("год", "12 мес", "6 мес"),
    },
    "spotify_clean_acc": {
        "match": ("spotify", "спотифай"),
        "exclude": ("premium", "премиум", "12 мес", "год", "duo", "family", "семья"),
    },
    "perplexity_pro_1m": {
        "match": ("perplexity", "перплексити"),
        "exclude": ("12 мес", "год"),
    },
    "chatgpt_clean_acc": {
        "match": ("chatgpt", "gpt", "чатгпт"),
        "exclude": ("plus", "pro", "подписк", "12 мес", "год", "общий"),
    },
    "capcut_clean_acc": {
        "match": ("capcut", "капкат"),
        "exclude": ("pro", "про", "подписк", "год", "12 мес"),
    },
    "perplexity_clean_acc": {
        "match": ("perplexity", "перплексити"),
        "exclude": ("pro", "про", "подписк", "год", "12 мес"),
    },
    "twitch_clean_acc": {
        "match": ("twitch", "твич"),
        "exclude": ("drops", "дропс", "саб", "sub", "компаньон", "affiliate"),
    },
    "roblox_studio_scripts": {
        "match": ("скрипт", "script", "lua", "luau", "roblox", "роблокс"),
        "exclude": (),
    },
    "discord_bot_custom": {
        "match": ("бот", "bot"),
        "exclude": (),
    },
    "discord_server_setup": {
        "match": ("сервер", "настройк", "создани", "оформлен"),
        "exclude": (),
    },
    "telegram_bot_custom": {
        "match": ("бот", "bot", "python"),
        "exclude": ("фикс", "баг", "bugfix", "vps", "хостинг", "перенос"),
    },
    "python_bot_bugfix": {
        "match": ("фикс", "баг", "исправлен", "доработк", "bug", "error"),
        "exclude": ("vps", "перенос", "хостинг"),
    },
    "bot_vps_deploy": {
        "match": ("vps", "хостинг", "деплой", "deploy", "перенос", "systemd"),
        "exclude": (),
    },
    "minecraft_server_plugins": {
        "match": ("настройк", "плагин", "сборк", "перевод", "сервер"),
        "exclude": (),
    },
    "steam_profile_design": {
        "match": ("оформлен", "витрин", "аватар", "иллюстрац", "профил"),
        "exclude": ("гайд", "инструкц"),
    },
    "minecraft_ready_pack": {
        "match": ("сборк", "конфиг", "гайд", "luckperms", "пак", "оптимизац"),
        "exclude": ("аккаунт", "ключ", "лиценз"),
    },
    "roblox_ready_pack": {
        "match": ("пак", "скрипт", "систем", "плагин", "готовы"),
        "exclude": ("аккаунт", "робукс", "robux"),
    },
    "steam_ready_pack": {
        "match": ("гайд", "витрин", "инструкц", "пак"),
        "exclude": ("аккаунт", "ключ", "баланс"),
    },
    "ai_design_cover": {
        "match": ("превью", "аватар", "обложк", "баннер", "дизайн", "арт"),
        "exclude": (),
    },
    "twitch_drops_rust": {
        "match": ("56 round", "56 раунд", "раунд 56", "56-й", "56", "rustmas", "season's beatings", "6/6", "6 скинов"),
        "exclude": (
            "только инструкц",
            "без аккаунта",
            "способ",
            "предзаказ",
            "preorder",
            "51 round",
            "51 раунд",
            "52 round",
            "52 раунд",
            "53 round",
            "53 раунд",
            "54 round",
            "54 раунд",
            "55 round",
            "55 раунд",
            "раунд 55",
            "charity",
        ),
    },
    "twitch_drops_genshin_impact": {
        "match": ("genshin", "геншин", "v7.3", "7.3", "дроп", "drops"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ", "примогем", "кристалл"),
    },
    "twitch_drops_rainbow_six_siege": {
        "match": ("rainbow", "r6s", "r6", "freeze", "дроп", "drops"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ", "кредит", "ключ"),
    },
    "cs2_fps_pack": {
        "match": ("fps", "буст", "конфиг", "настройк", "оптимиз", "прицел", "пак"),
        "exclude": ("аккаунт", "прайм", "prime", "скин", "skin", "буст звания", "faceit"),
    },
    "rust_pvp_pack": {
        "match": ("бинд", "fps", "фпс", "конфиг", "настройк", "оптимиз", "пак"),
        "exclude": ("аккаунт", "ключ", "скин", "twitch", "твич", "раунд"),
    },
    "ai_prompts_pack": {
        "match": ("промпт", "prompt", "пак", "гайд", "инструкц", "chatgpt"),
        "exclude": ("аккаунт", "подписк", "plus", "pro", "ключ"),
    },
    "valorant_fps_pack": {
        "match": ("прицел", "fps", "фпс", "настройк", "оптимиз", "пак", "сенс"),
        "exclude": ("аккаунт", "буст", "открыт", "уровен", "vp", "поинт"),
    },
    "fortnite_fps_pack": {
        "match": ("fps", "фпс", "performance", "input", "бинд", "настройк", "оптимиз", "пак"),
        "exclude": ("аккаунт", "в-бакс", "vbuck", "буст", "прокачк", "набор", "скин"),
    },
    "gta5_fps_pack": {
        "match": ("fps", "фпс", "settings", "оптимиз", "настройк", "фриз", "пак"),
        "exclude": ("аккаунт", "вирт", "доллар", "накрут", "буст", "ключ", "промокод"),
    },
    "dota2_fps_pack": {
        "match": ("конфиг", "autoexec", "fps", "фпс", "бинд", "настройк", "оптимиз", "пак"),
        "exclude": ("аккаунт", "буст", "ммр", "mmr", "калибровк", "аркана", "сет"),
    },
    "twitch_drops_escape_from_tarkov": {
        "match": ("hold the point", "drops", "дроп", "кейс", "case", "ящик"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ"),
    },
    "twitch_drops_marvel_rivals": {
        "match": (
            "10в1",
            "10 в 1",
            "10/10",
            "10 наград",
            "10 rewards",
            "black widow",
            "ignite",
            "grand finals",
            "season 11.5",
        ),
        "exclude": (
            "только инструкц",
            "без аккаунта",
            "предзаказ",
            "4в1",
            "4 в 1",
            "4/4",
            "4 / 4",
            "4 наград",
            "4 уникальн",
            "6в1",
            "6 в 1",
            "6/6",
            "6 наград",
        ),
    },
    "twitch_drops_overwatch": {
        "match": ("chasing shadows", "s6:", "s6 ", "pachiqueen", "pachimattra", "kirimari"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ", "reign of talon", "world finals"),
    },
    "twitch_drops_dead_by_daylight": {
        "match": ("terrifier", "art claus", "clown charm", "beatings"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ"),
    },
    "twitch_drops_world_of_warcraft": {
        "match": ("seafoam grrgle", "grrgle"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ"),
    },
    "twitch_drops_path_of_exile_2": {
        "match": ("1.0 drops", "1.0 week", "week 1", "caged hatchling", "corruption harvester", "hatchling"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ", "cota", "mystery box", "azmeri", "havenwood"),
    },
    "twitch_drops_sea_of_thieves": {
        "match": ("season 22", "s22", "xmas 2026", "twilight hunter", "frozen horizon", "feline gloves", "sotskull"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ", "season 20", "season 21"),
    },
    "twitch_drops_the_outlast_trials": {
        "match": ("project cerberus", "cerberus", "soundforce", "liliya", "fernand"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ"),
    },
    "twitch_drops_the_finals": {
        "match": ("holidays gifts", "plaid company", "ring responsibly", "fir the record"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ", "nvidia"),
    },
    "twitch_drops_warhammer_40_000_space_marine_ii": {
        "match": ("astartes ii", "retributors", "celebration"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ", "darktide", "porphyr"),
    },
    "twitch_drops_arc_raiders": {
        "match": ("winter 2026", "arc logo", "arc duck"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ", "riven tides", "space blaster", "spinning top"),
    },
    "twitch_drops_zenless_zone_zero": {
        "match": ("v3.4", "3.4", "zenless", "zzz", "полихром"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ", "крутки", "аккаунт с крут"),
    },
    "twitch_drops_warhammer_40_000_darktide": {
        "match": ("darktide", "novitiate", "celebration"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ", "space marine"),
    },
    "twitch_drops_apex_legends": {
        "match": ("holiday mode", "apex", "дроп", "drops"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ", "монет", "буст"),
    },
    "twitch_drops_warframe": {
        "match": ("xenoflora", "warframe", "дроп", "drops"),
        "exclude": ("только инструкц", "без аккаунта", "предзаказ", "платин", "буст"),
    },
}


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on", "да"):
        return True
    if val in ("0", "false", "no", "off", "нет"):
        return False
    return default


def _parse_int(raw: str | None, default: int, *, min_val: int, max_val: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        val = int(float(raw.strip().replace(",", ".")))
    except ValueError:
        return default
    return max(min_val, min(max_val, val))


def _parse_step_rub(
    raw: Any,
    default: float,
    *,
    min_val: float = 0.01,
    max_val: float = 10000.0,
) -> float | int:
    if raw is None:
        return default
    txt = str(raw).strip()
    if not txt:
        return default
    try:
        parsed = float(txt.replace(",", "."))
    except ValueError:
        return default
    if not math.isfinite(parsed):
        return default
    val = round(max(min_val, min(max_val, parsed)), 2)
    return int(val) if val.is_integer() else val


def _load_json_dict(raw: str | None) -> dict[str, Any]:
    txt = (raw or "").strip()
    if not txt:
        return {}
    try:
        data = json.loads(txt)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def rule_key(marketplace: str, alias: str) -> str:
    return f"{str(marketplace).strip().lower()}:{str(alias).strip()}"


def get_dumping_settings(db: OrderDB) -> dict[str, Any]:
    return {
        "enabled": _parse_bool(db.get_setting("dumping_enabled"), False),
        "playerok_enabled": _parse_bool(db.get_setting("dumping_playerok_enabled"), True),
        "funpay_enabled": _parse_bool(db.get_setting("dumping_funpay_enabled"), True),
        "interval_min": _parse_int(
            db.get_setting("dumping_interval_min"),
            DEFAULT_INTERVAL_MIN,
            min_val=5,
            max_val=120,
        ),
        "step_rub": _parse_step_rub(
            db.get_setting("dumping_step_rub"),
            DEFAULT_STEP_RUB,
            min_val=0.01,
            max_val=10000.0,
        ),
        "max_drop_rub": _parse_int(
            db.get_setting("dumping_max_drop_rub"),
            DEFAULT_MAX_DROP_RUB,
            min_val=0,
            max_val=10000,
        ),
        "raise_back": _parse_bool(db.get_setting("dumping_raise_back"), True),
        "only_online_funpay": _parse_bool(db.get_setting("dumping_only_online_funpay"), True),
        "only_premium_playerok": _parse_bool(db.get_setting("dumping_only_premium_playerok"), False),
        "lot_cooldown_min": _parse_int(
            db.get_setting("dumping_lot_cooldown_min"),
            DEFAULT_LOT_COOLDOWN_MIN,
            min_val=0,
            max_val=1440,
        ),
    }


def set_dumping_setting(db: OrderDB, key: str, value: Any) -> dict[str, Any]:
    if key == "enabled":
        db.set_setting("dumping_enabled", "1" if bool(value) else "0")
    elif key == "playerok_enabled":
        db.set_setting("dumping_playerok_enabled", "1" if bool(value) else "0")
    elif key == "funpay_enabled":
        db.set_setting("dumping_funpay_enabled", "1" if bool(value) else "0")
    elif key == "raise_back":
        db.set_setting("dumping_raise_back", "1" if bool(value) else "0")
    elif key == "only_online_funpay":
        db.set_setting("dumping_only_online_funpay", "1" if bool(value) else "0")
    elif key == "only_premium_playerok":
        db.set_setting("dumping_only_premium_playerok", "1" if bool(value) else "0")
    elif key == "interval_min":
        val = max(5, min(120, int(value)))
        db.set_setting("dumping_interval_min", str(val))
    elif key == "step_rub":
        val = _parse_step_rub(value, DEFAULT_STEP_RUB, min_val=0.01, max_val=10000.0)
        db.set_setting("dumping_step_rub", str(val))
    elif key == "max_drop_rub":
        val = max(0, min(10000, int(value)))
        db.set_setting("dumping_max_drop_rub", str(val))
    elif key == "lot_cooldown_min":
        val = max(0, min(1440, int(value)))
        db.set_setting("dumping_lot_cooldown_min", str(val))
    else:
        raise ValueError(f"Unknown dumping setting: {key}")
    return get_dumping_settings(db)


def _get_all_overrides(db: OrderDB) -> dict[str, dict[str, Any]]:
    raw = _load_json_dict(db.get_setting("dumping_overrides"))
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


def get_lot_override(db: OrderDB, marketplace: str, alias: str) -> dict[str, Any]:
    return dict(_get_all_overrides(db).get(rule_key(marketplace, alias), {}))


def set_lot_override(
    db: OrderDB,
    marketplace: str,
    alias: str,
    patch: dict[str, Any],
) -> dict[str, Any]:
    overrides = _get_all_overrides(db)
    rk = rule_key(marketplace, alias)
    current = dict(overrides.get(rk, {}))
    for k, v in patch.items():
        if v is None:
            current.pop(k, None)
        else:
            current[k] = v
    if current:
        overrides[rk] = current
    else:
        overrides.pop(rk, None)
    db.set_setting("dumping_overrides", json.dumps(overrides, ensure_ascii=False))
    return current


def get_dumping_state(db: OrderDB) -> dict[str, dict[str, Any]]:
    raw = _load_json_dict(db.get_setting("dumping_state"))
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


def save_dumping_state(db: OrderDB, state: dict[str, dict[str, Any]]) -> None:
    db.set_setting("dumping_state", json.dumps(state, ensure_ascii=False))


def _default_filters_for_product(prod: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    alias = str(prod.get("alias") or "").strip()
    if alias in DEFAULT_COMPETITOR_FILTERS:
        preset = DEFAULT_COMPETITOR_FILTERS[alias]
        return tuple(preset["match"]), tuple(preset["exclude"])

    kws: list[str] = []
    for src in (prod.get("keywords") or [], prod.get("funpay_keywords") or []):
        for item in src:
            s = str(item).strip().lower()
            if s and s not in kws:
                kws.append(s)
    if not kws and prod.get("name"):
        kws.append(str(prod["name"]).strip().lower())
    return tuple(kws), ()


def _round_to_clean_rub(value: float, *, step: int = 5) -> int:
    return int(round(float(value) / step) * step)


def _clean_price_num(value: float) -> int | float:
    rounded = round(float(value), 2)
    return int(rounded) if rounded.is_integer() else rounded


def build_lot_rules(
    db: OrderDB,
    config: Config,
    *,
    products: list[dict[str, Any]] | None = None,
    afk_products: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build merged per-lot repricing rules from catalogs and DB overrides."""
    main_items = list(products) if products is not None else load_products()
    afk_items = list(afk_products) if afk_products is not None else load_afk_products()
    overrides = _get_all_overrides(db)

    combined: list[tuple[dict[str, Any], bool]] = [
        (p, False) for p in main_items if p.get("enabled") is not False
    ] + [
        (p, True) for p in afk_items if p.get("enabled") is not False
    ]

    rules: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for prod, is_afk in combined:
        alias = str(prod.get("alias") or "").strip()
        if not alias:
            continue
        name = str(prod.get("name") or alias).strip()
        cost_usd = float(prod.get("manual_cost_usd") or 0.0)
        cost_rub = float(prod.get("cost_rub") or 0.0)
        if cost_usd <= 0 and cost_rub > 0:
            cost_usd = cost_rub / max(float(config.usdt_rub_rate or 87.0), 1.0)
        sale_fee_pct = float(prod.get("playerok_fee_pct") or 0.10)
        withdraw_batch = float(getattr(config, "withdraw_batch_rub", 1000.0) or 1000.0)
        default_match, default_exclude = _default_filters_for_product(prod)

        plk_lot = prod.get("playerok_lot")
        if isinstance(plk_lot, dict) and prod.get("target_playerok_price_rub"):
            rk = rule_key("playerok", alias)
            if rk not in seen_keys:
                seen_keys.add(rk)
                target = float(prod["target_playerok_price_rub"])
                if prod.get("min_playerok_price_rub"):
                    floor_val = max(90, int(math.ceil(float(prod["min_playerok_price_rub"]))))
                    ceil_val = max(int(round(target * 1.25)), floor_val + 50)
                elif cost_usd > 0:
                    min_profit_rub = max(30.0, round(cost_usd * config.usdt_rub_rate * 0.35, 2))
                    floor_val = int(
                        recommend_playerok_price(
                            cost_usd,
                            target_profit_rub=min_profit_rub,
                            usdt_rub_rate=config.usdt_rub_rate,
                            sale_fee_pct=sale_fee_pct,
                            withdraw_method=getattr(config, "playerok_withdraw_method", "foreign_card"),
                            withdraw_batch_rub=withdraw_batch,
                            use_premium=True,
                            min_price_rub=90.0,
                            price_step_rub=1.0,
                        )
                    )
                    ceil_val = max(int(round(target * 1.25)), floor_val + 50)
                else:
                    # Zero-cost services use Playerok's 90 RUB platform minimum so dumping stays competitive.
                    floor_val = 90
                    ceil_val = max(149, int(round(target * 1.25)))
                if prod.get("max_playerok_price_rub"):
                    ceil_val = max(floor_val, int(round(float(prod["max_playerok_price_rub"]))))
                ov = overrides.get(rk, {})
                min_p = float(ov.get("min_price_rub", floor_val))
                max_p = max(min_p, float(ov.get("max_price_rub", ceil_val)))
                match_kws = tuple(str(x).lower() for x in (ov.get("match_keywords") or default_match) if str(x).strip())
                excl_kws = tuple(str(x).lower() for x in (ov.get("exclude_keywords") or default_exclude) if str(x).strip())
                rules.append(
                    {
                        "key": rk,
                        "marketplace": "playerok",
                        "alias": alias,
                        "name": name,
                        "is_afk": is_afk,
                        "enabled": bool(ov.get("enabled", True)),
                        "target_price_rub": int(round(target)),
                        "min_price_rub": int(round(min_p)),
                        "max_price_rub": int(round(max_p)),
                        "category_id": str(plk_lot.get("category_id") or "").strip(),
                        "match_keywords": match_kws,
                        "exclude_keywords": excl_kws,
                    }
                )

        fp_lot = prod.get("funpay_lot")
        if isinstance(fp_lot, dict) and prod.get("target_funpay_net_rub") and int(fp_lot.get("node_id") or 0) > 0:
            rk = rule_key("funpay", alias)
            if rk not in seen_keys:
                seen_keys.add(rk)
                target = float(prod["target_funpay_net_rub"])
                if prod.get("min_funpay_net_rub"):
                    floor_val_f = float(prod["min_funpay_net_rub"])
                    default_ceil_f = max(round(target * 1.25, 2), round(floor_val_f + 50.0, 2))
                elif cost_usd > 0:
                    rec_floor = recommend_funpay_price(
                        cost_usd,
                        target_roi_pct=35.0,
                        usdt_rub_rate=config.usdt_rub_rate,
                        withdraw_batch_rub=withdraw_batch,
                    )
                    min_profit_floor = recommend_funpay_price(
                        cost_usd,
                        target_profit_rub=30.0,
                        usdt_rub_rate=config.usdt_rub_rate,
                        withdraw_batch_rub=withdraw_batch,
                        price_step_rub=1.0,
                    )
                    floor_val_f = max(rec_floor, min_profit_floor)
                    if alias == "gemini_3m":
                        floor_val_f = max(329.0, floor_val_f)
                    default_ceil_f = max(round(target * 1.25, 2), round(floor_val_f + 50.0, 2))
                else:
                    # FunPay allows low prices (unlike Playerok's 90 RUB minimum);
                    # use the 1 RUB net platform minimum (~1.1-1.2 RUB display) for zero-cost services/packs.
                    floor_val_f = float(min(int(round(target)), 1))
                    default_ceil_f = float(
                        max(int(floor_val_f) + 20, _round_to_clean_rub(target * 1.25, step=5))
                    )
                ceil_val_f = (
                    float(prod["max_funpay_net_rub"])
                    if prod.get("max_funpay_net_rub")
                    else default_ceil_f
                )
                ov = overrides.get(rk, {})
                min_p_f = _clean_price_num(float(ov.get("min_price_rub", floor_val_f)))
                max_p_f = _clean_price_num(max(float(min_p_f), float(ov.get("max_price_rub", ceil_val_f))))
                match_kws = tuple(str(x).lower() for x in (ov.get("match_keywords") or default_match) if str(x).strip())
                excl_kws = tuple(str(x).lower() for x in (ov.get("exclude_keywords") or default_exclude) if str(x).strip())
                rules.append(
                    {
                        "key": rk,
                        "marketplace": "funpay",
                        "alias": alias,
                        "name": name,
                        "is_afk": is_afk,
                        "enabled": bool(ov.get("enabled", True)),
                        "target_price_rub": _clean_price_num(target),
                        "min_price_rub": min_p_f,
                        "max_price_rub": max_p_f,
                        "node_id": int(fp_lot["node_id"]),
                        "match_keywords": match_kws,
                        "exclude_keywords": excl_kws,
                    }
                )

    return rules


def matches_competitor_title(
    title: str | None,
    match_keywords: tuple[str, ...] | list[str],
    exclude_keywords: tuple[str, ...] | list[str] = (),
) -> bool:
    """Return True if a competitor title matches wanted keywords and has no excluded words."""
    low = (title or "").strip().lower()
    if not low:
        return False
    for ex in exclude_keywords:
        ex_clean = str(ex).strip().lower()
        if ex_clean and ex_clean in low:
            return False
    clean_match = [str(m).strip().lower() for m in match_keywords if str(m).strip()]
    if not clean_match:
        return True
    return any(m in low for m in clean_match)


def matches_competitor_rule(title: str, rule: dict[str, Any]) -> bool:
    """Apply product-specific checks to default filters on both marketplaces."""
    alias = rule["alias"]
    keywords = rule["match_keywords"]
    excludes = rule["exclude_keywords"]
    defaults = DEFAULT_COMPETITOR_FILTERS.get(alias, {})
    if alias not in {
        "twitch_drops_rainbow_six_siege", "twitch_drops_arc_raiders",
        "roblox_ready_pack", "roblox_studio_scripts", "cs2_fps_pack",
    } or tuple(keywords) != tuple(defaults.get("match", ())):
        # Explicit keyword overrides retain their original semantics.
        return matches_competitor_title(title, keywords, excludes)

    text = re.sub(r"[\W_]+", " ", title.casefold()).strip()
    if not matches_competitor_title(title, (), excludes) or not matches_competitor_title(text, (), excludes):
        return False
    if alias.startswith("twitch_drops_"):
        if re.search(r"\b(?:[2-9]|\d{2,})\s*(?:камп|нагр|предмет|drops?|rewards?|в\s*1\b)", text):
            return False
        if alias == "twitch_drops_rainbow_six_siege":
            return bool(re.search(r"\b(?:freeze for all|imprecation cipher)\b", text)) and not any(
                term in text for term in ("hot token", "island guardian", "smells like burning")
            )
        return bool(re.search(r"\b(?:arc logo|winter 2026)\b", text)) and "arc duck" not in text

    if alias == "cs2_fps_pack":
        game = re.search(r"\b(?:cs|кс)\s*2\b|\bcounter strike 2\b", text)
        performance = re.search(r"\b(?:fps|фпс|autoexec)\b", text)
        return bool(game and performance)

    if not re.search(r"\b(?:скрипт\w*|scripts?|scripting|luau?)\b", text):
        return False
    ready = re.search(r"\b(?:пак\w*|набор\w*|готов\w*|pack\w*|bundle|ready)\b", text)
    custom = re.search(r"\b(?:напиш\w*|написан\w*|под заказ|на заказ|разработ\w*|custom|услуг\w*)\b", text)
    if alias == "roblox_ready_pack":
        bundle = re.search(r"\b(?:пак(?:ет)?|набор|packs?|bundle|скрипт(?:ы|ов|а)|scripts)\b", text)
        unrelated = re.search(
            r"\b(?:карта|модели|игра|map|models|гайд\w*|guide|инжектор\w*|injectors?|обучение|урок\w*|тутор\w*|tutorials?)\b", text
        )
        return bool(bundle and ready and not custom and not unrelated)
    return bool(custom and not ready)


_DATA_ONLINE_RE = re.compile(r'data-online\s*=\s*["\']([^"\']*)["\']', re.IGNORECASE)
_DATA_AUTO_RE = re.compile(r'data-auto\s*=\s*["\']([^"\']*)["\']', re.IGNORECASE)
_MEDIA_USER_RE = re.compile(
    r'<div[^>]*class=["\'][^"\']*media-user-name[^"\']*["\'][^>]*>(.*?)</div>',
    re.IGNORECASE | re.DOTALL,
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def parse_funpay_lot_meta(lot: Any) -> dict[str, Any]:
    """Extract seller username, online status, and auto-delivery flag from FunPay LotShortcut HTML."""
    raw_html = str(getattr(lot, "html", "") or "")
    if not raw_html:
        return {"seller_username": "", "is_online": False, "is_auto": False}
    m_on = _DATA_ONLINE_RE.search(raw_html)
    m_auto = _DATA_AUTO_RE.search(raw_html)
    m_user = _MEDIA_USER_RE.search(raw_html)
    if m_on is not None or m_auto is not None or m_user is not None:
        seller_username = ""
        if m_user is not None:
            plain = _TAG_STRIP_RE.sub(" ", m_user.group(1))
            seller_username = " ".join(html.unescape(plain).split())
        return {
            "seller_username": seller_username,
            "is_online": (m_on.group(1).strip() == "1") if m_on else False,
            "is_auto": (m_auto.group(1).strip() == "1") if m_auto else False,
        }
    soup = BeautifulSoup(raw_html, "html.parser")
    anchor = soup.find("a", class_="tc-item") or soup.find("a")
    data_online = str(anchor.get("data-online") or "").strip() if anchor else ""
    data_auto = str(anchor.get("data-auto") or "").strip() if anchor else ""
    seller_el = soup.find("div", class_="media-user-name")
    seller_username = seller_el.get_text(" ", strip=True) if seller_el else ""
    return {
        "seller_username": seller_username,
        "is_online": data_online == "1",
        "is_auto": data_auto == "1",
    }


def _round_price(value: float, is_int_price: bool) -> float | int:
    return int(round(value)) if is_int_price else round(value, 2)


def compute_repriced_target(
    *,
    our_price: float,
    competitor_price: float | None,
    min_price: float,
    max_price: float,
    step_rub: float,
    raise_back: bool = True,
    is_int_price: bool = True,
    min_change_rub: float = 1.0,
    max_drop_rub: float = 0.0,
) -> dict[str, Any]:
    """Compute bounded undercut / raise-back target price."""
    our_norm = _round_price(float(our_price), is_int_price)
    min_norm = _round_price(float(min_price), is_int_price)
    max_norm = _round_price(max(float(min_price), float(max_price)), is_int_price)

    if competitor_price is None or competitor_price <= 0:
        return {
            "action": "no_competitor",
            "target_price": our_norm,
            "reason": "подходящие конкуренты не найдены",
        }

    raw_target = float(competitor_price) - max(0.01, float(step_rub))
    clamped = _round_price(min(float(max_norm), max(float(min_norm), raw_target)), is_int_price)
    gradual_capped = False
    if clamped < our_norm and float(max_drop_rub) > 0:
        step_floor = _round_price(max(float(min_norm), float(our_norm) - float(max_drop_rub)), is_int_price)
        if clamped < step_floor:
            clamped = step_floor
            gradual_capped = True

    if clamped < our_norm:
        if (float(our_norm) - float(clamped)) >= float(min_change_rub):
            if gradual_capped:
                reason = f"плавное снижение -{max_drop_rub:g} ₽/цикл (к цели {competitor_price})"
            elif clamped == min_norm and raw_target < float(min_norm):
                reason = f"снижение к полу {min_norm} ₽"
            else:
                reason = f"демпинг на {float(step_rub):g} ₽ ниже конкурента ({competitor_price})"
            return {
                "action": "lower",
                "target_price": clamped,
                "reason": reason,
            }
        return {
            "action": "ok",
            "target_price": our_norm,
            "reason": "разница меньше порога изменения",
        }

    if clamped > our_norm:
        if raise_back and (float(clamped) - float(our_norm)) >= float(min_change_rub):
            return {
                "action": "raise",
                "target_price": clamped,
                "reason": f"поднятие за рынком до {clamped}",
            }
        return {
            "action": "ok",
            "target_price": our_norm,
            "reason": "цена ниже конкурента",
        }

    if float(our_norm) <= float(min_norm) and float(competitor_price) <= float(our_norm):
        return {
            "action": "at_floor",
            "target_price": our_norm,
            "reason": f"уже на минимальном пороге ({min_norm})",
        }
    return {
        "action": "ok",
        "target_price": our_norm,
        "reason": "оптимальная цена уже установлена",
    }


def _cooldown_active(
    state: dict[str, dict[str, Any]],
    rk: str,
    cooldown_min: int,
    now_ts: float,
) -> bool:
    if cooldown_min <= 0:
        return False
    entry = state.get(rk) or {}
    last_changed = float(entry.get("last_changed_at") or 0.0)
    return last_changed > 0 and (now_ts - last_changed) < (float(cooldown_min) * 60.0)


def _match_rule_for_title(
    title: str,
    rules_by_alias: dict[str, dict[str, Any]],
    main_products: list[dict[str, Any]],
    afk_products: list[dict[str, Any]],
) -> dict[str, Any] | None:
    matched = match_product_by_lot(title, main_products) or match_afk_product_by_lot(
        title, afk_products, include_disabled=False
    )
    if matched and matched.get("alias") in rules_by_alias:
        return rules_by_alias[str(matched["alias"])]
    return None


def _is_rate_limit_error(exc: Exception) -> bool:
    msg = str(exc).upper()
    return any(tok in msg for tok in ("429", "TOO_MANY_REQUESTS", "СЛИШКОМ МНОГО"))


def _adjust_playerok_discount_target(
    *,
    our_price: int,
    raw_price: int,
    min_price: int,
    action: str,
    target_price: int,
    reason: str,
) -> tuple[str, int, str]:
    """Enforce Playerok's UpdateItem rules: never raise price above our_price and respect <= 95% of raw_price."""
    if action == "raise" or target_price > our_price:
        return "ok", our_price, "подъём цены на Playerok запрещён площадкой"
    if raw_price <= 0:
        return action, target_price, reason
    max_discounted = (raw_price * 95) // 100
    if max_discounted < target_price < raw_price:
        if action == "lower":
            if max_discounted >= min_price and max_discounted < our_price:
                return (
                    "lower",
                    max_discounted,
                    f"снижение с учётом мин. скидки Playerok 5% (до {max_discounted} ₽)",
                )
            return (
                "at_floor",
                our_price,
                f"мин. скидка Playerok 5% ({max_discounted} ₽) ниже пола {min_price} ₽",
            )
    return action, target_price, reason


async def run_playerok_dumping_pass(
    *,
    playerok_bridge: Any,
    rules: list[dict[str, Any]],
    settings: dict[str, Any],
    state: dict[str, dict[str, Any]],
    main_products: list[dict[str, Any]],
    afk_products: list[dict[str, Any]],
    dry_run: bool = False,
    force: bool = False,
    now_ts: float | None = None,
    request_delay_s: float = 5.0,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run one auto-repricing pass on Playerok APPROVED lots."""
    plk_rules = {
        r["alias"]: r for r in rules if r["marketplace"] == "playerok" and r.get("enabled", True)
    }
    if not plk_rules:
        return [], []
    if (
        playerok_bridge is None
        or not getattr(playerok_bridge, "is_connected", False)
        or getattr(playerok_bridge, "_account", None) is None
    ):
        return [], ["Playerok: нет активного подключения"]

    acc = playerok_bridge._account
    me_id = str(getattr(playerok_bridge, "account_id", "") or "").strip()
    if not me_id:
        try:
            me = await acc.get_me()
            me_id = str(getattr(me, "id", "") or "").strip()
        except Exception as exc:
            return [], [f"Playerok get_me: {exc}"]

    try:
        my_items: list[Any] = []
        after: str | None = None
        for _ in range(5):
            my_page = await acc.items.search(
                user_id=me_id,
                status=ItemStatus.APPROVED,
                first=20,
                after=after,
            )
            my_items.extend(getattr(my_page, "items", None) or [])
            if not getattr(my_page, "has_next_page", False) or not getattr(my_page, "end_cursor", None):
                break
            after = my_page.end_cursor
    except Exception as exc:
        return [], [f"Playerok список своих лотов: {exc}"]

    matched_lots: list[tuple[Any, dict[str, Any]]] = []
    seen_aliases: set[str] = set()
    for it in my_items:
        if getattr(it, "status", None) != ItemStatus.APPROVED:
            continue
        if settings.get("only_premium_playerok") and getattr(it, "priority", None) != ItemPriority.PREMIUM:
            continue
        rule = _match_rule_for_title(
            str(getattr(it, "name", "") or ""),
            plk_rules,
            main_products,
            afk_products,
        )
        if rule is None or rule["alias"] in seen_aliases:
            continue
        seen_aliases.add(rule["alias"])
        matched_lots.append((it, rule))

    if not matched_lots:
        return [], []

    # Query each unique category once to minimize Playerok GraphQL calls.
    # Playerok forbids raising prices, so lots already at or below min_price need no scan.
    categories_to_fetch: dict[str, list[tuple[Any, dict[str, Any]]]] = {}
    precomputed_results: list[dict[str, Any]] = []
    for it, rule in matched_lots:
        our_price = int(round(float(getattr(it, "price", 0) or 0)))
        min_price = float(rule["min_price_rub"])
        if our_price <= min_price:
            max_price = float(rule["max_price_rub"])
            raw_price_val = getattr(it, "raw_price", None)
            if raw_price_val is not None and float(raw_price_val) > 0:
                max_price = min(max_price, float(raw_price_val))
            precomputed_results.append(
                {
                    "marketplace": "playerok",
                    "alias": rule["alias"],
                    "name": rule["name"],
                    "item_id": str(it.id),
                    "our_price": our_price,
                    "competitor_price": None,
                    "competitor_title": "",
                    "min_price": int(min_price),
                    "max_price": int(max_price),
                    "action": "ok",
                    "target_price": our_price,
                    "applied": False,
                    "skipped_reason": "",
                    "reason": f"уже на минимальном пороге ({int(min_price)} ₽)",
                }
            )
            continue
        cat_obj = getattr(it, "category", None)
        cat_id = str(getattr(cat_obj, "id", "") or rule.get("category_id") or "").strip()
        if cat_id:
            categories_to_fetch.setdefault(cat_id, []).append((it, rule))

    cat_competitors_cache: dict[str, list[Any]] = {}
    errors: list[str] = []
    cat_ids = list(categories_to_fetch.keys())
    for idx, cat_id in enumerate(cat_ids):
        if idx > 0 and request_delay_s > 0:
            await asyncio.sleep(request_delay_s)
        try:
            page = await acc.items.search(
                category_id=cat_id,
                status=ItemStatus.APPROVED,
                first=20,
            )
            cat_competitors_cache[cat_id] = list(getattr(page, "items", None) or [])
        except PlayerokError as exc:
            if _is_rate_limit_error(exc):
                errors.append("Playerok 429: лимит запросов при сканировании, цикл остановлен")
                break
            errors.append(f"Playerok category {cat_id}: {exc}")
        except Exception as exc:
            errors.append(f"Playerok category {cat_id}: {exc}")

    ts = float(now_ts if now_ts is not None else time.time())
    results: list[dict[str, Any]] = list(precomputed_results)
    update_attempts = 0
    had_prev_request = bool(cat_ids)

    for it, rule in matched_lots:
        our_price = int(round(float(getattr(it, "price", 0) or 0)))
        if our_price <= float(rule["min_price_rub"]):
            continue
        cat_obj = getattr(it, "category", None)
        cat_id = str(getattr(cat_obj, "id", "") or rule.get("category_id") or "").strip()
        if cat_id not in cat_competitors_cache:
            continue

        min_price = float(rule["min_price_rub"])
        max_price = float(rule["max_price_rub"])
        raw_price_val = getattr(it, "raw_price", None)
        raw_price_num = 0.0
        if raw_price_val is not None:
            raw_price_num = float(raw_price_val)
            if raw_price_num > 0:
                max_price = min(max_price, raw_price_num)
        bait_floor = max(1.0, min_price * 0.6)
        our_price = int(round(float(getattr(it, "price", 0) or 0)))

        candidates: list[tuple[float, str]] = []
        for comp in cat_competitors_cache[cat_id]:
            if getattr(comp, "id", None) == getattr(it, "id", None):
                continue
            if getattr(comp, "is_mine", False):
                continue
            comp_user = getattr(comp, "user", None)
            if comp_user is not None and str(getattr(comp_user, "id", "") or "") == me_id:
                continue
            comp_title = str(getattr(comp, "name", "") or "")
            if not matches_competitor_rule(comp_title, rule):
                continue
            comp_price = float(getattr(comp, "price", 0) or 0)
            if comp_price < bait_floor:
                continue
            candidates.append((comp_price, comp_title))

        candidates.sort(key=lambda x: x[0])
        best_comp_price = candidates[0][0] if candidates else None
        best_comp_title = candidates[0][1] if candidates else ""

        calc = compute_repriced_target(
            our_price=our_price,
            competitor_price=best_comp_price,
            min_price=min_price,
            max_price=max_price,
            step_rub=max(1.0, float(settings["step_rub"])),
            raise_back=False,
            is_int_price=True,
            min_change_rub=1.0,
            max_drop_rub=float(settings.get("max_drop_rub", DEFAULT_MAX_DROP_RUB)),
        )

        rk = rule["key"]
        action = calc["action"]
        target_price = int(calc["target_price"])
        action, target_price, adjusted_reason = _adjust_playerok_discount_target(
            our_price=our_price,
            raw_price=int(round(raw_price_num)),
            min_price=int(round(min_price)),
            action=action,
            target_price=target_price,
            reason=calc["reason"],
        )
        calc["reason"] = adjusted_reason
        applied = False
        skipped_reason = ""
        rate_limited = False

        if action in ("lower", "raise"):
            if dry_run:
                skipped_reason = "dry_run"
            elif not force and _cooldown_active(state, rk, int(settings["lot_cooldown_min"]), ts):
                skipped_reason = "cooldown"
            else:
                if (had_prev_request or update_attempts > 0) and request_delay_s > 0:
                    await asyncio.sleep(request_delay_s)
                update_attempts += 1
                try:
                    await acc.items.update(str(it.id), {"price": target_price})
                    applied = True
                    state[rk] = {
                        "last_changed_at": ts,
                        "last_price": target_price,
                        "last_competitor_price": best_comp_price,
                    }
                except PlayerokError as exc:
                    if _is_rate_limit_error(exc):
                        errors.append(f"Playerok 429 при обновлении {rule['alias']}")
                        skipped_reason = "rate_limit"
                        rate_limited = True
                    else:
                        errors.append(f"Playerok update {rule['alias']}: {exc}")
                        skipped_reason = "error"
                except Exception as exc:
                    errors.append(f"Playerok update {rule['alias']}: {exc}")
                    skipped_reason = "error"

        results.append(
            {
                "marketplace": "playerok",
                "alias": rule["alias"],
                "name": rule["name"],
                "item_id": str(it.id),
                "our_price": our_price,
                "competitor_price": int(round(best_comp_price)) if best_comp_price is not None else None,
                "competitor_title": best_comp_title[:60],
                "min_price": int(min_price),
                "max_price": int(max_price),
                "action": action,
                "target_price": target_price,
                "applied": applied,
                "skipped_reason": skipped_reason,
                "reason": calc["reason"],
            }
        )
        if rate_limited:
            break

    return results, errors


async def _read_offer_edit(acc, offer_id, node_id, headers, delay):
    """Retry only reads. Never submit a form belonging to a different offer."""
    for attempt in range(2):
        if attempt and delay:
            await asyncio.sleep(delay * 2)
        try:
            url = f"lots/offerEdit?offer={offer_id}"
            if attempt:
                url += f"&node={node_id}"
            response = await acc.method("get", url, headers, {}, raise_not_200=False)
            status = response.status_code
            if status != 200:
                reason = f"HTTP {status}"
                if status not in (408, 500, 502, 503, 504):
                    break
                continue
            fields = extract_funpay_form_fields(response.text)
            if not fields or not fields.get("price"):
                reason = "форма или цена отсутствует"
                continue
            if str(fields.get("offer_id")) != str(offer_id) or str(fields.get("node_id", node_id)) != str(node_id):
                return None, "форма другого лота"
            price = float(fields["price"].replace(",", "."))
            if not math.isfinite(price) or price <= 0:
                return None, "некорректная цена"
            return fields, ""
        except Exception as exc:
            reason = type(exc).__name__
    return None, reason


async def run_funpay_dumping_pass(
    *,
    funpay_bridge: Any,
    rules: list[dict[str, Any]],
    settings: dict[str, Any],
    state: dict[str, dict[str, Any]],
    main_products: list[dict[str, Any]],
    afk_products: list[dict[str, Any]],
    dry_run: bool = False,
    force: bool = False,
    now_ts: float | None = None,
    request_delay_s: float = 3.0,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run one auto-repricing pass on active FunPay lots."""
    fp_rules = {
        r["alias"]: r for r in rules if r["marketplace"] == "funpay" and r.get("enabled", True)
    }
    if not fp_rules:
        return [], []
    if (
        funpay_bridge is None
        or not getattr(funpay_bridge, "is_connected", False)
        or getattr(funpay_bridge, "_account", None) is None
    ):
        return [], ["FunPay: нет активного подключения"]

    acc = funpay_bridge._account
    my_username = str(getattr(acc, "username", "") or "").strip().lower()
    try:
        user = await acc.get_user(acc.id)
        my_lots = list(user.get_lots())
    except Exception as exc:
        return [], [f"FunPay get_user: {exc}"]

    matched_lots: list[tuple[Any, dict[str, Any]]] = []
    seen_aliases: set[str] = set()
    my_lot_ids: set[int] = set()
    for lot in my_lots:
        try:
            my_lot_ids.add(int(lot.id))
        except (TypeError, ValueError):
            pass
        rule = _match_rule_for_title(
            str(getattr(lot, "description", "") or ""),
            fp_rules,
            main_products,
            afk_products,
        )
        if rule is None or rule["alias"] in seen_aliases:
            continue
        lot_sub = getattr(lot, "subcategory", None)
        lot_node_id = int(getattr(lot_sub, "id", 0) or 0)
        if lot_node_id and lot_node_id != int(rule["node_id"]):
            continue
        seen_aliases.add(rule["alias"])
        matched_lots.append((lot, rule))

    if not matched_lots:
        return [], []

    nodes_to_fetch = sorted({int(rule["node_id"]) for _, rule in matched_lots})
    node_public_cache: dict[int, list[Any]] = {}
    errors: list[str] = []
    for idx, node_id in enumerate(nodes_to_fetch):
        if idx > 0 and request_delay_s > 0:
            await asyncio.sleep(request_delay_s)
        try:
            pub_lots = await acc.get_subcategory_public_lots(SubCategoryTypes.COMMON, node_id)
            node_public_cache[node_id] = list(pub_lots)
        except Exception as exc:
            errors.append(f"FunPay node {node_id}: {exc}")
            if _is_rate_limit_error(exc):
                break

    ts = float(now_ts if now_ts is not None else time.time())
    results: list[dict[str, Any]] = []
    updates_made = 0
    get_headers = {"accept": "*/*", "x-requested-with": "XMLHttpRequest"}
    post_headers = {
        "accept": "*/*",
        "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
        "x-requested-with": "XMLHttpRequest",
    }

    for my_lot, rule in matched_lots:
        node_id = int(rule["node_id"])
        if node_id not in node_public_cache:
            continue

        offer_id = int(my_lot.id)
        public_lots = node_public_cache[node_id]
        own_pub = next((p for p in public_lots if int(p.id) == offer_id), None)
        our_public_price = float(own_pub.price) if own_pub is not None else float(my_lot.price)

        # Fetch exact net price and category commission multiplier from offerEdit.
        if request_delay_s > 0:
            await asyncio.sleep(request_delay_s)
        fields, failure_reason = await _read_offer_edit(acc, offer_id, node_id, get_headers, request_delay_s)
        if fields is None:
            errors.append(f"FunPay {rule['alias']} offerEdit #{offer_id} — {failure_reason}")
            if failure_reason in ("HTTP 429", "HTTP 403", "HTTP 401"):
                break
            continue
        current_net = float(fields["price"].replace(",", "."))
        if current_net is not None and current_net > 0 and our_public_price >= current_net:
            ratio = max(1.0, our_public_price / current_net)
        else:
            ratio = DEFAULT_FUNPAY_DISPLAY_RATIO
            if current_net is None or current_net <= 0:
                current_net = round(our_public_price / ratio, 2)

        min_net = float(rule["min_price_rub"])
        max_net = float(rule["max_price_rub"])
        min_display = round(min_net * ratio, 2)
        max_display = round(max_net * ratio, 2)
        bait_floor_display = max(1.0, min_display * 0.45)

        candidates: list[tuple[float, str]] = []
        for comp in public_lots:
            try:
                comp_id = int(comp.id)
            except (TypeError, ValueError):
                comp_id = -1
            if comp_id in my_lot_ids:
                continue
            comp_price = float(getattr(comp, "price", 0.0) or 0.0)
            if comp_price < bait_floor_display:
                continue
            comp_title = str(getattr(comp, "description", "") or "")
            if not matches_competitor_rule(comp_title, rule):
                continue
            meta = parse_funpay_lot_meta(comp)
            if my_username and meta["seller_username"].strip().lower() == my_username:
                continue
            if settings.get("only_online_funpay") and not meta["is_online"]:
                continue
            candidates.append((comp_price, comp_title))

        candidates.sort(key=lambda x: x[0])
        best_comp_display = candidates[0][0] if candidates else None
        best_comp_title = candidates[0][1] if candidates else ""

        user_step = float(settings["step_rub"])
        low_price_lot = max_net <= 25.0
        if user_step < 1.0:
            eff_step = user_step
            eff_min_change = min(user_step, 0.02)
            eff_min_net_delta = max(0.01, min(0.02, round(user_step * 0.5, 2)))
        else:
            eff_step = min(user_step, 0.05) if low_price_lot else user_step
            eff_min_change = 0.02 if low_price_lot else 1.0
            eff_min_net_delta = 0.02 if low_price_lot else 0.5

        calc = compute_repriced_target(
            our_price=our_public_price,
            competitor_price=best_comp_display,
            min_price=min_display,
            max_price=max_display,
            step_rub=eff_step,
            raise_back=bool(settings["raise_back"]),
            is_int_price=False,
            min_change_rub=eff_min_change,
            max_drop_rub=float(settings.get("max_drop_rub", DEFAULT_MAX_DROP_RUB)),
        )

        target_display = float(calc["target_price"])
        target_net = round(
            min(max_net, max(min_net, target_display / ratio)),
            2,
        )
        rk = rule["key"]
        action = calc["action"]
        applied = False
        skipped_reason = ""

        if action in ("lower", "raise"):
            if abs(target_net - current_net) < eff_min_net_delta:
                action = "ok"
                target_net = round(current_net, 2)
            elif dry_run:
                skipped_reason = "dry_run"
            elif not force and _cooldown_active(state, rk, int(settings["lot_cooldown_min"]), ts):
                skipped_reason = "cooldown"
            else:
                if updates_made > 0 and request_delay_s > 0:
                    await asyncio.sleep(request_delay_s)
                fields["price"] = f"{target_net:.2f}"
                try:
                    save_resp = await acc.method(
                        "post",
                        "lots/offerSave",
                        post_headers,
                        fields,
                        raise_not_200=False,
                    )
                    failure = funpay_save_error(save_resp)
                    if failure:
                        errors.append(f"FunPay offerSave {rule['alias']}: {failure['error']}")
                        skipped_reason = "error"
                    else:
                        applied = True
                        updates_made += 1
                        state[rk] = {
                            "last_changed_at": ts,
                            "last_price": target_net,
                            "last_competitor_price": best_comp_display,
                        }
                except Exception as exc:
                    errors.append(f"FunPay offerSave {rule['alias']}: {type(exc).__name__}")
                    skipped_reason = "error"

        results.append(
            {
                "marketplace": "funpay",
                "alias": rule["alias"],
                "name": rule["name"],
                "offer_id": offer_id,
                "our_price": round(current_net, 2),
                "our_public_price": round(our_public_price, 2),
                "competitor_price": round(best_comp_display, 2) if best_comp_display is not None else None,
                "competitor_title": best_comp_title[:60],
                "min_price": _clean_price_num(min_net),
                "max_price": _clean_price_num(max_net),
                "action": action,
                "target_price": round(target_net, 2),
                "target_public_price": round(target_display, 2),
                "applied": applied,
                "skipped_reason": skipped_reason,
                "reason": calc["reason"],
            }
        )

    return results, errors


async def run_dumping_cycle(
    db: OrderDB,
    config: Config,
    funpay_bridge: Any,
    playerok_bridge: Any,
    *,
    dry_run: bool = False,
    force: bool = False,
    now_ts: float | None = None,
    request_delay_s: float = 5.0,
) -> dict[str, Any]:
    """Run one complete dumping cycle across configured marketplaces."""
    settings = await asyncio.to_thread(get_dumping_settings, db)
    state = await asyncio.to_thread(get_dumping_state, db)
    main_products = await asyncio.to_thread(load_products)
    afk_products = await asyncio.to_thread(load_afk_products)
    rules = await asyncio.to_thread(
        build_lot_rules,
        db,
        config,
        products=main_products,
        afk_products=afk_products,
    )

    all_results: list[dict[str, Any]] = []
    all_errors: list[str] = []

    if settings["playerok_enabled"] and getattr(config, "playerok_enabled", True):
        plk_res, plk_err = await run_playerok_dumping_pass(
            playerok_bridge=playerok_bridge,
            rules=rules,
            settings=settings,
            state=state,
            main_products=main_products,
            afk_products=afk_products,
            dry_run=dry_run,
            force=force,
            now_ts=now_ts,
            request_delay_s=request_delay_s,
        )
        all_results.extend(plk_res)
        all_errors.extend(plk_err)

    if settings["funpay_enabled"] and getattr(config, "funpay_enabled", True):
        fp_res, fp_err = await run_funpay_dumping_pass(
            funpay_bridge=funpay_bridge,
            rules=rules,
            settings=settings,
            state=state,
            main_products=main_products,
            afk_products=afk_products,
            dry_run=dry_run,
            force=force,
            now_ts=now_ts,
            request_delay_s=min(request_delay_s, 3.0),
        )
        all_results.extend(fp_res)
        all_errors.extend(fp_err)

    if not dry_run:
        await asyncio.to_thread(save_dumping_state, db, state)

    changed = [r for r in all_results if r.get("applied")]
    checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return {
        "checked_at": checked_at,
        "dry_run": dry_run,
        "results": all_results,
        "changed": changed,
        "errors": all_errors,
    }


async def run_auto_dumping_loop(
    *,
    db: OrderDB,
    config: Config,
    funpay_bridge: Any,
    playerok_bridge: Any,
    is_sleeping_fn: Callable[[], Awaitable[bool]] | None = None,
    on_report: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    on_error: Callable[[str], Awaitable[None]] | None = None,
    tick_seconds: float = 60.0,
) -> None:
    """Background scheduler for automatic repricing."""
    last_run_mono = 0.0
    while True:
        try:
            await asyncio.sleep(tick_seconds)
            settings = await asyncio.to_thread(get_dumping_settings, db)
            if not settings["enabled"]:
                continue
            if is_sleeping_fn is not None and await is_sleeping_fn():
                continue
            interval_s = float(settings["interval_min"]) * 60.0
            now_mono = time.monotonic()
            if last_run_mono > 0 and (now_mono - last_run_mono) < interval_s:
                continue
            last_run_mono = now_mono
            report = await run_dumping_cycle(
                db=db,
                config=config,
                funpay_bridge=funpay_bridge,
                playerok_bridge=playerok_bridge,
                dry_run=False,
                force=False,
            )
            if report.get("errors"):
                logger.warning("Автодемпинг ошибки: %s", "; ".join(report["errors"]))
            if report["changed"]:
                logger.info("Автодемпинг обновил %d лот(ов)", len(report["changed"]))
            if (report["changed"] or report.get("errors")) and on_report is not None:
                await on_report(report)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Ошибка в цикле автодемпинга")
            if on_error is not None:
                try:
                    await on_error(f"{type(exc).__name__}: {exc}")
                except Exception as alert_error:
                    logger.warning("Could not send error notification (%s)", type(alert_error).__name__)
            await asyncio.sleep(30.0)
