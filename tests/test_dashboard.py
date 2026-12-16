from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from ipaddress import ip_address

import bot


class Dashboard(IsolatedAsyncioTestCase):
    def test_status(self):
        for row, expected in [
            ({"status":"active", "power_status":"stopped"}, "off"),
            ({"power":"on"}, "on"), ({"status":"offline"}, "off"),
            ({"status":"rebooting"}, "changing"), ({"status":"failed"}, "fault"),
            ({}, "unknown"), ({"status":"unexpected"}, "unknown"),
        ]:
            self.assertEqual(bot.server_state(row), expected)

    def test_counts(self):
        text = bot.dashboard_text([
            ("linode", "Linode A", ["on", "off"], []),
            ("aws", "AWS", ["fault", "unknown", "changing"], ["region"]),
            ("gcore", "CDN", [None]*10, []),
        ])
        self.assertIn("گزارش‌شده 5", text)
        self.assertIn("هاست CDN · 10", text)
        self.assertIn("ناقص", text)
        self.assertIn("🟢 1  ⚫ 1  🔴 1  🟡 1  ⚪ 1", text)

    async def test_account_failure_isolated(self):
        with patch.object(bot, "ADMIN_DB", None, create=True), patch.object(
                bot, "inventory_accounts", return_value=[("hetzner",1,"A"),("hetzner",2,"B")]), patch.object(
                bot, "gcore_profiles", return_value=[]), patch.object(bot, "mizbanertebat_token", return_value=None), patch.object(
                bot, "hetzner_token", side_effect=lambda uid, aid: str(aid)), patch.object(
                bot.hetzner, "catalog", side_effect=[[{"status":"running"}], bot.hetzner.APIError(403)]) as catalog:
            text = await bot.dashboard_report(7)
        self.assertEqual(catalog.await_count, 2)
        self.assertIn("گزارش‌شده 1", text)
        self.assertIn("B\n⚠️", text)

    async def test_ip_search_still_filters(self):
        rows = [{"label":"A", "ipv4":["1.1.1.1"]}, {"label":"B","ipv4":["8.8.8.8"]}]
        with patch.object(bot, "linode_token", return_value="dummy"), patch.object(bot.linode, "catalog", return_value=rows):
            result, errors = await bot.inventory_datacenter("linode", 2, "test", 7, ip_address("1.1.1.1"))
        self.assertEqual(len(result), 1)
        self.assertIn("A", result[0])
        self.assertFalse(errors)

    async def test_mizban(self):
        with patch.object(bot.mizbanertebat, "_get", return_value={"data":{"servers":[{"status":"running"}]}}):
            self.assertEqual(await bot.mizbanertebat.servers("dummy"), [{"status":"running"}])
