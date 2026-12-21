from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import bot
import mizbanertebat as api


class Mizban(IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = SimpleNamespace(user_data={})
        self.msg = AsyncMock(text="web-01")
        self.query = SimpleNamespace(message=self.msg, answer=AsyncMock())
        self.update = SimpleNamespace(callback_query=self.query, effective_chat=SimpleNamespace(type="private"),
                                      effective_user=SimpleNamespace(id=7), message=self.msg)
        self.token = self.enterContext(patch.object(bot,"mizbanertebat_token",return_value=b"encrypted"))
        self.enterContext(patch.object(bot,"private_admin",return_value=True))
        self.enterContext(patch.object(bot,"SERVER_CIPHER",create=True)).decrypt.return_value = b"fake-token"
        self.get = self.enterContext(patch.object(api,"_get"))
        self.post = self.enterContext(patch.object(api,"_request"))

    async def click(self,action):
        if not action.startswith("miz:"):
            action = "mz:"+self.ctx.user_data["miz"]["nonce"]+":"+action
        self.query.data = action
        await bot.mizbanertebat_button(self.update,self.ctx)

    async def test_balance(self):
        self.get.return_value = {"data":{"user":{"name":"Sara"},"balance":0,"currency":"IRR"}}
        await self.click("miz:balance")
        self.assertIn("0 IRR", self.msg.reply_text.await_args.args[0])

    async def test_detail_and_delete(self):
        row = dict(id=41,name="web",ip="8.8.8.8",status="running",password="hidden")
        self.get.side_effect = [{"data":{"servers":[row]}},{"server":row},row]
        await self.click("miz:list")
        await self.click("pick0")
        self.assertIn("<code>8.8.8.8</code>",self.msg.reply_text.await_args.args[0])
        self.assertNotIn("hidden",str(self.ctx.user_data))
        await self.click("delete")
        self.post.assert_not_awaited()
        await self.click("confirm")
        await bot.mizbanertebat_button(self.update,self.ctx)
        self.post.assert_awaited_once_with("fake-token","servers/41/delete","POST")

    async def test_create(self):
        self.get.side_effect = [{"plans":[dict(id=3,name="small",price=20)]},[dict(id=2,name="Ubuntu")]]
        await self.click("miz:create")
        await self.click("pick0")
        await self.click("pick0")
        await bot.miz_name(self.update,self.ctx)
        self.post.assert_not_awaited()
        await self.click("confirm")
        self.post.assert_awaited_once_with("fake-token","servers","POST",dict(name="web-01",plan_id=3,image_id=2))

    async def test_changed_account(self):
        self.get.return_value = [{"id":i} for i in range(10)]
        await self.click("miz:list")
        await self.click("page1")
        self.token.return_value = b"changed"
        await self.click("pick8")
        self.get.assert_awaited_once()
        self.post.assert_not_awaited()
