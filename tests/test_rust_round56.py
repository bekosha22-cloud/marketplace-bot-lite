"""Regression tests for the Rustmas preassigned wave and warehouse."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import rust_round56 as rust
import rust_trial
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock
import twitch_supply
from db import OrderDB


def campaign():
    now = datetime.now(timezone.utc)
    return dict(campaign_id="sim56", name="Rustmas", game_name="Rust", game_slug="rust",
                status="ACTIVE", starts_at=(now - timedelta(hours=1)).isoformat(),
                ends_at=(now + timedelta(days=2)).isoformat(), max_minutes=360, total_drops=6,
                drops=[dict(drop_id=f"r{i}", name=name, required_minutes=i*60)
                       for i, name in enumerate(rust.REWARDS, 1)],
                farm_enabled=True, product_alias=rust.ALIAS, auto_promote=True)


def claims(camp):
    return [dict(campaign_id=camp["campaign_id"], drop_id=d["drop_id"], drop_name=d["name"],
                 game_name="Rust", state="confirmed") for d in camp["drops"]]


class RustWaveTests(unittest.TestCase):
    def test_gate_pins_one_verified_account_until_full_set(self):
        with tempfile.TemporaryDirectory() as folder:
            db = OrderDB(Path(folder) / "gate.db")
            key = rust_trial.trial_key("sim56")
            db.set_setting(rust_trial.SETTING, "sim56")
            batch = [dict(a, target_campaign_id="sim56", auth_token="dummy",
                          password="test", login_verified_at=None) for a in self.accounts]
            batch.append(dict(batch[0], id=100, assigned_product_alias="other", target_campaign_id="other"))
            def plan():
                return rust_trial.restrict(db, [a["id"] for a in batch], batch, [self.camp], True)
            self.assertEqual(plan(), [100])
            batch[1]["login_verified_at"] = "ok"
            self.assertEqual(plan(), [1,100])
            batch[0]["login_verified_at"] = "ok"
            self.assertEqual(plan(), [1,100])
            batch[1]["login_verified_at"] = None
            self.assertEqual(plan(), [100])
            batch[1]["login_verified_at"] = "ok"
            drops = [Obj(**d, is_claimed=True) for d in self.camp["drops"]]
            live = Obj(campaign_id="sim56", drops=drops)
            rust_trial.record_success(db, batch[0], live)
            self.assertEqual(db.get_setting(key), "1")
            drops[-1].is_claimed = False
            rust_trial.record_success(db, batch[1], live)
            self.assertEqual(plan(), [1,100])
            drops[-1].is_claimed = True
            rust_trial.record_success(db, batch[1], live)
            self.assertEqual(db.get_setting(key), "passed")

    def setUp(self):
        self.camp = campaign()
        self.accounts = [dict(status="idle", proxy="test", assigned_product_alias=rust.ALIAS,
                              target_campaign_id="", id=i) for i in range(18)]

    def plan(self, camps):
        catalog = [dict(alias=rust.ALIAS, funpay_lot=dict(node_id=1))]
        return twitch_supply.plan(self.accounts, camps, catalog, {}, {}, "", True)

    def test_only_eligible_accounts(self):
        self.accounts.extend([dict(self.accounts[0], id=21, proxy=""),
                              dict(self.accounts[0], id=22, assigned_product_alias="manual_owner"),
                              dict(self.accounts[0], id=23, status="promoted"),
                              dict(self.accounts[0], id=24, target_campaign_id="other")])
        jobs = self.plan([self.camp])
        self.assertEqual([a["id"] for a, c in jobs], list(range(18)))
        for account, camp in jobs:
            account["target_campaign_id"] = camp["campaign_id"]
        self.assertFalse(self.plan([self.camp]))

    def test_complete_active_general_set_only(self):
        drops = self.camp["drops"]
        for changes in [dict(starts_at=self.camp["ends_at"]), dict(status="EXPIRED"),
                        dict(farm_enabled=False), dict(drops=drops[:-1]),
                        dict(drops=drops[:-1]+[dict(drops[-1], name="Other")]),
                        dict(drops=drops[:-1]+[dict(drops[-1], drop_id="r1")])]:
            self.assertFalse(self.plan([dict(self.camp, **changes)]))

    def test_door_rename_does_not_replace_another_reward(self):
        self.camp["drops"][4]["name"] = "Frozen Garage Door"
        self.assertEqual(len(self.plan([self.camp])), 18)
        self.camp["drops"][4]["name"] = "Christmas Frozen Garage Door"
        self.assertEqual(len(self.plan([self.camp])), 18)
        self.camp["drops"][5]["name"] = "Frozen Garage Door"
        self.assertFalse(self.plan([self.camp]))

    def test_rewards_are_per_campaign(self):
        rewards = claims(self.camp)
        acc = dict(self.accounts[0], target_campaign_id="sim56", claimed_drops=rewards)
        related = [dict(self.camp, campaign_id="other"), self.camp]
        self.assertEqual(twitch_supply.complete_rewards(acc, related), list(rust.REWARDS))
        rewards[-1].update(campaign_id="other")
        self.assertFalse(twitch_supply.complete_rewards(acc, related))
        rewards[-1].update(campaign_id="sim56", state="awaiting_link")
        self.assertFalse(twitch_supply.complete_rewards(acc, related))
        self.assertEqual(twitch_supply.complete_rewards(acc, related, allow_awaiting_link=True), list(rust.REWARDS))

    def test_stock_requires_six_on_same_account(self):
        with tempfile.TemporaryDirectory() as folder:
            db = OrderDB(Path(folder) / "test.db")
            db.upsert_twitch_accounts([dict(username="tester", auth_token="test")])
            db.upsert_twitch_campaign(self.camp)
            with db._connect(immediate=True) as conn:
                conn.execute("CREATE TRIGGER rust56_full_set BEFORE INSERT ON afk_stock_items "
                             "BEGIN SELECT RAISE(ABORT,'old guard'); END")
                rust.install_guard(conn)
            aid = db.list_twitch_accounts()[0]["id"]
            db.update_twitch_account(aid, assigned_product_alias=rust.ALIAS, target_campaign_id="sim56")
            rewards = claims(self.camp)

            def insert(rows, login="tester"):
                db.update_twitch_account(aid, claimed_drops=rows)
                return db.promote_twitch_account_to_afk_stock(
                    aid, product_alias=rust.ALIAS, delivery_payload=f"Twitch: {login}:test")

            for invalid in [rewards[:-1], rewards[:-1]+rewards[:1],
                            rewards[:-1]+[dict(rewards[-1], campaign_id="55")],
                            rewards[:-1]+[dict(rewards[-1], state="pending")]]:
                with self.assertRaises(sqlite3.IntegrityError):
                    insert(invalid)
            with self.assertRaises(sqlite3.IntegrityError):
                insert(rewards, "someone_else")
            self.assertTrue(insert(rewards)["ok"])
            self.assertFalse(insert(rewards)["ok"])
            import stock_guard
            import json
            db.set_setting(stock_guard.SETTING, json.dumps({rust.ALIAS: "rust56"}))
            self.assertEqual(db.count_afk_stock(rust.ALIAS)[rust.ALIAS], 1)
            rewards[-1]["state"] = "awaiting_link"
            db.update_twitch_account(aid, claimed_drops=rewards)
            self.assertEqual(db.count_afk_stock(rust.ALIAS)[rust.ALIAS], 1)
            rewards[-1]["state"] = "pending"
            db.update_twitch_account(aid, claimed_drops=rewards)
            self.assertIsNone(db.claim_afk_stock_items(rust.ALIAS, 1, "blocked"))


class SupplierTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_after_restart_ignores_own_and_system_and_redacts(self):
        with tempfile.TemporaryDirectory() as folder:
            db = OrderDB(Path(folder) / "watch.db")
            db.set_setting(rust_trial.REQUEST, "20")
            db.set_setting(rust_trial.SUPPLIER, "123")
            history = [Obj(id=i, author_id=author, type="NON_SYSTEM", text="private-test")
                       for i, author in [(19,2),(20,1),(21,0),(22,1)]]
            bridge = Obj(is_connected=True, account_id=1,
                         _account=Obj(get_chat_history=AsyncMock(return_value=history)))
            notify = AsyncMock()
            watcher = rust_trial.SupplierWatch(db, bridge, notify)
            self.assertFalse(watcher.incoming("playerok","123"))
            self.assertFalse(watcher.incoming("funpay","124"))
            self.assertTrue(watcher.incoming("funpay","123"))
            await watcher.check()
            notify.assert_not_awaited()
            history.append(Obj(id=23, author_id=2, type="NON_SYSTEM", text="private-test"))
            await watcher.check()
            await rust_trial.SupplierWatch(db, bridge, notify).check()
            notify.assert_awaited_once()
            self.assertNotIn("private-test", notify.await_args.args[0])
