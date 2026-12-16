"""Public Vibi pricing and key-scoped chat models."""
import re
import httpx

BASE = "https://api.vibi.top"
DEFAULT_MODEL = "claude-haiku-4-5-20251001"


async def catalog(client, key):
    response = await client.get(BASE + "/v1/models", headers={"Authorization": f"Bearer {key}"})
    response.raise_for_status()
    names = {row["id"] for row in response.json()["data"]
             if re.fullmatch(r"[a-zA-Z0-9._:/-]{1,120}", row["id"])
             and not re.search("audio|image|video|tts|embedding|omni|banana|vision|seedance|kling|suno|muse-", row["id"], re.I)}
    prices = {}
    try:
        # Never pass the private key to the public pricing endpoint.
        response = await client.get(BASE + "/api/pricing")
        response.raise_for_status()
        for item in response.json()["data"]:
            name = item["model_name"]
            if "openai" not in item.get("supported_endpoint_types", []):
                names.discard(name)
            elif name in names:
                prices[name] = item.get("group_model_pricing") or {}
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return sorted(names, key=lambda n: (n != DEFAULT_MODEL, n)), prices


def rates(groups):
    lines = []
    for group, plan in groups.items():
        if plan.get("billing_mode") != "ratio" or plan.get("quota_type") != 0:
            continue
        try:
            base = 2 * float(plan["model_ratio"]) * float(plan["group_ratio"])
            output = base * float(plan["completion_ratio"])
        except (KeyError, ValueError, TypeError):
            continue
        lines.append(f"{group} · ${base:g} / ${output:g}")
    return "\n".join(lines[:15]) or "تعرفهٔ ثابت در دسترس نیست یا محاسبه پلکانی است."
