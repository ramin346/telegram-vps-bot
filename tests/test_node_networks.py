from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import bot
import host_checks


class NodeNetworks(IsolatedAsyncioTestCase):
    async def test_alias_and_private(self):
        info = {"connection": {"org": "Hetzner Online GmbH", "asn": 24940}}
        with patch.object(host_checks, "ip_metadata", return_value=info) as lookup:
            result = await host_checks.node_networks(["1.1.1.1", "1.1.1.1:443", "10.0.0.1"])
        lookup.assert_awaited_once()
        self.assertEqual(result["1.1.1.1"], "Hetzner Online GmbH (AS24940)")
        self.assertEqual(result["1.1.1.1:443"], result["1.1.1.1"])
        self.assertEqual(result["10.0.0.1"], "نامشخص")

    async def test_page(self):
        panel, message = AsyncMock(), AsyncMock()
        panel.nodes.return_value = [dict(id=i, name=str(i), status="offline", address=f"8.8.8.{i}") for i in range(1,7)]
        with patch.object(host_checks, "ip_metadata", return_value={"connection":{"isp":"Linode"}}) as lookup:
            await bot.show_disconnected_nodes(message, {}, panel, 1)
        lookup.assert_awaited_once()
        self.assertIn("Linode", message.reply_text.await_args_list[0].args[0])

    async def test_failure(self):
        with patch.object(host_checks, "ip_metadata", side_effect=host_checks.CheckError):
            self.assertEqual(await host_checks.node_networks(["8.8.8.8"]), {"8.8.8.8":"نامشخص"})
