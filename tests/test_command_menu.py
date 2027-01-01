from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import bot


class Commands(IsolatedAsyncioTestCase):
    async def test_command_scopes(self):
        app = SimpleNamespace(bot=AsyncMock())
        with patch.object(bot, "MAIN_OWNER_ID", 123, create=True):
            await bot.register_commands(app)
        public, owner = app.bot.set_my_commands.await_args_list
        self.assertEqual(public.kwargs["scope"].type, "all_private_chats")
        self.assertEqual(owner.kwargs["scope"].chat_id, 123)
        self.assertEqual({c.command for c in owner.args[0]} - {c.command for c in public.args[0]},
                         {"resources", "update", "downloads", "uploads", "movies", "backpack"})
        app.bot.set_chat_menu_button.assert_awaited_once()

    async def test_shortcuts(self):
        msg = AsyncMock()
        update = SimpleNamespace(callback_query=None, effective_message=msg)
        ctx = SimpleNamespace(user_data={})
        with patch.object(bot, "private_admin", return_value=True):
            await bot.datacenters_button(update, ctx)
            await bot.global_ip_button(update, ctx)
        self.assertTrue(ctx.user_data["global_ip_input"])
        self.assertEqual(msg.reply_text.await_count, 2)
        with patch.object(bot, "private_operator", return_value=False):
            await bot.host_resources_button(update, ctx)
        self.assertEqual(msg.reply_text.await_count, 2)
