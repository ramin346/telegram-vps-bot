from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx

import bot


class HostResources(IsolatedAsyncioTestCase):
    async def test_dual_stack_in_private_report(self):
        message = AsyncMock()
        update = SimpleNamespace(callback_query=None, effective_message=message,
                                 effective_chat=SimpleNamespace(type="private"),
                                 effective_user=SimpleNamespace(id=42))
        context = SimpleNamespace(user_data={})
        with patch.object(bot, "MAIN_OWNER_ID", 42, create=True), \
             patch.object(bot, "host_resource_report", return_value="منابع\nCPU\nرم\nدیسک"), \
             patch.object(bot, "host_route_ip", side_effect=["8.8.8.8", "2001:4860:4860::8888"]) as route:
            update.effective_chat.type = "group"
            await bot.host_resources_button(update, context)
            route.assert_not_called()
            message.reply_text.assert_not_awaited()
            update.effective_chat.type = "private"
            await bot.host_resources_button(update, context)
        text = message.reply_text.await_args.args[0]
        self.assertIn("8.8.8.8", text)
        self.assertIn("2001:4860:4860::8888", text)
        self.assertTrue(text.endswith("CPU\nرم\nدیسک"))

    async def test_nat_and_offline(self):
        request = httpx.Request("GET", "https://api.ipify.org")
        with patch.object(bot, "host_route_ip", return_value=None), \
             patch.object(httpx.AsyncClient, "get", new_callable=AsyncMock) as get:
            get.return_value = httpx.Response(200, text="8.8.4.4\n", request=request)
            self.assertIn("خروجی · 8.8.4.4", (await bot.host_address_lines())[0])
            for value in ("10.0.0.1", "invalid", "127.0.0.1"):
                get.return_value = httpx.Response(200, text=value, request=request)
                self.assertIn("در دسترس نیست", (await bot.host_address_lines())[0])
            get.side_effect = httpx.ConnectTimeout("offline")
            self.assertIn("در دسترس نیست", (await bot.host_address_lines())[0])

    def test_route_filter(self):
        with patch.object(bot.socket, "socket") as factory:
            sock = factory.return_value.__enter__.return_value
            for source, expected in (("192.168.1.2", None), ("8.8.4.4", "8.8.4.4")):
                sock.getsockname.return_value = (source, 1234)
                self.assertEqual(bot.host_route_ip(bot.socket.AF_INET, "1.1.1.1"), expected)
