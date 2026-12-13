import asyncio
import base64
import json
import time
from html import escape
from typing import NamedTuple
from urllib.parse import urlsplit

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


def init(db):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS config_publish (
            user_id INTEGER PRIMARY KEY, destination TEXT, hours INTEGER, count INTEGER,
            ping INTEGER, name TEXT, footer TEXT, due INTEGER)""")
        if "header" not in {row[1] for row in db.execute("PRAGMA table_info(config_publish)")}:
            db.execute("ALTER TABLE config_publish ADD COLUMN header TEXT NOT NULL DEFAULT ''")
        db.execute("""CREATE TABLE IF NOT EXISTS config_posted (
            destination TEXT, digest TEXT, PRIMARY KEY(destination, digest))""")


def settings(db, uid):
    row = db.execute("SELECT * FROM config_publish WHERE user_id=?", (uid,)).fetchone()
    return Settings(*row[1:]) if row else Settings()


def save(db, uid, config):
    with db:
        db.execute("INSERT OR REPLACE INTO config_publish VALUES (?,?,?,?,?,?,?,?,?)", (uid, *config))


async def verify(bot, uid, target):
    chat = await bot.get_chat(target)
    if chat.type != "channel":
        raise ValueError
    member = await bot.get_chat_member(chat.id, uid)
    if member.status != "creator" and not getattr(member, "can_post_messages", False):
        raise ValueError
    me = await bot.get_chat_member(chat.id, bot.id)
    if not getattr(me, "can_post_messages", False):
        raise ValueError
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


async def publish(db, bot, uid, allowed):
    if uid in busy:
        return "انتشار قبلی هنوز در حال اجراست."
    busy.add(uid)
    try:
        cfg = settings(db, uid)
        channels = channel_configs.sources(db, uid)
        if not cfg.destination or not channels:
            return "ابتدا کانال مقصد و منابع را ثبت کن."
        try:
            await verify(bot, uid, int(cfg.destination))
        except (ValueError, TelegramError):
            return "دسترسی انتشار شما و ربات در کانال مقصد تأیید نشد."
        links, failed = await channel_configs.read_sources(channels)
        previous = {row[0] for row in db.execute(
            "SELECT digest FROM config_posted WHERE destination=?", (cfg.destination,),
        )}
        checks = {}
        sent = eligible = missed = 0
        note = ""
        for digest, link in links.items():
            if digest in previous:
                continue
            try:
                host = endpoint(link)
                renamed = config_rename.rename(link, cfg.name)
            except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
                continue
            if len(renamed.encode("utf-16-le")) // 2 + (len(cfg.footer) + len(cfg.header)) * 2 > 4000:
                continue
            if cfg.ping:
                if host not in checks:
                    if len(checks) >= 50:
                        note = "سقف بررسی ۵۰ مقصد در این نوبت پر شد."
                        break
                    if settings(db, uid) != cfg or not allowed(uid):
                        return f"انتشار متوقف شد. ارسال‌شده: {sent}"
                    checks[host] = await ping_ok(host)
                if not checks[host]:
                    continue
            eligible += 1
            if settings(db, uid) != cfg or not allowed(uid) or channels != channel_configs.sources(db, uid):
                return f"تنظیمات یا دسترسی تغییر کرد. ارسال‌شده: {sent}"
            text = f"<pre>{escape(renamed)}</pre>"
            if cfg.header:
                text = escape(cfg.header) + "\n" + text
            if cfg.footer:
                text += "\n" + escape(cfg.footer)
            try:
                await bot.send_message(
                    uid, f"👁 پیش‌نمایش پست {sent + 1} · انتشار خودکار تا ۱۰ ثانیه دیگر\n\n{text}",
                    parse_mode="HTML", disable_web_page_preview=True,
                )
            except TelegramError:
                missed += 1
            else:
                await asyncio.sleep(10)
            if settings(db, uid) != cfg or not allowed(uid) or channels != channel_configs.sources(db, uid):
                return f"انتشار متوقف شد. ارسال‌شده: {sent}"
            with db:
                claimed = db.execute("INSERT OR IGNORE INTO config_posted VALUES (?,?)",
                                     (cfg.destination, digest)).rowcount
            if not claimed:
                continue
            try:
                post = await bot.send_message(
                    int(cfg.destination), text, parse_mode="HTML", disable_web_page_preview=True,
                )
            except (BadRequest, Forbidden):
                with db:
                    db.execute("DELETE FROM config_posted WHERE destination=? AND digest=?", (cfg.destination, digest))
                note = "تلگرام ارسال را رد کرد."
                break
            except TelegramError:
                note = "نتیجهٔ آخرین ارسال نامشخص است. برای جلوگیری از تکرار، ارسال مجدد انجام نمی‌شود."
                break
            sent += 1
            try:
                link = post.link or f"https://t.me/c/{cfg.destination.removeprefix('-100')}/{post.message_id}"
                await bot.send_message(
                    uid, f"✅ پست {sent} در کانال منتشر شد.\n{link}", disable_web_page_preview=True,
                )
            except TelegramError:
                missed += 1
            if sent >= cfg.count:
                break
            await asyncio.sleep(1.2)
        if missed:
            note += f"\nتعداد پیش‌نمایش‌ها یا اعلان‌های ناموفق: {missed}"
        return (f"📢 گزارش انتشار\nدریافت یکتا: {len(links)} · منابع ناموفق: {len(failed)}"
                f"\nواجد شرایط: {eligible} · منتشرشده: {sent}\n{note}").strip()
    finally:
        busy.discard(uid)
