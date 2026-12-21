import asyncio
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import imageio_ffmpeg
from cryptography.fernet import Fernet
from yt_dlp.extractor.instagram import InstagramIE

import hermes_downloader as d
import social_media as media


class Social(IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        bot = AsyncMock()
        bot.send_message.return_value.message_id = 123
        self.manager = d.Downloader(self.root, Fernet(Fernet.generate_key()), bot, 1)
        self.addAsyncCleanup(self.manager.close)

    def test_links(self):
        for short in ("youtu.be/", "m.youtube.com/shorts/", "www.youtube.com/watch?v="):
            self.assertEqual(media.canonical("https://"+short+"BaW_jenozKc"+("&list=abc" if "watch" in short else "?si=test")),
                             "https://www.youtube.com/watch?v=BaW_jenozKc")
        self.assertEqual(media.canonical("https://www.instagram.com/reel/Abc_123/?igsh=abc"),
                         "https://www.instagram.com/p/Abc_123/")
        self.assertIsNone(media.canonical("https://youtube.com.example.org/video.mp4"))
        with self.assertRaises(d.Rejected):
            self.manager.enqueue("https://youtube.com/playlist?list=xyz")
        with self.assertRaises(ValueError):
            media.select({"is_live": True}, False)

    def test_formats(self):
        video = dict(url="https://video.example.org/file", ext="mp4", height=720, acodec="aac")
        audio = dict(url="https://video.example.org/audio", ext="m4a", vcodec="none")
        hd = dict(video, height=1080, acodec="none", url="https://video.example.org/hd")
        tracks = media.select({"formats": [video, audio, hd, dict(hd, has_drm=True, height=2160)]}, False)[0]
        self.assertEqual([x["url"] for x in tracks], [hd["url"], audio["url"]])
        self.assertEqual(media.select({"formats": [video, hd]}, False)[0][0]["url"], video["url"])

    async def test_carousel(self):
        def fake(ie, url):
            return dict(entries=[ie._extract_product_media(
                dict(pk="12345", media_type=1, image_versions2={"candidates": [
                    dict(url="https://cdn.example.org/p.jpg", width=900, height=900)]})),
                ie._extract_product_media(dict(pk="12346", media_type=2, video_versions=[
                    dict(url="https://cdn.example.org/v.mp4", width=720, height=1280)]))])
        with patch.object(InstagramIE, "_real_initialize", lambda self: None), patch.object(
                InstagramIE, "_real_extract", fake):
            items = await asyncio.to_thread(media.extract, "https://www.instagram.com/p/TEST123/")
        j = self.manager.enqueue("https://instagram.com/p/TEST123")
        self.manager.fetch = AsyncMock()
        with patch.object(media, "resolve", return_value=items) as resolver:
            await self.manager.download(j, None)
            first, second = self.manager.jobs.values()
            await self.manager.download(second, None)
            resolver.assert_awaited_once()
            self.assertEqual([c.args[2]["ext"] for c in self.manager.fetch.await_args_list], ["jpg", "mp4"])
            await self.manager.download(first, None)
            self.assertEqual(len(self.manager.jobs), 2)

    async def test_mux_audio(self):
        video, audio, result, track = (self.root / p for p in ("v.mp4", "a.m4a", "result", "track"))
        await media.child(imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-f", "lavfi", "-i",
                          "color=size=64x64:duration=1", "-f", "lavfi", "-i", "sine=duration=1",
                          "-map", "0:v", "-c:v", "mpeg4", str(video), "-map", "1:a", "-c:a", "aac", str(audio))
        await media.merge(video, audio, result)
        await media.audio_only(result, track)
        d.inspect_header(result.read_bytes()[:64], "mp4")
        d.inspect_header(track.read_bytes()[:64], "m4a")
        self.assertGreater(track.stat().st_size, 1000)

    async def test_youtube_missing_metadata_or_incorrect_audio(self):
        video, audio = self.root / "silent.mp4", self.root / "sound.webm"
        await media.child(imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-f", "lavfi", "-i",
                          "color=size=64x64:duration=1", "-f", "lavfi", "-i", "sine=duration=1",
                          "-map", "0:v", "-c:v", "mpeg4", str(video), "-map", "1:a", "-c:a", "libopus", str(audio))
        self.assertFalse(await media.playable_audio(video))
        async def fetch(job, session, track, title):
            target = self.manager.path(job)
            if track["ext"] == "webm":
                target = target.with_suffix(".audio")
                target.write_bytes(audio.read_bytes())
            else:
                target.write_bytes(video.read_bytes())

        self.manager.fetch = fetch
        self.manager.upload = AsyncMock()
        for codec in (None, "aac"):
            formats = [dict(ext="mp4", acodec=codec, url="https://example.org/video"),
                       dict(ext="webm", vcodec="none", acodec="opus", url="https://example.org/audio")]
            items = media.select({"formats": formats}, False)
            job = self.manager.enqueue("https://youtu.be/BaW_jenozKc")
            with patch.object(media, "resolve", return_value=items):
                await self.manager.run(job)
            self.assertEqual(job.state, "done", job.note)
            self.assertTrue(await media.playable_audio(self.manager.path(job)))
        self.manager.upload.reset_mock()
        job = self.manager.enqueue("https://youtu.be/BaW_jenozKc")
        with patch.object(media, "resolve", return_value=[[items[0][0]]]):
            await self.manager.run(job)
        self.assertEqual(job.state, "failed")
        self.manager.upload.assert_not_awaited()

    async def test_quality_menu_and_audio_only(self):
        from types import SimpleNamespace
        source = self.root / "source.m4a"
        await media.child(imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-f", "lavfi",
                          "-i", "sine=duration=1", "-c:a", "aac", str(source))
        formats = [dict(url=f"https://example.org/{n}", ext="mp4", height=n, acodec="none")
                   for n in (360, 720, 1080)]
        formats.append(dict(url="https://example.org/music", ext="m4a", vcodec="none", acodec="aac"))
        items = media.select({"formats": formats}, False)
        self.manager.upload = AsyncMock()
        seen = []

        async def fetch(job, session, track, title):
            seen.append(track["url"])
            self.manager.path(job).with_suffix(".audio").write_bytes(source.read_bytes())
        self.manager.fetch = fetch
        for fmt in ("mp3", "m4a"):
            job = self.manager.enqueue("https://youtu.be/BaW_jenozKc", choose=True)
            await self.manager.action(SimpleNamespace(message=AsyncMock(message_id=77), data=f"dl:pick:{job.key}:qualities"))
            with patch.object(media, "resolve", return_value=items):
                await self.manager.run(job)
            self.assertEqual(job.state, "choose")
            self.assertEqual(job.options, ("best", "1080", "720", "360", "mp3", "m4a"))
            msg = AsyncMock(message_id=42)
            await self.manager.action(SimpleNamespace(message=msg, data=f"dl:pick:{job.key}:2160"))
            self.assertEqual(job.state, "choose")
            await self.manager.action(SimpleNamespace(message=msg, data=f"dl:pick:{job.key}:{fmt}"))
            self.assertEqual(job.state, "queue")
            await self.manager.run(job)
            self.assertEqual(job.state, "done", job.note)
            self.assertTrue(job.name.endswith("." + fmt))
            path = self.manager.path(job)
            d.inspect_header(path.read_bytes()[:64], fmt)
            samples = await media.child(imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-i", str(path),
                                        "-map", "0:a:0", "-frames:a", "3", "-f", "s16le", "pipe:1")
            self.assertTrue(any(samples))
        self.assertEqual(seen, ["https://example.org/music"] * 2)
        self.assertEqual(self.manager.upload.await_count, 2)

    async def test_resolution_selection_after_restart(self):
        from types import SimpleNamespace
        formats = [dict(url=f"https://example.org/{n}", ext="mp4", height=n, acodec="aac")
                   for n in (360, 1080)]
        items = media.select({"formats": formats}, False)
        job = self.manager.enqueue("https://youtu.be/BaW_jenozKc", choose=True)
        with patch.object(media, "resolve", return_value=items), patch.object(media, "playable_audio", return_value=True):
            await self.manager.action(SimpleNamespace(message=AsyncMock(message_id=77), data=f"dl:pick:{job.key}:qualities"))
            await self.manager.run(job)
            cipher = self.manager.cipher
            await self.manager.close()
            # Open the saved queue without the in-memory signed media URLs.
            self.manager = d.Downloader(self.root, cipher, AsyncMock(), 1)
            self.addAsyncCleanup(self.manager.close)
            job = self.manager.jobs[job.key]
            self.manager.fetch = AsyncMock()
            await self.manager.action(SimpleNamespace(message=AsyncMock(message_id=77), data=f"dl:pick:{job.key}:360"))
            await self.manager.download(job, None)
            self.assertEqual(self.manager.fetch.await_args.args[2]["url"], "https://example.org/360")

    async def test_first_reply_requires_choice_before_network(self):
        from types import SimpleNamespace
        import bot
        msg = AsyncMock()
        msg.reply_text.return_value.message_id = 12
        ctx = SimpleNamespace(user_data={}, bot_data={"downloader": self.manager})
        update = SimpleNamespace(message=msg, effective_chat=SimpleNamespace(type="private"),
                                 effective_user=SimpleNamespace(id=1))
        self.manager.fetch = AsyncMock()
        with patch.object(bot, "MAIN_OWNER_ID", 1, create=True), patch.object(media, "resolve") as resolve:
            for link in ("https://youtu.be/BaW_jenozKc", "https://www.instagram.com/reel/Test123/"):
                msg.text = link
                await bot.handle_text(update, ctx)
                sent = msg.reply_text.await_args
                self.assertNotIn("در حال دانلود", sent.args[0])
                actions = {b.callback_data.split(":")[-1] for row in sent.kwargs["reply_markup"].inline_keyboard
                           for b in row if b.callback_data.startswith("dl:pick:")}
                self.assertEqual(actions, {"qualities", "best", "mp3", "m4a"})
            await self.manager.start()
            await asyncio.sleep(.05)
            self.assertFalse(self.manager.tasks)
            for job in self.manager.jobs.values():
                self.assertEqual(job.state, "choose")
                await self.manager.run(job)
            resolve.assert_not_called()
            self.manager.fetch.assert_not_called()
            await self.manager.action(SimpleNamespace(message=AsyncMock(message_id=12),
                                                       data=f"dl:pick:{job.key}:mp3"))
            self.assertEqual(job.output, "mp3")
            self.assertEqual(job.state, "queue")
