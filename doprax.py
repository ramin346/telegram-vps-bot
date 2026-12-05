"""Doprax API adapter."""

import asyncio
from uuid import UUID

import httpx

from cloud_saved import public_address

BASE = "https://www.doprax.com"
OPERATIONS = {"start": "روشن‌کردن", "stop": "خاموش‌کردن", "reboot": "راه‌اندازی مجدد", "delete": "حذف دائمی"}


class APIError(Exception):
    pass


def service_id(value):
    try:
        return str(UUID(str(value)))
    except ValueError:
        raise APIError("شناسهٔ سرور در پاسخ Doprax معتبر نبود.") from None


async def request(token, method, path, *, params=None, payload=None):
    try:
        async with httpx.AsyncClient(base_url=BASE, timeout=20, follow_redirects=False) as client:
            response = await client.request(method, path, params=params, json=payload,
                                            headers={"X-API-Key": token, "Accept": "application/json"})
    except httpx.RequestError:
        raise APIError("ارتباط با Doprax برقرار نشد. اگر درخواست تغییر بود، ابتدا وضعیت سرور را بررسی کن.") from None
    if response.status_code in {401, 403}:
        raise APIError("کلید API در Doprax پذیرفته نشد.")
    if response.status_code == 429:
        wait = response.headers.get("Retry-After", "")
        suffix = f" پس از {wait} ثانیه دوباره امتحان کن." if wait.isascii() and wait.isdecimal() and len(wait) < 6 else ""
        raise APIError("درخواست‌های Doprax بیش از حد سریع ارسال شدند." + suffix)
    try:
        data = response.json()
    except ValueError:
        raise APIError(f"پاسخ Doprax معتبر نبود (HTTP {response.status_code}).") from None
    if not response.is_success or not isinstance(data, dict) or data.get("success") is not True:
        raise APIError(f"درخواست Doprax تأیید نشد (HTTP {response.status_code}).")
    return data


async def balance(token):
    result = (await request(token, "GET", "/api/v2/finance/available-balance/")).get("data")
    if (not isinstance(result, dict) or type(result.get("available_balance_cents")) is not int
            or not isinstance(result.get("currency"), str)):
        raise APIError("پاسخ موجودی Doprax معتبر نبود.")
    return result


async def plans(token):
    rows = (await request(token, "GET", "/api/v3/catalogue/plans/",
                          params={"service_type": "vm", "provider": "provm"})).get("data")
    if not isinstance(rows, list):
        raise APIError("فهرست پلن‌های Doprax معتبر نبود.")
    return [row for row in rows if isinstance(row, dict) and row.get("plan") and row.get("locations")]


async def instances(token, page):
    result = await request(token, "GET", "/api/v2/services/instances/list/", params={
        "service_type": "vm", "page": page, "page_size": 8,
    })
    entries = result.get("data")
    if isinstance(entries, dict):
        entries = next((entries[key] for key in ("items", "results", "services", "instances")
                        if isinstance(entries.get(key), list)), None)
    if not isinstance(entries, list):
        raise APIError("فهرست سرورهای Doprax قابل خواندن نبود.")
    async def summarize(entry):
        item = entry.get("service", entry)
        instance = service_id(item.get("service_id"))
        net = entry.get("access") or item.get("access") or {}
        address = public_address([net.get("public_ipv4"), net.get("public_ipv6"),
                                  item.get("public_ipv4"), item.get("public_ipv6")])
        if not address:
            try:
                net = (await details(token, instance)).get("access") or {}
            except APIError:
                net = {}
            address = public_address([net.get("public_ipv4"), net.get("public_ipv6")])
        return (instance, str(item.get("name") or instance), str(item.get("status") or "—"), address)

    rows = await asyncio.gather(*(summarize(entry) for entry in entries))
    meta = result.get("meta") or {}
    return rows, bool(meta.get("has_next") or (meta.get("pagination") or {}).get("next")
                      or (result.get("pagination") or {}).get("next"))


async def details(token, instance):
    result = (await request(token, "GET", f"/api/v2/services/instances/{service_id(instance)}/")).get("data")
    if not isinstance(result, dict) or not isinstance(result.get("service"), dict):
        raise APIError("جزئیات سرور Doprax قابل خواندن نبود.")
    return result


async def access(token, vm_code):
    data = (await request(token, "GET", f"/api/v2/vms/{service_id(vm_code)}/actions/access/")).get("data")
    if not isinstance(data, dict):
        raise APIError("اطلاعات ورود سرور هنوز در دسترس نیست.")
    return data


async def create(token, form, request_id):
    return await request(token, "POST", "/api/v3/services/", payload={
        "service_type": "vm", "plan": form["plan"], "location": form["location"],
        "os": "ubuntu_24_04", "name": form["name"], "idempotency_key": request_id,
    })


async def operation(token, instance, action, request_id):
    if action not in OPERATIONS:
        raise ValueError("Invalid Doprax operation")
    return await request(token, "POST", f"/api/v2/services/instances/{service_id(instance)}/operations/", payload={
        "action": action, "idempotency_key": request_id,
    })
