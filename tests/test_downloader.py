import asyncio
import socket
import tempfile
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet
from yarl import URL

import bot
import hermes_downloader as d


class Downloads(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = temp.name
        self.telegram = AsyncMock()
        self.telegram.token = "test"
        self.telegram.send_message.return_value.message_id = 123
        self.key = Fernet(Fernet.generate_key())
        self.manager = d.Downloader(self.root, self.key, self.telegram, 1)
        self.file = b"\x00\x00\x00\x18ftypisom" + b"data"*100000
        self.requests = []
        self.uploaded = None

    async def asyncTearDown(self):
        await self.manager.close()

    async def origin(self, request):
        self.requests.append((request.raw_path, request.headers.get("Range"), request.headers.get("If-Range")))
        return web.Response(body=self.file, content_type="video/mp4", headers={"ETag": '"v1"'})

    async def upload(self, request):
        fields = await request.post()
        self.assertEqual(fields["chat_id"], "1")
        if request.path.endswith("sendVideo"):
            self.assertEqual(fields["supports_streaming"], "true")
            self.uploaded = fields["video"].file.read()
        else:
            self.uploaded = fields["document"].file.read()
        return web.json_response({"ok": True})

    async def fixture(self, handler=None):
        app = web.Application()
        app.router.add_get("/movie.mp4", handler or self.origin)
        app.router.add_post("/bottest/sendDocument", self.upload)
        app.router.add_post("/bottest/sendVideo", self.upload)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        url = str(server.make_url("/movie.mp4")) + "?sig=a%2Fb+3&expires=99999"
        # Only the in-process test origin may bypass the public-network guard.
        for key, value in (("checked", lambda raw: URL(raw, encoded=True)),
                           ("public_socket", lambda info: socket.socket(*info[:3])),
                           ("LOCAL_API", str(server.make_url("/")).rstrip("/"))):
            mock = patch.object(d, key, value)
            mock.start()
            self.addCleanup(mock.stop)
        self.manager.local = True
        return url

    async def test_signed_url_real_http_and_telegram_multipart(self):
        url = await self.fixture()
        j = self.manager.enqueue(url)
        self.assertNotIn("sig=", j.source)
        await self.manager.run(j)
        self.assertEqual(self.requests[0][0], "/movie.mp4?sig=a%2Fb+3&expires=99999")
        self.assertEqual(j.state, "done", j.note)
        self.assertEqual(self.uploaded, self.file)
        self.assertEqual(j.source, "")
        self.assertIn("100.0", self.manager.view(j)[0])
        j.expires = time.time()-1
        self.manager.expire()
        self.assertFalse(self.manager.path(j).exists())
        self.assertFalse(self.manager.jobs)

    async def test_restart_range(self):
        async def partial(request):
            await self.origin(request)
            return web.Response(status=206, body=self.file[100:], headers={
                "ETag": '"v1"', "Content-Range": f"bytes 100-{len(self.file)-1}/{len(self.file)}"})
        url = await self.fixture(partial)
        j = self.manager.enqueue(url)
        j.state, j.validator = "running", '"v1"'
        self.manager.path(j).write_bytes(self.file[:100])
        self.manager.save(j)
        await self.manager.close()
        self.manager = d.Downloader(self.root, self.key, self.telegram, 1, local=True)
        restored = self.manager.jobs[j.key]
        self.assertEqual(restored.state, "queue")
        await self.manager.run(restored)
        self.assertEqual(self.requests[0][1:], ("bytes=100-", '"v1"'))
        self.assertEqual(self.uploaded, self.file)

    async def test_no_range_and_invalid_file(self):
        url = await self.fixture()
        j = self.manager.enqueue(url)
        self.manager.path(j).write_bytes(b"old")
        j.validator = '"v1"'
        await self.manager.run(j)
        self.assertEqual(self.uploaded, self.file)
        self.file = b"MZ" + self.file
        self.uploaded = None
        j = self.manager.enqueue(url)
        await self.manager.run(j)
        self.assertEqual(j.state, "failed")
        self.assertIsNone(self.uploaded)

    async def test_private_link(self):
        app = web.Application()
        app.router.add_get("/hermes/{token}", self.manager.serve)
        async with TestClient(TestServer(app)) as client:
            j = self.manager.enqueue("https://example.com/a.mp4")
            self.manager.path(j).write_bytes(self.file)
            url = self.manager.link(j)
            self.assertEqual((await client.get(url)).status, 404)
            j.state = "done"
            r = await client.get(url, headers={"Range": "bytes=5-10"})
            self.assertEqual(await r.read(), self.file[5:11])
            self.assertEqual((await client.get(url+"a")).status, 404)
            expired = self.key.encrypt_at_time(("hermes:"+j.key).encode(), int(time.time())-3700)
            self.assertEqual((await client.get("/hermes/"+expired.decode())).status, 404)

    async def test_network_guard(self):
        for address in ["127.0.0.1", "10.1.1.1", "169.254.169.254", "168.63.129.16", "::1", "::ffff:127.0.0.1"]:
            with self.assertRaises(d.Rejected):
                d.public_socket((socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, 80)))
        for raw in ["file:///etc/passwd", "https://user@host/a", "http://localhost:8080/", "ftp://host"]:
            with self.assertRaises(d.Rejected):
                d.checked(raw)
        for host in ["127.0.0.1", "2130706433", "localhost"]:
            with self.assertRaises(d.Rejected):
                self.manager.enqueue(f"http://{host}/file.mp4")
        with self.assertRaises(d.Rejected):
            await d.PublicResolver().resolve("localhost", 80)

    async def test_parallel_queue_pause_resume_cancel(self):
        jobs = [self.manager.enqueue("https://example.org/a.mp4") for _ in range(3)]
        event = asyncio.Event()
        async def wait(*args):
            await event.wait()
        self.manager.fetch = wait
        await self.manager.start()
        await asyncio.sleep(.05)
        self.assertEqual([j.state for j in jobs], ["running", "running", "queue"])
        for action, state in (("pause", "paused"), ("resume", "queue"), ("cancel", None)):
            await self.manager.action(SimpleNamespace(message=AsyncMock(message_id=5), edit_message_text=AsyncMock(),
                                                      data=f"dl:{action}:{jobs[0].key}"))
            self.assertEqual(getattr(self.manager.jobs.get(jobs[0].key), "state", None), state)

    async def test_owner_only(self):
        for owner in (True, False):
            self.assertEqual(any(b.callback_data == "dl:menu" for row in bot.menu(owner).inline_keyboard
                                 for b in row), owner)
        query = SimpleNamespace(answer=AsyncMock(), data="dl:menu")
        update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(type="private"),
                                 effective_user=SimpleNamespace(id=2))
        manager = AsyncMock()
        ctx = SimpleNamespace(bot_data={"downloader": manager}, user_data={})
        with patch.object(bot, "MAIN_OWNER_ID", 1, create=True):
            await bot.downloader_button(update, ctx)
            manager.action.assert_not_awaited()
            update.effective_user.id = 1
            await bot.downloader_button(update, ctx)
            manager.action.assert_awaited_once()

    async def test_owner_link_detection(self):
        msg = AsyncMock(message_id=7)
        msg.text = "https://example.org/movie.mp4?secret=long"
        msg.reply_text.return_value.message_id = 99
        update = SimpleNamespace(message=msg, effective_chat=SimpleNamespace(type="private"),
                                 effective_user=SimpleNamespace(id=1))
        ctx = SimpleNamespace(bot_data={"downloader": self.manager}, user_data={})
        with patch.object(bot, "MAIN_OWNER_ID", 1, create=True):
            await bot.handle_text(update, ctx)
            msg.delete.assert_awaited_once()
            job, = self.manager.jobs.values()
            self.assertEqual(job.message, 99)
            self.assertNotIn("secret", str(msg.reply_text.await_args))
            ctx.user_data["global_ip_input"] = True
            with patch.object(bot, "global_ip_text") as original:
                await bot.handle_text(update, ctx)
                original.assert_awaited_once()
            self.assertEqual(len(self.manager.jobs), 1)

    async def test_large_file_private_delivery_and_local_limit(self):
        self.manager.base = "https://cdn.example.org"
        for local, total, sends in [(False, 50_000_001, False), (True, 50_000_001, True),
                                    (True, 2_000_000_001, True)]:
            self.manager.local = local
            j = self.manager.enqueue("https://example.org/file.mp4")
            j.total = total
            self.manager.fetch = AsyncMock()
            self.manager.upload = AsyncMock()
            await self.manager.run(j)
            self.assertEqual(self.manager.upload.await_count, int(sends))
            self.assertEqual(j.state, "done")
            if not sends:
                self.assertIn("/hermes/", self.telegram.send_message.await_args.args[1])

    async def test_redirect_to_private_target(self):
        j = self.manager.enqueue("https://example.org/a.mp4")
        response = SimpleNamespace(status=302, headers={"Location": "https://127.0.0.1/secret"})
        session = SimpleNamespace(get=lambda *a, **kw: AsyncMock(__aenter__=AsyncMock(return_value=response)))
        with self.assertRaises(d.Rejected):
            await self.manager.fetch(j, session)

    async def test_scan_failure_never_delivers(self):
        url = await self.fixture()
        j = self.manager.enqueue(url)
        with patch.dict(d.os.environ, HERMES_CLAM="1"), patch.object(
                asyncio, "create_subprocess_exec", side_effect=FileNotFoundError):
            await self.manager.run(j)
        self.assertEqual(j.state, "failed")
        self.assertFalse(self.manager.path(j).exists())
        self.assertIsNone(self.uploaded)

    async def test_youtube_signed_media_to_telegram(self):
        import imageio_ffmpeg
        path = self.manager.root / "input.mp4"
        await d.social_media.child(imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error",
            "-f", "lavfi", "-i", "color=size=64x64:duration=1",
            "-f", "lavfi", "-i", "sine=duration=1", "-c:v", "mpeg4", "-c:a", "aac", str(path))
        self.file = path.read_bytes()
        media_url = await self.fixture()
        job = self.manager.enqueue("https://youtu.be/BaW_jenozKc?si=test")
        track = dict(url=media_url, ext="mp4", headers={})
        with patch.object(d.social_media, "resolve", return_value=[[track]]) as resolve:
            await self.manager.run(job)
            resolve.assert_awaited_once_with("https://www.youtube.com/watch?v=BaW_jenozKc")
        self.assertEqual(job.state, "done", job.note)
        self.assertEqual(self.uploaded, self.file)
        self.assertTrue(job.name.startswith("YouTube-"))
        self.assertIn("audio", str(self.manager.view(job)[1]))

    async def test_video_expiry_after_upload_survives_restart(self):
        j = self.manager.enqueue(await self.fixture())
        with patch.object(d.time, "time", return_value=2000000000):
            await self.manager.run(j)
            self.assertEqual(j.expires, 2000000120)
            await self.manager.close()
            self.manager = d.Downloader(self.root, self.key, self.telegram, 1)
        with patch.object(d.time, "time", return_value=2000000119):
            self.manager.expire()
            self.assertTrue(self.manager.path(j).exists())
        with patch.object(d.time, "time", return_value=2000000120):
            self.manager.expire()
            self.assertFalse(self.manager.path(j).exists())
            self.assertNotIn(j.key, self.manager.jobs)

    async def test_keep_nonvideo_failed_and_oversize(self):
        for name, error, total in (("x.jpg", None, 50), ("x.mp4", OSError(), 50),
                                   ("x.mkv", None, 50000001)):
            j = self.manager.enqueue("https://example.org/" + name)
            j.name, j.total = name, total
            self.manager.fetch = AsyncMock()
            self.manager.upload = AsyncMock(side_effect=error)
            with patch.object(d.time, "time", return_value=2000000000):
                await self.manager.run(j)
            self.assertEqual(j.expires, 2000000000 + d.DAY)

    async def test_replace_expired_progress_card(self):
        from telegram.error import BadRequest
        job = self.manager.enqueue("https://example.org/a.mp4")
        job.message = 77
        self.telegram.edit_message_text.side_effect = BadRequest("Message to edit not found")
        await self.manager.report(job)
        self.assertEqual(job.message, 123)
        self.telegram.send_message.assert_awaited_once()

    async def test_direct_video_audio_choice(self):
        import imageio_ffmpeg
        video = self.manager.root / "test.mp4"
        await d.social_media.child(imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-f", "lavfi",
            "-i", "color=size=64x64:duration=1", "-f", "lavfi", "-i", "sine=duration=1",
            "-c:v", "mpeg4", "-c:a", "aac", str(video))
        self.file = video.read_bytes()
        job = self.manager.enqueue(await self.fixture(), choose=True)
        self.assertEqual(job.state, "choose")
        self.assertFalse(self.requests)
        await self.manager.action(SimpleNamespace(message=AsyncMock(message_id=77), data=f"dl:pick:{job.key}:mp3"))
        await self.manager.run(job)
        self.assertEqual(job.state, "done", job.note)
        self.assertTrue(job.name.endswith(".mp3"))
        d.inspect_header(self.uploaded[:64], "mp3")
