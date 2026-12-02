"""One-time codes that activate or extend a Telegram user's timed access."""

import hashlib
import re
import secrets
import time

DAY = 86400
MAX_DAYS = 3650
FORMAT = re.compile(r"VPS-[0-9A-F]{24}")


def init(db):
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS license_codes (
                digest TEXT PRIMARY KEY, days INTEGER NOT NULL, redeemed_by INTEGER
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS timed_licenses (
                user_id INTEGER PRIMARY KEY, expires_at INTEGER NOT NULL
            )
        """)


def digest(code):
    return hashlib.sha256(code.encode("ascii")).hexdigest()


def create(db, days):
    if not 1 <= days <= MAX_DAYS:
        raise ValueError("Invalid license duration")
    code = "VPS-" + secrets.token_hex(12).upper()
    with db:
        db.execute("INSERT INTO license_codes(digest, days) VALUES (?, ?)", (digest(code), days))
    return code


def redeem(db, code, user_id):
    code = code.strip().upper()
    if not FORMAT.fullmatch(code):
        return None
    now = int(time.time())
    key = digest(code)
    with db:
        claimed = db.execute("""
            UPDATE license_codes SET redeemed_by = ?
            WHERE digest = ? AND redeemed_by IS NULL
        """, (user_id, key)).rowcount
        if not claimed:
            return None
        days = db.execute("SELECT days FROM license_codes WHERE digest = ?", (key,)).fetchone()[0]
        db.execute("""
            INSERT INTO timed_licenses (user_id, expires_at) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET expires_at = MAX(timed_licenses.expires_at, ?) + ?
        """, (user_id, now + days * DAY, now, days * DAY))
        return db.execute(
            "SELECT expires_at FROM timed_licenses WHERE user_id = ?", (user_id,),
        ).fetchone()[0]


def active(db, user_id):
    return db.execute("SELECT 1 FROM timed_licenses WHERE user_id = ? AND expires_at > ?",
                      (user_id, int(time.time()))).fetchone() is not None


def list_active(db):
    return db.execute("SELECT user_id, expires_at FROM timed_licenses WHERE expires_at > ?",
                      (int(time.time()),)).fetchall()
