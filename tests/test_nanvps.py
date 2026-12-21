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
