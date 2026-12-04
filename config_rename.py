"""Rename share links while preserving their connection settings."""

import base64
import binascii
import json
from urllib.parse import quote

FRAGMENT_SCHEMES = {"vless", "trojan", "ss", "hysteria", "hysteria2", "hy2", "tuic", "socks", "socks5", "wireguard"}


def rename(link, name):
    scheme, separator, body = link.partition("://")
    base, _, _ = body.partition("#")
    if not separator or not base or any(char.isspace() for char in link):
        raise ValueError("Invalid share link")
    scheme = scheme.lower()
    if scheme == "vmess" and "@" not in base:
        try:
            raw = base64.b64decode(base + "=" * (-len(base) % 4), altchars=b"-_", validate=True)
            data = json.loads(raw)
        except (binascii.Error, ValueError, UnicodeError, RecursionError):
            raise ValueError("Invalid VMess link") from None
        if not isinstance(data, dict) or not data.get("add") or not data.get("id"):
            raise ValueError("Invalid VMess payload")
        data["ps"] = name
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        return f"vmess://{base64.b64encode(raw).decode()}"
    if scheme not in FRAGMENT_SCHEMES and scheme != "vmess":
        raise ValueError("Unsupported share link")
    return f"{link.split('#', 1)[0]}#{quote(name, safe='')}"
