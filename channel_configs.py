"""Read recent public Telegram previews without joining channels."""
import asyncio
import hashlib
from html.parser import HTMLParser
import re
import time

import httpx

import config_rename


CHANNEL = re.compile(r"(?:(?:https?://)?t\.me/(?:s/)?|@)?([a-z][a-z0-9_]{3,31})/?", re.I | re.ASCII)
LINK = re.compile(r"""(?:vmess|vless|trojan|ss)://[^\s<>"'\u200b-\u200f]+""", re.I)
INTERVALS = (1, 3, 6, 12, 24)
running = set()


def init(db):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS config_sources (
            user_id INTEGER, channel TEXT, PRIMARY KEY(user_id, channel))""")
        db.execute("""CREATE TABLE IF NOT EXISTS config_schedule (
            user_id INTEGER PRIMARY KEY, hours INTEGER, due INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS config_seen (
            user_id INTEGER, digest TEXT, seen INTEGER, PRIMARY KEY(user_id, digest))""")


class Preview(HTMLParser):
    def __init__(self):
        super().__init__()
        self.depth = 0
        self.messages = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "div":
            if self.depth:
                self.depth += 1
            elif "tgme_widget_message_text" in (fields.get("class") or "").split():
                self.depth = 1
                self.parts = []
        if self.depth and tag in {"br", "pre", "code", "a"}:
            self.parts.append("\n")
            if tag == "a" and LINK.match(fields.get("href") or ""):
                self.parts.extend([fields["href"], "\n"])

    def handle_data(self, data):
        if self.depth:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if not self.depth:
            return
        if tag in {"pre", "code", "a"}:
            self.parts.append("\n")
        if tag == "div":
            self.depth -= 1
            if not self.depth:
                self.messages.append("".join(self.parts))


async def fetch(client, channel):
    if not re.fullmatch(r"[a-z][a-z0-9_]{3,31}", channel):
        return None
    async with client.stream("GET", f"https://t.me/s/{channel}") as response:
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > 3_000_000:
                return None
    parser = Preview()
    parser.feed(body.decode("utf-8", errors="replace"))
    parser.close()
    return parser.messages or None


def extract(messages):
    for message in reversed(messages):
        for match in LINK.finditer(message):
            link = match.group().rstrip("،؛.,)]")
            if len(link) > 16384:
                continue
            try:
                renamed = config_rename.rename(link, "vmessprotocol")
            except (ValueError, UnicodeError, RecursionError):
                continue
            yield hashlib.sha256(renamed.encode()).hexdigest(), renamed


def sources(db, uid):
    return [row[0] for row in db.execute(
        "SELECT channel FROM config_sources WHERE user_id=? ORDER BY channel", (uid,),
    )]


async def collect(db, bot, uid, mode, allowed):
    if uid in running:
        if mode != "auto":
            await bot.send_message(uid, "جمع‌آوری در حال اجراست.")
        return
    running.add(uid)
    try:
        channels = sources(db, uid)
        links, failed = await read_sources(channels)
        if not allowed(uid):
            return
        if mode == "auto":
            if not db.execute("SELECT 1 FROM config_schedule WHERE user_id=?", (uid,)).fetchone():
                return
            for digest, in db.execute("SELECT digest FROM config_seen WHERE user_id=?", (uid,)):
                links.pop(digest, None)
        if not links and mode == "auto" and not failed:
            return
        status = f"{len(links)} کانفیگ یکتا" if links else "کانفیگی پیدا نشد."
        if failed:
            status += "\nپیش‌نمایش قابل خواندن نبود: " + "، ".join(failed)
        output = "\n\n".join(links.values())
        if not links:
            await bot.send_message(uid, status)
        elif mode == "text" and len(output.encode("utf-16-le")) <= 7000:
            from html import escape
            await bot.send_message(uid, f"{status}\n<pre>{escape(output)}</pre>", parse_mode="HTML")
        else:
            await bot.send_document(uid, document=output.encode(), filename="vmessprotocol.txt", caption=status)
        now = int(time.time())
        with db:
            db.executemany("INSERT OR REPLACE INTO config_seen VALUES (?,?,?)",
                           [(uid, digest, now) for digest in links])
            db.execute("DELETE FROM config_seen WHERE user_id=? AND seen<?", (uid, now - 30 * 86400))
    finally:
        running.discard(uid)


async def read_sources(channels):
    links = {}
    failed = []
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        for channel in channels:
            try:
                messages = await asyncio.wait_for(fetch(client, channel), 15)
            except (httpx.HTTPError, asyncio.TimeoutError):
                messages = None
            if messages is None:
                failed.append("@" + channel)
            else:
                links.update(extract(messages))
    return links, failed
