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
