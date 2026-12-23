from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import bot
import pasarguard
import temporary_messages


INFO = """API_KEY = "12345678-1234-1234-1234-123456789abc"
export SERVICE_PROTOCOL= "gRPC" # protocol
SERVICE_PORT = 62050
API_PORT='62051'
-----BEGIN CERTIFICATE-----
QUJD
-----END CERTIFICATE-----"""


class NodeHistory(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        with patch.object(Path, "home", return_value=self.root):
            self.db, _ = bot.load_admins()
            self.cipher = bot.init_servers(self.db)
        self.addCleanup(self.db.close)
        self.enterContext(patch.multiple(bot, create=True, ADMIN_DB=self.db,
                                        SERVER_CIPHER=self.cipher, MAIN_OWNER_ID=7))
        self.msg = AsyncMock(chat_id=7)
        self.query = SimpleNamespace(message=self.msg, answer=AsyncMock(), data="node_history")
        self.update = SimpleNamespace(callback_query=self.query, effective_chat=SimpleNamespace(type="private"),
                                      effective_user=SimpleNamespace(id=7), effective_message=self.msg)
        self.ctx = SimpleNamespace(user_data={})
        self.state = dict(action="node", address=("192.0.2.1", 2222), username="root")
        bot.save_server(7, self.state["address"], "root", "dummy")
        bot.save_server(8, ("192.0.2.2", 22), "root", "dummy")

    def buttons(self):
        return self.msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard

    async def click(self, data):
        self.query.data = data
        await bot.node_history_button(self.update, self.ctx)

    async def test_pem_and_button_stay_together(self):
        with patch.object(bot, "run", side_effect=[(0, ""), (0, INFO)]) as run:
            await bot.operate(self.msg, self.state, Mock())
        self.assertEqual(run.call_count, 2)
        last = self.msg.reply_text.await_args
        self.assertIn("BEGIN CERTIFICATE", last.args[0])
        callback = self.buttons()[0][0].callback_data
        self.assertTrue(callback.startswith("pg:add:"))
        ticket = callback.split(":")[2]
        draft = pasarguard.load_install(self.db, self.cipher, 7, ticket)
        self.assertEqual(draft["node"]["connection_type"], "grpc")
        self.assertEqual(draft["node"]["port"], 62050)
        sent = SimpleNamespace(chat=SimpleNamespace(type="private", id=7), message_id=1,
                               from_user=SimpleNamespace(id=3, is_bot=True))
        temporary_messages.track_reply(self.db, sent, last.args[0], last.kwargs["reply_markup"], True)
        self.assertFalse(self.db.execute("SELECT 1 FROM temporary_messages").fetchone())
        await self.click("node_history")
        self.assertIn("✅", self.buttons()[0][0].text)
        await self.click(self.buttons()[0][0].callback_data)
        self.assertEqual(self.buttons()[0][0].callback_data, callback)
        self.db.execute("UPDATE pasarguard_installs SET expires=0")
        await self.click("nm:pick:1")
        self.assertEqual(self.buttons()[0][0].callback_data, "nm:read:1")

    async def test_recover_without_changes(self):
        self.state.update(action="node_read")
        with patch.object(bot, "run", return_value=(0, INFO)) as run:
            await bot.operate(self.msg, self.state, Mock())
        run.assert_called_once()
        command = run.call_args.args[1]
        self.assertNotIn("ufw", command)
        self.assertNotIn("docker", command)
        self.assertTrue(self.buttons()[0][0].callback_data.startswith("pg:add:"))
        self.assertNotIn("12345678", str(self.msg.reply_text.await_args))

    async def test_confirmation_and_isolation(self):
        with patch.object(bot, "login_saved_server", new_callable=AsyncMock) as login:
            await self.click("nm:read:2")
            await self.click("nm:rebuild:1")
            confirm = self.buttons()[0][0].callback_data
            await self.click("nm:confirm:1:"+"0"*16)
            login.assert_not_awaited()
            await self.click("nm:rebuild:1")
            confirm = self.buttons()[0][0].callback_data
            await self.click(confirm)
            self.assertEqual(self.ctx.user_data["action"], "node_recreate")
            await self.click(confirm)
            login.assert_awaited_once()

    def test_rebuild_keeps_existing_files(self):
        app, data = self.root/"app", self.root/"data"
        app.mkdir()
        script = bot.RECREATE_NODE.replace("/opt/pg-node", str(app)).replace("/var/lib/pg-node", str(data))
        cmd = 'docker() { echo "$@"; }\n'+script
        self.assertEqual(subprocess.run(["bash", "-c", cmd]).returncode, 73)
        (data/"certs").mkdir(parents=True)
        for path in (app/".env", app/"docker-compose.yml", data/"certs/ssl_cert.pem"):
            path.write_text("original")
        result = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=True)
        self.assertIn("up -d --force-recreate", result.stdout)
        self.assertEqual((app/".env").read_text(), "original")

    async def test_invalid_settings_preserve_certificate_and_recovery(self):
        with patch.object(bot, "run", side_effect=[(0, ""), (0, INFO.replace("62050", "99999"))]):
            await bot.operate(self.msg, self.state, Mock())
        self.assertIn("BEGIN CERTIFICATE", self.msg.reply_text.await_args.args[0])
        self.assertEqual(self.buttons()[0][0].callback_data, "node_history")
        self.assertFalse(self.db.execute("SELECT 1 FROM pasarguard_installs").fetchone())
