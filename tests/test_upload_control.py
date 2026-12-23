import asyncio
import os
from pathlib import Path
import socket
import tempfile
import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch, PropertyMock

from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.fernet import Fernet

import hermes_downloader as d
import upload_control as control


class UploadTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bot = AsyncMock(token="test")
        self.bot.send_message.return_value.message_id = 123
        self.m = d.Downloader(self.root, Fernet(Fernet.generate_key()), self.bot, 1, local=True)
        self.addAsyncCleanup(self.m.close)
        self.u = self.m.uploads
        self.msg = AsyncMock()
        self.app = Mock()
        self.j = d.Job("a"*20, "", time.time()+3600, state="sending", name="clip.mp4", total=10)
        self.m.save(self.j)
        self.m.path(self.j).write_bytes(b"0123456789")
        self.received = []
        app = web.Application()
        app.router.add_post("/bottest/{method}", self.receive)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.enterContext(patch.object(d, "LOCAL_API", str(server.make_url("/")).rstrip("/")))
        self.enterContext(patch.dict(os.environ, {"HERMES_LOCAL_TELEGRAM": ""}))

    async def receive(self, request):
        self.assertTrue(request.content_length)
        fields = await request.post()
        item = fields.get("video") or fields["document"]
        self.received.append((item.filename, item.file.read()))
        return web.json_response({"ok": True}, status=400 if "video" in fields else 200)

    async def test_ranges_reassemble(self):
        with patch.object(d.Downloader, "limit", new_callable=PropertyMock, return_value=6):
            await self.m.run(self.j)
        self.assertEqual(self.received, [("clip.mp4.001", b"012345"), ("clip.mp4.002", b"6789")])
        self.assertFalse(self.m.sent)
        self.assertIn("چندقسمتی", self.j.note)

    async def test_rejected_video_retries_document(self):
        await self.m.upload(self.j)
        self.assertEqual(self.received, [("clip.mp4", b"0123456789")]*2)

    async def test_progress(self):
        self.m.sent[self.j.key] = 4
        self.m.rates[self.j.key] = 2
        text = self.m.view(self.j)[0]
        self.assertIn("40.0", text)
        self.assertIn("00:00:03", text)

    async def test_persistence_and_cleanup(self):
        self.assertTrue(self.u.split)
        await self.u.action(self.msg, "video", self.app)
        await self.u.action(self.msg, "split_local", self.app)
        self.assertFalse(control.Uploads(self.m).split)
        self.assertFalse(control.Uploads(self.m).video)
        self.m.local = False
        self.assertFalse(self.u.split)
        orphan = self.root / ("b"*20+".part")
        current = self.m.path(self.j).with_suffix(".audio")
        for p in (orphan, current):
            p.touch()
        await self.u.action(self.msg, "clean", self.app)
        self.assertFalse(orphan.exists())
        self.assertTrue(current.exists())

    async def test_logout_failure_preserves_mode(self):
        self.u.pending = False
        control.prepare(self.root, {"local": True}).replace(self.root/"uploads.json")
        self.bot.log_out.return_value = False
        await self.u.finish()
        self.assertTrue(control.settings(self.root)["local"])

    async def test_switch_and_cooldown(self):
        self.m.local = False
        proc = Mock()
        proc.poll.return_value = None
        (self.root/"telegram-bot-api").touch()
        with patch.object(control, "launch", return_value=proc), patch.object(control, "credentials", return_value=True):
            await self.u.action(self.msg, "confirm_on", self.app)
        self.app.stop_running.assert_called_once()
        self.bot.log_out.assert_not_awaited()
        await self.u.finish()
        self.assertTrue(control.settings(self.root)["local"])
        self.m.local = True
        self.app.reset_mock()
        await control.Uploads(self.m).action(self.msg, "confirm_off", self.app)
        self.app.stop_running.assert_not_called()

    async def test_loopback_process_probe(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        binary = self.root/"telegram-bot-api"
        binary.write_text("#!/usr/bin/env python3\nimport socket,time\ns=socket.socket()\n"
                          f"s.bind(('127.0.0.1',{port}))\ns.listen()\ntime.sleep(10)\n")
        binary.chmod(0o700)
        with patch.object(control, "PORT", port), patch.object(control, "credentials", return_value=True), \
             patch.dict(os.environ, TELEGRAM_API_ID="1", TELEGRAM_API_HASH="0"*32):
            proc = await asyncio.to_thread(control.launch, self.root)
            control.stop_api(proc)
            self.assertIsNotNone(proc.poll())
