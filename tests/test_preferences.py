import re
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import bot
import database_backup
import navigation


class Preferences(IsolatedAsyncioTestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        with patch.object(Path, "home", return_value=Path(home.name)):
            self.db, _ = bot.load_admins()
            self.cipher = bot.init_servers(self.db)
        self.addCleanup(self.db.close)
        for key, value in (("ADMIN_DB", self.db), ("SERVER_CIPHER", self.cipher), ("MAIN_OWNER_ID", 123)):
            override = patch.object(bot, key, value, create=True)
            override.start()
            self.addCleanup(override.stop)
        self.context = SimpleNamespace(bot=AsyncMock())

    async def test_daily_restore(self):
        self.assertEqual(bot.BACKUP_TIME.isoformat(), "00:00:00")
        self.assertEqual(str(bot.BACKUP_TIME.tzinfo), "Asia/Tehran")
        bot.save_preferences(theme="success")
        self.db.execute("INSERT INTO ai_keys VALUES(7,'Vibi','demo',?)", (self.cipher.encrypt(b"dummy"),))
        await bot.nightly_backup(self.context)
        sent = self.context.bot.send_document.await_args.kwargs
        self.assertEqual(sent["chat_id"], 123)
        password = re.search("<code>(.+)</code>", sent["caption"])[1]
        rows = database_backup.restore_file(sent["document"], password, self.cipher)
        self.assertEqual(self.cipher.decrypt(rows["ai_keys"][0][-1]), b"dummy")
        database_backup.replace_data(self.db, rows)
        self.assertEqual(bot.bot_preferences(), ("success", True))
        await bot.nightly_backup(self.context)
        self.assertNotIn(password, self.context.bot.send_document.await_args.kwargs["caption"])

    async def test_disabled(self):
        bot.save_preferences(nightly=False)
        bot.save_preferences(theme="plain")
        await bot.nightly_backup(self.context)
        self.context.bot.send_document.assert_not_called()

    def test_colors(self):
        menu = bot.menu(True)
        for theme in ("success", "primary", "danger", "plain"):
            result = navigation.themed_markup(menu, theme)
            buttons = {b.callback_data: b.to_dict().get("style") for row in result.inline_keyboard for b in row}
            self.assertEqual(buttons["datacenters"], None if theme == "plain" else theme)
            self.assertEqual(buttons["off"], "danger")
            self.assertEqual(buttons["on"], "success")
