import sqlite3
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import bot
import license_codes


class LicenseGate(IsolatedAsyncioTestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        license_codes.init(db)
        license_codes.set_required(db, False)
        self.db = db
        for key, value in (("ADMIN_DB", db), ("MAIN_OWNER_ID", 1), ("OWNER_IDS", {1, 2}), ("ADDED_ADMINS", {3})):
            p = patch.object(bot, key, value, create=True)
            p.start()
            self.addCleanup(p.stop)
        msg = AsyncMock()
        msg.text = "/servers"
        self.update = SimpleNamespace(message=msg, effective_message=msg, callback_query=None,
            effective_user=SimpleNamespace(id=2), effective_chat=SimpleNamespace(type="private", id=2))
        self.ctx = SimpleNamespace(user_data={})

    async def blocked(self):
        with self.assertRaises(bot.ApplicationHandlerStop):
            await bot.license_gate(self.update, self.ctx)

    async def test_old_public_setting_and_expiry(self):
        self.assertTrue(bot.user_has_access(1))
        self.assertTrue(bot.user_has_access(3))
        self.assertFalse(bot.user_has_access(2))
        with patch.object(bot, "start") as start:
            await self.blocked()
            start.assert_awaited_once()
        code = license_codes.create(self.db, 1)
        self.update.message.text = "/license " + code
        await self.blocked()
        self.assertTrue(bot.user_has_access(2))
        await bot.license_gate(self.update, self.ctx)
        self.db.execute("UPDATE timed_licenses SET expires_at=1")
        self.assertFalse(bot.user_has_access(2))

    async def test_old_shared_button_and_ssh(self):
        client = Mock()
        self.ctx.user_data["client"] = client
        self.update.callback_query = SimpleNamespace(data="twofa:shared", answer=AsyncMock())
        await self.blocked()
        client.close.assert_called_once()
        self.update.callback_query.answer.assert_awaited_once()
        self.assertEqual(self.ctx.user_data, {})
        self.update.callback_query.data = "redeem_license"
        await self.blocked()
        self.assertTrue(self.ctx.user_data["enter_license_code"])

    async def test_only_channel_votes_are_public(self):
        self.update.effective_chat.type = "channel"
        query = self.update.callback_query = SimpleNamespace(answer=AsyncMock())
        for query.data in ("cfgvote:0", "cfgvote:1"):
            await bot.license_gate(self.update, self.ctx)
        query.answer.assert_not_awaited()
        self.assertFalse(bot.user_has_access(2))
        for query.data in ("cfgvote:2", "cfgvote:1:extra", "license_panel"):
            await self.blocked()
        query.data = "cfgvote:1"
        for self.update.effective_chat.type in ("supergroup", "private"):
            await self.blocked()
