"""Cloudflare DNS changes staged for a PasarGuard installation."""
from ipaddress import ip_address
import secrets

import cloudflare
from pasarguard import PanelError


def kind(address):
    return "A" if ip_address(address).version == 4 else "AAAA"


def available_name(zone, records):
    used = {r["name"].lower().rstrip(".") for r in records}
    names = [f"web{i}.{zone}" for i in range(100, 1000) if f"web{i}.{zone}" not in used]
    if not names:
        raise PanelError("همهٔ نام‌های web100 تا web999 در این دامنه استفاده شده‌اند.")
    return cloudflare.domain(secrets.choice(names))


def candidates(records, zone, address):
    matches = []
    for row in records:
        if row.get("type") != kind(address) or not cloudflare.is_subdomain(row["name"], zone):
            continue
        try:
            name = cloudflare.domain(row["name"])
            old = str(ip_address(row["content"]))
        except ValueError:
            continue
        matches.append((dict(id=row["id"], name=name, old=old, proxied=bool(row.get("proxied"))),
                        f"{name} · {old}"))
    return sorted(matches, key=lambda item: item[0]["name"])


def existing_host(hosts, name, inbound):
    other_inbound = False
    for host in hosts:
        addresses = host.get("address") or []
        if isinstance(addresses, str):
            addresses = [addresses]
        if any(str(a).lower().rstrip(".") == name for a in addresses):
            if host.get("inbound_tag") == inbound:
                return host
            other_inbound = True
    if other_inbound:
        raise PanelError("این ساب‌دامنه در اینباند دیگری ثبت شده. ابتدا اینباند Host را بررسی کن.")
    return None


async def apply(token, plan, ip, *, retry=False, preview=False):
    path = cloudflare.records_path(plan["zone_id"])
    name, record_id = plan["name"], plan.get("id")
    rows = await cloudflare.collection(path, token, 100, name=name)
    rows = [r for r in rows if r["name"].lower().rstrip(".") == name]
    same = [r for r in rows if r["type"] == kind(ip)]
    if record_id:
        if len(same) != 1 or same[0]["id"] != record_id:
            raise PanelError("رکورد تغییر کرده یا این نام چند IP هم‌نوع دارد. DNS را بررسی کن.")
        current = same[0]
        if bool(current.get("proxied")) != plan["proxied"]:
            raise PanelError("وضعیت پروکسی تغییر کرده است. DNS را بررسی کن.")
        if ip_address(current["content"]) == ip_address(ip):
            return record_id
        if ip_address(current["content"]) != ip_address(plan["old"]):
            raise PanelError("IP رکورد پس از انتخاب تغییر کرده است. تغییری در DNS ندادم.")
        if preview:
            return None
        result = await cloudflare.request("PATCH", cloudflare.records_path(plan["zone_id"], record_id),
                                          token, payload={"content": ip})
    else:
        if rows:
            if (retry and len(rows) == len(same) == 1 and not same[0].get("proxied")
                    and ip_address(same[0]["content"]) == ip_address(ip)):
                return same[0]["id"]
            raise PanelError("نام انتخاب‌شده دیگر آزاد نیست. نام دیگری انتخاب کن.")
        if preview:
            return None
        result = await cloudflare.request("POST", path, token, payload={
            "name": name, "content": ip, "type": kind(ip), "ttl": 1, "proxied": False,
        })
    row = result.get("result") or {}
    if (not row.get("id") or (record_id and row["id"] != record_id)
            or row.get("name", "").lower().rstrip(".") != name or row.get("type") != kind(ip)
            or ip_address(row.get("content", "")) != ip_address(ip)
            or bool(row.get("proxied")) != plan.get("proxied", False)):
        raise cloudflare.APIError()
    return row["id"]
