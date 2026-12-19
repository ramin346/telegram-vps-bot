from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import bot
import database_backup


class LinodePasswords(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.object(Path, "home", return_value=Path(tmp.name)):
            self.db, _ = bot.load_admins()
            self.cipher = bot.init_servers(self.db)
        self.addCleanup(self.db.close)
        p = patch.multiple(bot, create=True, ADMIN_DB=self.db, SERVER_CIPHER=self.cipher, MAIN_OWNER_ID=7)
        p.start()
        self.addCleanup(p.stop)
        self.db.execute("INSERT INTO linode_accounts(user_id,token) VALUES(7,?)", (self.cipher.encrypt(b"token"),))
        self.msg = AsyncMock()
        self.query = SimpleNamespace(data="li:default:0", message=self.msg, answer=AsyncMock())
        self.update = SimpleNamespace(message=self.msg, callback_query=self.query,
                                      effective_chat=SimpleNamespace(type="private"), effective_user=SimpleNamespace(id=7))
        self.ctx = SimpleNamespace(user_data={})

    async def test_default_and_selection(self):
        await bot.linode_button(self.update, self.ctx)
        self.msg.text = "secret&123"
        await bot.linode_text(self.update, self.ctx)
        self.msg.delete.assert_awaited_once()
        self.assertEqual(bot.linode_default(7, 0), self.msg.text)
        self.assertIsNone(bot.linode_default(8, 0))
        self.assertIsNone(bot.linode_default(7, 1))
        rows = database_backup.snapshot(self.db)
        self.assertNotIn(b"secret&123", rows["linode_passwords"][0][2])
        archive = database_backup.export_file(rows, self.cipher, "testbackup123")
        database_backup.replace_data(self.db, database_backup.restore_file(archive, "testbackup123", self.cipher))
        state = self.ctx.user_data["linode"] = dict(account_id=0, step="name", form={"region":"us-east", "type":"test"},
            plan={"price":{"hourly":0.1, "monthly":24}}, image_label="Ubuntu")
        self.msg.text = "test-server"
        await bot.linode_text(self.update, self.ctx)
        self.query.data = self.msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        await bot.linode_button(self.update, self.ctx)
        self.assertEqual(state["step"], "create_confirm")
        self.assertEqual(state["form"]["root_pass"], "secret&123")
        self.assertNotIn("secret&123", str(self.msg.reply_text.await_args))
        self.query.data = "li:default:0"
        await bot.linode_button(self.update, self.ctx)
        self.query.data = "lp:" + self.ctx.user_data["linode"]["nonce"] + ":forget"
        await bot.linode_button(self.update, self.ctx)
        self.assertIsNone(bot.linode_default(7, 0))

    async def test_details(self):
        row = dict(id=10, label="test", ipv4=["8.8.8.8"])
        bot.store_created_server(7, "linode", 10, "us-east", "test", instance=row, password="a&<secret>", account_id=0)
        state = dict(instance=10, account_id=0, viewer=7)
        with patch.object(bot.linode, "details", return_value=row):
            await bot.show_linode_details(self.msg, state, "dummy")
            self.assertIn("<code>a&amp;&lt;secret&gt;</code>", self.msg.reply_text.await_args.args[0])
            self.assertTrue(self.msg.reply_text.await_args.kwargs["protect_content"])
            self.assertIsNone(bot.linode_saved_password(8, state, "8.8.8.8"))

    async def test_batch_confirmation_and_partial_result(self):
        plan = dict(id="g6", price=dict(hourly=0.03, monthly=20))
        state = self.ctx.user_data["linode"] = dict(account_id=0, step="type", nonce="test",
            choices=[(plan, "test")], form={"region":"us-east", "image":"ubuntu"}, image_label="Ubuntu")
        await bot.linode_pick(self.msg, state, "token", 0)
        for number in ("0", "21", "1.1", "foo"):
            self.msg.text = number
            await bot.linode_text(self.update, self.ctx)
            self.assertEqual(state["step"], "count")
        with patch.object(bot.linode, "create", side_effect=[
                {"id":100, "ipv4":["8.8.8.8"]}, {"id":101, "ipv4":["1.1.1.1"]}, bot.linode.APIError()
        ]) as create:
            for text in ("۴", "web", "private-pass"):
                self.msg.text = text
                await bot.linode_text(self.update, self.ctx)
            create.assert_not_called()
            preview = self.msg.reply_text.await_args.args[0]
            self.assertIn("web-01, web-02, web-03, web-04", preview)
            self.assertIn("$0.12/h · $80/m", preview)
            self.assertNotIn("private-pass", preview)
            self.query.data = f"lp:{state['nonce']}:confirm"
            await bot.linode_button(self.update, self.ctx)
            self.assertIn("2 از 4", self.msg.reply_text.await_args.args[0])
            self.assertIn("نامشخص", self.msg.reply_text.await_args.args[0])
            await bot.linode_button(self.update, self.ctx)
            self.assertEqual([c.args[1]["label"] for c in create.await_args_list], ["web-01", "web-02", "web-03"])
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM servers WHERE user_id=7").fetchone()[0], 2)

    async def test_single_and_replacement(self):
        plan = dict(id="g6", price=dict(hourly=0.03, monthly=20))
        state = self.ctx.user_data["linode"] = dict(account_id=0, step="type", nonce="test",
            choices=[(plan, "test")], form={"region":"us-east", "image":"ubuntu"}, image_label="Ubuntu")
        await bot.linode_pick(self.msg, state, "token", 0)
        self.query.data = f"lp:{state['nonce']}:count:1"
        await bot.linode_button(self.update, self.ctx)
        self.assertEqual(state["step"], "name")
        self.assertEqual(bot.linode_labels("web", state["count"]), ["web"])
        state.update(step="type", nonce="test")
        await bot.linode_pick(self.msg, state, "token", 0, replacing=True)
        self.assertEqual(state["step"], "name")
        self.assertEqual(state["count"], 1)
