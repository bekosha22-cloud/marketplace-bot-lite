"""AFK auto-delivery service for shared accounts, unique stock, and ignored lots."""
from __future__ import annotations

import asyncio
import html
import inspect
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import config as catalog_config
from config import (
    AFK_PRODUCTS_FILE,
    Config,
    afk_catalog_edit,
    find_afk_product_by_alias,
    load_afk_products,
    match_afk_product_by_lot,
)
from db import OrderDB
from pricing import calc_funpay, calc_playerok

logger = logging.getLogger(__name__)

# Preserve the pre-refactor catalog writer import for existing integrations.
save_afk_products = catalog_config.save_afk_products

_DEFAULT_STOCK_TEMPLATE = (
    "Спасибо за покупку!\n"
    "{items}\n\n"
    "Пожалуйста, подтвердите выполнение заказа после проверки."
)

_ACTIVE_ISSUE_RE = re.compile(
    r"("
    r"\bне\s*(?:работает|работат|рабоч\w*|пашет|заходит|входит|пускает|пускат|подходит|запускаетс\w*|валид\w*|грузит)\b|"
    r"\b(?:не\s*верн\w*|неверн\w*|не\s*правильн\w*|неправильн\w*)\s+(?:п[ао]рол\w*|пас\w*|логин\w*|данн\w*|акк\w*)|"
    r"\b(?:п[ао]рол\w*|пас\w*|логин\w*|данн\w*)\s+не\s*(?:подход\w*|верн\w*|работ\w*|правильн\w*)|"
    r"\b(?:просит|требует|нужен|спрашивает|выдает)\s+(?:код|почт\w*|гвард|guard|подтвержден\w*)|"
    r"\b(?:код|почт\w*|гвард|guard)\s+(?:просит|требует|нужен|спрашивает)|"
    r"\b(?:steam\s*guard|стим\s*гвард|гвард|невалид\w*|инвалид\w*|забанен\w*|в\s+бане|блокировк\w*|вылетает|выкидывает|кто\s+то\s+играет)\b|"
    r"\b(?:поменял\w*|сменил\w*)\s+(?:п[ао]рол\w*|пас\w*|почт\w*|данн\w*)|"
    r"\b(?:акк\w*\s+(?:занят|не\s*\w*)|уже\s+играет|ошибк\w*\s+входа)\b"
    r")",
    re.IGNORECASE,
)

_SOFT_ISSUE_RE = re.compile(
    r"\b(замен\w*|возврат\w*|верни(?:те)?|манибек\w*|not\s+working|(?:invalid|wrong)\s+password|doesn\s*t\s+work|doesnt\s+work)\b",
    re.IGNORECASE,
)

_RESOLVED_OR_NEGATED_RE = re.compile(
    r"("
    r"(?:возврат\w*|замен\w*)\s+не\s+(?:нуж\w*|надо|требу\w*)|"
    r"не\s+(?:нуж\w*|надо)\s+(?:возврат\w*|замен\w*)|"
    r"\b(?:спасибо|спс|благодарю|все\s+ок|вс[её]\s+ок|все\s+хорошо|получилось|заш[её]л|зашло|работает|отзыв\s+остав\w*)\b"
    r")",
    re.IGNORECASE,
)

_DUPLICATE_OR_ACCIDENTAL_RE = re.compile(
    r"("
    r"\b(?:случайн\w*|по\s+ошибк\w*|нечаянн\w*|мисклик\w*|перепутал\w*|ошибс\w*)\b|"
    r"\b(?:2|два|двое|дважды|второй)\s+(?:раз\w*|заказ\w*|акк\w*|шт\w*)\b|"
    r"\b(?:дубл\w*|повторн\w*\s+заказ\w*|лишн\w*\s+заказ\w*|не\s+то\s+(?:купил\w*|взял\w*|оплатил\w*))\b"
    r")",
    re.IGNORECASE,
)

_TWITCH_HARD_COMPLAINT_RE = re.compile(
    r"("
    r"\b(?:не\s*верн\w*|неверн\w*|не\s*правильн\w*|неправильн\w*)\s+(?:п[ао]рол\w*|пас\w*|логин\w*|данн\w*|токен\w*)|"
    r"\b(?:п[ао]рол\w*|пас\w*|логин\w*|токен\w*)\s+не\s*(?:подход\w*|верн\w*|работ\w*|правильн\w*)|"
    r"\b(?:невалид\w*|инвалид\w*|забанен\w*|в\s+бане|блокировк\w*|пуст\w*\s+(?:акк\w*|инвентар\w*)|нет\s+(?:дроп\w*|наград\w*|скин\w*)\s+в\s+инвентар\w*)|"
    r"\b(?:замен\w*|возврат\w*|верни(?:те)?|манибек\w*)\b"
    r")",
    re.IGNORECASE,
)

_TWITCH_HELP_RE = re.compile(
    r"("
    r"\b(?:просит|требует|нужен|спрашивает|выдает|приходит)\s+(?:код|почт\w*|подтвержден\w*)|"
    r"\b(?:код|почт\w*)\s+(?:просит|требует|нужен|спрашивает|с\s+почт\w*|на\s+почт\w*)|"
    r"\b(?:auth[\s_-]*token|токен\w*|cookie|куки|cookies|кук)\b|"
    r"\bкак\s+(?:войти|зайти|авторизоват\w*|использовать|вставить|ввести|привязать|подключить|активировать|забрать|получить)\b|"
    r"\b(?:куда|где)\s+(?:вводить|вставлять|привязывать|забирать|смотреть|нажать|скачать)\b|"
    r"\b(?:не\s+(?:могу|получается)\s+(?:войти|зайти|привязать|забрать)|не\s+приходят\s+(?:дроп\w*|скин\w*|наград\w*)|не\s+пришли\s+(?:дроп\w*|скин\w*|наград\w*)|инструкц\w*)\b"
    r")",
    re.IGNORECASE,
)


def _twitch_link_hint_for_alias(alias: str) -> str:
    low = str(alias or "").strip().lower()
    if low == "twitch_drops_rust":
        return (
            "2) Откройте https://www.twitch.tv/drops/inventory и проверьте In Progress и Claimed. "
            "Если наград нет, напишите нам до привязки. При Connect проверьте логины на "
            "https://twitch.facepunch.com и подключите свой Steam с купленной Rust. "
            "Обновите инвентарь Twitch, нажмите Claim для доступных наград и проверьте Claimed. "
            "Если через 30 минут полученных скинов нет в Steam, нажмите Check for Missing Drops на Facepunch."
        )
    if low == "twitch_drops_escape_from_tarkov":
        return (
            "2) Привязка для Escape from Tarkov: привяжите выданный Twitch в профиле "
            "https://www.escapefromtarkov.com/profile — после привязки кейсы и награды придут в игре сообщением от Прапора (Prapor)."
        )
    if low == "twitch_drops_marvel_rivals":
        return (
            "2) Привязка для Marvel Rivals: привяжите выданный Twitch на официальном сайте Marvel Rivals "
            "в разделе Twitch Drops и проверьте внутриигровую почту — награды начислятся туда."
        )
    if low == "twitch_drops_dead_by_daylight":
        return (
            "2) Привязка для Dead by Daylight: привяжите выданный Twitch в аккаунте Behaviour (bhvr.com) "
            "и выберите вашу платформу игры (Steam/Epic/PS/Xbox) — награды появятся при заходе в игру."
        )
    if low == "twitch_drops_world_of_warcraft":
        return (
            "2) Привязка для World of Warcraft: привяжите выданный Twitch в настройках подключений Battle.net "
            "(account.battle.net/connections) — награда придёт в коллекции/игру (учтите задержку синхронизации Battle.net до 1–2 часов)."
        )
    if low == "twitch_drops_overwatch":
        return (
            "2) Привязка для Overwatch 2: привяжите выданный Twitch в подключениях Battle.net "
            "(account.battle.net/connections) — предметы автоматически поступят на ваш аккаунт."
        )
    return (
        "2) Для получения дропов привяжите выданный Twitch к игровому аккаунту на официальном сайте игры "
        "(раздел Twitch Drops / Connections)."
    )


def format_twitch_post_purchase_help(delivery: dict[str, Any] | None = None) -> str:
    alias = str((delivery or {}).get("product_alias") or "").strip().lower()
    prod_name = str((delivery or {}).get("product_name") or "").strip()
    header = f"Подсказка по заказу «{prod_name}»:" if prod_name else "Подсказка по выданному Twitch-аккаунту:"
    link_step = _twitch_link_hint_for_alias(alias)
    return (
        f"{header}\n\n"
        "1) Вход без кода с почты (через auth-token):\n"
        "• При входе по логину и паролю Twitch почти всегда просит код подтверждения — почта не нужна, входите по токену.\n"
        "• Установите бесплатное расширение Cookie-Editor в браузере, откройте сайт twitch.tv → значок Cookie-Editor → "
        "добавьте или измените cookie с именем auth-token (вставьте токен из выданных данных, domain: .twitch.tv) и обновите страницу (F5).\n\n"
        f"{link_step}\n\n"
        "Если войти по auth-token не удалось или в Twitch Inventory нет нужных наград — запишите короткое видео (от 10 сек одним кадром), сразу поможем и при необходимости заменим аккаунт!"
    )


def _normalize_issue_text(text: str) -> str:
    low = (text or "").strip().lower().replace("ё", "е")
    cleaned = re.sub(r"[^0-9a-zа-я\s]+", " ", low)
    return " ".join(cleaned.split())


def is_account_issue_message(text: str) -> bool:
    norm = _normalize_issue_text(text)
    if not norm or len(norm) > 400:
        return False
    if _ACTIVE_ISSUE_RE.search(norm):
        return True
    if _DUPLICATE_OR_ACCIDENTAL_RE.search(norm):
        return False
    if _SOFT_ISSUE_RE.search(norm) and not _RESOLVED_OR_NEGATED_RE.search(norm):
        return True
    return False


def format_afk_duplicate_reply(delivery: dict[str, Any] | None = None) -> str:
    prod_name = str((delivery or {}).get("product_name") or "").strip()
    header = f"По заказу «{prod_name}»:" if prod_name else "По вашему заказу:"
    return (
        f"{header} поскольку это цифровой товар и данные от аккаунта уже отправлены в чат в одни руки, "
        "возврат после выдачи не производится.\n\n"
        "Вы можете оставить второй аккаунт себе, передать другу или использовать на другом профиле. "
        "Если с самим аккаунтом возникнет техническая проблема — напишите сюда, поможем разобраться."
    )


def format_afk_issue_video_reply(delivery: dict[str, Any] | None = None) -> str:
    prod_name = str((delivery or {}).get("product_name") or "").strip()
    header = f"По заказу «{prod_name}»:" if prod_name else "По вашему заказу:"
    return (
        f"{header} если при входе возникла проблема:\n"
        "1) Попробуйте запасной аккаунт из выдачи (если в сообщении несколько логинов и паролей).\n"
        "2) Убедитесь, что логин и пароль введены без лишних пробелов и в нужной раскладке.\n\n"
        "Если ни один аккаунт не подходит — для проверки и замены обязательно запишите видео от 10 секунд одним кадром (без склеек и монтажа):\n"
        "• откройте страницу заказа с выданными данными,\n"
        "• покажите ввод логина и пароля в клиенте,\n"
        "• зафиксируйте ошибку на экране.\n\n"
        "Пришлите видео сюда в чат (или ссылкой) — сразу проверим и сделаем замену!"
    )


def calc_afk_financials(
    prod: dict[str, Any] | None,
    *,
    marketplace: str,
    sale_price_rub: float,
    quantity: int,
    config: Config,
) -> tuple[float, float, float]:
    """Return (cost_rub, net_payout_rub, profit_rub) for an AFK delivery."""
    qty = max(1, int(quantity))
    rate = max(1.0, float(getattr(config, "usdt_rub_rate", 87.0) or 87.0))
    batch = max(1.0, float(getattr(config, "withdraw_batch_rub", 1000.0) or 1000.0))

    cost_usd = float(prod.get("cost_usd") or 0.0) if prod else 0.0
    unit_cost_rub = float(prod.get("cost_rub") or 0.0) if prod else 0.0
    if cost_usd > 0:
        total_cost_usd = cost_usd * qty
    elif unit_cost_rub > 0:
        total_cost_usd = (unit_cost_rub * qty) / rate
    else:
        total_cost_usd = 0.0

    sale_rub = max(0.0, float(sale_price_rub or 0.0))
    if sale_rub <= 0:
        cost_rub = round(total_cost_usd * rate, 2)
        return cost_rub, 0.0, round(-cost_rub, 2)

    mkt = str(marketplace or "").strip().lower()
    if mkt.startswith("playerok"):
        sale_fee_pct = float(prod.get("playerok_fee_pct") or 0.10) if prod else 0.10
        fb = calc_playerok(
            total_cost_usd,
            sale_rub,
            usdt_rub_rate=rate,
            sale_fee_pct=sale_fee_pct,
            withdraw_method=getattr(config, "playerok_withdraw_method", "foreign_card"),
            withdraw_batch_rub=batch,
        )
    else:
        fb = calc_funpay(
            total_cost_usd,
            sale_rub,
            usdt_rub_rate=rate,
            withdraw_batch_rub=batch,
        )
    return round(fb.cost_rub, 2), round(fb.net_payout_rub, 2), round(fb.profit_rub, 2)


class AfkDeliveryService:
    """Manages AFK product catalog, atomic stock claims, and delivery records."""

    def __init__(
        self,
        db: OrderDB,
        config: Config,
        afk_products: list[dict[str, Any]] | None = None,
        *,
        products_path: Path = AFK_PRODUCTS_FILE,
    ):
        self.db = db
        self.config = config
        self.products_path = Path(products_path)
        self.playerok_publish_after: dict[str, float] = {}
        if afk_products is not None:
            self.afk_products = afk_products
        else:
            self.afk_products = load_afk_products(self.products_path)

    def reload_products(self) -> list[dict[str, Any]]:
        with afk_catalog_edit(self.products_path, read_only=True) as loaded:
            self.afk_products[:] = loaded
        return self.afk_products

    def match_lot(self, lot_description: str) -> dict[str, Any] | None:
        if not self.config.afk_enabled:
            return None
        return match_afk_product_by_lot(lot_description, self.afk_products)

    @staticmethod
    def format_delivery_message(
        prod: dict[str, Any],
        *,
        items: list[str] | None,
        buyer_username: str | None,
        external_ref: str,
        quantity: int,
    ) -> str:
        mode = str(prod.get("mode") or "shared").strip().lower()
        buyer_val = (buyer_username or "покупатель").strip()
        qty_val = str(max(1, int(quantity)))
        ref_val = str(external_ref or "")

        if mode == "stock":
            template = str(prod.get("delivery_template") or _DEFAULT_STOCK_TEMPLATE)
            items_block = "\n".join(str(x) for x in (items or []))
            return (
                template.replace("{buyer}", buyer_val)
                .replace("{order_ref}", ref_val)
                .replace("{qty}", qty_val)
                .replace("{items}", items_block)
            ).strip()

        raw = str(prod.get("delivery_text") or prod.get("delivery_template") or "").strip()
        if not raw:
            return ""
        return (
            raw.replace("{buyer}", buyer_val)
            .replace("{order_ref}", ref_val)
            .replace("{qty}", qty_val)
        ).strip()

    def _prepare_delivery_payload(
        self,
        prod: dict[str, Any],
        *,
        external_ref: str,
        buyer_username: str | None,
        quantity: int,
    ) -> dict[str, Any]:
        alias = str(prod["alias"])
        mode = str(prod.get("mode") or "shared").strip().lower()
        qty = max(1, int(quantity))

        if mode == "stock":
            if "{items}" not in str(prod.get("delivery_template") or _DEFAULT_STOCK_TEMPLATE):
                return {"ok": False, "error_text": "В шаблоне выдачи отсутствует {items}"}
            claimed = self.db.claim_afk_stock_items(alias, qty, external_ref)
            remaining = self.db.count_afk_stock(alias).get(alias, 0)
            if claimed is None:
                return {
                    "ok": False,
                    "out_of_stock": True,
                    "remaining_stock": remaining,
                    "error_text": f"Недостаточно стока (нужно {qty}, в наличии {remaining})",
                }
            payloads = [str(row["payload"]) for row in claimed]
            text = self.format_delivery_message(
                prod,
                items=payloads,
                buyer_username=buyer_username,
                external_ref=external_ref,
                quantity=qty,
            )
            low_threshold = int(prod.get("low_stock_threshold") or 3)
            return {
                "ok": True,
                "message_text": text,
                "remaining_stock": remaining,
                "low_stock": remaining <= low_threshold,
            }

        text = self.format_delivery_message(
            prod,
            items=None,
            buyer_username=buyer_username,
            external_ref=external_ref,
            quantity=qty,
        )
        if not text:
            return {
                "ok": False,
                "out_of_stock": True,
                "remaining_stock": None,
                "error_text": "Не задан текст выдачи",
            }
        return {
            "ok": True,
            "message_text": text,
            "remaining_stock": None,
            "low_stock": False,
        }

    def prepare_delivery(
        self,
        *,
        external_ref: str,
        marketplace: str,
        chat_id: str | None,
        buyer_username: str | None,
        lot_description: str,
        sale_price_rub: float,
        quantity: int = 1,
        dry_run: bool | None = None,
    ) -> dict[str, Any]:
        if not str(external_ref or "").strip():
            raise ValueError("external_ref cannot be empty")
        existing = self.db.get_afk_delivery_by_ref(external_ref)
        if existing is not None:
            return {
                "handled": True,
                "duplicate": True,
                "delivery": existing,
            }

        prod = self.match_lot(lot_description)
        if prod is None:
            return {"handled": False}

        alias = str(prod["alias"])
        name = str(prod.get("name") or alias)
        mode = str(prod.get("mode") or "shared").strip().lower()
        qty = max(1, int(quantity))
        cost_rub, net_payout_rub, profit_rub = calc_afk_financials(
            prod,
            marketplace=marketplace,
            sale_price_rub=float(sale_price_rub),
            quantity=qty,
            config=self.config,
        )

        if (
            marketplace.startswith("funpay")
            and bool((prod.get("funpay_lot") or {}).get("auto_delivery"))
        ):
            rec, created = self.db.create_or_get_afk_delivery(
                external_ref=external_ref,
                marketplace=marketplace,
                chat_id=chat_id,
                buyer_username=buyer_username,
                lot_description=lot_description,
                product_alias=alias,
                product_name=name,
                mode=mode,
                quantity=qty,
                sale_price_rub=float(sale_price_rub),
                cost_rub=cost_rub,
                net_payout_rub=net_payout_rub,
                profit_rub=profit_rub,
                status="ignored",
                error_text="FunPay native auto_delivery enabled",
            )
            if not created:
                return {"handled": True, "duplicate": True, "delivery": rec}
            return {
                "handled": True,
                "ignored": True,
                "delivery": rec,
                "product": prod,
            }

        if mode == "ignore":
            rec, created = self.db.create_or_get_afk_delivery(
                external_ref=external_ref,
                marketplace=marketplace,
                chat_id=chat_id,
                buyer_username=buyer_username,
                lot_description=lot_description,
                product_alias=alias,
                product_name=name,
                mode=mode,
                quantity=qty,
                sale_price_rub=float(sale_price_rub),
                status="ignored",
            )
            if not created:
                return {"handled": True, "duplicate": True, "delivery": rec}
            return {
                "handled": True,
                "ignored": True,
                "delivery": rec,
                "product": prod,
            }

        effective_dry_run = self.config.dry_run if dry_run is None else bool(dry_run)
        if effective_dry_run:
            remaining = (
                self.db.count_afk_stock(alias).get(alias, 0) if mode == "stock" else None
            )
            rec, created = self.db.create_or_get_afk_delivery(
                external_ref=external_ref,
                marketplace=marketplace,
                chat_id=chat_id,
                buyer_username=buyer_username,
                lot_description=lot_description,
                product_alias=alias,
                product_name=name,
                mode=mode,
                quantity=qty,
                sale_price_rub=float(sale_price_rub),
                status="dry_run",
            )
            if not created:
                return {"handled": True, "duplicate": True, "delivery": rec}
            return {
                "handled": True,
                "dry_run": True,
                "delivery": rec,
                "product": prod,
                "remaining_stock": remaining,
            }

        with self.db.afk_transaction():
            # A second event can arrive while the first worker resolves the product.
            existing = self.db.get_afk_delivery_by_ref(external_ref)
            if existing is not None:
                return {"handled": True, "duplicate": True, "delivery": existing}
            prep = self._prepare_delivery_payload(
                prod,
                external_ref=external_ref,
                buyer_username=buyer_username,
                quantity=qty,
            )
            if not prep["ok"]:
                rec, created = self.db.create_or_get_afk_delivery(
                    external_ref=external_ref,
                    marketplace=marketplace,
                    chat_id=chat_id,
                    buyer_username=buyer_username,
                    lot_description=lot_description,
                    product_alias=alias,
                    product_name=name,
                    mode=mode,
                    quantity=qty,
                    sale_price_rub=float(sale_price_rub),
                    status="out_of_stock",
                    error_text=prep["error_text"],
                )
                if not created:
                    return {"handled": True, "duplicate": True, "delivery": rec}
                return {
                    "handled": True,
                    "out_of_stock": True,
                    "delivery": rec,
                    "product": prod,
                    "remaining_stock": prep.get("remaining_stock"),
                }

            rec, created = self.db.create_or_get_afk_delivery(
                external_ref=external_ref,
                marketplace=marketplace,
                chat_id=chat_id,
                buyer_username=buyer_username,
                lot_description=lot_description,
                product_alias=alias,
                product_name=name,
                mode=mode,
                quantity=qty,
                sale_price_rub=float(sale_price_rub),
                cost_rub=cost_rub,
                net_payout_rub=net_payout_rub,
                profit_rub=profit_rub,
                status="pending_send",
                delivered_text=prep["message_text"],
            )
            if not created:
                raise RuntimeError("Delivery already exists inside the stock transaction")

            return {
                "handled": True,
                "ready_to_send": True,
                "delivery": rec,
                "product": prod,
                "message_text": prep["message_text"],
                "remaining_stock": prep.get("remaining_stock"),
                "low_stock": bool(prep.get("low_stock")),
            }

    def retry_delivery(
        self,
        delivery_id: int,
        *,
        dry_run: bool | None = None,
    ) -> dict[str, Any]:
        with self.db.afk_transaction():
            return self._retry_delivery(delivery_id, dry_run=dry_run)

    def _retry_delivery(self, delivery_id: int, *, dry_run: bool | None) -> dict[str, Any]:
        rec = self.db.get_afk_delivery(delivery_id)
        if rec is None:
            return {"handled": False, "error": "Запись выдачи не найдена."}
        if rec["status"] == "sent":
            return {"handled": True, "already_sent": True, "delivery": rec}
        if rec["status"] == "ignored":
            return {"handled": True, "ignored": True, "delivery": rec}
        if rec["status"] == "refunded":
            return {"handled": False, "error": "По заказу оформлен возврат."}
        if rec["status"] in ("pending_send", "sending"):
            return {"handled": False, "error": "Выдача уже подготовлена. Проверьте чат покупателя."}
        if rec["status"] not in ("dry_run", "out_of_stock", "send_failed", "error"):
            return {"handled": False, "error": "Повторная выдача недоступна для этого статуса."}

        prod = find_afk_product_by_alias(rec["product_alias"], self.afk_products)
        if prod is None:
            return {
                "handled": False,
                "delivery": rec,
                "error": f"Товар '{rec['product_alias']}' не найден в afk_products.json.",
            }

        effective_dry_run = self.config.dry_run if dry_run is None else bool(dry_run)
        if effective_dry_run:
            return {
                "handled": True,
                "dry_run": True,
                "delivery": rec,
                "product": prod,
            }

        cost_rub, net_payout_rub, profit_rub = calc_afk_financials(
            prod,
            marketplace=str(rec.get("marketplace") or "funpay"),
            sale_price_rub=float(rec.get("sale_price_rub") or 0.0),
            quantity=int(rec.get("quantity") or 1),
            config=self.config,
        )

        if (rec.get("delivered_text") or "").strip():
            updated = self.db.update_afk_delivery(
                delivery_id,
                status="pending_send",
                cost_rub=cost_rub,
                net_payout_rub=net_payout_rub,
                profit_rub=profit_rub,
                error_text=None,
            )
            remaining = (
                self.db.count_afk_stock(rec["product_alias"]).get(rec["product_alias"], 0)
                if rec.get("mode") == "stock"
                else None
            )
            low_threshold = int(prod.get("low_stock_threshold") or 3)
            return {
                "handled": True,
                "ready_to_send": True,
                "delivery": updated or rec,
                "product": prod,
                "message_text": str(rec["delivered_text"]),
                "remaining_stock": remaining,
                "low_stock": remaining is not None and remaining <= low_threshold,
            }

        prep = self._prepare_delivery_payload(
            prod,
            external_ref=rec["external_ref"],
            buyer_username=rec.get("buyer_username"),
            quantity=int(rec.get("quantity") or 1),
        )
        if not prep["ok"]:
            updated = self.db.update_afk_delivery(
                delivery_id,
                status="out_of_stock",
                error_text=prep["error_text"],
            )
            return {
                "handled": True,
                "out_of_stock": True,
                "delivery": updated or rec,
                "product": prod,
                "remaining_stock": prep.get("remaining_stock"),
            }

        updated = self.db.update_afk_delivery(
            delivery_id,
            status="pending_send",
            cost_rub=cost_rub,
            net_payout_rub=net_payout_rub,
            profit_rub=profit_rub,
            delivered_text=prep["message_text"],
            error_text=None,
        )
        return {
            "handled": True,
            "ready_to_send": True,
            "delivery": updated or rec,
            "product": prod,
            "message_text": prep["message_text"],
            "remaining_stock": prep.get("remaining_stock"),
            "low_stock": bool(prep.get("low_stock")),
        }

    def mark_sent(self, delivery_id: int) -> dict[str, Any] | None:
        return self.db.update_afk_delivery(delivery_id, status="sent", error_text=None)

    def mark_send_failed(self, delivery_id: int, error: str) -> dict[str, Any] | None:
        return self.db.update_afk_delivery(
            delivery_id,
            status="send_failed",
            error_text=(error or "Ошибка отправки")[:500],
        )

    def set_shared_text(self, alias: str, new_text: str) -> dict[str, Any]:
        clean_text = (new_text or "").strip()
        if not clean_text:
            raise ValueError("Текст выдачи не может быть пустым.")
        return self._edit_product(alias, delivery_text=clean_text)

    def _edit_product(self, alias: str, **changes: Any) -> dict[str, Any]:
        with afk_catalog_edit(self.products_path, fallback=self.afk_products) as catalog:
            prod = find_afk_product_by_alias(alias, catalog)
            if prod is None:
                raise ValueError(f"АФК-товар '{alias}' не найден.")
            if changes.get("enabled") is None and "enabled" in changes:
                changes["enabled"] = not bool(prod.get("enabled", True))
            prod.update(changes)
        self.reload_products()
        return prod

    def set_enabled(self, alias: str, enabled: bool) -> dict[str, Any]:
        return self._edit_product(alias, enabled=bool(enabled))

    def toggle_product(self, alias: str) -> dict[str, Any]:
        return self._edit_product(alias, enabled=None)

    def add_stock_from_text(self, alias: str, raw_text: str) -> tuple[int, int]:
        prod = find_afk_product_by_alias(alias, self.afk_products)
        if prod is None:
            raise ValueError(f"АФК-товар '{alias}' не найден.")
        lines = [line.strip() for line in (raw_text or "").splitlines() if line.strip()]
        added = self.db.add_afk_stock_items(alias, lines)
        total = self.db.count_afk_stock(alias).get(alias, 0)
        return added, total


async def deliver_afk_result(
    res: dict[str, Any],
    *,
    bridge: Any,
    market: str,
    config: Config,
    afk_service: AfkDeliveryService,
) -> dict[str, Any]:
    delivery = dict(res.get("delivery") or {})
    delivery_id = int(delivery["id"])
    claimed = await asyncio.to_thread(
        afk_service.db.claim_afk_send, delivery_id, market, delivery.get("updated_at", "")
    )
    if claimed is None:
        current = await asyncio.to_thread(afk_service.db.get_afk_delivery, delivery_id)
        return {
            "ok": False, "buyer_notified": False, "confirmed": False,
            "delivery": current or delivery, "skipped_duplicate": True,
            "error": "Статус выдачи изменился. Проверьте заказ и чат покупателя.",
        }
    delivery = claimed
    chat_id = delivery.get("chat_id")
    message_text = str(delivery.get("delivered_text") or "")

    if not chat_id:
        err = "Не найден chat_id покупателя"
        updated = await asyncio.to_thread(afk_service.mark_send_failed, delivery_id, err)
        return {
            "ok": False,
            "buyer_notified": False,
            "confirmed": False,
            "delivery": updated or delivery,
            "error": err,
        }

    if bridge is None or not bridge.is_connected:
        market_name = "Playerok" if market == "playerok" else "FunPay"
        err = f"{market_name} не подключён"
        updated = await asyncio.to_thread(afk_service.mark_send_failed, delivery_id, err)
        return {
            "ok": False,
            "buyer_notified": False,
            "confirmed": False,
            "delivery": updated or delivery,
            "error": err,
        }

    prod = res.get("product") or {}
    mode = str(delivery.get("mode") or prod.get("mode") or "shared").strip().lower()
    if mode == "shared":
        state = await asyncio.to_thread(afk_service.db.get_chat_reply_state, f"{market}:{chat_id}")
        last_seller = float(state.get("last_seller_reply_at") or 0.0) if state else 0.0
        recent_dialog = last_seller > 0 and (time.time() - last_seller) < 6 * 3600.0
        fp_lot = prod.get("funpay_lot") if isinstance(prod.get("funpay_lot"), dict) else {}
        has_native_fp_msg = market.startswith("funpay") and bool(str(fp_lot.get("payment_msg_ru") or "").strip())
        if recent_dialog or has_native_fp_msg:
            updated = await asyncio.to_thread(afk_service.mark_sent, delivery_id)
            return {
                "ok": True,
                "buyer_notified": False,
                "skipped_duplicate": True,
                "confirmed": False,
                "delivery": updated or delivery,
            }

    try:
        sent_ok = await bridge.send_chat_message(chat_id, message_text)
    except Exception as exc:
        sent_ok = False
        err = f"Ошибка отправки сообщения в чат ({type(exc).__name__})"
    else:
        err = str(getattr(bridge, "last_error", None) or "Ошибка отправки сообщения в чат")
    if not sent_ok:
        updated = await asyncio.to_thread(afk_service.mark_send_failed, delivery_id, err)
        return {
            "ok": False,
            "buyer_notified": False,
            "confirmed": False,
            "delivery": updated or delivery,
            "error": err,
        }

    updated = await asyncio.to_thread(afk_service.mark_sent, delivery_id)
    if not updated or updated.get("status") != "sent":
        return {
            "ok": False, "buyer_notified": True, "confirmed": False,
            "delivery": updated or delivery,
            "error": "После отправки сообщения статус заказа изменился. Проверьте заказ.",
        }
    should_confirm = (mode == "stock") or (prod.get("confirm_after_delivery") is True)
    confirmed = False
    raw_ref = str(delivery.get("external_ref") or "")
    if (
        should_confirm
        and market == "playerok"
        and config.playerok_auto_confirm
        and raw_ref.startswith("PLK-")
        and hasattr(bridge, "confirm_deal")
    ):
        try:
            confirmed = bool(await bridge.confirm_deal(raw_ref))
        except Exception as exc:
            logger.warning("Playerok confirmation failed for delivery %s (%s)", delivery_id, type(exc).__name__)

    return {
        "ok": True,
        "buyer_notified": True,
        "confirmed": confirmed,
        "delivery": updated or delivery,
    }


async def handle_afk_issue_message(
    *,
    db: OrderDB,
    config: Config,
    bridge: Any,
    marketplace: str,
    chat_id: str,
    buyer_name: str | None,
    msg_text: str,
    issue_reply_ts: dict[str, float],
    now_mono: float,
    cooldown_s: float = 1800.0,
) -> dict[str, Any]:
    if not config.afk_enabled or bridge is None or not bridge.is_connected:
        return {"replied": False, "delivery": None}

    norm = _normalize_issue_text(msg_text)
    if not norm or len(norm) > 500 or _RESOLVED_OR_NEGATED_RE.search(norm):
        return {"replied": False, "delivery": None}

    is_issue = is_account_issue_message(msg_text)
    is_twitch_help_q = bool(_TWITCH_HELP_RE.search(norm))
    is_dup_refund = bool(
        _DUPLICATE_OR_ACCIDENTAL_RE.search(norm)
        and not _ACTIVE_ISSUE_RE.search(norm)
    )
    if not is_issue and not is_twitch_help_q and not is_dup_refund:
        return {"replied": False, "delivery": None}

    recent_afk = await asyncio.to_thread(
        db.find_recent_afk_delivery,
        chat_id=chat_id,
        buyer_username=buyer_name,
        marketplace=marketplace,
    )
    if recent_afk is None:
        return {"replied": False, "delivery": None}

    alias = str(recent_afk.get("product_alias") or "").strip().lower()
    is_twitch_order = alias.startswith("twitch_")
    use_help = bool(
        is_twitch_order
        and is_twitch_help_q
        and not _TWITCH_HARD_COMPLAINT_RE.search(norm)
    )
    if not use_help and not is_issue and not is_dup_refund:
        return {"replied": False, "delivery": recent_afk}

    if use_help:
        kind = "help"
        reply_msg = format_twitch_post_purchase_help(recent_afk)
    elif is_dup_refund:
        kind = "dup_refund"
        reply_msg = format_afk_duplicate_reply(recent_afk)
    else:
        kind = "issue"
        reply_msg = format_afk_issue_video_reply(recent_afk)
    rate_key = f"{marketplace}:{chat_id}:{recent_afk['id']}:{kind}"
    if now_mono - issue_reply_ts.get(rate_key, -9999.0) < cooldown_s:
        return {"replied": False, "delivery": recent_afk, "is_help": use_help}
    prev_ts = issue_reply_ts.get(rate_key)
    issue_reply_ts[rate_key] = now_mono
    sent = bool(await bridge.send_chat_message(chat_id, reply_msg))
    if not sent:
        if prev_ts is not None:
            issue_reply_ts[rate_key] = prev_ts
        else:
            issue_reply_ts.pop(rate_key, None)
    return {
        "replied": sent,
        "delivery": recent_afk,
        "is_help": use_help,
        "reply_text": reply_msg if sent else "",
    }


async def maybe_reply_afk_issue(
    *,
    db: OrderDB,
    config: Config,
    bridge: Any,
    marketplace: str,
    chat_id: str,
    buyer_name: str | None,
    msg_text: str,
    issue_reply_ts: dict[str, float],
    now_mono: float,
    cooldown_s: float = 1800.0,
) -> bool:
    res = await handle_afk_issue_message(
        db=db,
        config=config,
        bridge=bridge,
        marketplace=marketplace,
        chat_id=chat_id,
        buyer_name=buyer_name,
        msg_text=msg_text,
        issue_reply_ts=issue_reply_ts,
        now_mono=now_mono,
        cooldown_s=cooldown_s,
    )
    return bool(res.get("replied"))


_PUBLISH_LOCKS: dict[str, asyncio.Lock] = {}
_PLAYEROK_PUBLISH_COOLDOWN = 120.0

_CODE_TRIGGER_RE = re.compile(
    r"(?:^|\s)(?:!код|!code|!per|/код|/code)\b|"
    r"\b(?:ввел|ввёл|готово|пришли\s+код|скинь\s+код|дай\s+код|жду\s+код|отправил\s+почт\w*|нажал\s+далее)\b|"
    r"^(?:код|code)[?!.\s]*$",
    re.IGNORECASE,
)
_CODE_STOP_RE = re.compile(
    r"\b(?:не\s*работа\w*|ошибк\w*|возврат\w*|отмен\w*|бан|замен\w*|вышел|выкинул\w*)\b",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://[^\s<>'\"]+", re.IGNORECASE)
_OTP_DASH_RE = re.compile(r"\b[A-Z0-9]{3,8}-[A-Z0-9]{3,8}\b")
_OTP_DIGITS_RE = re.compile(r"\b\d{4,8}\b")
_OTP_LABELED_RE = re.compile(r"(?:код|code|otp|пин|pin)\s*[:=\-]?\s*([A-Za-z0-9-]{4,16})", re.IGNORECASE)


def get_perplexity_relay_config(db: OrderDB) -> dict[str, Any]:
    raw = (db.get_setting("perplexity_relay_config") or "").strip()
    default: dict[str, Any] = {
        "enabled": False,
        "supplier_marketplace": "funpay",
        "supplier_chat_id": "",
        "supplier_command": "!per",
        "product_alias": "perplexity_pro_1m",
    }
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return default
        default.update(
            {
                "enabled": bool(parsed.get("enabled", False)),
                "supplier_marketplace": str(parsed.get("supplier_marketplace") or "funpay").strip() or "funpay",
                "supplier_chat_id": str(parsed.get("supplier_chat_id") or "").strip(),
                "supplier_command": str(parsed.get("supplier_command") or "!per").strip() or "!per",
                "product_alias": str(parsed.get("product_alias") or "perplexity_pro_1m").strip() or "perplexity_pro_1m",
            }
        )
        return default
    except Exception:
        return default


def set_perplexity_relay_config(
    db: OrderDB,
    *,
    enabled: bool,
    supplier_chat_id: str | None = None,
    supplier_command: str | None = None,
    supplier_marketplace: str | None = None,
    product_alias: str | None = None,
) -> dict[str, Any]:
    cur = get_perplexity_relay_config(db)
    cur["enabled"] = bool(enabled)
    if supplier_chat_id is not None:
        cur["supplier_chat_id"] = str(supplier_chat_id).strip()
    if supplier_command is not None and str(supplier_command).strip():
        cur["supplier_command"] = str(supplier_command).strip()
    if supplier_marketplace is not None and str(supplier_marketplace).strip():
        cur["supplier_marketplace"] = str(supplier_marketplace).strip()
    if product_alias is not None and str(product_alias).strip():
        cur["product_alias"] = str(product_alias).strip()
    db.set_setting("perplexity_relay_config", json.dumps(cur, ensure_ascii=False))
    return cur


def is_perplexity_code_trigger(text: str) -> bool:
    clean = " ".join(str(text or "").strip().split())
    if not clean or len(clean) > 120:
        return False
    if _CODE_STOP_RE.search(clean):
        return False
    return _CODE_TRIGGER_RE.search(clean) is not None


def parse_perplexity_code_reply(raw_text: str) -> dict[str, str]:
    """Parse supplier OTP code / sign-in link while stripping supplier identifiers."""
    raw = str(raw_text or "").strip()
    url_m = _URL_RE.search(raw)
    if url_m:
        url = url_m.group(0).rstrip(".,);")
        return {
            "kind": "link",
            "value": url,
            "buyer_text": (
                f"🔑 Ссылка для входа в Perplexity Pro:\n{url}\n\n"
                "Перейдите по ней в том же браузере и не нажимайте «Выйти из аккаунта»."
            ),
        }
    for pat in (_OTP_LABELED_RE, _OTP_DASH_RE, _OTP_DIGITS_RE):
        m = pat.search(raw)
        if m:
            code = m.group(1) if m.lastindex else m.group(0)
            return {
                "kind": "code",
                "value": code,
                "buyer_text": (
                    f"🔑 Ваш одноразовый код для входа в Perplexity: {code}\n"
                    "Введите его на сайте (не нажимайте «Выйти из аккаунта»)."
                ),
            }
    cleaned = re.sub(r"![a-z0-9_]+", "", raw, flags=re.IGNORECASE)
    cleaned = re.sub(r"@\S+", "", cleaned).strip()
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > 400:
        cleaned = cleaned[:397].rstrip() + "..."
    return {
        "kind": "text",
        "value": cleaned,
        "buyer_text": cleaned or "Проверяю код — если он ещё не пришёл, подождите 10 секунд и напишите !код ещё раз.",
    }


def check_perplexity_relay_eligible(
    *,
    db: OrderDB,
    marketplace: str,
    chat_id: str,
    buyer_name: str | None,
    msg_text: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return (relay_cfg, matching_afk_delivery) if this message should trigger supplier code relay."""
    cfg = get_perplexity_relay_config(db)
    if not cfg.get("enabled") or not cfg.get("supplier_chat_id"):
        return None, None
    if (
        str(marketplace) == str(cfg.get("supplier_marketplace"))
        and str(chat_id) == str(cfg.get("supplier_chat_id"))
    ):
        return None, None
    if not is_perplexity_code_trigger(msg_text):
        return None, None
    delivery = db.find_recent_afk_delivery(
        chat_id=chat_id,
        buyer_username=buyer_name,
        marketplace=marketplace,
    )
    if not delivery:
        return None, None
    if str(delivery.get("product_alias") or "") != str(cfg.get("product_alias")):
        return None, None
    if str(delivery.get("status") or "").lower() in ("refunded", "dry_run"):
        return None, None
    return cfg, delivery


def _extract_new_supplier_messages(
    before: list[dict[str, str]],
    after: list[dict[str, str]],
    *,
    supplier_command: str,
) -> list[str]:
    """Return new 'buyer' (counterparty) messages sent after our freshly posted supplier_command."""
    b_pairs = [(str(m.get("role") or ""), str(m.get("text") or "").strip()) for m in before]
    a_pairs = [(str(m.get("role") or ""), str(m.get("text") or "").strip()) for m in after]
    overlap = 0
    max_k = min(len(b_pairs), len(a_pairs))
    for k in range(max_k, 0, -1):
        if b_pairs[-k:] == a_pairs[:k]:
            overlap = k
            break
    tail = a_pairs[overlap:]
    cmd_norm = str(supplier_command or "").strip()
    seen_cmd = False
    replies: list[str] = []
    for role, txt in tail:
        if role == "seller" and txt == cmd_norm:
            seen_cmd = True
            replies.clear()
            continue
        if seen_cmd and role == "buyer" and txt:
            if txt.lower() in ("ок", "ok", "окей", "понял"):
                continue
            replies.append(txt)
    if not replies and tail and not seen_cmd:
        # Fallback if FunPay didn't echo our own command yet but supplier already answered
        for role, txt in tail:
            if role == "buyer" and txt and txt.lower() not in ("ок", "ok", "окей", "понял"):
                replies.append(txt)
    return replies


async def maybe_relay_perplexity_code(
    *,
    db: OrderDB,
    buyer_bridge: Any,
    supplier_bridge: Any,
    marketplace: str,
    chat_id: str,
    buyer_name: str | None,
    msg_text: str,
    relay_ts: dict[str, float] | None = None,
    cooldown_s: float = 15.0,
    poll_interval_s: float = 2.0,
    timeout_s: float = 30.0,
    send_wait_notice: bool = True,
) -> dict[str, Any]:
    """Relay a buyer's !код request to FunPay supplier (!per), parse the code, and forward it back."""
    cfg, delivery = await asyncio.to_thread(
        check_perplexity_relay_eligible,
        db=db,
        marketplace=marketplace,
        chat_id=chat_id,
        buyer_name=buyer_name,
        msg_text=msg_text,
    )
    if cfg is None or delivery is None:
        return {"handled": False}
    if buyer_bridge is None or not buyer_bridge.is_connected:
        return {"handled": True, "relayed": False, "error": "buyer_bridge_offline", "delivery": delivery}
    if supplier_bridge is None or not supplier_bridge.is_connected:
        return {"handled": True, "relayed": False, "error": "supplier_bridge_offline", "delivery": delivery}

    now = time.monotonic()
    rate_key = f"{marketplace}:{chat_id}:{delivery['id']}"
    prev_relay_ts: float | None = None
    if relay_ts is not None:
        last_at = relay_ts.get(rate_key, -9999.0)
        if (now - last_at) < cooldown_s:
            return {"handled": True, "relayed": False, "error": "cooldown", "delivery": delivery}
        prev_relay_ts = relay_ts.get(rate_key)
        relay_ts[rate_key] = now

    def _rollback_relay_ts() -> None:
        if relay_ts is None:
            return
        if prev_relay_ts is not None:
            relay_ts[rate_key] = prev_relay_ts
        else:
            relay_ts.pop(rate_key, None)

    supplier_chat_id = str(cfg["supplier_chat_id"])
    supplier_cmd = str(cfg["supplier_command"])
    hist_fn = getattr(supplier_bridge, "get_chat_history", None)
    before: list[dict[str, str]] = []
    if callable(hist_fn):
        try:
            before = list(await hist_fn(supplier_chat_id, limit=12) or [])
        except Exception:
            _rollback_relay_ts()
            return {"handled": True, "relayed": False, "error": "supplier_history_failed", "delivery": delivery}

    if send_wait_notice:
        await buyer_bridge.send_chat_message(
            chat_id,
            "⏳ Запрашиваю одноразовый код для входа, подождите 10–15 секунд...",
        )

    sent_cmd = await supplier_bridge.send_chat_message(supplier_chat_id, supplier_cmd)
    if not sent_cmd:
        _rollback_relay_ts()
        return {"handled": True, "relayed": False, "error": "supplier_send_failed", "delivery": delivery}
    if relay_ts is not None:
        relay_ts[rate_key] = time.monotonic()

    deadline = time.monotonic() + max(0.05, float(timeout_s))
    supplier_replies: list[str] = []
    while time.monotonic() < deadline:
        await asyncio.sleep(max(0.01, float(poll_interval_s)))
        if not callable(hist_fn):
            break
        try:
            after = list(await hist_fn(supplier_chat_id, limit=12) or [])
        except Exception:
            after = []
        supplier_replies = _extract_new_supplier_messages(
            before,
            after,
            supplier_command=supplier_cmd,
        )
        if supplier_replies:
            break

    if not supplier_replies:
        await buyer_bridge.send_chat_message(
            chat_id,
            "⏳ Код пока не пришёл от сервера — если вы только что ввели почту, подождите 7–10 секунд и напишите !код ещё раз (или сейчас отвечу вручную).",
        )
        return {"handled": True, "relayed": False, "error": "timeout", "delivery": delivery}

    combined_reply = "\n".join(supplier_replies)
    parsed = parse_perplexity_code_reply(combined_reply)
    ok_send = await buyer_bridge.send_chat_message(chat_id, parsed["buyer_text"])
    await asyncio.to_thread(db.record_chat_seller_reply, f"{marketplace}:{chat_id}")
    return {
        "handled": True,
        "relayed": bool(ok_send),
        "parsed": parsed,
        "supplier_reply": combined_reply,
        "delivery": delivery,
    }


async def auto_publish_afk_lot(
    *,
    alias: str,
    afk_service: AfkDeliveryService,
    funpay_bridge: Any | None = None,
    playerok_bridge: Any | None = None,
    stock_count: int | None = None,
    check_stock: bool = False,
) -> dict[str, Any]:
    """Enable an AFK stock product and publish/activate it on connected marketplaces."""
    lock = _PUBLISH_LOCKS.setdefault(alias, asyncio.Lock())
    async with lock:
        await asyncio.to_thread(afk_service.reload_products)
        prod = find_afk_product_by_alias(alias, afk_service.afk_products)
        if prod is None:
            return {"alias": alias, "ok": False, "error": f"Товар '{alias}' не найден"}
        if check_stock and prod.get("mode") == "stock":
            counts = await asyncio.to_thread(afk_service.db.count_afk_stock, alias)
            stock_count = counts.get(alias, 0)
            if stock_count <= 0:
                return {"alias": alias, "ok": False, "skipped": True}
        if prod.get("enabled") is False:
            await asyncio.to_thread(afk_service.set_enabled, alias, True)

        fp_res: dict[str, Any] = {"ok": False, "skipped": True}
        lot_fp = prod.get("funpay_lot") or {}
        want_native_fp = bool(lot_fp.get("auto_delivery"))
        if (
            funpay_bridge is not None
            and getattr(funpay_bridge, "is_connected", False)
            and hasattr(funpay_bridge, "publish_lot_by_alias")
            and int(lot_fp.get("node_id") or 0) > 0
        ):
            upload_rows: list[dict[str, Any]] = []
            pub_kwargs: dict[str, Any] = {"is_afk": True, "amount": stock_count}
            try:
                if want_native_fp:
                    sig = inspect.signature(funpay_bridge.publish_lot_by_alias)
                    if "secrets_lines" not in sig.parameters and not any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        raise TypeError("Native FunPay delivery requires secrets_lines")
                    upload_rows = await asyncio.to_thread(afk_service.db.reserve_funpay_stock, alias)
                    pub_kwargs["secrets_lines"] = [row["payload"] for row in upload_rows]
                fp_res = await funpay_bridge.publish_lot_by_alias(
                    alias, afk_service.afk_products, **pub_kwargs
                )
                if upload_rows and not fp_res.get("uncertain"):
                    await asyncio.to_thread(
                        afk_service.db.finish_funpay_upload,
                        [row["id"] for row in upload_rows],
                        success=bool(fp_res.get("ok")),
                    )
            except Exception as exc:
                # A timeout can follow a successful upload. Keep its rows reserved for reconciliation.
                fp_res = {"ok": False, "error": f"FunPay: {type(exc).__name__}"}
            if upload_rows and not fp_res.get("ok"):
                pending = await asyncio.to_thread(afk_service.db.count_pending_funpay_uploads, alias)
                if pending:
                    fp_res["error"] = f"Проверьте выдачу на FunPay. До сверки зарезервировано {pending} шт."

        plk_res: dict[str, Any] = {"ok": False, "skipped": True}
        if (
            prod.get("playerok_auto_publish", True) is not False
            and not (want_native_fp and prod.get("mode") == "stock")
            and playerok_bridge is not None
            and getattr(playerok_bridge, "is_connected", False)
            and hasattr(playerok_bridge, "publish_lot_by_alias")
            and isinstance(prod.get("playerok_lot"), dict)
            and time.monotonic() >= afk_service.playerok_publish_after.get(alias, 0.0)
        ):
            try:
                plk_res = await playerok_bridge.publish_lot_by_alias(
                    alias, afk_service.afk_products, is_afk=True
                )
            except Exception as exc:
                plk_res = {"ok": False, "uncertain": True, "error": f"Playerok: {type(exc).__name__}"}
            if plk_res.get("ok") or plk_res.get("uncertain"):
                afk_service.playerok_publish_after[alias] = time.monotonic() + _PLAYEROK_PUBLISH_COOLDOWN

        return {
            "alias": alias,
            "ok": bool(fp_res.get("ok") or plk_res.get("ok")),
            "funpay": fp_res,
            "playerok": plk_res,
        }


def format_auto_publish_status(pub_res: dict[str, Any]) -> str:
    alias = html.escape(str(pub_res.get("alias") or ""))
    fp = pub_res.get("funpay") or {}
    plk = pub_res.get("playerok") or {}
    parts: list[str] = []
    if fp.get("ok"):
        act = "обновлён" if fp.get("action") == "updated" else "опубликован"
        parts.append(f"FunPay: ✅ {act}")
    elif not fp.get("skipped"):
        parts.append(f"FunPay: ⚠️ {html.escape(str(fp.get('error') or 'ошибка'))}")
    if plk.get("ok"):
        st = "уже активен" if plk.get("already_active") else "опубликован"
        parts.append(f"Playerok: ✅ {st}")
    elif not plk.get("skipped"):
        parts.append(f"Playerok: ⚠️ {html.escape(str(plk.get('error') or 'ошибка'))}")
    if not parts:
        return f"📦 Товар <code>{alias}</code> включён в каталоге."
    return f"📢 <b>Автопубликация лота <code>{alias}</code>:</b> " + " | ".join(parts)


async def auto_hide_afk_lot(
    *,
    alias: str,
    afk_service: AfkDeliveryService,
    funpay_bridge: Any | None,
    marketplace: str = "funpay",
    playerok_bridge: Any | None = None,
    only_if_empty: bool = False,
) -> dict[str, Any]:
    """Disable an AFK product in catalog and deactivate its live offers on connected marketplaces."""
    lock = _PUBLISH_LOCKS.setdefault(alias, asyncio.Lock())
    async with lock:
        if only_if_empty:
            counts = await asyncio.to_thread(afk_service.db.count_afk_stock, alias)
            if counts.get(alias, 0) > 0:
                return {"alias": alias, "skipped": True}
        afk_service.playerok_publish_after.pop(alias, None)
        disabled_local = False
        prod = find_afk_product_by_alias(alias, afk_service.afk_products)
        if prod is not None and prod.get("enabled") is not False:
            await asyncio.to_thread(afk_service.set_enabled, alias, False)
            disabled_local = True

        fp_res: dict[str, Any] = {"ok": False}
        if funpay_bridge is not None and getattr(funpay_bridge, "is_connected", False):
            try:
                fp_res = await funpay_bridge.deactivate_lot_by_alias(
                    alias, afk_service.afk_products, is_afk=True,
                )
            except Exception as exc:
                fp_res = {"ok": False, "error": f"FunPay: {type(exc).__name__}"}
        plk_res: dict[str, Any] = {"ok": False}
        if (
            playerok_bridge is not None
            and getattr(playerok_bridge, "is_connected", False)
            and hasattr(playerok_bridge, "deactivate_lot_by_alias")
        ):
            try:
                plk_res = await playerok_bridge.deactivate_lot_by_alias(
                    alias, afk_service.afk_products, is_afk=True,
                )
            except Exception as exc:
                plk_res = {"ok": False, "error": f"Playerok: {type(exc).__name__}"}
        return {
            "alias": alias,
            "disabled_local": disabled_local,
            "funpay_hidden": bool(fp_res.get("ok")),
            "offer_id": fp_res.get("offer_id"),
            "not_found": bool(fp_res.get("not_found")),
            "error": fp_res.get("error"),
            "playerok_hidden": bool(plk_res.get("ok")),
            "playerok_item_id": plk_res.get("item_id"),
            "playerok_not_found": bool(plk_res.get("not_found")),
            "playerok_error": plk_res.get("error"),
        }


def format_auto_hide_status(hide_res: dict[str, Any], reason: str) -> str:
    if hide_res.get("skipped"):
        return "В наличии есть товар, лот остаётся активным."
    alias = html.escape(str(hide_res.get("alias") or ""))
    lines: list[str] = []
    if hide_res.get("funpay_hidden"):
        oid = hide_res.get("offer_id")
        lines.append(f"🛑 <b>Лот <code>{alias}</code> скрыт на FunPay</b> (offer_id={oid}; причина: {html.escape(reason)}).")
    elif hide_res.get("not_found"):
        lines.append(f"⏸ <b>Товар <code>{alias}</code> отключён в каталоге</b> (на FunPay активный лот не найден; причина: {html.escape(reason)}).")
    else:
        err = hide_res.get("error") or "FunPay не подключён"
        lines.append(f"⚠️ <b>Товар <code>{alias}</code> отключён в каталоге, но не скрыт на FunPay:</b> {html.escape(str(err))}")
    if hide_res.get("playerok_hidden"):
        lines.append(f"🛑 <b>Лот <code>{alias}</code> снят с продажи на Playerok</b> (id={html.escape(str(hide_res.get('playerok_item_id') or ''))}).")
    elif hide_res.get("playerok_error") and not hide_res.get("playerok_not_found"):
        lines.append(f"⚠️ <b>Playerok не скрыт:</b> {html.escape(str(hide_res.get('playerok_error')))}")
    return "\n".join(lines)


async def auto_republish_playerok_lot(
    *,
    alias: str,
    afk_service: AfkDeliveryService,
    playerok_bridge: Any | None,
    delay_s: float = 1.5,
) -> dict[str, Any]:
    """Re-publish a single-unit Playerok AFK listing after a sale if still active/stocked."""
    clean_alias = (alias or "").strip()
    if not clean_alias:
        return {"alias": clean_alias, "ok": False, "skipped": True}
    if (
        playerok_bridge is None
        or not getattr(playerok_bridge, "is_connected", False)
        or not hasattr(playerok_bridge, "publish_lot_by_alias")
    ):
        return {"alias": clean_alias, "ok": False, "skipped": True}

    lock = _PUBLISH_LOCKS.setdefault(clean_alias, asyncio.Lock())
    async with lock:
        if delay_s > 0:
            await asyncio.sleep(delay_s)
        await asyncio.to_thread(afk_service.reload_products)
        prod = find_afk_product_by_alias(clean_alias, afk_service.afk_products)
        if prod is None or prod.get("enabled") is False:
            return {"alias": clean_alias, "ok": False, "skipped": True}
        if (
            prod.get("playerok_auto_publish", True) is False
            or not isinstance(prod.get("playerok_lot"), dict)
        ):
            return {"alias": clean_alias, "ok": False, "skipped": True}
        if prod.get("mode") == "stock":
            if (prod.get("funpay_lot") or {}).get("auto_delivery"):
                return {"alias": clean_alias, "ok": False, "skipped": True}
            counts = await asyncio.to_thread(afk_service.db.count_afk_stock, clean_alias)
            if counts.get(clean_alias, 0) <= 0:
                return {"alias": clean_alias, "ok": False, "skipped": True}
        desired_prio = str(prod.get("playerok_republish_priority") or "free").strip().lower()
        req_prio = "premium" if desired_prio == "premium" else "free"
        try:
            res = await playerok_bridge.publish_lot_by_alias(
                clean_alias, afk_service.afk_products, is_afk=True, priority=req_prio,
            )
        except Exception as exc:
            res = {"ok": False, "uncertain": True, "error": f"Playerok: {type(exc).__name__}"}
        if (res.get("ok") or res.get("uncertain")) and hasattr(afk_service, "playerok_publish_after"):
            afk_service.playerok_publish_after[clean_alias] = time.monotonic() + _PLAYEROK_PUBLISH_COOLDOWN
        return {
            "alias": clean_alias,
            "ok": bool(res.get("ok")),
            "already_active": bool(res.get("already_active")),
            "item_id": res.get("item_id"),
            "priority": res.get("priority") or req_prio.upper(),
            "error": res.get("error"),
        }


def format_playerok_republish_status(res: dict[str, Any]) -> str:
    if res.get("skipped"):
        return ""
    alias = html.escape(str(res.get("alias") or ""))
    if res.get("ok"):
        if res.get("already_active"):
            return f"📢 <b>Playerok:</b> лот <code>{alias}</code> уже активен на витрине."
        iid = html.escape(str(res.get("item_id") or ""))
        prio = html.escape(str(res.get("priority") or "DEFAULT"))
        return (
            f"🔄 <b>Playerok:</b> лот <code>{alias}</code> автоматически перевыставлен "
            f"после покупки ({prio}, id={iid})."
        )
    err = html.escape(str(res.get("error") or "неизвестная ошибка"))
    return f"⚠️ <b>Playerok:</b> не удалось перевыставить лот <code>{alias}</code>: {err}"


UPSELL_DISCOUNT_PCT = 15

_GENERAL_GUIDE_UPSELL = (
    "Спасибо за заказ! Кстати, для покупателей этого товара действует скидка 15% на мои услуги под ключ:\n"
    "• Оформление профиля Steam (аватарка + витрина без обрезки)\n"
    "• Превью YouTube, аватарки, обложки и баннеры с ИИ (2–3 варианта)\n"
    "• Настройка Discord-сервера, Telegram/Discord-боты на Python\n"
    "Если что-то из этого актуально — просто напишите сюда задачу, обсудим детали и посчитаем со скидкой!"
)

_PACK_DESIGN_UPSELL = (
    "Спасибо за покупку! Если захочется единый стиль под ключ — сделаю для вас со скидкой 15%:\n"
    "• Персональную аватарку, баннер или обложку с ИИ (2–3 варианта на выбор)\n"
    "• Полное оформление профиля Steam (аватарка + витрина без обрезки)\n"
    "Напишите сюда пожелания по тематике — сразу покажу варианты!"
)

_UPSELL_OFFER_BY_ALIAS: dict[str, str] = {
    "steam_ready_pack": (
        "Спасибо за покупку гайда! Если не захочется подгонять размеры и анимацию вручную — "
        "могу сделать оформление профиля Steam под ключ (аватарка + витрина без обрезки, 2–3 варианта на выбор).\n"
        "Для покупателей гайда — скидка 15%! Если интересно, просто напишите сюда желаемый стиль или фон."
    ),
    "minecraft_ready_pack": (
        "Спасибо за покупку пака! Если понадобится помощь с вашим сервером Minecraft "
        "(настройка прав LuckPerms, меню DeluxeMenus, перевод плагинов, оптимизация TPS) — "
        "как покупателю пака сделаю работу со скидкой 15%. Просто напишите задачу в этот чат!"
    ),
    "roblox_ready_pack": (
        "Спасибо за покупку пака! Если понадобятся кастомные Luau-скрипты или доработка систем под ваш проект "
        "в Roblox Studio — как покупателю пака сделаю со скидкой 15%. Напишите сюда, если будет нужно!"
    ),
    "pack_avatars_bundle": _PACK_DESIGN_UPSELL,
    "pack_nicknames_fonts": _PACK_DESIGN_UPSELL,
    "guide_ping_boost": _GENERAL_GUIDE_UPSELL,
    "guide_fps_boost_pc": _GENERAL_GUIDE_UPSELL,
    "guide_free_games": _GENERAL_GUIDE_UPSELL,
    "guide_voice_changer": _GENERAL_GUIDE_UPSELL,
    "guide_recoil_aim": _GENERAL_GUIDE_UPSELL,
    "guide_mobile_opt": _GENERAL_GUIDE_UPSELL,
    "gamer_megapack_90": _GENERAL_GUIDE_UPSELL,
}

_TWITCH_DROPS_UPSELL = (
    "P.S. Если возникнут вопросы по входу через auth-token или привязке — смело пишите сюда.\n"
    "Также для покупателей Twitch Drops действует скидка 15% на оформление профиля Steam, "
    "аватарку/превью с ИИ или настройку Discord-сервера — обращайтесь в любое время!"
)


def get_afk_upsell_enabled(db: OrderDB) -> bool:
    raw = db.get_setting("afk_upsell_enabled")
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def set_afk_upsell_enabled(db: OrderDB, enabled: bool) -> bool:
    db.set_setting("afk_upsell_enabled", "1" if enabled else "0")
    return bool(enabled)


def format_afk_upsell_message(
    alias: str,
    *,
    buyer_username: str | None = None,
    sale_price_rub: float = 0.0,
) -> str:
    """Return a targeted post-purchase upsell text for eligible low-ticket AFK products."""
    del buyer_username, sale_price_rub
    clean_alias = str(alias or "").strip().lower()
    if not clean_alias:
        return ""
    if clean_alias in _UPSELL_OFFER_BY_ALIAS:
        return _UPSELL_OFFER_BY_ALIAS[clean_alias]
    if clean_alias.startswith("twitch_drops_"):
        return _TWITCH_DROPS_UPSELL
    return ""


async def maybe_send_afk_upsell(
    *,
    afk_res: dict[str, Any],
    bridge: Any,
    market: str,
    config: Config,
    db: OrderDB,
    upsell_sent_ts: dict[str, float],
    delivery_outcome: dict[str, Any] | None = None,
    now_mono: float | None = None,
    cooldown_s: float = 21600.0,
    delay_s: float = 1.5,
) -> dict[str, Any]:
    """Send a one-time non-spammy service upsell message after eligible AFK deliveries."""
    if not getattr(config, "afk_enabled", True) or getattr(config, "dry_run", False):
        return {"sent": False, "reason": "disabled_or_dry_run"}
    if afk_res.get("duplicate"):
        return {"sent": False, "reason": "duplicate"}

    delivery = afk_res.get("delivery") or {}
    prod = afk_res.get("product") or {}
    is_native_ignored = bool(
        afk_res.get("ignored")
        and str(delivery.get("error_text") or "").strip() == "FunPay native auto_delivery enabled"
    )
    if afk_res.get("ignored") and not is_native_ignored:
        return {"sent": False, "reason": "ignored"}
    if not is_native_ignored and not (delivery_outcome and delivery_outcome.get("ok")):
        return {"sent": False, "reason": "not_delivered"}

    if not await asyncio.to_thread(get_afk_upsell_enabled, db):
        return {"sent": False, "reason": "setting_disabled"}

    alias = str(delivery.get("product_alias") or prod.get("alias") or "").strip()
    upsell_text = format_afk_upsell_message(
        alias,
        buyer_username=delivery.get("buyer_username"),
        sale_price_rub=float(delivery.get("sale_price_rub") or 0.0),
    )
    if not upsell_text:
        return {"sent": False, "reason": "not_eligible"}

    chat_id = str(delivery.get("chat_id") or "").strip()
    if not chat_id or bridge is None or not getattr(bridge, "is_connected", False):
        return {"sent": False, "reason": "no_bridge_or_chat"}

    rate_key = f"{market}:{chat_id}"
    now = float(now_mono if now_mono is not None else time.monotonic())
    for k in [k for k, ts in upsell_sent_ts.items() if (now - ts) >= cooldown_s]:
        upsell_sent_ts.pop(k, None)

    prev_ts = upsell_sent_ts.get(rate_key)
    if prev_ts is not None and (now - prev_ts) < cooldown_s:
        return {"sent": False, "reason": "cooldown"}

    state = await asyncio.to_thread(db.get_chat_reply_state, rate_key)
    last_seller = float(state.get("last_seller_reply_at") or 0.0) if state else 0.0
    if last_seller > 0 and (time.time() - last_seller) < cooldown_s:
        return {"sent": False, "reason": "recent_seller_dialog"}

    # Reserve before async awaits to prevent concurrent orders in one chat from double-upselling.
    upsell_sent_ts[rate_key] = now
    try:
        if delay_s > 0:
            await asyncio.sleep(delay_s)
        sent_ok = bool(await bridge.send_chat_message(chat_id, upsell_text))
    except Exception as exc:
        if prev_ts is not None:
            upsell_sent_ts[rate_key] = prev_ts
        else:
            upsell_sent_ts.pop(rate_key, None)
        logger.warning("Ошибка отправки upsell в %s: %s", rate_key, exc)
        return {"sent": False, "reason": "send_error", "error": str(exc)}

    if not sent_ok:
        if prev_ts is not None:
            upsell_sent_ts[rate_key] = prev_ts
        else:
            upsell_sent_ts.pop(rate_key, None)
        return {"sent": False, "reason": "send_failed"}

    return {"sent": True, "alias": alias, "rate_key": rate_key}
