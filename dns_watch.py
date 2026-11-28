"""Persist a periodic public DNS address report for each Telegram user."""

import json
import time

import host_checks


def init(db):
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS dns_watches (
                user_id INTEGER PRIMARY KEY, hostname TEXT NOT NULL, interval INTEGER NOT NULL,
                next_at INTEGER NOT NULL, addresses TEXT
            )
        """)


def get(db, user_id):
    return db.execute("SELECT * FROM dns_watches WHERE user_id = ?", (user_id,)).fetchone()


def due(db):
    return db.execute(
        "SELECT * FROM dns_watches WHERE next_at <= ? ORDER BY next_at, user_id LIMIT 5",
        (int(time.time()),),
    ).fetchall()


def save(db, user_id, hostname, interval, addresses):
    encoded = json.dumps(addresses) if addresses else None
    with db:
        db.execute("""
            INSERT INTO dns_watches VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET hostname=excluded.hostname,
                interval=excluded.interval, next_at=excluded.next_at, addresses=excluded.addresses
        """, (user_id, hostname, interval, int(time.time()) + interval, encoded))


def remove(db, user_id):
    with db:
        db.execute("DELETE FROM dns_watches WHERE user_id = ?", (user_id,))


def advance(db, row, addresses=None, *, retry=False):
    user_id, hostname, interval, next_at, previous = row
    encoded = previous if not addresses else json.dumps(addresses)
    with db:
        db.execute("""
            UPDATE dns_watches SET next_at = ?, addresses = ?
            WHERE user_id = ? AND hostname = ? AND interval = ? AND next_at = ? AND addresses IS ?
        """, (int(time.time()) + (300 if retry else interval), encoded,
              user_id, hostname, interval, next_at, previous))


async def resolve(hostname):
    try:
        return await host_checks.public_ips(hostname)
    except host_checks.CheckError:
        return []


def report(hostname, addresses, previous):
    lines = [f"🌐 گزارش IP ساب‌دامنه\n{hostname}"]
    if not addresses:
        lines.append("⚪ فعلاً IP عمومی از DNS دریافت نشد.")
        if previous:
            lines.extend(("آخرین IPهای ثبت‌شده:", *previous))
    else:
        if previous is not None and set(previous) != set(addresses):
            lines.extend(("🔔 IP تغییر کرد.", "قبلی:", *previous, "فعلی:", *addresses))
        else:
            lines.extend(("IP فعلی:", *addresses))
    return "\n".join(lines)
