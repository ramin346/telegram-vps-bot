from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import bot
import cloudflare
import pasarguard
import panel_dns


class PanelDNS(IsolatedAsyncioTestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        with patch.object(Path, "home", return_value=Path(home.name)):
            self.db, _ = bot.load_admins()
            self.cipher = bot.init_servers(self.db)
        self.addCleanup(self.db.close)
        overrides = patch.multiple(bot, create=True, ADMIN_DB=self.db, SERVER_CIPHER=self.cipher, MAIN_OWNER_ID=7)
        overrides.start()
        self.addCleanup(overrides.stop)
        pasarguard.save_account(self.db, self.cipher, 7, "https://panel.example", ["token"])
        self.db.execute("UPDATE pasarguard_accounts SET core_id=2,inbound='reality'")
        self.db.execute("INSERT INTO cloudflare_accounts VALUES(7,?)", (self.cipher.encrypt(b"default"),))
        for uid in (8, 7):
            self.db.execute("INSERT INTO cloudflare_profiles(user_id,name,token) VALUES(?,?,?)",
                            (uid, "cloud", self.cipher.encrypt(str(uid).encode())))
        self.ticket = pasarguard.save_install(self.db, self.cipher, 7, dict(name="node", address="8.8.8.8"))
        self.msg = AsyncMock(text="new host")
        self.q = SimpleNamespace(data="pg:add:"+self.ticket, answer=AsyncMock(), message=self.msg)
        self.update = SimpleNamespace(callback_query=self.q, effective_message=self.msg, message=self.msg,
                                      effective_user=SimpleNamespace(id=7), effective_chat=SimpleNamespace(type="private"))
        self.ctx = SimpleNamespace(user_data={})
        self.panel = AsyncMock()
        self.panel.inbounds.return_value = ["reality"]
        self.panel.hosts.return_value = []
        self.panel.host_exists = pasarguard.Panel.host_exists
        self.records = []
        self.writes = []
        for obj, key, options in [
            (pasarguard, "connect", dict(return_value=AsyncMock(__aenter__=AsyncMock(return_value=self.panel)))),
            (cloudflare, "zones", dict(return_value=[dict(id="zone", name="example.com")])),
            (cloudflare, "request", dict(side_effect=self.request)),
        ]:
            mock = patch.object(obj, key, **options)
            mock.start()
            self.addCleanup(mock.stop)

    async def request(self, method, path, token, *, params=None, payload=None):
        self.assertEqual(token, "7")
        if method == "GET":
            return {"result": self.records}
        self.writes.append((method, path, payload))
        if method == "POST":
            self.records.append(dict(payload, id="rid"))
        else:
            self.records[0].update(payload)
        return {"result": self.records[0]}

    def callback(self, suffix):
        buttons = self.msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        return next(b.callback_data for row in buttons for b in row if b.callback_data.endswith(suffix))

    async def click(self, action):
        self.q.data = self.callback(":"+action)
        await bot.pg_dns_input(self.update, self.ctx)

    async def choose_zone(self, mode):
        await bot.panel_button(self.update, self.ctx)
        await bot.panel_host_text(self.update, self.ctx)
        await self.click(mode)
        self.assertEqual(len(self.ctx.user_data["pasarguard"]["choices"]), 2)
        await self.click("pick:1")
        await self.click("pick:0")

    def confirmation(self):
        self.assertFalse(self.writes)
        self.panel.ensure_node.assert_not_called()
        self.q.data = self.msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        self.assertTrue(self.q.data.startswith("pg:confirm:"))

    async def test_create_and_retry(self):
        await self.choose_zone("new")
        self.confirmation()
        self.panel.ensure_host.side_effect = [pasarguard.PanelError("failure"), None]
        await bot.panel_button(self.update, self.ctx)
        self.assertEqual(len(self.writes), 1)
        method, _, payload = self.writes[0]
        self.assertEqual(method, "POST")
        self.assertRegex(payload["name"], r"^web[1-9]\d\d\.example\.com$")
        self.assertFalse(payload["proxied"])
        self.assertEqual(payload["content"], "8.8.8.8")
        self.assertEqual(self.panel.ensure_node.await_args.args[0]["address"], "8.8.8.8")
        self.assertEqual(self.panel.ensure_host.await_args.args[1], payload["name"])
        await bot.panel_button(self.update, self.ctx)
        await bot.panel_button(self.update, self.ctx)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.panel.ensure_host.await_count, 2)

    async def test_search_and_replace(self):
        self.records.append(dict(id="rid", name="web123.example.com", type="A", content="1.1.1.1", proxied=True))
        self.panel.hosts.return_value = [dict(remark="original", inbound_tag="reality",
                                              address=["Web123.Example.com."])]
        await self.choose_zone("replace")
        await self.click("search")
        self.msg.text = "web123"
        self.update.callback_query = None
        await bot.handle_text(self.update, self.ctx)
        self.update.callback_query = self.q
        await self.click("pick:0")
        self.confirmation()
        await bot.panel_button(self.update, self.ctx)
        self.assertEqual(self.writes, [("PATCH", "/zones/zone/dns_records/rid", {"content":"8.8.8.8"})])
        self.panel.ensure_host.assert_not_called()
        self.panel.ensure_node.assert_awaited_once()

    async def test_stale_record(self):
        self.records.append(dict(id="rid", name="web123.example.com", type="A", content="1.1.1.1"))
        await self.choose_zone("replace")
        await self.click("pick:0")
        self.confirmation()
        self.records[0]["content"] = "9.9.9.9"
        await bot.panel_button(self.update, self.ctx)
        self.assertFalse(self.writes)
        self.panel.ensure_node.assert_not_called()

    def test_names_and_ipv6(self):
        records = [dict(name=f"web{i}.example.com") for i in range(100, 999)]
        self.assertEqual(panel_dns.available_name("example.com", records), "web999.example.com")
        self.assertEqual(panel_dns.kind("2001:db8::1"), "AAAA")

    async def test_rotation_blocks_replacement(self):
        self.records.append(dict(id="rid", name="web123.example.com", type="A", content="1.1.1.1"))
        await self.choose_zone("replace")
        await self.click("pick:0")
        self.confirmation()
        bot.dns_rotation.schedule(self.db, 7, "zone", self.records[0], [(100, "9.9.9.9")])
        await bot.panel_button(self.update, self.ctx)
        self.assertFalse(self.writes)
        self.panel.ensure_node.assert_not_called()
        self.assertIn("برنامه", self.msg.reply_text.await_args.args[0])

    async def test_switch_to_node_ip_clears_planned_change(self):
        await self.choose_zone("new")
        self.q.data = "pg:address:" + self.ticket
        await bot.panel_button(self.update, self.ctx)
        self.q.data = "pg:nodeip:" + self.ticket
        await bot.panel_button(self.update, self.ctx)
        self.confirmation()
        await bot.panel_button(self.update, self.ctx)
        self.assertFalse(self.writes)
        self.assertEqual(self.panel.ensure_host.await_args.args[1], "8.8.8.8")
