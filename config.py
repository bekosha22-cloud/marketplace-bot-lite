"""Configuration and product catalog loader."""
from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
PRODUCTS_FILE = BASE_DIR / "products.json"
AFK_PRODUCTS_FILE = BASE_DIR / "afk_products.json"
ENV_FILE = BASE_DIR / ".env"


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def load_dotenv(path: Path = ENV_FILE) -> None:
    for key, val in _parse_env_file(path).items():
        os.environ.setdefault(key, val)


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on", "да"):
        return True
    if val in ("0", "false", "no", "off", "нет"):
        return False
    return default


def _parse_float(raw: str | None, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip().replace(",", "."))
        return value if math.isfinite(value) else default
    except ValueError:
        return default


def _parse_int(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _parse_int_list(raw: str | None) -> tuple[int, ...]:
    if raw is None or not raw.strip():
        return ()
    result: list[int] = []
    seen: set[int] = set()
    for part in re.split(r"[\s,;]+", raw.strip()):
        if not part:
            continue
        try:
            val = int(part)
        except ValueError:
            continue
        if val not in seen:
            seen.add(val)
            result.append(val)
    return tuple(result)


def _parse_str_list(raw: str | None) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\s,;]+", raw.strip()):
        if part and part not in seen:
            seen.add(part)
            result.append(part)
    return tuple(result)


@dataclass
class Config:
    s2t_api_key: str
    funpay_golden_key: str
    usdt_rub_rate: float
    dry_run: bool
    telegram_bot_token: str
    telegram_admin_id: int | None
    funpay_poll_delay: float
    auto_ask_buyer: bool
    withdraw_batch_rub: float
    telegram_proxy: str = ""
    forward_all_chats: bool = True
    auto_online_reply: bool = True
    funpay_enabled: bool = True
    playerok_enabled: bool = True
    playerok_token: str = ""
    playerok_user_agent: str = ""
    playerok_poll_delay: float = 5.0
    playerok_proxy: str = ""
    playerok_auto_confirm: bool = True
    telegram_admin_ids: tuple[int, ...] = ()
    afk_enabled: bool = True
    ignore_unknown_lots: bool = False
    funpay_auto_raise: bool = False
    funpay_auto_raise_interval_min: int = 240
    funpay_publish_delay: float = 15.0
    s2t_auto_buy: bool = True
    rub_kzt_rate: float = 5.8
    afk_auto_hide_issue_threshold: int = 2
    funpay_golden_keys: tuple[str, ...] = ()
    g3m_cdk: str = ""
    twitch_farm_enabled: bool = True
    twitch_watch_interval_s: float = 20.0
    twitch_inventory_interval_s: float = 120.0
    twitch_max_accounts_per_proxy: int = 3
    twitch_auto_promote: bool = True
    twitch_require_proxy: bool = True
    twitch_max_direct_accounts: int = 5
    twitch_auto_publish: bool = True
    ai_api_keys: tuple[str, ...] = ()
    ai_model: str = "gemini-3.5-flash-lite"
    ai_reply_mode: str = "hybrid"
    auto_reply_night_enabled: bool = False
    auto_reply_night_start_hour: int = 0
    auto_reply_night_end_hour: int = 9
    auto_reply_tz_offset_hours: int = 5
    playerok_withdraw_method: str = "foreign_card"

    def get_telegram_admin_ids(self) -> tuple[int, ...]:
        """Return configured Telegram admin IDs preserving order."""
        if self.telegram_admin_ids:
            return self.telegram_admin_ids
        if self.telegram_admin_id is not None:
            return (self.telegram_admin_id,)
        return ()

    def get_funpay_golden_keys(self) -> tuple[str, ...]:
        """Return configured FunPay golden_key values preserving order."""
        if self.funpay_golden_keys:
            return self.funpay_golden_keys
        if self.funpay_golden_key:
            return (self.funpay_golden_key,)
        return ()


def load_config(env_path: Path = ENV_FILE) -> Config:
    file_vals = _parse_env_file(env_path)
    if env_path == ENV_FILE:
        load_dotenv(env_path)
        get = lambda k, default="": os.environ.get(k, file_vals.get(k, default))
    else:
        get = lambda k, default="": file_vals.get(k, default)

    from pricing import PLAYEROK_WITHDRAWALS
    method = get("PLAYEROK_WITHDRAW_METHOD", "foreign_card").strip().lower() or "foreign_card"
    if method not in PLAYEROK_WITHDRAWALS:
        raise ValueError("PLAYEROK_WITHDRAW_METHOD должен быть foreign_card или usdt_trc20")
    admin_ids_raw = f"{get('TELEGRAM_ADMIN_ID', '')},{get('TELEGRAM_ADMIN_IDS', '')}"
    admin_ids = _parse_int_list(admin_ids_raw)
    fp_keys_raw = f"{get('FUNPAY_GOLDEN_KEY', '')},{get('FUNPAY_GOLDEN_KEY_2', '')},{get('FUNPAY_GOLDEN_KEYS', '')}"
    fp_keys = _parse_str_list(fp_keys_raw)
    ai_keys_raw = (
        f"{get('AI_API_KEY', '')},{get('AI_API_KEYS', '')},"
        f"{get('GEMINI_API_KEY', '')},{get('GEMINI_API_KEYS', '')}"
    )
    ai_keys = _parse_str_list(ai_keys_raw)

    return Config(
        s2t_api_key=get("S2T_API_KEY", "").strip(),
        funpay_golden_key=fp_keys[0] if fp_keys else "",
        usdt_rub_rate=_parse_float(get("USDT_RUB_RATE", "85.0"), 85.0),
        dry_run=_parse_bool(get("DRY_RUN", "true"), True),
        telegram_bot_token=get("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_admin_id=admin_ids[0] if admin_ids else None,
        funpay_poll_delay=max(2.0, _parse_float(get("FUNPAY_POLL_DELAY", "5"), 5.0)),
        auto_ask_buyer=_parse_bool(get("AUTO_ASK_BUYER", "true"), True),
        withdraw_batch_rub=max(1.0, _parse_float(get("WITHDRAW_BATCH_RUB", "1000.0"), 1000.0)),
        playerok_withdraw_method=method,
        telegram_proxy=get("TELEGRAM_PROXY", "").strip(),
        forward_all_chats=_parse_bool(get("FORWARD_ALL_CHATS", "true"), True),
        auto_online_reply=_parse_bool(get("AUTO_ONLINE_REPLY", "true"), True),
        funpay_enabled=_parse_bool(get("FUNPAY_ENABLED", "true"), True),
        playerok_enabled=_parse_bool(get("PLAYEROK_ENABLED", "true"), True),
        playerok_token=get("PLAYEROK_TOKEN", "").strip(),
        playerok_user_agent=get("PLAYEROK_USER_AGENT", "").strip(),
        playerok_poll_delay=max(2.0, _parse_float(get("PLAYEROK_POLL_DELAY", "5"), 5.0)),
        playerok_proxy=get("PLAYEROK_PROXY", "").strip(),
        playerok_auto_confirm=_parse_bool(get("PLAYEROK_AUTO_CONFIRM", "true"), True),
        telegram_admin_ids=admin_ids,
        afk_enabled=_parse_bool(get("AFK_ENABLED", "true"), True),
        ignore_unknown_lots=_parse_bool(get("IGNORE_UNKNOWN_LOTS", "false"), False),
        funpay_auto_raise=_parse_bool(get("FUNPAY_AUTO_RAISE", "false"), False),
        funpay_auto_raise_interval_min=max(
            15, _parse_int(get("FUNPAY_AUTO_RAISE_INTERVAL_MIN", "240")) or 240
        ),
        funpay_publish_delay=max(1.0, _parse_float(get("FUNPAY_PUBLISH_DELAY", "15.0"), 15.0)),
        s2t_auto_buy=_parse_bool(get("S2T_AUTO_BUY", "true"), True),
        rub_kzt_rate=max(0.1, _parse_float(get("RUB_KZT_RATE", "5.8"), 5.8)),
        afk_auto_hide_issue_threshold=max(
            0, _parse_int(get("AFK_AUTO_HIDE_ISSUE_THRESHOLD", "2")) if _parse_int(get("AFK_AUTO_HIDE_ISSUE_THRESHOLD", "2")) is not None else 2
        ),
        funpay_golden_keys=fp_keys,
        g3m_cdk=get("G3M_CDK", "").strip(),
        twitch_farm_enabled=_parse_bool(get("TWITCH_FARM_ENABLED", "true"), True),
        twitch_watch_interval_s=max(
            15.0, _parse_float(get("TWITCH_WATCH_INTERVAL_S", "20.0"), 20.0)
        ),
        twitch_inventory_interval_s=max(
            60.0, _parse_float(get("TWITCH_INVENTORY_INTERVAL_S", "120.0"), 120.0)
        ),
        twitch_max_accounts_per_proxy=max(
            1, _parse_int(get("TWITCH_MAX_ACCOUNTS_PER_PROXY", "3")) or 3
        ),
        twitch_auto_promote=_parse_bool(get("TWITCH_AUTO_PROMOTE", "true"), True),
        twitch_require_proxy=_parse_bool(get("TWITCH_REQUIRE_PROXY", "true"), True),
        twitch_max_direct_accounts=max(
            0,
            _parse_int(get("TWITCH_MAX_DIRECT_ACCOUNTS", "5"))
            if _parse_int(get("TWITCH_MAX_DIRECT_ACCOUNTS", "5")) is not None
            else 5,
        ),
        twitch_auto_publish=_parse_bool(get("TWITCH_AUTO_PUBLISH", "true"), True),
        ai_api_keys=ai_keys,
        ai_model=get("AI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
        ai_reply_mode=(get("AI_REPLY_MODE", "hybrid").strip().lower() or "hybrid"),
        auto_reply_night_enabled=_parse_bool(get("AUTO_REPLY_NIGHT_ENABLED", "false"), False),
        auto_reply_night_start_hour=(
            _parse_int(get("AUTO_REPLY_NIGHT_START", "0"))
            if _parse_int(get("AUTO_REPLY_NIGHT_START", "0")) is not None
            else 0
        ) % 24,
        auto_reply_night_end_hour=(
            _parse_int(get("AUTO_REPLY_NIGHT_END", "9"))
            if _parse_int(get("AUTO_REPLY_NIGHT_END", "9")) is not None
            else 9
        ) % 24,
        auto_reply_tz_offset_hours=max(
            -12,
            min(
                14,
                _parse_int(get("AUTO_REPLY_TZ_OFFSET", "5"))
                if _parse_int(get("AUTO_REPLY_TZ_OFFSET", "5")) is not None
                else 5,
            ),
        ),
    )


_JSON_CATALOG_LOCK = threading.RLock()
_JSON_CATALOG_CACHE: dict[str, tuple[int, int, list[dict[str, Any]]]] = {}


def _load_json_list_cached(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    key = str(path.resolve())
    st = path.stat()
    sig = (st.st_mtime_ns, st.st_size)
    with _JSON_CATALOG_LOCK:
        cached = _JSON_CATALOG_CACHE.get(key)
        if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
            return copy.deepcopy(cached[2])
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError(f"Invalid product catalog: {path.name}")
    items = data
    with _JSON_CATALOG_LOCK:
        _JSON_CATALOG_CACHE[key] = (sig[0], sig[1], items)
    return copy.deepcopy(items)


def load_products(path: Path = PRODUCTS_FILE) -> list[dict[str, Any]]:
    return _load_json_list_cached(path)


def find_product_by_alias(
    alias: str,
    products: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    items = products if products is not None else load_products()
    target = (alias or "").strip()
    for prod in items:
        if prod.get("alias") == target:
            return prod
    return None


def _keyword_matches(text_lower: str, keyword: str) -> bool:
    kw = keyword.strip().lower()
    if not kw:
        return False
    pattern = r"(?<![0-9a-zа-яё])" + re.escape(kw) + r"(?![0-9a-zа-яё])"
    return re.search(pattern, text_lower) is not None


def match_product_by_lot(
    description: str,
    products: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    text_lower = (description or "").strip().lower()
    if not text_lower:
        return None
    items = products if products is not None else load_products()

    best_prod: dict[str, Any] | None = None
    best_len = 0
    tie = False

    for prod in items:
        candidates: list[str] = list(prod.get("funpay_keywords") or [])
        if prod.get("name"):
            candidates.append(str(prod["name"]))
        prod_best = 0
        for kw in candidates:
            kw_s = str(kw).strip()
            if _keyword_matches(text_lower, kw_s) and len(kw_s) > prod_best:
                prod_best = len(kw_s)
        if prod_best > best_len:
            best_prod = prod
            best_len = prod_best
            tie = False
        elif prod_best > 0 and prod_best == best_len:
            tie = True

    if tie:
        return None
    return best_prod


def load_afk_products(path: Path = AFK_PRODUCTS_FILE) -> list[dict[str, Any]]:
    return _load_json_list_cached(path)


def save_afk_products(
    products: list[dict[str, Any]],
    path: Path = AFK_PRODUCTS_FILE,
) -> None:
    payload = json.dumps(products, indent=2, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with _JSON_CATALOG_LOCK:
        try:
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        _JSON_CATALOG_CACHE.pop(str(path.resolve()), None)


@contextmanager
def afk_catalog_edit(
    path: Path, *, fallback: list[dict[str, Any]] | None = None, read_only: bool = False
) -> Iterator[list[dict[str, Any]]]:
    """Keep the read, in-memory edit and atomic replace under one lock."""
    with _JSON_CATALOG_LOCK:
        catalog = load_afk_products(path) if path.exists() else copy.deepcopy(fallback or [])
        yield catalog
        if not read_only:
            save_afk_products(catalog, path)


def find_afk_product_by_alias(
    alias: str,
    afk_products: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    items = afk_products if afk_products is not None else load_afk_products()
    target = (alias or "").strip()
    for prod in items:
        if prod.get("alias") == target:
            return prod
    return None


def match_afk_product_by_lot(
    description: str,
    afk_products: list[dict[str, Any]] | None = None,
    *,
    include_disabled: bool = False,
) -> dict[str, Any] | None:
    text_lower = (description or "").strip().lower()
    if not text_lower:
        return None
    items = afk_products if afk_products is not None else load_afk_products()

    # Resolve a unique configured title before falling back to partial keyword matches.
    exact = []
    for prod in items:
        fp_lot = prod.get("funpay_lot") or {}
        titles = (
            (prod.get("playerok_lot") or {}).get("title"),
            fp_lot.get("summary_ru"),
            fp_lot.get("summary_en"),
        )
        if any(str(title or "").strip().lower() == text_lower for title in titles):
            exact.append(prod)
    if exact:
        if len(exact) != 1 or (not include_disabled and exact[0].get("enabled") is False):
            return None
        return exact[0]

    best_prod: dict[str, Any] | None = None
    best_len = 0
    tie = False

    for prod in items:
        if not include_disabled and prod.get("enabled") is False:
            continue
        candidates: list[str] = []
        candidates.extend(str(k) for k in (prod.get("keywords") or []))
        candidates.extend(str(k) for k in (prod.get("funpay_keywords") or []))
        if prod.get("name"):
            candidates.append(str(prod["name"]))
        prod_best = 0
        for kw in candidates:
            kw_s = kw.strip()
            if _keyword_matches(text_lower, kw_s) and len(kw_s) > prod_best:
                prod_best = len(kw_s)
        if prod_best > best_len:
            best_prod = prod
            best_len = prod_best
            tie = False
        elif prod_best > 0 and prod_best == best_len:
            tie = True

    if tie:
        return None
    return best_prod
