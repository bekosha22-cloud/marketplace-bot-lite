"""Asynchronous Playerok listener, chat sender, and deal confirmer built on PlayerokAPI."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from PlayerokAPI import Account, EventType, ItemDealDirection, ItemDealStatus
from PlayerokAPI.common.endpoints import DEFAULT_USER_AGENT

logger = logging.getLogger(__name__)


_PLK_DEAL_MARKER_RE = re.compile(r"^\{\{[A-Z0-9_]+\}\}$")
_PLK_SUPPORT_RE = re.compile(
    r"(?:вы\s+опубликовали\s+объявление|ваш\s+товар\s+(?:заблокирован|отклонен)|василий\s+ю\.)",
    re.IGNORECASE,
)


def _is_plk_in_deal(deal: Any) -> bool:
    if deal is None:
        return False
    direction = getattr(deal, "direction", None)
    dir_val = getattr(direction, "value", direction)
    return str(dir_val or "").upper() == ItemDealDirection.IN.value


def _plk_deal_role(message: Any, text: str) -> str | None:
    deal = getattr(message, "deal", None)
    if _is_plk_in_deal(deal):
        return "system_purchase"
    if deal is not None or re.fullmatch(
        r"\{\{(?:DEAL_[A-Z0-9_]+|ITEM_(?:PAID|SENT|CONFIRMED|COMPLETED|ROLLED_BACK|REFUNDED))\}\}", text
    ):
        return "system_order"
    return None


class PlayerokBridge:
    """Async bridge to Playerok mirroring FunPayBridge's lifecycle and callbacks."""

    def __init__(
        self,
        token: str,
        *,
        user_agent: str = "",
        poll_delay: float = 5.0,
        proxy: str = "",
        enabled: bool = True,
        account_factory: Callable[..., Any] | None = None,
        listener_factory: Callable[..., Any] | None = None,
    ):
        self.token = (token or "").strip()
        self.user_agent = (user_agent or "").strip() or DEFAULT_USER_AGENT
        self.poll_delay = max(2.0, float(poll_delay))
        self.proxy = (proxy or "").strip()
        self.enabled = bool(enabled)
        self._account_factory = account_factory
        self._listener_factory = listener_factory

        self._account: Any | None = None
        self._listener: Any | None = None
        self._stream_task: asyncio.Task[None] | None = None
        self._connected: bool = False
        self._stopped: bool = False
        self._connected_event: asyncio.Event | None = None
        self._reload_event: asyncio.Event | None = None
        self.username: str | None = None
        self.account_id: str | None = None
        self.last_error: str | None = None
        self._bot_sent_at: dict[tuple[str, str], float] = {}
        self._deal_chat_cache: dict[str, str] = {}
        self._user_chat_cache: dict[str, str] = {}
        self._seen_msg_ids: dict[str, float] = {}

    @property
    def is_configured(self) -> bool:
        return self.enabled and bool(self.token)

    @property
    def is_connected(self) -> bool:
        return self._connected and self._account is not None

    def _get_connected_event(self) -> asyncio.Event:
        if self._connected_event is None:
            self._connected_event = asyncio.Event()
            if self._connected:
                self._connected_event.set()
        return self._connected_event

    def _get_reload_event(self) -> asyncio.Event:
        if self._reload_event is None:
            self._reload_event = asyncio.Event()
        return self._reload_event

    async def wait_until_connected(self, timeout: float = 15.0) -> bool:
        if not self.is_configured:
            return False
        if self.is_connected:
            return True
        event = self._get_connected_event()
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
            return self.is_connected
        except asyncio.TimeoutError:
            return self.is_connected

    def _create_account(self, token: str | None = None) -> Any:
        tok = self.token if token is None else token
        if self._account_factory is not None:
            return self._account_factory(
                token=tok,
                user_agent=self.user_agent,
                proxy=self.proxy or None,
            )
        return Account(
            token=tok,
            user_agent=self.user_agent,
            proxy=self.proxy or None,
        )

    async def update_token(self, new_token: str) -> dict[str, Any]:
        """Validate a new Playerok token live and trigger immediate reconnect."""
        clean_token = (new_token or "").strip()
        if len(clean_token) < 20 or any(ch.isspace() for ch in clean_token):
            return {"ok": False, "error": "Неверный формат токена Playerok"}

        test_acc = self._create_account(token=clean_token)
        try:
            me = await test_acc.get_me()
            username = getattr(me, "username", None)
            account_id = getattr(me, "id", None)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            if hasattr(test_acc, "aclose"):
                with contextlib.suppress(Exception):
                    await test_acc.aclose()

        self.token = clean_token
        self._get_reload_event().set()
        listener = self._listener
        if listener is not None and hasattr(listener, "stop"):
            with contextlib.suppress(Exception):
                await listener.stop()
        stream_task = self._stream_task
        if stream_task is not None and not stream_task.done():
            stream_task.cancel()
        return {"ok": True, "username": username, "account_id": account_id}

    def _create_listener(self, acc: Any) -> Any:
        if self._listener_factory is not None:
            return self._listener_factory(acc)
        return acc.listener(
            events=(EventType.NEW_DEAL, EventType.DEAL_UPDATED, EventType.NEW_MESSAGE)
        )

    @staticmethod
    def _split_message(text: str, max_len: int = 950) -> list[str]:
        """Split long Playerok messages to stay under the 1000-char GraphQL limit."""
        if len(text) <= max_len:
            return [text]
        chunks: list[str] = []
        current = ""
        for line in text.splitlines(keepends=True):
            if len(line) > max_len:
                if current.strip():
                    chunks.append(current.rstrip())
                    current = ""
                for i in range(0, len(line), max_len):
                    part = line[i : i + max_len].strip()
                    if part:
                        chunks.append(part)
                continue
            if current and len(current) + len(line) > max_len:
                chunks.append(current.rstrip())
                current = line
            else:
                current += line
        if current.strip():
            chunks.append(current.rstrip())
        return chunks or [text[:max_len]]

    async def send_chat_message(self, chat_id: int | str, text: str) -> bool:
        if not self.is_connected or self._account is None:
            logger.warning("Попытка отправить сообщение в Playerok без активной сессии.")
            return False
        raw = str(chat_id or "").strip()
        if not raw or not text:
            return False
        chunks = self._split_message(text, max_len=950)
        for chunk in chunks:
            now = time.monotonic()
            key = (raw, chunk.strip())
            prev_ts = self._bot_sent_at.get(key)
            self._bot_sent_at = {
                k: v for k, v in self._bot_sent_at.items() if now - v < 60.0
            }
            self._bot_sent_at[key] = now
            try:
                await self._account.send_message(raw, chunk)
            except Exception as exc:
                if prev_ts is not None:
                    self._bot_sent_at[key] = prev_ts
                else:
                    self._bot_sent_at.pop(key, None)
                logger.error("Ошибка отправки сообщения в чат Playerok %s: %s", raw, exc)
                self.last_error = str(exc)
                return False
        return True

    async def get_chat_history(self, chat_id: int | str, limit: int = 8) -> list[dict[str, str]]:
        """Return recent dialogue and deal evidence, including from older pages."""
        raw = str(chat_id or "").strip()
        if not self.is_connected or not raw:
            raise RuntimeError("Playerok chat history unavailable")
        messages = self._account.chats.messages
        limit = max(1, limit)
        page = await messages(raw, limit=30)
        cursors: set[str] = set()
        dialogue: list[dict[str, str]] = []
        while True:
            marker = None
            for message in page.items:
                text = str(getattr(message, "text", "") or "").strip()
                role = _plk_deal_role(message, text)
                if role:
                    if marker is None or role == "system_purchase":
                        marker = {"role": role, "author": "Playerok", "text": text or "{{DEAL_ORDER}}"}
                    continue
                if (len(dialogue) >= limit or not text or getattr(message, "is_system", False)
                        or _PLK_DEAL_MARKER_RE.fullmatch(text)):
                    continue
                user = getattr(message, "user", None)
                author_id = getattr(message, "author_id", None) or getattr(user, "id", None)
                own = author_id is not None and str(author_id) == self.account_id
                dialogue.append({
                    "role": "seller" if own else "buyer",
                    "author": str(getattr(user, "username", "") or ""),
                    "text": text,
                })
            if marker:
                return [marker, *reversed(dialogue)]
            if not getattr(page, "has_next_page", False):
                break
            cursor = getattr(page, "end_cursor", None)
            if not cursor or cursor in cursors:
                raise RuntimeError("Incomplete Playerok chat history")
            cursors.add(cursor)
            page = await messages(raw, limit=30, after=cursor)

        # A chat can already have a deal before its first deal message appears.
        chat = await self._account.chats.get(raw)
        deals = list(chat.deals)
        if chat.active_deal is not None:
            deals.append(chat.active_deal)
        history = list(reversed(dialogue))
        if deals:
            role = "system_purchase" if any(map(_is_plk_in_deal, deals)) else "system_order"
            history.insert(0, {"role": role, "author": "Playerok", "text": "{{DEAL_ORDER}}"})
        return history

    async def _resolve_deal_chat_id(self, deal_id: str, deal: Any | None = None) -> str | None:
        direct = getattr(deal, "chat_id", None) or getattr(getattr(deal, "chat", None), "id", None)
        if direct:
            cid = str(direct).strip()
            self._deal_chat_cache[deal_id] = cid
            return cid
        if deal_id in self._deal_chat_cache:
            return self._deal_chat_cache[deal_id]
        if self._account is None:
            return None
        deals_api = getattr(self._account, "deals", None)
        get_fn = getattr(deals_api, "get", None)
        if callable(get_fn):
            for attempt in range(2):
                try:
                    fresh = await get_fn(deal_id)
                    cid = getattr(fresh, "chat_id", None) or getattr(getattr(fresh, "chat", None), "id", None)
                    if cid:
                        s_cid = str(cid).strip()
                        self._deal_chat_cache[deal_id] = s_cid
                        return s_cid
                except Exception as exc:
                    logger.debug("Ошибка дозагрузки сделки Playerok %s: %s", deal_id, exc)
                if attempt == 0:
                    await asyncio.sleep(0.8)
        chats_api = getattr(self._account, "chats", None)
        search_fn = getattr(chats_api, "search", None)
        if callable(search_fn):
            try:
                page = await search_fn(first=10)
                for ch in (getattr(page, "items", None) or []):
                    if not getattr(ch, "id", None):
                        continue
                    active_deal = getattr(ch, "active_deal", None)
                    deals_list = list(getattr(ch, "deals", None) or [])
                    lm = getattr(ch, "last_message", None)
                    lm_deal = getattr(lm, "deal", None)
                    matched = (
                        (active_deal and str(getattr(active_deal, "id", "") or "") == deal_id)
                        or any(str(getattr(d, "id", "") or "") == deal_id for d in deals_list)
                        or (lm_deal and str(getattr(lm_deal, "id", "") or "") == deal_id)
                    )
                    if matched:
                        s_cid = str(ch.id).strip()
                        self._deal_chat_cache[deal_id] = s_cid
                        return s_cid
            except Exception as exc:
                logger.debug("Ошибка поиска чата сделки Playerok %s: %s", deal_id, exc)
        return None

    async def _resolve_message_chat_id(
        self,
        msg: Any,
        *,
        author_id: Any = None,
        text: str = "",
    ) -> str | None:
        raw = getattr(msg, "raw", None)
        raw_chat = raw.get("chat") if isinstance(raw, dict) else None
        direct = (
            getattr(msg, "chat_id", None)
            or getattr(getattr(msg, "chat", None), "id", None)
            or (raw.get("chatId") if isinstance(raw, dict) else None)
            or (raw_chat.get("id") if isinstance(raw_chat, dict) else None)
        )
        if direct:
            cid = str(direct).strip()
            if author_id:
                self._user_chat_cache[str(author_id)] = cid
            return cid
        msg_deal = getattr(msg, "deal", None)
        deal_id = str(getattr(msg_deal, "id", "") or "").strip()
        if deal_id:
            cid = await self._resolve_deal_chat_id(deal_id, msg_deal)
            if cid:
                if author_id:
                    self._user_chat_cache[str(author_id)] = cid
                return cid
        msg_id = str(getattr(msg, "id", "") or "").strip()
        if self._account is not None:
            chats_api = getattr(self._account, "chats", None)
            search_fn = getattr(chats_api, "search", None)
            if callable(search_fn):
                try:
                    page = await search_fn(first=15)
                    items = list(getattr(page, "items", None) or [])
                    for ch in items:
                        lm = getattr(ch, "last_message", None)
                        ch_id = getattr(ch, "id", None)
                        if not ch_id or lm is None:
                            continue
                        if msg_id and str(getattr(lm, "id", "") or "") == msg_id:
                            s_cid = str(ch_id).strip()
                            if author_id:
                                self._user_chat_cache[str(author_id)] = s_cid
                            return s_cid
                    for ch in items:
                        lm = getattr(ch, "last_message", None)
                        ch_id = getattr(ch, "id", None)
                        if not ch_id or lm is None:
                            continue
                        lm_uid = getattr(getattr(lm, "user", None), "id", None)
                        lm_txt = str(getattr(lm, "text", "") or "").strip()
                        if author_id and lm_uid and str(lm_uid) == str(author_id) and lm_txt == text:
                            s_cid = str(ch_id).strip()
                            self._user_chat_cache[str(author_id)] = s_cid
                            return s_cid
                    for ch in items:
                        lm = getattr(ch, "last_message", None)
                        ch_id = getattr(ch, "id", None)
                        if not ch_id or lm is None:
                            continue
                        lm_uid = getattr(getattr(lm, "user", None), "id", None)
                        if author_id and lm_uid and str(lm_uid) == str(author_id):
                            s_cid = str(ch_id).strip()
                            self._user_chat_cache[str(author_id)] = s_cid
                            return s_cid
                except Exception as exc:
                    logger.debug("Ошибка поиска chat_id сообщения Playerok: %s", exc)
        if author_id and str(author_id) in self._user_chat_cache:
            return self._user_chat_cache[str(author_id)]
        return None

    async def confirm_deal(self, deal_id: str) -> bool:
        """Mark a Playerok deal as delivered/sent so the buyer can confirm receipt."""
        if not self.is_connected or self._account is None:
            logger.warning("Попытка подтвердить сделку Playerok без активной сессии.")
            return False
        clean_id = str(deal_id or "").strip()
        clean_id = clean_id.removeprefix("PLK-")
        if not clean_id:
            return False
        try:
            await self._account.deals.update(
                clean_id, {"status": ItemDealStatus.SENT.value}
            )
            return True
        except Exception as exc:
            logger.error("Ошибка подтверждения сделки Playerok %s: %s", clean_id, exc)
            self.last_error = str(exc)
            return False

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

    async def _handle_event(
        self,
        event: Any,
        on_new_order: Callable[[dict[str, Any]], Awaitable[None]],
        on_buyer_message: Callable[[dict[str, Any]], Awaitable[None]],
        on_order_status_changed: Callable[[dict[str, Any]], Awaitable[None]] | None,
        on_seller_message: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_purchase_chat: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        ev_type = getattr(event, "type", None)
        ev_name = getattr(ev_type, "value", ev_type)

        if ev_name in (EventType.NEW_DEAL.value, EventType.DEAL_UPDATED.value):
            deal = getattr(event, "deal", None)
            if deal is None:
                return
            clean_id = str(getattr(deal, "id", "") or "").strip()
            chat_id = await self._resolve_deal_chat_id(clean_id, deal)
            if _is_plk_in_deal(deal):
                if on_purchase_chat is not None and chat_id:
                    await on_purchase_chat({
                        "marketplace": "playerok", "chat_id": str(chat_id), "order_id": clean_id,
                    })
                return
            if not clean_id:
                return
            status = getattr(deal, "status", None)
            status_val = getattr(status, "value", status)
            buyer_user = getattr(deal, "user", None)
            buyer_username = getattr(buyer_user, "username", None)

            if status_val == ItemDealStatus.PAID.value:
                item = getattr(deal, "item", None)
                tx = getattr(deal, "transaction", None)
                lot_desc = (
                    getattr(item, "name", None)
                    or getattr(deal, "obtaining", None)
                    or f"Сделка #{clean_id}"
                )
                try:
                    sale_sum = float(
                        getattr(item, "price", None)
                        or getattr(tx, "value", None)
                        or 0.0
                    )
                except (TypeError, ValueError):
                    sale_sum = 0.0
                comment = (getattr(deal, "comment_from_buyer", None) or "").strip()
                payload = {
                    "external_ref": f"PLK-{clean_id}",
                    "marketplace": "playerok",
                    "chat_id": str(chat_id) if chat_id else None,
                    "buyer_username": buyer_username,
                    "lot_description": str(lot_desc),
                    "sale_price_rub": sale_sum,
                    "quantity": 1,
                    "initial_buyer_text": comment,
                }
                await on_new_order(payload)
            elif (
                on_order_status_changed is not None
                and status_val in (ItemDealStatus.ROLLED_BACK.value, ItemDealStatus.FAILED.value)
            ):
                await on_order_status_changed(
                    {
                        "external_ref": f"PLK-{clean_id}",
                        "marketplace": "playerok",
                        "status": "refunded",
                        "buyer_username": buyer_username,
                    }
                )
            return

        if ev_name == EventType.NEW_MESSAGE.value:
            msg = getattr(event, "message", None)
            if msg is None:
                return
            msg_id = str(getattr(msg, "id", "") or "").strip()
            if msg_id:
                seen = getattr(self, "_seen_msg_ids", None)
                if seen is None:
                    seen = {}
                    self._seen_msg_ids = seen
                now_m = time.monotonic()
                if msg_id in seen and (now_m - seen[msg_id]) < 600.0:
                    return
                seen[msg_id] = now_m
                while len(seen) > 1000:
                    seen.pop(next(iter(seen)))
            text = (getattr(msg, "text", None) or "").strip()
            deal_role = _plk_deal_role(msg, text)
            if not deal_role and (not text or getattr(msg, "is_system", False)):
                return
            user = getattr(msg, "user", None)
            author_id = getattr(msg, "author_id", None) or getattr(user, "id", None)
            chat_id = await self._resolve_message_chat_id(msg, author_id=author_id, text=text)
            if deal_role == "system_purchase" and on_purchase_chat is not None and chat_id:
                await on_purchase_chat({"marketplace": "playerok", "chat_id": str(chat_id)})
            if not text or getattr(msg, "is_system", False) or _PLK_DEAL_MARKER_RE.match(text):
                return
            author = getattr(user, "username", None)
            if _PLK_SUPPORT_RE.search(f"{author or ''} {text}"):
                return
            if not chat_id:
                logger.warning("Playerok: не удалось определить chat_id сообщения %s", getattr(msg, "id", ""))
                return
            if author_id is not None and self.account_id and str(author_id) == str(self.account_id):
                if (
                    on_seller_message is not None
                    and not self._was_sent_by_bot(str(chat_id), text)
                ):
                    await on_seller_message(
                        {
                            "marketplace": "playerok",
                            "chat_id": str(chat_id),
                            "text": text,
                        }
                    )
                return
            author = author or getattr(user, "username", None)
            payload = {
                "marketplace": "playerok",
                "chat_id": str(chat_id),
                "chat_name": author,
                "author": author,
                "author_id": author_id,
                "text": text,
            }
            await on_buyer_message(payload)

    async def _watch_listener_tasks(
        self,
        listener: Any,
        stream_task: asyncio.Task[None],
        on_dead_sub: Callable[[], None],
    ) -> None:
        """Stop the listener and trigger reconnect if any WebSocket subscription exits."""
        while not self._stopped:
            await asyncio.sleep(self.poll_delay)
            tasks = getattr(listener, "_tasks", None)
            if tasks and any(t.done() for t in tasks):
                dead_names = [
                    t.get_name() if hasattr(t, "get_name") else "unknown"
                    for t in tasks
                    if t.done()
                ]
                logger.warning(
                    "WebSocket-подписка Playerok остановлена (%s); переподключение.",
                    ", ".join(dead_names),
                )
                on_dead_sub()
                if hasattr(listener, "stop"):
                    with contextlib.suppress(Exception):
                        await listener.stop()
                if not stream_task.done():
                    stream_task.cancel()
                return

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
            logger.info("Playerok отключён или PLAYEROK_TOKEN не задан — прослушка Playerok отключена.")
            return

        self._stopped = False
        backoff = 5.0
        while not self._stopped:
            acc: Any | None = None
            listener: Any | None = None
            watchdog_task: asyncio.Task[None] | None = None
            stream_task: asyncio.Task[None] | None = None
            try:
                if self._reload_event is not None:
                    self._reload_event.clear()
                acc = self._create_account()
                me = await acc.get_me()
                if self._reload_event is not None and self._reload_event.is_set():
                    self._reload_event.clear()
                    backoff = 5.0
                    logger.info("Playerok применяет новый токен...")
                    continue
                self._account = acc
                self._connected = True
                self.username = getattr(me, "username", None)
                self.account_id = getattr(me, "id", None)
                self.last_error = None
                self._get_connected_event().set()
                backoff = 5.0
                logger.info("Playerok подключён: %s (id=%s)", self.username, self.account_id)
                if on_status_change:
                    await on_status_change(f"connected:{self.username}")

                listener = self._create_listener(acc)
                self._listener = listener
                reconnect_requested = False

                def _request_reconnect() -> None:
                    nonlocal reconnect_requested
                    reconnect_requested = True

                async def _consume_events(listener: Any) -> None:
                    async for event in listener.events():
                        if self._stopped:
                            break
                        try:
                            await self._handle_event(
                                event,
                                on_new_order=on_new_order,
                                on_buyer_message=on_buyer_message,
                                on_order_status_changed=on_order_status_changed,
                                on_seller_message=on_seller_message,
                                on_purchase_chat=on_purchase_chat,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            logger.exception(
                                "Ошибка обработки события Playerok (сессия сохранена): %s",
                                exc,
                            )

                stream_task = asyncio.create_task(_consume_events(listener))
                self._stream_task = stream_task
                if getattr(listener, "_tasks", None) is not None:
                    watchdog_task = asyncio.create_task(
                        self._watch_listener_tasks(listener, stream_task, _request_reconnect)
                    )

                try:
                    await stream_task
                except asyncio.CancelledError:
                    if self._stopped:
                        break
                    if self._reload_event is not None and self._reload_event.is_set():
                        pass
                    elif reconnect_requested:
                        raise RuntimeError("Одна из WebSocket-подписок Playerok остановилась") from None
                    else:
                        raise

                if self._stopped:
                    break
                if self._reload_event is not None and self._reload_event.is_set():
                    self._reload_event.clear()
                    self._connected = False
                    self._account = None
                    backoff = 5.0
                    logger.info("Playerok применяет новый токен...")
                    continue
                if reconnect_requested:
                    raise RuntimeError("Одна из WebSocket-подписок Playerok остановилась")
                raise RuntimeError("Поток событий Playerok завершился")

            except asyncio.CancelledError:
                self._connected = False
                if self._connected_event is not None:
                    self._connected_event.clear()
                raise
            except Exception as exc:
                self._connected = False
                self._account = None
                self._listener = None
                if self._connected_event is not None:
                    self._connected_event.clear()
                if self._reload_event is not None and self._reload_event.is_set():
                    self._reload_event.clear()
                    backoff = 5.0
                    logger.info("Playerok применяет новый токен...")
                    continue
                self.last_error = str(exc)
                logger.warning(
                    "Сессия Playerok прервана (%s). Повтор через %.0f сек.",
                    exc,
                    backoff,
                )
                if on_status_change:
                    try:
                        await on_status_change(f"error:{exc}")
                    except Exception as callback_error:
                        logger.debug("Playerok callback failed (%s)", type(callback_error).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 60.0)
            finally:
                if watchdog_task is not None:
                    watchdog_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watchdog_task
                if stream_task is not None:
                    if not stream_task.done():
                        stream_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stream_task
                self._stream_task = None
                if listener is not None and hasattr(listener, "stop"):
                    with contextlib.suppress(Exception):
                        await listener.stop()
                if acc is not None and hasattr(acc, "aclose"):
                    with contextlib.suppress(Exception):
                        await acc.aclose()
                self._connected = False
                self._account = None
                self._listener = None

    async def publish_lot_by_alias(
        self,
        alias: str,
        catalog: list[dict[str, Any]],
        *,
        is_afk: bool = True,
        priority: str = "free",
    ) -> dict[str, Any]:
        """Ensure an active Playerok lot exists for the given catalog alias."""
        if not self.is_connected or self._account is None:
            return {"ok": False, "error": "Playerok не подключён"}
        target_alias = (alias or "").strip()
        prod = next((p for p in catalog if str(p.get("alias") or "") == target_alias), None)
        if prod is None:
            return {"ok": False, "error": f"Товар '{target_alias}' не найден"}
        lot = prod.get("playerok_lot")
        if not isinstance(lot, dict):
            return {"ok": False, "error": "Нет секции playerok_lot"}

        from config import match_afk_product_by_lot, match_product_by_lot
        from publish_playerok import (
            _build_attachments,
            _fetch_active_items,
            _find_game_and_category,
            _pick_priority_status,
            _resolve_default_attributes,
            _resolve_obtaining_and_data_fields,
        )

        acc = self._account
        uid = self.account_id
        if not uid:
            me = await acc.get_me()
            uid = me.id
            self.account_id = uid
        matcher = (
            (lambda desc, items: match_afk_product_by_lot(desc, items, include_disabled=True))
            if is_afk
            else match_product_by_lot
        )
        active_items = await _fetch_active_items(acc, uid)
        for it in active_items:
            matched = matcher(getattr(it, "name", "") or "", catalog)
            if matched and str(matched.get("alias") or "") == target_alias:
                return {"ok": True, "already_active": True, "item_id": str(it.id)}

        cat_id = str(lot.get("category_id") or "").strip()
        if not cat_id:
            _, cat = await _find_game_and_category(
                acc,
                str(lot.get("game_query") or prod.get("game") or ""),
                str(lot.get("category_query") or ""),
            )
            cat_id = str(cat.id) if cat is not None else ""
        if not cat_id:
            return {"ok": False, "error": "Не найдена категория Playerok"}

        title = str(lot.get("title") or prod.get("name") or target_alias)
        description = str(lot.get("description") or title)
        price = int(round(float(prod.get("target_playerok_price_rub") or 100)))
        extra_fields: dict[str, Any] = {}
        resolved_attrs = await _resolve_default_attributes(acc, cat_id, lot, {})
        if resolved_attrs:
            extra_fields["attributes"] = resolved_attrs
        if hasattr(acc, "http"):
            obt_id, df_list = await _resolve_obtaining_and_data_fields(acc, cat_id, lot)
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
            created = await acc.items.create(
                game_category_id=cat_id,
                name=title,
                description=description,
                price=price,
                fields=extra_fields or None,
                attachments=_build_attachments(target_alias, lot),
            )
            statuses = await acc.items.priority_statuses(price, item_id=created.id)
            picked = _pick_priority_status(statuses, priority)
            if picked is None:
                return {"ok": False, "item_id": str(created.id), "error": "Не найден тариф публикации Playerok"}
            published = await acc.items.publish(created.id, priority_statuses=[picked.id])
            prio_name = getattr(getattr(picked, "type", None), "name", None) or str(priority).upper()
            return {"ok": True, "action": "created", "item_id": str(published.id), "priority": prio_name}
        except Exception as exc:
            self.last_error = f"Проверьте статус публикации на Playerok ({type(exc).__name__})"
            return {"ok": False, "uncertain": True, "error": self.last_error}

    async def deactivate_lot_by_alias(
        self,
        alias: str,
        catalog: list[dict[str, Any]],
        *,
        is_afk: bool = True,
    ) -> dict[str, Any]:
        """Discontinue active Playerok lot matching the given catalog alias."""
        if not self.is_connected or self._account is None:
            return {"ok": False, "error": "Playerok не подключён"}
        target_alias = (alias or "").strip()
        if not target_alias:
            return {"ok": False, "error": "Пустой alias"}

        from config import match_afk_product_by_lot, match_product_by_lot
        from publish_playerok import _fetch_active_items

        acc = self._account
        uid = self.account_id
        if not uid:
            me = await acc.get_me()
            uid = me.id
            self.account_id = uid
        matcher = (
            (lambda desc, items: match_afk_product_by_lot(desc, items, include_disabled=True))
            if is_afk
            else match_product_by_lot
        )
        active_items = await _fetch_active_items(acc, uid)
        target_item = None
        for it in active_items:
            matched = matcher(getattr(it, "name", "") or "", catalog)
            if matched and str(matched.get("alias") or "") == target_alias:
                target_item = it
                break
        if target_item is None:
            return {"ok": False, "not_found": True, "error": "Активный лот на Playerok не найден"}
        try:
            await acc.items.discontinue(target_item.id)
            return {"ok": True, "item_id": str(target_item.id)}
        except Exception as exc:
            self.last_error = str(exc)
            return {"ok": False, "item_id": str(target_item.id), "error": str(exc)}

    async def close(self) -> None:
        self._stopped = True
        self._connected = False
        if self._connected_event is not None:
            self._connected_event.clear()
        listener = self._listener
        self._listener = None
        if listener is not None and hasattr(listener, "stop"):
            with contextlib.suppress(Exception):
                await listener.stop()
        stream_task = self._stream_task
        self._stream_task = None
        if stream_task is not None and not stream_task.done():
            stream_task.cancel()
        acc = self._account
        self._account = None
        if acc is not None and hasattr(acc, "aclose"):
            with contextlib.suppress(Exception):
                await acc.aclose()
