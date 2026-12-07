import re
import shlex
import sqlite3
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import bot
import sudoku_install


class InstallerTest(unittest.TestCase):
    def test_fixed_installer(self):
        run = Mock(return_value=(0, "noise\nsudoku://abc123456_xyz\n"))
        self.assertEqual(sudoku_install.install(run, None, "root", 8443), "sudoku://abc123456_xyz")
        args = shlex.split(run.call_args.args[1])
        self.assertEqual(args[-4:], ["8443", sudoku_install.INSTALLER_URL,
                                    sudoku_install.INSTALLER_SHA256, "v0.5.2-1"])
        self.assertIn("SUDOKU_WARP=false", args[-6])
        self.assertIn("sha256sum -c", args[-6])

    def test_invalid_port_never_runs(self):
        run = Mock()
        for value in (22, True, "8443", "8443; id"):
            with self.assertRaises(ValueError):
                sudoku_install.install(run, None, "root", value)
        run.assert_not_called()

    def test_known_failure_does_not_expose_raw_output(self):
        run = Mock(return_value=(73, "sudoku://sensitive_test_only"))
        with self.assertRaisesRegex(sudoku_install.InstallError, "اشغال") as error:
            sudoku_install.install(run, None, "debian", 8443)
        self.assertNotIn("sensitive_test_only", str(error.exception))
        self.assertTrue(run.call_args.args[1].startswith("sudo -n "))

    def test_no_missing_or_ambiguous_link(self):
        for output in ("no output", "sudoku://abcdefgh\nsudoku://ijklmnop"):
            with self.assertRaises(sudoku_install.InstallError):
                sudoku_install.install(Mock(return_value=(0, output)), None, "root", 8443)


class TelegramFlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(
            "CREATE TABLE servers (id, user_id, host, port, username, secret);"
            "CREATE TABLE cloud_saved_names (server_id, name);"
            "INSERT INTO servers VALUES (7, 42, 'node.example', 22, 'root', NULL);"
            "INSERT INTO servers VALUES (8, 99, 'other.example', 22, 'root', NULL);"
        )
        self.msg = SimpleNamespace(reply_text=AsyncMock())
        self.query = SimpleNamespace(data="sudoku_install", answer=AsyncMock(), message=self.msg)
        self.update = SimpleNamespace(callback_query=self.query,
                                      effective_user=SimpleNamespace(id=42),
                                      effective_chat=SimpleNamespace(type="private"), effective_message=self.msg)
        self.app = SimpleNamespace(create_task=Mock(side_effect=lambda coro, **kw: coro.close()))
        self.context = SimpleNamespace(user_data={"servers_token": "a1b2c3d4e5f6"}, application=self.app)
        for kwargs in ({"ADMIN_DB": self.db, "MAIN_OWNER_ID": 42}, {"private_admin": Mock(return_value=True)}):
            patcher = patch.multiple(bot, create=True, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def open_picker(self):
        await bot.sudoku_button(self.update, self.context)
        buttons = self.msg.reply_text.call_args.kwargs["reply_markup"].inline_keyboard
        return [b.callback_data for row in buttons for b in row]

    async def test_main_menu_button_only_for_owner(self):
        for owner in (True, False):
            callbacks = [b.callback_data for row in bot.menu(owner).inline_keyboard for b in row]
            self.assertEqual("sudoku_install" in callbacks, owner)

    async def test_pick_starts_install_once_without_more_questions(self):
        callbacks = await self.open_picker()
        self.assertEqual(len([s for s in callbacks if ":pick:" in s]), 1)
        self.query.data = callbacks[0]
        self.assertIsNotNone(re.fullmatch(sudoku_install.CALLBACK_PATTERN, self.query.data))
        self.app.create_task.assert_not_called()
        await bot.sudoku_button(self.update, self.context)
        await bot.sudoku_button(self.update, self.context)
        self.app.create_task.assert_called_once()

    async def test_changed_server_refused(self):
        self.query.data = (await self.open_picker())[0]
        self.db.execute("UPDATE servers SET host = 'different.example' WHERE id = 7")
        await bot.sudoku_button(self.update, self.context)
        self.app.create_task.assert_not_called()

    async def test_other_users_server_refused(self):
        callback = (await self.open_picker())[0]
        self.query.data = callback.rsplit(":", 1)[0] + ":8"
        await bot.sudoku_button(self.update, self.context)
        self.app.create_task.assert_not_called()

    async def test_non_owner_and_non_private_refused(self):
        self.query.data = (await self.open_picker())[0]
        self.update.effective_user.id = 99
        await bot.sudoku_button(self.update, self.context)
        self.update.effective_user.id = 42
        self.update.effective_chat.type = "group"
        await bot.sudoku_button(self.update, self.context)
        self.app.create_task.assert_not_called()

    async def test_expired_picker_refused(self):
        self.query.data = (await self.open_picker())[0]
        self.context.user_data["sudoku_picker"]["expires"] = time.monotonic() - 1
        await bot.sudoku_button(self.update, self.context)
        self.app.create_task.assert_not_called()


if __name__ == "__main__":
    unittest.main()
