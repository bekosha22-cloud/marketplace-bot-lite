"""SQLite storage for idempotent order intents, pending semi-auto cards, and PnL history."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
from collections import Counter
from collections.abc import Iterator
from itertools import islice
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
import stock_guard
import finance_review

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "reseller.db"

_PENDING_MUTABLE_COLUMNS = {
    "chat_id",
    "buyer_username",
    "lot_description",
    "quantity",
    "sale_price_rub",
    "product_alias",
    "item_id",
    "item_name",
    "required_fields_json",
    "requirements_json",
    "player_name",
    "player_region",
    "unit_cost_usd",
    "net_payout_rub",
    "profit_rub",
    "roi_pct",
    "state",
    "tg_message_id",
    "last_error",
    "buyer_note",
    "s2t_order_id",
}

_AFK_DELIVERY_MUTABLE_COLUMNS = {
    "chat_id",
    "buyer_username",
    "lot_description",
    "product_alias",
    "product_name",
    "mode",
    "quantity",
    "sale_price_rub",
    "cost_rub",
    "net_payout_rub",
    "profit_rub",
    "delivered_text",
    "status",
    "error_text",
}

_TWITCH_ACCOUNT_MUTABLE_COLUMNS = {
    "username",
    "password",
    "email",
    "email_password",
    "auth_token",
    "twitch_user_id",
    "proxy",
    "status",
    "target_campaign_id",
    "active_campaign_id",
    "active_game",
    "active_channel",
    "minutes_watched",
    "campaign_minutes",
    "claimed_drops_json",
    "assigned_product_alias",
    "last_heartbeat_at",
    "last_error",
}

_TWITCH_CAMPAIGN_MUTABLE_COLUMNS = {
    "name",
    "game_id",
    "game_name",
    "game_slug",
    "status",
    "starts_at",
    "ends_at",
    "total_drops",
    "max_minutes",
    "drops_json",
    "allowed_channels_json",
    "farm_enabled",
    "product_alias",
    "auto_promote",
}


def parse_manual_budget(raw: str | None) -> float | None:
    text = (raw or "").strip().lower()
    if text in ("", "off", "none", "выкл", "false"):
        return None
    try:
        amount = float(text.replace(",", "."))
    except ValueError:
        return None
    return round(max(0.0, amount), 2) if math.isfinite(amount) else None


class OrderDB:
    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH):
        self.db_path = Path(db_path)
        self._transactions = threading.local()
        self._settings_lock = threading.Lock()
        self._settings_cache: dict[str, str | None] = {}
        self._settings_version: int = 0
        self._init_schema()

    @contextmanager
    def _connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        current = getattr(self._transactions, "connection", None)
        if current is not None:
            yield current
            return
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.row_factory = sqlite3.Row
        try:
            if immediate:
                conn.isolation_level = None
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    if conn.in_transaction:
                        conn.execute("COMMIT")
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            else:
                with conn:
                    yield conn
        finally:
            conn.close()

    @contextmanager
    def afk_transaction(self) -> Iterator[None]:
        """Share one write transaction across synchronous stock and delivery operations."""
        if getattr(self._transactions, "connection", None) is not None:
            raise RuntimeError("Nested delivery transaction")
        with self._connect(immediate=True) as conn:
            self._transactions.connection = conn
            try:
                yield
            finally:
                del self._transactions.connection

    def _migrate_orders_external_ref_if_needed(self, conn: sqlite3.Connection) -> None:
        has_legacy_unique = False
        for idx in conn.execute("PRAGMA index_list(orders)").fetchall():
            if not idx["unique"] or idx["name"] == "idx_orders_active_external_ref":
                continue
            cols = [
                info["name"]
                for info in conn.execute(f'PRAGMA index_info("{idx["name"]}")').fetchall()
            ]
            if cols == ["external_ref"]:
                has_legacy_unique = True
                break

        if not has_legacy_unique:
            return

        conn.execute(
            """
            CREATE TABLE orders_new (
                order_id TEXT PRIMARY KEY,
                external_ref TEXT,
                marketplace TEXT NOT NULL,
                item_id INTEGER NOT NULL,
                item_name TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                requirements_json TEXT NOT NULL,
                unit_cost_usd REAL NOT NULL,
                total_cost_usd REAL NOT NULL,
                usdt_rub_rate REAL NOT NULL,
                sale_price_rub REAL NOT NULL,
                net_payout_rub REAL NOT NULL,
                profit_rub REAL NOT NULL,
                status TEXT NOT NULL,
                player_name TEXT,
                raw_response_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO orders_new (
                order_id, external_ref, marketplace, item_id, item_name,
                quantity, requirements_json, unit_cost_usd, total_cost_usd,
                usdt_rub_rate, sale_price_rub, net_payout_rub, profit_rub,
                status, player_name, raw_response_json, created_at, updated_at
            )
            SELECT
                order_id, external_ref, marketplace, item_id, item_name,
                quantity, requirements_json, unit_cost_usd, total_cost_usd,
                usdt_rub_rate, sale_price_rub, net_payout_rub, profit_rub,
                status, player_name, raw_response_json, created_at, updated_at
            FROM orders
            """
        )
        conn.execute("DROP TABLE orders")
        conn.execute("ALTER TABLE orders_new RENAME TO orders")

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    external_ref TEXT,
                    marketplace TEXT NOT NULL,
                    item_id INTEGER NOT NULL,
                    item_name TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    requirements_json TEXT NOT NULL,
                    unit_cost_usd REAL NOT NULL,
                    total_cost_usd REAL NOT NULL,
                    usdt_rub_rate REAL NOT NULL,
                    sale_price_rub REAL NOT NULL,
                    net_payout_rub REAL NOT NULL,
                    profit_rub REAL NOT NULL,
                    status TEXT NOT NULL,
                    player_name TEXT,
                    raw_response_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._migrate_orders_external_ref_if_needed(conn)
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_active_external_ref
                ON orders (external_ref)
                WHERE external_ref IS NOT NULL
                  AND status NOT LIKE 'error:%'
                  AND status NOT IN ('failed', 'refunded')
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_orders_external_ref
                ON orders (external_ref)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    external_ref TEXT UNIQUE NOT NULL,
                    marketplace TEXT NOT NULL,
                    chat_id TEXT,
                    buyer_username TEXT,
                    lot_description TEXT NOT NULL,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    sale_price_rub REAL NOT NULL,
                    product_alias TEXT,
                    item_id INTEGER,
                    item_name TEXT,
                    required_fields_json TEXT NOT NULL DEFAULT '[]',
                    requirements_json TEXT NOT NULL DEFAULT '{}',
                    player_name TEXT,
                    player_region TEXT,
                    unit_cost_usd REAL,
                    net_payout_rub REAL,
                    profit_rub REAL,
                    roi_pct REAL,
                    state TEXT NOT NULL,
                    tg_message_id INTEGER,
                    last_error TEXT,
                    buyer_note TEXT,
                    s2t_order_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(pending_orders)").fetchall()
            }
            if "buyer_note" not in cols:
                conn.execute("ALTER TABLE pending_orders ADD COLUMN buyer_note TEXT")
            if "s2t_order_id" not in cols:
                conn.execute("ALTER TABLE pending_orders ADD COLUMN s2t_order_id TEXT")
            if "last_s2t_check_at" not in cols:
                conn.execute("ALTER TABLE pending_orders ADD COLUMN last_s2t_check_at TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS manual_budget_entries (
                    external_ref TEXT PRIMARY KEY,
                    cost_cents INTEGER NOT NULL CHECK (cost_cents > 0),
                    status TEXT NOT NULL CHECK (status IN ('deducted', 'blocked', 'closed')),
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS afk_stock_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_alias TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'available',
                    delivered_ref TEXT,
                    created_at TEXT NOT NULL,
                    delivered_at TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_afk_stock_alias_status
                ON afk_stock_items (product_alias, status, id)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS afk_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    external_ref TEXT UNIQUE NOT NULL,
                    marketplace TEXT NOT NULL,
                    chat_id TEXT,
                    buyer_username TEXT,
                    lot_description TEXT NOT NULL,
                    product_alias TEXT NOT NULL,
                    product_name TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    quantity INTEGER NOT NULL DEFAULT 1,
                    sale_price_rub REAL NOT NULL DEFAULT 0,
                    cost_rub REAL NOT NULL DEFAULT 0,
                    net_payout_rub REAL NOT NULL DEFAULT 0,
                    profit_rub REAL NOT NULL DEFAULT 0,
                    delivered_text TEXT,
                    status TEXT NOT NULL,
                    error_text TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            afk_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(afk_deliveries)").fetchall()
            }
            if "cost_rub" not in afk_cols:
                conn.execute(
                    "ALTER TABLE afk_deliveries ADD COLUMN cost_rub REAL NOT NULL DEFAULT 0"
                )
            if "net_payout_rub" not in afk_cols:
                conn.execute(
                    "ALTER TABLE afk_deliveries ADD COLUMN net_payout_rub REAL NOT NULL DEFAULT 0"
                )
            if "profit_rub" not in afk_cols:
                conn.execute(
                    "ALTER TABLE afk_deliveries ADD COLUMN profit_rub REAL NOT NULL DEFAULT 0"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_auto_replies (
                    rate_key TEXT PRIMARY KEY,
                    last_auto_reply_at REAL NOT NULL DEFAULT 0,
                    last_seller_reply_at REAL NOT NULL DEFAULT 0,
                    last_purchase_at REAL NOT NULL DEFAULT 0,
                    last_topic TEXT,
                    auto_reply_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            car_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(chat_auto_replies)").fetchall()
            }
            if "last_purchase_at" not in car_cols:
                conn.execute(
                    "ALTER TABLE chat_auto_replies ADD COLUMN last_purchase_at REAL NOT NULL DEFAULT 0"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS confirm_reminders (
                    external_ref TEXT PRIMARY KEY,
                    marketplace TEXT NOT NULL,
                    chat_id TEXT,
                    reminder_count INTEGER NOT NULL DEFAULT 0,
                    last_reminded_at REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active',
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_status_created ON orders (status, created_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_orders_state ON pending_orders (state, updated_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_orders_chat_id ON pending_orders (chat_id, id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_afk_deliveries_chat_id ON afk_deliveries (chat_id, id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_confirm_reminders_status ON confirm_reminders (status, marketplace)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS twitch_accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    password TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    email_password TEXT NOT NULL DEFAULT '',
                    auth_token TEXT NOT NULL,
                    twitch_user_id TEXT NOT NULL DEFAULT '',
                    proxy TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'idle',
                    target_campaign_id TEXT NOT NULL DEFAULT '',
                    active_campaign_id TEXT NOT NULL DEFAULT '',
                    active_game TEXT NOT NULL DEFAULT '',
                    active_channel TEXT NOT NULL DEFAULT '',
                    minutes_watched INTEGER NOT NULL DEFAULT 0,
                    campaign_minutes INTEGER NOT NULL DEFAULT 0,
                    claimed_drops_json TEXT NOT NULL DEFAULT '[]',
                    assigned_product_alias TEXT NOT NULL DEFAULT '',
                    last_heartbeat_at TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_twitch_accounts_status
                ON twitch_accounts (status, id)
                """
            )
            twitch_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(twitch_accounts)").fetchall()
            }
            if "login_verified_at" not in twitch_cols:
                conn.execute("ALTER TABLE twitch_accounts ADD COLUMN login_verified_at TEXT")
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS twitch_reset_login_check
                AFTER UPDATE OF username,password,auth_token,twitch_user_id,email,status ON twitch_accounts
                WHEN NEW.login_verified_at IS NOT NULL AND (
                    NEW.username IS NOT OLD.username OR NEW.password IS NOT OLD.password
                    OR NEW.auth_token IS NOT OLD.auth_token OR NEW.email IS NOT OLD.email
                    OR (OLD.twitch_user_id != '' AND OLD.twitch_user_id IS NOT NEW.twitch_user_id)
                    OR NEW.status IN ('bad_token','banned','promoted'))
                BEGIN
                    UPDATE twitch_accounts SET login_verified_at=NULL WHERE id=NEW.id;
                END
            """)
            if "campaign_minutes" not in twitch_cols:
                conn.execute(
                    "ALTER TABLE twitch_accounts ADD COLUMN campaign_minutes INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS twitch_campaigns (
                    campaign_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    game_id TEXT NOT NULL DEFAULT '',
                    game_name TEXT NOT NULL DEFAULT '',
                    game_slug TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    starts_at TEXT NOT NULL DEFAULT '',
                    ends_at TEXT NOT NULL DEFAULT '',
                    total_drops INTEGER NOT NULL DEFAULT 0,
                    max_minutes INTEGER NOT NULL DEFAULT 0,
                    drops_json TEXT NOT NULL DEFAULT '[]',
                    allowed_channels_json TEXT NOT NULL DEFAULT '[]',
                    farm_enabled INTEGER NOT NULL DEFAULT 0,
                    product_alias TEXT NOT NULL DEFAULT '',
                    auto_promote INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS twitch_proxies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    proxy_url TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'active',
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )

    @staticmethod
    def _decode_pending(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        try:
            data["required_fields"] = json.loads(data.get("required_fields_json") or "[]")
        except json.JSONDecodeError:
            data["required_fields"] = []
        try:
            data["requirements"] = json.loads(data.get("requirements_json") or "{}")
        except json.JSONDecodeError:
            data["requirements"] = {}
        return data

    def find_active_by_external_ref(self, external_ref: str) -> dict[str, Any] | None:
        if not external_ref:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM orders
                WHERE external_ref = ?
                  AND status NOT LIKE 'error:%'
                  AND status NOT IN ('failed', 'refunded')
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (external_ref,),
            ).fetchone()
            return dict(row) if row else None

    def find_by_external_ref(self, external_ref: str) -> dict[str, Any] | None:
        if not external_ref:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM orders
                WHERE external_ref = ?
                ORDER BY
                    CASE
                        WHEN status NOT LIKE 'error:%' AND status NOT IN ('failed', 'refunded') THEN 0
                        ELSE 1
                    END,
                    created_at DESC,
                    rowid DESC
                LIMIT 1
                """,
                (external_ref,),
            ).fetchone()
            return dict(row) if row else None

    def list_legacy_s2t_errors(
        self, limit: int = 10, *, order_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT order_id, external_ref, status
                FROM orders
                WHERE item_id > 0 AND length(order_id) = 36
                  AND (status IN ('error:TIMEOUT', 'error:NETWORK_ERROR',
                                  'error:INVALID_JSON', 'error:RUNTIME_ERROR', 'error:HTTP_408')
                       OR status GLOB 'error:HTTP_5[0-9][0-9]')
                  AND (? IS NULL OR order_id = ?)
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (order_id, order_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_intent(
        self,
        *,
        order_id: str,
        external_ref: str | None,
        marketplace: str,
        item_id: int,
        item_name: str,
        quantity: int,
        requirements: dict[str, str],
        unit_cost_usd: float,
        usdt_rub_rate: float,
        sale_price_rub: float,
        net_payout_rub: float,
        profit_rub: float,
        player_name: str | None = None,
        pending_id: int | None = None,
    ) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            if pending_id is not None:
                claimed = conn.execute(
                    """
                    UPDATE pending_orders
                    SET state = 'processing', s2t_order_id = ?, last_s2t_check_at = NULL,
                        last_error = NULL, updated_at = ?
                    WHERE id = ? AND external_ref = ? AND state IN ('ready', 'error')
                      AND NOT EXISTS (
                        SELECT 1 FROM orders WHERE external_ref = pending_orders.external_ref
                        AND status NOT LIKE 'error:%' AND status NOT IN ('failed', 'refunded')
                      )
                    """,
                    (order_id, now, pending_id, external_ref),
                )
                if not claimed.rowcount:
                    return False
            conn.execute(
                """
                INSERT INTO orders (
                    order_id, external_ref, marketplace, item_id, item_name,
                    quantity, requirements_json, unit_cost_usd, total_cost_usd,
                    usdt_rub_rate, sale_price_rub, net_payout_rub, profit_rub,
                    status, player_name, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'intent', ?, ?, ?)
                """,
                (
                    order_id,
                    external_ref,
                    marketplace,
                    item_id,
                    item_name,
                    quantity,
                    json.dumps(requirements, ensure_ascii=False),
                    unit_cost_usd,
                    unit_cost_usd * quantity,
                    usdt_rub_rate,
                    sale_price_rub,
                    net_payout_rub,
                    profit_rub,
                    player_name,
                    now,
                    now,
                ),
            )
        return True

    def record_s2t_check(
        self, pending_id: int, order_id: str, *, last_error: str | None
    ) -> dict[str, Any] | None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE pending_orders
                SET last_s2t_check_at = ?, last_error = ?, updated_at = ?
                WHERE id = ? AND s2t_order_id = ? AND state = 'processing'
                """,
                (now, last_error, now, pending_id, order_id),
            )
            return self._decode_pending(
                conn.execute("SELECT * FROM pending_orders WHERE id = ?", (pending_id,)).fetchone()
            )

    def update_status(
        self,
        order_id: str,
        status: str,
        raw_response: dict[str, Any] | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE orders
                SET status = ?, raw_response_json = ?, updated_at = ?
                WHERE order_id = ?
                """,
                (
                    status,
                    json.dumps(raw_response, ensure_ascii=False) if raw_response else None,
                    now,
                    order_id,
                ),
            )

    def mark_order_refunded_by_ref(self, external_ref: str) -> dict[str, Any] | None:
        """Mark active/completed orders for external_ref as refunded."""
        if not external_ref:
            return None
        now = datetime.now(timezone.utc).isoformat()
        with self._connect(immediate=True) as conn:
            row = conn.execute(
                """
                SELECT order_id FROM orders
                WHERE external_ref = ?
                  AND status NOT LIKE 'error:%'
                  AND status NOT IN ('failed', 'refunded')
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (external_ref,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                """
                UPDATE orders
                SET status = 'refunded', updated_at = ?
                WHERE external_ref = ?
                  AND status NOT LIKE 'error:%'
                  AND status NOT IN ('failed', 'refunded')
                """,
                (now, external_ref),
            )
            updated = conn.execute(
                "SELECT * FROM orders WHERE order_id = ?",
                (row["order_id"],),
            ).fetchone()
            return dict(updated) if updated else None

    def recent_orders(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM orders ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def recent_financial_events(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return merged recent orders and completed/refunded AFK deliveries sorted by date."""
        lim = max(1, int(limit))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    'order' AS source,
                    order_id AS ref_id,
                    external_ref,
                    marketplace,
                    item_name,
                    quantity,
                    total_cost_usd,
                    ROUND(total_cost_usd * usdt_rub_rate, 2) AS cost_rub,
                    sale_price_rub,
                    net_payout_rub,
                    profit_rub,
                    status,
                    created_at
                FROM orders
                UNION ALL
                SELECT
                    'afk' AS source,
                    CAST(id AS TEXT) AS ref_id,
                    external_ref,
                    marketplace,
                    COALESCE(NULLIF(product_name, ''), product_alias) AS item_name,
                    quantity,
                    0.0 AS total_cost_usd,
                    cost_rub,
                    sale_price_rub,
                    net_payout_rub,
                    profit_rub,
                    CASE
                        WHEN status = 'ignored' AND error_text = 'FunPay native auto_delivery enabled'
                        THEN 'afk_native'
                        ELSE 'afk_' || status
                    END AS status,
                    created_at
                FROM afk_deliveries
                WHERE status IN ('sent', 'refunded')
                   OR (status = 'ignored' AND error_text = 'FunPay native auto_delivery enabled')
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
            return [dict(r) for r in rows]

    def summary(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_orders,
                    COALESCE(SUM(CASE WHEN status IN ('completed', 'manual_completed') THEN total_cost_usd ELSE 0 END), 0) AS spent_usd,
                    COALESCE(SUM(CASE WHEN status IN ('completed', 'manual_completed') THEN sale_price_rub ELSE 0 END), 0) AS gross_rub,
                    COALESCE(SUM(CASE WHEN status IN ('completed', 'manual_completed') THEN net_payout_rub ELSE 0 END), 0) AS orders_net_payout_rub,
                    COALESCE(SUM(CASE WHEN status IN ('completed', 'manual_completed') THEN profit_rub ELSE 0 END), 0) AS net_profit_rub
                FROM orders
                """
            ).fetchone()
        base = dict(row) if row else {}
        st = self.stats_summary("all")
        base.update(
            {
                "total_sales_count": st["total_sales_count"],
                "total_sales_rub": st["total_sales_rub"],
                "total_net_payout_rub": st["total_net_payout_rub"],
                "total_cost_rub": st["total_cost_rub"],
                "total_spent_usd": st["total_spent_usd"],
                "total_profit_rub": st["total_profit_rub"],
                "afk_sales_count": st["afk_bot_count"] + st["afk_native_count"],
                "afk_sales_rub": st["afk_bot_rub"] + st["afk_native_rub"],
                "afk_cost_rub": st["afk_bot_cost_rub"] + st["afk_native_cost_rub"],
                "afk_net_payout_rub": st["afk_bot_net_rub"] + st["afk_native_net_rub"],
                "afk_profit_rub": st["afk_bot_profit_rub"] + st["afk_native_profit_rub"],
                "manual_count": st["manual_count"],
                "manual_rub": st["manual_rub"],
                "manual_profit_rub": st["manual_profit_rub"],
                "s2t_count": st["s2t_count"],
                "s2t_rub": st["s2t_rub"],
                "s2t_profit_rub": st["s2t_profit_rub"],
                "refunded_count": st["refunded_count"],
                "refunded_rub": st["refunded_rub"],
                "by_marketplace": st["by_marketplace"],
            }
        )
        return base

    def stats_summary(self, period: str = "all") -> dict[str, Any]:
        """Return unified sales statistics across AFK deliveries and manual/S2T orders."""
        norm_period = period if period in ("today", "7d", "30d", "all") else "all"
        cutoff_iso: str | None = None
        if norm_period == "today":
            local_midnight = (
                datetime.now()
                .astimezone()
                .replace(hour=0, minute=0, second=0, microsecond=0)
            )
            cutoff_iso = local_midnight.astimezone(timezone.utc).isoformat()
        elif norm_period == "7d":
            cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        elif norm_period == "30d":
            cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()

        where_clause = "WHERE created_at >= ?" if cutoff_iso else ""
        params: tuple[Any, ...] = (cutoff_iso,) if cutoff_iso else ()

        with self._connect() as conn:
            review = finance_review.review(conn, cutoff_iso)
            afk_row = conn.execute(
                f"""
                SELECT
                    COALESCE(SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END), 0) AS afk_bot_count,
                    COALESCE(SUM(CASE WHEN status = 'sent' THEN sale_price_rub ELSE 0 END), 0) AS afk_bot_rub,
                    COALESCE(SUM(CASE WHEN status = 'sent' THEN cost_rub ELSE 0 END), 0) AS afk_bot_cost_rub,
                    COALESCE(SUM(CASE WHEN status = 'sent' THEN net_payout_rub ELSE 0 END), 0) AS afk_bot_net_rub,
                    COALESCE(SUM(CASE WHEN status = 'sent' THEN profit_rub ELSE 0 END), 0) AS afk_bot_profit_rub,
                    COALESCE(SUM(CASE WHEN status = 'ignored' AND error_text = 'FunPay native auto_delivery enabled' THEN 1 ELSE 0 END), 0) AS afk_native_count,
                    COALESCE(SUM(CASE WHEN status = 'ignored' AND error_text = 'FunPay native auto_delivery enabled' THEN sale_price_rub ELSE 0 END), 0) AS afk_native_rub,
                    COALESCE(SUM(CASE WHEN status = 'ignored' AND error_text = 'FunPay native auto_delivery enabled' THEN cost_rub ELSE 0 END), 0) AS afk_native_cost_rub,
                    COALESCE(SUM(CASE WHEN status = 'ignored' AND error_text = 'FunPay native auto_delivery enabled' THEN net_payout_rub ELSE 0 END), 0) AS afk_native_net_rub,
                    COALESCE(SUM(CASE WHEN status = 'ignored' AND error_text = 'FunPay native auto_delivery enabled' THEN profit_rub ELSE 0 END), 0) AS afk_native_profit_rub,
                    COALESCE(SUM(CASE WHEN status = 'refunded' THEN 1 ELSE 0 END), 0) AS afk_refunded_count,
                    COALESCE(SUM(CASE WHEN status = 'refunded' THEN sale_price_rub ELSE 0 END), 0) AS afk_refunded_rub,
                    COALESCE(SUM(CASE WHEN status IN ('out_of_stock', 'error', 'send_failed') THEN 1 ELSE 0 END), 0) AS afk_error_count
                FROM afk_deliveries
                {where_clause}
                """,
                params,
            ).fetchone()

            ord_row = conn.execute(
                f"""
                SELECT
                    COALESCE(SUM(CASE WHEN status = 'manual_completed' THEN 1 ELSE 0 END), 0) AS manual_count,
                    COALESCE(SUM(CASE WHEN status = 'manual_completed' THEN sale_price_rub ELSE 0 END), 0) AS manual_rub,
                    COALESCE(SUM(CASE WHEN status = 'manual_completed' THEN total_cost_usd ELSE 0 END), 0) AS manual_spent_usd,
                    COALESCE(SUM(CASE WHEN status = 'manual_completed' THEN total_cost_usd * usdt_rub_rate ELSE 0 END), 0) AS manual_cost_rub,
                    COALESCE(SUM(CASE WHEN status = 'manual_completed' THEN net_payout_rub ELSE 0 END), 0) AS manual_net_rub,
                    COALESCE(SUM(CASE WHEN status = 'manual_completed' THEN profit_rub ELSE 0 END), 0) AS manual_profit_rub,
                    COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0) AS s2t_count,
                    COALESCE(SUM(CASE WHEN status = 'completed' THEN sale_price_rub ELSE 0 END), 0) AS s2t_rub,
                    COALESCE(SUM(CASE WHEN status = 'completed' THEN total_cost_usd ELSE 0 END), 0) AS s2t_spent_usd,
                    COALESCE(SUM(CASE WHEN status = 'completed' THEN total_cost_usd * usdt_rub_rate ELSE 0 END), 0) AS s2t_cost_rub,
                    COALESCE(SUM(CASE WHEN status = 'completed' THEN net_payout_rub ELSE 0 END), 0) AS s2t_net_rub,
                    COALESCE(SUM(CASE WHEN status = 'completed' THEN profit_rub ELSE 0 END), 0) AS s2t_profit_rub,
                    COALESCE(SUM(CASE WHEN status = 'refunded' THEN 1 ELSE 0 END), 0) AS orders_refunded_count,
                    COALESCE(SUM(CASE WHEN status = 'refunded' THEN sale_price_rub ELSE 0 END), 0) AS orders_refunded_rub
                FROM orders
                {where_clause}
                """,
                params,
            ).fetchone()

            pending_row = conn.execute(
                """
                SELECT COUNT(*) AS active_pending_count
                FROM pending_orders
                WHERE state NOT IN ('completed', 'cancelled')
                """
            ).fetchone()

            afk_top_where = (
                "(status = 'sent' OR (status = 'ignored' AND error_text = 'FunPay native auto_delivery enabled'))"
                + (" AND created_at >= ?" if cutoff_iso else "")
            )
            afk_top = conn.execute(
                f"""
                SELECT COALESCE(NULLIF(product_name, ''), product_alias) AS name,
                       COUNT(*) AS cnt,
                       COALESCE(SUM(sale_price_rub), 0) AS rub,
                       COALESCE(SUM(profit_rub), 0) AS profit_rub
                FROM afk_deliveries
                WHERE {afk_top_where}
                GROUP BY name
                """,
                params,
            ).fetchall()

            ord_top_where = "status IN ('completed', 'manual_completed')" + (
                " AND created_at >= ?" if cutoff_iso else ""
            )
            ord_top = conn.execute(
                f"""
                SELECT item_name AS name,
                       COUNT(*) AS cnt,
                       COALESCE(SUM(sale_price_rub), 0) AS rub,
                       COALESCE(SUM(profit_rub), 0) AS profit_rub
                FROM orders
                WHERE {ord_top_where}
                GROUP BY name
                """,
                params,
            ).fetchall()

            afk_mkt_rows = conn.execute(
                f"""
                SELECT marketplace,
                       COUNT(*) AS cnt,
                       COALESCE(SUM(sale_price_rub), 0) AS gross_rub,
                       COALESCE(SUM(net_payout_rub), 0) AS net_rub,
                       COALESCE(SUM(cost_rub), 0) AS cost_rub,
                       COALESCE(SUM(profit_rub), 0) AS profit_rub
                FROM afk_deliveries
                WHERE {afk_top_where}
                GROUP BY marketplace
                """,
                params,
            ).fetchall()

            ord_mkt_rows = conn.execute(
                f"""
                SELECT marketplace,
                       COUNT(*) AS cnt,
                       COALESCE(SUM(sale_price_rub), 0) AS gross_rub,
                       COALESCE(SUM(net_payout_rub), 0) AS net_rub,
                       COALESCE(SUM(total_cost_usd * usdt_rub_rate), 0) AS cost_rub,
                       COALESCE(SUM(profit_rub), 0) AS profit_rub
                FROM orders
                WHERE {ord_top_where}
                GROUP BY marketplace
                """,
                params,
            ).fetchall()

        merged_top: dict[str, dict[str, Any]] = {}
        for row in list(afk_top) + list(ord_top):
            name = str(row["name"] or "Товар")
            entry = merged_top.setdefault(
                name, {"name": name, "count": 0, "rub": 0.0, "profit_rub": 0.0}
            )
            entry["count"] += int(row["cnt"] or 0)
            entry["rub"] += float(row["rub"] or 0.0)
            entry["profit_rub"] += float(row["profit_rub"] or 0.0)
        top_products = sorted(
            merged_top.values(),
            key=lambda item: (-item["count"], -item["rub"], item["name"]),
        )[:5]

        by_marketplace: dict[str, dict[str, Any]] = {}
        for row in list(afk_mkt_rows) + list(ord_mkt_rows):
            raw_mkt = str(row["marketplace"] or "funpay").strip().lower()
            norm_mkt = "playerok" if raw_mkt.startswith("playerok") else "funpay"
            bucket = by_marketplace.setdefault(
                norm_mkt,
                {
                    "count": 0,
                    "gross_rub": 0.0,
                    "net_payout_rub": 0.0,
                    "cost_rub": 0.0,
                    "profit_rub": 0.0,
                },
            )
            bucket["count"] += int(row["cnt"] or 0)
            bucket["gross_rub"] += float(row["gross_rub"] or 0.0)
            bucket["net_payout_rub"] += float(row["net_rub"] or 0.0)
            bucket["cost_rub"] += float(row["cost_rub"] or 0.0)
            bucket["profit_rub"] += float(row["profit_rub"] or 0.0)

        afk_d = dict(afk_row) if afk_row else {}
        ord_d = dict(ord_row) if ord_row else {}
        afk_bot_count = int(afk_d.get("afk_bot_count") or 0)
        afk_bot_rub = float(afk_d.get("afk_bot_rub") or 0.0)
        afk_bot_cost_rub = float(afk_d.get("afk_bot_cost_rub") or 0.0)
        afk_bot_net_rub = float(afk_d.get("afk_bot_net_rub") or 0.0)
        afk_bot_profit_rub = float(afk_d.get("afk_bot_profit_rub") or 0.0)
        afk_native_count = int(afk_d.get("afk_native_count") or 0)
        afk_native_rub = float(afk_d.get("afk_native_rub") or 0.0)
        afk_native_cost_rub = float(afk_d.get("afk_native_cost_rub") or 0.0)
        afk_native_net_rub = float(afk_d.get("afk_native_net_rub") or 0.0)
        afk_native_profit_rub = float(afk_d.get("afk_native_profit_rub") or 0.0)
        afk_refunded_count = int(afk_d.get("afk_refunded_count") or 0)
        afk_refunded_rub = float(afk_d.get("afk_refunded_rub") or 0.0)
        afk_error_count = int(afk_d.get("afk_error_count") or 0)
        manual_count = int(ord_d.get("manual_count") or 0)
        manual_rub = float(ord_d.get("manual_rub") or 0.0)
        manual_spent_usd = float(ord_d.get("manual_spent_usd") or 0.0)
        manual_cost_rub = float(ord_d.get("manual_cost_rub") or 0.0)
        manual_net_rub = float(ord_d.get("manual_net_rub") or 0.0)
        manual_profit_rub = float(ord_d.get("manual_profit_rub") or 0.0)
        s2t_count = int(ord_d.get("s2t_count") or 0)
        s2t_rub = float(ord_d.get("s2t_rub") or 0.0)
        s2t_spent_usd = float(ord_d.get("s2t_spent_usd") or 0.0)
        s2t_cost_rub = float(ord_d.get("s2t_cost_rub") or 0.0)
        s2t_net_rub = float(ord_d.get("s2t_net_rub") or 0.0)
        s2t_profit_rub = float(ord_d.get("s2t_profit_rub") or 0.0)
        orders_refunded_count = int(ord_d.get("orders_refunded_count") or 0)
        orders_refunded_rub = float(ord_d.get("orders_refunded_rub") or 0.0)
        active_pending_count = int(pending_row["active_pending_count"] or 0) if pending_row else 0

        total_sales_count = afk_bot_count + afk_native_count + manual_count + s2t_count
        total_sales_rub = afk_bot_rub + afk_native_rub + manual_rub + s2t_rub
        total_net_payout_rub = afk_bot_net_rub + afk_native_net_rub + manual_net_rub + s2t_net_rub
        total_cost_rub = afk_bot_cost_rub + afk_native_cost_rub + manual_cost_rub + s2t_cost_rub
        total_spent_usd = manual_spent_usd + s2t_spent_usd
        total_profit_rub = (
            afk_bot_profit_rub + afk_native_profit_rub + manual_profit_rub + s2t_profit_rub
        )

        return {
            "period": norm_period,
            "review": review,
            "afk_bot_count": afk_bot_count,
            "afk_bot_rub": afk_bot_rub,
            "afk_bot_cost_rub": afk_bot_cost_rub,
            "afk_bot_net_rub": afk_bot_net_rub,
            "afk_bot_profit_rub": afk_bot_profit_rub,
            "afk_native_count": afk_native_count,
            "afk_native_rub": afk_native_rub,
            "afk_native_cost_rub": afk_native_cost_rub,
            "afk_native_net_rub": afk_native_net_rub,
            "afk_native_profit_rub": afk_native_profit_rub,
            "afk_refunded_count": afk_refunded_count,
            "afk_refunded_rub": afk_refunded_rub,
            "afk_error_count": afk_error_count,
            "manual_count": manual_count,
            "manual_rub": manual_rub,
            "manual_spent_usd": manual_spent_usd,
            "manual_cost_rub": manual_cost_rub,
            "manual_net_rub": manual_net_rub,
            "manual_profit_rub": manual_profit_rub,
            "s2t_count": s2t_count,
            "s2t_rub": s2t_rub,
            "s2t_spent_usd": s2t_spent_usd,
            "s2t_cost_rub": s2t_cost_rub,
            "s2t_net_rub": s2t_net_rub,
            "s2t_profit_rub": s2t_profit_rub,
            "orders_refunded_count": orders_refunded_count,
            "orders_refunded_rub": orders_refunded_rub,
            "refunded_count": afk_refunded_count + orders_refunded_count,
            "refunded_rub": afk_refunded_rub + orders_refunded_rub,
            "active_pending_count": active_pending_count,
            "total_sales_count": total_sales_count,
            "total_sales_rub": total_sales_rub,
            "total_net_payout_rub": total_net_payout_rub,
            "total_cost_rub": total_cost_rub,
            "total_spent_usd": total_spent_usd,
            "total_profit_rub": total_profit_rub,
            "by_marketplace": by_marketplace,
            "top_products": top_products,
        }

    def create_or_get_pending(
        self,
        *,
        external_ref: str,
        marketplace: str,
        chat_id: str | None,
        buyer_username: str | None,
        lot_description: str,
        sale_price_rub: float,
        quantity: int = 1,
        product_alias: str | None = None,
        item_id: int | None = None,
        item_name: str | None = None,
        required_fields: list[str] | None = None,
        state: str = "awaiting_id",
    ) -> tuple[dict[str, Any], bool]:
        now = datetime.now(timezone.utc).isoformat()
        req_fields_json = json.dumps(required_fields or [], ensure_ascii=False)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO pending_orders (
                    external_ref, marketplace, chat_id, buyer_username, lot_description,
                    quantity, sale_price_rub, product_alias, item_id, item_name,
                    required_fields_json, requirements_json, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?)
                """,
                (
                    external_ref,
                    marketplace,
                    chat_id,
                    buyer_username,
                    lot_description,
                    quantity,
                    sale_price_rub,
                    product_alias,
                    item_id,
                    item_name,
                    req_fields_json,
                    state,
                    now,
                    now,
                ),
            )
            created = cur.rowcount == 1
            row = conn.execute(
                "SELECT * FROM pending_orders WHERE external_ref = ?", (external_ref,)
            ).fetchone()
        decoded = self._decode_pending(row)
        assert decoded is not None
        return decoded, created

    def get_pending(self, pending_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_orders WHERE id = ?", (pending_id,)
            ).fetchone()
            return self._decode_pending(row)

    def get_pending_by_ref(self, external_ref: str) -> dict[str, Any] | None:
        if not external_ref:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_orders WHERE external_ref = ?", (external_ref,)
            ).fetchone()
            return self._decode_pending(row)

    def _find_active_pending(
        self, column: str, value: str, marketplace: str | None = None, *, unbound_only: bool = False
    ) -> dict[str, Any] | None:
        if column not in ("chat_id", "buyer_username"):
            raise ValueError(f"Unsupported pending lookup column: {column}")
        if not value:
            return None
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM pending_orders
                WHERE {column} = ?
                  AND (? IS NULL OR marketplace = ?)
                  AND (? = 0 OR COALESCE(chat_id, '') = '')
                  AND state IN ('awaiting_product', 'awaiting_id', 'awaiting_confirm', 'ready', 'error')
                ORDER BY
                    CASE state
                        WHEN 'awaiting_confirm' THEN 0
                        WHEN 'awaiting_id' THEN 1
                        WHEN 'error' THEN 2
                        WHEN 'awaiting_product' THEN 3
                        WHEN 'ready' THEN 4
                        ELSE 5
                    END ASC,
                    id DESC
                LIMIT 1
                """,
                (value, marketplace, marketplace, int(unbound_only)),
            ).fetchone()
            return self._decode_pending(row)

    def find_active_pending_by_chat(
        self, chat_id: str, marketplace: str | None = None
    ) -> dict[str, Any] | None:
        return self._find_active_pending("chat_id", str(chat_id) if chat_id else "", marketplace)

    def find_active_pending_by_buyer(
        self, buyer_username: str, marketplace: str | None = None, *, unbound_only: bool = False
    ) -> dict[str, Any] | None:
        return self._find_active_pending(
            "buyer_username", buyer_username or "", marketplace, unbound_only=unbound_only
        )

    def bind_pending_chat(self, pending_id: int, marketplace: str, chat_id: str) -> dict[str, Any] | None:
        """Bind an unassigned order once, even if two messages arrive concurrently."""
        with self._connect(immediate=True) as conn:
            row = conn.execute(
                """
                UPDATE pending_orders SET chat_id = ?, updated_at = ?
                WHERE id = ? AND marketplace = ? AND COALESCE(chat_id, '') IN ('', ?)
                  AND state IN ('awaiting_product', 'awaiting_id', 'awaiting_confirm', 'ready', 'error')
                RETURNING *
                """,
                (chat_id, datetime.now(timezone.utc).isoformat(), pending_id, marketplace, chat_id),
            ).fetchone()
            return self._decode_pending(row)

    def has_chat_orders(self, chat_id: str, marketplace: str | None = None) -> bool:
        """Return True if this chat_id has any pending, completed, or AFK order history."""
        cid = str(chat_id or "").strip()
        if not cid:
            return False
        with self._connect() as conn:
            for table in ("pending_orders", "afk_deliveries"):
                row = conn.execute(
                    f"SELECT 1 FROM {table} WHERE chat_id = ? AND (? IS NULL OR marketplace = ?) LIMIT 1",
                    (cid, marketplace, marketplace),
                ).fetchone()
                if row is not None:
                    return True
        return False

    def list_active_pending(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM pending_orders
                WHERE state NOT IN ('completed', 'cancelled')
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [d for r in rows if (d := self._decode_pending(r)) is not None]

    def list_active_pending_fifo(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM pending_orders
                WHERE state NOT IN ('completed', 'cancelled')
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [d for r in rows if (d := self._decode_pending(r)) is not None]

    def update_pending(
        self,
        pending_id: int,
        *,
        expected_states: tuple[str, ...] | None = None,
        **fields: Any,
    ) -> dict[str, Any] | None:
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key == "required_fields":
                updates["required_fields_json"] = json.dumps(value or [], ensure_ascii=False)
            elif key == "requirements":
                updates["requirements_json"] = json.dumps(value or {}, ensure_ascii=False)
            elif key in _PENDING_MUTABLE_COLUMNS:
                updates[key] = value
            else:
                raise ValueError(f"Unsupported pending_orders column: {key}")

        if not updates:
            return self.get_pending(pending_id)

        updates["updated_at"] = datetime.now(timezone.utc).isoformat()
        set_clause = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [pending_id]

        with self._connect(immediate=bool(expected_states is not None)) as conn:
            if expected_states is None:
                conn.execute(
                    f"UPDATE pending_orders SET {set_clause} WHERE id = ?",
                    params,
                )
            elif expected_states:
                placeholders = ", ".join("?" for _ in expected_states)
                conn.execute(
                    f"UPDATE pending_orders SET {set_clause} WHERE id = ? AND state IN ({placeholders})",
                    params + list(expected_states),
                )
            row = conn.execute(
                "SELECT * FROM pending_orders WHERE id = ?", (pending_id,)
            ).fetchone()
            return self._decode_pending(row)

    def claim_pending_for_processing(self, pending_id: int) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE pending_orders
                SET state = 'processing', updated_at = ?
                WHERE id = ? AND state IN ('ready', 'error')
                """,
                (now, pending_id),
            )
            return cur.rowcount == 1

    def list_processing_pending(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM pending_orders
                WHERE state = 'processing'
                ORDER BY updated_at ASC, id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [d for r in rows if (d := self._decode_pending(r)) is not None]

    def transition_processing_pending(
        self,
        pending_id: int,
        *,
        target_state: str,
        last_error: str | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE pending_orders
                SET state = ?, last_error = ?, updated_at = ?
                WHERE id = ? AND state = 'processing'
                """,
                (target_state, last_error, now, pending_id),
            )
            transitioned = cur.rowcount == 1
            row = conn.execute(
                "SELECT * FROM pending_orders WHERE id = ?", (pending_id,)
            ).fetchone()
            return self._decode_pending(row), transitioned

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        # The balance may be updated by another connection as part of an order.
        if key == "manual_budget_usd":
            with self._connect() as conn:
                row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
                return str(row["value"]) if row else default
        with self._settings_lock:
            if key in self._settings_cache:
                val = self._settings_cache[key]
                return val if val is not None else default
            ver = self._settings_version
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
            val = str(row["value"]) if row else None
        with self._settings_lock:
            if self._settings_version == ver and key not in self._settings_cache:
                self._settings_cache[key] = val
            elif key in self._settings_cache:
                val = self._settings_cache[key]
        return val if val is not None else default

    def set_setting(self, key: str, value: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        str_val = str(value)
        with self._settings_lock:
            with self._connect(immediate=True) as conn:
                conn.execute(
                    """
                    INSERT INTO app_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, str_val, now),
                )
            self._settings_version += 1
            self._settings_cache[key] = str_val

    @staticmethod
    def _budget_cents(conn: sqlite3.Connection) -> int | None:
        row = conn.execute("SELECT value FROM app_settings WHERE key = 'manual_budget_usd'").fetchone()
        budget = parse_manual_budget(row["value"]) if row else None
        return round(budget * 100) if budget is not None else None

    @staticmethod
    def _set_budget_cents(conn: sqlite3.Connection, cents: int, now: str) -> None:
        conn.execute(
            "UPDATE app_settings SET value = ?, updated_at = ? WHERE key = 'manual_budget_usd'",
            (f"{cents // 100}.{cents % 100:02d}", now),
        )

    def apply_manual_budget(self, external_ref: str, cost: float) -> dict[str, Any]:
        """Record a single budget decision before any network side effects."""
        if not external_ref.strip() or not math.isfinite(cost):
            raise ValueError("Invalid order reference or cost")
        with self._connect(immediate=True) as conn:
            previous = conn.execute(
                "SELECT status FROM manual_budget_entries WHERE external_ref = ?", (external_ref,)
            ).fetchone()
            if previous:
                return {"blocked": previous["status"] != "deducted", "duplicate": True}
            balance = self._budget_cents(conn)
            cents = round(cost * 100)
            if balance is None or cents <= 0:
                return {"blocked": False}
            now = datetime.now(timezone.utc).isoformat()
            blocked = cents > balance
            conn.execute(
                "INSERT INTO manual_budget_entries (external_ref, cost_cents, status, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (external_ref, cents, "blocked" if blocked else "deducted", now),
            )
            remaining = balance if blocked else balance - cents
            if not blocked:
                self._set_budget_cents(conn, remaining, now)
            return {
                "blocked": blocked, "deducted": not blocked, "order_cost": cents / 100,
                "budget_before": balance / 100, "budget_after": remaining / 100,
            }

    def close_manual_budget(self, external_ref: str, *, restore: bool) -> tuple[float, float] | None:
        """Never credit a refund twice or infer a historical charge from current prices."""
        with self._connect(immediate=True) as conn:
            now = datetime.now(timezone.utc).isoformat()
            row = conn.execute(
                "UPDATE manual_budget_entries SET status = 'closed', updated_at = ? "
                "WHERE external_ref = ? AND status = 'deducted' RETURNING cost_cents",
                (now, external_ref),
            ).fetchone()
            if row is None or not restore:
                return None
            balance = self._budget_cents(conn)
            if balance is None:
                return None
            cents = row["cost_cents"]
            self._set_budget_cents(conn, balance + cents, now)
            return cents / 100, (balance + cents) / 100

    def add_afk_stock_items(self, product_alias: str, items: list[str]) -> int:
        clean_items = [str(item).strip() for item in items if str(item).strip()]
        if not clean_items:
            return 0
        now = datetime.now(timezone.utc).isoformat()
        with self._connect(immediate=True) as conn:
            cur = conn.executemany(
                """
                INSERT INTO afk_stock_items (product_alias, payload, status, created_at)
                SELECT ?, ?, 'available', ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM afk_stock_items WHERE product_alias = ? AND payload = ?
                )
                """,
                [(product_alias, item, now, product_alias, item) for item in dict.fromkeys(clean_items)],
            )
            return cur.rowcount

    def count_afk_stock(self, product_alias: str | None = None) -> dict[str, int]:
        with self._connect() as conn:
            counts = Counter(row["product_alias"] for row in stock_guard.available(conn, product_alias))
            return {product_alias: counts[product_alias]} if product_alias is not None else dict(counts)

    def list_available_afk_stock_items(
        self,
        product_alias: str,
        *,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = list(islice(stock_guard.available(conn, product_alias), max(1, int(limit))))
        return [{"id": int(r["id"]), "payload": str(r["payload"])} for r in rows]

    def mark_afk_stock_funpay_secrets(
        self,
        item_ids: list[int],
        *,
        ref: str = "funpay_secrets",
    ) -> int:
        clean_ids = [int(i) for i in item_ids if int(i) > 0]
        if not clean_ids:
            return 0
        now = datetime.now(timezone.utc).isoformat()
        placeholders = ", ".join("?" for _ in clean_ids)
        with self._connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE afk_stock_items
                SET status = 'funpay_secrets', delivered_ref = ?, delivered_at = ?
                WHERE id IN ({placeholders}) AND status = 'available'
                """,
                [ref, now, *clean_ids],
            )
            return int(cur.rowcount or 0)

    def get_afk_unsold_counts(self) -> dict[str, int]:
        """Return unsold stock count per alias combining local 'available' and unsold 'funpay_secrets'."""
        avail: dict[str, int] = {}
        pushed_fp: dict[str, int] = {}
        sold_fp: dict[str, int] = {}
        with self._connect() as conn:
            avail = Counter(row["product_alias"] for row in stock_guard.available(conn))
            pushed_fp = dict(conn.execute("""
                SELECT product_alias, COUNT(*) FROM afk_stock_items
                WHERE status='funpay_secrets' GROUP BY product_alias
            """))
            for r in conn.execute(
                """
                SELECT product_alias, COALESCE(SUM(quantity), 0) AS qty
                FROM afk_deliveries
                WHERE status = 'ignored'
                  AND COALESCE(error_text, '') LIKE '%FunPay native auto_delivery%'
                GROUP BY product_alias
                """
            ).fetchall():
                sold_fp[str(r["product_alias"])] = int(r["qty"] or 0)
        aliases = set(avail) | set(pushed_fp)
        return {
            al: avail.get(al, 0) + max(0, pushed_fp.get(al, 0) - sold_fp.get(al, 0))
            for al in aliases
        }

    def claim_afk_stock_items(
        self,
        product_alias: str,
        quantity: int,
        external_ref: str,
    ) -> list[dict[str, Any]] | None:
        qty = max(1, int(quantity))
        now = datetime.now(timezone.utc).isoformat()
        if not external_ref or not external_ref.strip():
            raise ValueError("external_ref cannot be empty")
        with self._connect(immediate=True) as conn:
            existing = conn.execute(
                """
                SELECT id, payload, product_alias FROM afk_stock_items
                WHERE delivered_ref = ? AND status = 'delivered' ORDER BY id
                """,
                (external_ref,),
            ).fetchall()
            if existing:
                if len(existing) != qty or any(row["product_alias"] != product_alias for row in existing):
                    raise ValueError("Stock reservation does not match the original order")
                return [{"id": row["id"], "payload": row["payload"]} for row in existing]
            rows = list(islice(stock_guard.available(conn, product_alias), qty))
            if len(rows) < qty:
                return None
            ids = [int(r["id"]) for r in rows]
            placeholders = ", ".join("?" for _ in ids)
            conn.execute(
                f"""
                UPDATE afk_stock_items
                SET status = 'delivered', delivered_ref = ?, delivered_at = ?
                WHERE id IN ({placeholders})
                """,
                [external_ref, now, *ids],
            )
            return [{"id": row["id"], "payload": row["payload"]} for row in rows]

    def reserve_funpay_stock(self, alias: str) -> list[dict[str, Any]]:
        """Keep pending native uploads out of local delivery until FunPay replies."""
        with self.afk_transaction():
            rows = self.list_available_afk_stock_items(alias)
            if rows:
                with self._connect() as conn:
                    conn.executemany(
                        "UPDATE afk_stock_items SET status = 'funpay_uploading' WHERE id = ?",
                        [(row["id"],) for row in rows],
                    )
            return rows

    def count_pending_funpay_uploads(self, alias: str) -> int:
        with self._connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM afk_stock_items WHERE product_alias = ? AND status = 'funpay_uploading'",
                (alias,),
            ).fetchone()[0]

    def finish_funpay_upload(self, ids: list[int], *, success: bool) -> None:
        status = "funpay_secrets" if success else "available"
        ref = "funpay_secrets" if success else None
        now = datetime.now(timezone.utc).isoformat() if success else None
        with self._connect(immediate=True) as conn:
            conn.executemany(
                """
                UPDATE afk_stock_items SET status = ?, delivered_ref = ?, delivered_at = ?
                WHERE id = ? AND status = 'funpay_uploading'
                """,
                [(status, ref, now, item_id) for item_id in ids],
            )

    def release_afk_stock_items_by_ids(self, item_ids: list[int]) -> int:
        """Return specific claimed AFK stock rows back to available status by row IDs."""
        clean_ids = sorted({int(x) for x in item_ids if int(x) > 0})
        if not clean_ids:
            return 0
        placeholders = ",".join("?" for _ in clean_ids)
        with self._connect(immediate=True) as conn:
            cur = conn.execute(
                f"UPDATE afk_stock_items SET status = 'available', delivered_ref = NULL, delivered_at = NULL "
                f"WHERE id IN ({placeholders}) AND status = 'delivered'",
                clean_ids,
            )
            return int(cur.rowcount or 0)

    def get_latest_order_context_for_chat(self, chat_id: str, marketplace: str | None = None) -> str:
        clean_cid = str(chat_id or "").strip()
        if not clean_cid:
            return ""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT lot_description, status, sale_price_rub, created_at, id
                FROM afk_deliveries WHERE chat_id = ? AND (? IS NULL OR marketplace = ?)
                UNION ALL
                SELECT lot_description, state, sale_price_rub, created_at, id
                FROM pending_orders WHERE chat_id = ? AND (? IS NULL OR marketplace = ?)
                ORDER BY created_at DESC, id DESC LIMIT 1
                """,
                (clean_cid, marketplace, marketplace) * 2,
            ).fetchone()
            if row is None:
                return ""
            lot_desc = str(row["lot_description"] or "").strip()
            status = str(row["status"] or "").strip()
            try:
                p_num = float(row["sale_price_rub"] or 0.0)
                price_str = f"{int(p_num)}" if p_num.is_integer() else f"{p_num:.2f}"
            except (TypeError, ValueError):
                price_str = str(row["sale_price_rub"] or "?")
            return f"Товар: {lot_desc} | Статус: {status} | Сумма: {price_str} ₽"

    def release_afk_stock_items(self, external_ref: str) -> int:
        if not external_ref:
            return 0
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE afk_stock_items
                SET status = 'available', delivered_ref = NULL, delivered_at = NULL
                WHERE delivered_ref = ? AND status = 'delivered'
                """,
                (external_ref,),
            )
            return int(cur.rowcount)

    def clear_afk_stock(self, product_alias: str) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM afk_stock_items
                WHERE product_alias = ? AND status = 'available'
                """,
                (product_alias,),
            )
            return int(cur.rowcount)

    def create_or_get_afk_delivery(
        self,
        *,
        external_ref: str,
        marketplace: str,
        chat_id: str | None,
        buyer_username: str | None,
        lot_description: str,
        product_alias: str,
        product_name: str,
        mode: str,
        quantity: int,
        sale_price_rub: float,
        status: str,
        cost_rub: float = 0.0,
        net_payout_rub: float = 0.0,
        profit_rub: float = 0.0,
        delivered_text: str | None = None,
        error_text: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO afk_deliveries (
                    external_ref, marketplace, chat_id, buyer_username, lot_description,
                    product_alias, product_name, mode, quantity, sale_price_rub,
                    cost_rub, net_payout_rub, profit_rub,
                    delivered_text, status, error_text, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    external_ref,
                    marketplace,
                    chat_id,
                    buyer_username,
                    lot_description,
                    product_alias,
                    product_name,
                    mode,
                    max(1, int(quantity)),
                    float(sale_price_rub),
                    float(cost_rub),
                    float(net_payout_rub),
                    float(profit_rub),
                    delivered_text,
                    status,
                    error_text,
                    now,
                    now,
                ),
            )
            created = cur.rowcount == 1
            row = conn.execute(
                "SELECT * FROM afk_deliveries WHERE external_ref = ?",
                (external_ref,),
            ).fetchone()
        assert row is not None
        return dict(row), created

    def get_afk_delivery(self, delivery_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM afk_deliveries WHERE id = ?",
                (delivery_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_afk_delivery_by_ref(self, external_ref: str) -> dict[str, Any] | None:
        if not external_ref:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM afk_deliveries WHERE external_ref = ?",
                (external_ref,),
            ).fetchone()
            return dict(row) if row else None

    def find_recent_afk_delivery(
        self,
        *,
        chat_id: str | None = None,
        buyer_username: str | None = None,
        marketplace: str | None = None,
    ) -> dict[str, Any] | None:
        conditions: list[str] = []
        params: list[Any] = []
        if chat_id:
            conditions.append("chat_id = ?")
            params.append(str(chat_id))
        if buyer_username:
            conditions.append("buyer_username = ?")
            params.append(str(buyer_username))
        if not conditions:
            return None
        where_target = "(" + " OR ".join(conditions) + ")"
        mkt_clause = ""
        if marketplace:
            mkt_clause = "AND marketplace = ?"
            params.append(str(marketplace))
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM afk_deliveries
                WHERE {where_target}
                  {mkt_clause}
                  AND status != 'dry_run'
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
            return dict(row) if row else None

    def claim_afk_send(self, delivery_id: int, marketplace: str, updated_at: str) -> dict[str, Any] | None:
        """Allow only the current preparation to start a network send, once."""
        with self._connect(immediate=True) as conn:
            row = conn.execute(
                "UPDATE afk_deliveries SET status = 'sending', updated_at = ? "
                "WHERE id = ? AND marketplace = ? AND status = 'pending_send' AND updated_at = ? "
                "RETURNING *",
                (datetime.now(timezone.utc).isoformat(), delivery_id, marketplace, updated_at),
            ).fetchone()
            return dict(row) if row else None

    def update_afk_delivery(self, delivery_id: int, **fields: Any) -> dict[str, Any] | None:
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key in _AFK_DELIVERY_MUTABLE_COLUMNS:
                updates[key] = value
            else:
                raise ValueError(f"Unsupported afk_deliveries column: {key}")

        if not updates:
            return self.get_afk_delivery(delivery_id)

        updates["updated_at"] = datetime.now(timezone.utc).isoformat()
        set_clause = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [delivery_id]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE afk_deliveries SET {set_clause} WHERE id = ? AND status != 'refunded'",
                params,
            )
            row = conn.execute(
                "SELECT * FROM afk_deliveries WHERE id = ?",
                (delivery_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_afk_deliveries(
        self,
        limit: int = 20,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    """
                    SELECT * FROM afk_deliveries
                    WHERE status = ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM afk_deliveries
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_chat_reply_state(self, rate_key: str) -> dict[str, Any] | None:
        key = str(rate_key or "").strip()
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM chat_auto_replies WHERE rate_key = ?",
                (key,),
            ).fetchone()
            return dict(row) if row else None

    def record_chat_auto_reply(
        self,
        rate_key: str,
        *,
        topic: str | None = None,
        ts: float | None = None,
    ) -> None:
        key = str(rate_key or "").strip()
        if not key:
            return
        now_dt = datetime.now(timezone.utc)
        now_ts = float(ts if ts is not None else now_dt.timestamp())
        now_iso = now_dt.isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_auto_replies (
                    rate_key, last_auto_reply_at, last_seller_reply_at,
                    last_topic, auto_reply_count, updated_at
                ) VALUES (?, ?, 0, ?, 1, ?)
                ON CONFLICT(rate_key) DO UPDATE SET
                    last_auto_reply_at = excluded.last_auto_reply_at,
                    last_topic = excluded.last_topic,
                    auto_reply_count = chat_auto_replies.auto_reply_count + 1,
                    updated_at = excluded.updated_at
                """,
                (key, now_ts, topic, now_iso),
            )

    def record_chat_seller_reply(
        self,
        rate_key: str,
        *,
        ts: float | None = None,
    ) -> None:
        key = str(rate_key or "").strip()
        if not key:
            return
        now_dt = datetime.now(timezone.utc)
        now_ts = float(ts if ts is not None else now_dt.timestamp())
        now_iso = now_dt.isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_auto_replies (
                    rate_key, last_auto_reply_at, last_seller_reply_at,
                    last_topic, auto_reply_count, updated_at
                ) VALUES (?, 0, ?, NULL, 0, ?)
                ON CONFLICT(rate_key) DO UPDATE SET
                    last_seller_reply_at = excluded.last_seller_reply_at,
                    updated_at = excluded.updated_at
                """,
                (key, now_ts, now_iso),
            )

    def record_chat_purchase(
        self,
        rate_key: str,
        *,
        ts: float | None = None,
    ) -> None:
        key = str(rate_key or "").strip()
        if not key:
            return
        now_dt = datetime.now(timezone.utc)
        now_ts = float(ts if ts is not None else now_dt.timestamp())
        now_iso = now_dt.isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_auto_replies (
                    rate_key, last_auto_reply_at, last_seller_reply_at,
                    last_purchase_at, last_topic, auto_reply_count, updated_at
                ) VALUES (?, 0, 0, ?, NULL, 0, ?)
                ON CONFLICT(rate_key) DO UPDATE SET
                    last_purchase_at = excluded.last_purchase_at,
                    updated_at = excluded.updated_at
                """,
                (key, now_ts, now_iso),
            )

    def get_auto_reply_stats(self) -> dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(CASE WHEN auto_reply_count > 0 THEN 1 END) AS chats,
                    COALESCE(SUM(auto_reply_count), 0) AS total_replies
                FROM chat_auto_replies
                """
            ).fetchone()
            if row is None:
                return {"chats": 0, "total_replies": 0}
            return {
                "chats": int(row["chats"] or 0),
                "total_replies": int(row["total_replies"] or 0),
            }

    def get_last_seller_activity_at(self) -> float:
        """Return the latest timestamp of any manual seller reply across all chats."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(last_seller_reply_at), 0) AS max_ts FROM chat_auto_replies"
            ).fetchone()
            return float(row["max_ts"] or 0.0) if row is not None else 0.0

    def get_confirm_reminder(self, external_ref: str) -> dict[str, Any] | None:
        ref = str(external_ref or "").strip()
        if not ref:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM confirm_reminders WHERE external_ref = ?",
                (ref,),
            ).fetchone()
            return dict(row) if row else None

    def record_confirm_reminder_sent(
        self,
        external_ref: str,
        marketplace: str,
        chat_id: str | None,
        *,
        ts: float | None = None,
    ) -> None:
        ref = str(external_ref or "").strip()
        if not ref:
            return
        now_dt = datetime.now(timezone.utc)
        now_ts = float(ts if ts is not None else now_dt.timestamp())
        now_iso = now_dt.isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO confirm_reminders (
                    external_ref, marketplace, chat_id, reminder_count,
                    last_reminded_at, status, updated_at
                ) VALUES (?, ?, ?, 1, ?, 'active', ?)
                ON CONFLICT(external_ref) DO UPDATE SET
                    marketplace = excluded.marketplace,
                    chat_id = COALESCE(excluded.chat_id, confirm_reminders.chat_id),
                    reminder_count = confirm_reminders.reminder_count + 1,
                    last_reminded_at = excluded.last_reminded_at,
                    status = 'active',
                    updated_at = excluded.updated_at
                """,
                (ref, str(marketplace or "funpay"), chat_id, now_ts, now_iso),
            )

    def mark_confirm_reminder_status(self, external_ref: str, status: str) -> None:
        ref = str(external_ref or "").strip()
        if not ref:
            return
        clean_status = str(status or "stopped").strip().lower()
        if clean_status not in ("active", "confirmed", "stopped"):
            clean_status = "stopped"
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect(immediate=True) as conn:
            cur = conn.execute(
                "SELECT external_ref FROM confirm_reminders WHERE external_ref = ?",
                (ref,),
            ).fetchone()
            if cur is not None:
                conn.execute(
                    "UPDATE confirm_reminders SET status = ?, updated_at = ? WHERE external_ref = ?",
                    (clean_status, now_iso, ref),
                )
            else:
                mkt = "playerok" if ref.startswith("PLK-") else "funpay"
                conn.execute(
                    """
                    INSERT INTO confirm_reminders (
                        external_ref, marketplace, chat_id, reminder_count,
                        last_reminded_at, status, updated_at
                    ) VALUES (?, ?, NULL, 0, 0, ?, ?)
                    """,
                    (ref, mkt, clean_status, now_iso),
                )

    def get_last_chat_reminder_at(self, marketplace: str, chat_id: str) -> float:
        cid = str(chat_id or "").strip()
        mkt = str(marketplace or "").strip()
        if not cid:
            return 0.0
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(MAX(last_reminded_at), 0) AS max_ts
                FROM confirm_reminders
                WHERE marketplace = ? AND chat_id = ?
                """,
                (mkt, cid),
            ).fetchone()
            return float(row["max_ts"] or 0.0) if row else 0.0

    def get_confirm_reminder_stats(self) -> dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(reminder_count), 0) AS total_sent,
                    COUNT(CASE WHEN status = 'active' THEN 1 END) AS active_tracked,
                    COUNT(CASE WHEN status = 'confirmed' THEN 1 END) AS confirmed
                FROM confirm_reminders
                """
            ).fetchone()
            if row is None:
                return {"total_sent": 0, "active_tracked": 0, "confirmed": 0}
            return {
                "total_sent": int(row["total_sent"] or 0),
                "active_tracked": int(row["active_tracked"] or 0),
                "confirmed": int(row["confirmed"] or 0),
            }

    def list_delivered_orders_for_reminder(
        self,
        *,
        max_age_hours: int = 72,
    ) -> list[dict[str, Any]]:
        cutoff_iso = (
            datetime.now(timezone.utc) - timedelta(hours=max(1, int(max_age_hours)))
        ).isoformat()
        with self._connect() as conn:
            rows: list[dict[str, Any]] = []
            for row in conn.execute(
                """
                SELECT
                    p.external_ref,
                    p.marketplace,
                    p.chat_id,
                    p.buyer_username,
                    COALESCE(p.item_name, p.lot_description) AS product_name,
                    p.updated_at AS delivered_at,
                    COALESCE(r.reminder_count, 0) AS reminder_count,
                    COALESCE(r.last_reminded_at, 0) AS last_reminded_at,
                    COALESCE(r.status, 'active') AS reminder_status
                FROM pending_orders p
                LEFT JOIN confirm_reminders r ON r.external_ref = p.external_ref
                WHERE p.state = 'completed'
                  AND COALESCE(p.chat_id, '') != ''
                  AND p.updated_at >= ?
                  AND COALESCE(r.status, 'active') NOT IN ('confirmed', 'stopped')
                """,
                (cutoff_iso,),
            ).fetchall():
                rows.append(dict(row))

            seen_refs = {r["external_ref"] for r in rows}
            for row in conn.execute(
                """
                SELECT
                    a.external_ref,
                    a.marketplace,
                    a.chat_id,
                    a.buyer_username,
                    COALESCE(a.product_name, a.lot_description) AS product_name,
                    a.updated_at AS delivered_at,
                    COALESCE(r.reminder_count, 0) AS reminder_count,
                    COALESCE(r.last_reminded_at, 0) AS last_reminded_at,
                    COALESCE(r.status, 'active') AS reminder_status
                FROM afk_deliveries a
                LEFT JOIN confirm_reminders r ON r.external_ref = a.external_ref
                WHERE a.status IN ('delivered', 'sent')
                  AND (a.mode = 'stock' OR a.product_alias LIKE '%_ready_pack')
                  AND COALESCE(a.chat_id, '') != ''
                  AND a.updated_at >= ?
                  AND COALESCE(r.status, 'active') NOT IN ('confirmed', 'stopped')
                """,
                (cutoff_iso,),
            ).fetchall():
                d = dict(row)
                if d["external_ref"] not in seen_refs:
                    rows.append(d)
                    seen_refs.add(d["external_ref"])

        rows.sort(key=lambda r: str(r.get("delivered_at") or ""))
        return rows

    @staticmethod
    def _decode_twitch_account(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        if d["username"].startswith("tok_") and d["username"] == "tok_" + d["auth_token"][:10]:
            d["username"] = f"anon_{d['id']}"
        try:
            d["claimed_drops"] = json.loads(d.get("claimed_drops_json") or "[]")
        except Exception:
            d["claimed_drops"] = []
        return d

    @staticmethod
    def _decode_twitch_campaign(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        try:
            d["drops"] = json.loads(d.get("drops_json") or "[]")
        except Exception:
            d["drops"] = []
        try:
            d["allowed_channels"] = json.loads(d.get("allowed_channels_json") or "[]")
        except Exception:
            d["allowed_channels"] = []
        d["farm_enabled"] = bool(d.get("farm_enabled"))
        d["auto_promote"] = bool(d.get("auto_promote", 1))
        return d

    def upsert_twitch_accounts(self, accounts: list[dict[str, Any]]) -> dict[str, int]:
        now = datetime.now(timezone.utc).isoformat()
        added = 0
        updated = 0
        skipped = 0
        with self._connect(immediate=True) as conn:
            for item in accounts:
                token = str(item.get("auth_token") or "").strip()
                username = str(item.get("username") or "").strip().lower()
                if not token:
                    skipped += 1
                    continue
                if not username:
                    username = "anon_" + hashlib.sha256(token.encode()).hexdigest()[:16]
                existing = conn.execute(
                    "SELECT id, username, assigned_product_alias, status FROM twitch_accounts "
                    "WHERE username = ? COLLATE NOCASE OR auth_token = ? ORDER BY id LIMIT 2",
                    (username, token),
                ).fetchall()
                if len(existing) > 1:
                    skipped += 1
                    continue
                existing = existing[0] if existing else None
                if existing is not None and (
                    existing["assigned_product_alias"] == "manual_owner" or existing["status"] == "promoted"
                ):
                    skipped += 1
                    continue
                password = str(item.get("password") or "")
                email = str(item.get("email") or "")
                email_password = str(item.get("email_password") or "")
                proxy = str(item.get("proxy") or "").strip()
                target_campaign_id = str(item.get("target_campaign_id") or "").strip()
                if existing is not None and existing["username"].lower() != username:
                    # A credential already linked to a different account cannot be imported twice.
                    skipped += 1
                    continue
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO twitch_accounts (
                            username, password, email, email_password, auth_token,
                            proxy, status, target_campaign_id, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'idle', ?, ?, ?)
                        """,
                        (
                            username,
                            password,
                            email,
                            email_password,
                            token,
                            proxy,
                            target_campaign_id,
                            now,
                            now,
                        ),
                    )
                    added += 1
                else:
                    conn.execute(
                        """
                        UPDATE twitch_accounts
                        SET password = CASE WHEN ? != '' THEN ? ELSE password END,
                            email = CASE WHEN ? != '' THEN ? ELSE email END,
                            email_password = CASE WHEN ? != '' THEN ? ELSE email_password END,
                            auth_token = ?,
                            proxy = CASE WHEN ? != '' THEN ? ELSE proxy END,
                            target_campaign_id = CASE WHEN ? != '' THEN ? ELSE target_campaign_id END,
                            status = CASE WHEN status = 'bad_token' THEN 'idle' ELSE status END,
                            last_error = CASE WHEN status = 'bad_token' THEN NULL ELSE last_error END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            password,
                            password,
                            email,
                            email,
                            email_password,
                            email_password,
                            token,
                            proxy,
                            proxy,
                            target_campaign_id,
                            target_campaign_id,
                            now,
                            int(existing["id"]),
                        ),
                    )
                    updated += 1
        return {"added": added, "updated": updated, "skipped": skipped}

    def mark_twitch_login(self, account_id: int, confirmed: bool) -> bool:
        """Record a single admin's manual login check. Never infer it from OAuth."""
        with self._connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM twitch_accounts WHERE id=?", (account_id,)).fetchone()
            if not row or row["status"] not in ("idle", "farming") or row["assigned_product_alias"] == "manual_owner":
                return False
            if confirmed and (not row["password"].strip() or not row["auth_token"].strip()
                              or not row["username"].strip() or row["username"].startswith("anon_")):
                return False
            now = datetime.now(timezone.utc).isoformat()
            conn.execute("UPDATE twitch_accounts SET login_verified_at=?,updated_at=? WHERE id=?",
                         (now if confirmed else None, now, account_id))
            return True

    def list_twitch_accounts(
        self,
        *,
        status: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM twitch_accounts WHERE status = ? ORDER BY id ASC LIMIT ?",
                    (status, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM twitch_accounts ORDER BY id ASC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
        return [d for r in rows if (d := self._decode_twitch_account(r)) is not None]

    def get_twitch_account(self, account_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM twitch_accounts WHERE id = ?",
                (int(account_id),),
            ).fetchone()
            return self._decode_twitch_account(row)

    def update_twitch_account(self, account_id: int, **fields: Any) -> dict[str, Any] | None:
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key == "claimed_drops":
                updates["claimed_drops_json"] = json.dumps(list(value or []), ensure_ascii=False)
            elif key in _TWITCH_ACCOUNT_MUTABLE_COLUMNS:
                updates[key] = value
            else:
                raise ValueError(f"Unsupported twitch_accounts column: {key}")
        if not updates:
            return self.get_twitch_account(account_id)
        updates["updated_at"] = datetime.now(timezone.utc).isoformat()
        set_clause = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [int(account_id)]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE twitch_accounts SET {set_clause} WHERE id = ? AND assigned_product_alias != 'manual_owner'",
                params,
            )
            row = conn.execute(
                "SELECT * FROM twitch_accounts WHERE id = ?",
                (int(account_id),),
            ).fetchone()
            return self._decode_twitch_account(row)

    def delete_twitch_account(self, account_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM twitch_accounts WHERE id = ? AND assigned_product_alias != 'manual_owner'",
                (int(account_id),),
            )
            return int(cur.rowcount) > 0

    def get_twitch_account_stats(self) -> dict[str, int]:
        stats = {
            "total": 0,
            "idle": 0,
            "farming": 0,
            "ready": 0,
            "promoted": 0,
            "bad_token": 0,
            "banned": 0,
            "paused": 0,
        }
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM twitch_accounts GROUP BY status"
            ).fetchall()
        for row in rows:
            st = str(row["status"] or "idle")
            cnt = int(row["cnt"] or 0)
            stats["total"] += cnt
            if st in stats:
                stats[st] = cnt
        return stats

    def upsert_twitch_campaign(self, campaign: dict[str, Any]) -> dict[str, Any]:
        cid = str(campaign["campaign_id"]).strip()
        now = datetime.now(timezone.utc).isoformat()
        drops_json = json.dumps(list(campaign.get("drops") or []), ensure_ascii=False)
        acl_json = json.dumps(list(campaign.get("allowed_channels") or []), ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO twitch_campaigns (
                    campaign_id, name, game_id, game_name, game_slug, status,
                    starts_at, ends_at, total_drops, max_minutes,
                    drops_json, allowed_channels_json, farm_enabled,
                    product_alias, auto_promote, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(campaign_id) DO UPDATE SET
                    name = excluded.name,
                    game_id = excluded.game_id,
                    game_name = excluded.game_name,
                    game_slug = CASE WHEN excluded.game_slug != '' THEN excluded.game_slug ELSE twitch_campaigns.game_slug END,
                    status = excluded.status,
                    starts_at = excluded.starts_at,
                    ends_at = excluded.ends_at,
                    total_drops = excluded.total_drops,
                    max_minutes = excluded.max_minutes,
                    drops_json = excluded.drops_json,
                    allowed_channels_json = excluded.allowed_channels_json,
                    updated_at = excluded.updated_at
                """,
                (
                    cid,
                    str(campaign.get("name") or cid),
                    str(campaign.get("game_id") or ""),
                    str(campaign.get("game_name") or ""),
                    str(campaign.get("game_slug") or ""),
                    str(campaign.get("status") or "ACTIVE"),
                    str(campaign.get("starts_at") or ""),
                    str(campaign.get("ends_at") or ""),
                    int(campaign.get("total_drops") or 0),
                    int(campaign.get("max_minutes") or 0),
                    drops_json,
                    acl_json,
                    1 if campaign.get("farm_enabled") else 0,
                    str(campaign.get("product_alias") or ""),
                    1 if campaign.get("auto_promote", True) else 0,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM twitch_campaigns WHERE campaign_id = ?",
                (cid,),
            ).fetchone()
        assert row is not None
        decoded = self._decode_twitch_campaign(row)
        assert decoded is not None
        return decoded

    def list_twitch_campaigns(
        self,
        *,
        farm_enabled_only: bool = False,
        active_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if farm_enabled_only:
            clauses.append("farm_enabled = 1")
        if active_only:
            clauses.append("UPPER(status) = 'ACTIVE'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM twitch_campaigns {where} ORDER BY farm_enabled DESC, ends_at ASC LIMIT ?",
                params,
            ).fetchall()
        return [d for r in rows if (d := self._decode_twitch_campaign(r)) is not None]

    def get_twitch_campaign(self, campaign_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM twitch_campaigns WHERE campaign_id = ?",
                (str(campaign_id or "").strip(),),
            ).fetchone()
            return self._decode_twitch_campaign(row)

    def update_twitch_campaign(self, campaign_id: str, **fields: Any) -> dict[str, Any] | None:
        updates: dict[str, Any] = {}
        for key, value in fields.items():
            if key == "drops":
                updates["drops_json"] = json.dumps(list(value or []), ensure_ascii=False)
            elif key == "allowed_channels":
                updates["allowed_channels_json"] = json.dumps(list(value or []), ensure_ascii=False)
            elif key in ("farm_enabled", "auto_promote"):
                updates[key] = 1 if value else 0
            elif key in _TWITCH_CAMPAIGN_MUTABLE_COLUMNS:
                updates[key] = value
            else:
                raise ValueError(f"Unsupported twitch_campaigns column: {key}")
        if not updates:
            return self.get_twitch_campaign(campaign_id)
        updates["updated_at"] = datetime.now(timezone.utc).isoformat()
        set_clause = ", ".join(f"{col} = ?" for col in updates)
        params = list(updates.values()) + [str(campaign_id)]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE twitch_campaigns SET {set_clause} WHERE campaign_id = ?",
                params,
            )
            row = conn.execute(
                "SELECT * FROM twitch_campaigns WHERE campaign_id = ?",
                (str(campaign_id),),
            ).fetchone()
            return self._decode_twitch_campaign(row)

    def add_twitch_proxies(self, proxies: list[str]) -> int:
        clean = [str(p).strip() for p in proxies if str(p).strip()]
        if not clean:
            return 0
        now = datetime.now(timezone.utc).isoformat()
        added = 0
        with self._connect() as conn:
            for proxy_url in clean:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO twitch_proxies (proxy_url, status, fail_count, created_at)
                    VALUES (?, 'active', 0, ?)
                    """,
                    (proxy_url, now),
                )
                added += int(cur.rowcount)
        return added

    def list_twitch_proxies(self, *, status: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM twitch_proxies WHERE status = ? ORDER BY id ASC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM twitch_proxies ORDER BY id ASC"
                ).fetchall()
        return [dict(r) for r in rows]

    def assign_twitch_proxies(self, max_per_proxy: int = 3) -> int:
        cap = max(1, int(max_per_proxy))
        now = datetime.now(timezone.utc).isoformat()
        assigned = 0
        with self._connect(immediate=True) as conn:
            proxies = [
                str(r["proxy_url"])
                for r in conn.execute(
                    "SELECT proxy_url FROM twitch_proxies WHERE status = 'active' ORDER BY id ASC"
                ).fetchall()
            ]
            if not proxies:
                return 0
            usage: dict[str, int] = {p: 0 for p in proxies}
            for row in conn.execute(
                "SELECT proxy FROM twitch_accounts WHERE COALESCE(proxy, '') != '' AND assigned_product_alias != 'manual_owner' AND status NOT IN ('promoted', 'banned')"
            ).fetchall():
                px = str(row["proxy"])
                if px in usage:
                    usage[px] += 1
            unassigned = conn.execute(
                "SELECT id FROM twitch_accounts WHERE COALESCE(proxy, '') = '' AND assigned_product_alias != 'manual_owner' AND status NOT IN ('promoted', 'banned') ORDER BY id ASC"
            ).fetchall()
            for row in unassigned:
                best_px = min(proxies, key=lambda p: usage[p])
                if usage[best_px] >= cap:
                    break
                conn.execute(
                    "UPDATE twitch_accounts SET proxy = ?, updated_at = ? WHERE id = ?",
                    (best_px, now, int(row["id"])),
                )
                usage[best_px] += 1
                assigned += 1
        return assigned

    def promote_twitch_account_to_afk_stock(
        self,
        account_id: int,
        *,
        product_alias: str,
        delivery_payload: str,
    ) -> dict[str, Any]:
        alias = str(product_alias or "").strip()
        payload = str(delivery_payload or "").strip()
        if not alias:
            raise ValueError("product_alias cannot be empty")
        if not payload:
            raise ValueError("delivery_payload cannot be empty")

        now = datetime.now(timezone.utc).isoformat()
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            acc = conn.execute(
                "SELECT * FROM twitch_accounts WHERE id = ?",
                (int(account_id),),
            ).fetchone()
            if acc is None:
                conn.execute("ROLLBACK")
                return {"ok": False, "error": "Аккаунт не найден"}
            if acc["assigned_product_alias"] == "manual_owner" or alias == "manual_owner":
                conn.execute("ROLLBACK")
                return {"ok": False, "error": "Аккаунт зарезервирован владельцем"}
            if str(acc["status"]) == "promoted":
                conn.execute("ROLLBACK")
                return {"ok": False, "already_promoted": True, "error": "Аккаунт уже в стоке"}
            conn.execute(
                """
                INSERT INTO afk_stock_items (product_alias, payload, status, created_at)
                VALUES (?, ?, 'available', ?)
                """,
                (alias, payload, now),
            )
            conn.execute(
                """
                UPDATE twitch_accounts
                SET status = 'promoted',
                    assigned_product_alias = ?,
                    active_channel = '',
                    updated_at = ?
                WHERE id = ?
                """,
                (alias, now, int(account_id)),
            )
            total = sum(1 for _ in stock_guard.available(conn, alias))
            conn.execute("COMMIT")
            return {
                "ok": True,
                "account_id": int(account_id),
                "username": str(acc["username"]),
                "product_alias": alias,
                "total_stock": total,
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
