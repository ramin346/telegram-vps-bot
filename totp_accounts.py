"""Encrypted TOTP account storage and identity-bound sharing."""

import base64
import hashlib
import hmac
import re
import time


def init(db):
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS totp_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
                name TEXT NOT NULL, secret BLOB NOT NULL,
                UNIQUE (owner_id, name)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS totp_shares (
                account_id INTEGER NOT NULL REFERENCES totp_accounts(id) ON DELETE CASCADE,
                recipient INTEGER NOT NULL, PRIMARY KEY (account_id, recipient)
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS totp_shares_recipient ON totp_shares(recipient)")


def decode_setup_key(value):
    compact = "".join(value.split()).upper().rstrip("=")
    if not re.fullmatch(r"[A-Z2-7]{16,128}", compact):
        raise ValueError("Invalid Base32 key")
    secret = base64.b32decode(compact + "=" * (-len(compact) % 8))
    if base64.b32encode(secret).decode().rstrip("=") != compact:
        raise ValueError("Invalid Base32 padding")
    return secret


def current(secret, timestamp=None):
    now = int(time.time() if timestamp is None else timestamp)
    counter, phase = divmod(now, 30)
    signature = hmac.new(secret, counter.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = signature[-1] & 15
    value = int.from_bytes(signature[offset:offset + 4], "big") & 0x7FFFFFFF
    return f"{value % 1000000:06d}", 30 - phase


def owned(db, user_id, account_id):
    return db.execute(
        "SELECT id, owner_id, name, secret FROM totp_accounts WHERE id = ? AND owner_id = ?",
        (account_id, user_id),
    ).fetchone()


def shared(db, user_id, account_id=None):
    sql = """
        SELECT a.id, a.owner_id, a.name FROM totp_accounts a
        JOIN totp_shares s ON s.account_id = a.id
        WHERE s.recipient = ?
    """
    if account_id is None:
        return db.execute(sql + " ORDER BY a.name, a.id", (user_id,)).fetchall()
    return db.execute(sql + " AND a.id = ?", (user_id, account_id)).fetchone()


def grant(db, owner_id, account_ids, recipient):
    with db:
        return db.executemany("""
            INSERT OR IGNORE INTO totp_shares(account_id, recipient)
            SELECT id, ? FROM totp_accounts WHERE id = ? AND owner_id = ?
        """, ((recipient, account_id, owner_id) for account_id in account_ids)).rowcount
