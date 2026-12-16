from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import BadRequest
from telegram.ext import ExtBot
import bot
import navigation


class MenuEffects(IsolatedAsyncioTestCase):
    def setUp(self):
        self.chat = SimpleNamespace(id=27, type="private")
        self.update = SimpleNamespace(effective_chat=self.chat, callback_query=SimpleNamespace(data="datacenters"),
                                      effective_message=SimpleNamespace(message_id=42, reply_markup=bot.menu(False)))
        self.ctx = SimpleNamespace(bot=navigation.NavigationBot("123:dummy", lambda uid: True),
                                   user_data={}, bot_data={}, job_queue=Mock())

    async def test_order(self):
        events = []

        async def upload(*args, **kwargs):
            events.append("sticker")
            return SimpleNamespace(sticker=SimpleNamespace(file_id="cached"),
                                   delete=AsyncMock(side_effect=lambda **kw: events.append("delete")))

        async def submenu(update, ctx):
            await ctx.bot.send_message(27, "menu")
            events.append("done")

        with patch.object(ExtBot, "delete_message") as delete, patch.object(ExtBot, "send_sticker", side_effect=upload), patch.object(
                ExtBot, "send_message", side_effect=lambda *a, **kw: events.append("menu")):
            await navigation.track(submenu, lambda uid: True)(self.update, self.ctx)
        delete.assert_awaited_once_with(27, 42)
        self.assertEqual(events, ["sticker", "menu", "done"])
        job = self.ctx.job_queue.run_once.call_args
        self.assertEqual(job.args[1], 5)
        await job.args[0](SimpleNamespace(job=SimpleNamespace(data=job.kwargs["data"])))
        self.assertEqual(events, ["sticker", "menu", "done", "delete"])
        self.assertEqual(self.ctx.bot_data["menu_sticker"], "cached")

    async def test_submenu_and_failure(self):
        callback = AsyncMock()
        with patch.object(ExtBot, "send_sticker", side_effect=BadRequest("failed")) as upload:
            handle = navigation.track(callback, lambda uid: True)
            await handle(self.update, self.ctx)
            self.update.effective_message.reply_markup = None
            await handle(self.update, self.ctx)
            self.assertEqual(upload.await_count, 1)
            self.assertEqual(callback.await_count, 2)

    async def test_main_menu_cleanup_without_stickers(self):
        async def submenu(update, ctx):
            await ctx.bot.send_message(27, "menu")
            await ctx.bot.send_message(27, "details")

        handle = navigation.track(submenu, lambda uid: True, lambda: False)
        with patch.object(ExtBot, "delete_message", side_effect=BadRequest("old")) as delete, \
                patch.object(ExtBot, "edit_message_reply_markup") as hide, \
                patch.object(ExtBot, "send_message") as send:
            send.side_effect = BadRequest("failed")
            with self.assertRaises(BadRequest):
                await handle(self.update, self.ctx)
            delete.assert_not_awaited()
            send.side_effect = None
            await handle(self.update, self.ctx)
            delete.assert_awaited_once_with(27, 42)
            hide.assert_awaited_once_with(chat_id=27, message_id=42, reply_markup=None)

    async def test_reaction(self):
        msg = SimpleNamespace(chat=self.chat, from_user=SimpleNamespace(is_bot=False),
                              set_reaction=AsyncMock(side_effect=BadRequest("deleted")))
        await navigation.like_message(SimpleNamespace(message=msg), self.ctx)
        self.chat.type = "group"
        await navigation.like_message(SimpleNamespace(message=msg), self.ctx)
        self.assertEqual(msg.set_reaction.await_count, 1)
        self.assertEqual(msg.set_reaction.await_args.args, ("👍",))

    async def test_disabled(self):
        callback = AsyncMock()
        with patch.object(ExtBot, "send_sticker") as upload:
            await navigation.track(callback, lambda uid: True, lambda: False)(self.update, self.ctx)
            upload.assert_not_called()
            callback.assert_awaited_once()
            self.ctx.job_queue.run_once.assert_not_called()

    async def test_custom_sticker_keeps_default_cache(self):
        self.ctx.bot_data["menu_sticker"] = "default"
        with patch.object(ExtBot, "send_sticker", new_callable=AsyncMock) as send:
            await navigation.show_sticker(self.ctx, 27, "custom")
            self.assertEqual(send.await_args.args[1], "custom")
            self.assertEqual(self.ctx.bot_data["menu_sticker"], "default")
            send.side_effect = [BadRequest("invalid file id"), AsyncMock()]
            await navigation.show_sticker(self.ctx, 27, "expired")
            self.assertEqual(send.await_args.args[1], "default")

    async def test_sticker_owner_and_reset(self):
        import sqlite3
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE menu_sticker(id INTEGER PRIMARY KEY, file_id TEXT)")
        msg = AsyncMock()
        msg.sticker.file_id = "custom_sticker_123"
        update = SimpleNamespace(message=msg, effective_chat=self.chat, effective_user=SimpleNamespace(id=28))
        self.ctx.user_data["license"] = {"waiting_sticker": True}
        with patch.object(bot, "ADMIN_DB", db, create=True), patch.object(
                bot, "MAIN_OWNER_ID", 27, create=True), patch.object(bot, "license_panel"):
            await bot.receive_menu_sticker(update, self.ctx)
            self.assertIsNone(bot.custom_sticker())
            update.effective_user.id = 27
            await bot.receive_menu_sticker(update, self.ctx)
            self.assertEqual(bot.custom_sticker(), msg.sticker.file_id)
            update.callback_query = SimpleNamespace(message=msg, data="lic:sticker_reset", answer=AsyncMock())
            await bot.license_button(update, self.ctx)
            self.assertIsNone(bot.custom_sticker())
