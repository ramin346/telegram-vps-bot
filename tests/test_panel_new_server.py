from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import bot


class PanelServer(IsolatedAsyncioTestCase):
    def setUp(self):
        home = self.enterContext(TemporaryDirectory())
        with patch.object(Path, "home", return_value=Path(home)):
            self.db, _ = bot.load_admins()
            self.cipher = bot.init_servers(self.db)
        self.addCleanup(self.db.close)
        self.enterContext(patch.multiple(bot, ADMIN_DB=self.db, SERVER_CIPHER=self.cipher,
                                        MAIN_OWNER_ID=7, OWNER_IDS={7}, create=True))
        self.msg = AsyncMock()
        self.query = SimpleNamespace(message=self.msg, answer=AsyncMock(), data="pg:install")
        self.update = SimpleNamespace(callback_query=self.query, effective_user=SimpleNamespace(id=7),
                                      effective_chat=SimpleNamespace(type="private"), message=self.msg,
                                      effective_message=self.msg)
        self.ctx = SimpleNamespace(user_data={})
        self.client = Mock()
        self.connect = self.enterContext(patch.object(bot, "connect", return_value=self.client))
        self.install = self.enterContext(patch.object(bot.panel_install, "install",
            return_value=("https://panel.example.com", "admin", "example")))

    def button(self, part):
        rows = self.msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        return next(b.callback_data for row in rows for b in row if part in b.callback_data)

    async def send(self, *values):
        for value in values:
            self.msg.text = value
            await bot.handle_text(self.update, self.ctx)

    async def choose(self, verb):
        await bot.panel_install_button(self.update, self.ctx)
        self.button(":new:")
        self.query.data = self.button(verb)
        await bot.server_button(self.update, self.ctx)

    async def test_empty_list_to_install(self):
        await self.choose(":new:")
        await self.send("192.0.2.5:2222", "ubuntu", "panel.example.com", "admin@example.com")
        self.connect.assert_not_called()
        self.query.data = self.button("pg:install:confirm:")
        await bot.panel_install_button(self.update, self.ctx)
        self.install.assert_not_called()
        self.button(":upload")
        self.query.data = self.button(":password")
        await bot.ssh_auth_button(self.update, self.ctx)
        await self.send("test-password")
        self.connect.assert_called_once_with("192.0.2.5",2222,"ubuntu","test-password",None)
        self.install.assert_called_once_with(bot.run,self.client,"sudo -n ","panel.example.com","admin@example.com")
        self.client.close.assert_called_once()
        row = self.db.execute("SELECT host,port,username,secret FROM servers WHERE user_id=7").fetchone()
        self.assertEqual(row[:3],("192.0.2.5",2222,"ubuntu"))
        self.assertEqual(self.cipher.decrypt(row[3]),b"test-password")
        self.assertFalse(self.ctx.user_data)

    async def test_existing_saved_login_unchanged(self):
        bot.save_server(7,("server.example.com",22),"root","dummy")
        await self.choose(":pick:")
        await self.send("panel.example.com", "admin@example.com")
        self.query.data = self.button("pg:install:confirm:")
        await bot.panel_install_button(self.update, self.ctx)
        self.install.assert_called_once_with(bot.run,self.client,"","panel.example.com","admin@example.com")

    async def test_stale_confirmation_cannot_start_login(self):
        bot.save_server(7,("server.example.com",22),"root","dummy")
        await self.choose(":new:")
        await self.send("[2001:db8::2]:2222","root","panel.example.com","admin@example.com")
        self.query.data = "pg:install:confirm:0000000000000000"
        await bot.panel_install_button(self.update,self.ctx)
        self.assertEqual(self.ctx.user_data["panel_install_step"],"confirm")
        self.assertNotIn("ssh_method",self.ctx.user_data)
        self.connect.assert_not_called()
        self.install.assert_not_called()
