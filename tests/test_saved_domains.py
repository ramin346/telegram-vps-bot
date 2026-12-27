from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import bot
import cloudflare as cf
import database_backup as backup
import pasarguard as pg
import saved_domains as domains


NAME = "us1.example.com"
IP = "192.0.2.9"
RECORD = dict(id="r", name=NAME, type="A", content="192.0.2.1", proxied=True)


class SavedDomains(IsolatedAsyncioTestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        with patch.object(Path, "home", return_value=Path(temp)):
            self.db, _ = bot.load_admins()
            self.cipher = bot.init_servers(self.db)
        self.addCleanup(self.db.close)
        self.enterContext(patch.multiple(bot, ADMIN_DB=self.db, SERVER_CIPHER=self.cipher,
                                        MAIN_OWNER_ID=7, create=True))
        self.msg = AsyncMock(text="US-1")
        self.query = SimpleNamespace(message=self.msg, answer=AsyncMock())
        self.update = SimpleNamespace(callback_query=self.query, effective_user=SimpleNamespace(id=7),
                                      effective_chat=SimpleNamespace(type="private"), message=self.msg,
                                      effective_message=self.msg)
        self.ctx = SimpleNamespace(user_data={})
        self.db.execute("INSERT INTO cloudflare_accounts VALUES(7,?)", (self.cipher.encrypt(b"token"),))
        pg.save_account(self.db, self.cipher, 7, "https://example.org", ["token"])
        self.db.execute("UPDATE pasarguard_accounts SET inbound='test',core_id=1")
        self.ticket = pg.save_install(self.db, self.cipher, 7, dict(name="node",address=IP))
        self.enterContext(patch.object(cf, "zones", return_value=[dict(id="z",name="example.com")]))
        self.enterContext(patch.object(cf, "records", return_value=[RECORD]))
        self.read = self.enterContext(patch.object(cf, "collection", return_value=[RECORD]))
        self.write = self.enterContext(patch.object(cf, "request", return_value={"result":dict(RECORD, content=IP)}))
        self.panel = AsyncMock()
        self.panel.hosts.return_value = []
        self.panel.inbounds.return_value = ["test"]
        self.panel.host_exists = Mock()
        self.enterContext(patch.object(pg, "connect")).return_value.__aenter__.return_value = self.panel

    async def click(self, data):
        self.query.data = data
        if data.startswith(("pgd:", "pg:domains", "pg:save-domain")):
            await bot.saved_domain_input(self.update, self.ctx)
        elif data.startswith("pgdns:"):
            await bot.pg_dns_input(self.update, self.ctx)
        else:
            await bot.panel_button(self.update, self.ctx)

    def button(self, verb):
        keyboard = self.msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        return next(b.callback_data for row in keyboard for b in row if ":"+verb in b.callback_data)

    async def save(self):
        await self.click("pg:domains")
        await self.click(self.button("save-domain"))
        for _ in range(3):
            await self.click(self.button("pick"))
        self.assertEqual(domains.get(self.db,7,1), (None,"z","r",NAME,"A"))
        self.write.assert_not_awaited()

    async def start(self):
        await self.click("pg:add:"+self.ticket)
        await bot.handle_text(self.update, self.ctx)

    async def select(self, mode):
        await self.save()
        await self.start()
        await self.click(self.button("saved:"))
        await self.click(self.button(mode))
        text = self.msg.reply_text.await_args.args[0]
        self.assertIn(NAME, text)
        self.assertIn(IP, text)
        self.assertIn(RECORD["content"], text)
        self.write.assert_not_awaited()
        self.panel.ensure_node.assert_not_awaited()

    async def test_dns_with_ip_host(self):
        await self.select("ip")
        confirm = self.button("confirm")
        await self.click(confirm)
        self.write.assert_awaited_once_with("PATCH","/zones/z/dns_records/r","token",payload={"content":IP})
        self.panel.ensure_host.assert_awaited_once_with("US-1",IP,"test",[])
        await self.click(confirm)
        self.assertEqual(self.write.await_count,1)
        self.assertEqual(len(domains.entries(self.db,7)),1)

    async def test_dns_with_domain_host(self):
        await self.select("domain")
        await self.click(self.button("confirm"))
        self.panel.ensure_host.assert_awaited_once_with("US-1",NAME,"test",[])
        self.write.assert_awaited_once()

    async def test_domain_changed_after_preview(self):
        await self.select("ip")
        self.read.return_value = [dict(RECORD,content="192.0.2.7")]
        await self.click(self.button("confirm"))
        self.write.assert_not_awaited()
        self.panel.ensure_node.assert_not_awaited()

    async def test_restore_and_remove(self):
        await self.save()
        with self.assertRaises(pg.PanelError):
            domains.get(self.db,8,1)
        data = backup.export_file(backup.snapshot(self.db),self.cipher,"password")
        await self.click(self.button("pick"))
        await self.click(self.button("confirm"))
        self.assertFalse(domains.entries(self.db,7))
        self.write.assert_not_awaited()
        backup.replace_data(self.db,backup.restore_file(data,"password",self.cipher))
        self.assertEqual(domains.get(self.db,7,1)[3],NAME)

    async def test_duplicate_or_replaced_record_blocked(self):
        await self.save()
        for records in ([],[dict(RECORD,id="changed")],[RECORD,dict(RECORD,id="other")]):
            self.read.return_value = records
            with self.assertRaises(pg.PanelError):
                await domains.resolve(domains.get(self.db,7,1),"token","account",IP)
        self.write.assert_not_awaited()

    async def test_manual_domain_without_dns(self):
        await self.start()
        self.msg.text = NAME
        await bot.handle_text(self.update, self.ctx)
        await self.click(self.button("ip"))
        await self.click(self.button("confirm"))
        self.write.assert_not_awaited()
        self.panel.ensure_host.assert_awaited_once_with("US-1",IP,"test",[])

    async def test_existing_replace_flow_preserves_dns(self):
        await self.start()
        await self.click(self.button("replace"))
        for _ in range(3):
            await self.click(self.button("pick"))
        await self.click(self.button("ip"))
        await self.click(self.button("confirm"))
        self.write.assert_awaited_once()
        self.panel.ensure_host.assert_awaited_once_with("US-1",IP,"test",[])

    async def test_second_node_reads_live_record_and_reuses_domain_host(self):
        await self.select("domain")
        await self.click(self.button("confirm"))
        self.read.return_value = [dict(RECORD, content=IP)]
        second = "192.0.2.15"
        self.ticket = pg.save_install(self.db,self.cipher,7,dict(name="next",address=second))
        self.panel.hosts.return_value = [dict(remark="US-1",address=[NAME],inbound_tag="test")]
        self.write.return_value = {"result":dict(RECORD,content=second)}
        await self.start()
        await self.click(self.button("saved:"))
        await self.click(self.button("domain"))
        self.assertIn("از " + IP, self.msg.reply_text.await_args.args[0])
        await self.click(self.button("confirm"))
        self.write.assert_awaited_with("PATCH","/zones/z/dns_records/r","token",payload={"content":second})
        self.assertEqual(self.panel.ensure_host.await_count,1)

    async def test_active_cycle_protected(self):
        await self.select("ip")
        with patch.object(bot,"cycle_plans",return_value=[dict(zone="z",domain=NAME,paused=False)]):
            await self.click(self.button("confirm"))
        self.write.assert_not_awaited()
        self.panel.ensure_node.assert_not_awaited()
