import asyncio
import os
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
import bot
import hermes_downloader as hd
import torrent_search as ts


class TorrentSearch(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.telegram = AsyncMock()
        self.telegram.send_message.return_value.message_id = 7
        self.manager = hd.Downloader(tmp.name,Fernet(Fernet.generate_key()),self.telegram,1)
        self.addAsyncCleanup(self.manager.close)
        self.msg = AsyncMock()
        self.query = AsyncMock(message=self.msg)
        self.update = SimpleNamespace(message=self.msg, callback_query=self.query,
            effective_chat=SimpleNamespace(type="private"),effective_user=SimpleNamespace(id=1))
        self.ctx = SimpleNamespace(user_data={},bot_data={"downloader":self.manager},
                                   application=SimpleNamespace(create_task=asyncio.create_task))
        for p in (patch.object(bot,"MAIN_OWNER_ID",1,create=True),patch.dict(os.environ,
                  {"HERMES_PROWLARR_URL":"","HERMES_PROWLARR_API_KEY":""})):
            p.start()
            self.addCleanup(p.stop)

    async def click(self, data):
        self.query.data = data
        await bot.downloader_button(self.update,self.ctx)

    async def test_owner_search_page_selection_and_replay(self):
        await self.click("dl:find")
        self.msg.text = "فیلم تست"
        docs = [dict(identifier=f"item{i}",title=f"Title {i}",item_size=500) for i in range(8)]
        with patch.object(ts,"read_json",return_value={"response":{"docs":docs}}) as get:
            await bot.handle_text(self.update,self.ctx)
            await self.manager.search.task
            self.assertIn("فیلم",dict(get.await_args.args[1])["q"])
        self.assertFalse(self.manager.jobs)
        search = self.manager.search
        text,markup = search.page(0)
        self.assertIn("Title 0",text)
        self.assertNotIn("Title 5",text)
        for row in markup.inline_keyboard[:-1]:
            for b in row:
                self.assertLessEqual(len(b.callback_data),64)
                self.assertTrue(re.fullmatch(ts.PATTERN,b.callback_data))
                self.assertNotIn("archive.org",b.callback_data)
        await self.click(f"dl:results:{search.token}:1")
        self.assertIn("Title 5",self.query.edit_message_text.await_args.args[0])
        choose = f"dl:result:{search.token}:5"
        await self.click(choose)
        await self.click(choose)
        job, = self.manager.jobs.values()
        self.assertEqual(job.state,"btsetup")
        url = self.manager.cipher.decrypt(job.source.encode()).decode()
        self.assertEqual(url,"https://archive.org/download/item5/item5_archive.torrent")
        self.assertNotIn("archive.org",job.source)

    async def test_denied_and_expired(self):
        self.update.effective_user.id = 2
        await self.click("dl:find")
        self.assertNotIn("torrent_search",self.ctx.user_data)
        self.msg.reply_text.assert_not_awaited()
        self.update.effective_user.id = 1
        self.manager.search.token = "a"*20
        self.manager.search.hits = [ts.Hit("a","Archive","https://example.com/a.torrent")]
        await self.click(f"dl:result:{'a'*20}:0")
        self.assertFalse(self.manager.jobs)

    async def test_empty_and_retry(self):
        await self.click("dl:find")
        self.msg.text = "https://example.org/"
        await bot.handle_text(self.update,self.ctx)
        self.assertTrue(self.ctx.user_data["torrent_search"])
        self.msg.text = "nothing"
        with patch.object(ts,"archive",return_value=[]):
            await bot.handle_text(self.update,self.ctx)
            await self.manager.search.task
        self.assertIn("پیدا نشد",self.msg.reply_text.return_value.edit_text.await_args.args[0])
        self.assertFalse(self.manager.jobs)

    async def test_prowlarr_sort_dedup_and_partial_failure(self):
        magnet = "magnet:?xt=urn:btih:"+"a"*40
        rows = [dict(title="duplicate",protocol="torrent",magnetUrl=magnet,seeders=1),
                dict(title="best",protocol="torrent",infoHash="A"*40,seeders=40),
                dict(title="private",protocol="torrent",downloadUrl="http://localhost/?apikey=secret"),
                dict(title="other",protocol="usenet",magnetUrl=magnet),
                dict(title="too big",protocol="torrent",infoHash="b"*40,size=hd.LIMIT+1)]
        with patch.dict(os.environ,{"HERMES_PROWLARR_URL":"http://127.0.0.1:9696","HERMES_PROWLARR_API_KEY":"secret"}), \
                patch.object(ts,"archive",side_effect=TimeoutError),patch.object(ts,"read_json",return_value=rows) as api:
            hits, failed = await ts.search("linux")
        self.assertEqual(failed,["Internet Archive"])
        self.assertEqual([h.title for h in hits],["best"])
        self.assertNotIn("secret",str(hits))
        self.assertEqual(api.await_args.args[0],"http://127.0.0.1:9696/api/v1/search")

    async def test_archive_rejects_bad_ids_and_limits_results(self):
        docs = [dict(identifier="../x"),dict(identifier="bad?x"),dict(identifier="big",item_size=hd.LIMIT+1)]
        docs += [dict(identifier=f"safe-{i}") for i in range(50)]
        with patch.object(ts,"read_json",return_value={"response":{"docs":docs}}):
            hits,failed = await ts.search("Linux")
        self.assertFalse(failed)
        self.assertEqual(len(hits),30)
        self.assertEqual(hits[0].title,"safe-0")

    async def test_menu_cancels_pending_search(self):
        await self.click("dl:find")
        self.msg.text = "linux"
        with patch.object(ts,"archive",side_effect=asyncio.Event().wait):
            await bot.handle_text(self.update,self.ctx)
            task = self.manager.search.task
            await self.click("dl:menu")
            await asyncio.gather(task,return_exceptions=True)
            self.assertTrue(task.cancelled())
            self.assertFalse(self.manager.search.hits)
