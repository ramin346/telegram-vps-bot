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

    async def test_ui_timer_refresh_and_exceptions(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        msg = SimpleNamespace(chat=SimpleNamespace(type="private", id=42), message_id=3,
                              from_user=SimpleNamespace(id=12, is_bot=True))
        def track(text, key=None, active=True, protected=False):
            markup = InlineKeyboardMarkup([[InlineKeyboardButton("test", callback_data=key)]]) if key else None
            temp.track_reply(self.db, msg, text, markup, active, protected)
            return self.db.execute("SELECT due FROM temporary_messages").fetchone()
        with patch.object(temp.time, "time", return_value=1000):
            self.assertEqual(track("منو", "pg"), (1300,))
        with patch.object(temp.time, "time", return_value=1200):
            self.assertEqual(track("یک نام بفرست"), (1500,))
            self.assertIsNone(track("رمز: x", "servers"))
            self.assertIsNone(track("انتخاب کن", "pg", protected=True))
            self.assertIsNone(track("انتخاب کن", "pg", active=False))
            self.assertEqual(track("دانلود", "dl:menu", False, True), (1500,))
            self.assertIsNone(track("https://example.org", "dl:menu", False, True))
            msg.chat.type = "channel"
            self.assertIsNone(track("انتخاب کن", "pg"))

    async def test_failed_batch_falls_back_to_individual_messages(self):
        from telegram.error import BadRequest
        for mid in range(1, 4):
            self.schedule(mid)
        self.bot.delete_messages.side_effect = BadRequest("batch rejected")
        self.bot.delete_message = AsyncMock(side_effect=[True, BadRequest("missing"), True])
        with patch.object(temp.time, "time", return_value=1300):
            await temp.cleanup(self.db, self.bot)
        self.assertEqual(self.bot.delete_message.await_count, 3)
        self.assertFalse(self.db.execute("SELECT * FROM temporary_messages").fetchall())
