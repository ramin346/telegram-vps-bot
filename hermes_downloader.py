"""Owner-only HTTP and BitTorrent downloads. Never execute or unpack downloaded content."""
import asyncio
import base64
import json
import math
import logging
import os
import re
import secrets
import shutil
import socket
import sqlite3
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from ipaddress import ip_address, ip_network
from pathlib import Path

import aiohttp
import social_media
from aiohttp import web
from cryptography.fernet import InvalidToken
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard
from telegram.error import BadRequest, TelegramError
from yarl import URL

DAY = 86400
VIDEO_RETENTION = 120
LIMIT = 20 * 1024**3
RESERVE = 512 * 1024**2
STATES = dict(btsetup="تنظیمات تورنت", btinstall="نصب موتور", btfiles="انتخاب فایل", btremote="آماده روی VPS", choose="انتخاب کیفیت", queue="در صف", running="در حال دانلود", paused="متوقف", failed="ناموفق",
              sending="در حال ارسال", done="تکمیل شد")
TYPES = {
    "mp4": "video/mp4", "mkv": "video/x-matroska", "webm": "video/webm",
    "mov": "video/quicktime", "avi": "video/x-msvideo", "m4v": "video/x-m4v",
    "mp3": "audio/mpeg", "flac": "audio/flac", "ogg": "audio/ogg", "wav": "audio/wav",
    "m4a": "audio/mp4", "aac": "audio/aac", "jpg": "image/jpeg", "png": "image/png",
    "webp": "image/webp", "gif": "image/gif", "pdf": "application/pdf",
    "txt": "text/plain", "srt": "application/x-subrip", "vtt": "text/vtt",
}
LOCAL_API = "http://127.0.0.1:8081"


class Rejected(Exception):
    pass


def public_ip(address):
    ip = ip_address(address)
    if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
            or ip.is_link_local or str(ip) == "168.63.129.16"
            or (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo
                                    or ip in ip_network("64:ff9b::/96")))):
        raise Rejected("اتصال به آدرس داخلی یا رزروشده مجاز نیست.")


def public_socket(info):
    # Check the actual connection address too, including literal IPs that bypass DNS.
    family, kind, proto, _, address = info
    public_ip(address[0])
    return socket.socket(family, kind, proto)


class PublicResolver(aiohttp.ThreadedResolver):
    async def resolve(self, *args, **kwargs):
        records = await super().resolve(*args, **kwargs)
        for record in records:
            public_ip(record["host"])
        return records


def checked(raw):
    if not raw.isascii():
        # Encode Unicode path components without rewriting already signed query bytes.
        from urllib.parse import quote
        raw = quote(raw, safe=":/?&=+%#@!$'()*,;[]~")
    if len(raw) > 8192 or re.search(r"[\s\\\x00-\x1f\x7f]", raw):
        raise Rejected("لینک نامعتبر است.")
    try:
        url = URL(raw, encoded=True)
        if (url.scheme in ("https", "http") and url.raw_host and url.user is None
                and url.password is None and url.port in (80, 443)
                and "%" not in url.raw_host and url.raw_host.isascii()):
            host = url.raw_host.lower().rstrip(".")
            if host == "localhost" or host.endswith((".local", ".localhost", ".internal")):
                raise Rejected("نام میزبان داخلی مجاز نیست.")
            try:
                address = ip_address(host)
            except ValueError:
                if re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*", host):
                    raise Rejected("نشانی عددی داخلی یا نامعتبر است.")
            else:
                public_ip(address)
            return url.with_fragment(None)
    except (ValueError, UnicodeError):
        pass
    raise Rejected("فقط لینک مستقیم عمومی HTTP یا HTTPS روی پورت ۸۰ یا ۴۴۳ مجاز است.")


def filename(response):
    disposition = response.content_disposition
    name = (disposition.filename if disposition else None) or response.url.name
    ext = Path(name).suffix.lower().lstrip(".")
    mime = response.content_type.lower()
    if mime in ("text/html", "application/xhtml+xml", "application/javascript", "image/svg+xml"):
        raise Rejected("این لینک صفحهٔ وب یا محتوای فعال است.")
    if not ext or ext in ("php", "aspx"):
        ext = next((k for k, v in TYPES.items() if v == mime), "")
    if ext == "jpeg":
        ext = "jpg"
    if ext not in TYPES and not (os.getenv("HERMES_CLAM") == "1" and ext in ("zip", "7z", "rar", "gz")):
        raise Rejected("نوع فایل مجاز یا قابل تشخیص نیست.")
    stem = re.sub(r"[^\w -]", "_", Path(name).stem)[:48].strip()
    return (stem or "file") + "." + ext


def inspect_header(data, ext):
    import torrent_worker
    try:
        torrent_worker.inspect_header(data, ext)
    except torrent_worker.Rejected as exc:
        raise Rejected(str(exc)) from None


def size(n):
    for unit in ("بایت", "کیلوبایت", "مگابایت", "گیگابایت"):
        if n < 1024 or unit == "گیگابایت":
            return f"{n:.1f} {unit}"
        n /= 1024


@dataclass
class Job:
    key: str
    source: str
    expires: float
    state: str = "queue"
    name: str = "فایل"
    total: int = 0
    validator: str = ""
    note: str = ""
    message: int = 0
    slide: int = 0
    expanded: bool = False
    part: str = ""
    audio_of: str = ""
    output: str = "best"
    options: tuple = ()
    bt: dict | None = None


def button(label, action):
    return Button(label, callback_data="dl:" + action)


class FileRange(aiohttp.payload.Payload):
    """Stream a bounded range with a known multipart Content-Length."""
    def __init__(self, path, offset, length, progress, mime):
        super().__init__(path, content_type=mime)
        self._size = length
        self.offset = offset
        self.progress = progress

    def decode(self, encoding="utf-8", errors="strict"):
        raise TypeError("binary payload")

    async def write(self, writer):
        with self._value.open("rb") as stream:
            stream.seek(self.offset)
            remaining = self._size
            while remaining:
                chunk = await asyncio.to_thread(stream.read, min(512*1024, remaining))
                if not chunk:
                    raise OSError("Truncated upload")
                await writer.write(chunk)
                remaining -= len(chunk)
                await self.progress(stream.tell())


class Downloader:
    def __init__(self, root, cipher, bot, owner, local=False, base="", servers=None, login=None):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.bot, self.owner, self.cipher = bot, owner, cipher
        self.local, self.base = local, base.rstrip("/")
        self.db = sqlite3.connect(self.root / "queue.sqlite")
        self.db.execute("CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, payload TEXT)")
        self.jobs, self.tasks, self.rates = {}, {}, {}
        from cinema import Cinema
        self.cinema = Cinema()
        from torrent_search import Search
        self.search = Search()
        from torrent_manager import Torrents
        self.torrents = Torrents(self, servers, login)
        from upload_control import Uploads
        self.uploads = Uploads(self)
        self.sent = {}
        self.media = {}
        self.runner = self.loop = None
        for (raw,) in self.db.execute("SELECT payload FROM jobs"):
            j = Job(**json.loads(raw))
            if j.state == "btinstall":
                j.state = "btsetup"
            if j.state == "running":
                j.state = "queue"
            elif j.state == "sending":
                j.state, j.note = "done", "ارسال قطع شد؛ دوباره ارسال کن."
            self.jobs[j.key] = j
        self.expire()

    def path(self, j):
        return self.root / j.key

    def save(self, j):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO jobs VALUES (?,?)", (j.key, json.dumps(asdict(j))))
        self.jobs[j.key] = j

    def enqueue(self, raw, *, choose=False):
        if raw.lower().startswith("magnet:"):
            return self.torrents.add(raw)
        link = checked(raw)
        if link.path.lower().endswith(".torrent"):
            return self.torrents.add(raw)
        try:
            social = social_media.canonical(raw)
            raw = social or raw
        except ValueError as exc:
            raise Rejected(str(exc)) from None
        if len(self.jobs) >= 50:
            raise Rejected("صف پر است. چند فایل را حذف کن.")
        j = Job(secrets.token_hex(10), self.cipher.encrypt(raw.encode()).decode(), time.time() + DAY)
        if choose and social:
            j.state, j.output = "choose", ""
            j.options = ("qualities", "best", "mp3", "m4a")
            j.name = "Instagram" if "instagram.com/" in raw else "YouTube"
        elif choose and link.path.lower().endswith((".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi")):
            j.output, j.state, j.options = "", "choose", ("best", "mp3", "m4a")
        self.save(j)
        return j

    def remove(self, j):
        if j.bt:
            self.torrents.cleanup(j)
        for suffix in ("", ".audio", ".mux", ".part"):
            self.path(j).with_suffix(suffix).unlink(missing_ok=True)
        self.media.pop(j.key, None)
        with self.db:
            self.db.execute("DELETE FROM jobs WHERE id=?", (j.key,))
        self.jobs.pop(j.key, None)
        self.rates.pop(j.key, None)

    def expire(self):
        for j in list(self.jobs.values()):
            if j.expires <= time.time() and j.key not in self.tasks:
                self.remove(j)

    async def start(self):
        if self.base:
            try:
                url = checked(self.base)
                if url.scheme != "https" or url.query_string or url.fragment:
                    raise ValueError
                app = web.Application()
                app.router.add_get("/hermes/{token}", self.serve)
                self.runner = web.AppRunner(app, access_log=None)
                await self.runner.setup()
                await web.TCPSite(self.runner, "127.0.0.1", 8791).start()
            except (ValueError, OSError, Rejected):
                self.base = ""
                logging.warning("Hermes private download listener unavailable")
        self.loop = asyncio.create_task(self.schedule())

    async def close(self):
        self.cinema.reset()
        self.search.reset()
        pending = [t for t in [self.loop, self.uploads.watchdog, self.uploads.install, self.torrents.cleaning, *self.tasks.values()] if t]
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if self.runner:
            await self.runner.cleanup()
        self.db.close()

    def link(self, j):
        token = self.cipher.encrypt(("hermes:" + j.key).encode()).decode()
        return self.base + "/hermes/" + token

    async def serve(self, request):
        try:
            token = request.match_info["token"].encode()
            if len(token) > 256 or base64.urlsafe_b64encode(base64.urlsafe_b64decode(token)) != token:
                raise ValueError
            value = self.cipher.decrypt(token, ttl=3600).decode()
            if not re.fullmatch("hermes:[a-f0-9]{20}", value):
                raise ValueError
            j = self.jobs[value[7:]]
            if j.state != "done" or j.expires <= time.time():
                raise ValueError
        except (ValueError, InvalidToken, KeyError):
            raise web.HTTPNotFound() from None
        from urllib.parse import quote
        return web.FileResponse(self.path(j), headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(j.name),
            "Content-Type": "application/octet-stream", "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
        })

    async def schedule(self):
        while True:
            try:
                self.expire()
                if not self.torrents.cleaning or self.torrents.cleaning.done():
                    self.torrents.cleaning = asyncio.create_task(self.torrents.clean_remote())
                for j in list(self.jobs.values()):
                    if len(self.tasks) >= 2:
                        break
                    if j.state == "queue" and j.key not in self.tasks:
                        self.tasks[j.key] = asyncio.create_task(self.run(j))
            except Exception as exc:
                logging.warning("Downloader queue: %s", type(exc).__name__)
            await asyncio.sleep(1)

    async def sound(self, j, session, source, title):
        path = self.path(j)
        tmp = path.with_suffix(".mux")
        ext = source["ext"]
        if j.part != ext:
            j.validator = ""
        j.part = ext
        original = path.with_suffix(".audio") if ext in ("m4a", "webm") else path
        j.note = "دریافت صدا" if ext in ("webm", "m4a") else "دریافت ویدیو برای جداسازی صدا"
        await self.fetch(j, session, source, title)
        j.note = "آماده‌سازی فایل صوتی…"
        await self.report(j)
        try:
            if ext == j.output == "m4a":
                if not await social_media.playable_audio(original):
                    raise ValueError
                original.replace(path)
            else:
                if shutil.disk_usage(self.root).free < RESERVE + original.stat().st_size:
                    raise Rejected("فضای کافی برای تبدیل صدا نیست.")
                await social_media.convert_audio(original, ext, tmp, j.output)
                if not 0 < tmp.stat().st_size <= LIMIT:
                    raise ValueError
                tmp.replace(path)
            j.name, j.total = title + "." + j.output, path.stat().st_size
            j.part = j.validator = j.note = ""
        except (ValueError, asyncio.TimeoutError):
            raise Rejected("صدای قابل تبدیل پیدا نشد یا تبدیل فایل ناموفق بود.") from None
        finally:
            tmp.unlink(missing_ok=True)
            if original != path and not j.part:
                original.unlink(missing_ok=True)

    async def download(self, j, session):
        if j.audio_of:
            parent = self.jobs.get(j.audio_of)
            if not parent or parent.state not in ("done", "sending"):
                raise Rejected("ویدیوی اصلی در دسترس نیست.")
            if shutil.disk_usage(self.root).free < parent.total + RESERVE:
                raise Rejected("فضای کافی برای استخراج صدا نیست.")
            try:
                await social_media.audio_only(self.path(parent), self.path(j))
            except ValueError:
                raise Rejected("این ویدیو صدای قابل استخراج ندارد.") from None
            j.total = self.path(j).stat().st_size
            return
        raw = self.cipher.decrypt(j.source.encode()).decode()
        url = social_media.canonical(raw)
        if not url and j.output in ("mp3", "m4a"):
            ext = Path(checked(raw).path).suffix.lower()[1:]
            return await self.sound(j, session, {"url": raw, "ext": ext, "headers": {}}, "Audio-"+j.key[:6])
        if not url:
            return await self.fetch(j, session)
        instagram = "instagram.com/" in url
        site = "اینستاگرام" if instagram else "یوتیوب"
        j.note = f"در حال بررسی لینک {site}…"
        await self.report(j)
        tracks = self.media.pop(j.key, None)
        if not tracks:
            try:
                items = await social_media.resolve(url)
                if instagram and j.output in ("mp3", "m4a") and not j.expanded:
                    videos = [(i, item) for i, item in enumerate(items) if item[0]["ext"] != "jpg"]
                    if not videos:
                        raise Rejected("این پست عکس است و صدا ندارد.")
                    j.slide = videos[0][0]
                tracks = items[j.slide]
            except (OSError, ValueError, IndexError, asyncio.TimeoutError):
                raise Rejected(f"دریافت پست {site} ممکن نشد. عمومی بودن لینک، اتصال سرور و محدودیت ورود را بررسی کن.") from None
            if not j.expanded and len(items) > 1:
                remaining = [(i, item) for i, item in enumerate(items) if i != j.slide
                             and not (j.output in ("mp3", "m4a") and item[0]["ext"] == "jpg")]
                if len(self.jobs) + len(remaining) > 50:
                    raise Rejected("برای همهٔ اسلایدها در صف جا نیست.")
                j.expanded = True
                self.save(j)
                for index, item in remaining:
                    other = Job(secrets.token_hex(10), j.source, j.expires, slide=index,
                                expanded=True, name=f"اسلاید {index+1}", output=j.output)
                    self.media[other.key] = item
                    self.save(other)
        title = ("Instagram-" + str(j.slide+1) if instagram else "YouTube") + "-" + j.key[:6]
        variants = tracks[0].get("variants", {})
        if not j.output and tracks[0]["ext"] == "jpg":
            j.options, j.state, j.name = ("photo",), "choose", title
            j.note = "این اسلاید عکس است."
            self.media[j.key] = tracks
            self.save(j)
            return
        if not j.output and tracks[0]["ext"] in ("mp4", "m4a", "webm"):
            video = ["best", *sorted(variants, key=int, reverse=True)[:16]] if tracks[0]["ext"] == "mp4" else []
            j.options = tuple(video + ["mp3", "m4a"])
            j.state, j.note = "choose", ""
            j.name = title
            j.note = "صدا جداست و بدون دانلود تصویر دریافت می‌شود." if tracks[-1]["ext"] in ("m4a", "webm") else ""
            self.media[j.key] = tracks
            self.save(j)
            return
        if j.output in ("mp3", "m4a"):
            source = tracks[-1]
            if source["ext"] == "mp4" and variants:
                source = variants[min(variants, key=int)]
            return await self.sound(j, session, source, title)
        if j.output.isdecimal():
            if j.output not in variants:
                raise Rejected("این کیفیت دیگر موجود نیست. لینک را دوباره بفرست.")
            tracks = [variants[j.output], *tracks[1:]]
        if tracks[0]["ext"] in ("m4a", "webm"):
            raise Rejected("فقط صدا در دسترس است. لینک را دوباره بفرست.")
        path = self.path(j)
        audio, mux = path.with_suffix(".audio"), path.with_suffix(".mux")
        try:
            merged = False
            for index, track in enumerate(tracks):
                if index:
                    if await social_media.playable_audio(path):
                        break
                    merged = True
                ext = track["ext"]
                if j.part != ext:
                    j.validator = ""
                j.part = ext
                j.note = ("دریافت صدا" if index else "دریافت تصویر") if len(tracks) > 1 else ""
                await self.fetch(j, session, track, title)
            if merged:
                total = path.stat().st_size + audio.stat().st_size
                if total > LIMIT or shutil.disk_usage(self.root).free < total + RESERVE:
                    raise Rejected("فضای کافی برای ترکیب صدا و تصویر نیست.")
                j.note = "در حال ترکیب صدا و تصویر…"
                await self.report(j)
                try:
                    await social_media.merge(path, audio, mux, tracks[1]["ext"])
                except ValueError:
                    raise Rejected("ترکیب صدای یوتیوب با تصویر ناموفق بود.") from None
                j.total = mux.stat().st_size
                if j.total > LIMIT:
                    raise Rejected("حجم فایل ترکیبی بیش از حد مجاز است.")
                mux.replace(path)
                j.name = title + ".mp4"
            if not instagram and (merged or len(tracks) == 1) and not await social_media.playable_audio(path):
                j.validator = ""
                raise Rejected("صدای قابل پخش برای این ویدیوی یوتیوب پیدا نشد. فایل بی‌صدا ارسال نشد.")
            j.note = j.part = j.validator = ""
        finally:
            audio.unlink(missing_ok=True)
            mux.unlink(missing_ok=True)

    async def fetch(self, j, session, track=None, title=""):
        url = checked(track["url"] if track else self.cipher.decrypt(j.source.encode()).decode())
        path = self.path(j)
        if j.part in ("m4a", "webm"):
            path = path.with_suffix(".audio")
        offset = path.stat().st_size if path.exists() and j.validator else 0
        headers = {"Accept-Encoding": "identity"}
        if track:
            headers.update(track["headers"])
        if offset:
            headers.update({"Range": f"bytes={offset}-", "If-Range": j.validator})
        for _ in range(6):
            async with session.get(url, headers=headers, allow_redirects=False) as r:
                if r.status in (301, 302, 303, 307, 308):
                    dest = checked(str(url.join(URL(r.headers.get("Location", ""), encoded=True))))
                    if url.scheme == "https" and dest.scheme != "https":
                        raise Rejected("تغییر مسیر ناامن بود.")
                    url = dest
                    continue
                if r.status in (401, 403, 410):
                    raise Rejected("دسترسی رد شد یا لینک منقضی شده. لینک تازه بفرست.")
                if r.status == 416 and offset:
                    j.validator = ""
                    return await self.fetch(j, session, track, title)
                if r.status not in (200, 206):
                    raise Rejected(f"خطای سرور دانلود ({r.status})")
                if r.headers.get("Content-Encoding", "identity") != "identity":
                    raise Rejected("فشرده‌سازی انتقال پشتیبانی نمی‌شود.")
                validator = r.headers.get("ETag", "")
                if not validator or validator.startswith("W/"):
                    validator = r.headers.get("Last-Modified", "")
                if r.status == 206:
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("Content-Range", ""))
                    if (not offset or not match or int(match[1]) != offset or int(match[2])+1 != int(match[3])
                            or (validator and validator != j.validator)):
                        j.validator = ""
                        raise Rejected("ادامهٔ فایل معتبر نیست. دوباره تلاش کن.")
                    total = int(match[3])
                else:
                    offset, total = 0, r.content_length or 0
                name = title + "." + track["ext"] if track else filename(r)
                if track and track["ext"] == "jpg" and r.content_type in ("image/webp", "image/png"):
                    name = title + "." + r.content_type.split("/")[1]
                if total > LIMIT or total - offset > shutil.disk_usage(self.root).free - RESERVE:
                    raise Rejected("فضای کافی نیست یا حجم بیشتر از ۲۰ گیگابایت است.")
                with path.open("ab" if offset else "wb") as out:
                    j.name, j.total, j.validator = name, total, validator
                    self.save(j)
                    start = time.monotonic()
                    count = offset
                    if not offset:
                        first = await r.content.read(4096)
                        while len(first) < 64 and not r.content.at_eof():
                            first += await r.content.read(4096)
                        inspect_header(first, name.rsplit(".", 1)[1])
                        out.write(first)
                        count += len(first)
                    async for chunk in r.content.iter_chunked(256 * 1024):
                        count += len(chunk)
                        if count > LIMIT or shutil.disk_usage(self.root).free < RESERVE:
                            raise Rejected("سقف حجم یا فضای آزاد سرور کافی نیست.")
                        out.write(chunk)
                        elapsed = time.monotonic() - start
                        if elapsed >= 4:
                            out.flush()
                            self.rates[j.key] = (count - offset) / elapsed
                            await self.report(j)
                            start, offset = time.monotonic(), count
                    if total and count != total:
                        raise Rejected("فایل ناقص دریافت شد.")
                    j.total = count
                return
        raise Rejected("تعداد تغییر مسیرها بیش از حد است.")

    async def scan(self, j):
        if os.getenv("HERMES_CLAM") != "1":
            return
        try:
            proc = await asyncio.create_subprocess_exec(
                "clamdscan", "--stream", "--no-summary", str(self.path(j)),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                result = await asyncio.wait_for(proc.wait(), 300)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            if result:
                raise Rejected("فایل آلوده بود یا بررسی امنیتی کامل نشد.")
        except (OSError, asyncio.TimeoutError):
            raise Rejected("اسکن امنیتی در دسترس نیست.") from None

    @property
    def limit(self):
        return (2000 if self.local else 50) * 1_000_000

    async def upload(self, j):
        endpoint = LOCAL_API if self.local else "https://api.telegram.org"
        source = self.path(j)
        filename = j.name
        total = source.stat().st_size
        if not total or total != j.total:
            raise Rejected("اندازه فایل تغییر کرده است.")
        cap = min(self.limit, (1900 if self.local else 48)*1_000_000) if total > self.limit else total
        count = math.ceil(total/cap)
        video = self.uploads.video and count == 1 and filename.lower().endswith(".mp4")
        started = last = time.monotonic()

        async def progress(n):
            nonlocal last
            now = time.monotonic()
            self.sent[j.key] = n
            self.rates[j.key] = n / max(.001, now-started)
            if now-last >= 4 or (n == total and total >= 1_000_000):
                last = now
                await self.report(j)

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=7200, sock_connect=30)) as client:
            for index, offset in enumerate(range(0, total, cap), 1):
                label = filename if count == 1 else f"{filename}.{index:03}"
                if count > 1:
                    j.note = f"ارسال قسمت {index} از {count}"
                while True:
                    form = aiohttp.FormData()
                    form.add_field("chat_id", str(self.owner))
                    if video:
                        form.add_field("supports_streaming", "true")
                    mime = "video/mp4" if video else "application/octet-stream"
                    payload = FileRange(source, offset, min(cap, total-offset), progress, mime)
                    form.add_field("video" if video else "document", payload, filename=label, content_type=mime)
                    method = "sendVideo" if video else "sendDocument"
                    async with client.post(f"{endpoint}/bot{self.bot.token}/{method}",
                                           data=form, allow_redirects=False) as response:
                        if video and response.status == 400:
                            video = False
                            started = last = time.monotonic()
                            continue
                        if response.status != 200 or not (await response.json()).get("ok"):
                            raise Rejected("ارسال به تلگرام ممکن نشد.")
                    break
                if index < count:
                    await asyncio.sleep(1)

    async def run(self, j):
        if j.state == "choose":
            return
        try:
            if j.state != "sending":
                j.state, j.note = "running", ""
                self.save(j)
                await self.report(j)
                timeout = aiohttp.ClientTimeout(total=12*3600, sock_connect=20, sock_read=60)
                connector = aiohttp.TCPConnector(socket_factory=public_socket, resolver=PublicResolver(), force_close=True)
                async with aiohttp.ClientSession(connector=connector, timeout=timeout,
                        auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar()) as session:
                    if j.bt:
                        await self.torrents.download(j, session)
                    else:
                        await self.download(j, session)
                if j.state in ("choose", "btfiles", "btremote"):
                    await self.report(j)
                    return
                try:
                    await self.scan(j)
                except Rejected:
                    self.path(j).unlink(missing_ok=True)
                    raise
                j.expires, j.source = time.time() + DAY, ""
            if j.total <= self.limit or self.uploads.split or j.state == "sending":
                self.rates.pop(j.key, None)
                j.state, j.note = "sending", ""
                self.save(j)
                await self.report(j)
                try:
                    await self.upload(j)
                    j.note = ("فایل به تلگرام ارسال شد." if j.total <= self.limit else
                              "فایل چندقسمتی ارسال شد. قطعه‌ها را به ترتیب شماره به هم متصل کن.")
                    if TYPES.get(Path(j.name).suffix[1:].lower(), "").startswith("video/"):
                        j.expires = time.time() + VIDEO_RETENTION
                        j.note += " نسخهٔ سرور پس از ۲ دقیقه حذف می‌شود."
                except Exception:
                    j.note = "ارسال ناموفق بود. فایل روی سرور محفوظ است."
            else:
                j.note = "حجم فایل بیشتر از سقف ارسال تلگرام است."
            j.state = "done"
            self.save(j)
            await self.report(j, final=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            j.state = "failed"
            j.note = str(exc) if isinstance(exc, Rejected) else "دانلود قطع شد. لینک و اتصال را بررسی کن."
            self.save(j)
            await self.report(j, final=True)
        finally:
            self.rates.pop(j.key, None)
            self.sent.pop(j.key, None)
            self.tasks.pop(j.key, None)

    def view(self, j):
        if j.state in ("btsetup", "btfiles"):
            return self.torrents.view(j)
        if j.state == "btremote":
            return (f'✅ {j.name} · {size(j.total)}\nروی {j.bt["label"]} در ~/.local/share/hermes-torrent/{j.key}/output'
                    "\nپاک‌سازی پس از ۲۴ ساعت. برای ارسال یا لینک، فایل را به ربات منتقل کن.",
                    Keyboard([[button("انتقال به هرمس", "btfetch:"+j.key)],
                              [button("حذف از VPS", "cancel:"+j.key),button("صف", "menu")]]))
        if j.state == "choose":
            labels = {"qualities": "🎞 انتخاب کیفیت", "photo": "📸 دانلود عکس", "best": "🎬 بهترین کیفیت", "mp3": "🎵 فقط MP3", "m4a": "🎧 فقط M4A"}
            choices = [button(labels.get(opt, f"🎬 {opt}p"), f"pick:{j.key}:{opt}")
                       for opt in j.options if opt not in ("mp3", "m4a")]
            rows = [choices[i:i+2] for i in range(0, len(choices), 2)]
            if "mp3" in j.options:
                rows.append([button(labels[opt], f"pick:{j.key}:{opt}") for opt in ("mp3", "m4a")])
            rows.append([button("❌ لغو", "cancel:"+j.key), button("📋 صف دانلود", "menu")])
            if "qualities" in j.options:
                return (f"📥 {j.name}\nچه فایلی می‌خوای؟\nبرای دیدن وضوح‌های موجود «انتخاب کیفیت» رو بزن."
                        "\nبرای دریافت فقط صدا MP3 یا M4A رو انتخاب کن.", Keyboard(rows))
            if "photo" in j.options:
                return f"📸 {j.name}\n{j.note}", Keyboard(rows)
            hint = j.note or "برای جداسازی صدا، ویدیو موقتاً روی سرور دانلود می‌شود."
            return f"📥 {j.name}\nکیفیت تصویر یا فرمت صوتی را انتخاب کن.\n{hint}", Keyboard(rows)
        if not j.output and j.state in ("queue", "running"):
            return ("🔎 در حال بررسی کیفیت‌های موجود…\nدانلود فایل هنوز شروع نشده.", Keyboard([
                [button("❌ لغو", "cancel:"+j.key), button("📋 صف دانلود", "menu")]]))
        path = self.path(j)
        if j.part in ("m4a", "webm"):
            path = path.with_suffix(".audio")
        n = path.stat().st_size if path.exists() else 0
        if j.bt and j.state != "done":
            n = j.bt["received"]
        speed = self.rates.get(j.key, 0) if j.state == "running" else 0
        if j.state == "sending" and not j.note.startswith("کپی"):
            n = self.sent.get(j.key, 0)
            speed = self.rates.get(j.key, 0)
        eta = "نامشخص"
        if speed and j.total:
            minutes, seconds = divmod(math.ceil(max(0, j.total-n)/speed), 60)
            eta = f"{minutes//60:02}:{minutes%60:02}:{seconds:02}"
        percent = f"{100*n/j.total:.1f}٪" if j.total else "نامشخص"
        text = (f"📥 {j.name} · {STATES[j.state]}\nپیشرفت {percent} · {size(n)} از "
                f"{size(j.total) if j.total else 'نامشخص'}\nسرعت {size(speed)}/ثانیه · زمان مانده {eta}"
                f"\nفضای آزاد {size(shutil.disk_usage(self.root).free)}\n{j.note}")
        if j.state == "sending" and not j.note.startswith("کپی"):
            text += "\nانتقال به API " + ("محلی" if self.local else "ابری")
            if n == j.total:
                text += " · منتظر تأیید تلگرام"
        rows = []
        if j.state == "done":
            if j.bt:
                rows.append([button("📤 کپی روی VPS", "btcopy:"+j.key+":0")])
            if j.total > self.limit:
                rows.append([button("ارسال چندقسمتی به تلگرام", "send:"+j.key)])
            if j.name.startswith(("Instagram-", "YouTube-")) and j.name.endswith(".mp4"):
                rows.append([button("🎵 استخراج صدا", "audio:"+j.key)])
            text += f"\nحذف خودکار تا {max(0, math.ceil((j.expires-time.time())/60))} دقیقهٔ دیگر"
            if self.base:
                rows.append([button("🔗 لینک خصوصی تا یک ساعت یا حذف فایل", "link:"+j.key)])
            elif j.total > (2000 if self.local else 50)*1_000_000:
                text += "\nبرای لینک خصوصی، آدرس عمومی HTTPS را روی میزبان تنظیم کن."
            if j.total <= (2000 if self.local else 50)*1_000_000:
                rows.append([button("📤 ارسال دوباره", "send:"+j.key)])
        if j.state in ("running", "queue"):
            rows.append([button("⏸ توقف", "pause:"+j.key)])
        if j.state in ("paused", "failed"):
            rows.append([button("▶️ ادامه", "resume:"+j.key)])
        if j.state != "sending":
            rows.append([button("🗑 حذف فایل", "delete:"+j.key) if j.state == "done"
                         else button("❌ لغو دانلود", "cancel:"+j.key)])
        rows.append([button("📋 صف دانلود", "menu")])
        return text, Keyboard(rows)

    async def report(self, j, final=False):
        text, markup = self.view(j)
        try:
            if final and j.message:
                with suppress(TelegramError):
                    await self.bot.edit_message_text(text, chat_id=self.owner, message_id=j.message,
                                                     reply_markup=markup)
            if final or not j.message:
                if final and j.state == "done" and self.base and "ارسال شد" not in j.note:
                    text += "\n🔗 لینک خصوصی تا یک ساعت یا حذف فایل\n" + self.link(j)
                sent = await self.bot.send_message(self.owner, text, reply_markup=markup,
                                                   disable_web_page_preview=True, protect_content=True)
                j.message = sent.message_id
                self.save(j)
            else:
                await self.bot.edit_message_text(text, chat_id=self.owner, message_id=j.message,
                                                 reply_markup=markup)
        except BadRequest as exc:
            if j.message and not final and "message to edit not found" in str(exc).lower():
                j.message = 0
                await self.report(j)
        except TelegramError:
            pass

    async def menu(self, message, page=0):
        self.cinema.reset()
        self.search.reset()
        jobs = list(reversed(self.jobs.values()))
        page = min(page, max(0, (len(jobs)-1)//8))
        rows = [[button(f"{STATES[j.state]} · {j.name[:35]} · {j.key[:4]}", "info:"+j.key)]
                for j in jobs[page*8:page*8+8]]
        pages = []
        if page:
            pages.append(button("قبلی", f"page:{page-1}"))
        if len(jobs) > (page+1)*8:
            pages.append(button("بعدی", f"page:{page+1}"))
        if pages:
            rows.append(pages)
        rows.append([Button("🎬 فیلم و سریال",callback_data="film:home")])
        rows.append([button("🔎 جست‌وجوی تورنت", "find"),button("🧲 لینک یا فایل تورنت", "torrent")])
        rows.append([button("⚙️ مدیریت آپلود پیشرفته", "up:menu")])
        rows.append([button("🔄 تازه‌سازی", f"page:{page}")])
        await message.reply_text(
            f"📥 دانلود منیجر هرمس\nلینک مستقیم یا لینک عمومی اینستاگرام و یوتیوب را در یک پیام جدا بفرست.\n"
            f"فضای آزاد {size(shutil.disk_usage(self.root).free)} · {len(jobs)} مورد\n"
            f"۲ دانلود هم‌زمان · سقف ارسال {2000 if self.local else 50} مگابایت\n"
            "حذف ویدیو از سرور ۲ دقیقه پس از ارسال موفق به تلگرام؛ سایر فایل‌ها پس از ۲۴ ساعت.\n"
            + ("لینک خصوصی فعال است." if self.base else "لینک خصوصی تنظیم نشده است."),
            reply_markup=Keyboard(rows))

    async def action(self, query):
        _, action, *args = query.data.split(":")
        msg = query.message
        if action == "torrent":
            self.search.reset()
            return await msg.reply_text("🧲 لینک Magnet، فایل .torrent یا لینک مستقیم فایل تورنت را بفرست. لینک بدون پسوند هم پذیرفته می‌شود. "
                                        "مقصد و سرعت را انتخاب کن، سپس فهرست فایل‌ها را بگیر.",
                                        reply_markup=Keyboard([[button("🔎 جست‌وجوی تورنت", "find")], [button("لغو و برگشت", "menu")]]))
        if action in ("menu", "page"):
            return await self.menu(msg, int(args[0]) if args else 0)
        j = self.jobs.get(args[0])
        if not j or (j.expires <= time.time() and j.key not in self.tasks):
            return await msg.reply_text("فایل حذف شده یا زمان آن گذشته است.")
        if j.state == "btinstall" and action != "info":
            return await msg.reply_text("نصب در حال انجام است. پس از پایان نصب دوباره تلاش کن.")
        if action.startswith("bt"):
            if j.bt:
                return await self.torrents.action(query, j, action, args)
            return
        if action == "pick":
            if j.state != "choose" or len(args) != 2 or args[1] not in j.options:
                return await msg.reply_text("این انتخاب دیگر فعال نیست.")
            j.output = "" if args[1] == "qualities" else args[1]
            j.state, j.options, j.note = "queue", (), ""
            j.message = msg.message_id
            self.save(j)
            await self.report(j)
            return
        if action == "audio" and j.state == "done" and j.name.endswith(".mp4"):
            if len(self.jobs) >= 50:
                return await msg.reply_text("صف پر است.")
            item = Job(secrets.token_hex(10), "", time.time()+DAY,
                       name=j.name[:-4]+".m4a", audio_of=j.key)
            self.save(item)
            return await msg.reply_text("🎵 استخراج صدا به صف اضافه شد.")
        if action == "link" and self.base and j.state == "done":
            return await msg.reply_text("🔗 لینک خصوصی تا یک ساعت یا حذف فایل\n"+self.link(j),
                                        disable_web_page_preview=True, protect_content=True)
        if action == "pause" and j.state not in ("queue", "running"):
            return await msg.reply_text("این دانلود در حال اجرا نیست.")
        if action == "cancel" and j.state == "done":
            return await msg.reply_text("دانلود قبلاً تمام شده. برای حذف، جزئیات فایل را باز کن.")
        if action == "delete" and j.state != "done":
            return await msg.reply_text("فایل در حال استفاده است.")
        if action in ("pause", "cancel", "delete") and j.state != "sending":
            task = self.tasks.get(j.key)
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                self.tasks.pop(j.key, None)
            if action in ("cancel", "delete"):
                self.remove(j)
                if j.bt and j.bt["server"]:
                    return await msg.reply_text("از صف حذف شد. پاک‌سازی VPS در اولین اتصال انجام می‌شود.")
                return await msg.reply_text("دانلود و فایل آن حذف شد.")
            if j.state in ("running", "queue"):
                j.state = "paused"
        elif action == "resume" and j.state in ("paused", "failed"):
            j.state, j.note = "queue", ""
        elif action == "send" and j.state == "done" and j.key not in self.tasks:
            if len(self.tasks) >= 2:
                return await msg.reply_text("هر دو جایگاه مشغول‌اند. کمی بعد تلاش کن.")
            j.state, j.message, j.note = "sending", 0, ""
            self.tasks[j.key] = asyncio.create_task(self.run(j))
        self.save(j)
        text, markup = self.view(j)
        if action in ("pause", "resume"):
            try:
                await query.edit_message_text(text, reply_markup=markup)
                if j.state in ("paused", "queue"):
                    j.message = msg.message_id
                    self.save(j)
                return
            except TelegramError:
                pass
        await msg.reply_text(text, reply_markup=markup, protect_content=True)
