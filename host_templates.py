"""Numbered PasarGuard Host remarks, scoped to each Telegram user."""
import re
import sqlite3

import pasarguard

MAX_NUMBER = 999_999_999


def init(db):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS pg_host_templates(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            sample TEXT NOT NULL, last_number INTEGER NOT NULL,
            UNIQUE(user_id, sample))""")


def parts(sample):
    if not 1 <= len(sample) <= 256 or any(ord(c) < 32 or ord(c) == 127 for c in sample):
        raise pasarguard.PanelError("قالب را در یک خط و حداکثر ۲۵۶ کاراکتر بفرست.")
    if "{n}" in sample:
        if sample.count("{n}") != 1:
            raise pasarguard.PanelError("فقط یک بار از {n} استفاده کن.")
        before, after = sample.split("{n}")
        return before, after, "0"
    match = re.search(r"-[ ]*(\d+)", sample)
    if not match or len(match[1]) > 9:
        raise pasarguard.PanelError("بعد از خط تیره شماره بگذار یا جای شماره {n} بنویس.")
    return sample[:match.start(1)], sample[match.end(1):], match[1]


def generate(sample, last, hosts):
    before, after, digits = parts(sample)
    pattern = re.compile(re.escape(before) + r"(\d{1,9})" + re.escape(after))
    number = max(last, int(digits))
    for host in hosts:
        match = pattern.fullmatch(host.get("remark") or "")
        if match:
            number = max(number, int(match[1]))
    number += 1
    value = str(number).zfill(len(digits))
    zero = ord(digits[0]) - int(digits[0])
    value = "".join(chr(zero + int(c)) for c in value)
    name = before + value + after
    if len(name) > 256 or number > MAX_NUMBER:
        raise pasarguard.PanelError("شماره یا طول اسم بیش از حد مجاز است. قالب را تغییر بده.")
    return name, number


def save(db, uid, sample, template_id=None):
    sample = sample.strip()
    before, after, digits = parts(sample)
    generate(sample, 0, ())
    try:
        with db:
            for row_id, other in db.execute("SELECT id,sample FROM pg_host_templates WHERE user_id=?", (uid,)):
                if row_id != template_id and parts(other)[:2] == (before, after):
                    raise pasarguard.PanelError("این قالب قبلاً ذخیره شده. برای تغییر شماره از ویرایش استفاده کن.")
            if template_id is None:
                db.execute("INSERT INTO pg_host_templates(user_id,sample,last_number) VALUES(?,?,?)",
                           (uid, sample, int(digits)))
            else:
                changed = db.execute("UPDATE pg_host_templates SET sample=?,last_number=? WHERE id=? AND user_id=?",
                                     (sample, int(digits), template_id, uid))
                if not changed.rowcount:
                    raise pasarguard.PanelError("قالب دیگر موجود نیست.")
    except sqlite3.IntegrityError:
        raise pasarguard.PanelError("قالب تکراری است.") from None


def page(db, uid, index):
    return db.execute("SELECT id,sample,last_number FROM pg_host_templates WHERE user_id=? ORDER BY id LIMIT 9 OFFSET ?",
                      (uid, index*8)).fetchall()


def get(db, uid, row_id):
    row = db.execute("SELECT sample,last_number FROM pg_host_templates WHERE user_id=? AND id=?",
                     (uid, row_id)).fetchone()
    if not row:
        raise pasarguard.PanelError("قالب پیدا نشد. فهرست را دوباره باز کن.")
    return row


def complete(db, uid, draft):
    if chosen := draft.get("host_template"):
        row_id, sample, number = chosen
        db.execute("""UPDATE pg_host_templates SET last_number=max(last_number,?)
                      WHERE id=? AND sample=? AND user_id=?""", (number, row_id, sample, uid))
