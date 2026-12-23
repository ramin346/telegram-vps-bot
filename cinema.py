"""Private owner media browser. Catalog entries are independent of torrent results."""
import asyncio
import html
import os
import re
import secrets
import time
from urllib.parse import quote

from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard
from telegram.error import TelegramError
from yarl import URL

from hermes_downloader import size
from torrent_search import clean, read_json
import torrent_search

TMDB = "https://api.themoviedb.org/3"
MAZE = "https://api.tvmaze.com"
TTL = 900
PAGE = 6
PATTERN = r"^film:(?:home|again:[a-f0-9]{20}|[a-f0-9]{20}:[a-z]+:[0-9]{1,5})\Z"
START = Button("🎬 فیلم و سریال", callback_data="film:home")
QUEUE = Button("📥 دانلود منیجر", callback_data="dl:menu")
FOOT = [Button("🔍 جست‌وجوی تازه", callback_data="film:home"), QUEUE]


def region():
    code = os.getenv("HERMES_WATCH_COUNTRY","DE").strip().upper()
    return code if re.fullmatch("[A-Z]{2}",code) else "DE"


def safe_url(url, hosts):
    try:
        link = URL(url or "")
        if link.scheme=="https" and link.host in hosts and link.user is None and link.port == 443:
            return str(link)
    except (ValueError,TypeError):
        pass
    return ""


def short(value,n=100):
    return clean(html.unescape(re.sub("<[^>]+>"," ",str(value or ""))),n)


def entry(source, kind, key, title, original, date, summary, score, poster, link, channel=""):
    return dict(source=source,kind=kind,id=int(key),title=short(title),original=short(original or title),
                year=short(date,4),summary=short(summary,430),score=short(score,6),
                poster=poster,link=link,channel=short(channel,70))


async def tmdb(path, **params):
    headers = {"Authorization":"Bearer "+os.environ["HERMES_TMDB_TOKEN"].strip()}
    return await read_json(TMDB+path,params,headers)


async def tmdb_search(term):
    data = await tmdb("/search/multi",query=term,language="fa-IR",include_adult="false")
    items = []
    for row in data["results"]:
        kind = row.get("media_type")
        if kind not in ("tv","movie") or row.get("adult"):
            continue
        key = int(row["id"])
        path = row.get("poster_path") or ""
        image = "https://image.tmdb.org/t/p/w500"+path if re.fullmatch(r"/[\w.-]+",path) else ""
        items.append(entry("TMDB",kind,key,row.get("name") or row.get("title"),
                           row.get("original_name") or row.get("original_title"),
                           row.get("first_air_date") or row.get("release_date"),row.get("overview"),
                           row.get("vote_average"),image,f"https://www.themoviedb.org/{kind}/{key}"))
    return items


async def series_search(term):
    items = []
    for result in await read_json(MAZE+"/search/shows",{"q":term}):
        row = result["show"]
        key = int(row["id"])
        service = row.get("webChannel") or row.get("network") or {}
        items.append(entry("TVmaze","tv",key,row["name"],None,row.get("premiered"),row.get("summary"),
                           (row.get("rating") or {}).get("average"),
                           safe_url((row.get("image") or {}).get("medium"),{"static.tvmaze.com"}),
                           f"https://www.tvmaze.com/shows/{key}",service.get("name")))
    return items


async def movie_search(term):
    data = await read_json("https://itunes.apple.com/search",
                           {"term":term,"media":"movie","entity":"movie","limit":"10","explicit":"No"})
    items = []
    for row in data["results"]:
        image = safe_url(row.get("artworkUrl100"),{f"is{i}.mzstatic.com" for i in range(1,10)})
        link = safe_url(row.get("trackViewUrl"),{"itunes.apple.com","tv.apple.com"})
        items.append(entry("Apple","movie",row["trackId"],row["trackName"],None,row.get("releaseDate"),
                           row.get("longDescription") or row.get("shortDescription"),None,image,link))
    return items


async def translated_title(term):
    data = await read_json("https://fa.wikipedia.org/w/api.php",
        {"action":"query","generator":"search","gsrsearch":term,"gsrlimit":"4",
         "prop":"langlinks","lllang":"en","format":"json","formatversion":"2"},
        {"User-Agent":"HermesMedia/1.0 (https://github.com/ramin346/telegram-vps-bot)"})
    pages = sorted(data.get("query",{}).get("pages",[]),key=lambda page:page.get("index",99))
    for page in pages:
        for link in page.get("langlinks",[]):
            title = short(link.get("title"))
            if title:
                return re.sub(r" \([^()]*\)$","",title)
    return term


async def catalog(term):
    failed = []
    if os.getenv("HERMES_TMDB_TOKEN","").strip():
        try:
            rows = await tmdb_search(term)
            if rows:
                return rows,""
        except Exception:
            failed.append("TMDB")
    lookup = term
    if re.search("[\u0600-\u06ff]",term):
        try:
            lookup = await translated_title(term)
        except Exception:
            failed.append("Wikipedia")
    groups = await asyncio.gather(series_search(lookup),movie_search(lookup),return_exceptions=True)
    rows = []
    for source,group in zip(("TVmaze","Apple"),groups):
        if isinstance(group,BaseException):
            failed.append(source)
        else:
            rows.extend(group)
    def rank(row):
        title = row["title"].casefold().removeprefix("the ")
        return (title!=lookup.casefold().removeprefix("the "),lookup.casefold() not in title)
    rows.sort(key=rank)
    note = f"عنوان پیشنهادی · {lookup}" if lookup!=term else ""
    if failed:
        note += "\nمنبع در دسترس نبود · "+"، ".join(failed)
    return rows,note.strip()


async def details(item):
    if item["source"]=="TVmaze":
        rows = await read_json(f'{MAZE}/shows/{item["id"]}/seasons',{})
        return [(int(r["number"]),int(r["id"])) for r in rows if r.get("number") is not None]
    if item["source"]=="TMDB":
        path = f'/{item["kind"]}/{item["id"]}'
        data = await tmdb(path,language="fa-IR",append_to_response="watch/providers")
        if not item["summary"]:
            item["summary"] = short(data.get("overview"),430)
        if not item["summary"]:
            try:
                item["summary"] = short((await tmdb(path,language="en-US")).get("overview"),430)
            except Exception:
                pass
        availability = data.get("watch/providers",{}).get("results",{}).get(region(),{})
        names = []
        for field,label in (("flatrate","اشتراک"),("free","رایگان"),("ads","با تبلیغ"),("rent","اجاره"),("buy","خرید")):
            providers = [short(p["provider_name"],30) for p in availability.get(field,[])[:4]]
            if providers:
                names.append(label+" · "+"، ".join(providers))
        item["availability"] = "\n".join(names)
        item["watch"] = safe_url(availability.get("link"),{"www.themoviedb.org","themoviedb.org"})
        return [(int(s["season_number"]),int(s["season_number"])) for s in data.get("seasons",[])]
    return []


async def episodes(item,season):
    number,key = season
    if item["source"]=="TVmaze":
        rows = await read_json(f"{MAZE}/seasons/{key}/episodes",{})
        field = "number"
    else:
        rows = (await tmdb(f'/tv/{item["id"]}/season/{number}',language="fa-IR"))["episodes"]
        field = "episode_number"
    return [(int(r[field]),short(r.get("name"),46)) for r in rows if r.get(field) is not None]


async def subtitles(term,season,episode):
    headers = {"Api-Key":os.environ["HERMES_OPENSUBTITLES_KEY"].strip(),"User-Agent":"Hermes v1.0"}
    params = {"query":term,"languages":"fa"}
    if season is not None:
        params["season_number"] = str(season)
    if episode is not None:
        params["episode_number"] = str(episode)
    data = await read_json("https://api.opensubtitles.com/api/v1/subtitles",params,headers)
    links = []
    for row in data["data"]:
        attrs = row["attributes"]
        link = safe_url(attrs.get("url"),{"www.opensubtitles.com","opensubtitles.com"})
        if link and attrs.get("language")=="fa":
            links.append([Button(short(attrs.get("release"),48) or "زیرنویس فارسی",url=link)])
    return links[:6]


class Cinema:
    def __init__(self):
        self.task = self.timer = None
        self.reset()

    def reset(self):
        if self.timer:
            self.timer.cancel()
        if self.task and not self.task.done() and self.task is not asyncio.current_task():
            self.task.cancel()
        self.timer = self.task = None
        self.token = None
        self.expires = 0
        self.items, self.seasons, self.episodes, self.hits = [],[],[],[]
        self.selected = set()
        self.valid = set()
        self.term = self.note = self.file_note = ""
        self.item = self.season = self.episode = None

    def button(self,text,action,n=0):
        self.valid.add((action,n))
        return Button(text,callback_data=f"film:{self.token}:{action}:{n}")

    def renew(self):
        if self.timer:
            self.timer.cancel()
        self.valid.clear()
        self.token = secrets.token_hex(10)
        self.expires = time.monotonic()+TTL
        self.timer = asyncio.get_running_loop().call_later(TTL,self.reset)

    async def prompt(self,msg,state):
        self.reset()
        state["cinema_input"] = True
        await msg.reply_text("🎬 نام فارسی یا انگلیسی فیلم یا سریال را بفرست. مثلاً The Ranch\n"
                             "عنوان برای جست‌وجو به سرویس‌های فهرست فیلم فرستاده می‌شود.",
                             reply_markup=Keyboard([[QUEUE]]),protect_content=True)

    def launch(self,app,msg,operation):
        self.renew()
        token = self.token
        async def run():
            try:
                await operation()
            except asyncio.CancelledError:
                raise
            except Exception:
                if token == self.token:
                    try:
                        await msg.reply_text("پاسخ منبع دریافت نشد. کمی بعد دوباره جست‌وجو کن.",reply_markup=Keyboard([FOOT]))
                    except TelegramError:
                        pass
        self.task = app.create_task(run())

    async def begin(self,msg,state,app,term):
        term = clean(term,121)
        if not 1 <= len(term) <= 120 or not re.search(r"\w",term) or re.search(r"https?://|magnet:",term,re.I):
            return await msg.reply_text("فقط نام اثر را در حداکثر ۱۲۰ حرف بفرست.",reply_markup=Keyboard([FOOT]))
        state.pop("cinema_input",None)
        self.reset()
        self.term = term
        await msg.reply_text("🔎 در حال جست‌وجوی فیلم و سریال…",protect_content=True)
        async def find():
            self.items,self.note = await catalog(term)
            if not self.items:
                return await msg.reply_text("عنوانی پیدا نشد. نام اصلی اثر را امتحان کن.\n"+self.note,
                                            reply_markup=Keyboard([FOOT]))
            await self.listing(msg,"titles",0)
        self.launch(app,msg,find)

    async def listing(self,msg,which,page):
        rows = []
        if which=="titles":
            title = f"🎬 {self.term}\n{self.note}"
            options = [(f'{"📺" if x["kind"]=="tv" else "🎬"} {x["title"][:42]} · {x["year"]} · {x["source"]}',"detail")
                       for x in self.items]
        elif which=="seasons":
            title = self.item["title"]+" · انتخاب فصل"
            options = [(f"فصل {n}" if n else "قسمت‌های ویژه","season") for n,_ in self.seasons]
        else:
            title = self.code(False)+" · انتخاب قسمت"
            options = [(f"{n} · {name}","episode") for n,name in self.episodes]
            rows.append([self.button("🧲 جست‌وجوی کل فصل","findseason")])
        for i,(label,op) in enumerate(options[page*PAGE:(page+1)*PAGE],page*PAGE):
            rows.append([self.button(label,op,i)])
        nav = [self.button(name,which,p) for name,p in (("قبلی",page-1),("بعدی",page+1)) if 0<=p*PAGE<len(options)]
        if nav:
            rows.append(nav)
        if which!="titles":
            rows.append([self.button("برگشت", "card" if which=="seasons" else "seasons")])
        rows.append(FOOT)
        await msg.reply_text(title,reply_markup=Keyboard(rows),protect_content=True)

    def code(self,include_episode=True):
        title = self.item["original"]
        if self.season is not None:
            title += f" S{self.season[0]:02}"
            if include_episode and self.episode is not None:
                title += f"E{self.episode[0]:02}"
        elif self.item["kind"]=="movie" and self.item["year"].isdigit():
            title += " "+self.item["year"]
        return title

    async def card(self,msg):
        item = self.item
        self.season = self.episode = None
        title = item["title"]
        if title!=item["original"]:
            title += " · "+item["original"]
        text = f'{title} ({item["year"]}) · {item["source"]}'
        if item["score"]:
            text += " · ⭐ "+item["score"]+"/10"
        if item["channel"]:
            text += "\nشبکهٔ اصلی · "+item["channel"]
        if self.seasons:
            text += f"\n{sum(n>0 for n,_ in self.seasons)} فصل"
        text += "\n\n"+(item["summary"] or "خلاصه در دسترس نیست.")
        if item["source"]=="TMDB":
            text += f'\n\nپخش در {region()} · JustWatch\n'+(item.get("availability") or "اطلاعاتی ثبت نشده.")
        if item.get("detail_error"):
            text += "\nجزئیات کامل دریافت نشد."
        rows = []
        if self.seasons:
            rows.append([self.button("📺 فصل‌ها و قسمت‌ها","seasons")])
        rows += self.media_buttons()
        streaming = item.get("watch") or f'https://www.justwatch.com/{region().lower()}/search?q='+quote(item["original"],safe="")
        rows.append([Button("📡 پخش در "+region(),url=streaming)])
        if item["link"]:
            rows.append([Button("اطلاعات بیشتر · "+item["source"],url=item["link"])])
        rows.extend([[self.button("فهرست عنوان‌ها","titles")],FOOT])
        keyboard = Keyboard(rows)
        if item["poster"] and len(text.encode("utf-16-le")) <= 2000:
            try:
                await msg.reply_photo(photo=item["poster"],caption=text,reply_markup=keyboard,protect_content=True)
                return
            except TelegramError:
                pass
        await msg.reply_text(text,reply_markup=keyboard,protect_content=True,disable_web_page_preview=True)

    def media_buttons(self):
        return [[self.button("🧲 جست‌وجوی فایل","find"),self.button("زیرنویس فارسی","subs")]]

    async def show_subs(self,msg):
        rows = []
        if os.getenv("HERMES_OPENSUBTITLES_KEY","").strip():
            try:
                rows = await subtitles(self.item["original"],self.season[0] if self.season else None,
                                       self.episode[0] if self.episode else None)
            except Exception:
                pass
        url = "https://www.opensubtitles.org/en/search2/sublanguageid-per/moviename-"+quote(self.code(),safe="")
        rows.append([Button("جست‌وجوی فارسی در OpenSubtitles",url=url)])
        rows.append([self.button("برگشت","current")])
        await msg.reply_text("زیرنویس فارسی · "+self.code(),reply_markup=Keyboard(rows),protect_content=True)

    async def find_files(self,msg):
        self.hits,failed = await torrent_search.search(self.code())
        self.file_note = ("منبع در دسترس نبود · "+"، ".join(failed)) if failed else ""
        self.selected.clear()
        if not self.hits:
            actions = [[self.button("🧲 جست‌وجوی کل فصل","findseason")]] if self.episode else []
            return await msg.reply_text(f"برای {self.code()} فایلی پیدا نشد.\n{self.file_note}\n"
                                        "موجود بودن عنوان در فهرست به معنی وجود تورنت نیست.",
                                        reply_markup=Keyboard(actions+[[self.button("برگشت","current")],FOOT]),protect_content=True)
        await self.files(msg,0)

    async def files(self,msg,page,query=None):
        rows = []
        for i,hit in enumerate(self.hits[page*PAGE:(page+1)*PAGE],page*PAGE):
            label = ("✅ " if i in self.selected else "▫️ ")+hit.title[:34]
            if hit.length:
                label += " · "+size(hit.length)
            if hit.seeds is not None:
                label += f" · {hit.seeds} سید"
            rows.append([self.button(label,"toggle",i)])
        nav = [self.button(name,"files",p) for name,p in (("قبلی",page-1),("بعدی",page+1)) if 0<=p*PAGE<len(self.hits)]
        if nav:
            rows.append(nav)
        if self.selected:
            rows.append([self.button(f"افزودن {len(self.selected)} مورد به دانلود منیجر","enqueue")])
        rows.extend([[self.button("برگشت","current")],FOOT])
        text = f"🧲 {self.code()}\nیک یا چند نتیجه را انتخاب کن. قبل از دانلود، مقصد و فایل‌ها را جداگانه تأیید می‌کنی.\n"+self.file_note
        if query:
            return await query.edit_message_text(text,reply_markup=Keyboard(rows))
        await msg.reply_text(text,reply_markup=Keyboard(rows),protect_content=True)

    async def enqueue(self,msg,manager):
        if not self.selected:
            return
        if len(manager.jobs)+len(self.selected)>50:
            return await msg.reply_text("صف جا ندارد. تعداد کمتری انتخاب کن.")
        added = []
        try:
            for index in sorted(self.selected):
                hit = self.hits[index]
                job = manager.torrents.add(hit.link)
                added.append(job)
                job.name,job.note = "🧲 "+hit.title[:60],hit.title+" · "+hit.source
                manager.save(job)
        except Exception:
            for job in added:
                manager.remove(job)
            return await msg.reply_text("ثبت گروه کامل نشد. فهرست را دوباره بررسی کن.",reply_markup=Keyboard([FOOT]))
        self.reset()
        if len(added)==1:
            return await manager.report(added[0])
        await msg.reply_text(f"{len(added)} مورد آماده تنظیم مقصد و انتخاب فایل‌اند.")
        await manager.menu(msg)

    async def current(self,msg):
        if self.episode is None:
            if self.season is not None:
                return await self.listing(msg,"episodes",0)
            return await self.card(msg)
        rows = self.media_buttons()+[[self.button("قسمت‌های این فصل","episodes")],FOOT]
        await msg.reply_text(f"{self.code()} · {self.episode[1]}",reply_markup=Keyboard(rows),protect_content=True)

    async def select(self,query,manager,app):
        _,token,op,arg = query.data.split(":")
        n,msg = int(arg),query.message
        if token!=self.token or time.monotonic()>=self.expires or (op,n) not in self.valid:
            return await msg.reply_text("این صفحه قدیمی است. جست‌وجو را دوباره باز کن.",reply_markup=Keyboard([FOOT]))
        if op=="enqueue":
            return await self.enqueue(msg,manager)
        if op=="toggle" and n<len(self.hits):
            self.renew()
            self.selected.symmetric_difference_update({n})
            return await self.files(msg,n//PAGE,query)
        if op=="files":
            self.renew()
            return await self.files(msg,n,query)
        if op in ("detail","season","find","findseason","subs"):
            if op=="detail":
                self.item = self.items[n]
                self.season = self.episode = None
            if op=="season":
                self.season,self.episode = self.seasons[n],None
            if op=="findseason":
                self.episode = None
            async def fetch():
                if op=="detail":
                    self.seasons = []
                    try:
                        self.seasons = await details(self.item)
                        self.item.pop("detail_error",None)
                    except Exception:
                        self.item["detail_error"] = True
                    await self.card(msg)
                elif op=="season":
                    self.episodes = await episodes(self.item,self.season)
                    await self.listing(msg,"episodes",0)
                elif op=="subs":
                    await self.show_subs(msg)
                else:
                    await self.find_files(msg)
            await msg.reply_text("🔎 در حال دریافت اطلاعات…",protect_content=True)
            return self.launch(app,msg,fetch)
        self.renew()
        if op in ("titles","seasons","episodes"):
            if op=="episodes":
                self.episode = None
            return await self.listing(msg,op,n)
        if op=="episode":
            self.episode = self.episodes[n]
        if op in ("current","episode","card"):
            return await self.card(msg) if op=="card" else await self.current(msg)
