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
                                    sudoku_install.INSTALLER_SHA256, "v0.5.2"])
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
            sudoku_install.install(run, None, "debian", 24443)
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
            "INSERT INTO servers VALUES (7, 42, 'node.example', 22, 'root', NULL);"
        )
        self.msg = SimpleNamespace(reply_text=AsyncMock())
        self.query = SimpleNamespace(data="s:a1b2c3d4e5f6:sudoku:7", answer=AsyncMock(), message=self.msg)
        self.update = SimpleNamespace(callback_query=self.query,
                                      effective_user=SimpleNamespace(id=42),
                                      effective_chat=SimpleNamespace(type="private"))
        self.app = SimpleNamespace(create_task=Mock(side_effect=lambda coro, **kw: coro.close()))
        self.context = SimpleNamespace(user_data={"servers_token": "a1b2c3d4e5f6"}, application=self.app)
        for kwargs in ({"ADMIN_DB": self.db, "MAIN_OWNER_ID": 42}, {"private_admin": Mock(return_value=True)}):
            patcher = patch.multiple(bot, create=True, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def advance(self, action):
        nonce = self.context.user_data["sudoku_confirmation"]["nonce"]
        self.query.data = f"sd:{nonce}:{action}"
        assert re.fullmatch(sudoku_install.CALLBACK_PATTERN, self.query.data)

    async def choose_server_and_port(self):
        await bot.server_button(self.update, self.context)
        self.advance("8443")
        await bot.sudoku_button(self.update, self.context)
        self.advance("go")

    async def test_confirmation_is_single_use_and_starts_one_task(self):
        await self.choose_server_and_port()
        self.app.create_task.assert_not_called()
        await bot.sudoku_button(self.update, self.context)
        await bot.sudoku_button(self.update, self.context)
        self.app.create_task.assert_called_once()

    async def test_changed_server_refused(self):
        await self.choose_server_and_port()
        self.db.execute("UPDATE servers SET host = 'different.example'")
        await bot.sudoku_button(self.update, self.context)
        self.app.create_task.assert_not_called()

    async def test_non_owner_and_non_private_refused(self):
        await self.choose_server_and_port()
        self.update.effective_user.id = 99
        await bot.sudoku_button(self.update, self.context)
        self.update.effective_user.id = 42
        self.update.effective_chat.type = "group"
        await bot.sudoku_button(self.update, self.context)
        self.app.create_task.assert_not_called()

    async def test_expired_confirmation_refused(self):
        await self.choose_server_and_port()
        self.context.user_data["sudoku_confirmation"]["expires"] = time.monotonic() - 1
        await bot.sudoku_button(self.update, self.context)
        self.app.create_task.assert_not_called()


if __name__ == "__main__":
    unittest.main()
