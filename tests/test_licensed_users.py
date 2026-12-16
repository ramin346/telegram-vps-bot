import sqlite3
import time
import unittest
from unittest.mock import AsyncMock, patch

import bot


class LicensedUsersTest(unittest.IsolatedAsyncioTestCase):
    async def test_directory(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE timed_licenses(user_id INTEGER, expires_at INTEGER);
            CREATE TABLE bot_users(user_id INTEGER, display_name TEXT, username TEXT);
            INSERT INTO bot_users VALUES (2,'test','tester'),(3,'expired',NULL);
            INSERT INTO timed_licenses VALUES (3,1);
        """)
        db.executemany("INSERT INTO timed_licenses VALUES (?,?)",
                       [(uid, int(time.time()) + 600) for uid in (1, 2, 4)])
        with patch.multiple(bot, create=True, ADMIN_DB=db, MAIN_OWNER_ID=1,
                            ADDED_ADMINS=set(range(4, 12))):
            state = {"licensed_only": True}
            message = AsyncMock()
            await bot.operator_users_list(message, state)
            self.assertEqual(state["choices"], [2, *range(4, 11)])
            buttons = message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard
            self.assertIn("@tester", buttons[0][0].text)
            self.assertIn("دائمی", buttons[1][0].text)
            await bot.operator_users_list(message, state, 1)
            self.assertEqual(state["choices"], [11])
