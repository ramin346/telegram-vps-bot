"""Cloudflare record references for reusable PasarGuard DNS selections."""
from ipaddress import ip_address

import cloudflare
import panel_dns
from pasarguard import PanelError


def init(db):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS pg_saved_domains(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, account_id INTEGER,
            zone_id TEXT NOT NULL, record_id TEXT NOT NULL, name TEXT NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('A','AAAA')), UNIQUE(user_id, zone_id, record_id))""")


def entries(db, uid, kind=None):
    return db.execute("""SELECT id,name,kind,account_id FROM pg_saved_domains
        WHERE user_id=? AND (? IS NULL OR kind=?) ORDER BY name,kind,id""", (uid,kind,kind)).fetchall()


def get(db, uid, key):
    row = db.execute("""SELECT account_id,zone_id,record_id,name,kind FROM pg_saved_domains
                        WHERE user_id=? AND id=?""", (uid,key)).fetchone()
    if not row:
        raise PanelError("دامنه دیگر در فهرست نیست. دوباره انتخاب کن.")
    return row


def save(db, uid, account, zone_id, record):
    with db:
        db.execute("""INSERT INTO pg_saved_domains(user_id,account_id,zone_id,record_id,name,kind)
            VALUES(?,?,?,?,?,?) ON CONFLICT(user_id,zone_id,record_id) DO UPDATE SET
            account_id=excluded.account_id,name=excluded.name,kind=excluded.kind""",
            (uid,account,zone_id,record["id"],record["name"],panel_dns.kind(record["old"])))


async def resolve(entry, token, label, ip):
    account, zone, rid, name, kind = entry
    if panel_dns.kind(ip) != kind:
        raise PanelError("نوع IP نود با رکورد دامنه سازگار نیست.")
    records = await cloudflare.collection(cloudflare.records_path(zone), token, 100, name=name)
    rows = [r for r in records if r["type"] == kind and r["name"].lower().rstrip(".") == name]
    if len(rows) != 1 or rows[0]["id"] != rid:
        raise PanelError("رکورد حذف یا عوض شده یا چند IP هم‌نوع دارد. دامنه را در کلودفلر بررسی کن.")
    return dict(account=account, account_name=label, zone_id=zone, id=rid, name=name,
                old=str(ip_address(rows[0]["content"])), proxied=bool(rows[0].get("proxied")))
