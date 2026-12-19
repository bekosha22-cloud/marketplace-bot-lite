import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from db import OrderDB
import rust_claim_only as rc
from twitch_gql import TwitchCampaignInfo, TwitchDropItem


class ClaimOnlyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = OrderDB(Path(tmp.name) / "check.db")
        self.db.upsert_twitch_accounts([dict(username="fixture", auth_token="test")])
        with self.db._connect() as conn:
            conn.execute("UPDATE twitch_accounts SET id=82,twitch_user_id='fixture-id'")
        self.db.update_twitch_account(82, target_campaign_id=rc.CAMPAIGN,
            assigned_product_alias=rc.rust.ALIAS, claimed_drops=[
                dict(campaign_id=rc.CAMPAIGN, drop_id=str(i), state="awaiting_link", attempts=3)
                for i in range(6)] + [dict(campaign_id="previous", drop_id="old", state="confirmed")])
        self.client = Mock(login="fixture", user_id="fixture-id", validate_token=AsyncMock(),
                           claim_drop=AsyncMock(return_value=True), close=AsyncMock(),
                           last_claim_status="ELIGIBLE_FOR_ALL", fetch_inventory_and_campaigns=AsyncMock())
        self.factory = Mock(return_value=self.client)
        self.sleep = AsyncMock()
        self.db.set_setting(rc.SETTING, rc.CAMPAIGN)
        self.db.upsert_twitch_campaign(self.camp().to_db_dict())

    def camp(self, claimed=0):
        start = (rc.now()-timedelta(hours=8)).isoformat()
        end = (rc.now()+timedelta(hours=2)).isoformat()
        return TwitchCampaignInfo(campaign_id=rc.CAMPAIGN, name="Rustmas", game_name="Rust",
            game_id="1", game_slug="rust", status="ACTIVE", starts_at=start, ends_at=end,
            is_account_connected=False, drops=[
                TwitchDropItem(str(i), name, (i+1)*60, (i+1)*60, start, end,
                               i < claimed, "test"+str(i), inventory_claim_id=True)
                for i, name in enumerate(rc.rust.REWARDS)])

    async def test_retry_after_restart_reads_only_then_confirms(self):
        self.client.fetch_inventory_and_campaigns.side_effect = [
            [self.camp()], [self.camp(2)], [self.camp(2)], [self.camp(2)], [self.camp(6)]]
        for expected in [(2,6), (2,0), (6,0)]:
            self.assertEqual(await rc.check(self.db, self.factory, self.sleep), expected)
        self.assertEqual(self.client.claim_drop.await_count, 6)
        account = self.db.get_twitch_account(82)
        self.assertEqual(account["status"], "idle")
        self.assertEqual(account["claimed_drops"][-1]["campaign_id"], "previous")
        self.assertTrue(all(x["state"] == "confirmed" for x in account["claimed_drops"]))
        self.assertEqual(self.db.count_afk_stock(rc.rust.ALIAS)[rc.rust.ALIAS], 0)

    async def test_never_send_unknown_ids_or_unearned_rewards(self):
        camp = self.camp(4)
        camp.drops[4].inventory_claim_id = False
        camp.drops[5].current_minutes = 359
        self.client.fetch_inventory_and_campaigns.return_value = [camp]
        self.assertEqual(await rc.check(self.db, self.factory, self.sleep), (4,0))
        camp.drops[5].drop_id = "different"
        with self.assertRaises(rc.Stop):
            await rc.check(self.db, self.factory, self.sleep)
        self.client.claim_drop.assert_not_awaited()

    async def test_recheck_old_accepted_once_and_confirm_late(self):
        earlier = (rc.now()-timedelta(minutes=10)).isoformat()
        rows = self.db.get_twitch_account(82)["claimed_drops"]
        for row in rows[:6]:
            row.update(claim_only_at=earlier, claim_only_result="ELIGIBLE_FOR_ALL")
        rows[0].update(recheck_at=earlier, recheck_status="ELIGIBLE_FOR_ALL", claim_connected=False)
        rows[1].update(claim_only_result="UNKNOWN")
        rows[2].update(claim_only_result="DROP_INSTANCE_ALREADY_CLAIMED")
        rows[3].update(claim_connected=False)
        rows[4].update(claim_only_at=rc.now().isoformat())
        self.db.update_twitch_account(82, claimed_drops=rows)
        self.client.last_claim_connected = False
        self.client.fetch_inventory_and_campaigns.return_value = [self.camp()]
        for expected in [(0,1), (0,0)]:
            self.assertEqual(await rc.check(self.db, self.factory, self.sleep), expected)
        self.client.claim_drop.assert_awaited_once_with("test5")
        self.assertIn("По 3 наградам", rc.report(self.db,0))
        self.assertIn("Без ответа — 1", rc.report(self.db,0))
        self.client.fetch_inventory_and_campaigns.return_value = [self.camp(6)]
        self.assertEqual(await rc.check(self.db, self.factory, self.sleep), (6,0))
        self.assertEqual(rc.report(self.db,6), "в инвентаре Twitch 6/6")

    async def test_unlinked_credit_unlocks_remaining_rewards_once(self):
        self.client.last_claim_connected = False
        inventory = self.client.fetch_inventory_and_campaigns
        inventory.return_value = [self.camp()]
        for expected in [(0,6), (0,0)]:
            self.assertEqual(await rc.check(self.db, self.factory, self.sleep), expected)
        inventory.return_value = [self.camp(1)]
        self.client.claim_drop.reset_mock()
        for expected in [(1,5), (1,0)]:
            self.assertEqual(await rc.check(self.db, self.factory, self.sleep), expected)
        self.assertEqual([call.args[0] for call in self.client.claim_drop.await_args_list],
                         ["test"+str(i) for i in range(1,6)])
        inventory.return_value = [self.camp(6)]
        self.assertEqual(await rc.check(self.db, self.factory, self.sleep), (6,0))
        self.assertEqual(self.db.count_afk_stock(rc.rust.ALIAS)[rc.rust.ALIAS], 0)

    async def test_updated_link_stops_batch(self):
        self.client.fetch_inventory_and_campaigns.return_value = [self.camp()]
        self.client.last_claim_connected = True
        with self.assertRaises(rc.Stop):
            await rc.check(self.db, self.factory, self.sleep)
        self.client.claim_drop.assert_awaited_once()

    async def test_response_flags_and_eligibility(self):
        client = rc.TwitchGQLClient("fixture")
        answer = {"status":"ELIGIBLE_FOR_ALL", "isUserAccountConnected":False}
        client.gql_request = AsyncMock(return_value={"data":{"claimDropRewards":answer}})
        self.assertTrue(await client.claim_drop("test"))
        self.assertIs(client.last_claim_connected, False)
        del answer["isUserAccountConnected"]
        self.assertTrue(await client.claim_drop("test"))
        self.assertIsNone(client.last_claim_connected)
        raw = dict(id="test", requiredMinutesWatched=1, requiredSubs=1,
                   self=dict(currentMinutesWatched=1, dropInstanceID="instance", currentSubs=0))
        inv = {"dropCampaignsInProgress":[dict(id="c",game={"name":"Rust"},timeBasedDrops=[raw])]}
        client.gql_request.return_value = [{"data":{"currentUser":{"inventory":inv}}}, {}]
        for subs, met, expected in [(0,True,False), (1,False,False), (1,True,True)]:
            raw["self"].update(currentSubs=subs, hasPreconditionsMet=met)
            camps = await client.fetch_inventory_and_campaigns(include_details=False)
            self.assertEqual(camps[0].drops[0].can_claim,expected)

    async def test_guard_on_verification_even_after_restart(self):
        self.client.fetch_inventory_and_campaigns.return_value = [self.camp()]
        self.client.claim_drop.side_effect = rc.ClaimVerificationRequired()
        with self.assertRaises(rc.ClaimVerificationRequired):
            await rc.check(self.db, self.factory, self.sleep)
        with self.assertRaises(rc.Stop):
            await rc.check(self.db, self.factory, self.sleep)
        self.client.claim_drop.assert_awaited_once()

    async def test_timeout_does_not_replay(self):
        self.client.fetch_inventory_and_campaigns.return_value = [self.camp()]
        self.client.claim_drop.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await rc.check(self.db, self.factory, self.sleep)
        self.client.claim_drop.side_effect = None
        self.assertEqual(await rc.check(self.db, self.factory, self.sleep), (0,5))
        self.assertEqual(self.client.claim_drop.await_count, 6)

    async def test_refuse_linked_mismatched_or_stocked(self):
        camp = self.camp()
        camp.is_account_connected = True
        self.client.fetch_inventory_and_campaigns.return_value = [camp]
        with self.assertRaises(rc.Stop):
            await rc.check(self.db, self.factory, self.sleep)
        self.client.user_id = "other"
        with self.assertRaises(rc.Stop):
            await rc.check(self.db, self.factory, self.sleep)
        self.db.add_afk_stock_items(rc.rust.ALIAS, ["Twitch: fixture:test"])
        self.factory.reset_mock()
        with self.assertRaises(rc.Stop):
            await rc.check(self.db, self.factory, self.sleep)
        self.factory.assert_not_called()
        self.client.claim_drop.assert_not_awaited()

    async def test_restart_after_terminal_state_does_not_repeat_notice(self):
        self.db.update_twitch_account(82, status="promoted")
        notify = AsyncMock()
        await rc.run(self.db, notify)
        await rc.run(self.db, notify)
        notify.assert_awaited_once()
        self.assertTrue(self.db.get_setting(rc.STOP))
