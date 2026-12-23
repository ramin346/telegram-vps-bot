import asyncio
import os
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from telegram.error import BadRequest
import bot
import cinema
import hermes_downloader as hd
from torrent_search import Hit


class CinemaTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.manager = hd.Downloader(tmp.name,Fernet(Fernet.generate_key()),AsyncMock(),1)
        self.manager.bot.send_message.return_value.message_id = 7
        self.addAsyncCleanup(self.manager.close)
        self.c = self.manager.cinema
        self.msg = AsyncMock()
        self.query = AsyncMock(message=self.msg)
        self.update = SimpleNamespace(message=self.msg, callback_query=self.query,
            effective_chat=SimpleNamespace(type="private"),effective_user=SimpleNamespace(id=1))
        self.ctx = SimpleNamespace(user_data={},bot_data={"downloader":self.manager},
                                   application=SimpleNamespace(create_task=asyncio.create_task))
        for p in (patch.object(bot,"MAIN_OWNER_ID",1,create=True),patch.dict(os.environ,
                  {"HERMES_WATCH_COUNTRY":"DE","HERMES_TMDB_TOKEN":"","HERMES_OPENSUBTITLES_KEY":""})):
            p.start()
            self.addCleanup(p.stop)

    async def click(self, op, n=0):
        self.query.data = "film:home" if op=="home" else f"film:{self.c.token}:{op}:{n}"
        self.assertRegex(self.query.data,cinema.PATTERN)
        await bot.cinema_button(self.update,self.ctx)
        if self.c.task:
            await self.c.task

    async def begin(self, name):
        await self.click("home")
        self.msg.text = name
        await bot.handle_text(self.update,self.ctx)
        await self.c.task

    async def fixture(self,url,params,headers=None):
        if "itunes.apple.com" in url:
            return {"results":[dict(trackId=11,trackName="Ranch movie",releaseDate="2001-01-01")]}
        if "/search/shows" in url:
            return [{"show":dict(id=12,name="The Ranch",premiered="2016-04-01",summary="<p>Story</p>",
                           rating={"average":7.5},webChannel={"name":"Netflix"},
                           image={"medium":"https://static.tvmaze.com/p.png"})}]
        if url.endswith("/shows/12/seasons"):
            return [dict(id=111,number=1),dict(id=222,number=2)]
        if url.endswith("/seasons/111/episodes"):
            return [dict(number=i,name="Ep "+str(i)) for i in range(1,11)]
        raise AssertionError(url)

    async def episode(self):
        with patch.object(cinema,"read_json",side_effect=self.fixture):
            await self.begin("ranch")
            self.assertEqual(self.c.items[0]["title"],"The Ranch")
            await self.click("detail")
            caption = self.msg.reply_photo.await_args.kwargs["caption"]
            for text in ("Netflix","The Ranch","2016","7.5","Story"):
                self.assertIn(text,caption)
            await self.click("seasons")
            await self.click("season")
            await self.click("episode")
            self.assertIn("The Ranch S01E01", self.msg.reply_text.await_args.args[0])

    async def test_ranch_episode_subtitles_and_season_fallback(self):
        await self.episode()
        await self.click("subs")
        link = self.msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url
        self.assertIn("S01E01",link)
        self.assertIn("sublanguageid-per",link)
        await self.click("current")
        with patch.object(cinema.torrent_search,"search",return_value=([],[])) as search:
            await self.click("find")
            search.assert_awaited_once_with("The Ranch S01E01")
            await self.click("findseason")
            search.assert_awaited_with("The Ranch S01")
        self.assertFalse(self.manager.jobs)

    async def test_batch_setup_replay_and_privacy(self):
        await self.episode()
        hits = [Hit("Test "+str(n),"fixture","magnet:?xt=urn:btih:"+str(n)*40)
                for n in range(1,8)]
        with patch.object(cinema.torrent_search,"search",return_value=(hits,[])):
            await self.click("find")
        await self.click("toggle",0)
        await self.click("files",1)
        await self.click("toggle",6)
        self.assertEqual(self.c.selected,{0,6})
        self.assertNotIn("magnet:",str(self.query.edit_message_text.await_args))
        await self.click("enqueue")
        await bot.cinema_button(self.update,self.ctx)
        self.assertEqual(len(self.manager.jobs),2)
        self.assertTrue(all(j.state=="btsetup" for j in self.manager.jobs.values()))

    async def test_persian_tmdb_providers_and_poster_failure(self):
        async def service(url,params,headers=None):
            self.assertEqual(headers,{"Authorization":"Bearer secret"})
            if url.endswith("/search/multi"):
                return dict(results=[dict(media_type="person"),dict(media_type="movie",id=5,
                  title="مثال",original_title="Sample",overview="خلاصه",release_date="2020-01-01",
                  poster_path="/x.jpg",vote_average=8)])
            return {"watch/providers":{"results":{"DE":{"flatrate":[{"provider_name":"Example TV"}]}}}}
        self.msg.reply_photo.side_effect = BadRequest("invalid image")
        with patch.dict(os.environ,{"HERMES_TMDB_TOKEN":"secret"}),patch.object(cinema,"read_json",side_effect=service):
            await self.begin("مثال")
            self.assertEqual(len(self.c.items),1)
            await self.click("detail")
            text = self.msg.reply_text.await_args.args[0]
            self.assertIn("Example TV",text)
            self.assertIn("JustWatch",text)
            self.assertNotIn("secret",str(self.msg.reply_text.await_args))
            self.assertEqual(self.c.code(),"Sample 2020")

    async def test_no_key_persian_and_missing_source(self):
        with patch.object(cinema,"translated_title",return_value="The Ranch"), \
             patch.object(cinema,"movie_search",side_effect=TimeoutError), \
             patch.object(cinema,"series_search",return_value=[]) as tv:
            await self.begin("مزرعه")
            tv.assert_awaited_once_with("The Ranch")
            self.assertIn("Apple",self.msg.reply_text.await_args.args[0])

    async def test_subtitle_api(self):
        with patch.dict(os.environ,{"HERMES_OPENSUBTITLES_KEY":"private"}), \
             patch.object(cinema,"read_json",return_value={"data":[{"attributes":
               {"language":"fa","url":"https://www.opensubtitles.com/fa/subtitles/42","release":"test"}},
               {"attributes":{"language":"fa","url":"http://127.0.0.1/"}}]}) as request:
            rows = await cinema.subtitles("Title",2,4)
            self.assertEqual(len(rows),1)
            self.assertEqual(request.await_args.args[1],dict(query="Title",season_number="2",episode_number="4",languages="fa"))
            self.assertNotIn("private",str(rows))

    async def test_owner_only_and_invalid_buttons(self):
        self.update.effective_user.id = 2
        await self.click("home")
        self.assertFalse(self.ctx.user_data)
        self.msg.reply_text.assert_not_awaited()
        self.update.effective_user.id = 1
        with patch.object(cinema,"read_json",side_effect=self.fixture):
            await self.begin("ranch")
            await self.click("detail",9999)
            self.assertIsNone(self.c.item)
            self.c.expires = 0
            await self.click("detail")
            self.assertIsNone(self.c.item)
        self.assertFalse(self.manager.jobs)

    async def test_empty_torrent_search_to_catalog(self):
        with patch.object(cinema.torrent_search,"search",return_value=([],[])):
            await self.manager.search.begin(SimpleNamespace(text="ranch",reply_text=self.msg.reply_text),
                                            self.ctx.user_data,self.ctx.application)
            await self.manager.search.task
        markup = self.msg.reply_text.return_value.edit_text.await_args.kwargs["reply_markup"]
        self.query.data = markup.inline_keyboard[0][0].callback_data
        self.assertRegex(self.query.data, cinema.PATTERN)
        with patch.object(cinema,"read_json",side_effect=self.fixture):
            await bot.cinema_button(self.update,self.ctx)
            await self.c.task
            self.assertEqual(self.c.items[0]["title"],"The Ranch")

    async def test_movie_and_queue_capacity(self):
        with patch.object(cinema,"read_json",side_effect=self.fixture):
            await self.begin("ranch")
            await self.click("detail",1)
        self.assertEqual(self.c.code(),"Ranch movie 2001")
        self.assertNotIn(("seasons",0),self.c.valid)
        hits = [Hit("movie","fixture","magnet:?xt=urn:btih:"+"a"*40)]
        with patch.object(cinema.torrent_search,"search",return_value=(hits,[])):
            await self.click("find")
            await self.click("toggle")
            with patch.object(self.manager,"jobs",dict.fromkeys(range(50))):
                await self.click("enqueue")
                self.assertIn("صف جا ندارد",self.msg.reply_text.await_args.args[0])
        self.assertFalse(self.manager.jobs)

    async def test_tmdb_season_lookup(self):
        item = {"source":"TMDB","id":123,"kind":"tv","summary":"Summary"}
        with patch.object(cinema,"tmdb",side_effect=[{"seasons":[{"season_number":2}]},
                                                        {"episodes":[{"name":"نمونه","episode_number":3}]}]) as api:
            seasons = await cinema.details(item)
            self.assertEqual(await cinema.episodes(item,seasons[0]),[(3,"نمونه")])
            api.assert_awaited_with("/tv/123/season/2",language="fa-IR")
