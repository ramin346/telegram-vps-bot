"""Private, unprivileged Local Bot API lifecycle and owner controls."""
import asyncio
import atexit
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

ROOT = Path.home() / ".local/share/telegram-vps-bot/downloads"
PORT = 18081
REVISION = "5df614c91dab8662cfbb24a501ec89949fdcfebb"


def settings(root):
    try:
        return json.loads((root / "uploads.json").read_text())
    except FileNotFoundError:
        return {}


def prepare(root, config):
    with tempfile.NamedTemporaryFile("w", dir=root, delete=False) as f:
        json.dump(config, f)
        f.flush()
        os.fsync(f.fileno())
        return Path(f.name)


def credentials():
    return (re.fullmatch(r"[1-9][0-9]{0,9}", os.getenv("TELEGRAM_API_ID", "")) and
            re.fullmatch(r"[a-fA-F0-9]{32}", os.getenv("TELEGRAM_API_HASH", "")))


def stop_api(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def launch(root):
    if not credentials():
        raise RuntimeError("Missing TELEGRAM_API_ID or TELEGRAM_API_HASH")
    state = root / "local-api"
    state.mkdir(mode=0o700, exist_ok=True)
    env = {k: os.environ[k] for k in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "HOME", "PATH")}
    with socket.socket() as check:
        check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        check.bind(("127.0.0.1", PORT))
    process = subprocess.Popen([str(root / "telegram-bot-api"), "--local",
        "--http-ip-address=127.0.0.1", f"--http-port={PORT}", "--dir=.",
        "--temp-dir=."], cwd=state, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(150):
            if process.poll() is not None:
                break
            # Verify ownership before sending any token to a loopback listener.
            sockets = set()
            for fd in Path(f"/proc/{process.pid}/fd").iterdir():
                try:
                    sockets.add(os.readlink(fd))
                except FileNotFoundError:
                    continue
            for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
                cols = line.split()
                if (cols[1] == f"0100007F:{PORT:04X}" and cols[3] == "0A"
                        and f"socket:[{cols[9]}]" in sockets):
                    return process
            time.sleep(.1)
        raise RuntimeError("Local API did not start")
    except BaseException:
        stop_api(process)
        raise


managed = None


def startup(root=ROOT):
    mode = os.getenv("HERMES_LOCAL_TELEGRAM")
    if mode in ("0", "1"):
        return mode == "1", 8081
    if not settings(root).get("local"):
        return False, 8081
    global managed
    managed = launch(root)
    atexit.register(stop_api, managed)
    return True, PORT


async def build(root):
    env = {"HOME": str(Path.home()), "PATH": "/usr/local/bin:/usr/bin:/bin",
           "GIT_TERMINAL_PROMPT": "0"}
    with tempfile.TemporaryDirectory(dir=root, prefix="build-api-") as work:
        for argv in (
            ["git", "init", "-q"],
            ["git", "fetch", "--depth=1", "https://github.com/tdlib/telegram-bot-api.git", REVISION],
            ["git", "checkout", "--detach", REVISION],
            ["git", "submodule", "update", "--init", "--recursive", "--depth=1"],
            ["cmake", "-S", ".", "-B", "build", "-DCMAKE_BUILD_TYPE=Release"],
            ["cmake", "--build", "build", "--target", "telegram-bot-api", "-j1"],
        ):
            proc = await asyncio.create_subprocess_exec(*argv, cwd=work, env=env,
                start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                if await proc.wait():
                    raise RuntimeError(argv[0])
            finally:
                if proc.returncode is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await proc.wait()
        (Path(work) / "build/telegram-bot-api").replace(root / "telegram-bot-api")


def btn(text, action):
    return InlineKeyboardButton(text, callback_data="dl:up:" + action)


class Uploads:
    def __init__(self, manager):
        self.m = manager
        self.config = settings(manager.root)
        self.watchdog = self.install = self.pending = self.process = None

    @property
    def split_key(self):
        return "split_local" if self.m.local else "split_cloud"

    @property
    def split(self):
        return self.config.get(self.split_key, self.m.local)

    @property
    def video(self):
        return self.config.get("video", True)

    async def watch(self, app):
        while managed.poll() is None:
            await asyncio.sleep(2)
        app.stop_running()

    async def installer(self, msg):
        try:
            await asyncio.wait_for(build(self.m.root), 4*3600)
            note = "نصب شد. برای فعال‌سازی به /uploads برو."
        except Exception:
            note = "نصب ناموفق بود. پیش‌نیازهای ساخت، دسترسی به GitHub، حافظه و فضای دیسک را بررسی کن."
        await msg.reply_text(note)

    async def finish(self):
        # Called after polling stops so no concurrent getUpdates can log back in.
        if self.pending is None:
            return
        staged = None
        try:
            if self.pending and self.process.poll() is not None:
                raise RuntimeError("API stopped")
            staged = prepare(self.m.root, dict(self.config, local=self.pending,
                             switched=time.time()+610 if self.pending else 0))
            if not await self.m.bot.log_out():
                raise RuntimeError("Logout failed")
            staged.replace(self.m.root / "uploads.json")
        except Exception:
            if staged:
                staged.unlink(missing_ok=True)
            await self.m.bot.send_message(self.m.owner, "تغییر حالت تأیید نشد. تنظیمات قبلی حفظ شد.")
        finally:
            if self.process:
                await asyncio.to_thread(stop_api, self.process)

    async def action(self, msg, action, app):
        from hermes_downloader import size
        m = self.m
        locked = os.getenv("HERMES_LOCAL_TELEGRAM") in ("0", "1")
        building = self.install and not self.install.done()
        installed = (m.root / "telegram-bot-api").is_file()
        if self.pending is not None:
            return
        if action in ("video", self.split_key):
            value = self.video if action == "video" else self.split
            config = dict(self.config, **{action: not value})
            prepare(m.root, config).replace(m.root / "uploads.json")
            self.config = config
        elif action == "clean":
            m.expire()
            for p in m.root.iterdir():
                if re.fullmatch(r"[0-9a-f]{20}\.(part|mux|audio)", p.name) and p.stem not in m.jobs:
                    p.unlink(missing_ok=True)
        elif action == "install" and not locked and not installed and not building:
            self.install = asyncio.create_task(self.installer(msg))
            return await msg.reply_text("ساخت از منبع رسمی شروع شد. ممکن است چند ساعت طول بکشد.")
        elif action in ("on", "off") and not locked and (action == "on") != m.local:
            return await msg.reply_text("ربات ری‌استارت می‌شود. بازگشت از محلی به ابری حداقل ۱۰ دقیقه زمان انتظار دارد. سرویس باید ری‌استارت خودکار داشته باشد.",
                reply_markup=InlineKeyboardMarkup([[btn("تأیید تغییر", "confirm_"+action), btn("لغو", "menu")]]))
        elif action in ("confirm_on", "confirm_off") and not locked and (action == "confirm_on") != m.local:
            if building or m.tasks:
                return await msg.reply_text("بعد از پایان کارهای فعال دوباره تلاش کن.")
            if m.local and time.time() < self.config.get("switched", 0):
                return await msg.reply_text("هنوز ۱۰ دقیقه از انتقال به محلی نگذشته.")
            if not m.local:
                if not installed or not credentials():
                    return await msg.reply_text("ابتدا نصب و تنظیم TELEGRAM_API_ID و TELEGRAM_API_HASH روی سرور لازم است.")
                try:
                    self.process = await asyncio.to_thread(launch, m.root)
                except Exception:
                    return await msg.reply_text("سرویس محلی آماده نشد. پورت ۱۸۰۸۱ و نصب را بررسی کن.")
            else:
                try:
                    import aiohttp
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as client:
                        async with client.get("https://api.telegram.org/", allow_redirects=False) as response:
                            response.raise_for_status()
                except Exception:
                    return await msg.reply_text("اتصال به API ابری برقرار نشد.")
            if m.tasks:
                if self.process:
                    await asyncio.to_thread(stop_api, self.process)
                return await msg.reply_text("کار جدیدی شروع شده. بعداً تلاش کن.")
            self.pending = not m.local
            app.stop_running()
            return
        rows = []
        if not locked:
            if not installed and not building:
                rows.append([btn("نصب خودکار API محلی", "install")])
            if installed or m.local:
                rows.append([btn("بازگشت به ابری" if m.local else "فعال‌سازی محلی", "off" if m.local else "on")])
        rows.extend([[btn("پخش MP4 · "+("روشن" if self.video else "خاموش"), "video")],
                     [btn("تقسیم خودکار · "+("روشن" if self.split else "خاموش"), self.split_key)],
                     [btn("پاک‌سازی منقضی و موقت بدون صاحب", "clean")],
                     [InlineKeyboardButton("صف دانلود", callback_data="dl:menu")]])
        used = sum(p.stat().st_size for p in m.root.iterdir() if p.is_file() and
                   re.fullmatch(r"[0-9a-f]{20}(\.(part|mux|audio))?", p.name))
        status = "تنظیم ثابت در محیط سرور" if locked else ("در حال نصب" if building else
                  "نصب شده" if installed else "نصب نشده")
        await msg.reply_text("⚙️ مدیریت آپلود پیشرفته\n" +
            ("محلی · ۲۰۰۰ مگابایت" if m.local else "ابری · ۵۰ مگابایت") +
            f"\nAPI محلی · {status}\nفایل‌های صف {size(used)} · آزاد {size(shutil.disk_usage(m.root).free)}"
            "\nقسمت‌های شماره‌دار باید به ترتیب به هم متصل شوند." +
            ("\nTELEGRAM_API_ID و TELEGRAM_API_HASH را فقط روی سرور تنظیم کن." if not locked and not credentials() else ""),
            reply_markup=InlineKeyboardMarkup(rows))
