from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import bot
import database_backup as backup
import host_templates as templates
import pasarguard as pg


SAMPLE = "🇺🇸 ┃ US-14┊ Gemini"


class Templates(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        with patch.object(Path, "home", return_value=Path(tmp)):
            self.db, _ = bot.load_admins()
            self.cipher = bot.init_servers(self.db)
        self.addCleanup(self.db.close)
        self.enterContext(patch.multiple(bot, ADMIN_DB=self.db, SERVER_CIPHER=self.cipher,
                                        MAIN_OWNER_ID=7, create=True))
        self.msg = AsyncMock(text=SAMPLE)
        self.query = SimpleNamespace(message=self.msg, answer=AsyncMock())
        self.update = SimpleNamespace(callback_query=self.query, effective_user=SimpleNamespace(id=7),
                                      effective_chat=SimpleNamespace(type="private"), message=self.msg)
        self.ctx = SimpleNamespace(user_data={})

    def test_numbering(self):
        self.assertEqual(templates.generate(SAMPLE, 14, []), (SAMPLE.replace("14", "15"), 15))
        self.assertEqual(templates.generate("A-009 5G-2", 9, [dict(remark="A-999 5G-3")]), ("A-010 5G-2", 10))
        self.assertEqual(templates.generate("IR-۱۴", 14, []), ("IR-۱۵", 15))
        self.assertEqual(templates.generate("DE-{n}", 0, []), ("DE-1", 1))
        with self.assertRaises(pg.PanelError):
            templates.save(self.db, 7, "plain")

    def test_backup_and_isolation(self):
        templates.save(self.db, 7, SAMPLE)
        templates.save(self.db, 8, SAMPLE)
        templates.save(self.db, 7, "UK-2")
        with self.assertRaises(pg.PanelError):
            templates.save(self.db, 7, "OTHER-2", 2)
        templates.complete(self.db, 7, {"host_template": [1, SAMPLE, 18]})
        rows = backup.snapshot(self.db)
        data = backup.export_file(rows, self.cipher, "test-password")
        restored = backup.restore_file(data, "test-password", self.cipher)
        self.db.execute("DELETE FROM pg_host_templates")
        backup.replace_data(self.db, restored)
        self.assertEqual(templates.get(self.db, 7, 1), (SAMPLE, 18))
        self.assertEqual(templates.get(self.db, 8, 2), (SAMPLE, 14))
        self.assertEqual(templates.get(self.db, 7, 3), ("UK-2", 2))

    async def click(self, data):
        self.query.data = data
        if data.startswith(("pgt:", "pg:templates")):
            await bot.host_template_button(self.update, self.ctx)
        else:
            await bot.panel_button(self.update, self.ctx)

    def button(self, verb):
        keyboard = self.msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        return next(b.callback_data for row in keyboard for b in row if ":"+verb in b.callback_data)

    async def test_management(self):
        await self.click("pg:templates")
        await self.click(self.button("add"))
        await bot.handle_text(self.update, self.ctx)
        self.assertEqual(templates.get(self.db,7,1), (SAMPLE,14))
        await self.click(self.button("manage"))
        await self.click(self.button("edit"))
        self.msg.text = "US-20"
        await bot.handle_text(self.update, self.ctx)
        self.assertEqual(templates.get(self.db,7,1), ("US-20",20))
        await self.click(self.button("manage"))
        await self.click(self.button("delete"))
        await self.click(self.button("confirm"))
        self.assertFalse(templates.page(self.db,7,0))

    async def test_registration_and_manual_rename(self):
        templates.save(self.db, 7, SAMPLE)
        pg.save_account(self.db, self.cipher, 7, "https://example.org", {})
        self.db.execute("UPDATE pasarguard_accounts SET inbound='test',core_id=1")
        ticket = pg.save_install(self.db, self.cipher, 7, dict(name="node",address="192.0.2.1"))
        panel = AsyncMock()
        panel.hosts.return_value = [dict(remark=SAMPLE.replace("14","20"))]
        panel.inbounds.return_value = ["test"]
        panel.host_exists = Mock()
        with patch.object(pg, "connect") as connect:
            connect.return_value.__aenter__.return_value = panel
            await self.click("pg:add:"+ticket)
            pick = self.button("pick")
            await self.click(pick)
            draft = pg.load_install(self.db,self.cipher,7,ticket)
            self.assertEqual(draft["remark"], SAMPLE.replace("14","21"))
            self.assertEqual(templates.get(self.db,7,1)[1],14)
            await self.click("pg:rename:"+ticket)
            self.msg.text = "Manual"
            await bot.handle_text(self.update, self.ctx)
            draft = pg.load_install(self.db,self.cipher,7,ticket)
            self.assertNotIn("host_template", draft)
            self.assertEqual(draft["remark"], "Manual")
            await self.click("pg:rename:"+ticket)
            await self.click(self.button("pick"))
            await self.click("pg:nodeip:"+ticket)
            await self.click(self.button("confirm"))
            panel.ensure_host.assert_awaited_once()
            self.assertEqual(templates.get(self.db,7,1)[1],21)
