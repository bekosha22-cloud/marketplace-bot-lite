import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from PlayerokAPI import ItemPriority, ItemStatus, PlayerokError

from auto_dumping import (
    build_lot_rules,
    compute_repriced_target,
    get_dumping_settings,
    get_dumping_state,
    get_lot_override,
    matches_competitor_title,
    parse_funpay_lot_meta,
    run_dumping_cycle,
    run_funpay_dumping_pass,
    run_playerok_dumping_pass,
    set_dumping_setting,
    set_lot_override,
)
from config import Config
from db import OrderDB
from funpay_listener import FunPayBridge
from order_service import OrderService
from playerok_listener import PlayerokBridge
from pricing import calc_funpay, calc_playerok
from tg_bot import build_dispatcher


def _make_config(*, usdt_rub_rate: float = 87.0) -> Config:
    return Config(
        s2t_api_key="k.s",
        funpay_golden_key="gk_1234567890123456",
        usdt_rub_rate=usdt_rub_rate,
        dry_run=True,
        telegram_bot_token="123:tok",
        telegram_admin_id=777,
        funpay_poll_delay=5.0,
        auto_ask_buyer=True,
        withdraw_batch_rub=1000.0,
        playerok_enabled=True,
        funpay_enabled=True,
        playerok_token="plk_tok",
    )


def _sample_products() -> list[dict]:
    return [
        {
            "alias": "gemini_3m",
            "enabled": True,
            "name": "Gemini Pro 3 месяца",
            "manual_cost_usd": 2.33,
            "target_funpay_net_rub": 399.0,
            "target_playerok_price_rub": 449.0,
            "funpay_lot": {"node_id": 4801},
            "playerok_lot": {"category_id": "cat_g3m", "title": "Gemini Pro 3 месяца"},
            "funpay_keywords": ["gemini pro 3", "gemini 3 месяца"],
        }
    ]


def _sample_afk_products() -> list[dict]:
    return [
        {
            "alias": "adobe_express_12m",
            "enabled": True,
            "name": "Adobe Express Premium 12 месяцев",
            "keywords": ["adobe express"],
            "target_playerok_price_rub": 90,
            "playerok_lot": {"category_id": "cat_adobe", "title": "Adobe Express Premium 12 месяцев"},
        }
    ]


class _FakeBot:
    def __init__(self) -> None:
        self.id = 123
        self.calls: list = []

    async def __call__(self, method, request_timeout=None):
        self.calls.append(method)
        if isinstance(method, SendMessage):
            return Message(
                message_id=900 + len(self.calls),
                date=1_700_000_000,
                chat=Chat(id=777, type="private"),
                text=method.text,
            )
        return True


def _make_text_update(uid: int, text: str, update_id: int = 1) -> Update:
    return Update(
        update_id=update_id,
        message=Message(
            message_id=update_id,
            date=1_700_000_000,
            chat=Chat(id=uid, type="private"),
            from_user=User(id=uid, is_bot=False, first_name="Admin"),
            text=text,
        ),
    )


def _make_cb_update(uid: int, data: str, update_id: int = 2) -> Update:
    msg = Message(
        message_id=50,
        date=1_700_000_000,
        chat=Chat(id=uid, type="private"),
        from_user=User(id=999, is_bot=True, first_name="Bot"),
        text="panel",
    )
    return Update(
        update_id=update_id,
        callback_query=CallbackQuery(
            id=f"cb_{update_id}",
            from_user=User(id=uid, is_bot=False, first_name="Admin"),
            chat_instance="inst",
            message=msg,
            data=data,
        ),
    )


class TestAutoDumping(unittest.IsolatedAsyncioTestCase):
    def test_playerok_floor_checks_premium_at_whole_ruble_price(self) -> None:
        cost = 292.58344
        cfg = SimpleNamespace(usdt_rub_rate=1.0, withdraw_batch_rub=10000.0)
        db = SimpleNamespace(get_setting=lambda _key: None)
        products = [{
            "alias": "playerok_boundary",
            "manual_cost_usd": cost,
            "target_playerok_price_rub": 600,
            "playerok_lot": {"category_id": "synthetic"},
        }]
        rule, = build_lot_rules(db, cfg, products=products, afk_products=[])
        self.assertEqual(rule["min_price_rub"], 508)
        profit = calc_playerok(cost, rule["min_price_rub"], usdt_rub_rate=1.0).profit_rub
        self.assertGreaterEqual(profit, round(cost * 0.35, 2))

    def test_funpay_floor_uses_calculator_withdrawal_fee(self) -> None:
        cost = 0.20
        cfg = SimpleNamespace(usdt_rub_rate=50.0, withdraw_batch_rub=1000.0)
        db = SimpleNamespace(get_setting=lambda _key: None)
        products = [{
            "alias": "funpay_fee_model",
            "manual_cost_usd": cost,
            "target_funpay_net_rub": 200,
            "funpay_lot": {"node_id": 2},
        }]
        rule, = build_lot_rules(db, cfg, products=products, afk_products=[])
        self.assertEqual(rule["min_price_rub"], 47)
        profit = calc_funpay(cost, rule["min_price_rub"], usdt_rub_rate=50).profit_rub
        self.assertGreaterEqual(profit, 30)

    def test_compute_repriced_target_all_cases(self) -> None:
        # Undercut strictly lower than competitor
        res = compute_repriced_target(
            our_price=449,
            competitor_price=430,
            min_price=340,
            max_price=560,
            step_rub=1,
            raise_back=True,
            is_int_price=True,
        )
        self.assertEqual(res["action"], "lower")
        self.assertEqual(res["target_price"], 429)

        # Undercut on equal price tie
        res_tie = compute_repriced_target(
            our_price=430,
            competitor_price=430,
            min_price=340,
            max_price=560,
            step_rub=2,
            raise_back=True,
            is_int_price=True,
        )
        self.assertEqual(res_tie["action"], "lower")
        self.assertEqual(res_tie["target_price"], 428)

        # Floor clamp while lowering
        res_floor_clamp = compute_repriced_target(
            our_price=360,
            competitor_price=310,
            min_price=340,
            max_price=560,
            step_rub=5,
            raise_back=True,
            is_int_price=True,
        )
        self.assertEqual(res_floor_clamp["action"], "lower")
        self.assertEqual(res_floor_clamp["target_price"], 340)

        # Already at floor
        res_at_floor = compute_repriced_target(
            our_price=340,
            competitor_price=330,
            min_price=340,
            max_price=560,
            step_rub=1,
            raise_back=True,
            is_int_price=True,
        )
        self.assertEqual(res_at_floor["action"], "at_floor")
        self.assertEqual(res_at_floor["target_price"], 340)

        # Raise-back towards market when competitors moved up
        res_raise = compute_repriced_target(
            our_price=360,
            competitor_price=420,
            min_price=340,
            max_price=560,
            step_rub=1,
            raise_back=True,
            is_int_price=True,
        )
        self.assertEqual(res_raise["action"], "raise")
        self.assertEqual(res_raise["target_price"], 419)

        # Ceiling clamp when competitor is above max_price
        res_ceil = compute_repriced_target(
            our_price=420,
            competitor_price=620,
            min_price=340,
            max_price=560,
            step_rub=1,
            raise_back=True,
            is_int_price=True,
        )
        self.assertEqual(res_ceil["action"], "raise")
        self.assertEqual(res_ceil["target_price"], 560)

        # Already optimal
        res_ok = compute_repriced_target(
            our_price=419,
            competitor_price=420,
            min_price=340,
            max_price=560,
            step_rub=1,
            raise_back=True,
            is_int_price=True,
        )
        self.assertEqual(res_ok["action"], "ok")

        # No competitor
        res_none = compute_repriced_target(
            our_price=419,
            competitor_price=None,
            min_price=340,
            max_price=560,
            step_rub=1,
        )
        self.assertEqual(res_none["action"], "no_competitor")
        self.assertEqual(res_none["target_price"], 419)

        # min_change_rub threshold respected
        res_thresh = compute_repriced_target(
            our_price=429.5,
            competitor_price=430.0,
            min_price=300.0,
            max_price=500.0,
            step_rub=1.0,
            is_int_price=False,
            min_change_rub=1.0,
        )
        self.assertEqual(res_thresh["action"], "ok")
        self.assertEqual(res_thresh["target_price"], 429.5)

        # Gradual drop: 190 -> 185 -> 180 when max_drop_rub=5 and competitor is 100
        g1 = compute_repriced_target(
            our_price=190,
            competitor_price=100,
            min_price=100,
            max_price=240,
            step_rub=1,
            max_drop_rub=5,
            is_int_price=True,
        )
        self.assertEqual(g1["action"], "lower")
        self.assertEqual(g1["target_price"], 185)
        g2 = compute_repriced_target(
            our_price=185,
            competitor_price=100,
            min_price=100,
            max_price=240,
            step_rub=1,
            max_drop_rub=5,
            is_int_price=True,
        )
        self.assertEqual(g2["action"], "lower")
        self.assertEqual(g2["target_price"], 180)

    def test_title_matching_and_funpay_meta(self) -> None:
        self.assertTrue(
            matches_competitor_title(
                "Gemini Pro 3 месяца на ваш аккаунт быстрая активация",
                ("3 мес", "3м"),
                ("12 мес", "ultra", "готовый акк"),
            )
        )
        self.assertFalse(
            matches_competitor_title(
                "Gemini Ultra 1 месяц",
                ("3 мес", "3м"),
                ("12 мес", "ultra", "готовый акк"),
            )
        )
        self.assertFalse(
            matches_competitor_title(
                "Gemini 3 месяца готовый аккаунт",
                ("3 мес", "3м"),
                ("12 мес", "ultra", "готовый акк"),
            )
        )

        lot_online = SimpleNamespace(
            html=(
                '<a class="tc-item" data-online="1" data-auto="1">'
                '<div class="media-user-name">FastSeller</div></a>'
            )
        )
        meta = parse_funpay_lot_meta(lot_online)
        self.assertEqual(meta["seller_username"], "FastSeller")
        self.assertTrue(meta["is_online"])
        self.assertTrue(meta["is_auto"])

        # Marvel Rivals 10-in-1 must ignore 4-in-1 / 6-in-1 bundles
        from auto_dumping import DEFAULT_COMPETITOR_FILTERS

        mr = DEFAULT_COMPETITOR_FILTERS["twitch_drops_marvel_rivals"]
        self.assertFalse(
            matches_competitor_title(
                "ДЕКАБРЬ 2026 4 В 1 4 / 4 НАГРАДЫ MARVEL RIVALS: WILL OF GALACTA",
                mr["match"],
                mr["exclude"],
            )
        )
        self.assertTrue(
            matches_competitor_title(
                "10в1 Twitch Drops 2 СКИНА + 3 ТАБЛИЧКИ + 4 СПРЕЯ + 1 ЭМОЦИЯ АВТОВЫДАЧА",
                mr["match"],
                mr["exclude"],
            )
        )
        rust_f = DEFAULT_COMPETITOR_FILTERS["twitch_drops_rust"]
        self.assertFalse(
            matches_competitor_title(
                "53 ROUND ИНСТРУКЦИЯ 22/22 УНИКАЛЬНЫХ СКИНОВ АВТОВЫДАЧА",
                rust_f["match"],
                rust_f["exclude"],
            )
        )
        self.assertTrue(
            matches_competitor_title(
                "56 ROUND | ВСЕ СКИНЫ + ИНСТРУКЦИЯ | RUST TWITCH DROPS | АВТОВЫДАЧА",
                rust_f["match"],
                rust_f["exclude"],
            )
        )
        self.assertFalse(
            matches_competitor_title(
                "55 ROUND | ВСЕ СКИНЫ + ИНСТРУКЦИЯ | RUST TWITCH DROPS | АВТОВЫДАЧА",
                rust_f["match"],
                rust_f["exclude"],
            )
        )
        self.assertFalse(
            matches_competitor_title(
                "🖤 RUST TWITCH DROPS ⚫ РАУНД 51 ♠️ ВСЕ 5/5 НАГРАД",
                rust_f["match"],
                rust_f["exclude"],
            )
        )
        ow_f = DEFAULT_COMPETITOR_FILTERS["twitch_drops_overwatch"]
        self.assertFalse(
            matches_competitor_title(
                "Reign of Talon S5: Drives + Lootbox Twitch Drops",
                ow_f["match"],
                ow_f["exclude"],
            )
        )
        self.assertTrue(
            matches_competitor_title(
                "⚡ Twitch Drops | S6: Chasing Shadows | Авто-выдача",
                ow_f["match"],
                ow_f["exclude"],
            )
        )
        poe_f = DEFAULT_COMPETITOR_FILTERS["twitch_drops_path_of_exile_2"]
        self.assertFalse(
            matches_competitor_title(
                "🟢 2x CotA Mystery Box Path of Exile 2 Twitch Drops",
                poe_f["match"],
                poe_f["exclude"],
            )
        )
        self.assertTrue(
            matches_competitor_title(
                "⚡ TWITCH DROPS | PoE 2 1.0 Drops Week 1 — Caged Hatchling",
                poe_f["match"],
                poe_f["exclude"],
            )
        )
        arc_f = DEFAULT_COMPETITOR_FILTERS["twitch_drops_arc_raiders"]
        self.assertFalse(
            matches_competitor_title(
                "⛈️ RIVEN TIDES ARC Raiders 2/2 Twitch Drops",
                arc_f["match"],
                arc_f["exclude"],
            )
        )
        self.assertTrue(
            matches_competitor_title(
                "Twitch Drops ARC Raiders | Winter 2026 (ARC Logo + Duck)",
                arc_f["match"],
                arc_f["exclude"],
            )
        )

    def test_settings_overrides_and_rules_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "dmp.db")
            cfg = _make_config()

            st = get_dumping_settings(db)
            self.assertFalse(st["enabled"])
            self.assertEqual(st["interval_min"], 15)
            self.assertEqual(st["step_rub"], 1)

            set_dumping_setting(db, "enabled", True)
            set_dumping_setting(db, "interval_min", 10)
            set_dumping_setting(db, "step_rub", 0.2)
            self.assertAlmostEqual(get_dumping_settings(db)["step_rub"], 0.2)
            set_dumping_setting(db, "step_rub", 3)
            st2 = get_dumping_settings(db)
            self.assertTrue(st2["enabled"])
            self.assertEqual(st2["interval_min"], 10)
            self.assertEqual(st2["step_rub"], 3)

            set_lot_override(
                db,
                "playerok",
                "gemini_3m",
                {"min_price_rub": 355, "max_price_rub": 510, "enabled": False},
            )
            ov = get_lot_override(db, "playerok", "gemini_3m")
            self.assertEqual(ov["min_price_rub"], 355)
            self.assertEqual(ov["max_price_rub"], 510)
            self.assertFalse(ov["enabled"])

            rules = build_lot_rules(
                db,
                cfg,
                products=_sample_products(),
                afk_products=_sample_afk_products(),
            )
            plk_g3m = next(r for r in rules if r["key"] == "playerok:gemini_3m")
            self.assertEqual(plk_g3m["min_price_rub"], 355)
            self.assertEqual(plk_g3m["max_price_rub"], 510)
            self.assertFalse(plk_g3m["enabled"])

    def test_profit_floors_always_positive_on_real_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "real_floors.db")
            cfg = _make_config(usdt_rub_rate=87.0)
            rules = build_lot_rules(db, cfg)
            from config import load_afk_products, load_products
            by_alias = {p["alias"]: p for p in (load_products() + load_afk_products())}
            for rule in rules:
                prod = by_alias.get(rule["alias"])
                if not prod:
                    continue
                cost_usd = float(prod.get("manual_cost_usd") or 0.0)
                cost_rub = float(prod.get("cost_rub") or 0.0)
                if cost_usd <= 0 and cost_rub > 0:
                    cost_usd = cost_rub / cfg.usdt_rub_rate
                if cost_usd <= 0:
                    continue
                if rule["marketplace"] == "playerok":
                    fee = float(prod.get("playerok_fee_pct") or 0.10)
                    br = calc_playerok(
                        cost_usd,
                        float(rule["min_price_rub"]),
                        usdt_rub_rate=cfg.usdt_rub_rate,
                        sale_fee_pct=fee,
                        withdraw_batch_rub=cfg.withdraw_batch_rub,
                        use_premium=True,
                    )
                    min_expected_profit = 0.01 if cost_rub < 5.0 else 30.0
                    self.assertGreater(br.profit_rub, min_expected_profit, f"{rule['key']} floor={rule['min_price_rub']}")
                else:
                    br = calc_funpay(
                        cost_usd,
                        float(rule["min_price_rub"]),
                        usdt_rub_rate=cfg.usdt_rub_rate,
                        withdraw_batch_rub=cfg.withdraw_batch_rub,
                    )
                    min_expected_profit = 0.01 if cost_rub < 5.0 else 30.0
                    self.assertGreater(br.profit_rub, min_expected_profit, f"{rule['key']} floor={rule['min_price_rub']}")

    def test_funpay_afk_zero_cost_floors_are_clean_and_competitive(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "fp_afk_floors.db")
            cfg = _make_config(usdt_rub_rate=87.0)
            rules = build_lot_rules(db, cfg)
            fp_afk_rules = {
                r["alias"]: r
                for r in rules
                if r["marketplace"] == "funpay" and r["is_afk"]
            }
            self.assertEqual(fp_afk_rules["ai_design_cover"]["min_price_rub"], 1)
            self.assertEqual(fp_afk_rules["ai_design_cover"]["max_price_rub"], 190)
            self.assertEqual(fp_afk_rules["steam_profile_design"]["min_price_rub"], 1)
            self.assertEqual(fp_afk_rules["roblox_studio_scripts"]["min_price_rub"], 1)
            self.assertEqual(fp_afk_rules["discord_server_setup"]["min_price_rub"], 1)
            self.assertEqual(fp_afk_rules["minecraft_server_plugins"]["min_price_rub"], 1)
            self.assertEqual(fp_afk_rules["discord_bot_custom"]["min_price_rub"], 1)
            self.assertEqual(fp_afk_rules["telegram_bot_custom"]["min_price_rub"], 1)
            plk_afk_rules = {
                r["alias"]: r
                for r in rules
                if r["marketplace"] == "playerok" and r["is_afk"]
            }
            for srv_alias in ("discord_bot_custom", "discord_server_setup", "roblox_studio_scripts", "steam_profile_design"):
                self.assertEqual(plk_afk_rules[srv_alias]["min_price_rub"], 90)
            from config import load_afk_products
            afk_by_alias = {p["alias"]: p for p in load_afk_products()}
            for alias, rule in fp_afk_rules.items():
                prod = afk_by_alias.get(alias) or {}
                if alias.startswith("twitch_drops_") or float(prod.get("cost_rub") or 0.0) > 0 or prod.get("min_funpay_net_rub"):
                    self.assertGreater(rule["min_price_rub"], 0)
                    self.assertLessEqual(rule["min_price_rub"], rule["target_price_rub"])
                    self.assertLessEqual(rule["target_price_rub"], rule["max_price_rub"])
                    continue
                self.assertIsInstance(rule["min_price_rub"], int, f"{alias} min should be int")
                self.assertIsInstance(rule["max_price_rub"], int, f"{alias} max should be int")
                self.assertEqual(rule["min_price_rub"], 1, f"{alias} min should be 1 RUB")
                self.assertLess(rule["min_price_rub"], rule["target_price_rub"])

            # Explicit JSON override and tiny target edge case
            custom_afk = [
                {
                    "alias": "custom_explicit",
                    "enabled": True,
                    "name": "Custom Explicit",
                    "target_funpay_net_rub": 200,
                    "min_funpay_net_rub": 45,
                    "max_funpay_net_rub": 260,
                    "funpay_lot": {"node_id": 999},
                    "target_playerok_price_rub": 300,
                    "min_playerok_price_rub": 150,
                    "max_playerok_price_rub": 400,
                    "playerok_lot": {"category_id": "cat_custom", "title": "Custom Explicit"},
                },
                {
                    "alias": "tiny_service",
                    "enabled": True,
                    "name": "Tiny Service",
                    "target_funpay_net_rub": 12,
                    "funpay_lot": {"node_id": 998},
                },
            ]
            custom_list = build_lot_rules(db, cfg, products=[], afk_products=custom_afk)
            custom_by_key = {r["key"]: r for r in custom_list}
            self.assertEqual(custom_by_key["funpay:custom_explicit"]["min_price_rub"], 45)
            self.assertEqual(custom_by_key["funpay:custom_explicit"]["max_price_rub"], 260)
            self.assertEqual(custom_by_key["playerok:custom_explicit"]["min_price_rub"], 150)
            self.assertEqual(custom_by_key["playerok:custom_explicit"]["max_price_rub"], 400)
            self.assertEqual(custom_by_key["funpay:tiny_service"]["min_price_rub"], 1)
            self.assertGreater(custom_by_key["funpay:tiny_service"]["max_price_rub"], 1)

    async def test_run_dumping_cycle_playerok_and_funpay(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "cycle.db")
            cfg = _make_config()
            set_dumping_setting(db, "step_rub", 2)
            set_dumping_setting(db, "max_drop_rub", 0)

            # Build mock Playerok account
            plk_items = AsyncMock()
            own_approved = SimpleNamespace(
                id="my_plk_g3m",
                name="Gemini Pro 3 месяца + 5 ТБ | На ваш аккаунт",
                price=449,
                status=ItemStatus.APPROVED,
                priority=ItemPriority.DEFAULT,
                is_mine=True,
                category=SimpleNamespace(id="cat_g3m"),
                user=SimpleNamespace(id="me_plk"),
            )
            own_pending = SimpleNamespace(
                id="my_plk_adobe",
                name="Adobe Express Premium 12 месяцев",
                price=90,
                status=ItemStatus.PENDING_MODERATION,
                priority=ItemPriority.PREMIUM,
                is_mine=True,
                category=SimpleNamespace(id="cat_adobe"),
                user=SimpleNamespace(id="me_plk"),
            )
            comp_bait = SimpleNamespace(
                id="c_bait",
                name="Gemini Pro 3 месяца",
                price=50,  # bait price below 0.6 * min_price
                is_mine=False,
                user=SimpleNamespace(id="other1"),
            )
            comp_wrong = SimpleNamespace(
                id="c_wrong",
                name="Gemini Pro 1 месяц готовый аккаунт",
                price=200,  # excluded by title filter
                is_mine=False,
                user=SimpleNamespace(id="other2"),
            )
            comp_valid = SimpleNamespace(
                id="c_valid",
                name="Gemini Pro 3 месяца быстрая активация",
                price=420,
                is_mine=False,
                user=SimpleNamespace(id="other3"),
            )

            async def _plk_search(**kwargs):
                if kwargs.get("user_id") == "me_plk":
                    return SimpleNamespace(items=[own_approved, own_pending])
                if kwargs.get("category_id") == "cat_g3m":
                    return SimpleNamespace(items=[own_approved, comp_bait, comp_wrong, comp_valid])
                return SimpleNamespace(items=[])

            plk_items.search.side_effect = _plk_search
            plk_items.update = AsyncMock(return_value=own_approved)
            plk_acc = SimpleNamespace(items=plk_items)

            plk_bridge = PlayerokBridge("plk_tok", enabled=True)
            plk_bridge._account = plk_acc
            plk_bridge._connected = True
            plk_bridge.account_id = "me_plk"

            # Build mock FunPay account
            fp_my_lot = SimpleNamespace(
                id=84353144,
                description="Gemini Pro 3 месяца (Google AI Pro) | На ваш аккаунт • Быстро",
                price=438.82,
                subcategory=SimpleNamespace(id=4801),
            )
            fp_pub_own = SimpleNamespace(
                id=84353144,
                description=fp_my_lot.description,
                price=438.82,
                html='<a class="tc-item" data-online="1"><div class="media-user-name">DemoShop</div></a>',
            )
            fp_pub_offline = SimpleNamespace(
                id=99001,
                description="Gemini Pro 3 месяца",
                price=360.0,
                html='<a class="tc-item" data-online="0"><div class="media-user-name">Sleeper</div></a>',
            )
            fp_pub_online = SimpleNamespace(
                id=99002,
                description="Gemini Pro 3 месяца на ваш аккаунт",
                price=400.0,
                html='<a class="tc-item" data-online="1"><div class="media-user-name">Rival</div></a>',
            )
            fp_user = SimpleNamespace(get_lots=lambda: [fp_my_lot])
            fp_acc = SimpleNamespace(
                id=10000001,
                username="DemoShop",
                is_initiated=True,
                get_user=AsyncMock(return_value=fp_user),
                get_subcategory_public_lots=AsyncMock(
                    return_value=[fp_pub_own, fp_pub_offline, fp_pub_online]
                ),
            )
            offer_edit_html = (
                '<form><input name="offer_id" value="84353144">'
                '<input name="price" value="399.00">'
                '<input type="checkbox" name="active" checked></form>'
            )
            saved_posts: list[dict] = []

            async def _fp_method(req_method, url, headers, payload, raise_not_200=False):
                if req_method == "get" and "offerEdit" in url:
                    return SimpleNamespace(status_code=200, text=offer_edit_html)
                if req_method == "post" and url == "lots/offerSave":
                    saved_posts.append(dict(payload))
                    return SimpleNamespace(status_code=200, json=lambda: {"error": 0})
                return SimpleNamespace(status_code=404, text="")

            fp_acc.method = AsyncMock(side_effect=_fp_method)
            fp_bridge = FunPayBridge("gk_1234567890123456")
            fp_bridge._account = fp_acc
            fp_bridge._connected = True
            fp_bridge.account_id = 10000001
            fp_bridge.username = "DemoShop"

            with (
                patch("auto_dumping.load_products", return_value=_sample_products()),
                patch("auto_dumping.load_afk_products", return_value=_sample_afk_products()),
            ):
                # 1. Dry-run must NOT call update or offerSave
                dry_rep = await run_dumping_cycle(
                    db,
                    cfg,
                    fp_bridge,
                    plk_bridge,
                    dry_run=True,
                    force=True,
                    now_ts=1000.0,
                    request_delay_s=0.0,
                )
                self.assertEqual(plk_items.update.call_count, 0)
                self.assertEqual(len(saved_posts), 0)
                self.assertEqual(len(dry_rep["changed"]), 0)
                self.assertEqual(len(dry_rep["results"]), 2)  # PENDING_MODERATION skipped

                # 2. Live cycle applies updates on both Playerok & FunPay
                live_rep = await run_dumping_cycle(
                    db,
                    cfg,
                    fp_bridge,
                    plk_bridge,
                    dry_run=False,
                    force=False,
                    now_ts=1000.0,
                    request_delay_s=0.0,
                )
                self.assertEqual(len(live_rep["changed"]), 2)
                # Playerok updated to 420 - 2 = 418
                plk_items.update.assert_awaited_once_with("my_plk_g3m", {"price": 418})
                # FunPay updated: target display = 400 - 2 = 398, ratio = 438.82 / 399 = 1.0997995 -> target_net = 361.88
                self.assertEqual(len(saved_posts), 1)
                expected_net = round((400.0 - 2.0) / (438.82 / 399.0), 2)
                self.assertEqual(float(saved_posts[0]["price"]), expected_net)

                # State saved
                saved_state = get_dumping_state(db)
                self.assertIn("playerok:gemini_3m", saved_state)
                self.assertIn("funpay:gemini_3m", saved_state)

                # 3. Within cooldown (60s later, cooldown=20m) and force=False -> no updates
                own_approved.price = 449
                comp_valid.price = 410
                plk_items.update.reset_mock()
                saved_posts.clear()
                cd_rep = await run_dumping_cycle(
                    db,
                    cfg,
                    fp_bridge,
                    plk_bridge,
                    dry_run=False,
                    force=False,
                    now_ts=1060.0,
                    request_delay_s=0.0,
                )
                self.assertEqual(plk_items.update.call_count, 0)
                self.assertEqual(len(saved_posts), 0)
                self.assertTrue(all(r["skipped_reason"] == "cooldown" for r in cd_rep["results"]))

                # 4. With force=True -> overrides cooldown
                force_rep = await run_dumping_cycle(
                    db,
                    cfg,
                    fp_bridge,
                    plk_bridge,
                    dry_run=False,
                    force=True,
                    now_ts=1065.0,
                    request_delay_s=0.0,
                )
                self.assertEqual(plk_items.update.call_count, 1)
                self.assertEqual(len(force_rep["changed"]), 2)

    async def test_tg_dumping_command_and_callbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = OrderDB(Path(tmpdir) / "tg_dmp.db")
            cfg = _make_config()
            service = OrderService(db, cfg, _sample_products())
            fp_bridge = FunPayBridge(cfg.funpay_golden_key)
            plk_bridge = PlayerokBridge(cfg.playerok_token)
            dp = build_dispatcher(cfg, service, fp_bridge, playerok_bridge=plk_bridge)
            bot = _FakeBot()

            with (
                patch("auto_dumping.load_products", return_value=_sample_products()),
                patch("auto_dumping.load_afk_products", return_value=_sample_afk_products()),
            ):
                await dp.feed_update(bot, _make_text_update(777, "/dumping", 1))
                sent = [c for c in bot.calls if isinstance(c, SendMessage)]
                self.assertTrue(sent)
                self.assertIn("Автодемпинг цен", sent[-1].text)

                await dp.feed_update(bot, _make_cb_update(777, "dmp:toggle", 2))
                self.assertTrue(get_dumping_settings(db)["enabled"])

                await dp.feed_update(bot, _make_cb_update(777, "dmp:interval:30", 3))
                self.assertEqual(get_dumping_settings(db)["interval_min"], 30)

                await dp.feed_update(bot, _make_cb_update(777, "dmp:step:0.2", 4))
                self.assertAlmostEqual(get_dumping_settings(db)["step_rub"], 0.2)

                await dp.feed_update(bot, _make_cb_update(777, "dmp:custom_step", 5))
                await dp.feed_update(bot, _make_text_update(777, "0,25", 6))
                self.assertAlmostEqual(get_dumping_settings(db)["step_rub"], 0.25)
                sent = [c for c in bot.calls if isinstance(c, SendMessage)]
                self.assertIn("-0.25 ₽", sent[-1].text)

                await dp.feed_update(bot, _make_cb_update(777, "dmp:step:5", 7))
                self.assertEqual(get_dumping_settings(db)["step_rub"], 5)

                await dp.feed_update(bot, _make_cb_update(777, "dmp:maxdrop:10", 8))
                self.assertEqual(get_dumping_settings(db)["max_drop_rub"], 10)

                await dp.feed_update(bot, _make_cb_update(777, "dmp:lot_limits:playerok:gemini_3m", 9))
                await dp.feed_update(bot, _make_text_update(777, "350 530", 10))
                ov = get_lot_override(db, "playerok", "gemini_3m")
                self.assertEqual(ov["min_price_rub"], 350.0)
                self.assertEqual(ov["max_price_rub"], 530.0)

    async def test_playerok_dumping_respects_raw_price_ceiling(self) -> None:
        own_item = SimpleNamespace(
            id="my_adobe",
            name="Adobe Express Premium 12 месяцев",
            price=90,
            raw_price=90,
            status=ItemStatus.APPROVED,
            priority=ItemPriority.PREMIUM,
            category=SimpleNamespace(id="cat_adobe"),
        )
        comp_item = SimpleNamespace(
            id="comp_adobe",
            name="Adobe Express 12 мес",
            price=200,
            status=ItemStatus.APPROVED,
            is_mine=False,
            user=SimpleNamespace(id="other-seller"),
            category=SimpleNamespace(id="cat_adobe"),
        )

        async def _plk_search(**kwargs):
            if kwargs.get("user_id") == "me-1":
                return SimpleNamespace(items=[own_item], has_next_page=False, end_cursor=None)
            return SimpleNamespace(items=[own_item, comp_item], has_next_page=False, end_cursor=None)

        plk_items = SimpleNamespace(search=AsyncMock(side_effect=_plk_search), update=AsyncMock())
        plk_acc = SimpleNamespace(items=plk_items)
        plk_bridge = SimpleNamespace(is_connected=True, account_id="me-1", _account=plk_acc)
        rules = [
            {
                "key": "playerok:adobe_express_12m",
                "marketplace": "playerok",
                "alias": "adobe_express_12m",
                "name": "Adobe Express Premium 12 месяцев",
                "enabled": True,
                "category_id": "cat_adobe",
                "min_price_rub": 90.0,
                "max_price_rub": 200.0,
                "match_keywords": ("express",),
                "exclude_keywords": (),
            }
        ]
        settings = {
            "step_rub": 1,
            "max_drop_rub": 20,
            "raise_back": True,
            "only_premium_playerok": False,
            "lot_cooldown_min": 5,
        }
        results, errors = await run_playerok_dumping_pass(
            playerok_bridge=plk_bridge,
            rules=rules,
            settings=settings,
            state={},
            main_products=[],
            afk_products=_sample_afk_products(),
            dry_run=False,
            force=True,
            now_ts=1000.0,
            request_delay_s=0.0,
        )
        self.assertEqual(errors, [])
        self.assertEqual(plk_items.update.await_count, 0)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["action"], "ok")
        self.assertEqual(results[0]["target_price"], 90)

    async def test_playerok_dumping_breaks_on_429_during_update(self) -> None:
        lot1 = SimpleNamespace(
            id="my_g3m",
            name="Gemini Pro 3 месяца",
            price=449,
            raw_price=500,
            status=ItemStatus.APPROVED,
            priority=ItemPriority.PREMIUM,
            category=SimpleNamespace(id="cat_g3m"),
        )
        lot2 = SimpleNamespace(
            id="my_adobe",
            name="Adobe Express Premium 12 месяцев",
            price=150,
            raw_price=200,
            status=ItemStatus.APPROVED,
            priority=ItemPriority.PREMIUM,
            category=SimpleNamespace(id="cat_adobe"),
        )
        comp1 = SimpleNamespace(
            id="comp_g3m",
            name="Gemini Pro 3 месяца подписка",
            price=420,
            status=ItemStatus.APPROVED,
            is_mine=False,
            user=SimpleNamespace(id="other-1"),
            category=SimpleNamespace(id="cat_g3m"),
        )
        comp2 = SimpleNamespace(
            id="comp_adobe",
            name="Adobe Express 12 месяцев",
            price=120,
            status=ItemStatus.APPROVED,
            is_mine=False,
            user=SimpleNamespace(id="other-2"),
            category=SimpleNamespace(id="cat_adobe"),
        )

        async def _plk_search(**kwargs):
            if kwargs.get("user_id") == "me-1":
                return SimpleNamespace(items=[lot1, lot2], has_next_page=False, end_cursor=None)
            if kwargs.get("category_id") == "cat_g3m":
                return SimpleNamespace(items=[comp1], has_next_page=False, end_cursor=None)
            return SimpleNamespace(items=[comp2], has_next_page=False, end_cursor=None)

        plk_items = SimpleNamespace(
            search=AsyncMock(side_effect=_plk_search),
            update=AsyncMock(side_effect=PlayerokError("429 Too Many Requests")),
        )
        plk_acc = SimpleNamespace(items=plk_items)
        plk_bridge = SimpleNamespace(is_connected=True, account_id="me-1", _account=plk_acc)
        rules = [
            {
                "key": "playerok:gemini_3m",
                "marketplace": "playerok",
                "alias": "gemini_3m",
                "name": "Gemini Pro 3 месяца",
                "enabled": True,
                "category_id": "cat_g3m",
                "min_price_rub": 340.0,
                "max_price_rub": 500.0,
                "match_keywords": ("3 мес",),
                "exclude_keywords": (),
            },
            {
                "key": "playerok:adobe_express_12m",
                "marketplace": "playerok",
                "alias": "adobe_express_12m",
                "name": "Adobe Express Premium 12 месяцев",
                "enabled": True,
                "category_id": "cat_adobe",
                "min_price_rub": 90.0,
                "max_price_rub": 200.0,
                "match_keywords": ("express",),
                "exclude_keywords": (),
            },
        ]
        settings = {
            "step_rub": 1,
            "max_drop_rub": 20,
            "raise_back": True,
            "only_premium_playerok": False,
            "lot_cooldown_min": 5,
        }
        results, errors = await run_playerok_dumping_pass(
            playerok_bridge=plk_bridge,
            rules=rules,
            settings=settings,
            state={},
            main_products=_sample_products(),
            afk_products=_sample_afk_products(),
            dry_run=False,
            force=True,
            now_ts=1000.0,
            request_delay_s=0.0,
        )
        self.assertEqual(plk_items.update.await_count, 1)
        self.assertEqual(len(errors), 1)
        self.assertIn("429", errors[0])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["skipped_reason"], "rate_limit")

    async def test_playerok_dumping_respects_min_5pct_discount_on_lower(self) -> None:
        own_item = SimpleNamespace(
            id="my_tg",
            name="Telegram-бот на Python под ключ",
            price=779,
            raw_price=779,
            status=ItemStatus.APPROVED,
            priority=ItemPriority.DEFAULT,
            category=SimpleNamespace(id="cat_tg"),
        )
        comp_item = SimpleNamespace(
            id="comp_tg",
            name="Telegram-бот на Python",
            price=499,
            status=ItemStatus.APPROVED,
            is_mine=False,
            user=SimpleNamespace(id="other-seller"),
            category=SimpleNamespace(id="cat_tg"),
        )

        async def _plk_search(**kwargs):
            if kwargs.get("user_id") == "me-1":
                return SimpleNamespace(items=[own_item], has_next_page=False, end_cursor=None)
            return SimpleNamespace(items=[own_item, comp_item], has_next_page=False, end_cursor=None)

        plk_items = SimpleNamespace(search=AsyncMock(side_effect=_plk_search), update=AsyncMock())
        plk_bridge = SimpleNamespace(
            is_connected=True,
            account_id="me-1",
            _account=SimpleNamespace(items=plk_items),
        )
        rules = [
            {
                "key": "playerok:telegram_bot_custom",
                "marketplace": "playerok",
                "alias": "telegram_bot_custom",
                "name": "Telegram-бот на Python под ключ",
                "enabled": True,
                "category_id": "cat_tg",
                "min_price_rub": 662.0,
                "max_price_rub": 950.0,
                "match_keywords": ("telegram",),
                "exclude_keywords": (),
            }
        ]
        settings = {
            "step_rub": 1,
            "max_drop_rub": 20,
            "raise_back": True,
            "only_premium_playerok": False,
            "lot_cooldown_min": 5,
        }
        afk_custom = [
            {
                "alias": "telegram_bot_custom",
                "enabled": True,
                "name": "Telegram-бот на Python под ключ",
                "keywords": ["telegram-бот"],
            },
            {
                "alias": "small_lot",
                "enabled": True,
                "name": "Тест лот 100",
                "keywords": ["тест лот 100"],
            },
        ]
        results, errors = await run_playerok_dumping_pass(
            playerok_bridge=plk_bridge,
            rules=rules,
            settings=settings,
            state={},
            main_products=[],
            afk_products=afk_custom,
            dry_run=False,
            force=True,
            now_ts=1000.0,
            request_delay_s=0.0,
        )
        self.assertEqual(errors, [])
        plk_items.update.assert_awaited_once_with("my_tg", {"price": 740})
        self.assertEqual(results[0]["action"], "lower")
        self.assertEqual(results[0]["target_price"], 740)
        self.assertTrue(results[0]["applied"])

    async def test_playerok_dumping_skips_lower_when_5pct_discount_below_floor(self) -> None:
        own_item = SimpleNamespace(
            id="my_small",
            name="Тест лот 100",
            price=100,
            raw_price=100,
            status=ItemStatus.APPROVED,
            priority=ItemPriority.DEFAULT,
            category=SimpleNamespace(id="cat_small"),
        )
        comp_item = SimpleNamespace(
            id="comp_small",
            name="Тест лот конкурент",
            price=98,
            status=ItemStatus.APPROVED,
            is_mine=False,
            user=SimpleNamespace(id="other-seller"),
            category=SimpleNamespace(id="cat_small"),
        )

        async def _plk_search(**kwargs):
            if kwargs.get("user_id") == "me-1":
                return SimpleNamespace(items=[own_item], has_next_page=False, end_cursor=None)
            return SimpleNamespace(items=[own_item, comp_item], has_next_page=False, end_cursor=None)

        plk_items = SimpleNamespace(search=AsyncMock(side_effect=_plk_search), update=AsyncMock())
        plk_bridge = SimpleNamespace(
            is_connected=True,
            account_id="me-1",
            _account=SimpleNamespace(items=plk_items),
        )
        rules = [
            {
                "key": "playerok:small_lot",
                "marketplace": "playerok",
                "alias": "small_lot",
                "name": "Тест лот 100",
                "enabled": True,
                "category_id": "cat_small",
                "min_price_rub": 97.0,
                "max_price_rub": 150.0,
                "match_keywords": ("тест",),
                "exclude_keywords": (),
            }
        ]
        settings = {
            "step_rub": 1,
            "max_drop_rub": 20,
            "raise_back": True,
            "only_premium_playerok": False,
            "lot_cooldown_min": 5,
        }
        afk_custom = [
            {
                "alias": "telegram_bot_custom",
                "enabled": True,
                "name": "Telegram-бот на Python под ключ",
                "keywords": ["telegram-бот"],
            },
            {
                "alias": "small_lot",
                "enabled": True,
                "name": "Тест лот 100",
                "keywords": ["тест лот 100"],
            },
        ]
        results, errors = await run_playerok_dumping_pass(
            playerok_bridge=plk_bridge,
            rules=rules,
            settings=settings,
            state={},
            main_products=[],
            afk_products=afk_custom,
            dry_run=False,
            force=True,
            now_ts=1000.0,
            request_delay_s=0.0,
        )
        self.assertEqual(errors, [])
        self.assertEqual(plk_items.update.await_count, 0)
        self.assertEqual(results[0]["action"], "at_floor")

    async def test_playerok_dumping_never_raises_price(self) -> None:
        own_item = SimpleNamespace(
            id="my_tg",
            name="Telegram-бот на Python под ключ",
            price=700,
            raw_price=779,
            status=ItemStatus.APPROVED,
            priority=ItemPriority.DEFAULT,
            category=SimpleNamespace(id="cat_tg"),
        )
        comp_item = SimpleNamespace(
            id="comp_tg",
            name="Telegram-бот на Python",
            price=765,
            status=ItemStatus.APPROVED,
            is_mine=False,
            user=SimpleNamespace(id="other-seller"),
            category=SimpleNamespace(id="cat_tg"),
        )

        async def _plk_search(**kwargs):
            if kwargs.get("user_id") == "me-1":
                return SimpleNamespace(items=[own_item], has_next_page=False, end_cursor=None)
            return SimpleNamespace(items=[own_item, comp_item], has_next_page=False, end_cursor=None)

        plk_items = SimpleNamespace(search=AsyncMock(side_effect=_plk_search), update=AsyncMock())
        plk_bridge = SimpleNamespace(
            is_connected=True,
            account_id="me-1",
            _account=SimpleNamespace(items=plk_items),
        )
        rules = [
            {
                "key": "playerok:telegram_bot_custom",
                "marketplace": "playerok",
                "alias": "telegram_bot_custom",
                "name": "Telegram-бот на Python под ключ",
                "enabled": True,
                "category_id": "cat_tg",
                "min_price_rub": 662.0,
                "max_price_rub": 950.0,
                "match_keywords": ("telegram",),
                "exclude_keywords": (),
            }
        ]
        settings = {
            "step_rub": 1,
            "max_drop_rub": 20,
            "raise_back": True,
            "only_premium_playerok": False,
            "lot_cooldown_min": 5,
        }
        afk_custom = [
            {
                "alias": "telegram_bot_custom",
                "enabled": True,
                "name": "Telegram-бот на Python под ключ",
                "keywords": ["telegram-бот"],
            },
            {
                "alias": "small_lot",
                "enabled": True,
                "name": "Тест лот 100",
                "keywords": ["тест лот 100"],
            },
        ]
        results, errors = await run_playerok_dumping_pass(
            playerok_bridge=plk_bridge,
            rules=rules,
            settings=settings,
            state={},
            main_products=[],
            afk_products=afk_custom,
            dry_run=False,
            force=True,
            now_ts=1000.0,
            request_delay_s=0.0,
        )
        self.assertEqual(errors, [])
        self.assertEqual(plk_items.update.await_count, 0)
        self.assertEqual(results[0]["action"], "ok")
        self.assertEqual(results[0]["target_price"], 700)
        self.assertFalse(results[0]["applied"])

    async def test_funpay_fractional_step_0_2_undercut(self) -> None:
        cfg = _make_config()
        my_lot = SimpleNamespace(
            id=84511270,
            description="Twitch Drops Dead by Daylight",
            price=3.33,
            subcategory=SimpleNamespace(id=3001),
        )
        pub_own = SimpleNamespace(
            id=84511270,
            description="Twitch Drops Dead by Daylight",
            price=3.33,
            html='<a class="tc-item" data-online="1" data-auto="1"><div class="media-user-name">MyShop</div></a>',
        )
        pub_comp = SimpleNamespace(
            id=99900011,
            description="Twitch Drops Dead by Daylight быстрая выдача",
            price=3.00,
            html='<a class="tc-item" data-online="1" data-auto="1"><div class="media-user-name">CompShop</div></a>',
        )

        saved_posts = []

        async def _fp_method(method, endpoint, headers, payload, raise_not_200=False):
            if method == "get" and "offerEdit" in endpoint:
                return SimpleNamespace(status_code=200, text=edit_html)
            if method == "post" and endpoint == "lots/offerSave":
                saved_posts.append(dict(payload))
                return SimpleNamespace(status_code=200, json=lambda: {"error": False})
            raise AssertionError(f"Unexpected call: {method} {endpoint}")

        edit_html = (
            '<form>'
            '<input name="csrf_token" value="tok123">'
            '<input name="offer_id" value="84511270">'
            '<input name="node_id" value="3001">'
            '<input name="price" value="3.33">'
            '<input name="active" type="checkbox" checked>'
            '</form>'
        )
        fp_acc = SimpleNamespace(
            id=777111,
            username="MyShop",
            csrf_token="tok123",
            phpsessid="sess123",
            is_initiated=True,
            get_user=AsyncMock(return_value=SimpleNamespace(get_lots=lambda: [my_lot])),
            get_subcategory_public_lots=AsyncMock(return_value=[pub_own, pub_comp]),
            method=AsyncMock(side_effect=_fp_method),
        )
        fp_bridge = FunPayBridge(cfg.funpay_golden_key)
        fp_bridge._account = fp_acc
        fp_bridge._connected = True
        fp_bridge.account_id = 777111
        fp_bridge.username = "MyShop"

        rules = [
            {
                "key": "funpay:twitch_drops_dead_by_daylight",
                "marketplace": "funpay",
                "alias": "twitch_drops_dead_by_daylight",
                "name": "Twitch Drops DbD",
                "enabled": True,
                "node_id": 3001,
                "min_price_rub": 1.0,
                "max_price_rub": 5.0,
                "match_keywords": ("drops", "dead by daylight"),
                "exclude_keywords": (),
            }
        ]
        settings = {
            "step_rub": 0.2,
            "max_drop_rub": 0,
            "raise_back": True,
            "only_online_funpay": True,
            "lot_cooldown_min": 0,
        }
        afk_custom = [
            {
                "alias": "twitch_drops_dead_by_daylight",
                "enabled": True,
                "name": "Twitch Drops Dead by Daylight",
                "keywords": ["dead by daylight"],
            }
        ]
        results, errors = await run_funpay_dumping_pass(
            funpay_bridge=fp_bridge,
            rules=rules,
            settings=settings,
            state={},
            main_products=[],
            afk_products=afk_custom,
            dry_run=False,
            force=True,
            now_ts=2000.0,
            request_delay_s=0.0,
        )

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["action"], "lower")
        self.assertTrue(results[0]["applied"])
        self.assertAlmostEqual(results[0]["target_price"], 2.8)
        self.assertEqual(len(saved_posts), 1)
        self.assertEqual(saved_posts[0]["price"], "2.80")

    async def test_playerok_dumping_skips_category_scan_when_already_at_floor(self) -> None:
        own_item = SimpleNamespace(
            id="my_adobe",
            name="Adobe Express Premium 12 месяцев",
            price=90,
            raw_price=90,
            status=ItemStatus.APPROVED,
            priority=ItemPriority.DEFAULT,
            category=SimpleNamespace(id="cat_adobe"),
        )
        plk_items = SimpleNamespace(
            search=AsyncMock(return_value=SimpleNamespace(items=[own_item], has_next_page=False, end_cursor=None)),
            update=AsyncMock(),
        )
        plk_bridge = SimpleNamespace(
            is_connected=True,
            account_id="me-1",
            _account=SimpleNamespace(items=plk_items),
        )
        rules = [
            {
                "key": "playerok:adobe_express_12m",
                "marketplace": "playerok",
                "alias": "adobe_express_12m",
                "name": "Adobe Express Premium 12 месяцев",
                "enabled": True,
                "category_id": "cat_adobe",
                "min_price_rub": 90.0,
                "max_price_rub": 200.0,
                "match_keywords": ("express",),
                "exclude_keywords": (),
            }
        ]
        settings = {
            "step_rub": 1,
            "max_drop_rub": 20,
            "raise_back": True,
            "only_premium_playerok": False,
            "lot_cooldown_min": 5,
        }
        results, errors = await run_playerok_dumping_pass(
            playerok_bridge=plk_bridge,
            rules=rules,
            settings=settings,
            state={},
            main_products=[],
            afk_products=_sample_afk_products(),
            dry_run=False,
            force=True,
            now_ts=1000.0,
            request_delay_s=0.0,
        )
        self.assertEqual(errors, [])
        # Only 1 search call (to list own items); category scan must be skipped.
        self.assertEqual(plk_items.search.await_count, 1)
        self.assertEqual(plk_items.update.await_count, 0)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["action"], "ok")
        self.assertEqual(results[0]["target_price"], 90)

    async def test_funpay_dumping_breaks_node_scan_on_429(self) -> None:
        my_lot_1 = SimpleNamespace(
            id=111,
            price=2.44,
            description="Dota 2 конфиг + FPS пак: autoexec, бинды рун и параметры запуска",
            subcategory=SimpleNamespace(id=504),
        )
        my_lot_2 = SimpleNamespace(
            id=222,
            price=3.04,
            description="Превью YouTube / Аватарка / Обложка / Баннер с ИИ",
            subcategory=SimpleNamespace(id=1533),
        )
        fp_acc = SimpleNamespace(
            id=777111,
            username="MyShop",
            csrf_token="tok123",
            phpsessid="sess123",
            is_initiated=True,
            get_user=AsyncMock(return_value=SimpleNamespace(get_lots=lambda: [my_lot_1, my_lot_2])),
            get_subcategory_public_lots=AsyncMock(side_effect=RuntimeError("Статус-код ответа: 429")),
            method=AsyncMock(),
        )
        fp_bridge = FunPayBridge("test_golden_key_1234567890")
        fp_bridge._account = fp_acc
        fp_bridge._connected = True
        fp_bridge.account_id = 777111
        fp_bridge.username = "MyShop"
        rules = [
            {
                "key": "funpay:dota2_fps_pack",
                "marketplace": "funpay",
                "alias": "dota2_fps_pack",
                "name": "Dota 2 FPS",
                "enabled": True,
                "node_id": 504,
                "min_price_rub": 1.0,
                "max_price_rub": 15.0,
                "match_keywords": ("dota",),
                "exclude_keywords": (),
            },
            {
                "key": "funpay:ai_design_cover",
                "marketplace": "funpay",
                "alias": "ai_design_cover",
                "name": "AI Design",
                "enabled": True,
                "node_id": 1533,
                "min_price_rub": 1.0,
                "max_price_rub": 150.0,
                "match_keywords": ("дизайн",),
                "exclude_keywords": (),
            },
        ]
        settings = {
            "step_rub": 0.2,
            "max_drop_rub": 0,
            "raise_back": True,
            "only_online_funpay": False,
            "lot_cooldown_min": 0,
        }
        afk_custom = [
            {
                "alias": "dota2_fps_pack",
                "enabled": True,
                "name": "Dota 2 Конфиг + FPS Пак",
                "keywords": ["dota 2 конфиг"],
            },
            {
                "alias": "ai_design_cover",
                "enabled": True,
                "name": "AI-дизайн: превью",
                "keywords": ["превью youtube"],
            },
        ]
        results, errors = await run_funpay_dumping_pass(
            funpay_bridge=fp_bridge,
            rules=rules,
            settings=settings,
            state={},
            main_products=[],
            afk_products=afk_custom,
            dry_run=False,
            force=True,
            now_ts=2000.0,
            request_delay_s=0.0,
        )
        self.assertEqual(results, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("429", errors[0])
        self.assertEqual(fp_acc.get_subcategory_public_lots.await_count, 1)


if __name__ == "__main__":
    unittest.main()
