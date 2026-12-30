from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

import pasarguard


class HostStatus(IsolatedAsyncioTestCase):
    async def test_only_new_hosts_set_active_and_on_hold(self):
        panel = pasarguard.Panel(None, "", "", "")
        panel.request = AsyncMock()
        for address in ("192.0.2.1", "us.example.com"):
            await panel.ensure_host("US-14", address, "inbound", [])
            panel.request.assert_awaited_once_with("POST", "host/", json={
                "remark": "US-14", "address": [address], "inbound_tag": "inbound",
                "priority": 0, "status": ["active", "on_hold"],
            })
            panel.request.reset_mock()
            existing = dict(remark="US-14", address=[address], inbound_tag="inbound",status=["active"])
            await panel.ensure_host("US-14",address,"inbound",[existing])
            panel.request.assert_not_awaited()
            self.assertEqual(existing["status"],["active"])
