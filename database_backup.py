import base64
from ipaddress import ip_address
import json
import os

import dns_rotation
import host_checks
import host_monitor
import license_codes
import replacement

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"TVPS-BACKUP-1\n"
MAX_SIZE = 8 * 1024 * 1024
SUFFIX = ".tvps"
# s = encrypted text at rest, i = integer, t = text, ? = nullable
TABLES = {
    "bot_preferences": (("id", "i"), ("theme", "t"), ("nightly", "i")),
    "menu_sticker": (("id", "i"), ("file_id", "t")),
    "menu_settings": (("id", "i"), ("stickers", "i")),
    "ai_keys": (("uid","i"), ("provider","t"), ("model","t"), ("secret","s")),
    "ai_settings": (("uid","i"), ("slot","n"), ("data","t")),
    "ai_posts": (("id","t"), ("uid","i"), ("slot","n"), ("dest","t"), ("topic","t"), ("url","t"),
                 ("body","t"), ("status","t"), ("stamp","i"), ("message","i?")),
    "ai_votes": (("post","t"), ("voter","i"), ("positive","n")),
    "config_last_post": (("dest","t"), ("stamp","i")),
    "config_votes": (("channel", "t"), ("post", "i"), ("voter", "i"), ("connected", "n")),
    "config_publish": (("user_id", "i"), ("destination", "t"), ("hours", "i"), ("count", "i"),
                       ("ping", "n"), ("name", "t"), ("footer", "t"), ("due", "n"), ("header", "t"), ("grouped", "n"), ("slot", "i")),
    "config_posted": (("destination", "t"), ("digest", "t")),
    "config_sources": (("user_id", "i"), ("channel", "t")),
    "config_schedule": (("user_id", "i"), ("hours", "i"), ("due", "i")),
    "config_seen": (("user_id", "i"), ("digest", "t"), ("seen", "i")),
    "bot_users": (("user_id", "i"), ("display_name", "t"), ("username", "t?"), ("seen_at", "i")),
    "admins": (("user_id", "i"),),
    "individual_license_required": (("user_id", "i"),),
    "license_codes": (("digest", "t"), ("days", "i"), ("redeemed_by", "i?")),
    "timed_licenses": (("user_id", "i"), ("expires_at", "i")),
    "servers": (("id", "i"), ("user_id", "i"), ("host", "t"), ("port", "i"), ("username", "t"), ("secret", "s?")),
    "server_resource_watches": (("server_id", "i"), ("next_at", "i"), ("alerted", "n"), ("status", "t")),
    "server_folders": (("id", "i"), ("user_id", "i"), ("name", "t")),
    "server_folder_members": (("server_id", "i"), ("folder_id", "i")),
    "cloud_saved_names": (("server_id", "i"), ("name", "t")),
    "cloud_saved_pending": (("id", "i"), ("user_id", "i"), ("provider", "t"), ("remote_id", "t"),
                            ("account_id", "n?"), ("folder_id", "i"), ("region", "t"), ("name", "t"),
                            ("username", "t"), ("secret", "s?"), ("next_at", "i"), ("expires_at", "i"), ("status", "t")),
    "kamatera_profiles": (("id", "i"), ("user_id", "i"), ("name", "t"), ("credentials", "s"), ("command_id", "t?")),
    "kamatera_accounts": (("user_id", "i"), ("credentials", "s"), ("command_id", "t?")),
    "linode_passwords": (("user_id", "i"), ("account_id", "n"), ("secret", "s")),
    "linode_accounts": (("user_id", "i"), ("token", "s"), ("name", "t")),
    "linode_profiles": (("id", "i"), ("user_id", "i"), ("name", "t"), ("token", "s")),
    "hetzner_projects": (("id", "i"), ("user_id", "i"), ("name", "t"), ("token", "s")),
    "cloudflare_accounts": (("user_id", "i"), ("token", "s")),
    "cloudflare_profiles": (("id", "i"), ("user_id", "i"), ("name", "t"), ("token", "s")),
    "vultr_accounts": (("user_id", "i"), ("token", "s")),
    "pg_saved_domains": (("id","i"), ("user_id","i"), ("account_id","i?"), ("zone_id","t"),
                         ("record_id","t"), ("name","t"), ("kind","t")),
    "pg_host_templates": (("id","i"), ("user_id","i"), ("sample","t"), ("last_number","n")),
    "pasarguard_accounts": (("user_id", "i"), ("url", "t"), ("credentials", "s"),
                           ("core_id", "i?"), ("inbound", "t?"), ("next_number", "i")),
    "shelter_accounts": (("user_id", "i"), ("token", "s")),
    "balance_levels": (("user_id", "i"), ("provider", "t"), ("level", "n")),
    "shelter_orders": (("user_id", "i"), ("request_id", "t"), ("hostname", "t"), ("created", "i")),
    "mizbanertebat_accounts": (("user_id", "i"), ("token", "s")),
    "gcore_profiles": (("id", "i"), ("user_id", "i"), ("name", "t"), ("token", "s")),
    "gcore_accounts": (("user_id", "i"), ("token", "s")),
    "nan_topups": (("id","i"), ("user_id","i"), ("wallet","t"), ("remote","t"), ("usd","t"),
                   ("ticker","t"), ("due","n"), ("until_at","i")),
    "nanvps_balances": (("user_id", "i"), ("token", "s")),
    "nanvps_orders": (("id", "i"), ("user_id", "i"), ("remote", "t"), ("name", "t"), ("ip", "t"), ("token", "s")),
    "nan_expiry_alerts": (("order_id","i"), ("enabled","n"), ("due","n"), ("notified","n"), ("last_threshold","n")),
    "nanvps_pending": (("order_id", "i"), ("due", "n"), ("attempts", "n")),
    "nocthost_accounts": (("user_id", "i"), ("token", "s")),
    "doprax_accounts": (("user_id", "i"), ("token", "s")),
    "aws_accounts": (("user_id", "i"), ("credentials", "s")),
    "cherry_accounts": (("user_id", "i"), ("token", "s")),
    "host_monitors": (("user_id", "i"), ("hosts", "t"), ("next_at", "i")),
    "quality_targets": (("id", "i"), ("user_id", "i"), ("host", "t"), ("port", "i"), ("due_at", "i")),
    "dns_watches": (("user_id", "i"), ("hostname", "t"), ("interval", "i"),
                    ("next_at", "i"), ("addresses", "t?")),
    "host_monitor_settings": (("user_id", "i"), ("interval", "i")),
    "node_replacements": (
        ("id", "i"), ("user_id", "i"), ("rotation_id", "n"), ("target", "t"), ("provider", "t"),
        ("account_id", "n?"), ("project_id", "i?"), ("recipe", "s?"), ("old_id", "t?"),
        ("state", "t"), ("next_at", "i"), ("remote_id", "t?"), ("deadline", "i"), ("evidence", "n"), ("note", "t"),
    ),
    "dns_rotations": (("id", "i"), ("user_id", "i"), ("zone_id", "t"), ("record_id", "t"),
                      ("name", "t"), ("kind", "t"), ("expected", "t"), ("steps", "t"),
                      ("due_at", "i"), ("attempts", "n"), ("status", "t"), ("note", "t"), ("account_id", "i?")),
}


class BackupError(Exception):
    pass


class BackupDataError(BackupError):
    """The archive authenticated, but its data did not pass validation."""

    def __init__(self, section):
        self.section = section
        super().__init__("Invalid backup data in " + section)


def password_cipher(password, salt):
    key = Scrypt(salt=salt, length=32, n=2**16, r=8, p=1).derive(password.encode())
    return Fernet(base64.urlsafe_b64encode(key))


def snapshot(db):
    return {
        table: db.execute(f"SELECT {', '.join(name for name, _ in columns)} FROM {table}").fetchall()
        for table, columns in TABLES.items()
    }


def export_file(rows, storage_cipher, password):
    try:
        contents = {
            table: [
                [base64.b64encode(storage_cipher.decrypt(value)).decode("ascii") if kind.startswith("s") and value is not None else value
                 for value, (_, kind) in zip(row, TABLES[table])]
                for row in entries
            ]
            for table, entries in rows.items()
        }
    except InvalidToken:
        raise BackupError("Cannot decrypt stored credentials") from None
    data = json.dumps(contents, ensure_ascii=False, separators=(",", ":")).encode()
    if len(data) > MAX_SIZE * 3 // 4 - 128:
        raise BackupError("Backup too large")
    salt = os.urandom(16)
    result = MAGIC + salt + password_cipher(password, salt).encrypt(data)
    if len(result) > MAX_SIZE:
        raise BackupError("Backup too large")
    return result


def restore_file(data, password, storage_cipher):
    if not len(MAGIC) + 16 < len(data) <= MAX_SIZE or not data.startswith(MAGIC):
        raise BackupError("Invalid backup")
    end = len(MAGIC) + 16
    try:
        payload = password_cipher(password, data[len(MAGIC):end]).decrypt(data[end:])
    except InvalidToken:
        raise BackupError("Invalid backup or password") from None
    section = "schema"
    try:
        contents = json.loads(payload)
        optional = {"nan_expiry_alerts", "pg_saved_domains", "pg_host_templates", "shelter_accounts", "balance_levels", "shelter_orders", "nan_topups", "nanvps_balances", "nanvps_pending", "nanvps_orders", "linode_passwords", "bot_preferences", "menu_sticker", "menu_settings", "ai_keys", "ai_settings", "ai_posts", "ai_votes", "config_last_post", "config_votes", "config_publish", "config_posted", "config_sources", "config_schedule", "config_seen", "individual_license_required", "linode_profiles", "gcore_profiles", "gcore_accounts", "kamatera_profiles", "nocthost_accounts", "doprax_accounts", "mizbanertebat_accounts", "bot_users", "license_codes", "timed_licenses", "server_resource_watches", "quality_targets", "dns_watches", "aws_accounts", "pasarguard_accounts", "node_replacements", "host_monitor_settings", "cherry_accounts", "cloud_saved_names", "cloud_saved_pending", "dns_rotations", "vultr_accounts", "server_folders", "server_folder_members", "host_monitors", "cloudflare_profiles"}
        if not isinstance(contents, dict) or not TABLES.keys() - optional <= contents.keys() <= TABLES.keys():
            raise ValueError
        if isinstance(contents.get("config_publish"), list):
            for row in contents["config_publish"]:
                if isinstance(row, list):
                    if len(row) == 8:
                        row.append("")
                    if len(row) == 9:
                        row.append(0)
                    if len(row) == 10:
                        row.append(1)
        legacy_linode = contents.get("linode_accounts")
        if isinstance(legacy_linode, list):
            contents["linode_accounts"] = [
                row + ["پیش‌فرض"] if isinstance(row, list) and len(row) == 2 else row
                for row in legacy_linode
            ]
        alerts = contents.get("nan_expiry_alerts", [])
        if isinstance(alerts, list):
            contents["nan_expiry_alerts"] = [
                row + [3600] if isinstance(row, list) and len(row) == 4 else row
                for row in alerts
            ]
        rotations = contents.get("dns_rotations", [])
        if isinstance(rotations, list):
            contents["dns_rotations"] = [
                row + [None] if isinstance(row, list) and len(row) == len(TABLES["dns_rotations"]) - 1 else row
                for row in rotations
            ]
        rows = {}
        for section, columns in TABLES.items():
            rows[section] = restore_rows(contents.get(section, []), columns, storage_cipher)
        section = "licenses"
        for digest, days, _ in rows["license_codes"]:
            if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest) or days > license_codes.MAX_DAYS:
                raise ValueError
        for _, expires_at in rows["timed_licenses"]:
            if expires_at > 253402200000:
                raise ValueError
        section = "servers"
        servers = {row[0]: row[1] for row in rows["servers"]}
        folders = {row[0]: row[1] for row in rows["server_folders"]}
        for server_id, next_at, alerted, status in rows["server_resource_watches"]:
            if server_id not in servers or next_at > 253402200000 or alerted > 3 or status not in {"", "ok", "unavailable"}:
                raise ValueError
        for server_id, folder_id in rows["server_folder_members"]:
            if server_id not in servers or folder_id not in folders or servers[server_id] != folders[folder_id]:
                raise ValueError
        section = "cloud_saved_pending"
        for pending in rows["cloud_saved_pending"]:
            _, user_id, provider, remote, account, folder, *_rest, status = pending
            if folders.get(folder) != user_id or provider not in {"kamatera", "hetzner", "linode", "vultr", "cherry"}:
                raise ValueError
            if status not in {"pending", "failed"} or not remote or (provider in {"hetzner", "linode", "cherry"} and not remote.isdecimal()):
                raise ValueError
            if provider == "hetzner" and account not in {row[0] for row in rows["hetzner_projects"] if row[1] == user_id}:
                raise ValueError
        section = "host_monitors"
        for _, hosts, next_at in rows["host_monitors"]:
            if next_at > 253402200000:
                raise ValueError
            host_monitor.read_hosts(hosts)
        section = "dns_rotations"
        profiles = {row[0]: row[1] for row in rows["cloudflare_profiles"]}
        for fields in rows["dns_rotations"]:
            rotation = dns_rotation.Rotation(*fields)
            if rotation.status not in {"active", "done", "failed", "cancelled"} or rotation.due_at > 253402200000:
                raise ValueError
            if rotation.account_id is not None and profiles.get(rotation.account_id) != rotation.user_id:
                raise ValueError
            dns_rotation.read_steps(rotation)
        section = "quality_targets"
        for _, _, host, _, due_at in rows["quality_targets"]:
            if host_checks.parse_host(host) != host or due_at > 253402200000:
                raise ValueError
        section = "dns_watches"
        for _, hostname, seconds, next_at, addresses in rows["dns_watches"]:
            if (host_checks.parse_host(hostname) != hostname or ":" in hostname
                    or hostname.rsplit(".", 1)[-1].isdigit() or next_at > 253402200000
                    or not host_monitor.MIN_INTERVAL <= seconds <= host_monitor.MAX_INTERVAL):
                raise ValueError
            if addresses is not None:
                for address in host_monitor.read_hosts(addresses):
                    ip_address(address)
        section = "host_monitor_settings"
        for _, seconds in rows["host_monitor_settings"]:
            if not host_monitor.MIN_INTERVAL <= seconds <= host_monitor.MAX_INTERVAL:
                raise ValueError
        section = "node_replacements"
        for fields in rows["node_replacements"]:
            rule = replacement.Rule(*fields)
            if rule.provider not in replacement.PROVIDERS or rule.state not in replacement.TERMINAL | {"watching", "creating", "provisioning", "installing", "deleting"}:
                raise ValueError
            if rule.state in {"watching", "provisioning"} and not rule.recipe:
                raise ValueError
            if rule.state == "provisioning" and not rule.remote_id:
                raise ValueError
        return rows
    except (ValueError, TypeError, RecursionError):
        raise BackupDataError(section) from None


def restore_rows(entries, columns, cipher):
    if not isinstance(entries, list):
        raise ValueError
    result = []
    for row in entries:
        if not isinstance(row, list) or len(row) != len(columns):
            raise ValueError
        normalized = []
        for value, (name, kind) in zip(row, columns):
            if value is None and kind.endswith("?"):
                normalized.append(None)
            elif kind.startswith("i") and type(value) is int and 0 < value < 2**63 and (name != "port" or value <= 65535):
                normalized.append(value)
            elif kind in ("n", "n?") and type(value) is int and 0 <= value < 2**63:
                normalized.append(value)
            elif kind.startswith("t") and isinstance(value, str):
                normalized.append(value)
            elif kind.startswith("s") and isinstance(value, str):
                normalized.append(cipher.encrypt(base64.b64decode(value, validate=True)))
            else:
                raise ValueError
        result.append(normalized)
    return result


def replace_data(db, rows):
    with db:
        # A restore must never replay authority to buy servers or retire live DNS.
        db.execute("DELETE FROM nan_cycles")
        db.execute("DELETE FROM pasarguard_installs")
        for table in reversed(TABLES):
            db.execute(f"DELETE FROM {table}")
        for table, columns in TABLES.items():
            names = ", ".join(name for name, _ in columns)
            markers = ", ".join("?" for _ in columns)
            db.executemany(f"INSERT INTO {table} ({names}) VALUES ({markers})", rows[table])
