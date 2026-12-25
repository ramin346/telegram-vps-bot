from ipaddress import ip_address
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx
import bot
import database_backup
import nanvps


ORDER = dict(orderId="test-order", type="vps", status="active", expiresAt="2027-01-01T00:00:00Z",
             server=dict(hostname="test", ip="8.8.8.8", state="running", password="test-pass"),
             traffic=dict(outGb=0, allowanceGb=200))


class NanVPS(IsolatedAsyncioTestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        with patch.object(Path, "home", return_value=Path(home.name)):
            self.db, _ = bot.load_admins()
            self.cipher = bot.init_servers(self.db)
        self.addCleanup(self.db.close)
        p = patch.multiple(bot, create=True, ADMIN_DB=self.db, SERVER_CIPHER=self.cipher, MAIN_OWNER_ID=7)
        p.start()
        self.addCleanup(p.stop)
        self.msg = AsyncMock(text="nx_example")
        self.query = SimpleNamespace(data="nan:add", message=self.msg, answer=AsyncMock())
        self.update = SimpleNamespace(message=self.msg, callback_query=self.query,
                                      effective_chat=SimpleNamespace(type="private"), effective_user=SimpleNamespace(id=7))
        self.ctx = SimpleNamespace(user_data={})

    async def test_api(self):
        def handler(req):
            self.assertEqual(req.headers["Authorization"], "Bearer nx_example")
            if req.method == "GET":
                self.assertEqual(str(req.url), "https://api.nanvps.com/order")
                return httpx.Response(200, json=ORDER)
            self.assertEqual(req.url.path, "/order/action")
            self.assertEqual(req.content, b'{"action":"stop"}')
            return httpx.Response(200, json={"ok": True})
        client = httpx.AsyncClient
        with patch.object(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw)):
            self.assertEqual(await nanvps.request("nx_example"), ORDER)
            await nanvps.request("nx_example", "stop")
            with self.assertRaises(nanvps.APIError):
                await nanvps.request("nb_example")

    async def test_add_isolation_backup_and_inventory(self):
        await bot.nan_button(self.update, self.ctx)
        with patch.object(nanvps, "request", return_value=ORDER):
            await bot.handle_text(self.update, self.ctx)
            self.msg.delete.assert_awaited_once()
            self.assertNotIn("test-pass", str(self.msg.reply_text.await_args))
            self.assertNotIn("nx_example", str(self.ctx.user_data))
            key = self.ctx.user_data["nanvps"]["key"]
            self.assertEqual(nanvps.save(self.db, self.cipher, 7, "nx_example", ORDER, "8.8.8.8"), key)
            with self.assertRaises(nanvps.APIError):
                nanvps.credentials(self.db, self.cipher, 8, key)
            self.assertEqual(await bot.inventory_datacenter("nanvps", key, "test", 7, None), (["on"], []))
            rows, _ = await bot.inventory_datacenter("nanvps", key, "test", 7, ip_address("8.8.8.8"))
            self.assertTrue(rows)
            nonce = self.ctx.user_data["nanvps"]["nonce"]
            self.query.data = f"nx:{nonce}:save"
            await bot.nan_button(self.update, self.ctx)
            self.assertEqual(self.db.execute("SELECT name FROM server_folders").fetchone()[0], "NanVPS")
        snapshot = database_backup.snapshot(self.db)
        self.assertNotIn(b"nx_example", snapshot["nanvps_orders"][0][-1])
        archive = database_backup.export_file(snapshot, self.cipher, "test-password")
        database_backup.replace_data(self.db, database_backup.restore_file(archive, "test-password", self.cipher))
        self.assertEqual(nanvps.credentials(self.db, self.cipher, 7, key)[2], "nx_example")

    async def test_confirm_once_and_disconnect(self):
        key = nanvps.save(self.db, self.cipher, 7, "nx_example", ORDER, "8.8.8.8")
        async def click(action):
            self.query.data = "nx:" + self.ctx.user_data["nanvps"]["nonce"] + ":" + action
            await bot.nan_button(self.update, self.ctx)
        with patch.object(nanvps, "request", return_value=ORDER) as api:
            self.query.data = f"nan:view:{key}"
            await bot.nan_button(self.update, self.ctx)
            api.reset_mock()
            await click("reboot")
            api.assert_not_awaited()
            await click("confirm")
            await bot.nan_button(self.update, self.ctx)
            api.assert_awaited_once_with("nx_example", "reboot")
            self.query.data = f"nan:view:{key}"
            await bot.nan_button(self.update, self.ctx)
            api.reset_mock()
            await click("forget")
            await click("confirm")
            api.assert_not_awaited()
            self.assertFalse(self.db.execute("SELECT * FROM nanvps_orders").fetchall())

    async def click(self, action):
        if not action.startswith("nan:"):
            action = "nx:" + self.ctx.user_data["nanvps"]["nonce"] + ":" + action
        self.query.data = action
        await bot.nan_button(self.update, self.ctx)

    async def prepare(self):
        await self.click("nan:wallet")
        self.msg.text = "nb_example"
        await bot.handle_text(self.update, self.ctx)
        self.assertEqual(nanvps.wallet(self.db, self.cipher, 7), "nb_example")
        with self.assertRaises(nanvps.APIError):
            nanvps.wallet(self.db, self.cipher, 9)
        await self.click("nan:buy")
        for _ in range(4):
            await self.click("pick0")
        self.assertNotIn("nb_example", str(self.ctx.user_data))

    async def test_dual_save_and_restart(self):
        catalog = dict(plans=[dict(id="small", vcpu=1, ramMb=512, diskGb=10, regions=["ewr"],
                                   osFamilies=["debian"])], regions=[dict(id="ewr", city="Newark")],
                       os=[dict(id=1, name="Debian", family="debian")], periodsHours=[24])
        calls = []
        async def api(path, **kw):
            if path == "/buy":
                calls.append(kw["body"])
                return dict(orderId="test-order", token="nx_example")
            return {"/catalog": {"vps": catalog}, "/price": {"priceUsd": 1}, "/balance": {"balanceUsd": 5}}[path]
        with patch.object(nanvps, "commerce", api):
            await self.prepare()
            self.assertFalse(calls)
            await self.click("confirm")
            await bot.nan_button(self.update, self.ctx)
            self.assertEqual(calls, [dict(plan="small", region="ewr", os=1, hours=24, type="vps",
                                          payinCurrency="BALANCE", balanceToken="nb_example")])
        archive = database_backup.export_file(database_backup.snapshot(self.db), self.cipher, "test-password")
        database_backup.replace_data(self.db, database_backup.restore_file(archive, "test-password", self.cipher))
        self.assertEqual(nanvps.credentials(self.db, self.cipher, 7, 1)[2], "nx_example")
        self.ctx.bot = AsyncMock()
        with patch.object(nanvps, "request", side_effect=[dict(ORDER, server=None), ORDER]):
            await bot.nan_delivery_job(self.ctx)
            self.ctx.bot.send_message.assert_not_awaited()
            self.db.execute("UPDATE nanvps_pending SET due=0")
            await bot.nan_delivery_job(self.ctx)
            await bot.nan_delivery_job(self.ctx)
        self.ctx.bot.send_message.assert_awaited_once()
        self.assertEqual(self.ctx.bot.send_message.await_args.kwargs["chat_id"], 7)
        self.assertEqual(self.db.execute("SELECT host FROM servers").fetchall(), [("8.8.8.8",)])
        self.assertEqual(self.db.execute("SELECT name FROM server_folders").fetchone()[0], "NanVPS")
        self.assertFalse(self.db.execute("SELECT * FROM nanvps_pending").fetchall())

    async def test_renew_rechecks_cost(self):
        key = nanvps.save(self.db, self.cipher, 7, "nx_example", ORDER, "8.8.8.8")
        self.db.execute("INSERT INTO nanvps_balances VALUES(7,?)", (self.cipher.encrypt(b"nb_example"),))
        order = dict(ORDER, extend={"prices": {"24": 1}})
        with patch.object(nanvps, "request", return_value=order), patch.object(nanvps, "balance", return_value=5), \
                patch.object(nanvps, "commerce", return_value=ORDER) as api:
            for price in (2, 2):
                await self.click(f"nan:view:{key}")
                await self.click("extend")
                await self.click("pick0")
                order["extend"]["prices"]["24"] = price
                await self.click("confirm")
            api.assert_awaited_once_with("/extend", bearer="nx_example",
                                         body=dict(hours=24, balanceToken="nb_example", payinCurrency="BALANCE"))

    def plan(self, key, uid=7, **kw):
        p = dict(key=key, remote=str(key), domain=f"n{key}.example.com", city="Berlin",
                 version="v1", cap="5", ip=f"1.1.1.{key}", phase="wait", buy_at=1,
                 due=0, paused=False, form={"hours": 1}, panel="p", core=1, wallet="w",
                 price="1", renew_price="1", record=str(key))
        p.update(kw)
        bot.cycle_save(uid, p)
        return p

    def test_migrate_single_cycle_and_spend(self):
        import json
        import sqlite3
        with sqlite3.connect(":memory:") as db, patch.object(bot, "ADMIN_DB", db):
            db.execute("CREATE TABLE nan_cycles(user_id INTEGER PRIMARY KEY,data TEXT NOT NULL)")
            legacy = dict(domain="old.example.com", phase="overlap", new_key=4,
                          paused=True, day=bot.cycle_day(), spent="1.25", key=1, due=123)
            db.execute("INSERT INTO nan_cycles VALUES(?,?)", (7, json.dumps(legacy)))
            bot.init_cycles(db)
            bot.init_cycles(db)
            saved = bot.cycle_load(7)
            saved.pop("cycle_id")
            self.assertEqual(saved, legacy)
            self.assertEqual(bot.cycle_budget(7, bot.cycle_day()), (None, 1.25))
            self.plan(2)
            self.assertEqual(len(bot.cycle_plans(7)), 2)
            self.assertEqual(bot.cycle_budget(7, "tomorrow"), (None, 0))

    async def test_cycle_list_and_independent_controls(self):
        first = self.plan(1, new_key=12)
        second = self.plan(2)
        foreign = self.plan(3, uid=8)
        self.assertIsNone(bot.cycle_load(7, foreign["cycle_id"]))
        for key, domain in [(1, "x.example.com"), (12, "y.example.com"), (5, "N1.EXAMPLE.COM")]:
            with self.assertRaises(nanvps.APIError):
                self.plan(key, domain=domain)
        with patch.object(bot, "cycle_remaining", return_value="active"):
            await self.click("nan:cycles")
            buttons = self.msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertIn(first["domain"], buttons[0][0].text)
            self.assertIn(second["domain"], buttons[1][0].text)
            await self.click("plan" + str(second["cycle_id"]))
            await self.click("toggle")
            self.assertTrue(bot.cycle_load(7, second["cycle_id"])["paused"])
            self.assertEqual(bot.cycle_load(7, first["cycle_id"]), first)
            await self.click("plan" + str(second["cycle_id"]))
            await self.click("toggle")
            self.assertFalse(bot.cycle_load(7, second["cycle_id"])["paused"])
            await self.click("plan" + str(second["cycle_id"]))
            await self.click("drop")
            self.assertEqual(bot.cycle_plans(7), [first])
            self.assertEqual(bot.cycle_plans(8), [foreign])

    async def test_cycle_list_pages_and_shared_cap(self):
        for i in range(1, 10):
            self.plan(i)
        await self.click("nan:cycles")
        await self.click("cpage1")
        buttons = self.msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn("n9.example.com", buttons[0][0].text)
        for value, expected in [("2.5", "2.5"), ("نامحدود", None)]:
            await self.click("ccap")
            self.msg.text = value
            await bot.handle_text(self.update, self.ctx)
            self.assertEqual(bot.cycle_budget(7, bot.cycle_day()), (expected, 0))

    async def test_concurrent_cycles_share_funds_without_double_buy(self):
        import asyncio
        from contextlib import ExitStack
        from datetime import datetime, timezone
        self.plan(1)
        self.plan(2)
        self.db.execute("INSERT INTO nan_cycle_budget(user_id,cap) VALUES(7,'1')")
        self.ctx.bot = AsyncMock()
        async def purchase(path, **kwargs):
            self.assertEqual(path, "/buy")
            await asyncio.sleep(0)
            return dict(orderId="new", token="nx_new", priceUsd=1)
        expiry = datetime.fromtimestamp(bot.time.time()+3600, timezone.utc).isoformat()
        with ExitStack() as stack:
            def mock(obj, name, **kwargs):
                return stack.enter_context(patch.object(obj, name, **kwargs))
            mock(bot, "cycle_panel", return_value=("p","auth",1))
            mock(bot, "cycle_wallet", return_value="w")
            mock(bot, "cycle_records", side_effect=lambda uid,p: ("cf",{p["record"]:p["ip"]}))
            mock(bot, "cycle_origin", return_value=dict(expiresAt=expiry))
            mock(bot, "cycle_price", return_value=1)
            mock(nanvps, "wallet", return_value="nb_test")
            mock(nanvps, "balance", return_value=5)
            api = mock(nanvps, "commerce", side_effect=purchase)
            await asyncio.gather(bot.nan_cycle_job(self.ctx), bot.nan_cycle_job(self.ctx))
            api.assert_awaited_once()
        plans = bot.cycle_plans(7)
        self.assertCountEqual([p["phase"] for p in plans], ["delivery", "wait"])
        self.assertEqual(sum(p["paused"] for p in plans), 1)
        self.assertIn("سقف مشترک", next(p for p in plans if p["paused"])["note"])
        self.db.execute("DELETE FROM nan_cycles WHERE user_id=7")
        self.assertEqual(bot.cycle_budget(7, bot.cycle_day()), ("1", 1))
        self.assertFalse(bot.CYCLE_BUSY)

    async def test_unknown_charge_keeps_reservation_across_restart(self):
        first, second = self.plan(1), self.plan(2)
        day = bot.cycle_day()
        self.db.execute("INSERT INTO nan_cycle_budget(user_id,cap) VALUES(7,'2')")
        bot.cycle_charge(7, day, 2, first)
        bot.init_cycles(self.db)
        self.assertEqual(bot.cycle_load(7, first["cycle_id"])["phase"], "locked")
        with self.assertRaises(nanvps.APIError):
            bot.cycle_charge(7, day, 1, second)
        self.assertEqual(bot.cycle_load(7, second["cycle_id"]), second)
        self.assertEqual(bot.cycle_budget(7, day), ("2", 2))
        self.assertEqual(bot.cycle_budget(8, day), (None, 0))
        self.assertEqual(bot.cycle_budget(7, "tomorrow"), ("2", 0))

    async def test_slow_cycle_does_not_block_other_ticks(self):
        import asyncio
        self.plan(1)
        self.plan(2)
        self.ctx.bot = AsyncMock()
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def tick(uid, p, now):
            calls.append(p["key"])
            if p["key"] == 1:
                started.set()
                await release.wait()
                raise nanvps.APIError("isolated")
        with patch.object(bot, "cycle_tick", side_effect=tick):
            task = asyncio.create_task(bot.nan_cycle_job(self.ctx))
            await asyncio.wait_for(started.wait(), 2)
            await bot.nan_cycle_job(self.ctx)
            release.set()
            await task
        self.assertEqual(calls, [1,2,2])
        self.assertEqual([p["paused"] for p in bot.cycle_plans(7)], [True, False])

    async def test_edit_rates_requires_confirmation_and_keeps_limits_separate(self):
        self.plan(1, paused=True, price="0.01", renew_price="0.01")
        with patch.object(bot, "cycle_remaining", return_value="active"):
            await self.click("nan:cycles")
            await self.click("raterenew")
            for value in ("0", "6", "۰٫۰۲"):
                self.msg.text = value
                await bot.handle_text(self.update, self.ctx)
            self.assertNotIn("renew_limit", bot.cycle_load(7))
            await self.click("rateok")
            plan = bot.cycle_load(7)
            self.assertEqual(plan["price"], "0.01")
            self.assertEqual(plan["renew_limit"], "0.02")
            await self.click("ratebuy")
            self.msg.text = "0.03"
            await bot.handle_text(self.update, self.ctx)
            await self.click("rateok")
            plan = bot.cycle_load(7)
            self.assertEqual(plan["price"], "0.03")
            self.assertEqual(plan["renew_limit"], "0.02")
            self.assertTrue(plan["paused"])
            self.assertEqual(plan["cap"], "5")

    async def test_renew_two_cent_replacement_and_keep_daily_guard(self):
        await self.replacement_renewal(False)

    async def test_replacement_daily_only(self):
        await self.replacement_renewal(True)

    async def replacement_renewal(self, daily):
        from datetime import datetime, timezone
        from contextlib import ExitStack
        now = int(bot.time.time())
        def stamp(delta):
            return datetime.fromtimestamp(now+delta, timezone.utc).isoformat()
        p = self.plan(1, phase="check", new_key=2, new_remote="second", new_ip="1.1.1.2",
                      price="0.01", renew_price="0.01", started=now, overlap=600, cap="0.02")
        old = dict(ORDER, expiresAt=stamp(3500))
        new = dict(ORDER, orderId="second", server=dict(ORDER["server"], ip=p["new_ip"]),
                   expiresAt=stamp(800), extend={"prices":{"1":"0.02"}})
        with ExitStack() as stack:
            def mock(obj, name, **kwargs):
                return stack.enter_context(patch.object(obj, name, **kwargs))
            mock(bot,"cycle_panel",return_value=("p","auth",1))
            mock(bot,"cycle_wallet",return_value="w")
            mock(bot,"cycle_records",return_value=("cf",{"1":p["ip"]}))
            mock(bot,"cycle_origin",return_value=old)
            mock(bot,"nan_order",return_value=("new",new))
            mock(bot,"cycle_health")
            panel = AsyncMock()
            panel.nodes.return_value = [dict(address=p["new_ip"], status="connected", core_config_id=1)]
            mock(bot.pasarguard,"connect").return_value.__aenter__.return_value = panel
            mock(nanvps,"wallet",return_value="nb_test")
            mock(nanvps,"balance",return_value=5)
            mock(nanvps,"credentials",return_value=("second","new","nx_new"))
            api = mock(nanvps,"commerce",return_value=dict(orderId="second",priceUsd="0.02"))
            with self.assertRaisesRegex(nanvps.APIError,"تمدید جایگزین.*0.02.*0.01"):
                await bot.cycle_tick(7,p,now)
            p.update(renew_limit="0.01" if daily else "0.02", daily_renewals=daily, day=bot.cycle_day(), spent="0.01")
            with self.assertRaisesRegex(nanvps.APIError,"سقف روزانه"):
                await bot.cycle_tick(7,p,now)
            api.assert_not_awaited()
            p["spent"] = "0"
            await bot.cycle_tick(7,p,now)
            api.assert_awaited_once_with("/extend",bearer="nx_new",
                body=dict(hours=1,balanceToken="nb_test",payinCurrency="BALANCE"))
            self.assertEqual(p["spent"],"0.02")

    async def test_existing_replacement_uses_shorter_window_no_second_purchase(self):
        from datetime import datetime, timezone
        from contextlib import ExitStack
        now = int(bot.time.time())
        def stamp(delta):
            return datetime.fromtimestamp(now+delta, timezone.utc).isoformat()
        p = self.plan(1, phase="check", new_key=2, new_remote="second", new_ip="1.1.1.2",
                      started=now, overlap=1200, replace_at="0.08", zone="z")
        origin = dict(ORDER, expiresAt=stamp(500), extend={"prices":{"1":"0.08"}})
        new = dict(ORDER, orderId="second", server=dict(ORDER["server"],ip=p["new_ip"]),
                   expiresAt=stamp(3600), extend={"prices":{"1":"0.02"}})
        with ExitStack() as stack:
            def mock(obj, name, **kw):
                return stack.enter_context(patch.object(obj,name,**kw))
            mock(bot,"cycle_panel",return_value=("p","auth",1))
            mock(bot,"cycle_wallet",return_value="w")
            mock(bot,"cycle_records",return_value=("cf",{"1":p["ip"]}))
            mock(bot,"cycle_origin",return_value=origin)
            mock(bot,"nan_order",return_value=("new",new))
            mock(bot,"cycle_health")
            panel = AsyncMock()
            panel.nodes.return_value = [dict(address=p["new_ip"],status="connected",core_config_id=1)]
            mock(bot.pasarguard,"connect").return_value.__aenter__.return_value = panel
            api = mock(nanvps,"commerce")
            dns = mock(bot.cloudflare,"request",return_value={"result":{"content":p["new_ip"],"id":"r2"}})
            await bot.cycle_tick(7,p,now)
            api.assert_not_awaited()
            dns.assert_awaited_once()
            self.assertEqual(p["phase"],"overlap")
            self.assertEqual(p["due"],now+380)
            self.assertEqual(p["overlap"],1200)

    async def editor_plan(self, **options):
        defaults = dict(interval=10800, overlap=300, paused=True, buy_at=1900000000,
                        account=None, zone="old", spent="1.25", day=bot.cycle_day(),
                        form=dict(type="vps",hours=1,plan="old",region="de",os=1))
        plan = self.plan(1, **{**defaults, **options})
        remaining = patch.object(bot,"cycle_remaining",return_value="online")
        remaining.start()
        self.addCleanup(remaining.stop)
        await self.click("nan:cycles")
        await self.click("edit")
        return plan

    async def edit_value(self, action, value):
        await self.click(action)
        self.msg.text = value
        await bot.handle_text(self.update,self.ctx)

    async def test_editor_pause_preview_and_interval(self):
        old = await self.editor_plan(paused=False)
        self.assertFalse(bot.cycle_load(7)["paused"])
        await self.click("edpause")
        await self.edit_value("edinterval","۲")
        self.assertEqual(bot.cycle_load(7)["buy_at"],old["buy_at"])
        await self.click("edsave")
        updated = bot.cycle_load(7)
        self.assertTrue(updated["paused"])
        self.assertEqual(updated["interval"],7200)
        self.assertEqual(updated["buy_at"],old["buy_at"]-3600)
        for field in ("key","remote","ip","spent","record","cycle_id","form"):
            self.assertEqual(updated[field],old[field])

    async def test_editor_cancel_invalid_and_stale(self):
        old = await self.editor_plan()
        await self.edit_value("edinterval","22")
        self.assertEqual(self.ctx.user_data["nanvps"]["step"],"edit_input")
        await self.click("edit")
        await self.edit_value("edoverlap","40")
        await self.click("edit")
        self.assertEqual(bot.cycle_load(7),old)
        await self.edit_value("edcap","1")
        self.assertEqual(self.ctx.user_data["nanvps"]["step"],"edit_input")
        self.msg.text = "۳٫۵"
        await bot.handle_text(self.update,self.ctx)
        old["version"] = "changed"
        bot.cycle_save(7,old)
        await self.click("edsave")
        self.assertEqual(bot.cycle_load(7),old)

    async def test_editor_cap_and_pending_overlap(self):
        old = await self.editor_plan(phase="overlap", new_key=2, new_ip="1.1.1.2", due=1900000200)
        await self.edit_value("edoverlap","10")
        await self.click("edsave")
        await self.click("edit")
        await self.edit_value("edcap","3.5")
        await self.click("edsave")
        plan = bot.cycle_load(7)
        self.assertEqual(plan["next_overlap"],600)
        self.assertEqual(plan["cap"],"3.5")
        for field in ("spent","overlap","new_key","phase","due"):
            self.assertEqual(plan[field],old[field])
        with self.assertRaises(nanvps.APIError):
            await bot.cycle_edit_dns(7,plan,None,"other.example.com")

    async def test_editor_plan_region_os_and_price_recheck(self):
        old = await self.editor_plan()
        catalog = dict(plans=[dict(id="new",vcpu=1,ramMb=512,diskGb=10,regions=["ams"])],
                       regions=[dict(id="ams",country="NL",city="Amsterdam")],
                       os=[dict(id=8,name="Debian",family="debian")])
        with patch.object(nanvps,"commerce",return_value={"vps":catalog}) as api, \
                patch.object(bot,"cycle_price",side_effect=[1,2,0.75,1]):
            await self.click("edspec")
            for _ in range(3):
                await self.click("pick0")
            self.assertEqual(bot.cycle_load(7),old)
            await self.click("edsave")
            self.assertEqual(bot.cycle_load(7),old)
            await self.click("edsave")
            self.assertEqual(bot.cycle_load(7),old)
            await self.click("edsave")
            api.assert_awaited_once_with("/catalog")
        plan = bot.cycle_load(7)
        self.assertEqual(plan["form"],dict(plan="new",type="vps",region="ams",hours=1,os=8))
        self.assertEqual(plan["city"],"NL · Amsterdam")
        self.assertEqual(plan["price"],old["price"])

    async def test_editor_dns_revalidates_before_save(self):
        old = await self.editor_plan()
        account = 5
        self.db.execute("INSERT INTO cloudflare_accounts VALUES(7,?)",(self.cipher.encrypt(b"old"),))
        with patch.object(bot,"cf_accounts",return_value=[(account,"new")]), \
                patch.object(bot,"cf_token",return_value="cf"), \
                patch.object(bot.cloudflare,"zones",return_value=[dict(name="example.com",id="zone")]), \
                patch.object(bot,"cycle_origin"), patch.object(bot.cloudflare,"request") as api, \
                patch.object(bot.cloudflare,"records") as records:
            row = dict(id="new",name="next.example.com",type="A",content=old["ip"])
            records.return_value = [row]
            await self.click("eddns")
            await self.edit_value("pick0","Next.Example.com")
            records.return_value = [dict(row,content="8.8.8.8")]
            await self.click("edsave")
            self.assertEqual(bot.cycle_load(7),old)
            records.return_value = [row]
            await self.click("edsave")
            api.assert_not_awaited()
        p = bot.cycle_load(7)
        self.assertEqual((p["domain"],p["zone"],p["account"],p["record"]),("next.example.com","zone",5,"new"))

    async def test_switch_config_and_disable(self):
        self.plan(1, paused=True, price="0.02", renew_price="0.01", overlap=300)
        with patch.object(bot, "cycle_remaining", return_value="active"):
            await self.click("nan:cycles")
            await self.click("rateswitch")
            self.msg.text = "۰٫۰۸"
            await bot.handle_text(self.update, self.ctx)
            self.assertNotIn("replace_at", bot.cycle_load(7))
            await self.click("rateok")
            plan = bot.cycle_load(7)
            self.assertEqual(plan["replace_at"], "0.08")
            self.assertEqual(plan["price"], "0.02")
            self.assertTrue(plan["paused"])
            await self.click("rateswitch")
            self.msg.text = "خاموش"
            await bot.handle_text(self.update, self.ctx)
            await self.click("rateok")
            plan = bot.cycle_load(7)
            self.assertNotIn("replace_at", plan)
            self.assertEqual(str(bot.cycle_rate(plan, "renew")), "0.02")

    async def switch_attempt(self, quote, expected, cap="1", purchase="0.02", seconds=540, *, daily=False, actual=None, scheduled=False):
        from datetime import datetime, timezone
        from contextlib import ExitStack
        now = int(bot.time.time())
        p = self.plan(1, buy_at=now if scheduled else now+7200, overlap=300, interval=10800, price="0.02",
                      renew_price="0.01", replace_at="0.08", cap=cap, daily_renewals=daily)
        old = dict(ORDER, expiresAt=datetime.fromtimestamp(now+seconds,timezone.utc).isoformat(),
                   extend={"prices":{"1":quote},"trafficOverageUsd":"0.05"})
        with ExitStack() as stack:
            def mock(obj, name, **kw):
                return stack.enter_context(patch.object(obj,name,**kw))
            mock(bot,"cycle_panel",return_value=("p","auth",1))
            mock(bot,"cycle_wallet",return_value="w")
            mock(bot,"cycle_records",return_value=("cf",{"1":p["ip"]}))
            mock(bot,"cycle_origin",return_value=old)
            mock(bot,"cycle_price",return_value=nanvps.amount(purchase))
            mock(nanvps,"wallet",return_value="nb_test")
            mock(nanvps,"balance",return_value=5)
            mock(nanvps,"credentials",return_value=("1","old","nx_old"))
            result = (dict(orderId="1", priceUsd=actual or quote) if expected=="/extend" else
                      dict(orderId="second",token="nx_second",priceUsd=purchase))
            api = mock(nanvps,"commerce",return_value=result)
            if expected is None:
                with self.assertRaises(nanvps.APIError):
                    await bot.cycle_tick(7,p,now)
                api.assert_not_awaited()
                return
            await bot.cycle_tick(7,p,now)
            if expected == "wait":
                api.assert_not_awaited()
                self.assertEqual(p["due"],now+seconds-600)
                return
            api.assert_awaited_once()
            self.assertEqual(api.await_args.args[0],expected)
            self.assertEqual(p["spent"],result["priceUsd"])
            if expected == "/buy":
                self.assertEqual(p["phase"],"delivery")
                self.assertEqual(p["ip"],"1.1.1.1")
                self.assertEqual(p["count"],1)

    async def test_daily_setting_confirm_restore_and_isolation(self):
        first = self.plan(1, paused=True, replace_at="0.08", price="0.02", renew_price="0.01")
        with patch.object(bot, "cycle_remaining", return_value="active"):
            await self.click("nan:cycles")
            await self.click("ratedaily")
            self.assertFalse(bot.daily_renewals(bot.cycle_load(7)))
            await self.click("rateok")
            current = bot.cycle_load(7)
            self.assertTrue(bot.daily_renewals(current))
            self.assertTrue(current["paused"])
            self.assertEqual(str(bot.cycle_rate(current, "buy")), "0.02")
            self.assertEqual(bot.cycle_review(current, 4000), 3400)
            other = self.plan(2)
            self.assertFalse(bot.daily_renewals(other))
            await self.click("ratedaily")
            await self.click("rateok")
            current = bot.cycle_load(7, first["cycle_id"])
            self.assertFalse(bot.daily_renewals(current))
            self.assertEqual(str(bot.cycle_rate(current, "renew")), "0.08")

    async def test_daily_renew_above_switch_with_adjusted_charge(self):
        await self.switch_attempt("0.12", "/extend", daily=True, actual="0.13", cap="0.13")
        self.assertEqual(str(bot.cycle_budget(7,bot.cycle_day())[1]), "0.13")

    async def test_daily_renew_blocks_above_remaining_budget(self):
        await self.switch_attempt("0.12", None, daily=True, cap="0.11")

    async def test_daily_renew_still_respects_shared_budget(self):
        self.db.execute("INSERT INTO nan_cycle_budget(user_id,cap) VALUES(7,'0.10')")
        await self.switch_attempt("0.12", None, daily=True)

    async def test_daily_keeps_scheduled_buy_limit(self):
        await self.switch_attempt("0.12", None, daily=True, scheduled=True, seconds=3600, purchase="0.03")

    async def test_daily_charge_above_cap_is_reported(self):
        with self.assertRaisesRegex(nanvps.APIError, "برداشت واقعی"):
            await self.switch_attempt("0.12", "/extend", daily=True, actual="0.14", cap="0.13")
        self.assertEqual(str(bot.cycle_budget(7,bot.cycle_day())[1]), "0.14")

    async def test_renew_below_trigger_with_overage_already_in_quote(self):
        await self.switch_attempt("0.07","/extend")

    async def test_exact_threshold_buys_without_extending(self):
        await self.switch_attempt("0.08","/buy")

    async def test_above_threshold_buys_early(self):
        await self.switch_attempt("0.09","/buy",seconds=1100)

    async def test_early_review_does_not_prepay_cheap_lease(self):
        await self.switch_attempt("0.07","wait",seconds=1100)

    async def test_switch_respects_purchase_limit(self):
        await self.switch_attempt("0.09",None,purchase="0.03")

    async def test_switch_respects_daily_limit(self):
        await self.switch_attempt("0.09",None,cap="0.01")

    def test_existing_replacement_avoids_expensive_origin_renewal(self):
        from datetime import datetime, timezone
        p = dict(overlap=1200,replace_at="0.08")
        old = dict(expiresAt=datetime.fromtimestamp(1500,timezone.utc).isoformat(),extend={"prices":{"1":"0.08"}})
        self.assertEqual(bot.cycle_window(p,old,1000),380)
        with self.assertRaises(nanvps.APIError):
            bot.cycle_window(p,old,1400)
        self.assertEqual(p["overlap"],1200)

    async def test_cycle_full(self):
        await self.run_cycle(5)

    async def test_cycle_40_minutes(self):
        await self.run_cycle(40)

    async def test_cycle_slow_delivery(self):
        await self.run_cycle(40, slow=True)

    async def test_invalid_overlap(self):
        for minutes in (0, 41, 60):
            await bot.cycle_input(self.update, self.ctx, {}, f"web1.example.com 3 {minutes} 6")
            self.assertIn("۱ تا ۴۰", self.msg.reply_text.await_args.args[0])

    async def test_cycle_four_minutes_left_after_overlap(self):
        await self.run_cycle(40, slow=True, delivery=929)

    def test_cycle_renewal_timeout_and_stale_expiry(self):
        for prefix in ("", "new_"):
            plan = {prefix+"renewed_from": 1000, prefix+"confirm_by": 800}
            self.assertTrue(bot.cycle_renewal_pending(plan, prefix, 1000, 750))
            self.assertEqual(plan["due"], 780)
            with self.assertRaises(nanvps.APIError):
                bot.cycle_renewal_pending(plan, prefix, 1000, 800)
            self.assertFalse(bot.cycle_renewal_pending(plan, prefix, 4600, 810))
            with self.assertRaises(nanvps.APIError):
                bot.cycle_renewal_pending(plan, prefix, 1000, 820)

    async def test_cycle_boot_and_renewal_lag(self):
        await self.run_cycle(5, lag=True)

    async def test_cycle_purchase_above_quote(self):
        await self.run_cycle(5, overpriced=True)

    async def run_cycle(self, minutes, slow=False, delivery=1200, lag=False, overpriced=False):
        from contextlib import ExitStack
        from datetime import datetime, timezone
        def stamp(t):
            return datetime.fromtimestamp(t, timezone.utc).isoformat()
        base = 1900000000
        old = dict(ORDER, expiresAt=stamp(base+3600), extend={"prices":{"1":1}})
        new = dict(old, orderId="second", server=dict(old["server"], ip="1.1.1.1"))
        new["expiresAt"] = stamp(base+14400)
        key = nanvps.save(self.db, self.cipher, 7, "nx_old", old, "8.8.8.8")
        self.db.execute("INSERT INTO nanvps_balances VALUES(7,?)", (self.cipher.encrypt(b"nb_test"),))
        self.db.execute("INSERT INTO cloudflare_accounts VALUES(7,?)", (self.cipher.encrypt(b"cf"),))
        records = [dict(id="r1", type="A", name="web1.example.com", content="8.8.8.8")]
        async def change(method, path, token, **kw):
            if method == "POST":
                records.append(dict(kw["payload"], id="r2"))
                return {"result":records[-1]}
            self.assertEqual((method, path), ("DELETE","/zones/z/dns_records/r1"))
            records.pop(0)
        catalog = dict(plans=[dict(id="small",vcpu=1,ramMb=512,diskGb=10,regions=["ams"],osFamilies=["ubuntu"])],
                       regions=[dict(id="ams",city="Amsterdam")], os=[dict(id=1,name="Ubuntu",family="ubuntu")])
        buys = []
        extensions = []
        async def api(path, **kw):
            if path == "/extend":
                if kw["bearer"] == "nx_new":
                    new["expiresAt"] = stamp(base+18000)
                    return dict(orderId="second", priceUsd=1)
                self.assertEqual(kw["bearer"], "nx_old")
                extensions.append(kw["body"]["hours"])
                old["expiresAt"] = stamp(base+3600*(1+len(extensions)))
                return dict(orderId=old["orderId"], priceUsd=1)
            if path == "/buy":
                buys.append(kw["body"])
                return dict(orderId="second",token="nx_new",priceUsd=2 if overpriced else 1)
            return {"/catalog":{"vps":catalog},"/price":{"priceUsd":1},"/balance":{"balanceUsd":4}}[path]
        with ExitStack() as stack:
            def mock(obj, name, **kw):
                return stack.enter_context(patch.object(obj,name,**kw))
            mock(bot,"cycle_panel",return_value=("panel","auth",2))
            mock(bot.cloudflare,"zones",return_value=[dict(name="example.com",id="z")])
            mock(bot.cloudflare,"records",return_value=records)
            mock(bot.cloudflare,"request",side_effect=change)
            mock(nanvps,"commerce",side_effect=api)
            orders = mock(nanvps,"request",side_effect=lambda t,*a: old if t=="nx_old" else new)
            mock(bot,"cycle_install",return_value={})
            ping = mock(bot,"cycle_health")
            panel = AsyncMock()
            panel.nodes.return_value = [dict(address="1.1.1.1",status="connected",core_config_id=2)]
            mock(bot.pasarguard,"connect").return_value.__aenter__.return_value = panel
            sibling = self.plan(99, paused=True)
            await self.click(f"nan:view:{key}")
            clock = mock(bot.time,"time",return_value=base)
            await self.click("cycle")
            await self.click("pick0")
            self.msg.text = f"web1.example.com 3 {minutes} 6"
            await bot.handle_text(self.update,self.ctx)
            for _ in range(3):
                await self.click("pick0")
            await self.click("confirm")
            self.assertFalse(buys)
            self.ctx.bot = AsyncMock()
            saved, created = bot.cycle_plans(7)
            self.assertEqual(saved, sibling)
            cid = created["cycle_id"]
            start = created["buy_at"]
            for offset in (0, 3000, 3030, 6600, 6630, 10200, 10230):
                if lag and offset == 3030:
                    confirmed = old["expiresAt"]
                    old["expiresAt"] = stamp(base+3600)
                    clock.return_value = base+3030
                    await bot.nan_cycle_job(self.ctx)
                    self.assertFalse(bot.cycle_load(7, cid)["paused"])
                    self.assertEqual(extensions, [1])
                    old["expiresAt"] = confirmed
                    offset += 30
                clock.return_value = base + offset
                await bot.nan_cycle_job(self.ctx)
            self.assertEqual(extensions, [1,1,1])
            self.assertFalse(buys)
            offsets = (0,delivery,delivery+31,delivery+62,delivery+93) if slow else (0,31,62)
            if lag:
                password = new["server"].pop("password")
                offsets = (0,31,62,93,124)
                ping.side_effect = [nanvps.APIError("booting"), None, None, None]
            for offset in offsets:
                if lag and offset == 62:
                    new["server"]["password"] = password
                clock.return_value = start + offset
                await bot.nan_cycle_job(self.ctx)
            self.assertEqual(len(buys),1)
            if overpriced:
                plan = bot.cycle_load(7, cid)
                self.assertTrue(plan["paused"])
                self.assertEqual(plan["spent"], "5")
                self.assertEqual(plan["new_remote"], "second")
                self.assertEqual(len(records), 1)
                ping.assert_not_awaited()
                return
            self.assertEqual(buys[0]["hours"],1)
            self.assertEqual(buys[0]["region"],"ams")
            self.assertEqual(len(records),2)
            self.assertEqual(len(extensions), 4 if slow else 3)
            self.assertEqual(bot.cycle_load(7, cid)["spent"], "6" if slow else "4")
            clock.return_value = start+offsets[-1]+minutes*60-1
            await bot.nan_cycle_job(self.ctx)
            self.assertEqual(len(records),2)
            clock.return_value += 2
            await bot.nan_cycle_job(self.ctx)
            self.assertEqual(len(records),1)
            self.assertEqual(records[0]["content"],"1.1.1.1")
            orders.assert_awaited_with("nx_old","stop")
            self.assertEqual(ping.await_count,5 if slow else (4 if lag else 3))
            self.assertEqual(bot.cycle_load(7, cid)["buy_at"],start+10800)
            self.assertEqual(bot.cycle_load(7, sibling["cycle_id"]), sibling)
            self.assertEqual(bot.cycle_budget(7, bot.cycle_day())[1], 6 if slow else 4)
            records[0]["content"]="9.9.9.9"
            clock.return_value = start+6600
            await bot.nan_cycle_job(self.ctx)
            self.assertTrue(bot.cycle_load(7, cid)["paused"])
            self.assertEqual(len(buys),1)

    async def test_cycle_interrupted(self):
        bot.cycle_save(7,dict(phase="locked",due=0,paused=False,domain="web.example.com"))
        self.ctx.bot = AsyncMock()
        with patch.object(nanvps,"commerce") as api:
            await bot.nan_cycle_job(self.ctx)
            self.assertTrue(bot.cycle_load(7)["paused"])
            api.assert_not_awaited()
        with patch.object(bot.host_checks,"ping_iran",return_value=({},{})):
            with self.assertRaises(nanvps.APIError):
                await bot.cycle_health("8.8.8.8")

    async def test_old_cycle_never_buys(self):
        bot.cycle_save(7, dict(phase="wait", form={"hours":24}, due=9999999999,
                               paused=False, domain="web.example.com"))
        self.ctx.bot = AsyncMock()
        with patch.object(nanvps, "commerce") as api:
            await bot.nan_cycle_job(self.ctx)
            self.assertTrue(bot.cycle_load(7)["paused"])
            api.assert_not_awaited()

    def test_node_ports(self):
        import subprocess
        with TemporaryDirectory() as tmp:
            env = Path(tmp)/"ports"
            env.write_text("SERVICE_PORT=7000\nAPI_PORT=7001\n")
            script = bot.READ_NODE.split("sed -n")[0].replace("/opt/pg-node/.env", str(env))
            stub = 'ufw() { if [ "$1" = status ]; then echo "Status: active"; else echo "$@" >&2; fi; }\n'
            result = subprocess.run(["bash","-c",stub+script], capture_output=True, text=True, check=True)
            self.assertEqual(set(result.stderr.splitlines()), {
                f"allow {port}/tcp" for port in (62050,62051,15621,2020,28895,27035,80,443,7000,7001)
            })
            result = subprocess.run(["bash","-c",stub.replace("active","inactive")+script],
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stderr, "")

    def test_catalog_nullable_os_families(self):
        plan = dict(id="vc2-1c-1gb", osFamilies=None)
        catalog = dict(plans=[plan], os=[dict(id=1, family="ubuntu", name="Ubuntu"),
                                         dict(id=2, family="debian", name="Debian")])
        form = dict(plan=plan["id"], region="ams")
        self.assertEqual(nanvps.options(catalog, form)[2], [(1, "Ubuntu"), (2, "Debian")])
        plan["osFamilies"] = ["debian"]
        self.assertEqual(nanvps.options(catalog, form)[2], [(2, "Debian")])
        plan["osFamilies"] = []
        self.assertEqual(nanvps.options(catalog, form)[2], [])

    async def test_cycle_remaining(self):
        order = dict(ORDER, serverTime="2026-12-31T23:13:00Z")
        key = nanvps.save(self.db, self.cipher, 7, "nx_old", order, "8.8.8.8")
        other = dict(order, orderId="next")
        new = nanvps.save(self.db, self.cipher, 7, "nx_new", other, "1.1.1.1")
        bot.cycle_save(7, dict(key=key, remote=order["orderId"], ip="8.8.8.8", new_key=new,
            new_remote="next", new_ip="1.1.1.1", domain="web.example.com", city="Miami",
            due=1900000000, version="test", cap="1", paused=False))
        with patch.object(nanvps, "request", side_effect=[order, nanvps.APIError(), dict(order,
                serverTime="2026-12-31T23:59:40Z"), dict(other,status="expired")]):
            await self.click("nan:cycles")
            text = self.msg.reply_text.await_args.args[0]
            self.assertIn("۴۷ دقیقه تا انقضا", text)
            self.assertIn("زمان انقضا نامشخص", text)
            await self.click("cycles")
            text = self.msg.reply_text.await_args.args[0]
            self.assertIn("کمتر از یک دقیقه", text)
            self.assertIn("منقضی شده", text)

    async def test_invoice_flow(self):
        self.db.execute("INSERT INTO nanvps_balances VALUES(7,?)", (self.cipher.encrypt(b"nb_test"),))
        waiting = dict(kind="topup", status="waiting", payinCurrency="USDT-BSC", payinAmount=3,
                       invoiceUsd=3, payinAddress="test-address", expireAt="2099-01-01T00:00:00Z")
        calls = []
        async def api(path, **kw):
            if path == "/catalog":
                return dict(topup=dict(minUsd=0.01,maxUsd=1000),payinCurrencies=[dict(ticker="BTC")])
            if path == "/payin-currencies":
                return {"all":["BTC","USDT-BSC"]}
            if path == "/balance/topup":
                calls.append(kw["body"])
                return dict(topupId="demo",payment=waiting)
            self.assertEqual(path,"/balance/topup/demo")
            self.assertEqual(kw["bearer"],"nb_test")
            return dict(payment=dict(waiting,status="fulfilled"),balanceUsd=8)
        with patch.object(nanvps,"commerce",side_effect=api):
            await self.click("nan:topup")
            for value in ("0","۲٫۵۰","USDT"):
                self.msg.text = value
                await bot.handle_text(self.update,self.ctx)
            await self.click("pick0")
            self.assertFalse(calls)
            await self.click("confirm")
            self.assertIn("test-address",self.msg.reply_text.await_args.args[0])
            await bot.nan_button(self.update,self.ctx)
            self.assertEqual(calls,[dict(amountUsd=2.5,payinCurrency="USDT-BSC",balanceToken="nb_test")])
            with self.assertRaises(nanvps.APIError):
                await bot.nan_invoice(8,1)
            archive = database_backup.export_file(database_backup.snapshot(self.db),self.cipher,"test-password")
            database_backup.replace_data(self.db,database_backup.restore_file(archive,"test-password",self.cipher))
            self.db.execute("UPDATE nan_topups SET due=1")
            self.ctx.bot = AsyncMock()
            await bot.nan_topup_job(self.ctx)
            await bot.nan_topup_job(self.ctx)
            self.ctx.bot.send_message.assert_awaited_once()
            self.assertIn("8 دلار",self.ctx.bot.send_message.await_args.kwargs["text"])

    def test_payment_status(self):
        for status in ("paid","failed","fulfilling","fulfill-error","expired","waiting"):
            data = dict(payment=dict(status=status,payinAddress="fake",payinAmount=3,
                                     payinCurrency="BTC",expireAt="2000-01-01T00:00:00Z"))
            _, text = nanvps.invoice_text(data,"BTC","2")
            self.assertNotIn("شارژ موفق",text)
            self.assertNotIn("fake",text)
