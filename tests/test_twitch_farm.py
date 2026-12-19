import asyncio
import json
import rust_round56 as rust
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from afk_service import AfkDeliveryService, auto_hide_afk_lot, auto_publish_afk_lot
from config import Config
from db import OrderDB
from twitch_farmer import (
    TwitchFarmService,
    ensure_twitch_afk_product,
    format_twitch_delivery_payload,
    parse_proxies_text,
    parse_twitch_accounts_text,
)
from twitch_gql import (
    TwitchCampaignInfo,
    TwitchDropItem,
    TwitchGQLClient,
    TwitchStreamInfo,
)


def _make_config() -> Config:
    return Config(
        s2t_api_key="k.s",
        funpay_golden_key="",
        usdt_rub_rate=85.0,
        dry_run=False,
        telegram_bot_token="",
        telegram_admin_id=None,
        funpay_poll_delay=5.0,
        auto_ask_buyer=True,
        withdraw_batch_rub=1000.0,
        afk_enabled=True,
        twitch_farm_enabled=True,
        twitch_watch_interval_s=15.0,
        twitch_inventory_interval_s=60.0,
        twitch_max_accounts_per_proxy=2,
        twitch_auto_promote=True,
    )


class _FakeResponse:
    def __init__(self, status: int, *, json_data: Any = None, text_data: str = ""):
        self.status = status
        self._json = json_data
        self._text = text_data if text_data else (json.dumps(json_data) if json_data is not None else "")

    async def text(self) -> str:
        return self._text

    async def json(self) -> Any:
        return self._json if self._json is not None else json.loads(self._text)

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class _FakeSession:
    def __init__(self, handler):
        self._handler = handler
        self.closed = False

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        return self._handler("POST", url, kwargs)

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        return self._handler("GET", url, kwargs)

    def head(self, url: str, **kwargs: Any) -> _FakeResponse:
        return self._handler("HEAD", url, kwargs)

    async def close(self) -> None:
        self.closed = True


class TestTwitchParsersAndDB(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db = OrderDB(self.tmp_dir / "tw_test.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_accounts_and_proxies(self) -> None:
        raw_accounts = """
        # comment
        user1:pass1:mail1@x.com:mpass1:tok11111111111111111111|127.0.0.1:8080:u:p
        user2:pass2:tok22222222222222222222
        auth-token=tok33333333333333333333
        user4:pass4:mail4@x.com:mpass4:tok44444444444444444444 socks5://puser:ppass@10.0.0.1:1080
        mail5@x.com:user5:pass5:oauth:tok55555555555555555555:123456789
        """
        parsed = parse_twitch_accounts_text(raw_accounts)
        self.assertEqual(len(parsed), 5)
        self.assertEqual(parsed[0]["username"], "user1")
        self.assertEqual(parsed[0]["email"], "mail1@x.com")
        self.assertEqual(parsed[0]["auth_token"], "tok11111111111111111111")
        self.assertEqual(parsed[0]["proxy"], "http://u:p@127.0.0.1:8080")
        self.assertEqual(parsed[1]["username"], "user2")
        self.assertEqual(parsed[1]["password"], "pass2")
        self.assertEqual(parsed[2]["auth_token"], "tok33333333333333333333")
        self.assertEqual(parsed[3]["proxy"], "socks5://puser:ppass@10.0.0.1:1080")
        self.assertEqual(parsed[4]["email"], "mail5@x.com")
        self.assertEqual(parsed[4]["username"], "user5")
        self.assertEqual(parsed[4]["password"], "pass5")
        self.assertEqual(parsed[4]["auth_token"], "tok55555555555555555555")

        proxies = parse_proxies_text("1.2.3.4:8080\n5.6.7.8:1080:u:p\nsocks5://a:b@9.9.9.9:1080\n1.2.3.4:8080")
        self.assertEqual(
            proxies,
            ["http://1.2.3.4:8080", "http://u:p@5.6.7.8:1080", "socks5://a:b@9.9.9.9:1080"],
        )

    def test_db_proxy_balancing_and_atomic_promotion(self) -> None:
        res = self.db.upsert_twitch_accounts(
            [
                {"username": "acc1", "password": "p1", "auth_token": "tok1"},
                {"username": "acc2", "password": "p2", "auth_token": "tok2"},
                {"username": "acc3", "password": "p3", "auth_token": "tok3"},
                {"username": "acc4", "password": "p4", "auth_token": ""},
            ]
        )
        self.assertEqual(res, {"added": 3, "updated": 0, "skipped": 1})
        self.db.add_twitch_proxies(["http://1.1.1.1:8000", "http://2.2.2.2:8000"])
        assigned = self.db.assign_twitch_proxies(max_per_proxy=2)
        self.assertEqual(assigned, 3)

        accs = self.db.list_twitch_accounts()
        px_counts: dict[str, int] = {}
        for a in accs:
            px_counts[a["proxy"]] = px_counts.get(a["proxy"], 0) + 1
        self.assertLessEqual(max(px_counts.values()), 2)

        prom1 = self.db.promote_twitch_account_to_afk_stock(
            accs[0]["id"],
            product_alias="twitch_drops_rust",
            delivery_payload="Twitch: acc1:p1 | Дропы (Rust): AK47 Skin",
        )
        self.assertTrue(prom1["ok"])
        self.assertEqual(prom1["total_stock"], 1)

        prom2 = self.db.promote_twitch_account_to_afk_stock(
            accs[0]["id"],
            product_alias="twitch_drops_rust",
            delivery_payload="duplicate",
        )
        self.assertFalse(prom2["ok"])
        self.assertTrue(prom2["already_promoted"])
        self.assertEqual(self.db.count_afk_stock("twitch_drops_rust")["twitch_drops_rust"], 1)


class TestTwitchGQLAndFarmFlow(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)
        self.db = OrderDB(self.tmp_dir / "farm_test.db")
        self.config = _make_config()
        self.afk_file = self.tmp_dir / "afk_products.json"
        self.afk_file.write_text("[]", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    async def test_gql_client_parses_campaigns_claims_and_watches(self) -> None:
        now = datetime.now(timezone.utc)
        st = (now - timedelta(hours=1)).isoformat()
        en = (now + timedelta(hours=5)).isoformat()
        claimed_calls: list[str] = []
        head_calls: list[str] = []

        def handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
            if url == "https://id.twitch.tv/oauth2/validate":
                return _FakeResponse(
                    200,
                    json_data={"client_id": "kimne78kx3ncx6brgo4mv6wki5h1ko", "login": "farmer1", "user_id": "999"},
                )
            if url == "https://gql.twitch.tv/gql":
                body = kwargs["json"]
                if isinstance(body, list):
                    op_names = [q.get("operationName") for q in body]
                    if op_names == ["Inventory", "ViewerDropsDashboard"]:
                        return _FakeResponse(
                            200,
                            json_data=[
                                {
                                    "data": {
                                        "currentUser": {
                                            "inventory": {
                                                "dropCampaignsInProgress": [
                                                    {
                                                        "id": "camp1",
                                                        "name": "Rust Round 40",
                                                        "status": "ACTIVE",
                                                        "startAt": st,
                                                        "endAt": en,
                                                        "game": {"id": "263490", "name": "Rust", "displayName": "Rust", "slug": "rust"},
                                                        "self": {"isAccountConnected": False},
                                                        "allow": {"isEnabled": True, "channels": []},
                                                        "timeBasedDrops": [
                                                            {
                                                                "id": "drop1",
                                                                "name": "Garage Door",
                                                                "requiredMinutesWatched": 60,
                                                                "startAt": st,
                                                                "endAt": en,
                                                                "self": {
                                                                    "currentMinutesWatched": 60,
                                                                    "dropInstanceID": "999#camp1#drop1",
                                                                    "isClaimed": False,
                                                                },
                                                                "benefitEdges": [
                                                                    {"benefit": {"id": "b1", "name": "Garage Door Skin", "distributionType": "DIRECT_ENTITLEMENT"}}
                                                                ],
                                                                "preconditionDrops": [],
                                                            }
                                                        ],
                                                    }
                                                ],
                                                "gameEventDrops": [],
                                            }
                                        }
                                    }
                                },
                                {
                                    "data": {
                                        "currentUser": {
                                            "dropCampaigns": [
                                                {
                                                    "id": "camp1",
                                                    "name": "Rust Round 40",
                                                    "status": "ACTIVE",
                                                    "startAt": st,
                                                    "endAt": en,
                                                    "game": {"id": "263490", "name": "Rust", "displayName": "Rust", "slug": "rust"},
                                                }
                                            ]
                                        }
                                    }
                                },
                            ],
                        )
                    if op_names[0] == "DropCampaignDetails":
                        return _FakeResponse(
                            200,
                            json_data=[{"data": {"user": {"dropCampaign": None}}}],
                        )
                    if op_names[0] == "DropsHighlightService_AvailableDrops":
                        return _FakeResponse(
                            200,
                            json_data=[{"data": {"channel": {"viewerDropCampaigns": [{"id": "camp1"}]}}}],
                        )
                elif isinstance(body, dict):
                    op = body.get("operationName")
                    if op == "DropsPage_ClaimDropRewards":
                        claimed_calls.append(body["variables"]["input"]["dropInstanceID"])
                        return _FakeResponse(200, json_data={"data": {"claimDropRewards": {"status": "ELIGIBLE_FOR_ALL"}}})
                    if op == "DirectoryPage_Game":
                        return _FakeResponse(
                            200,
                            json_data={
                                "data": {
                                    "game": {
                                        "streams": {
                                            "edges": [
                                                {
                                                    "node": {
                                                        "id": "br1",
                                                        "viewersCount": 1200,
                                                        "title": "DROPS ON",
                                                        "game": {"id": "263490", "name": "Rust", "displayName": "Rust"},
                                                        "broadcaster": {"id": "555", "login": "ruststreamer", "displayName": "RustStreamer"},
                                                    }
                                                }
                                            ]
                                        }
                                    }
                                }
                            },
                        )
                    if op == "PlaybackAccessToken":
                        return _FakeResponse(
                            200,
                            json_data={"data": {"streamPlaybackAccessToken": {"signature": "sig", "value": "val"}}},
                        )
            if "usher.ttvnw.net" in url:
                return _FakeResponse(200, text_data="#EXTM3U\nhttps://edge.ttvnw.net/low.m3u8\n")
            if url == "https://edge.ttvnw.net/low.m3u8":
                return _FakeResponse(200, text_data="#EXTM3U\nhttps://edge.ttvnw.net/seg1.ts\n")
            if method == "HEAD" and url == "https://edge.ttvnw.net/seg1.ts":
                head_calls.append(url)
                return _FakeResponse(200)
            raise AssertionError(f"Unexpected request: {method} {url}")

        sess = _FakeSession(handler)
        client = TwitchGQLClient("tok_valid", session=sess)
        v = await client.validate_token()
        self.assertEqual(v["login"], "farmer1")

        camps = await client.fetch_inventory_and_campaigns()
        self.assertEqual(len(camps), 1)
        self.assertTrue(camps[0].drops[0].can_claim)

        ok = await client.claim_drop(str(camps[0].drops[0].claim_id))
        self.assertTrue(ok)
        self.assertEqual(claimed_calls, ["999#camp1#drop1"])

        stream = await client.find_live_channel_for_campaign(camps[0])
        self.assertIsNotNone(stream)
        assert stream is not None
        self.assertEqual(stream.channel_login, "ruststreamer")
        self.assertTrue(stream.drops_enabled)

        hb = await client.send_watch_heartbeat(stream)
        self.assertTrue(hb)
        self.assertEqual(head_calls, ["https://edge.ttvnw.net/seg1.ts"])

    async def test_end_to_end_farm_promote_and_afk_delivery(self) -> None:
        self.db.upsert_twitch_accounts(
            [{"username": "rustacc1", "password": "pw1", "email": "e1@m.com", "email_password": "ep1", "auth_token": "tok1"}]
        )
        now = datetime.now(timezone.utc)
        st = (now - timedelta(hours=1)).isoformat()
        en = (now + timedelta(hours=5)).isoformat()
        finished_camp = TwitchCampaignInfo(
            campaign_id="camp_rust",
            name="Rust Drops Round 56",
            game_id="263490",
            game_name="Rust",
            game_slug="rust",
            status="ACTIVE",
            starts_at=st,
            ends_at=en,
            is_account_connected=False,
            drops=[
                TwitchDropItem(
                    drop_id=f"d{i}",
                    name=name,
                    required_minutes=60,
                    current_minutes=60,
                    starts_at=st,
                    ends_at=en,
                    is_claimed=False,
                    claim_id=f"100#camp_rust#d{i}",
                ) for i, name in enumerate(rust.REWARDS, 1)
            ],
        )

        class _MockClient:
            def __init__(self, auth_token: str = "", *, proxy: str = ""):
                self.login = "rustacc1"
                self.user_id = "100"

            async def validate_token(self) -> dict[str, Any]:
                return {"login": "rustacc1", "user_id": "100"}

            async def fetch_inventory_and_campaigns(self, *, include_details: bool = True) -> list[TwitchCampaignInfo]:
                for drop in finished_camp.drops:
                    drop.is_claimed = True
                return [finished_camp]

            async def claim_drop(self, drop_instance_id: str) -> bool:
                return drop_instance_id == "100#camp_rust#d1"

            async def close(self) -> None:
                return None

        afk_service = AfkDeliveryService(self.db, self.config, [], products_path=self.afk_file)
        notifications: list[str] = []

        async def notify(msg: str) -> None:
            notifications.append(msg)

        farm = TwitchFarmService(
            self.db,
            self.config,
            afk_service=afk_service,
            products_path=self.afk_file,
            on_notify=notify,
            client_factory=_MockClient,  # type: ignore[arg-type]
        )

        scan_res = await farm.scan_campaigns_once()
        self.assertTrue(scan_res["ok"])
        prod = ensure_twitch_afk_product("Rust", campaign_name=finished_camp.name, products_path=self.afk_file)
        self.db.update_twitch_campaign("camp_rust", farm_enabled=True, product_alias=prod["alias"])
        afk_service.reload_products()

        # Run one worker pass cleanly
        farm._running = True
        acc = self.db.list_twitch_accounts()[0]
        self.db.update_twitch_account(acc["id"], assigned_product_alias=rust.ALIAS, target_campaign_id="camp_rust")
        await asyncio.wait_for(farm._run_account_worker(acc["id"], stagger_s=0.0), timeout=8)
        farm._running = False

        updated_acc = self.db.get_twitch_account(acc["id"])
        assert updated_acc is not None
        self.assertEqual(updated_acc["status"], "promoted")
        self.assertEqual(updated_acc["assigned_product_alias"], "twitch_drops_rust")
        self.assertEqual(self.db.count_afk_stock("twitch_drops_rust")["twitch_drops_rust"], 1)
        self.assertTrue(any("дофармил дропы" in n for n in notifications))

        # Now simulate FunPay order matching the auto-created AFK product!
        delivery_res = afk_service.prepare_delivery(
            external_ref="FP-TW-1001",
            marketplace="funpay",
            chat_id="chat-tw-1",
            buyer_username="buyer1",
            lot_description="Twitch Drops Rust | Готовый аккаунт + автовыдача 24/7",
            sale_price_rub=150.0,
            quantity=1,
        )
        self.assertTrue(delivery_res["handled"])
        self.assertTrue(delivery_res["ready_to_send"])
        self.assertIn("rustacc1:pw1", delivery_res["message_text"])
        for reward in rust.REWARDS:
            self.assertIn(reward, delivery_res["message_text"])
        self.assertEqual(self.db.count_afk_stock("twitch_drops_rust")["twitch_drops_rust"], 0)

    async def test_delivery_payload_and_preconfigured_campaign_auto_enable(self) -> None:
        with_mail_pass = format_twitch_delivery_payload(
            {"username": "u1", "password": "p1", "email": "e1@x.com", "email_password": "ep1", "auth_token": "tok1"},
            game_name="Rust",
            drops=["Door"],
        )
        self.assertIn("Почта: e1@x.com:ep1", with_mail_pass)
        self.assertNotIn("auth-token:", with_mail_pass)

        no_mail_pass = format_twitch_delivery_payload(
            {"username": "u2", "password": "p2", "email": "e2@x.com", "email_password": "", "auth_token": "tok2"},
            game_name="Rust",
            drops=["Door"],
        )
        self.assertIn("auth-token: tok2", no_mail_pass)
        self.assertIn("Почта: e2@x.com", no_mail_pass)

        ensure_twitch_afk_product("Rust", campaign_name="Rust Round", products_path=self.afk_file)
        self.db.upsert_twitch_accounts([{"username": "scanner1", "auth_token": "tok_scan"}])
        now = datetime.now(timezone.utc)
        rust_camp = TwitchCampaignInfo(
            campaign_id="camp_rust_auto",
            name="Rust Rivals",
            game_id="263490",
            game_name="Rust",
            game_slug="rust",
            status="ACTIVE",
            starts_at=(now - timedelta(hours=1)).isoformat(),
            ends_at=(now + timedelta(hours=5)).isoformat(),
            is_account_connected=False,
        )

        class _ScanClient:
            def __init__(self, auth_token: str = "", *, proxy: str = ""):
                self.login = "scanner1"
                self.user_id = "777"

            async def validate_token(self) -> dict[str, Any]:
                return {"login": "scanner1", "user_id": "777"}

            async def fetch_inventory_and_campaigns(self, *, include_details: bool = True) -> list[TwitchCampaignInfo]:
                return [rust_camp]

            async def close(self) -> None:
                return None

        farm = TwitchFarmService(
            self.db,
            self.config,
            products_path=self.afk_file,
            client_factory=_ScanClient,  # type: ignore[arg-type]
        )
        scan_res = await farm.scan_campaigns_once()
        self.assertTrue(scan_res["ok"])
        saved_camp = self.db.get_twitch_campaign("camp_rust_auto")
        assert saved_camp is not None
        self.assertTrue(saved_camp["farm_enabled"])
        self.assertEqual(saved_camp["product_alias"], "twitch_drops_rust")

    async def test_one_account_one_campaign_pinning_and_proxy_queue(self) -> None:
        now = datetime.now(timezone.utc)
        st = (now - timedelta(hours=1)).isoformat()
        en1 = (now + timedelta(hours=3)).isoformat()
        en2 = (now + timedelta(hours=8)).isoformat()

        # Campaign 1 (ending soonest) has NO live stream; Campaign 2 HAS a live stream.
        camp1 = TwitchCampaignInfo(
            campaign_id="camp_offline",
            name="Offline Game Drops",
            game_id="1",
            game_name="OfflineGame",
            game_slug="offline",
            status="ACTIVE",
            starts_at=st,
            ends_at=en1,
            is_account_connected=False,
            drops=[
                TwitchDropItem(
                    drop_id="d_off",
                    name="OffSkin",
                    required_minutes=60,
                    current_minutes=0,
                    starts_at=st,
                    ends_at=en1,
                    is_claimed=False,
                    claim_id=None,
                )
            ],
        )
        camp2 = TwitchCampaignInfo(
            campaign_id="camp_live",
            name="Rust Drops",
            game_id="263490",
            game_name="Rust",
            game_slug="rust",
            status="ACTIVE",
            starts_at=st,
            ends_at=en2,
            is_account_connected=False,
            drops=[
                TwitchDropItem(
                    drop_id="d_live",
                    name="RustSkin",
                    required_minutes=60,
                    current_minutes=0,
                    starts_at=st,
                    ends_at=en2,
                    is_claimed=False,
                    claim_id=None,
                )
            ],
        )

        self.db.upsert_twitch_campaign(
            {"campaign_id": "camp_offline", "name": "Offline Game Drops", "game_name": "OfflineGame", "status": "ACTIVE", "starts_at": st, "ends_at": en1, "farm_enabled": True}
        )
        self.db.upsert_twitch_campaign(
            {"campaign_id": "camp_live", "name": "Rust Drops", "game_name": "Rust", "status": "ACTIVE", "starts_at": st, "ends_at": en2, "farm_enabled": True}
        )
        self.db.add_twitch_proxies(["http://10.0.0.1:8000"])
        self.db.upsert_twitch_accounts(
            [
                {"username": "u_px1", "auth_token": "tok_px1"},
                {"username": "u_px2", "auth_token": "tok_px2"},
                {"username": "u_wait", "auth_token": "tok_wait"},
            ]
        )
        self.config.twitch_max_accounts_per_proxy = 2
        self.config.twitch_require_proxy = True

        class _PinMockClient:
            def __init__(self, auth_token: str = "", *, proxy: str = ""):
                self.auth_token = auth_token
                self.login = ""
                self.user_id = "123"

            async def validate_token(self) -> dict[str, Any]:
                return {"login": self.auth_token.replace("tok_", "u_"), "user_id": "123"}

            async def fetch_inventory_and_campaigns(self, *, include_details: bool = True) -> list[TwitchCampaignInfo]:
                return [camp1, camp2]

            async def find_live_channel_for_campaign(self, campaign: TwitchCampaignInfo) -> TwitchStreamInfo | None:
                if campaign.campaign_id == "camp_live":
                    return TwitchStreamInfo(
                        channel_id="90",
                        channel_login="rust_ch",
                        display_name="RustCH",
                        broadcast_id="bc1",
                        game_id="263490",
                        game_name="Rust",
                        viewers_count=500,
                        title="Drops!",
                    )
                return None

            async def get_channel_stream(self, channel_login: str) -> TwitchStreamInfo | None:
                return None

            async def send_watch_heartbeat(self, stream: TwitchStreamInfo) -> bool:
                return True

            async def send_spade_minute_watched(self, stream: TwitchStreamInfo) -> bool:
                return True

            async def close(self) -> None:
                return None

        farm = TwitchFarmService(
            self.db,
            self.config,
            products_path=self.afk_file,
            client_factory=_PinMockClient,  # type: ignore[arg-type]
        )
        # Verify coordinator assigns max 2 accounts to the 1 proxy and leaves u_wait unspawned
        self.db.assign_twitch_proxies(2)
        accs_before = self.db.list_twitch_accounts()
        self.assertTrue(accs_before[0]["proxy"])
        self.assertTrue(accs_before[1]["proxy"])
        self.assertEqual(accs_before[2]["proxy"], "")

        # Run worker once on acc 0 until it picks camp_live and locks target_campaign_id
        farm._running = True
        worker_task = farm._run_account_worker(accs_before[0]["id"], stagger_s=0.0)
        import asyncio
        t = asyncio.create_task(worker_task)
        await asyncio.sleep(0.15)
        farm._running = False
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass

        acc0 = self.db.get_twitch_account(accs_before[0]["id"])
        assert acc0 is not None
        self.assertEqual(acc0["target_campaign_id"], "camp_live")
        # Now verify pinned account will NOT switch back to camp_offline even if selected
        cands = farm._select_candidate_campaigns(
            acc0,
            [camp1, camp2],
            {c["campaign_id"]: c for c in self.db.list_twitch_campaigns()},
        )
        self.assertEqual([c.campaign_id for c, _ in cands], ["camp_live"])

    async def test_auto_publish_and_hide_both_marketplaces(self) -> None:
        ensure_twitch_afk_product("Rust", campaign_name="Rust Round", products_path=self.afk_file)
        afk_service = AfkDeliveryService(self.db, self.config, [], products_path=self.afk_file)
        afk_service.reload_products()
        afk_service.set_enabled("twitch_drops_rust", False)

        class _MockFP:
            is_connected = True

            def __init__(self) -> None:
                self.published: list[tuple[str, int | None]] = []
                self.hidden: list[str] = []

            async def publish_lot_by_alias(self, alias: str, catalog, *, is_afk: bool = True, amount: int | None = None):
                self.published.append((alias, amount))
                return {"ok": True, "action": "created", "offer_id": None, "node_id": 1747}

            async def deactivate_lot_by_alias(self, alias: str, catalog, *, is_afk: bool = True):
                self.hidden.append(alias)
                return {"ok": True, "offer_id": 999}

        class _MockPLK:
            is_connected = True

            def __init__(self) -> None:
                self.published: list[str] = []
                self.hidden: list[str] = []

            async def publish_lot_by_alias(self, alias: str, catalog, *, is_afk: bool = True, priority: str = "free"):
                self.published.append(alias)
                return {"ok": True, "action": "created", "item_id": "plk-1"}

            async def deactivate_lot_by_alias(self, alias: str, catalog, *, is_afk: bool = True):
                self.hidden.append(alias)
                return {"ok": True, "item_id": "plk-1"}

        fp = _MockFP()
        plk = _MockPLK()
        pub_res = await auto_publish_afk_lot(
            alias="twitch_drops_rust",
            afk_service=afk_service,
            funpay_bridge=fp,
            playerok_bridge=plk,
            stock_count=4,
        )
        self.assertTrue(pub_res["ok"])
        self.assertEqual(fp.published, [("twitch_drops_rust", 4)])
        self.assertEqual(plk.published, ["twitch_drops_rust"])
        self.assertTrue(afk_service.afk_products[0]["enabled"])

        hide_res = await auto_hide_afk_lot(
            alias="twitch_drops_rust",
            afk_service=afk_service,
            funpay_bridge=fp,
            marketplace="playerok",
            playerok_bridge=plk,
        )
        self.assertTrue(hide_res["funpay_hidden"])
        self.assertTrue(hide_res["playerok_hidden"])
        self.assertEqual(fp.hidden, ["twitch_drops_rust"])
        self.assertEqual(plk.hidden, ["twitch_drops_rust"])
        self.assertFalse(afk_service.afk_products[0]["enabled"])

    async def test_direct_ip_cap_and_unlinked_claim_finish(self) -> None:
        self.config.twitch_require_proxy = False
        self.config.twitch_max_direct_accounts = 2
        farm = TwitchFarmService(self.db, self.config, products_path=self.afk_file)
        self.db.upsert_twitch_accounts(
            [
                {"username": "d1", "auth_token": "t1", "target_campaign_id": "c1"},
                {"username": "d2", "auth_token": "t2", "target_campaign_id": "c1"},
                {"username": "d3", "auth_token": "t3", "target_campaign_id": "c1"},
                {"username": "reserve1", "auth_token": "t4"},
            ]
        )
        accs = self.db.list_twitch_accounts()
        self.db.update_twitch_account(accs[0]["id"], status="farming", minutes_watched=10)
        self.db.update_twitch_account(accs[1]["id"], status="idle", minutes_watched=50)
        self.db.update_twitch_account(accs[2]["id"], status="farming", minutes_watched=90)
        accs = self.db.list_twitch_accounts()

        planned = farm._plan_active_account_ids(
            accs,
            [],
            require_proxy=False,
            max_direct=2,
        )
        # Reserve account without target_campaign_id excluded; 2 highest-priority slots chosen
        self.assertEqual(planned, [accs[2]["id"], accs[0]["id"]])

        # Reserve account with proxy is ALSO skipped when no campaign is farm_enabled
        self.db.update_twitch_account(accs[3]["id"], proxy="http://127.0.0.1:8888")
        accs_px = self.db.list_twitch_accounts()
        planned_px = farm._plan_active_account_ids(
            accs_px,
            [{"campaign_id": "c_off", "farm_enabled": False, "status": "ACTIVE"}],
            require_proxy=True,
            max_direct=0,
        )
        self.assertEqual(planned_px, [])

        # Legacy local entries alone must never override Twitch inventory.
        acc0 = dict(accs[0])
        acc0["claimed_drops"] = [{"drop_id": "drop_1", "drop_name": "D1"}]
        camp = TwitchCampaignInfo(
            campaign_id="c1",
            name="Test",
            game_id="1",
            game_name="WoW",
            game_slug="wow",
            status="ACTIVE",
            starts_at="",
            ends_at="",
            is_account_connected=False,
            drops=[
                TwitchDropItem(
                    drop_id="drop_1",
                    name="D1",
                    required_minutes=240,
                    current_minutes=240,
                    starts_at="",
                    ends_at="",
                    is_claimed=False,
                    claim_id=None,
                )
            ],
        )

        class _NoopClient:
            async def claim_drop(self, _did: str) -> bool:
                return False

        await farm._claim_and_record_drops(acc0, _NoopClient(), [camp])  # type: ignore[arg-type]
        self.assertFalse(camp.is_finished)

    async def test_native_funpay_auto_delivery_pushes_secrets_once(self) -> None:
        from afk_service import save_afk_products

        save_afk_products(
            [
                {
                    "alias": "twitch_drops_test_native",
                    "enabled": True,
                    "mode": "stock",
                    "name": "Native Test",
                    "keywords": ["native test"],
                    "cost_rub": 0.81,
                    "target_funpay_net_rub": 4.0,
                    "playerok_auto_publish": False,
                    "funpay_lot": {
                        "node_id": 3920,
                        "auto_delivery": True,
                        "summary_ru": "Native Test",
                        "summary_en": "Native Test",
                        "desc_ru": "Desc RU",
                        "desc_en": "Desc EN long enough",
                    },
                    "playerok_lot": {"title": "Native Test"},
                }
            ],
            self.afk_file,
        )
        self.db.add_afk_stock_items("twitch_drops_test_native", ["acc1:pw1", "acc2:pw2"])
        afk_service = AfkDeliveryService(self.db, self.config, [], products_path=self.afk_file)
        afk_service.reload_products()

        pushed_calls: list[list[str]] = []

        class _NativeFP:
            is_connected = True

            async def publish_lot_by_alias(
                self,
                alias: str,
                catalog,
                *,
                is_afk: bool = True,
                amount: int | None = None,
                secrets_lines: list[str] | None = None,
            ):
                pushed_calls.append(list(secrets_lines or []))
                return {"ok": True, "action": "updated", "offer_id": 777, "node_id": 3920}

        class _NeverPLK:
            is_connected = True

            async def publish_lot_by_alias(self, *args, **kwargs):
                raise AssertionError("Playerok should be skipped when playerok_auto_publish is False")

        res = await auto_publish_afk_lot(
            alias="twitch_drops_test_native",
            afk_service=afk_service,
            funpay_bridge=_NativeFP(),
            playerok_bridge=_NeverPLK(),
            stock_count=2,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["playerok"]["skipped"])
        self.assertEqual(pushed_calls, [["acc1:pw1", "acc2:pw2"]])
        # Both rows marked funpay_secrets so a future replenishment only sends new rows
        self.assertEqual(self.db.count_afk_stock("twitch_drops_test_native")["twitch_drops_test_native"], 0)
        self.assertEqual(self.db.list_available_afk_stock_items("twitch_drops_test_native"), [])

        # Simulate 3rd account promoted later -> only the 3rd row gets sent
        self.db.add_afk_stock_items("twitch_drops_test_native", ["acc3:pw3"])
        res2 = await auto_publish_afk_lot(
            alias="twitch_drops_test_native",
            afk_service=afk_service,
            funpay_bridge=_NativeFP(),
            playerok_bridge=_NeverPLK(),
            stock_count=1,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(pushed_calls[-1], ["acc3:pw3"])

        from funpay_listener import _compact_funpay_secret_line
        long_line = (
            "Twitch: user1:pass1 | auth-token: 1234567890abcdef1234567890abcd | "
            "Дропы (Marvel Rivals): Drop1, Drop2, Drop3, Drop4, Drop5, Drop6, Drop7, Drop8"
        )
        compacted = _compact_funpay_secret_line(long_line)
        self.assertLessEqual(len(compacted), 120)
        self.assertIn("auth-token: 1234567890abcdef1234567890abcd", compacted)
        self.assertNotIn("Drop1", compacted)

    async def test_dynamic_demand_waves_and_reserve_cap(self) -> None:
        from afk_service import save_afk_products

        now = datetime.now(timezone.utc)
        st = (now - timedelta(hours=1)).isoformat()
        en = (now + timedelta(hours=12)).isoformat()
        rust_prods = [
            {
                "alias": "twitch_drops_rust",
                "enabled": True,
                "mode": "stock",
                "name": "Rust Drops",
                "twitch_initial_batch": 3,
                "twitch_wave_size": 2,
                "twitch_restock_threshold": 2,
                "twitch_max_concurrent": 3,
                "twitch_max_total_accounts": 6,
                "twitch_min_unpinned_reserve": 2,
            }
        ]
        save_afk_products(rust_prods, self.afk_file)
        self.db.upsert_twitch_campaign(
            {
                "campaign_id": "camp_rust_dyn",
                "name": "Rust Round",
                "game_name": "Rust",
                "status": "ACTIVE",
                "starts_at": st,
                "ends_at": en,
                "farm_enabled": True,
                "product_alias": "twitch_drops_rust",
            }
        )
        self.db.upsert_twitch_accounts(
            [{"username": f"r_acc_{i}", "auth_token": f"tok_{i}", "proxy": f"http://10.0.0.{i}:8000"} for i in range(1, 9)]
        )
        farm = TwitchFarmService(self.db, self.config, products_path=self.afk_file)

        # Wave 1: initial batch = 3, leaving 5 clean reserve
        accs = self.db.list_twitch_accounts()
        camps = self.db.list_twitch_campaigns()
        waves1 = farm._allocate_dynamic_campaign_waves(
            accs, camps, rust_prods, self.db.get_afk_unsold_counts(), require_proxy=True
        )
        self.assertEqual(len(waves1), 1)
        self.assertEqual(waves1[0]["added"], 3)
        self.assertEqual(waves1[0]["reserve_left"], 5)
        planned1 = farm._plan_active_account_ids(
            accs, camps, require_proxy=True, max_direct=0, afk_products=rust_prods
        )
        self.assertEqual(len(planned1), 3)

        # Finish those 3 -> pushed to funpay_secrets (unsold=3 >= threshold 2 -> no new wave)
        self.db.add_afk_stock_items("twitch_drops_rust", ["s1", "s2", "s3"])
        avail = self.db.list_available_afk_stock_items("twitch_drops_rust")
        self.db.mark_afk_stock_funpay_secrets([x["id"] for x in avail])
        for a in accs[:3]:
            self.db.update_twitch_account(a["id"], status="promoted")

        accs = self.db.list_twitch_accounts()
        waves2_none = farm._allocate_dynamic_campaign_waves(
            accs, camps, rust_prods, self.db.get_afk_unsold_counts(), require_proxy=True
        )
        self.assertEqual(waves2_none, [])

        # Simulate 2 FunPay native sales -> unsold = 1 (< threshold 2) -> Wave +2 fires!
        self.db.create_or_get_afk_delivery(
            external_ref="FP-R-1",
            marketplace="funpay",
            chat_id="c1",
            buyer_username="b1",
            lot_description="Rust Drops",
            product_alias="twitch_drops_rust",
            product_name="Rust Drops",
            mode="stock",
            quantity=2,
            sale_price_rub=10.0,
            status="ignored",
            error_text="FunPay native auto_delivery enabled",
        )
        self.assertEqual(self.db.get_afk_unsold_counts()["twitch_drops_rust"], 1)
        waves2 = farm._allocate_dynamic_campaign_waves(
            accs, camps, rust_prods, self.db.get_afk_unsold_counts(), require_proxy=True
        )
        self.assertEqual(len(waves2), 1)
        self.assertEqual(waves2[0]["added"], 2)
        self.assertEqual(waves2[0]["reserve_left"], 3)

        # Finish + sell 2 more -> unsold = 1 -> Wave 3 only adds +1 because reserve cap = 2 (6 allocated, 2 left clean!)
        for a in accs[3:5]:
            self.db.update_twitch_account(a["id"], status="promoted")
        self.db.add_afk_stock_items("twitch_drops_rust", ["s4", "s5"])
        avail2 = self.db.list_available_afk_stock_items("twitch_drops_rust")
        self.db.mark_afk_stock_funpay_secrets([x["id"] for x in avail2])
        self.db.create_or_get_afk_delivery(
            external_ref="FP-R-2",
            marketplace="funpay",
            chat_id="c2",
            buyer_username="b2",
            lot_description="Rust Drops",
            product_alias="twitch_drops_rust",
            product_name="Rust Drops",
            mode="stock",
            quantity=2,
            sale_price_rub=10.0,
            status="ignored",
            error_text="FunPay native auto_delivery enabled",
        )
        accs = self.db.list_twitch_accounts()
        waves3 = farm._allocate_dynamic_campaign_waves(
            accs, camps, rust_prods, self.db.get_afk_unsold_counts(), require_proxy=True
        )
        self.assertEqual(len(waves3), 1)
        self.assertEqual(waves3[0]["added"], 1)
        self.assertEqual(waves3[0]["reserve_left"], 2)

    async def test_manual_login_before_scan_and_worker(self):
        from unittest.mock import Mock
        from twitch_gql import TwitchAuthError
        self.db.set_setting("twitch_require_manual_login", "1")
        self.db.upsert_twitch_accounts([dict(username="sample", auth_token="stub", password="dummy")])
        farm = TwitchFarmService(self.db, self.config, products_path=self.afk_file)
        farm._make_client = Mock(side_effect=AssertionError("unverified account"))
        aid = self.db.list_twitch_accounts()[0]["id"]
        self.assertFalse((await farm.scan_campaigns_once())["ok"])
        await farm._run_account_worker(aid)
        farm._make_client.assert_not_called()
        self.assertTrue(self.db.mark_twitch_login(aid, True))
        self.db.update_twitch_account(aid, twitch_user_id="1")
        acc = self.db.get_twitch_account(aid)
        self.assertTrue(farm._login_allowed(acc))
        for login, uid in [("other","1"), ("sample","2"), ("","1")]:
            with self.assertRaises(TwitchAuthError):
                farm._check_login_identity(acc, Mock(login=login, user_id=uid))
        self.db.upsert_twitch_accounts([dict(username="sample", auth_token="stub", password="changed")])
        self.assertFalse(farm._login_allowed(self.db.get_twitch_account(aid)))
        self.assertTrue(self.db.mark_twitch_login(aid, True))
        self.assertTrue(self.db.mark_twitch_login(aid, False))
        self.assertFalse(farm._login_allowed(self.db.get_twitch_account(aid)))
        self.db.update_twitch_account(aid, status="promoted")
        self.assertFalse(self.db.mark_twitch_login(aid, True))

    async def test_worker_handles_proxy_error_gracefully_with_backoff(self) -> None:
        import asyncio
        from unittest.mock import AsyncMock, patch

        farm = TwitchFarmService(self.db, self.config, products_path=self.afk_file)
        self.db.upsert_twitch_accounts([{"auth_token": "tok-proxy-1", "username": "px_user"}])
        acc = self.db.list_twitch_accounts()[0]
        attempts = {"n": 0}

        class _FakeClient:
            user_id = ""
            login = "px_user"

            async def validate_token(self) -> None:
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise RuntimeError("407 Proxy Authentication Required")
                farm._running = False
                raise asyncio.CancelledError()

            async def close(self) -> None:
                pass

        farm._running = True
        farm._make_client = lambda _acc: _FakeClient()
        with patch("twitch_farmer.asyncio.sleep", AsyncMock()):
            with self.assertRaises(asyncio.CancelledError):
                await farm._run_account_worker(acc["id"])
        self.assertEqual(attempts["n"], 2)
        updated = self.db.get_twitch_account(acc["id"])
        self.assertIn("407 Proxy Authentication Required", updated["last_error"])


if __name__ == "__main__":
    unittest.main()
