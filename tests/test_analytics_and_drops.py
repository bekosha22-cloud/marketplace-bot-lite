"""Tests for shop analytics UI/metrics and clean-account awaiting_link drop readiness."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import drop_status
import twitch_supply
from config import Config, load_afk_products
from db import OrderDB
from shop_analytics import build_shop_analytics
from tg_views import _format_analytics_view
from twitch_gql import TwitchCampaignInfo, TwitchDropItem


def _make_config() -> Config:
    return Config(
        s2t_api_key="k.s",
        funpay_golden_key="gk_1234567890abcdef",
        usdt_rub_rate=90.0,
        dry_run=True,
        telegram_bot_token="12345:token",
        telegram_admin_id=777,
        funpay_poll_delay=5.0,
        auto_ask_buyer=True,
        withdraw_batch_rub=1000.0,
        playerok_enabled=True,
        funpay_enabled=True,
        playerok_token="plk_tok",
    )


class TestShopAnalytics(unittest.TestCase):
    def test_analytics_daily_per_product_inventory_and_recommendations(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "analytics.db")
            cfg = _make_config()

            db.create_or_get_afk_delivery(
                external_ref="FP-OK-1",
                marketplace="funpay",
                chat_id="c1",
                buyer_username="b1",
                lot_description="Rust & <Co>",
                product_alias="rust_special",
                product_name="Rust & <Co>",
                mode="stock",
                quantity=1,
                sale_price_rub=2.0,
                cost_rub=1.0,
                net_payout_rub=1.7,
                profit_rub=0.7,
                status="sent",
            )
            db.create_or_get_afk_delivery(
                external_ref="FP-REF-1",
                marketplace="funpay",
                chat_id="c2",
                buyer_username="b2",
                lot_description="Rust & <Co>",
                product_alias="rust_special",
                product_name="Rust & <Co>",
                mode="stock",
                quantity=1,
                sale_price_rub=2.0,
                cost_rub=1.0,
                net_payout_rub=1.7,
                profit_rub=0.7,
                status="refunded",
            )
            db.save_intent(
                order_id="ORD-LOSS",
                external_ref="FP-LOSS-1",
                marketplace="funpay",
                item_id=60,
                item_name="60 UC",
                quantity=1,
                requirements={"player_id": "123456"},
                unit_cost_usd=1.0,
                usdt_rub_rate=90.0,
                sale_price_rub=70.0,
                net_payout_rub=65.0,
                profit_rub=-25.0,
            )
            db.update_status("ORD-LOSS", "manual_completed")

            catalog = [
                {
                    "alias": "rust_special",
                    "name": "Rust & <Co>",
                    "enabled": True,
                    "mode": "stock",
                    "target_playerok_price_rub": 90,
                    "min_funpay_net_rub": 1.0,
                    "playerok_lot": {"game_query": "Rust", "category_query": "Drops"},
                }
            ]
            data = build_shop_analytics(db, cfg, afk_products=catalog, period="all")
            self.assertEqual(data["summary"]["total_sales_count"], 2)
            self.assertEqual(data["summary"]["refunded_count"], 1)
            self.assertEqual(len(data["daily"]), 1)
            self.assertEqual(data["daily"][0]["refunds_count"], 1)
            self.assertEqual(len(data["products"]), 2)
            self.assertEqual(data["inventory"][0]["alias"], "rust_special")
            self.assertEqual(data["inventory"][0]["available"], 0)
            self.assertTrue(any("убыток" in r for r in data["recommendations"]))
            self.assertTrue(any("сток 0" in r for r in data["recommendations"]))

            afk_svc = SimpleNamespace(afk_products=catalog)
            for tab in ("overview", "products", "pricing"):
                text, kb = _format_analytics_view(db, cfg, afk_svc, tab=tab, period="all")
                self.assertIn("&amp;", text)
                self.assertIn("Аналитика магазина", text)
                self.assertGreaterEqual(len(kb.inline_keyboard), 3)

    def test_afk_catalog_cover_paths_exist_on_disk(self) -> None:
        prods = load_afk_products()
        root = Path(__file__).resolve().parent.parent
        for p in prods:
            plk = p.get("playerok_lot") or {}
            img_rel = str(plk.get("image_path") or "").strip()
            if img_rel:
                img_path = root / img_rel
                self.assertTrue(img_path.exists(), f"Missing cover image for {p['alias']}: {img_rel}")
                self.assertGreater(img_path.stat().st_size, 1024)


class TestAwaitingLinkReadiness(unittest.TestCase):
    def _camp(self, *, cid: str = "camp1", connected: bool = False, status: str = "ACTIVE", ends: str = "2099-01-01T00:00:00Z") -> TwitchCampaignInfo:
        return TwitchCampaignInfo(
            campaign_id=cid,
            name="Test Campaign",
            game_id="1",
            game_name="Dead by Daylight",
            game_slug="dead-by-daylight",
            status=status,
            starts_at="2026-01-01T00:00:00Z",
            ends_at=ends,
            is_account_connected=connected,
            drops=[
                TwitchDropItem(
                    drop_id="d1", name="Badge", required_minutes=60, current_minutes=60,
                    starts_at="2026-01-01T00:00:00Z", ends_at=ends, is_claimed=False, claim_id="c#d1",
                ),
                TwitchDropItem(
                    drop_id="d2", name="Banner", required_minutes=120, current_minutes=120,
                    starts_at="2026-01-01T00:00:00Z", ends_at=ends, is_claimed=False, claim_id="c#d2",
                ),
                TwitchDropItem(
                    drop_id="d_sub", name="SubOnly", required_minutes=0, current_minutes=0,
                    starts_at="2026-01-01T00:00:00Z", ends_at=ends, is_claimed=False, claim_id=None,
                ),
            ],
        )

    def test_clean_unlinked_active_campaign_ready_for_delivery_but_expired_rejected(self) -> None:
        camp = self._camp()
        acc = {
            "assigned_product_alias": "twitch_drops_dbd_test",
            "claimed_drops": [
                {"campaign_id": "camp1", "drop_id": "d1", "state": "awaiting_link"},
                {"campaign_id": "camp1", "drop_id": "d2", "state": "awaiting_link"},
            ],
        }
        self.assertTrue(drop_status.is_campaign_ready(acc, camp, allow_awaiting_link=True))
        self.assertFalse(drop_status.is_campaign_ready(acc, camp, allow_awaiting_link=False))
        self.assertEqual(
            drop_status.ready_drop_names(acc, camp, allow_awaiting_link=True),
            ["Badge", "Banner"],
        )

        # Strict default rejects awaiting_link; explicit allow_awaiting_link accepts active campaign.
        db_camp = {
            "campaign_id": "camp1",
            "status": "ACTIVE",
            "starts_at": "2026-01-01T00:00:00Z",
            "ends_at": "2099-01-01T00:00:00Z",
            "drops": [
                {"drop_id": "d1", "name": "Badge", "required_minutes": 60},
                {"drop_id": "d2", "name": "Banner", "required_minutes": 120},
            ],
        }
        self.assertEqual(twitch_supply.complete_rewards(acc, [db_camp]), [])
        self.assertEqual(
            twitch_supply.complete_rewards(acc, [db_camp], allow_awaiting_link=True),
            ["Badge", "Banner"],
        )

        # Expired campaign with awaiting_link MUST be rejected even with allow_awaiting_link=True.
        expired_camp = self._camp(status="EXPIRED", ends="2026-12-01T00:00:00Z")
        self.assertFalse(drop_status.is_campaign_ready(acc, expired_camp, allow_awaiting_link=True))
        expired_db = {**db_camp, "status": "EXPIRED", "ends_at": "2026-12-01T00:00:00Z"}
        self.assertEqual(twitch_supply.complete_rewards(acc, [expired_db], allow_awaiting_link=True), [])

        # Missing one required drop or wrong campaign_id must be rejected.
        partial_acc = {
            "assigned_product_alias": "twitch_drops_dbd_test",
            "claimed_drops": [
                {"campaign_id": "camp1", "drop_id": "d1", "state": "awaiting_link"},
                {"campaign_id": "other_camp", "drop_id": "d2", "state": "confirmed"},
            ],
        }
        self.assertFalse(drop_status.is_campaign_ready(partial_acc, camp, allow_awaiting_link=True))
        self.assertEqual(twitch_supply.complete_rewards(partial_acc, [db_camp], allow_awaiting_link=True), [])
