# Marketplace Auto-Delivery & Control Bot (Lite Edition)

Async Python bot architecture for marketplace automation (FunPay / Playerok) with Telegram admin panel, SQLite storage, auto-delivery engine, and unit tests.

> **Note:** This is a **sanitized Lite / Portfolio edition**. Private production modules (real catalog data, supplier mappings, pricing overrides, VPS deployment scripts, and account-farming automation) are intentionally excluded.

## Architecture
- **Async Telegram control bot** (`tg_bot.py`, `tg_views.py`) — admin dashboard, order notifications, manual & auto actions.
- **Marketplace listeners** (`funpay_listener.py`, `playerok_listener.py`) — real-time event handling with resilient reconnects.
- **Auto-delivery service** (`afk_service.py`) — shared & unique stock delivery, safe financial calculation, atomic stock claims.
- **SQLite layer** (`db.py`) — WAL-mode persistence for orders, deliveries, and settings.
- **Pricing & tests** (`pricing.py`, `auto_dumping.py`, `tests/`) — margin-safe pricing guards and unit tests.

## Quick Start
```bash
python -m venv .venv
pip install -r requirements.txt
cp .env.example .env
cp afk_products.example.json afk_products.json
```

## Disclaimer
Provided as an educational / portfolio reference only. Follow the terms of service of any marketplace you integrate with.
