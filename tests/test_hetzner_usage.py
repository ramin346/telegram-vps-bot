from datetime import datetime, timezone
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import hetzner


class Usage(IsolatedAsyncioTestCase):
    def test_traffic(self):
        server = dict(ingoing_traffic=None, outgoing_traffic=1200000000, included_traffic=1000000000)
        text = hetzner.traffic_report([server])
        self.assertIn("نامشخص", text)
        self.assertIn("120.0٪", text)
        self.assertIn("200.00 MB", text)
        self.assertNotIn("٪", hetzner.traffic_report([server, {}]))

    def test_price_cap_and_missing_plan(self):
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        price = dict(location="hel1", price_hourly={"gross":"0.10"}, price_monthly={"gross":"10"})
        pricing = dict(currency="EUR", server_types=[dict(id=1, prices=[price])])
        server = dict(location={"name":"hel1"}, server_type={"id":1}, created="2026-11-30T00:00:00Z")
        recent = dict(server, created="2026-12-19T23:30:00Z")
        text = hetzner.estimate([server, recent, {}], pricing, now)
        self.assertIn("10.10 EUR", text)
        self.assertIn("2 از 3", text)

    async def test_no_pricing(self):
        with patch.object(hetzner, "catalog", return_value=[{"outgoing_traffic":0}]), patch.object(
                hetzner, "request", side_effect=hetzner.APIError(403)):
            text = await hetzner.usage_report("dummy")
        self.assertIn("0 B", text)
        self.assertIn("در دسترس نیست", text)

    def test_plan_label_uses_catalog_specs(self):
        plan = {"name": "cpx-test", "cores": 4, "memory": 8.0}
        self.assertEqual(hetzner.plan_label(plan), "cpx-test · 4 vCPU · 8 GB RAM")
        self.assertIn("1.5 GB RAM", hetzner.plan_label(dict(plan, memory=1.5)))
        self.assertIn("— vCPU", hetzner.plan_label({"name": "cpx-test"}))
