"""ShelterCloud v1 VPS and wallet API."""
from decimal import Decimal
from urllib.parse import quote

import httpx

BASE = "https://cloud.sheltertm.com/api/v1"
POWER = {"start": "روشن کردن", "stop": "خاموش کردن", "restart": "ری‌استارت"}
HOURLY = "سرور ساعتی حتی در حالت خاموش تا زمان حذف هزینه دارد."


class APIError(Exception):
    pass


def init(db):
    db.execute("CREATE TABLE IF NOT EXISTS shelter_accounts(user_id INTEGER PRIMARY KEY, token BLOB NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS balance_levels(
        user_id INTEGER NOT NULL, provider TEXT NOT NULL, level INTEGER NOT NULL,
        PRIMARY KEY(user_id,provider))""")
    db.execute("""CREATE TABLE IF NOT EXISTS shelter_orders(
        user_id INTEGER NOT NULL, request_id TEXT PRIMARY KEY, hostname TEXT NOT NULL, created INTEGER NOT NULL)""")


async def request(token, path, *, params=None, body=None, purchase=None):
    headers = {"Authorization": "Bearer " + token}
    if purchase:
        headers["Idempotency-Key"] = purchase
    try:
        async with httpx.AsyncClient(timeout=25, follow_redirects=False) as client:
            response = await client.request("GET" if body is None else "POST", BASE + path,
                                            params=params, headers=headers, json=body)
        data = response.json()
    except (ValueError, httpx.HTTPError):
        raise APIError("پاسخ شلتر دریافت نشد. قبل از تکرار عملیات فهرست سرورها را بررسی کن.") from None
    if not response.is_success:
        code = data.get("code") if isinstance(data, dict) else None
        raise APIError({
            "API_KEY_READ_ONLY": "این کلید فقط دسترسی خواندن دارد.",
            "INSUFFICIENT_BALANCE": "موجودی کافی نیست. پیش از خرید مجدد، فاکتورهای معلق پنل را بررسی کن.",
            "SOLD_OUT": "ظرفیت پلن تمام شده است.",
            "HOURLY_LOCKED": "مهلت قفل حذف سرور ساعتی هنوز تمام نشده است.",
            "BUSY": "عملیات قبلی هنوز تمام نشده است.",
        }.get(code, "کلید و IP خروجی ربات در فهرست مجاز را بررسی کن." if response.status_code in (401,403)
              else f"درخواست شلتر پذیرفته نشد (HTTP {response.status_code})."))
    return data


def path(value):
    if not isinstance(value, str) or value in ("", ".", ".."):
        raise APIError("شناسه شلتر معتبر نیست.")
    return quote(value, safe="")


def toman(value):
    return Decimal(str(value)) / 10


async def balance(token):
    return toman((await request(token, "/wallet"))["balanceIrr"])


async def servers(token):
    rows = []
    page = 1
    while True:
        data = await request(token, "/servers", params={"page":page,"take":100})
        rows.extend(data["items"])
        if not data["items"] or len(rows) >= data["total"]:
            return rows
        page += 1


def specs(row):
    s = row["specs"]
    return f'{s["cores"]} CPU · {s["ramMb"]} MB RAM · {s["diskGb"]} GB'


async def plans(token, hourly):
    data = await request(token, "/plans/hourly" if hourly else "/plans")
    rows = data["plans"] if hourly else data
    return [(p["slug"], f'{p["name"]} · {specs(p)}') for p in rows if not p["soldOut"]]


async def plan(token, hourly, slug):
    data = await request(token, ("/plans/hourly/" if hourly else "/plans/") + path(slug))
    if data.get("soldOut"):
        raise APIError("ظرفیت پلن تمام شده است.")
    prices = [(0, data["hourTotalIrr"])] if hourly else [(p["months"],p["totalIrr"]) for p in data["prices"]]
    return prices, [(os["id"],os["name"]) for os in data["os"]]
