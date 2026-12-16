"""Expire explicitly marked private replies without storing their contents."""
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
        db.execute("INSERT OR IGNORE INTO temporary_messages VALUES (?, ?, ?, ?)",
                   (sent.from_user.id, sent.chat.id, sent.message_id, int(time.time()) + TTL))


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
        except (BadRequest, Forbidden):
            # Telegram cannot remove this batch. Do not retry permanent failures.
            pass
        except TelegramError:
            continue
        with db:
            db.executemany("DELETE FROM temporary_messages WHERE bot_id=? AND chat_id=? AND message_id=?",
                           [(bot.id, chat, mid) for mid in ids])
