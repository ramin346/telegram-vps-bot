import asyncio
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import bot
import nanvps


class Hourly(IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        with patch.object(Path, "home", return_value=Path(tmp)):
            self.db, _ = bot.load_admins()
            self.cipher = bot.init_servers(self.db)
        self.addCleanup(self.db.close)
        self.enterContext(patch.multiple(bot, ADMIN_DB=self.db, SERVER_CIPHER=self.cipher,
                                        MAIN_OWNER_ID=7, create=True))
        self.msg = AsyncMock()
        self.query = SimpleNamespace(message=self.msg, answer=AsyncMock())
        self.update = SimpleNamespace(callback_query=self.query, effective_user=SimpleNamespace(id=7),
                                      effective_chat=SimpleNamespace(type="private"), message=self.msg)
        self.app = SimpleNamespace(bot=AsyncMock(), running=True, create_task=self.launch)
        self.ctx = SimpleNamespace(user_data={}, application=self.app)
        self.tasks = []
        self.expiry = int(bot.time.time())+1800
        self.price = "0.02"
        self.key = nanvps.save(self.db,self.cipher,7,"nx_test",self.order(),"8.8.8.8")
        self.db.execute("INSERT INTO nanvps_balances VALUES(7,?)",(self.cipher.encrypt(b"nb_test"),))
        self.read = self.enterContext(patch.object(nanvps,"request",side_effect=self.order))
        self.api = self.enterContext(patch.object(nanvps,"commerce",side_effect=self.pay))
        self.balance = self.enterContext(patch.object(nanvps,"balance",return_value=10))

    def launch(self, coro):
        self.tasks.append(asyncio.create_task(coro))

    def order(self, *args):
        return dict(orderId="test", status="active", type="vps", server={"ip":"8.8.8.8"},
                    expiresAt=datetime.fromtimestamp(self.expiry,timezone.utc).isoformat(),
                    extend={"prices":{"1":self.price,"24":"0.40"}})

    def pay(self, path, *, bearer, body):
        self.expiry += 3600
        return dict(orderId="test",priceUsd=self.price)

    async def click(self, action):
        self.query.data = action if action.startswith("nan:") else "nx:"+self.ctx.user_data["nanvps"]["nonce"]+":"+action
        await bot.nan_button(self.update, self.ctx)

    async def choose(self):
        await self.click(f"nan:view:{self.key}")
        await self.click("hourly")
        await self.click("hours7")
        self.api.assert_not_awaited()

    async def test_seven_single_charges_once(self):
        await self.choose()
        self.assertIn("0.14", self.msg.reply_text.await_args.args[0])
        before = self.expiry
        await self.click("confirm")
        await bot.nan_button(self.update,self.ctx)
        await asyncio.gather(*self.tasks)
        self.assertEqual(len(self.tasks),1)
        self.assertEqual(self.api.await_count,7)
        for call in self.api.await_args_list:
            self.assertEqual(call.args,("/extend",))
            self.assertEqual(call.kwargs,dict(bearer="nx_test",body=dict(hours=1,balanceToken="nb_test",payinCurrency="BALANCE")))
        self.assertEqual(self.expiry,before+7*3600)
        self.assertIn("7 از 7", self.app.bot.send_message.await_args.args[1])
        self.assertFalse(bot.NAN_BATCHES)

    async def test_custom_count(self):
        await self.click(f"nan:view:{self.key}")
        await self.click("extend")
        await self.click("hourly")
        for value in ("0", "-1", "3.5","۴"):
            self.msg.text=value
            await bot.handle_text(self.update,self.ctx)
        await self.click("confirm")
        await asyncio.gather(*self.tasks)
        self.assertEqual(self.api.await_count,4)

    async def test_stale_expiry_no_replay(self):
        await self.choose()
        self.api.side_effect=None
        self.api.return_value={"orderId":"test"}
        with patch.object(bot.asyncio,"sleep",new_callable=AsyncMock):
            await self.click("confirm")
            await asyncio.gather(*self.tasks)
        self.api.assert_awaited_once()
        self.assertIn("تأیید نشد",self.app.bot.send_message.await_args.args[1])

    async def test_insufficient_balance_after_two(self):
        await self.choose()
        self.balance.side_effect=[1,1,0]
        await self.click("confirm")
        await asyncio.gather(*self.tasks)
        self.assertEqual(self.api.await_count,2)
        self.assertIn("2 از 7",self.app.bot.send_message.await_args.args[1])

    async def test_stop(self):
        await self.choose()
        await self.click("confirm")
        await self.click("nan:halt:"+bot.NAN_BATCHES["test"]["stop_id"])
        await asyncio.gather(*self.tasks)
        self.api.assert_not_awaited()

    async def test_changed_price_over_budget(self):
        await self.choose()
        self.price="0.15"
        await self.click("confirm")
        await asyncio.gather(*self.tasks)
        self.api.assert_not_awaited()

    async def test_uncertain_payment_stops(self):
        await self.choose()
        self.api.side_effect=nanvps.APIError("timeout")
        await self.click("confirm")
        await asyncio.gather(*self.tasks)
        self.api.assert_awaited_once()
        self.assertIn("تراکنش",self.app.bot.send_message.await_args.args[1])

    async def test_confirmation_after_delayed_read(self):
        await self.choose()
        stale = self.order()
        self.read.side_effect = lambda token: stale if self.api.await_count == 1 and self.expiry == int(bot.cycle_expiry(stale))+3600 and not sleep.await_count else self.order()
        with patch.object(bot.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            await self.click("confirm")
            await asyncio.gather(*self.tasks)
        self.assertEqual(self.api.await_count,7)
        sleep.assert_awaited_once()

    async def test_cycle_does_not_run_during_batch(self):
        await self.choose()
        await self.click("confirm")
        plan = dict(remote="test", paused=False, due=0, buy_at=0)
        with patch.object(bot, "cycle_load", return_value=plan), patch.object(bot,"cycle_tick") as tick:
            await bot.run_nan_cycle(self.ctx,7,1)
            tick.assert_not_awaited()
        await asyncio.gather(*self.tasks)
        self.assertEqual(self.api.await_count,7)
