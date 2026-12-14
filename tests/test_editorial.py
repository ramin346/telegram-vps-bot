import sqlite3
import time
import unittest
from unittest.mock import AsyncMock, patch

import config_publish
import editorial


class Publishing(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        config_publish.init(self.db)
        editorial.init(self.db)
        config_publish.save(self.db, 7, config_publish.Settings(destination="-1001234"), 1)
        self.cfg = dict(editorial.DEFAULT, mode="auto", start=0, end=24, limit=1)
        self.bot = AsyncMock()
        self.bot.send_message.return_value.message_id = 5
        self.bot.send_message.return_value.link = "link"

    async def publish(self):
        editorial.save(self.db, 7, 1, self.cfg)
        row = ("a"*16, "-1001234", "chat", "https://example.org", "body")
        with patch.object(editorial, "compose", return_value=row), patch.object(
                config_publish, "verify", return_value=row[1]), patch("asyncio.sleep"):
            await editorial.run(self.db, None, self.bot, 7, 1, lambda uid: True)
        return [call.args[0] for call in self.bot.send_message.await_args_list]

    async def test_auto_limit(self):
        self.assertEqual(await self.publish(), [7, -1001234, 7])
        self.assertIn("سقف", editorial.blocked(self.db, 7, 1, self.cfg, int(time.time()), True))

    async def test_review(self):
        self.cfg["mode"] = "review"
        self.assertEqual(await self.publish(), [7])
        self.assertTrue(editorial.draft(self.db, 7, 1))
        self.assertIsNone(editorial.draft(self.db, 7, 2))
