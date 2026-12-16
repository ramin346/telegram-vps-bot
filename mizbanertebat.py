"""Mizban Ertebat Cloud API authentication."""

import httpx

API_BASE = "https://cloud.mizbanertebat.com/api/v1"


class APIError(Exception):
    pass


async def _get(token, path):
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            response = await client.get(f"{API_BASE}/{path}", headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json",
            })
    except httpx.RequestError:
        raise APIError("ارتباط با API میزبان ارتباط برقرار نشد.") from None
    if response.status_code in {401, 403}:
        raise APIError(f"میزبان ارتباط کلید API را نپذیرفت (HTTP {response.status_code}).")
    if response.status_code == 429:
        raise APIError("محدودیت درخواست API میزبان ارتباط فعال شده. کمی بعد دوباره امتحان کن.")
    if not response.is_success:
        raise APIError(f"API میزبان ارتباط خطای HTTP {response.status_code} داد.")
    try:
        data = response.json()
    except ValueError:
        raise APIError("پاسخ API میزبان ارتباط JSON معتبر نبود.") from None
    return data


async def check_token(token):
    data = await _get(token, "me")
    if not isinstance(data, dict) or not data or data.get("error") or data.get("success") is False:
        raise APIError("API میزبان ارتباط اطلاعات حساب را تأیید نکرد.")


async def servers(token):
    data = await _get(token, "servers")
    if isinstance(data, dict):
        if data.get("error") or data.get("success") is False:
            raise APIError()
        data = data.get("servers", data.get("data"))
        if isinstance(data, dict):
            data = data.get("servers")
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise APIError()
    return data
