"""Private torrent search. Only an explicit result selection creates a job."""
import asyncio
from dataclasses import dataclass
import json
import os
import re
import secrets
import time
from urllib.parse import parse_qs

import aiohttp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup as Keyboard
from telegram.error import TelegramError
from yarl import URL

from hermes_downloader import LIMIT, Rejected, button, size
from torrent_manager import magnet

ARCHIVE = "https://archive.org/advancedsearch.php"
PAGE = 5
MAX_RESULTS = 30
TTL = 600
PATTERN = r"dl:(?:find|(?:result|results):[a-f0-9]{20}:[0-9]{1,2})"


@dataclass(frozen=True)
class Hit:
    title: str
    source: str
    link: str
    length: int | None = None
    seeds: int | None = None


def clean(text, limit):
    if not isinstance(text, str):
        return ""
    return " ".join("".join(c if c.isprintable() or c == "‌" else " " for c in text).split())[:limit]


def number(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def archive_hits(data):
    rows = data["response"]["docs"]
    if not isinstance(rows, list):
        raise ValueError
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = row.get("identifier")
        if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,99}",key):
            continue
        link = f"https://archive.org/download/{key}/{key}_archive.torrent"
        length = number(row.get("item_size"))
        if length is None or length <= LIMIT:
            yield Hit(clean(row.get("title"),100) or key, "Internet Archive", link, length)


def prowlarr_hits(rows):
    if not isinstance(rows, list):
        raise ValueError
    for row in rows:
        if not isinstance(row,dict) or str(row.get("protocol","")).lower() not in ("torrent","2"):
            continue
        title = clean(row.get("title"),100)
        length = number(row.get("size"))
        if not title or (length is not None and length > LIMIT):
            continue
        link = row.get("magnetUrl") or row.get("downloadUrl")
        if not isinstance(link,str) or not link.lower().startswith("magnet:"):
            info = row.get("infoHash")
            if not isinstance(info,str) or not re.fullmatch("[a-fA-F0-9]{40}",info):
                continue
            link = "magnet:?xt=urn:btih:"+info
        try:
            link = magnet(link)
        except (ValueError,Rejected):
            continue
        yield Hit(title, clean(row.get("indexer"),32) or "Prowlarr", link, length, number(row.get("seeders")))


async def read_json(url, params, headers=None):
    timeout = aiohttp.ClientTimeout(total=18,connect=6)
    async with aiohttp.ClientSession(timeout=timeout,cookie_jar=aiohttp.DummyCookieJar()) as session:
        async with session.get(url, params=params, headers=headers, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError
            body = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                body.extend(chunk)
                if len(body)>3*1024*1024:
                    raise ValueError
            return json.loads(body)


async def archive(term):
    words = re.findall(r"[\w]+",term, re.UNICODE)[:15]
    if not words:
        return []
    title = " AND ".join(f'"{word}"' for word in words)
    params = [("q",f'title:({title}) AND format:"Archive BitTorrent" AND NOT access-restricted-item:true'),
              ("fl[]","identifier"),("fl[]","title"),("fl[]","item_size"),
              ("rows","50"),("output","json")]
    return list(archive_hits(await read_json(ARCHIVE, params)))


async def prowlarr(term):
    base = URL(os.environ["HERMES_PROWLARR_URL"].strip())
    if (not base.host or base.user is not None or base.password is not None or base.query_string or base.fragment
            or not (base.scheme=="https" or (base.scheme=="http" and base.host in ("127.0.0.1","::1","localhost")))):
        raise ValueError
    data = await read_json(str(base).rstrip("/")+"/api/v1/search", {"query":term,"limit":"50"},
                           {"X-Api-Key":os.environ["HERMES_PROWLARR_API_KEY"].strip()})
    return sorted(prowlarr_hits(data),key=lambda h:h.seeds if h.seeds is not None else -1,reverse=True)


def configured():
    return bool(os.getenv("HERMES_PROWLARR_URL") and os.getenv("HERMES_PROWLARR_API_KEY"))


async def search(term):
    engines = [("Internet Archive",archive)]
    if configured():
        engines.insert(0,("Prowlarr",prowlarr))
    groups = await asyncio.gather(*(fn(term) for _,fn in engines),return_exceptions=True)
    failed, hits, seen = [], [], set()
    for (name,_),group in zip(engines,groups):
        if isinstance(group,BaseException):
            failed.append(name)
            continue
        for hit in group:
            info = re.search(r"urn:(?:btih|btmh):([a-z0-9]+)",parse_qs(hit.link[8:]).get("xt",[""])[0],re.I)
            key = info[1].lower() if info else hit.link
            if key not in seen:
                seen.add(key)
                hits.append(hit)
    return hits[:MAX_RESULTS],failed


def choices():
    return Keyboard([[button("🔎 جست‌وجوی جدید","find"),button("📋 صف دانلود","menu")]])


class Search:
    def __init__(self):
        self.token = None
        self.hits = []
        self.expires = 0
        self.task = None
        self.timer = None

    def reset(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.task and not self.task.done() and self.task is not asyncio.current_task():
            self.task.cancel()
        self.token = None
        self.hits.clear()
        self.term = ""
        self.task = None

    async def prompt(self,msg,state):
        self.reset()
        state["torrent_search"] = True
        sources = "Internet Archive و Prowlarr" if configured() else "Internet Archive"
        await msg.reply_text(f"🔎 اسم یا عنوان موردنظر را بفرست. نمونه‌اش Big Buck Bunny است.\n"
                             f"عبارت جست‌وجو به {sources} فرستاده می‌شود.",
                             reply_markup=Keyboard([[button("لغو","menu")]]),protect_content=True)

    async def begin(self,msg,state,app):
        term = clean(msg.text,121)
        if not 2 <= len(term) <= 120 or not re.search(r"\w",term) or re.search(r"https?://|magnet:",term,re.I):
            return await msg.reply_text("عنوانی بین ۲ تا ۱۲۰ حرف بفرست. برای ارسال لینک به منوی تورنت برگرد.",
                                        reply_markup=Keyboard([[button("🧲 تورنت","torrent")]]))
        state.pop("torrent_search",None)
        self.reset()
        self.token = secrets.token_hex(10)
        card = await msg.reply_text("🔎 در حال جست‌وجو…",protect_content=True,
                                    reply_markup=Keyboard([[button("لغو","menu")]]))
        self.task = app.create_task(self.finish(card,term,self.token))

    async def finish(self,card,term,token):
        try:
            hits, failed = await search(term)
            if self.token != token:
                return
            self.hits = hits
            self.term = term
            self.expires = time.monotonic()+TTL
            self.timer = asyncio.get_running_loop().call_later(TTL,self.reset)
            self.note = ("\nمنبع در دسترس نیست · " + "، ".join(failed)) if failed else ""
            if hits:
                text,markup = self.page(0)
            else:
                text = ("نتیجهٔ قابل دانلودی پیدا نشد. عنوان کوتاه‌تر یا انگلیسی را امتحان کن."
                        if not failed or (configured() and len(failed)==1) else "جست‌وجو در دسترس نیست. کمی بعد دوباره امتحان کن.")
                markup = Keyboard([[InlineKeyboardButton("🎬 جست‌وجوی همین نام در فیلم و سریال",
                                                          callback_data=f"film:again:{token}")],
                                   *choices().inline_keyboard])
                text += self.note
            try:
                await card.edit_text(text,reply_markup=markup,disable_web_page_preview=True)
            except TelegramError:
                await card.reply_text(text,reply_markup=markup,protect_content=True,disable_web_page_preview=True)
        except TelegramError:
            pass

    def page(self, index):
        start = index*PAGE
        pages = (len(self.hits)+PAGE-1)//PAGE
        lines = [f"🔎 {self.term} · صفحه {index+1} از {pages}"+self.note]
        rows = []
        for n,hit in enumerate(self.hits[start:start+PAGE],start):
            details = [hit.source]
            if hit.length:
                details.append("حدود "+size(hit.length))
            if hit.seeds is not None:
                details.append(f"{hit.seeds} سید")
            lines.append(f"{n+1}. {hit.title}\n"+" · ".join(details))
            rows.append([button(f"🧲 {n+1} · {hit.title[:42]}", f"result:{self.token}:{n}")])
        nav = [button(label,f"results:{self.token}:{p}") for label,p in
               (("قبلی",index-1),("بعدی",index+1)) if 0 <= p < pages]
        if nav:
            rows.append(nav)
        rows.extend(choices().inline_keyboard)
        lines.append("برای تنظیم مقصد و انتخاب فایل، روی عنوان بزن.")
        return "\n\n".join(lines),Keyboard(rows)

    async def select(self,query,manager):
        _,op,token,arg = query.data.split(":")
        n = int(arg)
        if token != self.token or time.monotonic() >= self.expires or n*(PAGE if op=="results" else 1)>=len(self.hits):
            return await query.message.reply_text("نتیجه منقضی شده. دوباره جست‌وجو کن.",reply_markup=choices())
        if op == "results":
            text,markup = self.page(n)
            return await query.edit_message_text(text,reply_markup=markup,disable_web_page_preview=True)
        hit = self.hits[n]
        try:
            job = manager.torrents.add(hit.link)
        except Rejected as exc:
            return await query.message.reply_text(str(exc),reply_markup=choices())
        self.reset()
        job.name = "🧲 "+hit.title[:60]
        job.note = hit.title+" · "+hit.source
        manager.save(job)
        await manager.report(job)
