import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock
import drop_status
import order_sync
import twitch_supply
from db import OrderDB


class DropTests(unittest.IsolatedAsyncioTestCase):
    async def test_rust_claim_batch_checks_same_campaign_and_stops_after_three(self):
        acc = dict(id=9, claimed_drops=[])
        drops = [Obj(drop_id=str(i), claim_id=str(i), can_claim=True, is_completed=True,
                     required_minutes=60, is_claimed=False, name=str(i)) for i in range(6)]
        camp = Obj(campaign_id="r", game_name="Rust", name="Rust", drops=drops, is_account_connected=False)
        verified = [Obj(drop_id=str(i), is_claimed=True) for i in range(6)]
        client = Obj(claim_drop=AsyncMock(return_value=True),
                     fetch_inventory_and_campaigns=AsyncMock(return_value=[
                         Obj(campaign_id="other", drops=verified), Obj(campaign_id="r", drops=verified[:5])]))
        service = Obj(db=Mock())
        self.assertEqual(len(await drop_status.refresh(service, acc, client, [camp])), 5)
        client.fetch_inventory_and_campaigns.assert_awaited_once()
        self.assertFalse(drop_status.is_campaign_ready(acc, camp))
        for _ in range(3):
            acc["claimed_drops"][-1]["retry_at"] = 0
            await drop_status.refresh(service, acc, client, [camp])
        self.assertEqual(client.claim_drop.await_count, 8)
        drops[-1].is_claimed = True
        await drop_status.refresh(service, acc, client, [camp])
        self.assertEqual(drop_status.counts(acc)["confirmed"], 6)

    async def test_rust_claim_rejected_until_inventory_confirms(self):
        from twitch_gql import TwitchGQLClient, ClaimVerificationRequired
        client = Obj(gql_request=AsyncMock(return_value={
            "errors": [{"message": "failed integrity check"}], "data": {"claimDropRewards": None}}))
        with self.assertRaises(ClaimVerificationRequired):
            await TwitchGQLClient.claim_drop(client, "test")
        acc = dict(id=9, claimed_drops=[dict(campaign_id="r", drop_id="0", state="awaiting_link")])
        drops = [Obj(drop_id=str(i), claim_id="test", can_claim=True, is_completed=True,
                     required_minutes=60, is_claimed=False, name=str(i)) for i in range(6)]
        camp = Obj(campaign_id="r", game_name="Rust", name="Rust", drops=drops, is_account_connected=False)
        service = Obj(db=Mock())
        client.claim_drop = AsyncMock(side_effect=ClaimVerificationRequired())
        for _ in range(2):
            await drop_status.refresh(service, acc, client, [camp])
        client.claim_drop.assert_awaited_once()
        self.assertFalse(drop_status.is_campaign_ready(acc, camp))
        self.assertEqual(drop_status.ready_drop_names(acc, camp), [])
        for drop in drops:
            drop.is_claimed = True
        self.assertEqual(len(await drop_status.refresh(service, acc, client, [camp])), 6)
        self.assertTrue(drop_status.is_campaign_ready(acc, camp))
        self.assertTrue(all("claim_error" not in row for row in acc["claimed_drops"]))

    async def test_link_then_confirm(self):
        acc = dict(id=5, claimed_drops=[])
        client = Obj(claim_drop=AsyncMock(return_value=True))
        service = Obj(db=Mock())
        d = Obj(drop_id='d', claim_id='t', can_claim=True, is_completed=True, is_claimed=False, name='one')
        c = Obj(campaign_id='c', game_name='g', name='n', drops=[d], is_account_connected=False)
        for _ in range(2):
            self.assertFalse(await drop_status.refresh(service, acc, client, [c]))
        self.assertFalse(d.is_claimed)
        client.claim_drop.assert_awaited_once()
        self.assertEqual(drop_status.counts(acc)['awaiting_link'], 1)
        c.is_account_connected = True
        await drop_status.refresh(service, acc, client, [c])
        self.assertEqual(drop_status.counts(acc)['pending'], 1)
        d.is_claimed = True
        self.assertEqual(await drop_status.refresh(service, acc, client, [c]), ['g: one'])
        self.assertEqual(drop_status.counts(acc)['confirmed'], 1)
        self.assertFalse(await drop_status.refresh(service, acc, client, [c]))

    async def test_backoff(self):
        acc = dict(id=1, claimed_drops=[])
        client = Obj(claim_drop=AsyncMock(side_effect=TimeoutError()))
        d = Obj(drop_id='d', claim_id='t', can_claim=True, is_completed=True, is_claimed=False, name='one')
        c = Obj(campaign_id='c', game_name='g', name='n', drops=[d], is_account_connected=False)
        for _ in range(2):
            await drop_status.refresh(Obj(db=Mock()), acc, client, [c])
        client.claim_drop.assert_awaited_once()
        self.assertEqual(drop_status.counts(acc)['pending'], 1)

    def test_no_mix(self):
        camp = dict(campaign_id='one', drops=[dict(drop_id='d', name='gift', required_minutes=1)])
        for cid, status in [('two','confirmed'), ('one','awaiting_link'), ('one','pending')]:
            acc = dict(claimed_drops=[dict(campaign_id=cid,drop_id='d',state=status)])
            self.assertFalse(twitch_supply.complete_rewards(acc, [camp]))


class SyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = OrderDB(Path(tmp.name)/'orders.db')
        with self.db._connect() as conn:
            for name in ['pending_orders','afk_deliveries']:
                fields = conn.execute('pragma table_info('+name+')').fetchall()
                values = {r[1]: '' for r in fields if r[3] and not r[5]}
                values.update(marketplace='playerok',external_ref='PLK-123')
                if name=='pending_orders':
                    values['state']='awaiting_id'
                else:
                    values.update(status='send_failed', sale_price_rub=90, profit_rub=30)
                conn.execute('insert into '+name+'('+','.join(values)+') values('+','.join('?' for _ in values)+')',tuple(values.values()))

    def apply(self, status):
        return order_sync.reconcile(self.db,'playerok','PLK-123',status)

    def test_sent(self):
        self.assertTrue(self.apply('SENT'))
        self.assertFalse(self.apply('SENT'))
        self.assertEqual(self.db.get_afk_delivery_by_ref('PLK-123')['status'],'ignored')
        self.assertTrue(self.apply('ROLLED_BACK'))
        self.assertFalse(self.apply('ROLLED_BACK'))
        self.assertEqual(self.db.get_pending_by_ref('PLK-123')['state'],'cancelled')

    def test_closed(self):
        self.assertFalse(self.apply('PAID'))
        self.assertTrue(self.apply('CLOSED'))
        self.assertFalse(self.apply('CLOSED'))
        self.assertEqual(self.db.get_pending_by_ref('PLK-123')['state'],'completed')

    def test_terminal_refund(self):
        self.assertTrue(self.apply('REFUNDED'))
        self.assertFalse(self.apply('SENT'))
        self.assertEqual(self.db.get_afk_delivery_by_ref('PLK-123')['status'],'refunded')
