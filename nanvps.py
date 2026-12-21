"""NanVPS public order API. Each order has a separate bearer token."""
from datetime import datetime
import re
from zoneinfo import ZoneInfo

import httpx

API = "https://api.nanvps.com"
POWER = {"start": "روشن کردن", "stop": "خاموش کردن", "reboot": "ری‌استارت"}


class APIError(Exception):
    pass


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS nanvps_orders(
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
        remote TEXT NOT NULL, name TEXT NOT NULL, ip TEXT NOT NULL,
        token BLOB NOT NULL, UNIQUE(user_id,remote))""")


def save(db, cipher, uid, token, order, ip):
    remote = order["orderId"]
    server = order.get("server") or {}
    name = str(server.get("hostname") or remote)[:36]
    with db:
        db.execute("""INSERT INTO nanvps_orders(user_id,remote,name,ip,token) VALUES(?,?,?,?,?)
            ON CONFLICT(user_id,remote) DO UPDATE SET token=excluded.token,ip=excluded.ip""",
            (uid, remote, name, ip or "", cipher.encrypt(token.encode())))
    return db.execute("SELECT id FROM nanvps_orders WHERE user_id=? AND remote=?", (uid, remote)).fetchone()[0]


def credentials(db, cipher, uid, key):
    row = db.execute("SELECT remote,name,token FROM nanvps_orders WHERE user_id=? AND id=?", (uid, key)).fetchone()
    if not row:
        raise APIError("این سفارش در فهرستت نیست.")
    return row[0], row[1], cipher.decrypt(row[2]).decode()


async def request(token, action=None):
    if not re.fullmatch(r"nx_[A-Za-z0-9._~+=/-]{1,500}", token):
        raise APIError("توکن سفارش با nx_ شروع می‌شود. کلید موجودی یا لینک را نفرست.")
    if action is not None and action not in POWER:
        raise APIError("عملیات ناشناخته است.")
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with httpx.AsyncClient(base_url=API, headers=headers, timeout=20, follow_redirects=False) as client:
            if action is None:
                r = await client.get("/order")
            else:
                r = await client.post("/order/action", json={"action": action})
            r.raise_for_status()
            data = r.json()
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        raise APIError({401: "توکن سفارش معتبر نیست.", 409: "سفارش فعال نیست یا عملیات ممکن نیست.",
                        429: "درخواست‌ها زیاد است. کمی بعد تلاش کن."}.get(code, f"خطای NanVPS (HTTP {code})")) from None
    except (httpx.HTTPError, ValueError):
        raise APIError("پاسخ معتبر دریافت نشد. قبل از تکرار عملیات، وضعیت سرور را تازه کن.") from None
    if isinstance(data, dict):
        if action and data.get("ok") is True:
            return data
        if not action and isinstance(data.get("orderId"), str) and data["orderId"] and data.get("type") in ("vps", "gpu"):
            if all(data.get(k) is None or isinstance(data[k], dict) for k in ("server", "traffic", "specs")):
                return data
    raise APIError("پاسخ NanVPS قابل پردازش نبود. وضعیت سفارش را بررسی کن.")


def describe(order, name):
    server = order.get("server") or {}
    traffic = order.get("traffic") or {}
    expires = order.get("expiresAt") or "—"
    try:
        dt = datetime.fromisoformat(expires.replace("Z", "+00:00"))
        expires = dt.astimezone(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M تهران")
    except (ValueError, AttributeError):
        pass
    rows = [f"🖥 NanVPS · {name}", f"نوع: {order['type'].upper()} · سفارش: {order.get('status') or '—'}",
            f"وضعیت سرور: {server.get('state') or '—'}", f"IP: {server.get('ip') or '—'}",
            f"انقضا: {expires}"]
    for key, label in (("ipv6", "IPv6"), ("os", "سیستم‌عامل"), ("username", "کاربر SSH")):
        if server.get(key):
            rows.append(f"{label}: {server[key]}")
    if traffic:
        rows.append(f"خروجی: {traffic.get('outGb') if traffic.get('outGb') is not None else '—'} از {traffic.get('allowanceGb', '—')} GB")
        if traffic.get("unpaidUsd"):
            rows.append(f"بدهی ترافیک: {traffic['unpaidUsd']} دلار")
        if traffic.get("stopped"):
            rows.append("⚠️ سرور بابت بدهی ترافیک متوقف شده است.")
    return "\n".join(rows)[:3500]
