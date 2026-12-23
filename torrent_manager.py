"""Owner-only torrent controls shared by local and SSH-backed workers."""
import asyncio
import base64
import json
import os
import re
import shlex
import shutil
import sys
import time
import secrets
from yarl import URL
from pathlib import Path
from urllib.parse import parse_qs
from contextlib import suppress

import torrent_worker as worker
from telegram import InlineKeyboardMarkup as Keyboard

# Imported lazily by Downloader after its shared helpers have loaded.
from hermes_downloader import button, checked, DAY, Job, LIMIT, Rejected, RESERVE, size, TYPES

HOME = ".local/share/hermes-torrent"
PYTHON = HOME + "/venv/bin/python"
INSTALL = (f"umask 077; python3 -m venv {HOME}/venv && "
           f"{PYTHON} -m pip install --disable-pip-version-check --only-binary=:all: {shlex.quote(worker.ENGINE)}")
SPEEDS = (0, 1, 2, 5, 10, 20)
CAPS = (20, 1, 2, 5, 10)
PATTERN = (r"dl:(?:btmeta|btzip|btspeed|btcap|btall|btstart|btfetch|btsplit|btback|"
           r"btpage|btfile|btservers|btserver|btinstall|btcopy|btput):[a-f0-9]{20}(?::[0-9]{1,18})?")


def options():
    return dict(files=[], selected=[], page=0, speed=0, cap=20, zip=False, server=0,
                label="میزبان ربات", received=0, finished=False)


def magnet(raw):
    if len(raw) > 8192 or not raw.lower().startswith("magnet:?"):
        raise Rejected("لینک Magnet معتبر نیست.")
    query = parse_qs(raw[8:])
    if not any(re.fullmatch(r"urn:(btih:([a-f0-9]{40}|[a-z2-7]{32})|btmh:1220[a-f0-9]{64})", xt, re.I)
               for xt in query.get("xt", [])):
        raise Rejected("شناسه تورنت در Magnet معتبر نیست.")
    return "magnet:" + raw[7:]


async def metadata(url, session):
    url = checked(url)
    for _ in range(6):
        async with session.get(url, allow_redirects=False, timeout=45) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                dest = checked(str(url.join(URL(resp.headers.get("Location", ""), encoded=True))))
                if url.scheme == "https" and dest.scheme != "https":
                    raise Rejected("تغییر مسیر ناامن است.")
                url = dest
                continue
            if resp.status != 200:
                raise Rejected("دریافت فایل تورنت ناموفق بود.")
            data = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > worker.MAX_META:
                    raise Rejected("فایل تورنت حداکثر ۴ میبی‌بایت است.")
            return encode(data)
    raise Rejected("تعداد تغییر مسیرها زیاد است.")


def encode(raw):
    if not 0 < len(raw) <= worker.MAX_META or not raw.startswith(b"d"):
        raise Rejected("فایل تورنت معتبر نیست یا از ۴ میبی‌بایت بیشتر است.")
    return "meta:" + base64.b64encode(raw).decode()


def remote_dir(key):
    if not re.fullmatch("[0-9a-f]{20}", key):
        raise ValueError
    return HOME + "/" + key


class Torrents:
    def __init__(self, manager, servers=None, login=None):
        self.m, self.servers, self.login = manager, servers, login
        self.cleaning = None
        manager.db.execute("CREATE TABLE IF NOT EXISTS torrent_cleanup(job TEXT PRIMARY KEY, server INTEGER, retry INTEGER)")

    def add(self, raw):
        if len(self.m.jobs) >= 50:
            raise Rejected("صف پر است. چند مورد را حذف کن.")
        if isinstance(raw, (bytes, bytearray)):
            source = encode(raw)
        elif raw.lower().startswith("magnet:"):
            source = magnet(raw)
        else:
            checked(raw)
            source = raw
        j = Job(secrets.token_hex(10), self.m.cipher.encrypt(source.encode()).decode(),
                time.time()+DAY, name="🧲 تورنت", state="btsetup", bt=options())
        self.m.save(j)
        return j

    def cleanup(self, j):
        shutil.rmtree(self.m.path(j).with_suffix(".bt"), ignore_errors=True)
        if j.bt["server"]:
            with self.m.db:
                self.m.db.execute("INSERT OR IGNORE INTO torrent_cleanup VALUES(?,?,0)", (j.key, j.bt["server"]))

    async def connect(self, sid):
        if not self.login:
            raise Rejected("اتصال SSH در دسترس نیست.")
        try:
            # Resolve the owner's record on the event loop before the blocking login.
            login = self.login(sid)
            return await asyncio.to_thread(login)
        except Exception:
            raise Rejected("اتصال امن SSH ناموفق بود. ابتدا هویت میزبان را از سرورهای من تأیید کن.") from None

    async def clean_remote(self):
        row = self.m.db.execute("SELECT job,server FROM torrent_cleanup WHERE retry<=? LIMIT 1",
                                (time.time(),)).fetchone()
        if not row:
            return
        key, sid = row
        with self.m.db:
            self.m.db.execute("UPDATE torrent_cleanup SET retry=? WHERE job=?", (time.time()+3600,key))
        try:
            client = await self.connect(sid)
            try:
                code = await asyncio.to_thread(command, client, "rm -rf -- "+remote_dir(key))
                if not code:
                    with self.m.db:
                        self.m.db.execute("DELETE FROM torrent_cleanup WHERE job=?", (key,))
            finally:
                client.close()
        except Exception:
            pass

    def view(self, j):
        b = j.bt
        def btn(label, action):
            op, _, arg = action.partition(":")
            return button(label, f"bt{op}:{j.key}" + (":"+arg if arg else ""))
        rows = []
        text = f"🧲 تورنت · {b['label']}\n"
        if j.state == "btsetup":
            speed = f"{b['speed']} MiB/s" if b["speed"] else "آزاد"
            text += ("با دریافت فهرست، IP سرور ممکن است برای همتایان قابل مشاهده باشد. "
                     "فقط محتوای مجاز را دانلود کن. هنگام دانلود آپلود محدود انجام می‌شود.\n"
                     "تا انتخاب فایل، دانلود محتوا شروع نمی‌شود.")
            rows += [[btn("📍 انتخاب سرور", "servers:0")],
                     [btn("سرعت · "+speed, "speed"), btn(f"سقف · {b['cap']} GiB", "cap")],
                     [btn("🔎 دریافت فهرست فایل‌ها", "meta")]]
        elif j.state == "btfiles":
            files, selected, page = b["files"], b["selected"], b["page"]
            text += (f"{len(files)} فایل مجاز · انتخاب {len(selected)} · {size(j.total)}\n"
                     "فایل‌ها را انتخاب کن. چند فایل با هم به صورت ZIP تحویل داده می‌شوند.")
            for i, name, length in files[page*7:page*7+7]:
                rows.append([btn(("✅ " if i in selected else "▫️ ")+name+" · "+size(length), f"file:{i}")])
            nav = []
            if page:
                nav.append(btn("قبلی", f"page:{page-1}"))
            if (page+1)*7 < len(files):
                nav.append(btn("بعدی", f"page:{page+1}"))
            if nav:
                rows.append(nav)
            rows.append([btn("لغو انتخاب همه" if len(selected)==len(files) else "همه", "all"),
                         btn("ZIP ✅" if b["zip"] or len(selected)>1 else "ZIP ⬜", "zip")])
            rows.append([btn("⬇️ شروع دانلود", "start"), btn("تنظیمات", "back")])
        if j.note:
            text += "\n"+j.note
        rows.append([button("❌ لغو","cancel:"+j.key), button("📋 صف","menu")])
        return text, Keyboard(rows)

    async def action(self, query, j, action, args):
        b, msg = j.bt, query.message
        n = int(args[1]) if len(args)>1 else 0
        async def show(text, keyboard):
            try:
                await query.edit_message_text(text, reply_markup=keyboard)
            except Exception:
                await msg.reply_text(text, reply_markup=keyboard, protect_content=True)
        if j.key in self.m.tasks:
            return await msg.reply_text("عملیات در حال اجراست.")
        if action in ("btservers","btcopy"):
            copying = action == "btcopy"
            if j.state != ("done" if copying else "btsetup"):
                return
            entries = list(self.servers() if self.servers else [])
            if not copying:
                entries.insert(0,(0,"میزبان ربات"))
            if not entries:
                return await msg.reply_text("سرور ذخیره‌شده‌ای نداری.")
            n = min(n,(len(entries)-1)//7)
            op = "btput" if copying else "btserver"
            rows = [[button(label,f"{op}:{j.key}:{sid}")] for sid,label in entries[7*n:7*n+7]]
            nav = [button(label,f"{action}:{j.key}:{page}") for label,page in (("قبلی",n-1),("بعدی",n+1))
                   if 0 <= page <= (len(entries)-1)//7]
            if nav:
                rows.append(nav)
            rows.append([button("برگشت","info:"+j.key)])
            return await show("مقصد کپی دائمی فایل در پوشه Hermes روی VPS" if copying else "محل دانلود تورنت", Keyboard(rows))
        if action == "btput" and j.state == "done" and n and self.servers:
            return await self.transfer(j, n)
        if action == "btfetch" and j.state == "btremote":
            j.state = "queue"
        elif action == "btsplit" and j.state == "done":
            if len(self.m.tasks)>=2:
                return await msg.reply_text("صف ارسال مشغول است.")
            j.state = "sending"
            self.m.save(j)
            self.m.tasks[j.key] = asyncio.create_task(self.split(j))
            return
        elif j.state == "btsetup":
            if action == "btserver":
                if n and not self.servers:
                    return
                if n:
                    if n not in dict(self.servers()):
                        return
                    return await show("با تأیید، محیط پایتون و libtorrent در حساب SSH انتخابی نصب می‌شوند. "
                                      "این کار به Python 3 و venv نیاز دارد. برای دانلود از حساب غیرریشه استفاده کن.",
                                      Keyboard([[button("تأیید نصب و انتخاب",f"btinstall:{j.key}:{n}")],
                                                [button("لغو", "info:"+j.key)]]))
                b.update(server=0, label="میزبان ربات")
            elif action == "btinstall" and n and self.servers:
                if len(self.m.tasks)>=2:
                    return await msg.reply_text("هر دو جایگاه مشغول‌اند. کمی بعد تلاش کن.")
                label = dict(self.servers()).get(n)
                if not label:
                    return
                b.update(server=n, label=label)
                j.state = "btinstall"
                self.m.save(j)
                self.m.tasks[j.key] = asyncio.create_task(self.install(j))
                return
            elif action in ("btspeed", "btcap"):
                k = action[2:]
                values = SPEEDS if k == "speed" else CAPS
                b[k] = values[(values.index(b[k])+1)%len(values)]
            elif action == "btmeta":
                j.state = "queue"
            else:
                return
        elif j.state == "btfiles":
            indices = [row[0] for row in b["files"]]
            if action == "btfile" and n in indices:
                b["selected"] = sorted(set(b["selected"]) ^ {n})
            elif action == "btall":
                b["selected"] = [] if len(b["selected"])==len(indices) else indices
            elif action == "btpage":
                b["page"] = min(n,(len(indices)-1)//7)
            elif action == "btzip":
                b["zip"] = not b["zip"]
            elif action == "btback":
                b.update(selected=[], page=0, files=[])
                j.state = "btsetup"
            elif action == "btstart":
                if not j.total or j.total > b["cap"]*1024**3:
                    return await msg.reply_text("حداقل یک فایل در محدوده سقف حجم انتخاب کن.")
                j.state = "queue"
            else:
                return
            j.total = sum(length for i,_,length in b["files"] if i in b["selected"])
        else:
            return
        j.note, j.message = "", msg.message_id
        self.m.save(j)
        await show(*self.m.view(j))

    async def install(self, j):
        try:
            client = await self.connect(j.bt["server"])
            try:
                if await asyncio.to_thread(command, client, INSTALL):
                    raise Rejected("نصب نشد. Python 3، venv و دسترسی به PyPI را بررسی کن.")
                j.note = "موتور روی سرور آماده است."
            finally:
                client.close()
        except Exception:
            j.note = "نصب نشد. SSH، کلید میزبان، Python 3 و venv را بررسی کن."
            j.bt.update(server=0, label="میزبان ربات")
        finally:
            j.state = "btsetup"
            self.m.tasks.pop(j.key,None)
            self.m.save(j)
        await self.m.report(j)

    async def download(self, j, session):
        b = j.bt
        if b["finished"]:
            if b["server"]:
                return await self.fetch(j)
            if self.m.path(j).exists():
                return
        source = self.m.cipher.decrypt(j.source.encode()).decode()
        if source.lower().startswith(("http:", "https:")):
            source = await metadata(source, session)
            j.source = self.m.cipher.encrypt(source.encode()).decode()
            self.m.save(j)
        allowed = list(TYPES) + ["jpeg","iso"]
        if os.getenv("HERMES_CLAM") == "1":
            allowed += ["zip","7z","rar","gz"]
        cfg = dict(source=source.removeprefix("meta:"), allowed=allowed, speed=b["speed"], selected=b["selected"],
                   expected=[r for r in b["files"] if r[0] in b["selected"]], zip=b["zip"])
        data = (json.dumps(cfg)+"\n").encode()
        root = self.m.path(j).with_suffix(".bt")
        client = proc = None
        try:
            if b["server"]:
                client = await self.connect(b["server"])
                folder = remote_dir(j.key)
                code = shlex.quote(Path(worker.__file__).read_text())
                cmd = f'umask 077; py="$HOME/{PYTHON}"; mkdir -p {folder} && cd {folder} && exec "$py" -I -c {code}'
                stdin, stdout, _ = await asyncio.to_thread(client.exec_command, cmd, timeout=900)
                await asyncio.to_thread(stdin.write, data)
                async def readline():
                    return await asyncio.to_thread(stdout.readline, 512*1024)
            else:
                root.mkdir(mode=0o700, exist_ok=True)
                proc = await asyncio.create_subprocess_exec(sys.executable, str(Path(worker.__file__).resolve()),
                    cwd=root, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, limit=512*1024)
                proc.stdin.write(data)
                await proc.stdin.drain()
                readline = proc.stdout.readline
            last = 0
            while True:
                line = await asyncio.wait_for(readline(), 1200)
                if not line:
                    raise Rejected("ارتباط با موتور تورنت قطع شد. نصب و اتصال را بررسی کن.")
                event = json.loads(line)
                if "error" in event:
                    raise Rejected(str(event["error"])[:180])
                if "files" in event:
                    if b["selected"]:
                        raise Rejected("پاسخ نامعتبر از موتور تورنت.")
                    rows = event["files"]
                    if (not isinstance(rows,list) or not 1 <= len(rows) <= 512 or
                            any(type(idx) is not int or not 0 <= idx < 512 or
                                type(length) is not int or not 0 < length <= LIMIT or
                                not re.fullmatch(r"[\w -]{1,55}\.[a-z0-9]{1,5}", name) or
                                name.rsplit(".",1)[-1] not in allowed for idx,name,length in rows) or
                            len({r[0] for r in rows}) != len(rows) or sum(r[2] for r in rows)>LIMIT):
                        raise Rejected("فهرست تورنت معتبر نیست.")
                    b.update(files=event["files"], selected=[], page=0)
                    j.state, j.note = "btfiles", ""
                    self.m.save(j)
                    return
                if "complete" in event:
                    wanted = cfg["expected"]
                    if not wanted:
                        raise Rejected("هنوز فایلی انتخاب نشده است.")
                    packed = len(wanted)>1 or cfg["zip"]
                    expected_name = "Hermes-torrent.zip" if packed else wanted[0][1]
                    if event["complete"] != expected_name or (not packed and int(event["size"]) != wanted[0][2]):
                        raise Rejected("خروجی با انتخاب شما مطابقت ندارد.")
                    j.name, j.total = event["complete"], int(event["size"])
                    if not 0 < j.total <= LIMIT or not re.fullmatch(r"[\w .-]{1,100}",j.name):
                        raise Rejected("نام یا حجم خروجی معتبر نیست.")
                    b.update(received=j.total, finished=True)
                    j.note = ""
                    if b["server"]:
                        j.state, j.expires = "btremote", time.time()+DAY
                    else:
                        (root/"output").replace(self.m.path(j))
                        shutil.rmtree(root, ignore_errors=True)
                    self.m.save(j)
                    return
                if "packing" in event:
                    j.note = "در حال ساخت ZIP"
                else:
                    b["received"] = int(event["done"])
                    self.m.rates[j.key] = int(event["rate"])
                    j.note = f'سید {event["seeds"]} · همتا {event["peers"]} · آپلود {size(event["up"])}/ثانیه'
                if time.monotonic()-last >= 4:
                    last = time.monotonic()
                    await self.m.report(j)
        finally:
            if client:
                client.close()
            if proc:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.kill()
                await proc.wait()

    async def fetch(self, j):
        if shutil.disk_usage(self.m.root).free < RESERVE+j.total:
            raise Rejected("فضای میزبان ربات کافی نیست.")
        client = await self.connect(j.bt["server"])
        try:
            j.note = "انتقال به میزبان هرمس"
            await self.m.report(j)
            await asyncio.to_thread(copy_file, client, self.m.path(j), remote_dir(j.key)+"/output", j.total, True)
            with self.m.path(j).open("rb") as stream:
                ext = j.name.rsplit(".",1)[1]
                if ext == "iso":
                    stream.seek(32769)
                    if stream.read(5) != b"CD001":
                        raise Rejected("تصویر ISO معتبر نیست.")
                else:
                    worker.inspect_header(stream.read(8192), "jpg" if ext == "jpeg" else ext)
            self.cleanup(j)
            j.bt["server"] = 0
        finally:
            client.close()

    async def transfer(self, j, sid):
        if sid not in dict(self.servers()) or len(self.m.tasks)>=2:
            return
        async def send():
            try:
                client = await self.connect(sid)
                try:
                    dest = f"Hermes/{j.key}-{j.name}"
                    await asyncio.to_thread(copy_file, client, self.m.path(j), dest, j.total, False)
                    j.note = "کپی دائمی ذخیره شد · ~/"+dest
                finally:
                    client.close()
            except Exception:
                j.note = "کپی به VPS ناموفق بود. SSH و فضای خالی را بررسی کن."
            finally:
                self.m.tasks.pop(j.key,None)
                j.state = "done"
                self.m.save(j)
            await self.m.report(j, final=True)
        j.state = "sending"
        self.m.save(j)
        self.m.tasks[j.key] = asyncio.create_task(send())

    async def split(self, j):
        part = self.m.path(j).with_suffix(".part")
        cap = (1900 if self.m.local else 48)*1000000
        try:
            with self.m.path(j).open("rb") as source:
                for i in range((j.total+cap-1)//cap):
                    if shutil.disk_usage(self.m.root).free < cap+RESERVE:
                        raise Rejected("فضا برای بخش موقت کافی نیست.")
                    with part.open("wb") as out:
                        for _ in range(cap//1000000):
                            chunk = await asyncio.to_thread(source.read,1000000)
                            if not chunk:
                                break
                            out.write(chunk)
                    await self.m.upload(j, part, f"{j.name}.{i+1:03}")
                    await asyncio.sleep(1)
            j.note = "قطعه‌ها ارسال شدند. آن‌ها را به ترتیب شماره به هم متصل کن."
        except Exception:
            j.note = "ارسال قطعه‌ها کامل نشد. فایل اصلی محفوظ است."
        finally:
            part.unlink(missing_ok=True)
            self.m.tasks.pop(j.key,None)
            j.state = "done"
            self.m.save(j)
        await self.m.report(j, final=True)


def command(client, cmd):
    _, stdout, _ = client.exec_command("("+cmd+") 2>&1",timeout=180)
    while stdout.read(65536):
        pass
    return stdout.channel.recv_exit_status()


def copy_file(client, local, remote, length, fetch):
    with client.open_sftp() as ftp:
        ftp.get_channel().settimeout(60)
        if fetch:
            if ftp.stat(remote).st_size != length:
                raise ValueError
            with ftp.open(remote, "rb") as stream, local.open("wb") as out:
                for _ in range((length+1048575)//1048576):
                    chunk = stream.read(min(1048576,length-out.tell()))
                    out.write(chunk)
                if out.tell() != length:
                    raise ValueError
        else:
            with suppress(OSError):
                ftp.mkdir("Hermes",mode=0o700)
            ftp.put(str(local),remote+".partial")
            ftp.rename(remote+".partial",remote)
