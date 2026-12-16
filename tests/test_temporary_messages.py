import sqlite3
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from telegram.error import TimedOut
import temporary_messages as temp


class Cleanup(IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        temp.init(self.db)
        self.bot = SimpleNamespace(id=12, delete_messages=AsyncMock())

    def schedule(self, mid, kind="private", sender=12, is_bot=True):
        msg = SimpleNamespace(chat=SimpleNamespace(type=kind, id=42), message_id=mid,
                              from_user=SimpleNamespace(id=sender, is_bot=is_bot))
        with patch.object(temp.time, "time", return_value=1000):
            temp.schedule(self.db, msg)

    async def test_only_due_private_bot_messages(self):
        self.schedule(1)
        self.schedule(2)
        self.schedule(3, "channel")
        self.schedule(4, sender=99)
        self.schedule(5, is_bot=False)
        temp.init(self.db)
        with patch.object(temp.time, "time", return_value=1299):
            await temp.cleanup(self.db, self.bot)
        self.bot.delete_messages.assert_not_called()
        with patch.object(temp.time, "time", return_value=1300):
            await temp.cleanup(self.db, self.bot)
            await temp.cleanup(self.db, self.bot)
        self.bot.delete_messages.assert_awaited_once_with(chat_id=42, message_ids=[1, 2])

    async def test_transient_error_retries(self):
        self.schedule(7)
        self.bot.delete_messages.side_effect = [TimedOut(), True]
        with patch.object(temp.time, "time", return_value=1310):
            for _ in range(3):
                await temp.cleanup(self.db, self.bot)
        self.assertEqual(self.bot.delete_messages.await_count, 2)
