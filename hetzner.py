from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from math import ceil

import httpx

BASE_URL = "https://api.hetzner.cloud/v1"
POWER = {"poweron": "روشن کردن", "shutdown": "خاموش کردن", "reboot": "ری‌استارت"}


class APIError(Exception):
    def __init__(self, status=None):
        self.status = status
        super().__init__("Hetzner API request failed")


async def request(method, path, token, *, params=None, payload=None):
    try:
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=25, follow_redirects=False) as client:
            response = await client.request(
                method, path, headers={"Authorization": f"Bearer {token}"}, params=params, json=payload,
            )
        response.raise_for_status()
        if response.status_code == 204:
            return {}
        data = response.json()
    except httpx.HTTPStatusError as exc:
        raise APIError(exc.response.status_code) from None
    except (httpx.RequestError, ValueError):
        raise APIError() from None
    if not isinstance(data, dict):
        raise APIError()
    return data


async def catalog(token, resource, **filters):
    page = 1
    rows = []
    while page:
        result = await request("GET", f"/{resource}", token, params={**filters, "page": page, "per_page": 50})
        items = result.get(resource)
        if not isinstance(items, list):
            raise APIError()
        rows.extend(items)
        next_page = (result.get("meta") or {}).get("pagination", {}).get("next_page")
        if next_page is not None and (type(next_page) is not int or next_page <= page):
            raise APIError()
        page = next_page
    return rows


def plan_label(plan):
    def amount(field):
        value = plan.get(field)
        return f"{value:g}" if type(value) in (int, float) and value > 0 else "—"

    return f"{plan.get('name') or '—'} · {amount('cores')} vCPU · {amount('memory')} GB RAM"


def regional_price(plan, location):
    availability = plan.get("locations")
    if availability is not None and not any(
        row.get("name") == location and row.get("available")
        for row in availability
    ):
        return None
    if availability is None and plan.get("deprecated"):
        return None
    for price in plan.get("prices", []):
        if price.get("location") == location:
            hourly = (price.get("price_hourly") or {}).get("gross")
            monthly = (price.get("price_monthly") or {}).get("gross")
            if hourly is not None and monthly is not None:
                return hourly, monthly
    return None


async def server_details(token, instance_id):
    data = await request("GET", f"/servers/{int(instance_id)}", token)
    server = data.get("server")
    if not isinstance(server, dict) or server.get("id") != instance_id:
        raise APIError()
    return server


async def create(token, form):
    data = await request("POST", "/servers", token, payload={
        **form, "start_after_create": True, "public_net": {"enable_ipv4": True, "enable_ipv6": True},
    })
    if not isinstance(data.get("server"), dict) or type(data["server"].get("id")) is not int:
        raise APIError()
    return data


async def change_server(token, instance_id, operation):
    path = f"/servers/{int(instance_id)}"
    if operation == "delete":
        return await request("DELETE", path, token)
    if operation not in POWER:
        raise ValueError("Invalid Hetzner server operation")
    return await request("POST", f"{path}/actions/{operation}", token)


async def reset_root_password(token, instance_id):
    result = await request("POST", f"/servers/{int(instance_id)}/actions/reset_password", token)
    action = result.get("action")
    if not isinstance(action, dict) or type(action.get("id")) is not int:
        raise APIError()
    password = result.get("root_password")
    if action.get("status") != "error" and not (isinstance(password, str) and password):
        raise APIError()
    return action, password


async def action_status(token, action_id):
    result = await request("GET", f"/actions/{int(action_id)}", token)
    action = result.get("action")
    if not isinstance(action, dict) or action.get("id") != action_id:
        raise APIError()
    return action


async def floating_ip_details(token, ip_id):
    data = await request("GET", f"/floating_ips/{int(ip_id)}", token)
    result = data.get("floating_ip")
    if not isinstance(result, dict) or result.get("id") != ip_id:
        raise APIError()
    return result


async def create_floating_ip(token, ip_type, location):
    data = await request("POST", "/floating_ips", token, payload={
        "type": ip_type, "home_location": location,
    })
    result = data.get("floating_ip")
    if not isinstance(result, dict) or not result.get("ip"):
        raise APIError()
    return result


async def delete_floating_ip(token, ip_id):
    await request("DELETE", f"/floating_ips/{int(ip_id)}", token)


async def assign_floating_ip(token, ip_id, server_id):
    result = await request(
        "POST", f"/floating_ips/{int(ip_id)}/actions/assign", token,
        payload={"server": int(server_id)},
    )
    action = result.get("action")
    if not isinstance(action, dict) or type(action.get("id")) is not int:
        raise APIError()
    return action


async def unassign_floating_ip(token, ip_id):
    result = await request("POST", f"/floating_ips/{int(ip_id)}/actions/unassign", token)
    action = result.get("action")
    if not isinstance(action, dict) or type(action.get("id")) is not int:
        raise APIError()
    return action


def floating_ip_compatible(floating_ip, server, network_zones):
    home = floating_ip.get("home_location") or {}
    location = server.get("location") or (server.get("datacenter") or {}).get("location") or {}
    home_zone = home.get("network_zone") or network_zones.get(home.get("name"))
    server_zone = location.get("network_zone") or network_zones.get(location.get("name"))
    if home_zone and server_zone and home_zone != server_zone:
        return False
    public_net = server.get("public_net") or {}
    family = floating_ip["type"]
    return family not in public_net or bool(public_net[family])



LOCATION_CITIES = {
    "ash": "Ashburn",
    "ash1": "Ashburn",
    "fra": "Frankfurt",
    "fsn": "Falkenstein",
    "fsn1": "Falkenstein",
    "hel": "Helsinki",
    "hel1": "Helsinki",
    "hil": "Hillsboro",
    "hil1": "Hillsboro",
    "nbg": "Nuremberg",
    "nbg1": "Nuremberg",
    "sin": "Singapore",
    "sin1": "Singapore",
}


def location_label(code, city=None):
    if not code:
        return city or "—"
    city = city or LOCATION_CITIES.get(str(code).lower())
    return f"{city} · {code}" if city and city != code else str(code)


def traffic_report(servers):
    def total(field):
        values = [s.get(field) for s in servers]
        return sum(values) if all(type(v) is int and v >= 0 for v in values) else None

    def volume(value):
        if value is None:
            return "نامشخص"
        for unit, scale in (("TB", 10**12), ("GB", 10**9), ("MB", 10**6), ("KB", 1000)):
            if value >= scale:
                return f"{value / scale:,.2f} {unit}"
        return f"{value} B"

    incoming, outgoing, included = map(total, ("ingoing_traffic", "outgoing_traffic", "included_traffic"))
    lines = ["📊 ترافیک ماه جاری", f"📥 ورودی: {volume(incoming)}", f"📤 خروجی: {volume(outgoing)}",
             f"سهمیهٔ خروجی: {volume(included)}"]
    if outgoing is not None and included:
        lines.append(f"نسبت خروجی به سهمیه: {100 * outgoing / included:.1f}٪")
        if len(servers) == 1:
            label = "باقی‌مانده" if outgoing <= included else "بیش از سهمیه"
            lines.append(f"{label}: {volume(abs(included - outgoing))}")
    return "\n".join(lines)


def estimate(servers, pricing, now):
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    plans = {p["id"]: p for p in pricing.get("server_types", []) if isinstance(p, dict) and "id" in p}
    total, count = Decimal(0), 0
    for server in servers:
        location = server.get("location") or (server.get("datacenter") or {}).get("location") or {}
        try:
            plan = plans[server["server_type"]["id"]]
            rates = regional_price(plan, location["name"])
            if not rates:
                continue
            hourly, cap = map(Decimal, rates)
            created = datetime.fromisoformat(server["created"].replace("Z", "+00:00"))
            hours = ceil((now - max(created, start)).total_seconds() / 3600)
            if hours < 0 or not all(x.is_finite() and x >= 0 for x in (hourly, cap)):
                continue
            total += min(hourly * hours, cap)
            count += 1
        except (KeyError, ValueError, TypeError, AttributeError, InvalidOperation):
            continue
    if not count or not pricing.get("currency"):
        return "تعرفه برای برآورد هزینه در دسترس نیست."
    return (f"برآورد هزینهٔ پایه از اول ماه میلادی (UTC): {total:,.2f} {pricing['currency']}\n"
            f"محاسبه‌شده برای {count} از {len(servers)} سرور با پلن فعلی")


async def usage_report(token):
    servers = await catalog(token, "servers")
    if not servers:
        return "این پروژه در حال حاضر سروری ندارد."
    try:
        pricing = (await request("GET", "/pricing", token)).get("pricing")
    except APIError:
        pricing = None
    cost = estimate(servers, pricing if isinstance(pricing, dict) else {}, datetime.now(timezone.utc))
    return (f"تعداد سرورهای فعلی: {len(servers)}\n{traffic_report(servers)}\n\n💳 {cost}\n"
            "سهمیه‌ها جمع شده‌اند و مصرف هر سرور جدا حساب می‌شود.\n"
            "برآورد شامل سرورهای حذف‌شده، تغییر پلن، IP، بکاپ، دیسک اضافه، ترافیک مازاد و اعتبار حساب نیست. "
            "مبلغ قطعی را در پنل ببین.")
