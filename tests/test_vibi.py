import sqlite3
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
import httpx
from cryptography.fernet import Fernet

import editorial
import vibi


class VibiTests(IsolatedAsyncioTestCase):
    async def test_prices(self):
        def serve(req):
            if req.url.path == "/v1/models":
                self.assertEqual(req.headers["Authorization"], "Bearer dummy")
                return httpx.Response(200, json={"data":[{"id":"image-test"}, {"id":vibi.DEFAULT_MODEL}]})
            self.assertNotIn("authorization", req.headers)
            return httpx.Response(200, json={"data":[dict(model_name=vibi.DEFAULT_MODEL,
                supported_endpoint_types=["openai"], group_model_pricing={"vibi_claude":dict(
                    billing_mode="ratio", quota_type=0, model_ratio=.5, group_ratio=1, completion_ratio=5)})]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            names, prices = await vibi.catalog(client, "dummy")
        self.assertEqual(names, [vibi.DEFAULT_MODEL])
        self.assertIn("$1 / $5", vibi.rates(prices[names[0]]))

    async def test_private_question(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        editorial.init(db)
        cipher = Fernet(Fernet.generate_key())
        db.execute("INSERT INTO ai_keys VALUES(7,'Vibi','demo',?)", (cipher.encrypt(b"dummy"),))
        cfg = editorial.settings(db, 7, 0)
        self.assertEqual(cfg["provider"], "Vibi")
        self.assertEqual(editorial.settings(db,7,1)["provider"], "Gemini")
        bot = AsyncMock()
        seen = []
        def serve(req):
            seen.append(str(req.url))
            return httpx.Response(200,json={"choices":[{"message":{"content":"پاسخ"}}]})
        client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
        with patch.object(httpx, "AsyncClient", return_value=client):
            await editorial.diagnose(db, cipher, bot, 7, cfg, editorial.diagnostic_prompt("HTTP 502"), lambda uid: True)
        self.assertEqual(seen, ["https://api.vibi.top/v1/chat/completions"])
        self.assertEqual(bot.send_message.await_args.args, (7,"پاسخ"))
        self.assertFalse(db.execute("SELECT * FROM ai_posts").fetchall())

    def test_secrets(self):
        for text in ["password=example", "Bearer abcdefghij", "-----BEGIN OPENSSH PRIVATE KEY-----",
                     "sk-abcdefgh123456789", "https://foo:bar@example.org"]:
            with self.assertRaises(editorial.EditorialError):
                editorial.diagnostic_prompt(text)

    def test_group_label_is_not_model(self):
        key = "sk-dummy-example-1234"
        for value in (key, f"{key}\nClaude kiro", f"Claude Kiro\nBearer {key}",
                      f"\u200e{key}\u200f\n\nvibi_claude"):
            self.assertEqual(editorial.parse_model_key(value, "Vibi"), (key, None))
        self.assertEqual(editorial.parse_model_key(key+"\nclaude-sonnet-4-6", "Vibi"),
                         (key, "claude-sonnet-4-6"))

    def test_bad_key_error(self):
        for value in ("Claude Kiro", "short", "sk-fake-token-123\nwrong model"):
            with self.assertRaises(editorial.EditorialError) as err:
                editorial.parse_model_key(value, "Vibi")
            self.assertNotIn("زمان", str(err.exception))
            self.assertNotIn("sk-fake", str(err.exception))
