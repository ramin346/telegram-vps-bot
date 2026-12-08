"""Gcore CDN resource creation via the official API."""

from datetime import datetime, timezone
from ipaddress import ip_address
import re
from urllib.parse import quote, urlsplit

import httpx

from cloudflare import domain

ORIGIN_PORT = 2020
SHARED_DOMAIN = "gcorecdn.com"
BASE_URL = "https://api.gcore.com"


class APIError(Exception):
    pass


def origin(value):
    try:
        address = ip_address(value)
    except ValueError:
        return hostname(value)
    if not address.is_global or address.is_multicast or "%" in value:
        raise ValueError("Origin must have a public address")
    return f"[{address}]" if address.version == 6 else str(address)


def hostname(value):
    name = domain(value)
    if "." not in name or name.rsplit(".", 1)[1].isdigit():
        raise ValueError("Expected a hostname")
    return name


def shared_hostname(label):
    label = label.lower()
    if label.startswith("xn--") or not re.fullmatch(r"[a-z0-9][a-z0-9-]{3,61}[a-z0-9]", label):
        raise ValueError("Invalid Gcore domain label")
    return f"{label}.{SHARED_DOMAIN}"


async def request(token, method, path, *, payload=None, params=None, allow_list=False):
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=25, follow_redirects=False) as client:
            response = await client.request(method, path, headers={
                "Authorization": f"apikey {token}", "Accept": "application/json",
            }, json=payload, params=params)
    except httpx.RequestError:
        raise APIError("ارتباط با API جیکور کامل نشد. اگر ساخت را تأیید کردی، وضعیت را در پنل جیکور بررسی کن.") from None
    status = response.status_code
    if status == 204:
        return {}
    if status in {401, 403}:
        raise APIError(f"جیکور دسترسی را نپذیرفت. مجوز CDN حساب را بررسی کن. (HTTP {status})")
    if not response.is_success:
        raise APIError(f"جیکور درخواست را نپذیرفت (HTTP {status}). جزئیات را در پنل جیکور بررسی کن.")
    try:
        result = response.json()
    except ValueError:
        result = None
    if not isinstance(result, dict) and not (allow_list and isinstance(result, list)):
        raise APIError("پاسخ جیکور قابل خواندن نبود.")
    return result


async def account(token):
    return await request(token, "GET", "/cdn/clients/me")


async def create_host(token, host, source, protocol):
    result = await request(token, "POST", "/cdn/resources", payload={
        "cname": host, "origin": f"{source}:{ORIGIN_PORT}", "originProtocol": protocol,
        "active": True, "sslEnabled": True, "options": {"edge_cache_settings": {"enabled": True, "value": "0s"}},
    })
    if not result.get("id") or not result.get("cname"):
        raise APIError("پاسخ ساخت ناقص بود. قبل از تلاش دوباره، فهرست منابع CDN جیکور را بررسی کن.")
    return result



async def resources(token):
    resources_by_id = {}
    offset = 0
    while True:
        response = await request(token, "GET", "/cdn/resources",
                                 params={"limit": 50, "offset": offset}, allow_list=True)
        rows = response.get("results") if isinstance(response, dict) else response
        if not isinstance(rows, list) or any(not isinstance(row, dict) or "id" not in row for row in rows):
            raise APIError("فهرست هاست‌های جیکور قابل خواندن نبود.")
        old_count = len(resources_by_id)
        resources_by_id.update((str(row["id"]), row) for row in rows)
        if not rows or (not response.get("next") if isinstance(response, dict) else len(rows) < 50):
            return list(resources_by_id.values())
        if len(resources_by_id) == old_count:
            raise APIError("صفحه‌بندی فهرست هاست‌های جیکور کامل نشد.")
        offset += len(rows)


async def resource_names(token):
    return {str(row["id"]): str(row.get("cname") or row["id"]) for row in await resources(token)}


async def origin_sources(token, group_id):
    path = "/cdn/origin_groups/" + quote(str(group_id), safe="")
    group = await request(token, "GET", path)
    return [row["source"] for row in group.get("sources") or []
            if isinstance(row, dict) and isinstance(row.get("source"), str)
            and row.get("origin_type") in {None, "host"}]


def source_hostname(source):
    try:
        return str(ip_address(source))
    except ValueError:
        try:
            parsed = urlsplit("//" + source)
            return parsed.hostname if parsed.username is None else None
        except ValueError:
            return None


async def monthly_usage(token):
    end = datetime.now(timezone.utc)
    start = end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    data = await request(token, "GET", "/cdn/statistics/aggregate/stats", params={
        "service": "CDN", "from": start.isoformat(timespec="seconds"), "to": end.isoformat(timespec="seconds"),
        "group_by": "resource", "metrics": "total_bytes",
    })
    groups = data.get("resource", {}) if data else {}
    if not isinstance(groups, dict) or (data and "resource" not in data):
        raise APIError("آمار منابع CDN در پاسخ جیکور قابل خواندن نبود.")
    usage = {}
    for resource_id, row in groups.items():
        metrics = row.get("metrics") if isinstance(row, dict) else None
        traffic = metrics.get("total_bytes") if isinstance(metrics, dict) else None
        if type(traffic) is not int or traffic < 0:
            raise APIError("مقدار مصرف برگشتی از جیکور معتبر نبود.")
        usage[str(resource_id)] = traffic
    return start, usage
