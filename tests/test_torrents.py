import asyncio
import base64
import hashlib
import io
import os
from pathlib import Path
import re
import tempfile
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, MagicMock, patch
import zipfile

from cryptography.fernet import Fernet
import bot
import hermes_downloader as hd
import torrent_worker as worker
import torrent_manager as tm
try:
    import libtorrent as lt
except ImportError:
    lt = None


DATA = b"hermes local test"*7000
MAGNET = "magnet:?xt=urn:btih:" + "a"*40


def torrent():
    pieces = b"".join(hashlib.sha1(DATA[i:i+16384]).digest() for i in range(0,len(DATA),16384))
    return lt.bencode({b"info":{b"name":b"hello.txt", b"length":len(DATA),
                                 b"piece length":16384, b"pieces":pieces}})


class Torrents(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.cipher = Fernet(Fernet.generate_key())
        self.telegram = AsyncMock()
        self.telegram.send_message.return_value.message_id = 1
        self.manager = hd.Downloader(self.root,self.cipher,self.telegram,1)
        self.query = AsyncMock()
        self.query.message.message_id = 42

    async def asyncTearDown(self):
        await self.manager.close()

    async def click(self, j, action):
        op, _, arg = action.partition(":")
        self.query.data = f"dl:bt{op}:{j.key}" + (":"+arg if arg else "")
        self.assertRegex(self.query.data,"^"+tm.PATTERN+"$")
        await self.manager.action(self.query)

    async def test_magnet_gated_and_persistent(self):
        j = self.manager.enqueue(MAGNET)
        self.assertEqual(j.state,"btsetup")
        self.assertNotIn("a"*40,j.source)
        await self.click(j,"speed")
        await self.click(j,"cap")
        self.assertEqual((j.bt["speed"],j.bt["cap"]),(1,1))
        await self.click(j,"meta")
        self.assertEqual(j.state,"queue")
        j.state="running"
        self.manager.save(j)
        await self.manager.close()
        self.manager = hd.Downloader(self.root,self.cipher,self.telegram,1)
        restored = self.manager.jobs[j.key]
        self.assertEqual(restored.state,"queue")
        self.assertEqual(restored.bt["speed"],1)
        for invalid in ("magnet:?xt=bad","http://127.0.0.1/linux.torrent", "https://localhost/f.torrent"):
            with self.assertRaises(hd.Rejected):
                self.manager.enqueue(invalid)

    @skipUnless(lt,"local engine")
    async def test_owner_document_and_worker_metadata(self):
        doc = AsyncMock(file_name="file.TORRENT", file_size=len(torrent()))
        doc.get_file.return_value.download_as_bytearray.return_value = bytearray(torrent())
        msg = AsyncMock(document=doc)
        update = SimpleNamespace(message=msg, effective_chat=SimpleNamespace(type="private"),
                                 effective_user=SimpleNamespace(id=2))
        ctx = SimpleNamespace(user_data={},bot_data={"downloader":self.manager})
        with patch.object(bot,"MAIN_OWNER_ID",1,create=True), patch.object(bot,"backup_document"):
            await bot.ssh_or_backup_document(update,ctx)
            doc.get_file.assert_not_awaited()
            update.effective_user.id = 1
            await bot.ssh_or_backup_document(update,ctx)
        j, = self.manager.jobs.values()
        await self.click(j,"meta")
        await asyncio.wait_for(self.manager.run(j),10)
        self.assertEqual(j.state,"btfiles",j.note)
        await self.click(j,"file:0")
        self.assertEqual(j.total,len(DATA))
        await self.click(j,"zip")
        await self.click(j,"start")
        self.assertEqual(j.state,"queue")
        self.assertTrue(j.bt["zip"])
        self.assertEqual(j.bt["selected"],[0])

    async def test_url_limit_and_redirect(self):
        self.assertEqual(self.manager.enqueue("https://example.org/a.torrent?k=x").state,"btsetup")
        session = MagicMock()
        response = session.get.return_value.__aenter__.return_value
        response.status, response.headers = 302, {"Location":"http://127.0.0.1/private"}
        with self.assertRaises(hd.Rejected):
            await tm.metadata("https://example.org/x.torrent",session)
        with self.assertRaises(hd.Rejected):
            self.manager.torrents.add(b"d"* (worker.MAX_META+1))

    async def test_archive_uses_only_selected_files(self):
        (self.root/"piece-0").write_bytes(b"first")
        (self.root/"piece-1").write_bytes(b"other")
        with patch.object(worker,"emit"):
            worker.package(self.root,[[0,"001-first.txt",5]],True,worker.inspect_header)
        with zipfile.ZipFile(self.root/"output") as z:
            self.assertEqual(z.namelist(),["001-first.txt"])
            self.assertEqual(z.read("001-first.txt"),b"first")
        (self.root/"piece-0").write_bytes(b"MZbad")
        with self.assertRaises(worker.Rejected):
            worker.package(self.root,[[0,"001-first.txt",5]],False,worker.inspect_header)

    async def test_cancel_remote_cleanup_persisted(self):
        j = self.manager.enqueue(MAGNET)
        j.bt.update(server=9)
        path = self.manager.path(j).with_suffix(".bt")
        path.mkdir()
        self.manager.remove(j)
        self.assertFalse(path.exists())
        self.assertEqual(self.manager.db.execute("SELECT server FROM torrent_cleanup").fetchone(),(9,))
        with patch.object(self.manager.torrents,"connect",return_value=MagicMock()), patch.object(tm,"command",return_value=0) as cmd:
            await self.manager.torrents.clean_remote()
            self.assertIn(j.key,cmd.call_args.args[1])
        self.assertIsNone(self.manager.db.execute("SELECT server FROM torrent_cleanup").fetchone())

    async def test_remote_keeps_output_until_fetch(self):
        j = self.manager.enqueue(MAGNET)
        j.bt.update(server=9,selected=[0], files=[[0,"001-test.txt",4]])
        remote = MagicMock()
        remote.exec_command.return_value = (MagicMock(),io.BytesIO(b'{"complete":"001-test.txt","size":4}\n'),None)
        with patch.object(self.manager.torrents,"connect",return_value=remote):
            await self.manager.run(j)
            self.assertEqual(j.state,"btremote",j.note)
            self.assertNotIn(MAGNET,remote.exec_command.call_args.args[0])
            self.assertFalse(self.manager.path(j).exists())
            await self.click(j,"fetch")
            with patch.object(tm,"copy_file",side_effect=lambda c,path,*args:path.write_bytes(b"test")), patch.object(self.manager,"upload") as upload:
                await self.manager.run(j)
                upload.assert_awaited_once()
                self.assertEqual(j.state,"done")

    @skipUnless(lt,"local engine")
    async def test_loopback_peer_transfer_and_magnet(self):
        # No public trackers or DHT. Only a peer created in this temporary directory.
        def local():
            return lt.session(dict(enable_ip_notifier=False,enable_lsd=False,enable_natpmp=False,
                enable_upnp=False,enable_dht=False,listen_interfaces="127.0.0.1:0",
                alert_mask=int(lt.alert.category_t.storage_notification)))
        (self.root/"hello.txt").write_bytes(DATA)
        seed = local()
        handle = seed.add_torrent({"ti":lt.torrent_info(torrent()),"save_path":str(self.root)})
        for _ in range(80):
            if handle.status().is_seeding:
                break
            await asyncio.sleep(.05)
        self.assertTrue(handle.status().is_seeding)
        class Local:
            def __init__(self,*args):
                self.session = local()
            def add_torrent(self,p):
                h = self.session.add_torrent(p)
                h.connect_peer(("127.0.0.1",seed.listen_port()))
                return h
            def __getattr__(self,k):
                return getattr(self.session,k)
        end = time.monotonic()+25
        def deadline(*args,**kwargs):
            if time.monotonic()>end:
                raise TimeoutError
        with patch.object(worker,"network",Local), patch.object(worker,"emit",side_effect=deadline):
            for i,src in enumerate([tm.encode(torrent())[5:],lt.make_magnet_uri(lt.torrent_info(torrent()))]):
                folder = self.root/str(i)
                folder.mkdir()
                cfg = dict(source=src, allowed=["txt"],selected=[0],zip=False,speed=0,
                           expected=[[0,"001-hello.txt",len(DATA)]])
                result = await asyncio.to_thread(worker.download,lt,cfg,folder)
                worker.package(folder,*result,worker.inspect_header)
                self.assertEqual((folder/"output").read_bytes(),DATA)
