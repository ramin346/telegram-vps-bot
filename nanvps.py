"""NanVPS public order API. Each order has a separate bearer token."""
from datetime import datetime, timezone
import re
from zoneinfo import ZoneInfo

import httpx

API = "https://api.nanvps.com"
POWER = {"start": "روشن کردن", "stop": "خاموش کردن", "reboot": "ری‌استارت"}


class APIError(Exception):
    pass


def init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS nan_topups(
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, wallet TEXT NOT NULL,
        remote TEXT NOT NULL, usd TEXT NOT NULL, ticker TEXT NOT NULL, due INTEGER NOT NULL,
        until_at INTEGER NOT NULL, UNIQUE(user_id,remote))""")
    db.execute("CREATE TABLE IF NOT EXISTS nanvps_balances(user_id INTEGER PRIMARY KEY, token BLOB NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS nanvps_pending(
        order_id INTEGER PRIMARY KEY REFERENCES nanvps_orders(id) ON DELETE CASCADE,
        due INTEGER NOT NULL, attempts INTEGER NOT NULL)""")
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


def remaining(order):
    if order.get("status") == "expired":
        return "منقضی شده"
    try:
        expiry = datetime.fromisoformat(order["expiresAt"].replace("Z", "+00:00"))
        clock = order.get("serverTime")
        now = datetime.fromisoformat(clock.replace("Z", "+00:00")) if clock else datetime.now(timezone.utc)
        seconds = (expiry - now).total_seconds()
    except (KeyError, ValueError, TypeError, AttributeError):
        return "زمان انقضا نامشخص است"
    if seconds <= 0:
        return "منقضی شده"
    if seconds < 60:
        return "کمتر از یک دقیقه تا انقضا"
    minutes = str(int(seconds // 60)).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
    return f"{minutes} دقیقه تا انقضا"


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
            f"انقضا: {expires}", f"⏳ {remaining(order)}"]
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


def wallet(db, cipher, uid):
    row = db.execute("SELECT token FROM nanvps_balances WHERE user_id=?", (uid,)).fetchone()
    if not row:
        raise APIError("اول کلید موجودی nb_ را ثبت کن.")
    return cipher.decrypt(row[0]).decode()


async def commerce(path, *, bearer=None, params=None, body=None):
    headers = {"Authorization": "Bearer " + bearer} if bearer else {}
    try:
        async with httpx.AsyncClient(base_url=API, timeout=30, headers=headers) as client:
            response = (await client.get(path, params=params) if body is None
                        else await client.post(path, json=body))
            response.raise_for_status()
            result = response.json()
            if isinstance(result, dict):
                return result
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code < 500:
            raise APIError({401: "کلید نامعتبر است.", 402: "موجودی کافی نیست.",
                            409: "سفارش قابل تمدید نیست."}.get(code, f"درخواست رد شد (HTTP {code}).")) from None
    except (httpx.HTTPError, ValueError):
        pass
    raise APIError("نتیجه پرداخت نامشخص است. قبل از تکرار، تراکنش‌ها را بررسی کن."
                   if body else "دریافت اطلاعات از NanVPS ممکن نشد.")


def amount(value):
    from decimal import Decimal, InvalidOperation
    try:
        number = Decimal(str(value))
        if number.is_finite() and number >= 0:
            return number
    except InvalidOperation:
        pass
    raise APIError("مبلغ معتبر دریافت نشد.")


async def balance(token):
    if not re.fullmatch(r"nb_[A-Za-z0-9._~+=/-]{1,500}", token):
        raise APIError("کلید موجودی باید با nb_ شروع شود.")
    return amount((await commerce("/balance", bearer=token)).get("balanceUsd"))


def options(catalog, form):
    try:
        if "plan" not in form:
            return "plan", "پلن", [(p["id"], f'{p["id"]} · {p["vcpu"]} CPU · {p["ramMb"]} MB · {p["diskGb"]} GB'
                                    + (" · فقط IPv6" if p.get("ipv6Only") else "")) for p in catalog["plans"]]
        plan = next(p for p in catalog["plans"] if p["id"] == form["plan"])
        if "region" not in form:
            return "region", "شهر", [(r["id"], r["city"]) for r in catalog["regions"] if r["id"] in plan["regions"]]
        if "os" not in form:
            families = plan.get("osFamilies")  # null means no family restriction
            return "os", "سیستم‌عامل", [(o["id"], o["name"]) for o in catalog["os"]
                                         if families is None or o["family"] in families]
        return "hours", "مدت", [(h, f"{h} ساعت") for h in catalog["periodsHours"]]
    except (TypeError, KeyError, StopIteration):
        raise APIError("فهرست پلن‌ها معتبر نیست.") from None


def store_purchase(db, cipher, uid, result):
    token, remote = result.get("token"), result.get("orderId")
    if not isinstance(token, str) or not token.startswith("nx_") or not isinstance(remote, str) or not remote:
        raise APIError("پاسخ خرید ناقص است. خرید را تکرار نکن و تراکنش را با پشتیبانی بررسی کن.")
    with db:
        key = db.execute("INSERT INTO nanvps_orders(user_id,remote,name,ip,token) VALUES(?,?,?,'',?)",
                         (uid, remote, remote[:36], cipher.encrypt(token.encode()))).lastrowid
        db.execute("INSERT INTO nanvps_pending VALUES(?,0,0)", (key,))
    return key


TOPUP_STATUS = {
    "waiting": "منتظر پرداخت", "paid": "پرداخت دریافت شد، در انتظار شارژ",
    "fulfilling": "در حال ثبت اعتبار", "fulfilled": "✅ شارژ موفق",
    "fulfill-error": "⚠️ خطا در ثبت اعتبار؛ دوباره پرداخت نکن و با پشتیبانی تماس بگیر.",
    "failed": "پرداخت ناموفق", "expired": "فاکتور منقضی شده",
}


def invoice_text(data, ticker, requested):
    from urllib.parse import urlsplit
    payment = data.get("payment") or {}
    if not isinstance(payment, dict) or payment.get("kind", "topup") != "topup":
        raise APIError("پاسخ فاکتور معتبر نیست.")
    status = payment.get("status", "unknown")
    rows = [f"💳 NanVPS · {ticker}", TOPUP_STATUS.get(status, "وضعیت نامشخص"),
            f"درخواست شارژ: {requested} دلار"]
    for key, title in (("invoiceUsd", "مبلغ فاکتور"), ("creditUsd", "اعتبار شارژ"),
                       ("balanceUsd", "موجودی حساب")):
        value = (data if key == "balanceUsd" else payment).get(key)
        if value is not None:
            rows.append(f"{title}: {amount(value)} دلار")
    if status == "waiting":
        if payment.get("depositDetectedAt"):
            rows.append("واریز شناسایی شد. دوباره پرداخت نکن.")
            return status, "\n".join(rows)
        expiry = payment.get("expireAt")
        if expiry:
            try:
                dt = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    raise ValueError
                if dt <= datetime.now(timezone.utc):
                    return status, "\n".join(rows[0:1] + ["مهلت پرداخت گذشت. وجه نفرست."])
                rows.append(dt.astimezone(ZoneInfo("Asia/Tehran")).strftime("مهلت تهران: %Y-%m-%d %H:%M"))
            except (AttributeError, ValueError):
                raise APIError("مهلت پرداخت نامعتبر است.") from None
        if payment.get("payinCurrency") not in (None, ticker):
            raise APIError("ارز فاکتور مطابقت ندارد. پرداخت نکن.")
        address, value = payment.get("payinAddress"), payment.get("payinAmount")
        link = payment.get("paymentLink")
        details_start = len(rows)
        if expiry and address and value and amount(value) > 0 and payment.get("payinCurrency") == ticker:
            rows.extend([f"مقدار دقیق: {amount(value):f} {ticker}", f"آدرس: {address}"])
        if isinstance(link, str) and re.fullmatch(r"https://[A-Za-z0-9.-]+/\S+", link):
            host = urlsplit(link).hostname or ""
            if any(host == site or host.endswith("." + site) for site in ("nanswap.com", "nanvps.com")):
                rows.append(link)
        if len(rows) == details_start:
            rows.append("جزئیات پرداخت کامل نیست. فعلاً وجه نفرست و «بررسی پرداخت» را بزن.")
            return status, "\n".join(rows)
        rows.append("قبل از انتقال، مبلغ نهایی، شبکه و مهلت فاکتور را بررسی کن. پرداخت از کیف پول خودت انجام می‌شود.")
    return status, "\n".join(rows)
