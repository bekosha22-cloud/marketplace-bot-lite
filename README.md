# Marketplace Auto-Delivery & Control Bot (Lite Edition)

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![aiogram](https://img.shields.io/badge/Telegram-aiogram%203-26A5E4?logo=telegram&logoColor=white)
![SQLite](https://img.shields.io/badge/Storage-SQLite%20WAL-003B57?logo=sqlite&logoColor=white)
![CI](https://github.com/bekosha22-cloud/marketplace-bot-lite/actions/workflows/ci.yml/badge.svg)

Async Python architecture for multi-marketplace automation (**FunPay** & **Playerok**) with a Telegram admin panel, resilient WebSocket/polling listeners, atomic stock delivery, margin-safe pricing guards, anti-spam confirmation reminders, and automated unit tests.

> **Note:** This is a **sanitized Lite / Portfolio edition**. Real catalog mappings, supplier links, pricing overrides, credentials, VPS deploy scripts, and private automation modules are intentionally excluded.

## Architecture

```mermaid
flowchart LR
    FP["FunPay Listener<br/>(funpay_listener.py)"] --> CORE["Order & AFK Engine<br/>(order_service.py / afk_service.py)"]
    PK["Playerok Listener<br/>(playerok_listener.py)"] --> CORE
    CORE --> DB[("SQLite WAL<br/>(db.py)")]
    CORE --> TG["Telegram Control Bot<br/>(tg_bot.py / tg_views.py)"]
    TG --> AI["Hybrid AI Auto-Reply<br/>(ai_reply.py / auto_reply.py)"]
    CORE --> REM["Anti-Spam Reminders<br/>(confirm_reminder.py)"]
    CORE --> PRC["Pricing & Analytics<br/>(pricing.py / shop_analytics.py)"]
```

## Key Modules
- **Telegram Control Panel** (`tg_bot.py`, `tg_views.py`, `tg_handlers/`) — live order alerts, inline actions, quick chat replies, settings & diagnostics.
- **Resilient Marketplace Bridges** (`funpay_listener.py`, `playerok_listener.py`) — event streaming with automatic reconnects and attachment/status handling.
- **Auto-Delivery Engine** (`afk_service.py`, `order_service.py`) — shared & unique stock delivery, atomic reservations, duplicate-delivery protection, and financial modeling.
- **Persistence & Sync** (`db.py`, `order_sync.py`) — SQLite WAL-mode storage for orders, deliveries, chat state, and reconciliation.
- **Safety & Reliability** (`auto_reply.py`, `ai_reply.py`, `confirm_reminder.py`, `error_alerts.py`, `shop_watchdog.py`) — hybrid AI replies with human-in-the-loop drafts, anti-spam confirmation reminders, and process supervision.
- **Pricing & Analytics** (`pricing.py`, `auto_dumping.py`, `shop_analytics.py`) — fee-aware net-margin checks and periodic reporting.

## Quick Start

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
cp afk_products.example.json afk_products.json
```

Fill in your own sandbox/test tokens in `.env`, then run the test suite:

```bash
python -m unittest tests/test_pricing.py tests/test_id_parser.py
```

## Disclaimer
Provided as an educational / portfolio reference only. Always follow the terms of service of any marketplace you integrate with.
