"""Expire explicitly marked private replies without storing their contents."""
import logging
import sqlite3
import time

from telegram.error import BadRequest, Forbidden, TelegramError

TTL = 300


def init(db):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS temporary_messages (
            bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
            due INTEGER NOT NULL, PRIMARY KEY(bot_id, chat_id, message_id))""")
        db.execute("CREATE INDEX IF NOT EXISTS temporary_due ON temporary_messages(bot_id, due)")


def schedule(db, sent):
    if sent.chat.type != "private" or sent.message_id <= 0 or not sent.from_user.is_bot:
        return
    with db:
        db.execute("INSERT OR REPLACE INTO temporary_messages VALUES (?, ?, ?, ?)",
                   (sent.from_user.id, sent.chat.id, sent.message_id, int(time.time()) + TTL))


def track_reply(db, sent, text, markup, interactive, protected=False):
    """Only track UI replies in the requesting private chat and download cards."""
    if db is None or not getattr(sent, "message_id", None) or sent.chat.type != "private":
        return
    buttons = [b for row in getattr(markup, "inline_keyboard", ()) for b in row]
    download = any(str(b.callback_data).startswith("dl:") for b in buttons)
    important = (protected or getattr(sent, "has_protected_content", False)
                 or any(b.url or b.copy_text for b in buttons)
                 or any(word in text.lower() for word in (
                     "://", "-----begin", "password", "private key", "secret", "رمز:", "گذرواژه:",
                     "هشدار", "پشتیبان", "ساخته شد", "شناسهٔ سرور", "کد لایسنس:", "رسید پرداخت")))
    prompt = any(word in text for word in (
        "انتخاب کن", "بفرست", "وارد کن", "دوباره تلاش کن", "معتبر نیست", "در حال ",
        "پیدا نشد", "یافت نشد", "وجود ندارد", "لغو شد", "قدیمی است", "به‌روز شد",
        "گزارش پینگ", "نتیجهٔ پینگ", "فضای آزاد", "دانلود و فایل آن حذف شد"))
    try:
        if (download and "://" not in text) or (interactive and not important and (buttons or prompt)):
            schedule(db, sent)
        else:
            # An edit may have replaced a transient screen with a permanent result.
            with db:
                db.execute("DELETE FROM temporary_messages WHERE bot_id=? AND chat_id=? AND message_id=?",
                           (sent.from_user.id, sent.chat.id, sent.message_id))
    except sqlite3.Error:
        logging.warning("Could not update temporary message timer")


async def cleanup(db, bot):
    now = int(time.time())
    with db:
        db.execute("DELETE FROM temporary_messages WHERE due < ?", (now - 47 * 3600,))
    chats = {}
    for chat, mid in db.execute("""SELECT chat_id, message_id FROM temporary_messages
            WHERE bot_id=? AND due<=? ORDER BY due LIMIT 100""", (bot.id, now)):
        chats.setdefault(chat, []).append(mid)
    for chat, ids in chats.items():
        try:
            await bot.delete_messages(chat_id=chat, message_ids=ids)
        except BadRequest:
            # A single undeletable message must not strand the rest of the batch.
            finished = []
            for mid in ids:
                try:
                    await bot.delete_message(chat_id=chat, message_id=mid)
                except (BadRequest, Forbidden):
                    pass
                except TelegramError:
                    break
                finished.append(mid)
            ids = finished
        except Forbidden:
            pass
        except TelegramError:
            continue
        with db:
            db.executemany("DELETE FROM temporary_messages WHERE bot_id=? AND chat_id=? AND message_id=? AND due<=?",
                           [(bot.id, chat, mid, now) for mid in ids])
