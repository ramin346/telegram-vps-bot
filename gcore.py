"""Gcore CDN resource creation via the official API."""

from ipaddress import ip_address
import re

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


async def request(token, method, path, *, payload=None):
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=25, follow_redirects=False) as client:
            response = await client.request(method, path, headers={
                "Authorization": f"apikey {token}", "Accept": "application/json",
            }, json=payload)
    except httpx.RequestError:
        raise APIError("ارتباط با API جیکور کامل نشد. اگر ساخت را تأیید کردی، وضعیت را در پنل جیکور بررسی کن.") from None
    status = response.status_code
    if status in {401, 403}:
        raise APIError(f"جیکور دسترسی را نپذیرفت. مجوز CDN حساب را بررسی کن. (HTTP {status})")
    if not response.is_success:
        raise APIError(f"جیکور درخواست را نپذیرفت (HTTP {status}). جزئیات را در پنل جیکور بررسی کن.")
    try:
        result = response.json()
    except ValueError:
        result = None
    if not isinstance(result, dict):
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
