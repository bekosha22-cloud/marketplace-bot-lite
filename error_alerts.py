"""Throttled Telegram error alerting and recovery tracking for background loops."""
from __future__ import annotations

import html
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from db import OrderDB

logger = logging.getLogger(__name__)


_proxy = re.compile(r"(?i)(https?|socks[45]h?)://[^\s/]+@")
_telegram = re.compile(r"(?<!\d)\d{5,}:[A-Za-z0-9_-]{20,}")
_credential = re.compile(
    r"""(?ix)
    (?P<label>\b(?:[a-z0-9_]*token|[a-z0-9_]*api[_-]?key[s]?|[a-z0-9_]*golden_key(?:_\d+)?
    |auth-token|[a-z0-9_]*password|пароль|authorization|cookie|set-cookie|secrets
    |secret_key|backup_code_?\d*|[a-z0-9_]*cdk)\b
    ["']?\s*[:=]\s*)
    (?:"[^"\n]*"|'[^'\n]*'|[^\n]+)
    """
)


def redact_sensitive(text: str) -> str:
    """Remove credentials before formatting, truncating or storing diagnostic text."""
    text = _proxy.sub(r"\1://***@", text)
    text = _telegram.sub("***", text)
    return _credential.sub(r"\g<label>***", text)


class ErrorAlertManager:
    """Tracks active system errors and sends throttled Telegram alerts + recovery notices."""

    SETTING_ENABLED = "error_alerts_enabled"

    def __init__(
        self,
        send_fn: Callable[[str], Awaitable[Any]],
        *,
        db: OrderDB | None = None,
        default_cooldown_s: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._send_fn = send_fn
        self.db = db
        self.default_cooldown_s = max(0.0, float(default_cooldown_s))
        self._clock = clock
        self._last_sent: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}
        self._active: dict[str, dict[str, Any]] = {}
        self._enabled_mem: bool = True

    def is_enabled(self) -> bool:
        if self.db is None:
            return self._enabled_mem
        raw = (self.db.get_setting(self.SETTING_ENABLED) or "").strip().lower()
        if not raw:
            return True
        if raw in ("0", "false", "off", "no", "нет"):
            return False
        return True

    def set_enabled(self, enabled: bool) -> bool:
        want = bool(enabled)
        self._enabled_mem = want
        if self.db is not None:
            self.db.set_setting(self.SETTING_ENABLED, "1" if want else "0")
        return want

    def get_active_errors(self) -> dict[str, dict[str, Any]]:
        return {k: dict(v) for k, v in self._active.items()}

    async def report(
        self,
        key: str,
        title: str,
        detail: str = "",
        *,
        hint: str = "",
        cooldown_s: float | None = None,
        severity: str = "error",
    ) -> bool:
        """Record an error and send a throttled Telegram notification if enabled."""
        if not self.is_enabled():
            return False

        now = float(self._clock())
        cd = self.default_cooldown_s if cooldown_s is None else max(0.0, float(cooldown_s))
        title = redact_sensitive(str(title))
        detail = redact_sensitive(str(detail or ""))
        hint = redact_sensitive(str(hint or ""))
        self._active[key] = {
            "title": str(title),
            "detail": str(detail or "").strip()[:300],
            "severity": str(severity or "error"),
            "updated_at": now,
        }

        last = self._last_sent.get(key)
        if last is not None and (now - last) < cd:
            self._suppressed[key] = self._suppressed.get(key, 0) + 1
            return False

        suppressed = int(self._suppressed.get(key, 0) or 0)
        icon = "🚨" if severity == "error" else "⚠️"
        parts = [f"{icon} <b>{html.escape(str(title))}</b>"]
        clean_detail = str(detail or "").strip()[:600]
        if clean_detail:
            parts.append(f"<code>{html.escape(clean_detail)}</code>")
        if suppressed > 0:
            parts.append(f"<i>(повторилось ещё {suppressed} раз за время паузы)</i>")
        clean_hint = str(hint or "").strip()
        if clean_hint:
            parts.append(f"💡 {html.escape(clean_hint)}")

        text = "\n".join(parts)
        try:
            await self._send_fn(text)
        except Exception as exc:
            logger.warning("Не удалось отправить error-alert (%s): %s", key, exc)
            return False

        self._last_sent[key] = now
        self._suppressed[key] = 0
        return True

    async def resolve(self, key: str, recovery_text: str = "") -> bool:
        """Clear an active error and optionally send a recovery notice."""
        if key not in self._active:
            return False
        self._active.pop(key, None)
        self._suppressed.pop(key, None)
        recovery_text = redact_sensitive(recovery_text or "")
        if recovery_text and self.is_enabled():
            try:
                await self._send_fn(recovery_text)
                return True
            except Exception as exc:
                logger.warning("Не удалось отправить recovery-alert (%s): %s", key, exc)
                return False
        return False
