"""Asynchronous FunPay listener and chat sender built on aioFunPayAPI."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import aiohttp
import funpay_ranks
from aioFunPayAPI import Account, Runner
from aioFunPayAPI.account import _ResponseWrapper
from aioFunPayAPI.common import exceptions
from aioFunPayAPI.common.enums import EventTypes, OrderStatuses
from bs4 import BeautifulSoup

from config import match_afk_product_by_lot, match_product_by_lot

logger = logging.getLogger(__name__)

_CHAT_NODE_RE = re.compile(r"chat/\?node=(\d+)")
_FUNPAY_SECRET_MAX_LEN = 120


def _compact_funpay_secret_line(line: str, max_len: int = _FUNPAY_SECRET_MAX_LEN) -> str:
    """Shorten verbose payload lines so each line fits FunPay's secrets length limit."""
    clean = " ".join(str(line or "").split()).strip()
    if len(clean) <= max_len:
        return clean
    if " | Дропы" in clean:
        head = clean.split(" | Дропы", 1)[0].strip()
        if head and len(head) <= max_len:
            return head
        clean = head or clean
    if len(clean) <= max_len:
        return clean
    return clean[:max_len].rstrip()


def is_own_purchase_system_message(text: str | None, my_username: str | None) -> bool:
    """Return True if a FunPay system message indicates we bought an order from a seller."""
    uname = (my_username or "").strip()
    raw = (text or "").strip()
    if not uname or not raw:
        return False
    pattern = (
        r"(?:покупатель|buyer)\s+"
        + re.escape(uname)
        + r"(?![0-9a-zа-яё_.-])\s+(?:оплатил|has\s+paid|paid)"
    )
    return re.search(pattern, raw, re.IGNORECASE) is not None
_SYSTEM_ORDER_HEADERS = {
    "Краткое описание",
    "Подробное описание",
    "Сумма",
    "Категория",
    "Статус",
    "Открыт",
    "Закрыт",
}


def extract_order_buyer_params(order_html: str | None) -> dict[str, str]:
    """Extract custom checkout fields entered by the buyer on the FunPay order page."""
    if not order_html:
        return {}
    soup = BeautifulSoup(order_html, "html.parser")
    params: dict[str, str] = {}
    for div in soup.find_all("div", {"class": "param-item"}):
        header = div.find("h5")
        if header is None:
            continue
        label = header.get_text(" ", strip=True)
        if not label or label in _SYSTEM_ORDER_HEADERS:
            continue
        val_div = div.find("div")
        if val_div is None:
            continue
        value = val_div.get_text(" ", strip=True)
        if value:
            params[label] = value
    return params


_PREFERRED_SELECT_WORDS = (
    "steam",
    "pc",
    "пк",
    "standard",
    "базов",
    "оффлайн",
    "global",
    "другое",
    "любой",
)


def funpay_save_error(response: Any) -> dict[str, Any] | None:
    """Require an explicit save acknowledgement. Never echo form contents."""
    status = getattr(response, "status_code", 0)
    if status != 200:
        return {
            "error": f"FunPay HTTP {status}",
            "uncertain": not (400 <= status < 500) or status == 408,
        }
    try:
        body = response.json()
    except (ValueError, TypeError, AttributeError):
        body = None
    if isinstance(body, dict):
        if body.get("error") or body.get("errors") or body.get("done") in (False, 0):
            return {"error": "FunPay отклонил сохранение лота", "uncertain": False}
        if body.get("done") is True or ("done" not in body and body.get("error") in (False, 0)):
            return None
    return {"error": "FunPay не подтвердил сохранение лота", "uncertain": True}


def extract_funpay_form_fields(html_text: str) -> dict[str, str] | None:
    """Parse FunPay offerEdit form HTML/JSON into a ready POST payload dict."""
    raw = html_text.strip()
    if raw.startswith("{"):
        try:
            parsed_json = json.loads(raw)
            if isinstance(parsed_json, dict) and "html" in parsed_json:
                raw = parsed_json["html"]
        except json.JSONDecodeError:
            pass

    soup = BeautifulSoup(raw, "html.parser")
    form = soup.find("form")
    if form is None:
        return None

    fields: dict[str, str] = {"active": "", "deactivate_after_sale": "", "auto_delivery": ""}
    for inp in form.find_all("input"):
        name = inp.get("name")
        if not name:
            continue
        itype = (inp.get("type") or "").lower()
        if itype == "checkbox":
            if inp.has_attr("checked"):
                fields[name] = "on"
            elif name not in fields:
                fields[name] = ""
        else:
            fields[name] = inp.get("value") or ""

    for ta in form.find_all("textarea"):
        name = ta.get("name")
        if name:
            fields[name] = ta.get_text() or ""

    for sel in form.find_all("select"):
        name = sel.get("name")
        if not name:
            continue
        selected = sel.find("option", selected=True)
        val = (selected.get("value") or "") if selected else ""
        if not val:
            options = [
                (opt.get("value") or "", opt.get_text(" ", strip=True).lower())
                for opt in sel.find_all("option")
                if (opt.get("value") or "").strip()
            ]
            if options:
                val = next(
                    (
                        v
                        for v, lbl in options
                        if any(w in lbl or w in v.lower() for w in _PREFERRED_SELECT_WORDS)
                    ),
                    options[0][0],
                )
        fields[name] = val

    return fields


class CookieAwareAccount(Account):
    """Account subclass preserving FunPay anti-bot cookies (e.g. golden_seal) across requests."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._extra_cookies: dict[str, str] = {}
        self._session: aiohttp.ClientSession | None = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.requests_timeout)
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def method(
        self,
        request_method: Literal["post", "get"],
        api_method: str,
        headers: dict[str, Any],
        payload: Any,
        exclude_phpsessid: bool = False,
        raise_not_200: bool = False,
    ) -> _ResponseWrapper:
        req_headers = dict(headers or {})
        cookie_parts = [f"golden_key={self.golden_key}"]
        if self.phpsessid and not exclude_phpsessid:
            cookie_parts.append(f"PHPSESSID={self.phpsessid}")
        for k, v in self._extra_cookies.items():
            if k == "golden_key":
                continue
            if k == "PHPSESSID" and (self.phpsessid or exclude_phpsessid):
                continue
            cookie_parts.append(f"{k}={v}")
        req_headers["cookie"] = "; ".join(cookie_parts)
        if self.user_agent:
            req_headers["user-agent"] = self.user_agent

        link = (
            api_method
            if api_method.startswith("https://funpay.com")
            else "https://funpay.com/" + api_method
        )
        timeout = aiohttp.ClientTimeout(total=self.requests_timeout)
        session = self._get_session()
        method_func = getattr(session, request_method)
        proxy_url = self.proxy.get("https") or self.proxy.get("http") if self.proxy else None
        if isinstance(payload, dict) and any(isinstance(v, (list, tuple)) for v in payload.values()):
            expanded: list[tuple[str, Any]] = []
            for k, v in payload.items():
                if isinstance(v, (list, tuple)):
                    for item in v:
                        expanded.append((str(k), item))
                else:
                    expanded.append((str(k), v))
            data: Any = expanded
        else:
            data = payload if payload else None
        async with method_func(
            link,
            headers=req_headers,
            data=data,
            proxy=proxy_url,
            timeout=timeout,
        ) as response:
            body = await response.read()
            for k, morsel in response.cookies.items():
                if k != "golden_key" and morsel.value:
                    self._extra_cookies[k] = morsel.value
            wrapper = _ResponseWrapper(
                response.status,
                body,
                response.headers,
                response.cookies,
                url=link,
                request_method=request_method.upper(),
                request_headers=req_headers,
                request_body=payload,
            )
            if response.status == 403:
                raise exceptions.UnauthorizedError(wrapper)
            if response.status != 200 and raise_not_200:
                raise exceptions.RequestFailedError(wrapper)
            return wrapper


class SafeRunner(Runner):
    """Runner subclass that gracefully ignores non-dict updates and supports dynamic poll delay."""

    def __init__(self, account: Account, delay_fn: Callable[[], float] | None = None):
        super().__init__(account)
        self._delay_fn = delay_fn

    async def listen(
        self,
        requests_delay: float = 6.0,
        ignore_exceptions: bool = True,
    ):
        while True:
            try:
                updates = await self.get_updates()
                events = await self.parse_updates(updates)
                for event in events:
                    yield event
            except Exception as exc:
                if not ignore_exceptions:
                    raise
                logger.error("Ошибка получения событий FunPay: %s", exc)
            delay = float(self._delay_fn()) if self._delay_fn is not None else float(requests_delay)
            await asyncio.sleep(max(1.0, delay))

    async def parse_chat_updates(self, obj: dict[str, Any]) -> list[Any]:
        data = obj.get("data")
        if not isinstance(data, dict) or "html" not in data:
            if obj.get("tag"):
                self._Runner__last_msg_event_tag = obj.get("tag")
            return []
        return await super().parse_chat_updates(obj)

    async def parse_order_updates(self, obj: dict[str, Any]) -> list[Any]:
        data = obj.get("data")
        if not isinstance(data, dict):
            if getattr(self, "_Runner__first_request", False):
                return await super().parse_order_updates(obj)
            if obj.get("tag"):
                self._Runner__last_order_event_tag = obj.get("tag")
            return []
        return await super().parse_order_updates(obj)

    @staticmethod
    def _msk_cutoff() -> datetime:
        # FunPay chat message timestamps are Moscow time (UTC+3), not server local time.
        return datetime.now(timezone(timedelta(hours=3))).replace(tzinfo=None) - timedelta(minutes=3)

    async def generate_new_message_events(self, chats_data: dict[int, str]) -> dict[int, Any]:
        if self.last_check_messages != datetime.min:
            self.last_check_messages = min(self.last_check_messages, self._msk_cutoff())
        res = await super().generate_new_message_events(chats_data)
        self.last_check_messages = self._msk_cutoff()
        return res


class FunPayBridge:
    def __init__(
        self,
        golden_key: str,
        poll_delay: float = 5.0,
        *,
        marketplace_id: str = "funpay",
        ref_prefix: str = "FP",
        eco_poll_delay: float = 25.0,
    ):
        self.golden_key = (golden_key or "").strip()
        self.poll_delay = max(2.0, float(poll_delay))
        self.eco_poll_delay = max(self.poll_delay, float(eco_poll_delay))
        self.marketplace_id = (marketplace_id or "funpay").strip() or "funpay"
        self.ref_prefix = (ref_prefix or "FP").strip() or "FP"
        self._account: Account | None = None
        self._connected: bool = False
        self._connected_event: asyncio.Event = asyncio.Event()
        self._reload_event: asyncio.Event = asyncio.Event()
        self._sleeping: bool = False
        self._eco_sleeping: bool = False
        self._wake_event: asyncio.Event = asyncio.Event()
        self._wake_event.set()
        self.username: str | None = None
        self.account_id: int | None = None
        self.last_error: str | None = None
        self.rank_history = None
        self._raise_lock = asyncio.Lock()
        self._raise_next_at: dict[int, float] = {}
        self._bot_sent_at: dict[tuple[str, str], float] = {}

    @property
    def is_sleeping(self) -> bool:
        return self._sleeping

    @property
    def is_eco_sleeping(self) -> bool:
        return self._eco_sleeping

    @property
    def sleep_level(self) -> str:
        if self._sleeping:
            return "full"
        if self._eco_sleeping:
            return "eco"
        return "off"

    @property
    def effective_poll_delay(self) -> float:
        if self._eco_sleeping:
            return self.eco_poll_delay
        return self.poll_delay

    def set_sleep_mode(self, enabled: bool) -> bool:
        """Pause or resume FunPay polling/auto-raise without closing Telegram."""
        want = bool(enabled)
        if want == self._sleeping and not self._eco_sleeping:
            return False
        self._sleeping = want
        if want:
            self._eco_sleeping = False
            self._wake_event.clear()
            self._reload_event.set()
        else:
            self._eco_sleeping = False
            self._wake_event.set()
        return True

    def set_sleep_level(self, level: str) -> str:
        """Set sleep level ('off' | 'eco' | 'full') without dropping session for eco."""
        raw = str(level or "").strip().lower()
        if raw in ("1", "true", "on", "yes", "full"):
            self.set_sleep_mode(True)
            return "full"
        if raw in ("eco", "soft", "gentle", "light", "щадящий"):
            self._eco_sleeping = True
            if self._sleeping:
                self._sleeping = False
                self._wake_event.set()
            return "eco"
        self._eco_sleeping = False
        if self._sleeping:
            self.set_sleep_mode(False)
        return "off"

    async def update_golden_key(self, new_key: str) -> dict[str, Any]:
        """Validate a new FunPay golden_key live and trigger listener reconnect."""
        clean_key = (new_key or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", clean_key):
            return {"ok": False, "error": "Неверный формат golden_key"}

        test_acc = CookieAwareAccount(golden_key=clean_key)
        try:
            await test_acc.get()
            username = test_acc.username
            account_id = test_acc.id
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            try:
                await test_acc.close()
            except Exception as callback_error:
                logger.debug("Closing FunPay connection failed (%s)", type(callback_error).__name__)

        self.golden_key = clean_key
        self._reload_event.set()
        return {"ok": True, "username": username, "account_id": account_id}

    @property
    def is_configured(self) -> bool:
        return bool(self.golden_key)

    @property
    def is_connected(self) -> bool:
        return self._connected and self._account is not None and self._account.is_initiated

    async def wait_until_connected(self, timeout: float = 15.0) -> bool:
        if self._connected:
            return True
        if not self.is_configured or timeout <= 0:
            return False
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=timeout)
            return self._connected
        except asyncio.TimeoutError:
            return False

    async def _resolve_chat_id(
        self,
        acc: Account,
        buyer_username: str | None,
        order_html: str | None,
    ) -> str | None:
        if buyer_username:
            chat = acc.get_chat_by_name(buyer_username, make_request=False)
            if chat is not None:
                return str(chat.id)
            try:
                chats = await acc.request_chats()
                acc.add_chats(chats)
                chat = acc.get_chat_by_name(buyer_username, make_request=False)
                if chat is not None:
                    return str(chat.id)
            except Exception as exc:
                logger.warning("Не удалось обновить список чатов FunPay: %s", exc)

        if order_html:
            match = _CHAT_NODE_RE.search(order_html)
            if match:
                return match.group(1)
        return None

    async def send_chat_message(self, chat_id: int | str, text: str) -> bool:
        if not self.is_connected or self._account is None:
            logger.warning("Попытка отправить сообщение в FunPay без активной сессии.")
            return False
        if not chat_id or not text:
            return False
        raw = str(chat_id).strip()
        target: int | str = int(raw) if raw.isdigit() else raw
        now = time.monotonic()
        key = (raw, text.strip())
        prev_ts = self._bot_sent_at.get(key)
        self._bot_sent_at = {
            k: v for k, v in self._bot_sent_at.items() if now - v < 60.0
        }
        self._bot_sent_at[key] = now
        try:
            await self._account.send_message(target, text)
            return True
        except Exception as exc:
            if prev_ts is not None:
                self._bot_sent_at[key] = prev_ts
            else:
                self._bot_sent_at.pop(key, None)
            logger.error("Ошибка отправки сообщения в чат FunPay %s: %s", raw, exc)
            self.last_error = str(exc)
            return False

    async def get_chat_history(self, chat_id: int | str, limit: int = 8) -> list[dict[str, str]]:
        """Fetch recent non-system chat messages for AI dialogue context."""
        if not self.is_connected or self._account is None:
            return []
        raw = str(chat_id or "").strip()
        if not raw:
            return []
        target: int | str = int(raw) if raw.isdigit() else raw
        try:
            msgs = await self._account.get_chat_history(target)
        except Exception as exc:
            logger.debug("Не удалось загрузить историю чата FunPay %s: %s", raw, exc)
            return []
        all_msgs = list(msgs or [])
        my_username = self.username or getattr(self._account, "username", None)
        my_id = self.account_id or getattr(self._account, "id", None)
        own_purchase_entry: dict[str, str] | None = None
        has_order_entry: dict[str, str] | None = None
        for m in all_msgs:
            if getattr(m, "author_id", None) != 0:
                continue
            txt = str(getattr(m, "text", "") or "").strip()
            if not txt:
                continue
            if own_purchase_entry is None and is_own_purchase_system_message(txt, my_username):
                own_purchase_entry = {
                    "role": "system_purchase",
                    "author": "FunPay",
                    "text": txt,
                }
            elif has_order_entry is None and re.search(
                r"(?:оплатил\s+заказ|has\s+paid\s+for\s+order|paid\s+order)",
                txt,
                re.IGNORECASE,
            ):
                has_order_entry = {
                    "role": "system_order",
                    "author": "FunPay",
                    "text": txt,
                }

        result: list[dict[str, str]] = []
        for m in all_msgs[-max(1, limit) * 2:]:
            author_id = getattr(m, "author_id", None)
            txt = str(getattr(m, "text", "") or "").strip()
            if not txt:
                continue
            if author_id == 0:
                continue
            role = "seller" if (my_id and author_id == my_id) else "buyer"
            result.append(
                {
                    "role": role,
                    "author": str(getattr(m, "author", "") or ""),
                    "text": txt,
                }
            )
        trimmed = result[-max(1, limit):]
        if own_purchase_entry is not None:
            return [own_purchase_entry, *trimmed]
        if has_order_entry is not None:
            return [has_order_entry, *trimmed]
        return trimmed

    def _was_sent_by_bot(self, chat_id: str, text: str) -> bool:
        now = time.monotonic()
        key = (str(chat_id).strip(), str(text or "").strip())
        ts = self._bot_sent_at.get(key)
        if ts is None:
            return False
        if now - ts > 60.0:
            self._bot_sent_at.pop(key, None)
            return False
        self._bot_sent_at.pop(key, None)
        return True

    async def run(
        self,
        on_new_order: Callable[[dict[str, Any]], Awaitable[None]],
        on_buyer_message: Callable[[dict[str, Any]], Awaitable[None]],
        on_status_change: Callable[[str], Awaitable[None]] | None = None,
        on_order_status_changed: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_seller_message: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_purchase_chat: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        if not self.is_configured:
            logger.info("FUNPAY_GOLDEN_KEY не задан — прослушка FunPay отключена.")
            return

        backoff = 5.0
        while True:
            if self._sleeping:
                self._connected = False
                self._connected_event.clear()
                logger.info(
                    "FunPay [%s] в спящем режиме — опрос и автоподнятие остановлены.",
                    self.marketplace_id,
                )
                if on_status_change:
                    try:
                        await on_status_change("sleeping")
                    except Exception as callback_error:
                        logger.debug("FunPay callback failed (%s)", type(callback_error).__name__)
                await self._wake_event.wait()
                self._reload_event.clear()
                backoff = 5.0
                logger.info(
                    "FunPay [%s] проснулся — возобновляю подключение.",
                    self.marketplace_id,
                )
                continue

            acc: CookieAwareAccount | None = None
            try:
                self._reload_event.clear()
                acc = CookieAwareAccount(golden_key=self.golden_key)
                await acc.get()
                if self._reload_event.is_set():
                    self._reload_event.clear()
                    await acc.close()
                    acc = None
                    backoff = 5.0
                    logger.info("FunPay [%s] применяет новый golden_key...", self.marketplace_id)
                    continue
                self._account = acc
                self._connected = True
                self._connected_event.set()
                self.username = acc.username
                self.account_id = acc.id
                self.last_error = None
                backoff = 5.0
                logger.info("FunPay [%s] подключён: %s (id=%s)", self.marketplace_id, acc.username, acc.id)
                if on_status_change:
                    await on_status_change(f"connected:{acc.username}")

                runner = SafeRunner(acc)
                runner._delay_fn = lambda: self.effective_poll_delay

                async def _consume_events(runner: SafeRunner, acc: CookieAwareAccount) -> None:
                    async for event in runner.listen(
                        requests_delay=self.poll_delay,
                        ignore_exceptions=False,
                    ):
                        if event.type == EventTypes.NEW_ORDER:
                            if event.order.status != OrderStatuses.PAID:
                                continue
                            clean_id = str(event.order.id).lstrip("#")
                            try:
                                order_info = await acc.get_order(clean_id)
                            except Exception as exc:
                                logger.error("Не удалось загрузить заказ #%s: %s", clean_id, exc)
                                continue

                            if order_info.seller_id and acc.id and order_info.seller_id != acc.id:
                                if on_purchase_chat is not None:
                                    purchase_chat_id = await self._resolve_chat_id(
                                        acc,
                                        getattr(order_info, "seller_username", None),
                                        getattr(order_info, "html", None),
                                    )
                                    if purchase_chat_id:
                                        await on_purchase_chat(
                                            {
                                                "marketplace": self.marketplace_id,
                                                "chat_id": str(purchase_chat_id),
                                                "order_id": clean_id,
                                                "seller_username": getattr(order_info, "seller_username", None),
                                            }
                                        )
                                continue

                            buyer_username = order_info.buyer_username or event.order.buyer_username
                            order_html = getattr(order_info, "html", None)
                            chat_id = await self._resolve_chat_id(acc, buyer_username, order_html)
                            buyer_params = extract_order_buyer_params(order_html)
                            initial_buyer_text = "\n".join(
                                f"{k}: {v}" for k, v in buyer_params.items()
                            )
                            lot_desc = (
                                order_info.short_description
                                or order_info.title
                                or event.order.description
                                or f"Заказ #{clean_id}"
                            )
                            sale_sum = (
                                float(order_info.sum)
                                if order_info.sum is not None
                                else float(event.order.price or 0.0)
                            )
                            qty = int(event.order.amount or 1)
                            payload = {
                                "external_ref": f"{self.ref_prefix}-{clean_id}",
                                "marketplace": self.marketplace_id,
                                "chat_id": chat_id,
                                "buyer_username": buyer_username,
                                "lot_description": lot_desc,
                                "sale_price_rub": sale_sum,
                                "quantity": max(1, qty),
                                "buyer_params": buyer_params,
                                "initial_buyer_text": initial_buyer_text,
                            }
                            await on_new_order(payload)

                        elif event.type == EventTypes.ORDER_STATUS_CHANGED:
                            if (
                                on_order_status_changed is not None
                                and event.order.status == OrderStatuses.REFUNDED
                            ):
                                clean_id = str(event.order.id).lstrip("#")
                                await on_order_status_changed(
                                    {
                                        "external_ref": f"{self.ref_prefix}-{clean_id}",
                                        "marketplace": self.marketplace_id,
                                        "status": "refunded",
                                        "buyer_username": event.order.buyer_username,
                                    }
                                )

                        elif event.type == EventTypes.NEW_MESSAGE:
                            msg = event.message
                            if not msg.text or msg.by_bot:
                                continue
                            msg_id = str(getattr(msg, "id", "") or "").strip()
                            if msg_id:
                                seen = getattr(self, "_seen_msg_ids", None)
                                if seen is None:
                                    seen = {}
                                    self._seen_msg_ids = seen
                                now_m = time.monotonic()
                                if msg_id in seen and (now_m - seen[msg_id]) < 600.0:
                                    continue
                                seen[msg_id] = now_m
                                while len(seen) > 1000:
                                    seen.pop(next(iter(seen)))
                            if msg.author_id == 0:
                                if (
                                    on_purchase_chat is not None
                                    and msg.chat_id
                                    and is_own_purchase_system_message(msg.text, getattr(acc, "username", None))
                                ):
                                    await on_purchase_chat(
                                        {
                                            "marketplace": self.marketplace_id,
                                            "chat_id": str(msg.chat_id),
                                            "text": msg.text,
                                        }
                                    )
                                continue
                            if acc.id and msg.author_id == acc.id:
                                if (
                                    on_seller_message is not None
                                    and not self._was_sent_by_bot(str(msg.chat_id), msg.text)
                                ):
                                    await on_seller_message(
                                        {
                                            "marketplace": self.marketplace_id,
                                            "chat_id": str(msg.chat_id),
                                            "text": msg.text,
                                        }
                                    )
                                continue
                            badge_raw = str(getattr(msg, "badge", "") or "").strip().lower()
                            is_auto_badge = any(tok in badge_raw for tok in ("автоответ", "auto", "бот"))
                            payload = {
                                "marketplace": self.marketplace_id,
                                "chat_id": str(msg.chat_id),
                                "chat_name": msg.chat_name,
                                "author": msg.author,
                                "author_id": msg.author_id,
                                "text": msg.text,
                                "is_auto_reply": is_auto_badge,
                            }
                            await on_buyer_message(payload)

                listen_task = asyncio.create_task(_consume_events(runner, acc))
                reload_task = asyncio.create_task(self._reload_event.wait())
                try:
                    done, _ = await asyncio.wait(
                        {listen_task, reload_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if reload_task in done:
                        listen_task.cancel()
                        try:
                            await listen_task
                        except asyncio.CancelledError:
                            pass
                        self._reload_event.clear()
                        self._connected = False
                        self._connected_event.clear()
                        self._account = None
                        await acc.close()
                        acc = None
                        backoff = 5.0
                        if not self._sleeping:
                            logger.info("FunPay [%s] применяет новый golden_key...", self.marketplace_id)
                        continue
                    reload_task.cancel()
                    try:
                        await reload_task
                    except asyncio.CancelledError:
                        pass
                    await listen_task
                    raise RuntimeError("Поток событий FunPay завершился")
                except BaseException:
                    for t in (listen_task, reload_task):
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(listen_task, reload_task, return_exceptions=True)
                    raise

            except asyncio.CancelledError:
                self._connected = False
                self._connected_event.clear()
                self._account = None
                if acc is not None:
                    await acc.close()
                raise
            except Exception as exc:
                self._connected = False
                self._connected_event.clear()
                self._account = None
                if acc is not None:
                    try:
                        await acc.close()
                    except Exception as callback_error:
                        logger.debug("Closing FunPay connection failed (%s)", type(callback_error).__name__)
                if self._sleeping:
                    self._reload_event.clear()
                    continue
                self.last_error = str(exc)
                logger.warning(
                    "Сессия FunPay прервана (%s). Повтор через %.0f сек.",
                    exc,
                    backoff,
                )
                if on_status_change:
                    try:
                        await on_status_change(f"error:{exc}")
                    except Exception as callback_error:
                        logger.debug("FunPay callback failed (%s)", type(callback_error).__name__)
                try:
                    await asyncio.wait_for(self._reload_event.wait(), timeout=backoff)
                    self._reload_event.clear()
                    backoff = 5.0
                except asyncio.TimeoutError:
                    backoff = min(backoff * 2.0, 60.0)

    async def raise_all_lots(
        self,
        *,
        force: bool = False,
        default_interval_s: float = 14400.0,
        sleep_between_s: float = 4.0,
    ) -> list[dict[str, Any]]:
        if not self.is_connected or self._account is None or self.account_id is None:
            return []

        async with self._raise_lock:
            return await self._raise_batch(force, default_interval_s, sleep_between_s)

    async def _raise_batch(self, force, default_interval_s, sleep_between_s):
        user = await self._account.get_user(self.account_id)
        lots = list(user.get_lots())
        history = self.rank_history
        by_category = funpay_ranks.index_lots(lots) if history else {}
        categories: dict[int, tuple[str, list[int]]] = {}
        for lot in lots:
            subcat = getattr(lot, "subcategory", None)
            cat = getattr(subcat, "category", None) if subcat is not None else None
            if cat is None or subcat is None:
                continue
            cat_id = int(cat.id)
            sub_id = int(subcat.id)
            if cat_id not in categories:
                categories[cat_id] = (str(getattr(cat, "name", None) or cat_id), [])
            if sub_id not in categories[cat_id][1]:
                categories[cat_id][1].append(sub_id)

        results: list[dict[str, Any]] = []
        now = time.monotonic()
        items = list(categories.items())
        for idx, (cat_id, (cat_name, sub_ids)) in enumerate(items):
            if history and (self.is_sleeping or self.account_id != history.owner or not self.is_connected):
                break
            now = time.monotonic()
            next_at = self._raise_next_at.get(cat_id, 0.0)
            nodes = by_category.get(cat_id)
            slot = history.due(cat_id, time.time()) if history else None
            before = {}
            if history and nodes and (slot or force or now >= next_at):
                before = await history.snapshot(self._account, nodes)
                if slot:
                    try:
                        history.sample(cat_id, slot, before)
                    except OSError:
                        logger.warning("Cannot save FunPay rank snapshot")
            if not force and now < next_at:
                results.append(
                    {
                        "category_id": cat_id,
                        "category_name": cat_name,
                        "status": "skipped",
                        "wait_s": max(1, int(next_at - now)),
                    }
                )
                continue
            if history and (self.is_sleeping or self.account_id != history.owner or not self.is_connected):
                break
            server_wait = None
            is_rate_limit = False
            try:
                await self._account.raise_lots(cat_id, subcategories=sub_ids)
                self._raise_next_at[cat_id] = time.monotonic() + max(60.0, float(default_interval_s))
                results.append(
                    {
                        "category_id": cat_id,
                        "category_name": cat_name,
                        "status": "raised",
                    }
                )
            except exceptions.RaiseError as exc:
                server_wait = getattr(exc, "wait_time", None)
                wait_s = max(60, int(server_wait or 1800))
                self._raise_next_at[cat_id] = time.monotonic() + wait_s + 30.0
                results.append(
                    {
                        "category_id": cat_id,
                        "category_name": cat_name,
                        "status": "cooldown",
                        "wait_s": wait_s,
                    }
                )
            except Exception as exc:
                err_str = str(exc)
                is_rate_limit = "429" in err_str
                self._raise_next_at[cat_id] = time.monotonic() + (1800.0 if is_rate_limit else 600.0)
                results.append(
                    {
                        "category_id": cat_id,
                        "category_name": cat_name,
                        "status": "error",
                        "error": err_str,
                    }
                )
            if history:
                try:
                    history.record(results[-1], before, self._raise_next_at[cat_id], server_wait)
                    if results[-1]["status"] == "raised":
                        after = await history.snapshot(self._account, nodes)
                        history.sample(cat_id, "after", after)
                except Exception as exc:
                    logger.warning("FunPay rank history unavailable (%s)", type(exc).__name__)
            if is_rate_limit:
                break
            if sleep_between_s > 0 and idx + 1 < len(items):
                await asyncio.sleep(sleep_between_s)
        return results

    async def deactivate_lot_by_alias(
        self,
        alias: str,
        catalog: list[dict[str, Any]],
        *,
        is_afk: bool = True,
    ) -> dict[str, Any]:
        """Deactivate a live FunPay offer matching the given product alias."""
        if not self.is_connected or self._account is None or self.account_id is None:
            return {"ok": False, "error": "FunPay не подключён"}
        target_alias = (alias or "").strip()
        if not target_alias:
            return {"ok": False, "error": "Пустой alias"}

        user = await self._account.get_user(self.account_id)
        lots = user.get_lots()
        offer_id: int | None = None
        for lot in lots:
            desc = getattr(lot, "description", "") or ""
            matched = (
                match_afk_product_by_lot(desc, catalog, include_disabled=True)
                if is_afk
                else match_product_by_lot(desc, catalog)
            )
            if matched and str(matched.get("alias") or "") == target_alias:
                offer_id = int(lot.id)
                break

        if offer_id is None:
            return {"ok": False, "not_found": True, "error": "Активный лот на FunPay не найден"}

        get_headers = {"accept": "*/*", "x-requested-with": "XMLHttpRequest"}
        post_headers = {
            "accept": "*/*",
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
            "x-requested-with": "XMLHttpRequest",
        }
        edit_resp = await self._account.method(
            "get",
            f"lots/offerEdit?offer={offer_id}",
            dict(get_headers),
            {},
            raise_not_200=False,
        )
        if edit_resp.status_code != 200:
            return {"ok": False, "offer_id": offer_id, "error": f"HTTP {edit_resp.status_code}"}
        fields = extract_funpay_form_fields(edit_resp.text)
        if fields is None:
            return {"ok": False, "offer_id": offer_id, "error": "Не найдена форма редактирования лота"}

        fields["location"] = "trade"
        fields["active"] = ""
        save_resp = await self._account.method(
            "post",
            "lots/offerSave",
            dict(post_headers),
            fields,
            raise_not_200=False,
        )
        failure = funpay_save_error(save_resp)
        if failure:
            return {"ok": False, "offer_id": offer_id, **failure}
        return {"ok": True, "offer_id": offer_id}

    async def publish_lot_by_alias(
        self,
        alias: str,
        catalog: list[dict[str, Any]],
        *,
        is_afk: bool = True,
        amount: int | None = None,
        secrets_lines: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create or activate a live FunPay offer matching the given product alias."""
        if not self.is_connected or self._account is None or self.account_id is None:
            return {"ok": False, "error": "FunPay не подключён"}
        target_alias = (alias or "").strip()
        prod = next((p for p in catalog if str(p.get("alias") or "") == target_alias), None)
        if prod is None:
            return {"ok": False, "error": f"Товар '{target_alias}' не найден в каталоге"}
        lot_cfg = prod.get("funpay_lot")
        if not isinstance(lot_cfg, dict):
            return {"ok": False, "error": "Нет секции funpay_lot"}
        node_id = int(lot_cfg.get("node_id") or 0)
        if node_id <= 0:
            return {"ok": False, "error": "Не задан funpay_lot.node_id"}

        user = await self._account.get_user(self.account_id)
        lots = user.get_lots()
        offer_id: int | None = None
        for lot in lots:
            desc = getattr(lot, "description", "") or ""
            matched = (
                match_afk_product_by_lot(desc, catalog, include_disabled=True)
                if is_afk
                else match_product_by_lot(desc, catalog)
            )
            if matched and str(matched.get("alias") or "") == target_alias:
                offer_id = int(lot.id)
                break

        get_headers = {"accept": "*/*", "x-requested-with": "XMLHttpRequest"}
        post_headers = {
            "accept": "*/*",
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
            "x-requested-with": "XMLHttpRequest",
        }
        edit_url = f"lots/offerEdit?offer={offer_id}" if offer_id else f"lots/offerEdit?node={node_id}"
        edit_resp = await self._account.method(
            "get",
            edit_url,
            dict(get_headers),
            {},
            raise_not_200=False,
        )
        if "/account/blocked" in edit_resp.text:
            return {"ok": False, "error": "Аккаунт FunPay заблокирован"}
        if edit_resp.status_code != 200:
            return {"ok": False, "offer_id": offer_id, "error": f"HTTP {edit_resp.status_code}"}
        fields = extract_funpay_form_fields(edit_resp.text)
        if fields is None:
            return {"ok": False, "offer_id": offer_id, "error": "Не найдена форма редактирования лота"}

        fields["location"] = "trade"
        if not offer_id or not str(fields.get("price") or "").strip():
            fields["price"] = str(prod["target_funpay_net_rub"])
        fields["fields[summary][ru]"] = str(lot_cfg["summary_ru"])[:95]
        fields["fields[summary][en]"] = str(lot_cfg["summary_en"])[:95]
        fields["fields[desc][ru]"] = str(lot_cfg["desc_ru"])
        fields["fields[desc][en]"] = str(lot_cfg["desc_en"])
        fields["fields[payment_msg][ru]"] = str(lot_cfg.get("payment_msg_ru") or "")
        fields["fields[payment_msg][en]"] = str(lot_cfg.get("payment_msg_en") or "")
        fields["deactivate_after_sale"] = ""
        fields["active"] = "on"
        use_native_auto = bool(lot_cfg.get("auto_delivery"))
        secrets_count: int | None = None
        if use_native_auto:
            existing_lines = [
                ln.strip()
                for ln in str(fields.get("secrets") or "").splitlines()
                if ln.strip()
            ]
            incoming_lines = [
                _compact_funpay_secret_line(ln)
                for ln in (secrets_lines or [])
                if str(ln).strip()
            ]
            incoming_lines = [ln for ln in incoming_lines if ln]
            if not incoming_lines and str(lot_cfg.get("secrets") or "").strip():
                incoming_lines = [
                    ln.strip()
                    for ln in str(lot_cfg["secrets"]).splitlines()
                    if ln.strip()
                ]
            merged_lines = list(dict.fromkeys([*existing_lines, *incoming_lines]))
            if not merged_lines:
                return {"ok": False, "offer_id": offer_id, "error": "Нет строк для автовыдачи FunPay (secrets пуст)"}
            fields["auto_delivery"] = "on"
            fields["secrets"] = "\n".join(merged_lines)
            fields["amount"] = str(len(merged_lines))
            secrets_count = len(merged_lines)
        else:
            fields["auto_delivery"] = ""
            if amount is not None:
                fields["amount"] = str(max(1, int(amount)))
            elif "amount" in lot_cfg:
                fields["amount"] = str(lot_cfg["amount"])
        for k, v in (lot_cfg.get("extra_fields") or {}).items():
            fields[str(k)] = str(v)

        save_resp = await self._account.method(
            "post",
            "lots/offerSave",
            dict(post_headers),
            fields,
            raise_not_200=False,
        )
        failure = funpay_save_error(save_resp)
        if failure:
            return {"ok": False, "offer_id": offer_id, **failure}
        out_res: dict[str, Any] = {
            "ok": True,
            "action": "updated" if offer_id else "created",
            "offer_id": offer_id,
            "node_id": node_id,
        }
        if secrets_count is not None:
            out_res["secrets_count"] = secrets_count
        return out_res

    async def refund_order(self, order_id: str) -> dict[str, Any]:
        """Issue a full FunPay refund for an order ID."""
        if not self.is_connected or self._account is None:
            return {"ok": False, "error": "FunPay не подключён"}
        clean_id = re.sub(r"^(?:FP\d*-|#)", "", str(order_id or "").strip())
        if not clean_id:
            return {"ok": False, "error": "Пустой ID заказа"}
        try:
            await self._account.refund(clean_id)
            return {"ok": True, "order_id": clean_id}
        except Exception as exc:
            return {"ok": False, "order_id": clean_id, "error": str(exc)}

    async def deactivate_lots_by_aliases(
        self,
        aliases: list[str],
        catalog: list[dict[str, Any]],
        *,
        is_afk: bool = False,
        delay_s: float = 1.0,
    ) -> list[dict[str, Any]]:
        """Deactivate multiple FunPay lots matching product aliases."""
        seen: set[str] = set()
        ordered: list[str] = []
        for raw in aliases:
            a = str(raw or "").strip()
            if a and a not in seen:
                seen.add(a)
                ordered.append(a)
        results: list[dict[str, Any]] = []
        for idx, alias in enumerate(ordered):
            res = await self.deactivate_lot_by_alias(alias, catalog, is_afk=is_afk)
            results.append({"alias": alias, **res})
            if delay_s > 0 and idx + 1 < len(ordered):
                await asyncio.sleep(delay_s)
        return results

    async def close(self) -> None:
        self._connected = False
        self._connected_event.clear()
        acc = self._account
        self._account = None
        if acc is not None and hasattr(acc, "close"):
            await acc.close()


async def run_funpay_auto_raise_loop(
    bridge: FunPayBridge,
    *,
    interval_min: int = 240,
    check_period_s: float = 300.0,
    connect_timeout_s: float = 15.0,
    on_error: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    if not bridge.is_configured:
        return
    if bridge.is_sleeping:
        await bridge._wake_event.wait()
    await bridge.wait_until_connected(timeout=connect_timeout_s)
    await asyncio.sleep(30.0)
    default_interval_s = max(15, int(interval_min)) * 60.0
    while True:
        if bridge.is_sleeping:
            await bridge._wake_event.wait()
            await asyncio.sleep(5.0)
            continue
        try:
            if bridge.is_connected:
                if isinstance(bridge, FunPayBridge) and bridge.account_id and (
                    bridge.rank_history is None or bridge.rank_history.owner != bridge.account_id
                ):
                    try:
                        if bridge.rank_history is not None:
                            bridge._raise_next_at.clear()
                            bridge.rank_history = None
                        tracker = funpay_ranks.RankHistory(bridge.account_id)
                        tracker.restore(bridge._raise_next_at)
                        bridge.rank_history = tracker
                    except Exception as exc:
                        logger.warning("Cannot restore FunPay rank history (%s)", type(exc).__name__)
                results = await bridge.raise_all_lots(
                    force=False,
                    default_interval_s=default_interval_s,
                )
                err_items = [r for r in results if r["status"] == "error"]
                for r in results:
                    if r["status"] in ("raised", "error"):
                        logger.info(
                            "FunPay auto-raise [%s]: %s%s",
                            r["category_name"],
                            r["status"],
                            f" ({r.get('error')})" if r.get("error") else "",
                        )
                if err_items and on_error is not None:
                    detail_lines = [
                        f"{r.get('category_name')}: {r.get('error') or 'ошибка'}"
                        for r in err_items[:5]
                    ]
                    try:
                        await on_error("; ".join(detail_lines))
                    except Exception as callback_error:
                        logger.debug("FunPay callback failed (%s)", type(callback_error).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Ошибка фонового автоподнятия FunPay: %s", exc)
            if on_error is not None:
                try:
                    await on_error(f"{type(exc).__name__}: {exc}")
                except Exception as callback_error:
                    logger.debug("FunPay callback failed (%s)", type(callback_error).__name__)
        await asyncio.sleep(max(10.0, float(check_period_s)))
