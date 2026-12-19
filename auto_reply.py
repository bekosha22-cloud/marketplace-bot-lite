"""Smart pre-order auto-responder with persistent cooldowns, FAQ rules, and seller-active pause."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
import seller_context as seller
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

from ai_reply import (
    DEFAULT_AI_MODEL,
    generate_ai_pre_order_reply,
    generate_ai_stall_reply,
    normalize_ai_mode,
)
from config import Config
from db import OrderDB
from id_parser import (
    _PREORDER_ID_ONLY_RE,
    _PREORDER_SPAM_RE,
    _SELLER_MESSAGE_RE,
    _extract_word_tokens,
    _is_ack_only,
    _normalize_chat_text,
    classify_pre_order_topic,
    format_pre_order_reply,
    fuzzy_token_match,
    is_pre_order_blocked,
    should_auto_reply_pre_order,
)

DEFAULT_COOLDOWN_MIN = 30
DEFAULT_SELLER_PAUSE_MIN = 20
DEFAULT_PURCHASE_MUTE_HOURS = 24
SELLER_ACTIVE_NIGHT_SUPPRESS_MIN = 25
MAX_AI_CONSECUTIVE_REPLIES = 5
DEFAULT_STALL_DELAY_MIN = 3
DEFAULT_PRESENCE_IDLE_MIN = 30
DEFAULT_STALL_COOLDOWN_MIN = 15

TOPIC_LABELS_RU: dict[str, str] = {
    "gemini_3m": "Gemini 3M",
    "services": "услуги / ТЗ",
    "warranty": "гарантия и безопасность",
    "timing": "сроки выполнения",
    "topup_id": "донат по ID",
    "online_general": "приветствие / на месте",
    "away": "режим «Отошёл»",
    "faq": "FAQ-правило",
    "ai": "ИИ-ответ",
    "ai_order": "ИИ · Заказ",
    "ai_stall": "ИИ · Удержание",
    "ai_draft": "ИИ-черновик",
}

_AI_STREAK: dict[str, tuple[float, int]] = {}
_ADMIN_PRESENCE_CACHE: dict[str, tuple[float, float]] = {}
_CHAT_LOCKS: dict[str, asyncio.Lock] = {}
_MAX_CACHE_ENTRIES = 500


def _trim_dict_fifo(d: dict[Any, Any], max_size: int = _MAX_CACHE_ENTRIES) -> None:
    while len(d) > max_size:
        d.pop(next(iter(d)))


def _get_chat_lock(rate_key: str) -> asyncio.Lock:
    lock = _CHAT_LOCKS.get(rate_key)
    if lock is None:
        lock = asyncio.Lock()
        _CHAT_LOCKS[rate_key] = lock
        if len(_CHAT_LOCKS) > _MAX_CACHE_ENTRIES:
            for k in list(_CHAT_LOCKS.keys()):
                if len(_CHAT_LOCKS) <= _MAX_CACHE_ENTRIES:
                    break
                if not _CHAT_LOCKS[k].locked() and k != rate_key:
                    _CHAT_LOCKS.pop(k, None)
    return lock


def _parse_bool_setting(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on", "да"):
        return True
    if val in ("0", "false", "no", "off", "нет"):
        return False
    return default


def _parse_int_setting(raw: str | None, default: int, *, min_val: int = 0, max_val: int = 1440) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        val = int(float(raw.strip().replace(",", ".")))
    except ValueError:
        return default
    return max(min_val, min(max_val, val))


def load_custom_rules(db: OrderDB) -> list[dict[str, Any]]:
    raw = (db.get_setting("auto_reply_rules") or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        kws = [str(k).strip().lower() for k in (item.get("keywords") or []) if str(k).strip()]
        reply = str(item.get("reply") or "").strip()
        if kws and reply:
            cleaned.append({"keywords": kws, "reply": reply})
    return cleaned


def save_custom_rules(db: OrderDB, rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for item in rules:
        kws = [str(k).strip().lower() for k in (item.get("keywords") or []) if str(k).strip()]
        reply = str(item.get("reply") or "").strip()
        if kws and reply:
            cleaned.append({"keywords": kws, "reply": reply})
    db.set_setting("auto_reply_rules", json.dumps(cleaned, ensure_ascii=False))
    return cleaned


def add_custom_rule(db: OrderDB, keywords: list[str], reply: str) -> list[dict[str, Any]]:
    rules = load_custom_rules(db)
    kws = [str(k).strip().lower() for k in keywords if str(k).strip()]
    clean_reply = str(reply or "").strip()
    if kws and clean_reply:
        rules.append({"keywords": kws, "reply": clean_reply})
        return save_custom_rules(db, rules)
    return rules


def delete_custom_rule(db: OrderDB, index: int) -> list[dict[str, Any]]:
    rules = load_custom_rules(db)
    if 0 <= index < len(rules):
        rules.pop(index)
        return save_custom_rules(db, rules)
    return rules


def match_custom_rule(text: str, rules: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not rules or is_pre_order_blocked(text):
        return None
    cleaned = _normalize_chat_text(text)
    tokens = _extract_word_tokens(cleaned)
    for rule in rules:
        for kw in rule.get("keywords") or []:
            kw_norm = _normalize_chat_text(str(kw))
            if not kw_norm:
                continue
            pattern = r"(?<![0-9a-zа-я])" + re.escape(kw_norm) + r"(?![0-9a-zа-я])"
            if re.search(pattern, cleaned):
                return rule
            if " " not in kw_norm and len(kw_norm) >= 4:
                if any(fuzzy_token_match(tok, fuzzy_words=(kw_norm,)) for tok in tokens):
                    return rule
    return None


def get_auto_reply_settings(db: OrderDB, config: Config) -> dict[str, Any]:
    enabled = _parse_bool_setting(db.get_setting("auto_online_reply"), bool(config.auto_online_reply))
    mode_raw = (db.get_setting("auto_reply_mode") or "normal").strip().lower()
    mode = "away" if mode_raw == "away" else "normal"
    cooldown_min = _parse_int_setting(
        db.get_setting("auto_reply_cooldown_min"),
        DEFAULT_COOLDOWN_MIN,
        min_val=1,
        max_val=1440,
    )
    seller_pause_min = _parse_int_setting(
        db.get_setting("auto_reply_seller_pause_min"),
        DEFAULT_SELLER_PAUSE_MIN,
        min_val=0,
        max_val=1440,
    )
    custom_greeting = (db.get_setting("auto_reply_custom_greeting") or "").strip()
    away_text = (db.get_setting("auto_reply_away_text") or "").strip()
    rules = load_custom_rules(db)
    ai_keys = tuple(getattr(config, "ai_api_keys", ()) or ())
    ai_configured = bool(ai_keys)
    ai_enabled = _parse_bool_setting(
        db.get_setting("auto_reply_ai_enabled"),
        ai_configured,
    )
    ai_mode = normalize_ai_mode(
        db.get_setting("auto_reply_ai_mode") or getattr(config, "ai_reply_mode", "hybrid")
    )
    ai_model = (
        db.get_setting("auto_reply_ai_model")
        or getattr(config, "ai_model", DEFAULT_AI_MODEL)
        or DEFAULT_AI_MODEL
    ).strip()
    ai_prompt = (db.get_setting("auto_reply_ai_prompt") or "").strip()
    night_enabled = _parse_bool_setting(
        db.get_setting("auto_reply_night_enabled"),
        bool(getattr(config, "auto_reply_night_enabled", False)),
    )
    night_start_hour = _parse_int_setting(
        db.get_setting("auto_reply_night_start_hour"),
        int(getattr(config, "auto_reply_night_start_hour", 0) or 0),
        min_val=0,
        max_val=23,
    )
    night_end_hour = _parse_int_setting(
        db.get_setting("auto_reply_night_end_hour"),
        int(getattr(config, "auto_reply_night_end_hour", 9) or 0),
        min_val=0,
        max_val=23,
    )
    tz_offset_hours = _parse_int_setting(
        db.get_setting("auto_reply_tz_offset_hours"),
        int(getattr(config, "auto_reply_tz_offset_hours", 5) or 0),
        min_val=-12,
        max_val=14,
    )
    stall_enabled = _parse_bool_setting(db.get_setting("auto_reply_stall_enabled"), True)
    stall_delay_min = _parse_int_setting(
        db.get_setting("auto_reply_stall_delay_min"),
        DEFAULT_STALL_DELAY_MIN,
        min_val=0,
        max_val=30,
    )
    order_ai_enabled = _parse_bool_setting(db.get_setting("auto_reply_order_ai_enabled"), True)
    presence_idle_min = _parse_int_setting(
        db.get_setting("auto_reply_presence_idle_min"),
        DEFAULT_PRESENCE_IDLE_MIN,
        min_val=3,
        max_val=120,
    )
    presence_check_enabled = _parse_bool_setting(
        db.get_setting("auto_reply_presence_check_enabled"),
        True,
    )
    now_ts = time.time()
    night_active = bool(
        night_enabled
        and is_night_window_active(
            now_ts,
            start_hour=night_start_hour,
            end_hour=night_end_hour,
            tz_offset_hours=tz_offset_hours,
        )
    )
    settings_dict: dict[str, Any] = {
        "enabled": enabled,
        "mode": mode,
        "cooldown_min": cooldown_min,
        "seller_pause_min": seller_pause_min,
        "custom_greeting": custom_greeting,
        "away_text": away_text,
        "rules": rules,
        "ai_configured": ai_configured,
        "ai_enabled": ai_enabled,
        "ai_mode": ai_mode,
        "ai_model": ai_model,
        "ai_prompt": ai_prompt,
        "night_enabled": night_enabled,
        "night_start_hour": night_start_hour,
        "night_end_hour": night_end_hour,
        "tz_offset_hours": tz_offset_hours,
        "night_active": night_active,
        "stall_enabled": stall_enabled,
        "stall_delay_min": stall_delay_min,
        "order_ai_enabled": order_ai_enabled,
        "presence_idle_min": presence_idle_min,
        "presence_check_enabled": presence_check_enabled,
    }
    presence = evaluate_seller_presence(db, config, settings_dict, now_ts=now_ts)
    settings_dict["seller_present"] = bool(presence["present"])
    settings_dict["presence_reason"] = str(presence["reason"])
    settings_dict["presence_idle_age_min"] = presence["idle_age_min"]
    return settings_dict


def sync_auto_reply_config(db: OrderDB, config: Config) -> dict[str, Any]:
    settings = get_auto_reply_settings(db, config)
    config.auto_online_reply = bool(settings["enabled"])
    return settings


def set_auto_reply_enabled(db: OrderDB, config: Config, enabled: bool) -> bool:
    want = bool(enabled)
    db.set_setting("auto_online_reply", "1" if want else "0")
    config.auto_online_reply = want
    return want


def set_auto_reply_mode(db: OrderDB, mode: str) -> str:
    clean = "away" if str(mode or "").strip().lower() == "away" else "normal"
    db.set_setting("auto_reply_mode", clean)
    return clean


def set_auto_reply_cooldown_min(db: OrderDB, minutes: int) -> int:
    val = max(1, min(1440, int(minutes)))
    db.set_setting("auto_reply_cooldown_min", str(val))
    return val


def set_auto_reply_ai_enabled(db: OrderDB, enabled: bool) -> bool:
    want = bool(enabled)
    db.set_setting("auto_reply_ai_enabled", "1" if want else "0")
    return want


def set_auto_reply_ai_mode(db: OrderDB, mode: str) -> str:
    clean = normalize_ai_mode(mode)
    db.set_setting("auto_reply_ai_mode", clean)
    return clean


def set_auto_reply_ai_prompt(db: OrderDB, prompt: str) -> str:
    clean = str(prompt or "").strip()
    db.set_setting("auto_reply_ai_prompt", clean)
    return clean


def set_auto_reply_night_enabled(db: OrderDB, enabled: bool) -> bool:
    want = bool(enabled)
    db.set_setting("auto_reply_night_enabled", "1" if want else "0")
    return want


def set_auto_reply_night_hours(db: OrderDB, start_hour: int, end_hour: int) -> tuple[int, int]:
    s_hr = max(0, min(23, int(start_hour)))
    e_hr = max(0, min(23, int(end_hour)))
    db.set_setting("auto_reply_night_start_hour", str(s_hr))
    db.set_setting("auto_reply_night_end_hour", str(e_hr))
    return s_hr, e_hr


def set_auto_reply_stall_enabled(db: OrderDB, enabled: bool) -> bool:
    want = bool(enabled)
    db.set_setting("auto_reply_stall_enabled", "1" if want else "0")
    return want


def set_auto_reply_stall_delay_min(db: OrderDB, minutes: int) -> int:
    val = max(0, min(30, int(minutes)))
    db.set_setting("auto_reply_stall_delay_min", str(val))
    return val


def set_auto_reply_order_ai_enabled(db: OrderDB, enabled: bool) -> bool:
    want = bool(enabled)
    db.set_setting("auto_reply_order_ai_enabled", "1" if want else "0")
    return want


def set_auto_reply_presence_idle_min(db: OrderDB, minutes: int) -> int:
    val = max(3, min(120, int(minutes)))
    db.set_setting("auto_reply_presence_idle_min", str(val))
    return val


def set_auto_reply_presence_check_enabled(db: OrderDB, enabled: bool) -> bool:
    want = bool(enabled)
    db.set_setting("auto_reply_presence_check_enabled", "1" if want else "0")
    return want


def mark_presence_ping_sent(
    db: OrderDB,
    *,
    last_ts: float,
    sent_at: float | None = None,
) -> None:
    """Persist the activity timestamp covered by this 'are you here?' ping."""
    ts = float(sent_at if sent_at is not None else time.time())
    db.set_setting("presence_ping_for_ts", f"{float(last_ts):.3f}")
    db.set_setting("presence_last_ping_at", f"{ts:.3f}")


def evaluate_presence_ping(
    db: OrderDB,
    config: Config,
    *,
    sleep_level: str = "off",
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Check whether to send a one-shot 'are you here?' ping on transition to idle."""
    ts = float(now_ts if now_ts is not None else time.time())
    settings = get_auto_reply_settings(db, config)
    if not settings["enabled"]:
        return {"should_ping": False, "reason": "autoreply_disabled"}
    if not settings["presence_check_enabled"]:
        return {"should_ping": False, "reason": "ping_disabled"}
    if sleep_level in ("eco", "full"):
        return {"should_ping": False, "reason": "sleeping"}
    if settings["mode"] == "away":
        return {"should_ping": False, "reason": "away_mode"}
    if settings["night_active"]:
        return {"should_ping": False, "reason": "night_mode"}

    last_ts = float(get_last_presence_ts(db) or 0.0)
    if last_ts <= 0.0:
        return {"should_ping": False, "reason": "no_activity"}

    idle_limit_min = int(settings["presence_idle_min"])
    idle_limit_s = float(idle_limit_min) * 60.0
    age_s = float(ts - last_ts)
    if age_s < idle_limit_s:
        return {"should_ping": False, "reason": "still_active"}

    max_stale_s = max(idle_limit_s * 4.0, 3600.0)
    if age_s > max_stale_s:
        return {"should_ping": False, "reason": "stale"}

    raw_for = (db.get_setting("presence_ping_for_ts") or "").strip()
    try:
        pinged_for = float(raw_for) if raw_for else 0.0
    except ValueError:
        pinged_for = 0.0
    if pinged_for > 0.0 and last_ts <= pinged_for + 0.5:
        return {"should_ping": False, "reason": "already_pinged"}

    raw_last_ping = (db.get_setting("presence_last_ping_at") or "").strip()
    try:
        last_ping_at = float(raw_last_ping) if raw_last_ping else 0.0
    except ValueError:
        last_ping_at = 0.0
    if last_ping_at > 0.0 and 0.0 <= (ts - last_ping_at) < idle_limit_s:
        return {"should_ping": False, "reason": "ping_cooldown"}

    return {
        "should_ping": True,
        "reason": "idle_threshold_crossed",
        "last_presence_ts": last_ts,
        "idle_age_min": round(age_s / 60.0, 1),
        "idle_limit_min": idle_limit_min,
    }


def record_admin_presence(
    db: OrderDB,
    *,
    ts: float | None = None,
    force_persist: bool = False,
) -> float:
    """Record Telegram admin interaction timestamp with throttled SQLite persistence."""
    now_ts = float(ts if ts is not None else time.time())
    db_key = str(getattr(db, "db_path", "") or "default")
    _, last_write_mono = _ADMIN_PRESENCE_CACHE.get(db_key, (0.0, 0.0))
    now_mono = time.monotonic()
    should_persist = force_persist or (ts is not None) or (now_mono - last_write_mono) >= 30.0
    if should_persist:
        db.set_setting("last_admin_seen_at", f"{now_ts:.3f}")
        _ADMIN_PRESENCE_CACHE[db_key] = (now_ts, now_mono)
    else:
        _ADMIN_PRESENCE_CACHE[db_key] = (now_ts, last_write_mono)
    _trim_dict_fifo(_ADMIN_PRESENCE_CACHE)
    return now_ts


def get_last_presence_ts(db: OrderDB) -> float:
    """Return latest seller activity across FunPay/Playerok chats and Telegram admin actions."""
    db_key = str(getattr(db, "db_path", "") or "default")
    cached_ts, _ = _ADMIN_PRESENCE_CACHE.get(db_key, (0.0, 0.0))
    last_chat_fn = getattr(db, "get_last_seller_activity_at", None)
    last_chat = float(last_chat_fn() or 0.0) if callable(last_chat_fn) else 0.0
    raw_admin = (db.get_setting("last_admin_seen_at") or "").strip()
    try:
        db_admin = float(raw_admin) if raw_admin else 0.0
    except ValueError:
        db_admin = 0.0
    return max(last_chat, db_admin, cached_ts)


def evaluate_seller_presence(
    db: OrderDB,
    config: Config,
    settings: dict[str, Any] | None = None,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Infer whether seller is currently active/present or away/idle."""
    ts = float(now_ts if now_ts is not None else time.time())
    if settings is None:
        mode_raw = (db.get_setting("auto_reply_mode") or "normal").strip().lower()
        mode = "away" if mode_raw == "away" else "normal"
        night_enabled = _parse_bool_setting(
            db.get_setting("auto_reply_night_enabled"),
            bool(getattr(config, "auto_reply_night_enabled", False)),
        )
        night_start = _parse_int_setting(
            db.get_setting("auto_reply_night_start_hour"),
            int(getattr(config, "auto_reply_night_start_hour", 0) or 0),
            min_val=0,
            max_val=23,
        )
        night_end = _parse_int_setting(
            db.get_setting("auto_reply_night_end_hour"),
            int(getattr(config, "auto_reply_night_end_hour", 9) or 0),
            min_val=0,
            max_val=23,
        )
        tz_off = _parse_int_setting(
            db.get_setting("auto_reply_tz_offset_hours"),
            int(getattr(config, "auto_reply_tz_offset_hours", 5) or 0),
            min_val=-12,
            max_val=14,
        )
        idle_limit = _parse_int_setting(
            db.get_setting("auto_reply_presence_idle_min"),
            DEFAULT_PRESENCE_IDLE_MIN,
            min_val=3,
            max_val=120,
        )
    else:
        mode = str(settings.get("mode") or "normal")
        night_enabled = bool(settings.get("night_enabled"))
        night_start = int(settings.get("night_start_hour", 0))
        night_end = int(settings.get("night_end_hour", 9))
        tz_off = int(settings.get("tz_offset_hours", 5))
        idle_limit = int(settings.get("presence_idle_min", DEFAULT_PRESENCE_IDLE_MIN))

    last_ts = get_last_presence_ts(db)
    idle_age_min = round(max(0.0, (ts - last_ts) / 60.0), 1) if last_ts > 0 else None

    if mode == "away":
        return {"present": False, "reason": "away_mode", "last_presence_ts": last_ts, "idle_age_min": idle_age_min}

    night_now = bool(
        night_enabled
        and is_night_window_active(ts, start_hour=night_start, end_hour=night_end, tz_offset_hours=tz_off)
    )
    if night_now:
        if last_ts > 0 and 0.0 <= (ts - last_ts) < (SELLER_ACTIVE_NIGHT_SUPPRESS_MIN * 60.0):
            return {"present": True, "reason": "recent_activity", "last_presence_ts": last_ts, "idle_age_min": idle_age_min}
        return {"present": False, "reason": "night_mode", "last_presence_ts": last_ts, "idle_age_min": idle_age_min}

    if last_ts > 0 and 0.0 <= (ts - last_ts) < (float(idle_limit) * 60.0):
        return {"present": True, "reason": "recent_activity", "last_presence_ts": last_ts, "idle_age_min": idle_age_min}
    return {"present": False, "reason": "idle", "last_presence_ts": last_ts, "idle_age_min": idle_age_min}


def is_night_window_active(
    now_ts: float,
    *,
    start_hour: int = 0,
    end_hour: int = 9,
    tz_offset_hours: int = 5,
) -> bool:
    """Return True when local time at tz_offset_hours falls within [start_hour, end_hour)."""
    s = int(start_hour) % 24
    e = int(end_hour) % 24
    if s == e:
        return False
    tz = timezone(timedelta(hours=int(tz_offset_hours)))
    hour = datetime.fromtimestamp(float(now_ts), tz=tz).hour
    if s < e:
        return s <= hour < e
    return hour >= s or hour < e


_OTHER_BOT_RE = re.compile(
    r"(?:автоматическ\w+\s+сообщени|ожидайте\s+ответа\s+оператора|\bя\s+бот\b|"
    r"бот-?автоответчик|\bавтоответчик\b|это\s+автоматическ\w+\s+ответ)",
    re.IGNORECASE,
)


def _looks_like_other_bot(msg_text: str, history: Iterable[dict[str, str]] | None = None) -> bool:
    """Detect automated buyer/seller bots via trigger phrases or repeated messages."""
    raw = str(msg_text or "").strip()
    if not raw:
        return False
    if _OTHER_BOT_RE.search(raw):
        return True
    norm_msg = re.sub(r"\s+", " ", raw.lower())
    if len(norm_msg) < 15 or not history:
        return False
    buyer_msgs = [
        re.sub(r"\s+", " ", str(item.get("text") or "").strip().lower())
        for item in history
        if str(item.get("role") or "") not in ("seller", "system_order", "system_purchase")
        and str(item.get("text") or "").strip()
    ]
    if buyer_msgs and buyer_msgs[-1] == norm_msg:
        buyer_msgs = buyer_msgs[:-1]
    if len(buyer_msgs) >= 2 and buyer_msgs[-1] == norm_msg and buyer_msgs[-2] == norm_msg:
        return True
    return False


def _build_order_context_for_chat(db: OrderDB, chat_id: str, marketplace: str) -> str:
    try:
        return db.get_latest_order_context_for_chat(chat_id, marketplace)
    except Exception as exc:
        logger.warning("Order context unavailable (%s)", type(exc).__name__)
        return ""


def _is_ai_blocked(text: str) -> bool:
    """Block spam, seller echoes, IDs, and ack-only replies while letting objections/questions reach AI."""
    cleaned = _normalize_chat_text(text)
    if not cleaned or len(cleaned) > 1200:
        return True
    tokens = _extract_word_tokens(cleaned)
    if _PREORDER_SPAM_RE.search(cleaned) or _SELLER_MESSAGE_RE.search(cleaned):
        return True
    if _PREORDER_ID_ONLY_RE.match(cleaned) or _is_ack_only(cleaned, tokens):
        return True
    return False


async def _playerok_history_guard(
    db: OrderDB,
    bridge: Any,
    chat_id: str,
    rate_key: str,
    ts: float,
    *,
    allow_order_chat: bool = False,
) -> tuple[list[dict[str, str]], str | None]:
    state = await asyncio.to_thread(db.get_chat_reply_state, rate_key)
    if state and state.get("last_purchase_at"):
        return [], "purchase_chat"
    has_db_orders = await asyncio.to_thread(db.has_chat_orders, chat_id, "playerok")
    if has_db_orders and not allow_order_chat:
        return [], "active_order_chat"
    try:
        history = list(await bridge.get_chat_history(chat_id, limit=8))
        roles = {item["role"] for item in history}
    except Exception:
        return [], "history_error"
    if "system_purchase" in roles:
        await asyncio.to_thread(db.record_chat_purchase, rate_key, ts=ts)
        return [], "purchase_chat"
    if "system_order" in roles and not allow_order_chat:
        return [], "active_order_chat"
    return history, None


async def maybe_handle_pre_order_reply(
    *,
    db: OrderDB,
    config: Config,
    bridge: Any,
    marketplace: str,
    chat_id: str,
    msg_text: str,
    now_ts: float | None = None,
    ai_generator: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    is_auto_reply_badge: bool = False,
    allow_order_chat: bool = False,
    stall_mode: bool | None = None,
) -> dict[str, Any]:
    """Decide and send a smart AI/template reply with presence awareness, FAQ rules, and order-chat support."""
    if is_auto_reply_badge:
        return {"replied": False, "skipped_reason": "other_bot_badge"}
    settings = await asyncio.to_thread(sync_auto_reply_config, db, config)
    if not settings["enabled"] or bridge is None:
        return {"replied": False, "skipped_reason": "disabled"}

    rate_key = f"{marketplace}:{chat_id}"
    async with _get_chat_lock(rate_key):
        return await _maybe_handle_pre_order_reply_locked(
            db=db,
            config=config,
            bridge=bridge,
            marketplace=marketplace,
            chat_id=chat_id,
            msg_text=msg_text,
            now_ts=now_ts,
            ai_generator=ai_generator,
            is_auto_reply_badge=is_auto_reply_badge,
            allow_order_chat=allow_order_chat,
            stall_mode=stall_mode,
        )


async def _maybe_handle_pre_order_reply_locked(
    *,
    db: OrderDB,
    config: Config,
    bridge: Any,
    marketplace: str,
    chat_id: str,
    msg_text: str,
    now_ts: float | None = None,
    ai_generator: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    is_auto_reply_badge: bool = False,
    allow_order_chat: bool = False,
    stall_mode: bool | None = None,
) -> dict[str, Any]:
    rate_key = f"{marketplace}:{chat_id}"
    settings = await asyncio.to_thread(sync_auto_reply_config, db, config)
    has_hist_fn = getattr(db, "has_chat_orders", None)
    playerok = marketplace == "playerok"
    has_history = bool(await asyncio.to_thread(has_hist_fn, chat_id, marketplace)) if callable(has_hist_fn) else False

    ai_keys = tuple(getattr(config, "ai_api_keys", ()) or ())
    use_ai = bool(settings["ai_enabled"] and (ai_keys or ai_generator is not None))
    matched_rule = match_custom_rule(msg_text, settings["rules"])

    if use_ai:
        if matched_rule is None and _is_ai_blocked(msg_text):
            return {"replied": False, "skipped_reason": "not_pre_order"}
    elif matched_rule is None and not should_auto_reply_pre_order(
        msg_text, has_order_history=has_history
    ):
        return {"replied": False, "skipped_reason": "not_pre_order"}

    ts = float(now_ts if now_ts is not None else time.time())
    state = await asyncio.to_thread(db.get_chat_reply_state, rate_key)
    last_auto = float(state.get("last_auto_reply_at") or 0.0) if state else 0.0
    last_seller = float(state.get("last_seller_reply_at") or 0.0) if state else 0.0
    if state is not None:
        purchase_mute_s = float(DEFAULT_PURCHASE_MUTE_HOURS) * 3600.0
        last_purchase = float(state.get("last_purchase_at") or 0.0)
        if purchase_mute_s > 0 and last_purchase > 0 and (ts - last_purchase) < purchase_mute_s:
            return {"replied": False, "skipped_reason": "purchase_chat"}

        seller_pause_s = float(settings["seller_pause_min"]) * 60.0
        if seller_pause_s > 0 and last_seller > 0 and (ts - last_seller) < seller_pause_s:
            return {"replied": False, "skipped_reason": "seller_active"}

    hist_fn = getattr(bridge, "get_chat_history", None)
    history: list[dict[str, str]] = []
    if playerok:
        history, reason = await _playerok_history_guard(
            db, bridge, chat_id, rate_key, ts, allow_order_chat=allow_order_chat
        )
        if reason:
            return {"replied": False, "skipped_reason": reason}
    elif callable(hist_fn):
        try:
            history = list(await hist_fn(chat_id, limit=8) or [])
        except Exception:
            return {"replied": False, "skipped_reason": "history_error"}
    if any(str(item.get("role") or "") == "system_purchase" for item in history):
        await asyncio.to_thread(db.record_chat_purchase, rate_key, ts=ts)
        return {"replied": False, "skipped_reason": "purchase_chat"}
    if any(str(item.get("role") or "") == "system_order" for item in history):
        has_history = True

    if (
        has_history
        and not allow_order_chat
        and matched_rule is None
        and not should_auto_reply_pre_order(msg_text, has_order_history=True)
    ):
        return {"replied": False, "skipped_reason": "active_order_chat"}
    is_order_chat = bool(has_history and allow_order_chat and not should_auto_reply_pre_order(msg_text, has_order_history=True))
    if _looks_like_other_bot(msg_text, history):
        return {"replied": False, "skipped_reason": "other_bot_detected"}

    mode = settings["mode"]
    is_night_now = bool(
        settings["night_enabled"]
        and is_night_window_active(
            ts,
            start_hour=settings["night_start_hour"],
            end_hour=settings["night_end_hour"],
            tz_offset_hours=settings["tz_offset_hours"],
        )
    )
    if is_night_now:
        last_any_seller = float(await asyncio.to_thread(get_last_presence_ts, db))
        if last_any_seller > 0 and 0.0 <= (ts - last_any_seller) < (SELLER_ACTIVE_NIGHT_SUPPRESS_MIN * 60.0):
            is_night_now = False
    effective_away = (mode == "away") or is_night_now
    presence = await asyncio.to_thread(evaluate_seller_presence, db, config, settings, now_ts=ts)
    seller_present = bool(presence["present"])
    effective_stall = bool(stall_mode) if stall_mode is not None else (not seller_present)

    # Try AI-powered response when enabled (FAQ match passed as factual hint)
    ai_err = ""
    if use_ai:
        if last_seller > last_auto or last_auto <= 0.0:
            _AI_STREAK.pop(rate_key, None)
        streak_ts, streak = _AI_STREAK.get(rate_key, (0.0, 0))
        if streak_ts and (ts - streak_ts) > float(settings["cooldown_min"]) * 60.0:
            streak = 0

        gen_fn = ai_generator or generate_ai_pre_order_reply
        facts = await seller.collect(db, bridge, marketplace, chat_id, msg_text, history,
                                     is_order_chat or has_history, config)
        ai_kwargs: dict[str, Any] = {
            "api_keys": ai_keys,
            "model": settings["ai_model"],
            "marketplace": marketplace,
            "msg_text": seller.public_text(msg_text),
            "history": seller.public_history(history),
            "custom_prompt": settings["ai_prompt"],
            "away_mode": effective_away,
            "away_text": settings["away_text"],
            "night_mode": is_night_now,
            "night_until_hour": settings["night_end_hour"],
            "faq_hint": (str(matched_rule["reply"]) if matched_rule is not None else ""),
        }
        order_ctx = ""
        if is_order_chat or has_history:
            order_ctx = await asyncio.to_thread(_build_order_context_for_chat, db, chat_id, marketplace)
        try:
            sig = inspect.signature(gen_fn)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if has_varkw or "store_facts" in sig.parameters:
                ai_kwargs["store_facts"] = facts.text
            if has_varkw or "order_chat" in sig.parameters:
                ai_kwargs["order_chat"] = is_order_chat
            if (has_varkw or "order_context" in sig.parameters) and order_ctx:
                ai_kwargs["order_context"] = seller.public_text(order_ctx)
            if has_varkw or "stall_mode" in sig.parameters:
                ai_kwargs["stall_mode"] = effective_stall
            if has_varkw or "allow_order_chat" in sig.parameters:
                ai_kwargs["allow_order_chat"] = allow_order_chat
        except (TypeError, ValueError):
            pass

        if facts.direct and not is_order_chat and not seller.ISSUE.search(msg_text) and not seller.MONEY.search(msg_text):
            ai_res = {"ok": True, "action": "reply", "reply": facts.direct, "reason": "stock_check"}
        else:
            ai_res = await gen_fn(**ai_kwargs)
        if not ai_res.get("ok"):
            ai_err = str(ai_res.get("error") or "").strip()
        if ai_res.get("ok"):
            action = str(ai_res.get("action") or "reply").lower()
            reply_txt = str(ai_res.get("reply") or "").strip()
            reason = str(ai_res.get("reason") or "").strip()
            if action == "skip" or not reply_txt:
                return {"replied": False, "skipped_reason": "ai_skip", "ai_reason": reason}

            if playerok:
                _, skip_reason = await _playerok_history_guard(
                    db, bridge, chat_id, rate_key, ts, allow_order_chat=allow_order_chat
                )
                if skip_reason:
                    return {"replied": False, "skipped_reason": skip_reason}

            ai_mode = settings["ai_mode"]
            if facts.suggested:
                try:
                    counts = await asyncio.to_thread(db.count_afk_stock)
                except Exception:
                    counts = {}
                if any(not counts.get(key) for key in facts.suggested):
                    reply_txt = "Остаток изменился. Какая игра вас интересует?"
            if facts.alias:
                try:
                    latest = (await asyncio.to_thread(db.count_afk_stock, facts.alias)).get(facts.alias, 0)
                except Exception:
                    latest = None
                if latest != facts.count:
                    reply_txt = "Остаток изменился. Перед оплатой нужно ещё раз проверить наличие."
            force_draft = (
                ai_mode == "draft"
                or bool(facts.admin)
                or seller.needs_review(msg_text, reply_txt, facts.direct)
                or (ai_mode in ("hybrid", "auto") and action == "draft")
                or streak >= MAX_AI_CONSECUTIVE_REPLIES
            )
            if force_draft:
                return {
                    "replied": False,
                    "skipped_reason": "ai_draft",
                    "draft_reply": reply_txt,
                    "seller_note": facts.admin,
                    "topic": "ai_draft",
                    "topic_label": TOPIC_LABELS_RU["ai_draft"],
                    "ai_reason": reason,
                    "seller_present": seller_present,
                    "presence_reason": presence["reason"],
                    "stall_enabled": bool(settings["stall_enabled"]),
                    "stall_delay_min": int(settings["stall_delay_min"]),
                    "order_chat": is_order_chat,
                    "history": history,
                    "night_mode": is_night_now,
                    "away_mode": effective_away,
                }

            if streak >= MAX_AI_CONSECUTIVE_REPLIES:
                return {"replied": False, "skipped_reason": "cooldown", "ai_reason": "max_ai_streak"}

            sent = await bridge.send_chat_message(chat_id, reply_txt)
            if not sent:
                return {"replied": False, "skipped_reason": "send_failed", "topic": "ai"}
            _AI_STREAK[rate_key] = (ts, streak + 1)
            _trim_dict_fifo(_AI_STREAK)
            topic_key = "ai_order" if is_order_chat else "ai"
            await asyncio.to_thread(db.record_chat_auto_reply, rate_key, topic=topic_key, ts=ts)
            if is_night_now:
                lbl = f"ИИ · Ночь ({settings['ai_model']})"
            elif is_order_chat:
                lbl = f"ИИ · Заказ ({settings['ai_model']})"
            elif effective_stall:
                lbl = f"ИИ · Удержание ({settings['ai_model']})"
            else:
                lbl = f"ИИ ({settings['ai_model']})"
            return {
                "replied": True,
                "topic": topic_key,
                "topic_label": lbl,
                "reply_text": reply_txt,
                "ai_reason": reason,
                "seller_present": seller_present,
                "presence_reason": presence["reason"],
                "presence_idle_age_min": presence["idle_age_min"],
                "order_chat": is_order_chat,
            }
        if is_order_chat:
            return {
                "replied": False,
                "skipped_reason": "ai_failed",
                "ai_error": ai_err,
                "seller_present": seller_present,
                "presence_reason": presence["reason"],
                "stall_enabled": bool(settings["stall_enabled"]),
                "stall_delay_min": int(settings["stall_delay_min"]),
                "order_chat": True,
                "history": history,
                "night_mode": is_night_now,
                "away_mode": effective_away,
            }

    if is_order_chat:
        return {"replied": False, "skipped_reason": "active_order_chat"}

    # Classic template / FAQ / fallback path
    if matched_rule is None and not should_auto_reply_pre_order(
        msg_text, has_order_history=has_history
    ):
        return {
            "replied": False,
            "skipped_reason": "ai_failed" if use_ai else "not_pre_order",
            "ai_error": ai_err if use_ai else "",
            "seller_present": seller_present,
            "presence_reason": presence["reason"],
            "stall_enabled": bool(settings["stall_enabled"]),
            "stall_delay_min": int(settings["stall_delay_min"]),
            "order_chat": is_order_chat,
            "history": history,
            "night_mode": is_night_now,
            "away_mode": effective_away,
        }
    if has_history and matched_rule is None and not should_auto_reply_pre_order(
        msg_text, has_order_history=True
    ):
        return {"replied": False, "skipped_reason": "active_order_chat"}
    if state is not None:
        cooldown_s = float(settings["cooldown_min"]) * 60.0
        if last_auto > 0 and (ts - last_auto) < cooldown_s:
            return {"replied": False, "skipped_reason": "cooldown"}

    if effective_away:
        topic = "away"
        night_default = (
            f"Здравствуйте! Сейчас уже отошёл спать / не за рабочим ПК (буду ближе к {settings['night_end_hour']:02d}:00). "
            "Можете спокойно оставить заказ или скинуть ТЗ и референсы сюда — утром сразу проверю и отпишусь. "
            "Если нужно срочно прямо сейчас — увы, до утра выполнить не смогу."
        )
        reply_text = format_pre_order_reply(
            "online_general",
            mode="away",
            away_text=settings["away_text"] or (night_default if is_night_now else ""),
        )
    elif matched_rule is not None:
        topic = "faq"
        reply_text = str(matched_rule["reply"])
    else:
        topic = classify_pre_order_topic(msg_text)
        reply_text = format_pre_order_reply(
            topic,
            mode="normal",
            custom_greeting=settings["custom_greeting"],
        )

    if playerok:
        _, reason = await _playerok_history_guard(db, bridge, chat_id, rate_key, ts)
        if reason:
            return {"replied": False, "skipped_reason": reason}
    sent = await bridge.send_chat_message(chat_id, reply_text)
    if not sent:
        return {"replied": False, "skipped_reason": "send_failed", "topic": topic}

    await asyncio.to_thread(db.record_chat_auto_reply, rate_key, topic=topic, ts=ts)
    label = TOPIC_LABELS_RU.get(topic, topic)
    if matched_rule is not None and topic == "faq":
        kw_preview = ", ".join((matched_rule.get("keywords") or [])[:2])
        if kw_preview:
            label = f"FAQ «{kw_preview}»"
    return {
        "replied": True,
        "topic": topic,
        "topic_label": label,
        "reply_text": reply_text,
    }


class StallManager:
    """Manages delayed holding ('buy time') replies when the seller hasn't responded."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._ack_ts: dict[str, float] = {}
        self._last_stall_ts: dict[str, float] = {}

    def cancel(self, rate_key: str, *, mark_ack: bool = False) -> None:
        task = self._tasks.pop(rate_key, None)
        if task is not None and not task.done():
            task.cancel()
        if mark_ack:
            self._ack_ts[rate_key] = time.time()

    def cancel_all(self) -> None:
        for rate_key in list(self._tasks.keys()):
            self.cancel(rate_key, mark_ack=False)

    def has_pending(self, rate_key: str) -> bool:
        t = self._tasks.get(rate_key)
        return t is not None and not t.done()

    def pending_count(self) -> int:
        return sum(1 for t in self._tasks.values() if t is not None and not t.done())

    def schedule(
        self,
        *,
        db: OrderDB,
        config: Config,
        bridge: Any,
        marketplace: str,
        chat_id: str,
        msg_text: str,
        order_chat: bool = False,
        history: list[dict[str, str]] | None = None,
        wait_seconds: float | None = None,
        on_sent: Callable[[str], Awaitable[None]] | None = None,
        stall_generator: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        settings: dict[str, Any] | None = None,
    ) -> bool:
        if bridge is None:
            return False
        rate_key = f"{marketplace}:{chat_id}"
        if settings is None:
            settings = get_auto_reply_settings(db, config)
        if not settings["enabled"] or not settings["stall_enabled"]:
            return False

        now = time.time()
        last_stall = self._last_stall_ts.get(rate_key, 0.0)
        if last_stall > 0 and (now - last_stall) < (DEFAULT_STALL_COOLDOWN_MIN * 60.0):
            return False

        if wait_seconds is None:
            delay_s = float(settings["stall_delay_min"]) * 60.0
            if settings["seller_present"]:
                wait_s = max(10.0, delay_s)
            else:
                wait_s = min(45.0, delay_s) if delay_s > 0 else 0.0
        else:
            wait_s = max(0.0, float(wait_seconds))

        self.cancel(rate_key, mark_ack=False)
        scheduled_at = now

        async def _runner() -> None:
            try:
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
                if self._ack_ts.get(rate_key, 0.0) >= scheduled_at:
                    return
                cur_settings = await asyncio.to_thread(sync_auto_reply_config, db, config)
                if not cur_settings["enabled"] or not cur_settings["stall_enabled"]:
                    return
                state = await asyncio.to_thread(db.get_chat_reply_state, rate_key)
                if state is not None:
                    last_seller = float(state.get("last_seller_reply_at") or 0.0)
                    if last_seller >= scheduled_at:
                        return
                    last_purchase = float(state.get("last_purchase_at") or 0.0)
                    if last_purchase > 0:
                        return
                if not getattr(bridge, "is_connected", True):
                    return

                chat_hist = list(history or [])
                hist_fn = getattr(bridge, "get_chat_history", None)
                if callable(hist_fn):
                    try:
                        chat_hist = list(await hist_fn(chat_id, limit=8) or [])
                    except Exception as exc:
                        logger.debug("Could not refresh chat history (%s)", type(exc).__name__)
                if any(str(item.get("role") or "") == "system_purchase" for item in chat_hist):
                    await asyncio.to_thread(db.record_chat_purchase, rate_key)
                    return

                gen = stall_generator or generate_ai_stall_reply
                ai_keys = tuple(getattr(config, "ai_api_keys", ()) or ())
                gen_res = await gen(
                    api_keys=ai_keys,
                    model=cur_settings["ai_model"],
                    marketplace=marketplace,
                    msg_text=seller.public_text(msg_text),
                    history=seller.public_history(chat_hist),
                    custom_prompt=cur_settings["ai_prompt"],
                    away_mode=(cur_settings["mode"] == "away") or cur_settings["night_active"],
                    away_text=cur_settings["away_text"],
                    night_mode=cur_settings["night_active"],
                    night_until_hour=cur_settings["night_end_hour"],
                    order_chat=order_chat,
                )
                stall_txt = str(gen_res.get("reply") or "").strip()
                if not stall_txt or seller.needs_review(msg_text, stall_txt):
                    return
                sent = await bridge.send_chat_message(chat_id, stall_txt)
                if not sent:
                    return
                self._last_stall_ts[rate_key] = time.time()
                await asyncio.to_thread(db.record_chat_auto_reply, rate_key, topic="ai_stall")
                if on_sent is not None:
                    await on_sent(stall_txt)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning("StallManager error (%s): %s", rate_key, exc)
                return
            finally:
                cur_t = self._tasks.get(rate_key)
                if cur_t is asyncio.current_task():
                    self._tasks.pop(rate_key, None)

        self._tasks[rate_key] = asyncio.create_task(_runner())
        return True
