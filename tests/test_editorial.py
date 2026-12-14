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
        row = ("a"*16, "-1001234", "chat", "https://example.org", "کاربران امروز در دسترسی به فایل‌های خود با مشکل روبه‌رو شدند.")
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

    async def test_destination(self):
        from types import SimpleNamespace
        for text in ("https://t.me/example/12", "t.me/example", "@example", "example"):
            self.assertEqual(config_publish.destination_id(text), "@example")
        with self.assertRaises(config_publish.DestinationError):
            config_publish.destination_id("https://t.me/+invite")
        self.bot.get_chat.return_value = SimpleNamespace(id=-10012345, type="channel")
        self.bot.get_chat_member.side_effect = [
            SimpleNamespace(can_post_messages=True), SimpleNamespace(status="creator"),
            SimpleNamespace(can_post_messages=False)]
        self.assertEqual(await config_publish.verify(self.bot, 7, "@example"), "-10012345")
        with self.assertRaises(config_publish.DestinationError):
            await config_publish.verify(self.bot, 7, "@example")

    async def test_model_without_channel(self):
        from cryptography.fernet import Fernet
        cipher = Fernet(Fernet.generate_key())
        self.db.execute("INSERT INTO ai_keys VALUES(7,'Gemini','model',?)", (cipher.encrypt(b"dummy"),))
        with patch.object(editorial, "generate", return_value="OK"):
            await editorial.check_model(self.db, cipher, self.bot, 7, "Gemini")
        self.assertIn("✅", self.bot.send_message.await_args.args[1])

    async def test_google_pages(self):
        import httpx
        def serve(request):
            self.assertEqual(request.headers["x-goog-api-key"], "dummy")
            second = "pageToken" in request.url.params
            item = {"name": "models/gemini-" + ("pro" if second else "flash"),
                    "supportedGenerationMethods": ["generateContent"]}
            return httpx.Response(200, json={"models": [item, {"name":"models/gemini-embed"},
                dict(item, name="models/gemini-flash-image")], "nextPageToken": None if second else "next"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            self.assertEqual(await editorial.gemini_models(client, "dummy"), ["gemini-flash", "gemini-pro"])

    async def test_picker(self):
        from cryptography.fernet import Fernet
        cipher = Fernet(Fernet.generate_key())
        self.db.execute("INSERT INTO ai_keys VALUES(7,'Gemini','old',?)", (cipher.encrypt(b"dummy"),))
        args = self.db, cipher, self.bot, 7, 1
        with patch.object(editorial, "gemini_models", return_value=["gemini-new"]):
            await editorial.model_picker(*args)
            buttons = self.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0]
            ref = buttons[0].callback_data.split(":")[-1]
            with patch.object(editorial, "generate", return_value="OK") as generate:
                await editorial.model_picker(*args, "try", ref)
                self.assertEqual(generate.await_args.args[1], "gemini-new")
            self.assertEqual(editorial.active_model(self.db, 7, editorial.settings(self.db,7,1)), "old")
            await editorial.model_picker(*args, "pick", ref)
            self.assertEqual(editorial.active_model(self.db, 7, editorial.settings(self.db,7,1)), "gemini-new")
            self.assertEqual(editorial.active_model(self.db, 7, editorial.settings(self.db,7,2)), "old")

    def test_billing_error(self):
        import httpx
        response = httpx.Response(402, text="secret", request=httpx.Request("GET", "https://example.org"))
        with self.assertRaises(httpx.HTTPStatusError) as caught:
            response.raise_for_status()
        message = editorial.api_error(caught.exception)
        self.assertIn("پرداخت", message)
        self.assertNotIn("secret", message)

    async def test_deepseek_api(self):
        import httpx
        def serve(request):
            self.assertEqual(request.headers["Authorization"], "Bearer dummy")
            self.assertEqual(request.url.host, "api.deepseek.com")
            return httpx.Response(200, json={
                "/models": {"data": [{"id": "deepseek-v4-flash"}]},
                "/user/balance": {"balance_infos": [{"currency": "USD", "total_balance": "3.25"}]},
                "/chat/completions": {"choices": [{"message": {"content": "OK"}}]},
            }[request.url.path])
        transport = httpx.MockTransport(serve)
        async with httpx.AsyncClient(transport=transport) as client:
            self.assertEqual(await editorial.deepseek_info(client, "dummy"), ["deepseek-v4-flash"])
            self.assertIn("3.25 USD", await editorial.deepseek_info(client, "dummy", True))
        with patch.object(httpx, "AsyncClient", return_value=httpx.AsyncClient(transport=transport)):
            self.assertEqual(await editorial.generate("DeepSeek", "deepseek-v4-flash", "dummy", "test"), "OK")

    async def test_optional_fallback(self):
        import httpx
        from cryptography.fernet import Fernet
        cipher = Fernet(Fernet.generate_key())
        for provider in ("Gemini", "DeepSeek"):
            self.db.execute("INSERT INTO ai_keys VALUES(7,?,?,?)",
                            (provider, "default", cipher.encrypt(provider.encode())))
        error = httpx.HTTPStatusError("payment", request=httpx.Request("POST", "https://example.org"),
                                      response=httpx.Response(402))
        args = self.db, cipher, 7, 1, self.cfg, "test"
        with patch.object(editorial, "generate", side_effect=error) as generate:
            with self.assertRaisesRegex(editorial.EditorialError, "402"):
                await editorial.generate_post(*args)
            self.assertEqual(generate.await_count, 1)
        self.cfg.update(fallback="DeepSeek", deepseek_model="deepseek-v4-pro")
        editorial.save(self.db, 7, 1, self.cfg)
        with patch.object(editorial, "generate", side_effect=[error, "OK"]) as generate:
            self.assertEqual(await editorial.generate_post(*args), "OK")
            generate.assert_awaited_with("DeepSeek", "deepseek-v4-pro", "DeepSeek", "test")

    async def test_router_empty_then_text(self):
        import httpx
        replies = iter([None, [{"type":"text", "text":"سلام"}]])
        def serve(request):
            return httpx.Response(200, json={"choices":[{"message":{"content":next(replies)}}]})
        client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
        with patch.object(httpx, "AsyncClient", return_value=client), patch("asyncio.sleep"):
            self.assertEqual(await editorial.generate("OpenRouter", "openrouter/free", "dummy", "test"), "سلام")

    async def test_router_embedded_quota(self):
        import httpx
        def serve(request):
            return httpx.Response(200, json={"error":{"code":429,"message":"secret"}})
        client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
        with patch.object(httpx, "AsyncClient", return_value=client):
            with self.assertRaisesRegex(editorial.EditorialError, "سهمیه") as caught:
                await editorial.generate("OpenRouter", "openrouter/free", "dummy", "test")
            self.assertNotIn("secret", str(caught.exception))

    async def test_preview_error(self):
        from telegram.error import BadRequest
        self.cfg["mode"] = "review"
        self.bot.send_message.side_effect = [BadRequest("secret"), None, None]
        await self.publish()
        msg = self.bot.send_message.await_args_list[1].args[1]
        self.assertIn("پیش‌نمایش", msg)
        self.assertNotIn("secret", msg)

    def test_persian_prose(self):
        good = "🔴 اختلال در Microsoft 365\n\nکاربران هنگام ورود به جلسات Teams و دسترسی به فایل‌های خود با مشکل روبه‌رو شدند."
        self.assertEqual(editorial.clean_post("تیتر: " + good.replace("کاربران", "**اخبار:** کاربران")), good)
        self.assertTrue(editorial.persian_post(good))
        for bad in [" Microsoft new outage", " جاودata", " गिराया", " príčina", " partial recovery"]:
            self.assertFalse(editorial.persian_post(good + bad))

    async def test_regeneration(self):
        self.db.execute("INSERT INTO ai_keys VALUES(7,'Gemini','test','dummy')")
        old = ("a"*16, "-1001234", "news", "https://example.org", "old")
        args = self.db, None, 7, 1, self.cfg, old[1], old
        bad = "اخبار: Microsoft new outage خدمات را गिराया و جاودata کرد"
        good = "تیتر: اختلال در Teams\n\nکاربران امروز برای دسترسی به فایل‌ها با مشکل روبه‌رو شدند."
        with patch.object(editorial, "article", return_value="source " * 100), patch.object(
                editorial, "generate_post", side_effect=[bad, good, bad, bad, bad]) as generate:
            row = await editorial.compose(*args)
            self.assertTrue(row[-1].startswith("اختلال"))
            self.assertEqual(generate.await_count, 2)
            with self.assertRaises(editorial.EditorialError):
                await editorial.compose(*args)
            self.assertEqual(generate.await_count, 5)

    async def test_block_old_mixed_draft(self):
        row = ("a"*16, "-1001234", "news", "https://example.org", "متن جاودata")
        with self.assertRaises(editorial.EditorialError):
            await editorial.deliver(self.db, self.bot, 7, 1, self.cfg, row, lambda uid: True, False)
        self.bot.send_message.assert_not_called()
