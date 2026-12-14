import asyncio
import re
import base64
import json
import time
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo
from typing import NamedTuple
from urllib.parse import urlsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError, BadRequest, Forbidden

import channel_configs
import config_rename
import host_checks
import host_monitor


class Settings(NamedTuple):
    destination: str = ""
    hours: int = 1
    count: int = 5
    ping: int = 1
    name: str = "vmessprotocol"
    footer: str = ""
    due: int = 0
    header: str = ""
    grouped: int = 0


def next_publication(due):
    if not due:
        return ""
    if due <= time.time():
        return "⏳ نوبت انتشار در صف بررسی است."
    local = datetime.fromtimestamp(due, ZoneInfo("Asia/Tehran"))
    return f"🕒 نوبت بعدی انتشار: {local:%Y/%m/%d} ساعت {local:%H:%M} به وقت تهران"


def init(db):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS config_publish (
            user_id INTEGER PRIMARY KEY, destination TEXT, hours INTEGER, count INTEGER,
            ping INTEGER, name TEXT, footer TEXT, due INTEGER)""")
        if "header" not in {row[1] for row in db.execute("PRAGMA table_info(config_publish)")}:
            db.execute("ALTER TABLE config_publish ADD COLUMN header TEXT NOT NULL DEFAULT ''")
        if "grouped" not in {row[1] for row in db.execute("PRAGMA table_info(config_publish)")}:
            db.execute("ALTER TABLE config_publish ADD COLUMN grouped INTEGER NOT NULL DEFAULT 0")
        if "slot" not in {row[1] for row in db.execute("PRAGMA table_info(config_publish)")}:
            if not db.in_transaction:
                db.execute("BEGIN")
            db.execute("ALTER TABLE config_publish RENAME TO config_publish_old")
            db.execute("""CREATE TABLE config_publish (
                user_id INTEGER, destination TEXT, hours INTEGER, count INTEGER,
                ping INTEGER, name TEXT, footer TEXT, due INTEGER, header TEXT, grouped INTEGER,
                slot INTEGER CHECK(slot IN (1,2)), PRIMARY KEY(user_id, slot))""")
            db.execute("INSERT INTO config_publish SELECT *, 1 FROM config_publish_old")
            db.execute("DROP TABLE config_publish_old")
        db.execute("CREATE TABLE IF NOT EXISTS config_last_post(dest TEXT PRIMARY KEY, stamp INTEGER)")
        db.execute("""CREATE TABLE IF NOT EXISTS config_votes (
            channel TEXT NOT NULL, post INTEGER NOT NULL, voter INTEGER NOT NULL,
            connected INTEGER NOT NULL CHECK(connected IN (0,1)),
            PRIMARY KEY(channel, post, voter))""")
        db.execute("""CREATE TABLE IF NOT EXISTS config_posted (
            destination TEXT, digest TEXT, PRIMARY KEY(destination, digest))""")


def vote_keyboard(yes=0, no=0):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(f"✅ وصل شدم · {yes}", callback_data="cfgvote:1"),
        InlineKeyboardButton(f"❌ وصل نشدم · {no}", callback_data="cfgvote:0"),
    ]])


def record_vote(db, channel, post, voter, connected):
    with db:
        db.execute("""
            INSERT INTO config_votes VALUES (?, ?, ?, ?)
            ON CONFLICT(channel, post, voter) DO UPDATE SET connected=excluded.connected
        """, (str(channel), post, voter, connected))
        return db.execute("""
            SELECT SUM(connected), COUNT(*) - SUM(connected)
            FROM config_votes WHERE channel=? AND post=?
        """, (str(channel), post)).fetchone()


def settings(db, uid, slot=1):
    row = db.execute("SELECT * FROM config_publish WHERE user_id=? AND slot=?", (uid, slot)).fetchone()
    return Settings(*row[1:-1]) if row else Settings()


def save(db, uid, config, slot=1):
    with db:
        db.execute("INSERT OR REPLACE INTO config_publish VALUES (?,?,?,?,?,?,?,?,?,?,?)", (uid, *config, slot))


class DestinationError(ValueError):
    pass


def destination_id(value):
    value = value.strip().strip("\u200e\u200f")
    if re.fullmatch(r"-100[0-9]{5,16}", value):
        return int(value)
    match = re.fullmatch(r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?([a-z][a-z0-9_]{3,31})(?:/\d+)?/?(?:\?[^\s]*)?", value, re.I)
    if match:
        return "@" + match[1]
    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", value):
        return "@" + value.lstrip("@")
    raise DestinationError("آدرس معتبر نیست. لینک عمومی t.me/example یا @example بفرست. برای کانال خصوصی شناسهٔ عددی با پیشوند -100 لازم است.")


async def verify(bot, uid, target):
    try:
        chat = await bot.get_chat(target)
        if chat.type != "channel":
            raise DestinationError("مقصد باید کانال تلگرام باشد.")
        me = await bot.get_chat_member(chat.id, bot.id)
        if not getattr(me, "can_post_messages", False):
            raise DestinationError("هرمس را در کانال مدیر کن و مجوز ارسال پیام را به آن بده.")
        member = await bot.get_chat_member(chat.id, uid)
        if member.status != "creator" and not getattr(member, "can_post_messages", False):
            raise DestinationError("حساب تلگرام خودت باید مالک کانال یا مدیر با مجوز ارسال پیام باشد.")
    except (BadRequest, Forbidden) as exc:
        raise DestinationError("تلگرام دسترسی به کانال یا مدیرانش را تأیید نکرد. آدرس و عضویت هرمس به‌عنوان مدیر را بررسی کن.") from exc
    except TelegramError as exc:
        raise DestinationError("ارتباط با تلگرام برقرار نشد. دوباره امتحان کن.") from exc
    return str(chat.id)



def endpoint(link):
    scheme, body = link.split("://", 1)
    body = body.split("#", 1)[0]
    if "@" not in body and scheme.lower() in {"vmess", "ss"}:
        value = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode()
        if scheme.lower() == "vmess":
            data = json.loads(value)
            if not isinstance(data.get("add"), str) or not 1 <= int(data["port"]) <= 65535:
                raise ValueError
            return host_checks.parse_host(data["add"].strip("[]"))
        body = value
    url = urlsplit("//" + body)
    if not url.username or not url.hostname or not url.port:
        raise ValueError
    return host_checks.parse_host(url.hostname)


async def ping_ok(host):
    for attempt in range(2):
        try:
            status = host_monitor.ping_status(*await host_checks.ping_iran(host))
        except host_checks.CheckError:
            status = "unknown"
        if status != "unknown":
            return status == "ok"
        if not attempt:
            await asyncio.sleep(2)
    return False


busy = set()


async def publish(db, bot, uid, allowed, slot=1):
    if uid in busy:
        return "انتشار قبلی هنوز در حال اجراست."
    busy.add(uid)
    try:
        cfg = settings(db, uid, slot)
        channels = channel_configs.sources(db, uid)
        if not cfg.destination or not channels:
            return "ابتدا کانال مقصد و منابع را ثبت کن."
        try:
            await verify(bot, uid, int(cfg.destination))
        except (ValueError, TelegramError):
            return "دسترسی انتشار شما و ربات در کانال مقصد تأیید نشد."
        links, failed = await channel_configs.read_sources(channels)
        previous = {row[0] for row in db.execute(
            """SELECT digest FROM config_posted WHERE destination IN
               (SELECT destination FROM config_publish WHERE user_id=?)""", (uid,),
        )}
        checks = {}
        sent = eligible = missed = 0
        note = ""
        batches = []
        footer = "\n\n".join(filter(None, (cfg.footer, next_publication(cfg.due))))
        signature_size = len((cfg.header + footer).encode("utf-16-le")) // 2 + 2
        size = signature_size
        for digest, link in links.items():
            if digest in previous:
                continue
            try:
                host = endpoint(link)
                renamed = config_rename.rename(link, cfg.name)
            except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
                continue
            length = len(renamed.encode("utf-16-le")) // 2
            if length + signature_size > 4000:
                continue
            if cfg.ping:
                if host not in checks:
                    if len(checks) >= 50:
                        note = "سقف بررسی ۵۰ مقصد در این نوبت پر شد."
                        break
                    if settings(db, uid, slot) != cfg or not allowed(uid):
                        return f"انتشار متوقف شد. ارسال‌شده: {sent}"
                    checks[host] = await ping_ok(host)
                if not checks[host]:
                    continue
            if not batches or not cfg.grouped or size + length + 2 > 4000:
                batches.append([])
                size = signature_size
            batches[-1].append((digest, renamed))
            size += length + 2
            eligible += 1
            if eligible >= cfg.count:
                break

        for number, batch in enumerate(batches, 1):
            if settings(db, uid, slot) != cfg or not allowed(uid) or channels != channel_configs.sources(db, uid):
                return f"تنظیمات یا دسترسی تغییر کرد. ارسال‌شده: {sent}"
            configs = "\n\n".join(value for _, value in batch)
            text = f"<pre>{escape(configs)}</pre>"
            if cfg.header:
                text = escape(cfg.header) + "\n" + text
            if footer:
                text += "\n" + escape(footer)
            try:
                await bot.send_message(
                    uid, f"👁 کانال {slot} · پیش‌نمایش پست {number} · انتشار خودکار تا ۱۰ ثانیه دیگر\n\n{text}",
                    parse_mode="HTML", disable_web_page_preview=True,
                )
            except TelegramError:
                missed += 1
            else:
                await asyncio.sleep(10)
            if settings(db, uid, slot) != cfg or not allowed(uid) or channels != channel_configs.sources(db, uid):
                return f"انتشار متوقف شد. ارسال‌شده: {sent}"
            keys = [(cfg.destination, digest) for digest, _ in batch]
            with db:
                if any(db.execute("SELECT 1 FROM config_posted WHERE destination=? AND digest=?", key).fetchone()
                       for key in keys):
                    continue
                db.executemany("INSERT INTO config_posted VALUES (?,?)", keys)
            try:
                post = await bot.send_message(
                    int(cfg.destination), text, parse_mode="HTML", disable_web_page_preview=True,
                    reply_markup=vote_keyboard(),
                )
            except (BadRequest, Forbidden):
                with db:
                    db.executemany("DELETE FROM config_posted WHERE destination=? AND digest=?", keys)
                note = "تلگرام ارسال را رد کرد."
                break
            except TelegramError:
                note = "نتیجهٔ آخرین ارسال نامشخص است. برای جلوگیری از تکرار، ارسال مجدد انجام نمی‌شود."
                break
            with db:
                db.execute("INSERT OR REPLACE INTO config_last_post VALUES(?,?)", (cfg.destination, int(time.time())))
            sent += len(batch)
            try:
                link = post.link or f"https://t.me/c/{cfg.destination.removeprefix('-100')}/{post.message_id}"
                await bot.send_message(
                    uid, f"✅ کانال {slot} · پست {number} با {len(batch)} کانفیگ منتشر شد.\n{link}", disable_web_page_preview=True,
                )
            except TelegramError:
                missed += 1
            if number == len(batches):
                break
            await asyncio.sleep(1.2)
        if missed:
            note += f"\nتعداد پیش‌نمایش‌ها یا اعلان‌های ناموفق: {missed}"
        return (f"📢 گزارش انتشار\nدریافت یکتا: {len(links)} · منابع ناموفق: {len(failed)}"
                f"\nواجد شرایط: {eligible} · منتشرشده: {sent}\n{note}").strip()
    finally:
        busy.discard(uid)
