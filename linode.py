import asyncio
from urllib.parse import quote

import httpx

BASE_URL = "https://api.linode.com/v4"
POWER = {"boot": "روشن کردن", "shutdown": "خاموش کردن", "reboot": "ری‌استارت"}


class APIError(Exception):
    def __init__(self, status=None):
        self.status = status
        super().__init__("Linode API request failed")


async def request(method, path, token=None, *, params=None, payload=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=25, follow_redirects=False) as client:
            response = await client.request(method, path, headers=headers, params=params, json=payload)
        response.raise_for_status()
        return None if response.status_code == 204 else response.json()
    except httpx.HTTPStatusError as exc:
        raise APIError(exc.response.status_code) from None
    except (httpx.RequestError, ValueError):
        raise APIError() from None


async def catalog(path, token=None):
    page = 1
    rows = []
    while True:
        result = await request("GET", path, token, params={"page": page, "page_size": 100})
        if not isinstance(result, dict) or not isinstance(result.get("data"), list):
            raise APIError()
        rows.extend(row for row in result["data"] if isinstance(row, dict))
        if page >= result.get("pages", 1):
            return rows
        page += 1


async def verify(token):
    await request("GET", "/linode/instances", token, params={"page_size": 25})


async def regions():
    return [row for row in await catalog("/regions") if row.get("status") == "ok" and "Linodes" in row.get("capabilities", [])]


async def available_types(region):
    availability, plans = await asyncio.gather(
        request("GET", "/regions/" + quote(region, safe="") + "/availability"),
        catalog("/linode/types"),
    )
    if not isinstance(availability, list):
        raise APIError()
    available = {row["plan"] for row in availability if row.get("available") and row.get("plan")}
    return [row for row in plans if row.get("id") in available and price(row, region)]


async def region_options(region):
    plans, images = await asyncio.gather(available_types(region), catalog("/images"))
    images = [
        row for row in images if row.get("id") and row.get("status") == "available"
        and not row.get("deprecated") and (not row.get("regions") or region in row["regions"])
    ]
    return plans, images


def price(plan, region):
    value = next((row for row in plan.get("region_prices", []) if row.get("id") == region), plan.get("price") or {})
    return value if all(isinstance(value.get(unit), (int, float)) for unit in ("hourly", "monthly")) else None


def instance_path(instance_id):
    return f"/linode/instances/{int(instance_id)}"


async def create(token, payload):
    result = await request("POST", "/linode/instances", token, payload=payload)
    if not isinstance(result, dict) or type(result.get("id")) is not int:
        raise APIError()
    return result


async def details(token, instance_id):
    return await request("GET", instance_path(instance_id), token)


async def set_power(token, instance_id, operation):
    if operation not in POWER:
        raise ValueError("Invalid Linode power operation")
    await request("POST", f"{instance_path(instance_id)}/{operation}", token)


async def delete_instance(token, instance_id):
    await request("DELETE", instance_path(instance_id), token)


async def resize(token, instance_id, plan_id):
    await request("POST", f"{instance_path(instance_id)}/resize", token, payload={
        "type": plan_id,
        "allow_auto_disk_resize": False,
    })


def dollars(value):
    try:
        return f"${float(value):,.2f}"
    except (ValueError, TypeError, OverflowError):
        return "نامشخص"


async def billing(token):
    account = await request("GET", "/account", token)
    if not isinstance(account, dict):
        raise APIError()
    lines = [
        f"ماندهٔ حساب: {dollars(account.get('balance'))}",
        f"صورتحساب تخمینی فعلی: {dollars(account.get('balance_uninvoiced'))}",
        "هزینهٔ انتقال داده در این تخمین لحاظ نشده است.",
        "",
        "🎁 اعتبارهای فعال و تریال",
    ]
    promotions = account.get("active_promotions")
    if not isinstance(promotions, list):
        lines.append("اطلاعات اعتبار در دسترس نیست.")
    elif not promotions:
        lines.append("لینود اعتبار فعالی گزارش نکرد.")
    else:
        for promotion in promotions:
            if not isinstance(promotion, dict):
                raise APIError()
            expiry = str(promotion.get("expire_dt") or "نامشخص")[:10]
            lines.extend([
                "",
                str(promotion.get("summary") or promotion.get("description") or "اعتبار فعال")[:150],
                f"اعتبار اولیه: {dollars(promotion.get('credit_amount'))}",
                f"باقی‌ماندهٔ کل: {dollars(promotion.get('credit_remaining'))}",
                f"باقی‌ماندهٔ این ماه: {dollars(promotion.get('this_month_credit_remaining'))}",
                f"تاریخ انقضا (UTC): {expiry}",
            ])
    return "\n".join(lines)
