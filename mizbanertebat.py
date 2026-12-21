"""Mizban Ertebat Cloud API."""

import re
from decimal import Decimal
from html import escape

import httpx

API_BASE = "https://cloud.mizbanertebat.com/api/v1"


class APIError(Exception):
    pass


async def _request(token, path, method="GET", payload=None):
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            response = await client.request(method, f"{API_BASE}/{path}", json=payload, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json",
            })
    except httpx.RequestError:
        if method == "POST":
            raise APIError("نتیجه نامشخص است. پیش از تکرار، فهرست سرورها را بررسی کن.") from None
        raise APIError("ارتباط با API میزبان ارتباط برقرار نشد.") from None
    if response.status_code in {401, 403}:
        raise APIError(f"میزبان ارتباط کلید API را نپذیرفت (HTTP {response.status_code}).")
    if response.status_code == 429:
        raise APIError("محدودیت درخواست API میزبان ارتباط فعال شده. کمی بعد دوباره امتحان کن.")
    if not response.is_success:
        raise APIError(f"API میزبان ارتباط خطای HTTP {response.status_code} داد.")
    if method == "POST" and not response.content:
        return {}
    try:
        data = response.json()
    except ValueError:
        raise APIError("پاسخ API میزبان ارتباط JSON معتبر نبود.") from None
    if isinstance(data, dict) and (data.get("error") or data.get("success") is False):
        raise APIError("درخواست توسط میزبان ارتباط پذیرفته نشد.")
    return data


async def _get(token, path):
    return await _request(token, path)


async def check_token(token):
    data = await _get(token, "me")
    if not isinstance(data, dict) or not data or data.get("error") or data.get("success") is False:
        raise APIError("API میزبان ارتباط اطلاعات حساب را تأیید نکرد.")


ACTIONS = {"start": "روشن کردن", "stop": "خاموش کردن", "reboot": "ری‌استارت", "delete": "حذف سرور"}


def unpack(data, *keys):
    for _ in range(5):
        if not isinstance(data, dict):
            break
        child = next((data[k] for k in (*keys, "data", "result") if isinstance(data.get(k), (dict, list))), None)
        if child is None:
            break
        data = child
    return data


async def collection(token, kind):
    data = unpack(await _get(token, kind), kind, "items")
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise APIError("ساختار فهرست دریافتی از میزبان ارتباط شناخته نشد.")
    return data


async def servers(token):
    return await collection(token, "servers")


def field(row, *names, default="—"):
    for name in names:
        value = row.get(name)
        if isinstance(value, dict):
            value = field(value, "name", "title", "amount", "balance", "address", "ip", default="")
        if type(value) in (int, float, str) and str(value).strip():
            return str(value).strip()[:120]
    return default


async def account_data(token):
    raw = await _get(token, "me")
    root = unpack(raw)
    if not isinstance(root, dict):
        raise APIError("اطلاعات حساب قابل خواندن نیست.")
    profile = unpack(root, "user", "account", "profile")
    if not isinstance(profile, dict):
        profile = {}
    row = {**raw, **root, **profile}
    amount = field(row, "balance", "balance_toman", "balance_irr", "wallet_balance", "credit", "wallet", "balance_formatted",
                   default="در پاسخ API موجود نیست")
    unit = field(row, "currency", "currency_code", "unit", default="")
    if not unit and "balance" not in row:
        unit = "تومان" if "balance_toman" in row else "ریال" if "balance_irr" in row else ""
    if not unit and isinstance(row.get("wallet"),dict):
        unit = field(row["wallet"], "currency", "unit", default="")
    return row, amount, unit


async def balance(token):
    _, raw, unit = await account_data(token)
    text = raw.replace(",", "").replace("٬", "").replace("٫", ".").strip()
    for suffix in ("تومان", "تومن", "ریال", "IRR", "IRT"):
        if text.endswith(suffix):
            unit, text = suffix, text[:-len(suffix)].strip()
            break
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        raise APIError("موجودی عددی دریافت نشد.")
    if unit.upper() in ("IRR", "ریال", "ريال", "RIAL"):
        return Decimal(text) / 10
    if unit.upper() in ("", "IRT", "تومان", "تومن", "TOMAN", "TOMANS"):
        return Decimal(text)
    raise APIError("واحد موجودی شناخته نشد.")


async def account(token):
    row, amount, unit = await account_data(token)
    return f"👤 {field(row,'name','full_name','username','email',default='میزبان ارتباط')}\n💰 موجودی: {amount} {unit}".strip()


def identifier(row, kind="server"):
    value = field(row, "id", kind+"_id", "uuid")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", value):
        raise APIError("شناسه معتبر در پاسخ میزبان ارتباط وجود ندارد.")
    return value


def address(row):
    return field(row, "ip", "ipv4", "ip_address", "main_ip", "public_ip", "public_ipv4", "ipv6", default="")


def label(row):
    return field(row, "name", "hostname", "title", "label", "id", "server_id")


def describe(row):
    lines = [f"🖥 {escape(label(row))}", f"IP: <code>{escape(address(row) or '—')}</code>"]
    for title, keys in (("وضعیت", ("status","state")), ("پلن", ("plan","plan_name")),
                        ("سیستم‌عامل", ("image","os","image_name")), ("پردازنده", ("cpu","vcpu","cores")),
                        ("رم", ("ram","memory","ram_mb")), ("دیسک", ("disk","storage","disk_gb")),
                        ("انقضا", ("expires_at","expire_at","expiry_date"))):
        value = field(row,*keys,default="")
        if value:
            lines.append(f"{title}: {escape(value)}")
    return "\n".join(lines)


async def detail(token, key):
    data = unpack(await _get(token, f"servers/{key}"), "server")
    if not isinstance(data, dict) or not data or ("id" in data and identifier(data) != key):
        raise APIError("جزئیات سرور قابل تأیید نیست.")
    return data


async def operate(token, key, action):
    if action not in ACTIONS:
        raise APIError("عملیات ناشناخته است.")
    await _request(token, f"servers/{key}/{action}", "POST")


async def create(token, name, plan, image):
    def numeric(value):
        return int(value) if value.isdecimal() else value
    await _request(token, "servers", "POST", {"name":name, "plan_id":numeric(plan), "image_id":numeric(image)})
