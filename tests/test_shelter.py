from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import bot
import database_backup
import mizbanertebat
import shelter


class Shelter(IsolatedAsyncioTestCase):
    def setUp(self):
        home = self.enterContext(TemporaryDirectory())
        with patch.object(Path,"home",return_value=Path(home)):
            self.db, _ = bot.load_admins()
            self.cipher = bot.init_servers(self.db)
        self.addCleanup(self.db.close)
        self.enterContext(patch.multiple(bot,create=True,ADMIN_DB=self.db,SERVER_CIPHER=self.cipher,MAIN_OWNER_ID=7))
        self.msg = AsyncMock()
        self.ctx = SimpleNamespace(user_data={},bot=AsyncMock())
        self.query = SimpleNamespace(answer=AsyncMock(),message=self.msg)
        self.update = SimpleNamespace(callback_query=self.query, message=self.msg,
            effective_chat=SimpleNamespace(type="private"),effective_user=SimpleNamespace(id=7))
        self.db.execute("INSERT INTO shelter_accounts VALUES(7,?)",(self.cipher.encrypt(b"fake"),))

    async def click(self,action):
        if not action.startswith("sh:"):
            action = "shx:"+self.ctx.user_data["shelter"]["nonce"]+":"+action
        self.query.data = action
        await bot.shelter_button(self.update,self.ctx)

    async def test_alerts(self):
        self.db.execute("INSERT INTO mizbanertebat_accounts VALUES(7,?)",(self.cipher.encrypt(b"fake"),))
        with patch.object(shelter,"request",return_value={"balanceIrr":"2000000"}), patch.object(mizbanertebat,"_get") as api:
            for n in (200000,199999,150000,100000,99999,0,120000,90000,250000,175000):
                api.return_value = {"data":{"balance":str(n*10),"currency":"IRR"}}
                await bot.balance_alert_job(self.ctx)
            self.assertEqual(self.ctx.bot.send_message.await_count,4)
            self.assertIn("175,000",self.ctx.bot.send_message.await_args.kwargs["text"])
            api.return_value = {"balance":"نامعلوم"}
            await bot.balance_alert_job(self.ctx)
            self.assertEqual(self.ctx.bot.send_message.await_count,4)
        with patch.object(mizbanertebat,"_get",return_value={"wallet":{"balance":"۹۹٬۹۰۰","unit":"تومان"}}):
            self.assertEqual(await mizbanertebat.balance("fake"),99900)
        archive = database_backup.export_file(database_backup.snapshot(self.db),self.cipher,"test-password")
        database_backup.replace_data(self.db,database_backup.restore_file(archive,"test-password",self.cipher))
        self.assertEqual(bot.shelter_key(7),"fake")
        self.assertEqual(self.db.execute("SELECT level FROM balance_levels").fetchone(),(1,))

    async def test_hourly_delete(self):
        row = dict(id="xyz",hostname="server",status="active",billing="hourly",region="iran",ips=["8.8.8.8"],
            plan={"name":"small"},specs=dict(cores=1,ramMb=1024,diskGb=10))
        with patch.object(shelter,"request",side_effect=[dict(items=[row],total=1),row,{}]) as req:
            for a in ("sh:list","pick0","delete","confirm"):
                await self.click(a)
            await bot.shelter_button(self.update,self.ctx)
            self.assertEqual(req.await_count,3)
            req.assert_awaited_with("fake","/servers/xyz/delete",body={"hostname":"server"})

    async def test_purchase(self):
        p = dict(soldOut=False,slug="small",name="S",specs=dict(cores=1,ramMb=512,diskGb=10),
                 prices=[dict(months=1,totalIrr="500000")], os=[dict(id=42,name="Ubuntu")])
        with patch.object(shelter,"request",side_effect=[[p],p,p,{}]) as api:
            for a in ("sh:monthly","pick0","pick0","pick0"):
                await self.click(a)
            self.msg.text = "node-1"
            await bot.shelter_text(self.update,self.ctx)
            self.assertEqual(api.await_count,2)
            await self.click("confirm")
            await bot.shelter_button(self.update,self.ctx)
            self.assertEqual(api.await_count,4)
            key = self.db.execute("SELECT request_id FROM shelter_orders").fetchone()[0]
            api.assert_awaited_with("fake","/servers", body=dict(planSlug="small",periodMonths=1,
                hostname="node-1",osVirtId=42),purchase=key)

    async def test_hourly_requote(self):
        plan = dict(soldOut=False, slug="hourly1", name="H", specs=dict(cores=1,ramMb=1024,diskGb=15),
                    hourTotalIrr="10000", os=[dict(id=7,name="Debian")])
        for changed in (True,False):
            latest = dict(plan,hourTotalIrr="11000") if changed else plan
            with patch.object(shelter,"request",side_effect=[{"plans":[plan]},plan,latest,{}]) as api:
                for a in ("sh:hourly","pick0","pick0","pick0"):
                    await self.click(a)
                self.msg.text = "hourly-1"
                await bot.shelter_text(self.update,self.ctx)
                await self.click("confirm")
                if changed:
                    self.assertEqual(api.await_count,3)
                else:
                    self.assertEqual(api.await_args.args[1],"/servers/hourly")
                    self.assertNotIn("periodMonths",api.await_args.kwargs["body"])
