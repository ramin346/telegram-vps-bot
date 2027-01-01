from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import patch, MagicMock, AsyncMock
from types import SimpleNamespace
import backpack as bp


class BackPack(TestCase):
    def test_filter(self):
        ids = ["reverse/pck", "direct/pck", "direct/xdi+fec", "reverse/tcpmux+stripe"]
        self.assertEqual(bp.select(ids, "reverse"), [ids[0], ids[3]])
        self.assertEqual(bp.select(ids, "direct"), ids[1:3])
        self.assertEqual(bp.select(ids, "both"), ids)
        self.assertEqual(bp.select(ids, "manual", [ids[2]]), [ids[2]])
        with self.assertRaises(bp.Failed):
            bp.select(ids, "manual", ["pck"])

    def test_ip(self):
        ips = bp.addresses(
            [
                {
                    "addr_info": [
                        {"local": "fd00::1", "scope": "global"},
                        {"local": "2606:4700:4700::1111", "scope": "global"},
                    ]
                }
            ],
            "1.1.1.1",
        )
        self.assertEqual(ips, {"4": "1.1.1.1", "6": "2606:4700:4700::1111"})

    def test_install_failure(self):
        with self.assertRaisesRegex(bp.Failed, "جایگزین"):
            bp.prepare(None, MagicMock(return_value=(42, "")))

    def simulate(self, winner, healthy=True):
        ips = [
            {"4": "1.1.1.1", "6": "2606:4700:4700::1111"},
            {"4": "8.8.8.8", "6": "2001:4860:4860::8888"},
        ]
        ids = ["direct/xdi+fec", "direct/awg"]
        run = MagicMock(return_value=(0, ""))
        with patch.object(bp, "check", side_effect=ips), patch.object(
            bp, "measure", return_value=[winner, ips[0]["6"], 55, 30]
        ) as measure, patch.object(
            bp, "call", side_effect=[ids, ids, "secret", True, healthy, healthy]
        ) as call:
            msg = bp.deploy(
                ("iran", "out"), run, {"ip": "46", "only": ids}, lambda _: None
            )
            self.assertEqual(measure.call_args.args[3], list(ips[0].values()))
            self.assertEqual(call.call_args_list[2].kwargs["Peer"], ips[1]["6"])
            self.assertEqual(call.call_args_list[3].kwargs["Link"], "secret")
            self.assertNotIn("secret", msg)
            self.assertIn(bp.PORTS, msg)

    def test_winner(self):
        self.simulate("direct xdi+fec")

    def test_reject(self):
        for winner in ("", "direct awg", "reverse tcp"):
            with self.assertRaisesRegex(bp.Failed, "پیدا نشد"):
                self.simulate(winner)
        with self.assertRaisesRegex(bp.Failed, "تأیید نشد"):
            self.simulate("direct xdi+fec", False)


class Wizard(IsolatedAsyncioTestCase):
    async def test_flow(self):
        ctx = SimpleNamespace(user_data={})
        update = MagicMock()
        update.effective_chat.type = "private"
        update.effective_user.id = 1
        update.effective_message = AsyncMock()
        q = update.callback_query = AsyncMock()

        async def click(action):
            q.data = (
                "bp:new"
                if action == "new"
                else "bp:" + ctx.user_data["backpack"]["key"] + ":" + action
            )
            await bp.wizard(update, ctx, 1, lambda: [(1, "A"), (2, "B")], None, None)

        for action in ("new", "pickiran-1", "pickout-2", "ip6", "manual"):
            await click(action)
        self.assertEqual(ctx.user_data["backpack"]["ip"], "6")
        self.assertIn("prepare", ctx.user_data["backpack"]["options"])
        update.effective_user.id = 2
        await click("new")
        self.assertIn("prepare", ctx.user_data["backpack"]["options"])
