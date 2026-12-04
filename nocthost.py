"""NoctHost REST API."""

from urllib.parse import quote

import httpx

BASE = "https://api.nocthost.com/v1"
OPERATIONS = {"start": "روشن‌کردن", "stop": "خاموش‌کردن", "reboot": "راه‌اندازی مجدد", "delete": "حذف"}
WINDOWS = {2514: "Windows Server 2025", 501: "Windows Server 2022", 371: "Windows Server 2019"}
LINUX = {
    2284: ("Ubuntu 24.04 LTS", None),
    1743: ("Ubuntu 22.04 LTS", None),
    2760: ("Ubuntu 26.04 LTS", {"vultr", "cherry"}),
    2625: ("Debian 13", {"vultr", "cherry"}),
    2136: ("Debian 12", {"vultr", "hetzner", "ovh", "linode", "cherry"}),
    477: ("Debian 11", {"vultr", "hetzner", "ovh", "linode"}),
    1868: ("AlmaLinux 9", {"vultr", "hetzner", "ovh", "linode", "digitalocean"}),
}


class APIError(Exception):
    pass


async def request(token, method, path, *, body=None, params=None, request_id=None):
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if request_id:
        headers["Idempotency-Key"] = request_id
    try:
        async with httpx.AsyncClient(timeout=25) as client:
            response = await client.request(method, BASE + path, headers=headers, json=body, params=params)
    except httpx.RequestError as exc:
        raise APIError("پاسخ NoctHost دریافت نشد. وضعیت درخواست را در فهرست بررسی کن.") from exc
    if response.status_code == 204:
        return {}
    try:
        result = response.json()
    except ValueError:
        result = {}
    if not isinstance(result, dict):
        result = {}
    if not response.is_success:
        status = response.status_code
        scope = result.get("requiredScope")
        if scope in {"read", "deploy", "destroy", "billing"}:
            raise APIError(f"کلید API به دسترسی {scope} نیاز دارد.")
        reason = {
            401: "کلید API پذیرفته نشد.",
            402: "موجودی برای این سفارش کافی نیست.",
            403: "این عملیات برای حساب یا کلید API مجاز نیست.",
            409: "درخواست در حال اجراست یا وضعیت سفارش تغییر کرده است.",
            429: "تعداد درخواست‌ها زیاد است. کمی بعد دوباره تلاش کن.",
        }.get(status, "NoctHost درخواست را نپذیرفت.")
        raise APIError(f"{reason} (HTTP {status})")
    if not result:
        raise APIError("پاسخ NoctHost ناقص بود. وضعیت درخواست را در فهرست بررسی کن.")
    return result


def item_path(collection, item):
    return f"/{collection}/{quote(str(item), safe='')}"


def images(provider, plan, offer):
    if plan.startswith("win-"):
        return list(WINDOWS.items())
    if provider == "ovh" and offer.get("kind") == "gpu":
        return [(2284, "Ubuntu 24.04 + NVIDIA")]
    if provider == "ovh" and plan.startswith("bm-"):
        return [(key, LINUX[key][0]) for key in (2284, 1743, 2136, 477)]
    rows = [(key, name) for key, (name, providers) in LINUX.items() if not providers or provider in providers]
    if provider == "vultr" and float(offer.get("ramGb") or 0) >= 4:
        rows.extend(WINDOWS.items())
    return rows



def can_change_root_password(server):
    if str(server.get("accessType") or "").lower() == "rdp":
        return False
    status = str(server.get("status") or "").upper()
    provider = str(server.get("provider") or "").lower()
    return status == "ACTIVE" or (provider == "linode" and status == "STOPPED")
