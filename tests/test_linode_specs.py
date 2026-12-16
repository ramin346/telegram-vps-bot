from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import bot


class LinodeSpecs(IsolatedAsyncioTestCase):
    def test_plan(self):
        plan = dict(label="long" * 30, vcpus=4, memory=8192, price=dict(hourly=0.1, monthly=48))
        label = bot.linode_plan_label(plan, "it-mil")
        self.assertLessEqual(len(label), 64)
        self.assertIn("4 vCPU · 8 GB RAM · $48/mo", label)

    def test_existing(self):
        row = dict(id=1, label="server" * 30, ipv4=["8.8.8.8"], status="running",
                   specs=dict(memory=4096, vcpus=2))
        label = bot.linode_server_label(row)
        self.assertLessEqual(len(label), 64)
        self.assertIn("8.8.8.8 · 2 vCPU · 4 GB RAM · running", label)
        self.assertIn("— vCPU", bot.linode_server_label(dict(row, specs=None)))

    async def test_details(self):
        message = AsyncMock()
        row = dict(id=1, label="test", specs=dict(memory=16384, vcpus=8))
        with patch.object(bot.linode, "details", return_value=row):
            await bot.show_linode_details(message, {"instance": 1, "account_id": "test"}, "dummy")
        self.assertIn("8 vCPU · 16 GB RAM", message.reply_text.await_args.args[0])
