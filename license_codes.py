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

        db.execute("""
            CREATE TABLE IF NOT EXISTS license_settings (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                required INTEGER NOT NULL CHECK(required IN (0, 1))
            )
        """)
        db.execute("CREATE TABLE IF NOT EXISTS individual_license_required (user_id INTEGER PRIMARY KEY)")
        db.execute("INSERT OR IGNORE INTO license_settings (id, required) VALUES (1, 1)")


def required(db):
    return bool(db.execute("SELECT required FROM license_settings WHERE id = 1").fetchone()[0])


def individually_required(db, user_id):
    return db.execute(
        "SELECT 1 FROM individual_license_required WHERE user_id = ?", (user_id,),
    ).fetchone() is not None


def set_individual_requirement(db, user_id, enabled):
    with db:
        if enabled:
            db.execute("INSERT OR IGNORE INTO individual_license_required (user_id) VALUES (?)", (user_id,))
        else:
            db.execute("DELETE FROM individual_license_required WHERE user_id = ?", (user_id,))


def set_required(db, value):
    with db:
        db.execute("UPDATE license_settings SET required = ? WHERE id = 1", (int(value),))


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
