import asyncio
from datetime import datetime, time as datetime_time
from decimal import Decimal, InvalidOperation
import hashlib
from html import escape
from io import StringIO
from ipaddress import IPv6Address, ip_address
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shlex
from shutil import disk_usage
import socket
import sqlite3
import subprocess
import tempfile
from threading import Lock
import time
from types import SimpleNamespace
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
import paramiko
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.fernet import Fernet, InvalidToken
from telegram import (
    BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat, MenuButtonCommands,
    Update, LinkPreviewOptions,
    CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup,
)
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application, ApplicationHandlerStop, TypeHandler, CallbackQueryHandler, CommandHandler, MessageHandler, filters,
)

import aws_ec2
import backpack
import cherry
import cloudflare
import config_rename
import channel_configs
import config_publish
import editorial
import cloud_saved
import database_backup
import dns_rotation
import dns_watch
import doprax
import hetzner
import gcore
import hetzner_floating_ssh
import host_checks
import hermes_downloader
import torrent_manager
import torrent_search
import cinema
import host_monitor
import kamatera
import linode
import mizbanertebat
import shelter
import license_codes
import navigation
import temporary_messages
import node_quality
import nanvps
import nocthost
import pasarguard
import host_templates
import panel_dns
import saved_domains
import port_tunnel
import panel_install
import replacement
import resource_watch
import ssh_auth
import sudoku_install
import hermes_warp
import totp_accounts
import vultr

ROOT = Path(__file__).resolve().parent
NODE_INSTALL_SOURCE = "https://raw.githubusercontent.com/PasarGuard/scripts/95845c7638dd02f59cbc88443424cf56f428c071"
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
CERTIFICATE = re.compile(r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----")
UUID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)

INSTALL = r"""
set -eu
if [ -e /opt/pg-node ] || [ -e /var/lib/pg-node ]; then
    echo 'Existing installation or data found at /opt/pg-node or /var/lib/pg-node.' >&2
    exit 73
fi
export TERM=xterm DEBIAN_FRONTEND=noninteractive APP_DIR=/opt/pg-node DATA_DIR=/var/lib/pg-node
command -v curl >/dev/null || exit 74
bundle=$(mktemp -d)
trap 'rm -rf -- "$bundle"' EXIT
mkdir "$bundle/lib"
for path in pg-node.sh lib/common.sh lib/system.sh lib/docker.sh lib/github.sh; do
    curl -fsSL --connect-timeout 15 --max-time 90 SOURCE_URL/"$path" -o "$bundle/$path" || exit 75
    test -s "$bundle/$path" || exit 75
done
bash "$bundle/pg-node.sh" install -y < /dev/null
""".replace("SOURCE_URL", shlex.quote(NODE_INSTALL_SOURCE))

# Read credentials and registration settings in a single SSH session.
NODE_INFO = r"""
set -eu
sed -n -E '/^[[:space:]]*(export[[:space:]]+)?(API_KEY|SERVICE_PROTOCOL|SERVICE_PORT|API_PORT)[[:space:]]*=/p' /opt/pg-node/.env
openssl x509 -in /var/lib/pg-node/certs/ssl_cert.pem -outform PEM
"""

RECREATE_NODE = r"""
set -eu
if [ -e /opt/pg-node ] || [ -e /var/lib/pg-node ]; then
    cd /opt/pg-node || exit 73
    test -s .env && test -s docker-compose.yml && test -s /var/lib/pg-node/certs/ssl_cert.pem || exit 73
    if docker compose version >/dev/null 2>&1; then
        docker compose -f docker-compose.yml up -d --force-recreate || exit 78
    else
        docker-compose -f docker-compose.yml up -d --force-recreate || exit 78
    fi
    exit 0
fi
""" + INSTALL

READ_NODE = r"""
set -eu
if command -v ufw >/dev/null && LC_ALL=C ufw status | grep -q '^Status: active'; then
    for port in 62050 62051 15621 2020 28895 27035 80 443; do
        ufw allow "$port/tcp" >/dev/null || exit 77
    done
    for field in SERVICE_PORT API_PORT; do
        port=$(awk -F= -v key="$field" '$1==key {gsub(/["[:space:]]/,"",$2);print $2}' /opt/pg-node/.env)
        if [ "$field" = API_PORT ]; then port=${port:-62051}; fi
        case "$port" in ''|*[!0-9]*) exit 77;; esac
        [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || exit 77
        ufw allow "$port/tcp" >/dev/null || exit 77
    done
fi
""" + NODE_INFO

ENABLE = r"""
set -eu
set -- $SSH_CONNECTION
case "${4:-}" in ''|*[!0-9]*) exit 64;; esac
SUDO ufw allow "$4/tcp"
SUDO ufw --force enable
SUDO ufw status
"""

LABELS = {
    "ssh": "💻 اجرای دستور SSH",
    "node": "📦 نصب نود پاسارگارد",
    "ssl": "🔐 گرفتن گواهی SSL",
    "on": "🟢 روشن کردن UFW",
    "off": "🔴 خاموش کردن UFW",
    "update": "🔄 آپدیت ربات",
}


HOST_KEYS_LOCK = Lock()


def bot_host_keys_path():
    return Path.home() / ".ssh" / "telegram-vps-known-hosts"


def known_host_name(host, port):
    return host if port == 22 else f"[{host}]:{port}"


def update_known_host(host, port, expected, replacement):
    hostname = known_host_name(host, port)
    path = bot_host_keys_path()
    with HOST_KEYS_LOCK:
        system_path = Path.home() / ".ssh" / "known_hosts"
        system_keys = paramiko.HostKeys(str(system_path)) if system_path.exists() else paramiko.HostKeys()
        if system_keys.lookup(hostname):
            raise ValueError("Host belongs to the system known_hosts file")
        keys = paramiko.HostKeys(str(path)) if path.exists() else paramiko.HostKeys()
        current = keys.lookup(hostname)
        if not current or current.get(expected.get_name()) != expected:
            raise ValueError("Host key changed since the confirmation was created")
        updated = paramiko.HostKeys()
        for name in keys.keys():
            if name == hostname or (name.startswith("|1|") and keys.hash_host(hostname, name) == name):
                continue
            for kind, key in keys[name].items():
                updated.add(name, kind, key)
        updated.add(hostname, replacement.get_name(), replacement)
        save_host_keys(updated, path)


def save_host_keys(host_keys, path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        temporary = Path(staged.name)
    try:
        host_keys.save(str(temporary))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)



def connect(host, port, username, password=None, pkey=None, *, require_known_host=False):
    client = paramiko.SSHClient()
    if not require_known_host:
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    path = bot_host_keys_path()
    host_keys = client.get_host_keys()
    try:
        client.load_system_host_keys()
        if path.exists():
            host_keys.load(str(path))
        known_count = len(host_keys)
        client.connect(
            host, port=port, username=username, password=password, pkey=pkey,
            key_filename=os.getenv("SSH_KEY_PATH") if password is None and pkey is None else None,
            look_for_keys=False, allow_agent=False, timeout=15,
            banner_timeout=15, auth_timeout=15,
        )
        if len(host_keys) != known_count:
            hostname = known_host_name(host, port)
            new_key = client.get_transport().get_remote_server_key()
            with HOST_KEYS_LOCK:
                latest = paramiko.HostKeys(str(path)) if path.exists() else paramiko.HostKeys()
                previous = latest.lookup(hostname)
                if previous is None:
                    latest.add(hostname, new_key.get_name(), new_key)
                    save_host_keys(latest, path)
                elif previous.get(new_key.get_name()) != new_key:
                    raise paramiko.BadHostKeyException(host, new_key, next(iter(previous.values())))
    except BaseException:
        client.close()
        raise
    return client


def run(client, command, timeout=90, input_data=None):
    transport = client.get_transport()
    deadline = time.monotonic() + timeout
    with transport.open_session(timeout=15) as channel:
        channel.settimeout(15)
        channel.set_combine_stderr(True)
        channel.exec_command(command)
        if input_data is not None:
            channel.sendall(input_data)
        channel.shutdown_write()
        tail = bytearray()
        while time.monotonic() < deadline:
            if channel.recv_ready():
                chunk = channel.recv(32768)
                tail.extend(chunk)
                del tail[:-65536]
            elif channel.exit_status_ready():
                output = tail.decode("utf-8", errors="replace")
                return channel.recv_exit_status(), ANSI.sub("", output)
            else:
                time.sleep(0.05)
        raise TimeoutError


def node_install_error(status, output):
    if status == 73:
        return "پوشهٔ نصب یا دادهٔ قبلی پاسارگارد وجود دارد. نصب انجام نشد."
    if status == 74:
        return "curl روی VPS نصب نیست؛ فایل نصب دریافت نشد."
    if status == 75:
        return "دریافت فایل‌های نصب از GitHub روی VPS ناموفق بود. دسترسی خروجی سرور به raw.githubusercontent.com را بررسی کن."
    diagnostics = (
        (r"port (62050|62051) is already in use", "یکی از پورت‌های پیش‌فرض نود (۶۲۰۵۰ یا ۶۲۰۵۱) روی VPS اشغال است."),
        (r"unsupported (?:os|distribution)|does not support", "سیستم‌عامل یا معماری VPS با نصب‌کننده سازگار نبود."),
        (r"sudo: ", "ربات نتوانست دستور نصب را با sudo بدون رمز اجرا کند."),
        (r"no space left on device", "فضای خالی دیسک VPS کافی نیست."),
        (r"temporary failure resolving|could not resolve|connection timed out|failed to connect",
         "یکی از دانلودهای نصب به‌دلیل خطای DNS یا اتصال خروجی VPS کامل نشد."),
        (r"docker.*(?:failed|denied)|failed to (?:install|start) docker|cannot connect to the docker daemon",
         "آماده‌سازی Docker یا اجرای کانتینر نود ناموفق بود."),
        (r"(?:unable to locate package|failed to fetch|dpkg: error)", "نصب یکی از بسته‌های لازم روی VPS خطا داد."),
    )
    for pattern, reason in diagnostics:
        if re.search(pattern, output, re.I):
            return reason
    return f"نصب‌کنندهٔ پاسارگارد با کد {status} متوقف شد. مرحلهٔ خواندن کلید و گواهی هنوز شروع نشده بود."


def install_node(client, sudo, *, recreate=False):
    script = RECREATE_NODE if recreate else INSTALL
    status, output = run(
        client, sudo + "flock -n -E 76 /run/lock/telegram-pg-node.lock bash -c " + shlex.quote(script),
        timeout=1800,
    )
    if status == 76:
        return status, None, "یک نصب نود دیگر روی VPS در حال اجراست."
    if status == 78:
        return status, None, "بازسازی نود با Docker Compose ناموفق بود. وضعیت سرویس را بررسی کن."
    if status:
        return status, None, node_install_error(status, output)
    return read_node(client, sudo, configure=True)


def read_node(client, sudo, *, configure=False):
    status, output = run(client, sudo + "bash -c " + shlex.quote(READ_NODE if configure else NODE_INFO))
    if status == 77:
        return status, None, "نود نصب شد ولی بازکردن پورت‌های آن در UFW ناموفق بود."
    if status:
        return status, None, "خواندن مشخصات نود ناموفق بود. نصب و دسترسی به فایل‌های نود را بررسی کن."
    fields = {}
    for line in output.splitlines():
        match = re.match(r"^\s*(?:export\s+)?(API_KEY|SERVICE_PROTOCOL|SERVICE_PORT|API_PORT)\s*=\s*([^#]*)", line)
        if match:
            fields[match[1]] = match[2].strip().strip("\"'").strip()
    key = fields.get("API_KEY", "")
    cert = CERTIFICATE.search(output)
    if not UUID.fullmatch(key) or not cert:
        return 1, None, "کلید API یا گواهی معتبر نود پیدا نشد."
    return 0, (key, cert.group(), fields), None


def registration_node(ip, data):
    key, cert, fields = data
    protocol = fields["SERVICE_PROTOCOL"].lower()
    port = int(fields["SERVICE_PORT"])
    api_port = int(fields.get("API_PORT", "62051"))
    if protocol not in {"grpc", "rest"} or not all(1 <= n <= 65535 for n in (port, api_port)):
        raise ValueError
    return dict(name=ip, address=ip, server_ca=cert, api_key=key, port=port,
                api_port=api_port, connection_type=protocol, keep_alive=60)


async def update_checkout(progress):
    async def git(*args):
        result = await asyncio.to_thread(
            subprocess.run, ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True,
            timeout=60, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        return result.stdout.strip()

    if await git("status", "--porcelain"):
        raise ValueError("Checkout is dirty")
    old = await git("rev-parse", "HEAD")
    tracking = await git("rev-parse", "--symbolic-full-name", "@{upstream}")
    if not tracking.startswith("refs/remotes/origin/"):
        raise ValueError("The current branch must track origin")
    await progress(25, "در حال دریافت نسخه از گیت‌هاب")
    await git("fetch", "--", "origin")
    upstream = await git("rev-parse", tracking)
    await progress(50, "در حال بررسی نسخهٔ دریافت‌شده")
    compile(await git("show", f"{upstream}:bot.py"), "bot.py", "exec")
    if old != upstream:
        await progress(75, "در حال اعمال نسخهٔ جدید")
    await git("merge", "--ff-only", upstream)
    current = await git("rev-parse", "HEAD")
    return current if old != current else None


def load_admins():
    path = Path.home() / ".local" / "share" / "telegram-vps-bot"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path / "admins.sqlite3")
    db.execute("PRAGMA foreign_keys = ON")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS bot_update_progress (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, revision TEXT NOT NULL
            )
        """)
    return db, {row[0] for row in db.execute("SELECT user_id FROM admins")}


def init_servers(db):
    key_path = Path.home() / ".local" / "share" / "telegram-vps-bot" / "servers.key"
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS bot_users (
                user_id INTEGER PRIMARY KEY, display_name TEXT NOT NULL,
                username TEXT, seen_at INTEGER NOT NULL
            )
        """)
    with db:
        db.execute("PRAGMA secure_delete = ON")
        db.execute("""
            CREATE TABLE IF NOT EXISTS servers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                host TEXT NOT NULL,
                port INTEGER NOT NULL,
                username TEXT NOT NULL,
                secret BLOB,
                UNIQUE (user_id, host, port, username)
            )
        """)
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS kamatera_accounts (
                user_id INTEGER PRIMARY KEY, credentials BLOB NOT NULL, command_id TEXT
            )
        """)
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS kamatera_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                name TEXT NOT NULL, credentials BLOB NOT NULL, command_id TEXT, UNIQUE(user_id, name)
            )
        """)
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS linode_passwords (
            user_id INTEGER NOT NULL, account_id INTEGER NOT NULL, secret BLOB NOT NULL,
            PRIMARY KEY(user_id, account_id))""")
        db.execute("CREATE TABLE IF NOT EXISTS linode_accounts (user_id INTEGER PRIMARY KEY, token BLOB NOT NULL)")
        if "name" not in {row[1] for row in db.execute("PRAGMA table_info(linode_accounts)")}:
            db.execute("ALTER TABLE linode_accounts ADD COLUMN name TEXT NOT NULL DEFAULT 'پیش‌فرض'")
        db.execute("""
            CREATE TABLE IF NOT EXISTS linode_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                name TEXT NOT NULL, token BLOB NOT NULL
            )
        """)
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS hetzner_projects (
                id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
                name TEXT COLLATE NOCASE NOT NULL, token BLOB NOT NULL,
                UNIQUE (user_id, name)
            )
        """)
        legacy = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'hetzner_accounts'"
        ).fetchone()
        if legacy:
            db.execute("""
                INSERT INTO hetzner_projects (user_id, name, token)
                SELECT user_id, 'پیش‌فرض', token FROM hetzner_accounts
                WHERE user_id NOT IN (SELECT user_id FROM hetzner_projects WHERE name = 'پیش‌فرض')
            """)
            db.execute("DELETE FROM hetzner_accounts")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS cloudflare_accounts (user_id INTEGER PRIMARY KEY, token BLOB NOT NULL)")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS vultr_accounts (user_id INTEGER PRIMARY KEY, token BLOB NOT NULL)")
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS server_folders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT COLLATE NOCASE NOT NULL,
                UNIQUE (user_id, name)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS server_folder_members (
                server_id INTEGER PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
                folder_id INTEGER NOT NULL REFERENCES server_folders(id) ON DELETE CASCADE
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS server_folder_members_by_folder ON server_folder_members(folder_id)")
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS cloudflare_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                name TEXT COLLATE NOCASE NOT NULL, token BLOB NOT NULL, UNIQUE (user_id, name)
            )
        """)
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS cherry_accounts (user_id INTEGER PRIMARY KEY, token BLOB NOT NULL)")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS aws_accounts (user_id INTEGER PRIMARY KEY, credentials BLOB NOT NULL)")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS mizbanertebat_accounts (user_id INTEGER PRIMARY KEY, token BLOB NOT NULL)")
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS doprax_accounts (user_id INTEGER PRIMARY KEY, token BLOB NOT NULL)")
        shelter.init(db)
        nanvps.init(db)
        db.execute("""CREATE TABLE IF NOT EXISTS nan_expiry_alerts(
            order_id INTEGER PRIMARY KEY REFERENCES nanvps_orders(id) ON DELETE CASCADE,
            enabled INTEGER NOT NULL DEFAULT 1, due INTEGER NOT NULL, notified INTEGER NOT NULL DEFAULT 0)""")
        if "last_threshold" not in {row[1] for row in db.execute("PRAGMA table_info(nan_expiry_alerts)")}:
            # Before this migration, every delivered notice was the one-hour notice.
            db.execute("ALTER TABLE nan_expiry_alerts ADD COLUMN last_threshold INTEGER NOT NULL DEFAULT 3600")
        init_cycles(db)
        db.execute("CREATE TABLE IF NOT EXISTS nocthost_accounts (user_id INTEGER PRIMARY KEY, token BLOB NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS gcore_accounts (user_id INTEGER PRIMARY KEY, token BLOB NOT NULL)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS gcore_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                name TEXT NOT NULL COLLATE NOCASE, token BLOB NOT NULL, UNIQUE(user_id, name)
            )
        """)
    cloud_saved.init(db)
    channel_configs.init(db)
    config_publish.init(db)
    db.execute("CREATE TABLE IF NOT EXISTS menu_settings (id INTEGER PRIMARY KEY, stickers INTEGER NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS menu_sticker (id INTEGER PRIMARY KEY, file_id TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS bot_preferences (id INTEGER PRIMARY KEY, theme TEXT NOT NULL, nightly INTEGER NOT NULL)")
    temporary_messages.init(db)
    editorial.init(db)
    replacement.init(db)
    dns_rotation.init(db)
    host_monitor.init(db)
    dns_watch.init(db)
    node_quality.init(db)
    resource_watch.init(db)
    port_tunnel.init(db)
    license_codes.init(db)
    license_codes.set_required(db, True)
    totp_accounts.init(db)
    pasarguard.init(db)
    host_templates.init(db)
    saved_domains.init(db)
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS installed_nodes (
            server_id INTEGER PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
            last_seen INTEGER NOT NULL, ticket TEXT
        )""")
    has_saved_secrets = db.execute("""
        SELECT 1 FROM servers WHERE secret IS NOT NULL
        UNION ALL SELECT 1 FROM kamatera_accounts
        UNION ALL SELECT 1 FROM kamatera_profiles
        UNION ALL SELECT 1 FROM ai_keys
        UNION ALL SELECT 1 FROM linode_passwords
        UNION ALL SELECT 1 FROM linode_accounts
        UNION ALL SELECT 1 FROM linode_profiles
        UNION ALL SELECT 1 FROM hetzner_projects
        UNION ALL SELECT 1 FROM cloudflare_accounts
        UNION ALL SELECT 1 FROM cloudflare_profiles
        UNION ALL SELECT 1 FROM vultr_accounts
        UNION ALL SELECT 1 FROM cherry_accounts
        UNION ALL SELECT 1 FROM aws_accounts
        UNION ALL SELECT 1 FROM doprax_accounts
        UNION ALL SELECT 1 FROM nanvps_orders
        UNION ALL SELECT 1 FROM nanvps_balances
        UNION ALL SELECT 1 FROM nocthost_accounts
        UNION ALL SELECT 1 FROM gcore_accounts
        UNION ALL SELECT 1 FROM gcore_profiles
        UNION ALL SELECT 1 FROM shelter_accounts
        UNION ALL SELECT 1 FROM mizbanertebat_accounts
        UNION ALL SELECT 1 FROM totp_accounts
        UNION ALL SELECT 1 FROM pasarguard_accounts
        UNION ALL SELECT 1 FROM pasarguard_installs
        UNION ALL SELECT 1 FROM cloud_saved_pending WHERE secret IS NOT NULL
        UNION ALL SELECT 1 FROM node_replacements WHERE recipe IS NOT NULL LIMIT 1
    """).fetchone()
    if not key_path.exists() and not has_saved_secrets:
        try:
            def private_file(name, flags):
                return os.open(name, flags, 0o600)

            with open(key_path, "xb", opener=private_file) as key_file:
                key_file.write(Fernet.generate_key())
        except FileExistsError:
            pass
    return Fernet(key_path.read_bytes())


def save_server(user_id, address, username, password, key_data=None):
    payload = ssh_auth.KEY_PREFIX + key_data if key_data is not None else password.encode() if password is not None else None
    secret = SERVER_CIPHER.encrypt(payload) if payload is not None else None
    with ADMIN_DB:
        ADMIN_DB.execute("""
            INSERT INTO servers (user_id, host, port, username, secret) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (user_id, host, port, username) DO UPDATE SET secret = excluded.secret
        """, (user_id, *address, username, secret))


def server_label(host, port, username):
    address = f"[{host}]" if ":" in host else host
    return f"{username}@{address}:{port}" if username else f"{address}:{port}"


def private_owner(update):
    return (
        update.effective_chat.type == "private"
        and update.effective_user.id in OWNER_IDS
    )


def private_operator(update):
    return update.effective_chat.type == "private" and update.effective_user.id == MAIN_OWNER_ID


def user_has_license(user_id):
    return user_id == MAIN_OWNER_ID or user_id in ADDED_ADMINS or license_codes.active(ADMIN_DB, user_id)


def user_has_access(user_id):
    return user_has_license(user_id)


CHANNEL_VOTE = re.compile(r"^cfgvote:[01]\Z")


async def license_gate(update, context):
    """Run before reactions, commands and callback handlers, including old keyboards."""
    try:
        user = update.effective_user
        query = update.callback_query
        if (user and query and update.effective_chat and update.effective_chat.type == "channel"
                and isinstance(query.data, str) and CHANNEL_VOTE.fullmatch(query.data)):
            return
        if user and user_has_access(user.id):
            return
        await license_prompt(update, context, user)
    except Exception as exc:
        logging.warning("License gate blocked update (%s)", type(exc).__name__)
    raise ApplicationHandlerStop


async def license_prompt(update, context, user):
    query = update.callback_query
    chat = update.effective_chat
    if not user or not chat or chat.type != "private":
        if query:
            await query.answer("برای استفاده، لایسنس را در چت خصوصی ربات فعال کن.", show_alert=True)
        return

    waiting = context.user_data.get("enter_license_code")
    clear(context)
    navigation.reset(chat.id)
    if query:
        if query.data == "redeem_license":
            await redeem_license_entry(update, context)
        else:
            await query.answer("لایسنس معتبر لازم است. برای فعال‌سازی /license را بزن.", show_alert=True)
    elif update.message:
        text = (update.message.text or "").strip()
        command = text.split(maxsplit=1)[0].split("@")[0].lower() if text else ""
        if command == "/license":
            context.args = text.split()[1:]
            await redeem_license_entry(update, context)
        elif text and not text.startswith("/") and (waiting or license_codes.FORMAT.fullmatch(text.upper())):
            await redeem_license(update, context, text)
        else:
            await start(update, context)


def private_admin(update):
    return update.effective_chat.type == "private" and user_has_access(update.effective_user.id)


def clear(context):
    clear_user_data(context.user_data)


def clear_user_data(state):
    job = state.pop("expiry_job", None)
    if job:
        job.schedule_removal()
    client = state.pop("client", None)
    if client:
        client.close()
    state.clear()


def colored_button(label, action, style="primary"):
    # Forward the Bot API field on older python-telegram-bot releases too.
    return InlineKeyboardButton(label, callback_data=action, api_kwargs={"style": style})


def menu(owner):
    rows = [[colored_button(LABELS[name], name)] for name in ("ssh", "node", "ssl")]
    rows.insert(2, [colored_button("🔄 مدیریت نودهای نصب‌شده", "node_history")])
    rows.append([colored_button(LABELS["on"], "on", "success"), colored_button(LABELS["off"], "off", "danger")])
    rows.append([
        colored_button("🖥 سرورهای من", "my_servers"),
        colored_button("📡 پینگ و اطلاعات IP", "host_checks"),
    ])
    rows.extend([
        [colored_button("☁️ دیتاسنترها", "datacenters"), colored_button("🔎 جست‌وجوی IP", "global_ip")],
        [colored_button("🌐 Cloudflare", "cloudflare"),
         colored_button("🛡 پاسارگارد", "pg")],
        [colored_button("🔐 کدهای 2FA", "twofa")],
    ])
    rows.append([colored_button("🔧 عیب‌یابی هوشمند", "edu:0:menu")])
    rows.append([colored_button("🧠 ادمین هوشمند کانال", "edu:menu")])
    rows.append([colored_button("🔍 جمع‌آوری کانفیگ", "collect:menu")])
    rows.append([colored_button("🔀 پورت تانل", "port_tunnel"), colored_button("✏️ تغییر اسم کانفیگ", "config_rename")])
    if owner:
        rows.append([colored_button("📥 دانلود منیجر", "dl:menu"), cinema.START])
        rows.append([colored_button("🔗 تانل هوشمند BackPack", "bp:new")])
        rows.append([colored_button("🧩 نصب Sudoku", "sudoku_install")])
        rows.append([
            colored_button("👑 پنل مدیریت", "license_panel"),
            colored_button("📊 منابع میزبان ربات", "host_resources"),
        ])
    return InlineKeyboardMarkup(rows)


async def datacenters_button(update, context):
    if update.callback_query:
        await update.callback_query.answer()
    if not private_admin(update):
        return
    clear(context)
    await update.effective_message.reply_text("دیتاسنتر را انتخاب کن.", reply_markup=InlineKeyboardMarkup([
        [colored_button("📊 داشبورد جامع دیتاسنترها", "dashboard")],
        [colored_button("💤 سرورهای کم‌مصرف", "idle_servers")],
        [colored_button("کاماترا", "kamatera"), colored_button("Linode", "linode")],
        [colored_button("هتزنر", "hetzner"), colored_button("Vultr", "vultr")],
        [colored_button("Cherry Servers", "cherry"), colored_button("Amazon AWS", "aws")],
        [colored_button("🇮🇷 شلتر کلود", "sh:menu")],
        [colored_button("🇮🇷 میزبان ارتباط", "mizbanertebat"), colored_button("Doprax", "doprax")],
        [colored_button("🖥 NanVPS", "nan:list")],
        [colored_button("nocthost", "nocthost"), colored_button("Gcore CDN", "gcore")],
    ]))


def nan_address(order):
    server = order.get("server") or {}
    return cloud_saved.public_address([server.get("ip"), server.get("ipv6")])


async def nan_order(uid, key):
    remote, name, token = nanvps.credentials(ADMIN_DB, SERVER_CIPHER, uid, key)
    order = await nanvps.request(token)
    if order["orderId"] != remote:
        raise nanvps.APIError("شناسهٔ سفارش با سرور ذخیره‌شده هم‌خوانی ندارد.")
    with ADMIN_DB:
        ADMIN_DB.execute("UPDATE nanvps_orders SET ip=? WHERE user_id=? AND id=?",
                         (nan_address(order) or "", uid, key))
    return name, order


async def nan_menu(message, uid, page=0):
    orders = ADMIN_DB.execute("SELECT id,name,ip FROM nanvps_orders WHERE user_id=? ORDER BY id DESC LIMIT 9 OFFSET ?",
                              (uid, page*8)).fetchall()
    rows = [[colored_button("🔄 مدیریت چرخه‌های نود", "nan:cycles")],
            [colored_button("🛒 خرید VPS", "nan:buy"), colored_button("💰 موجودی", "nan:balance")],
            [colored_button("💳 شارژ موجودی", "nan:topup"), colored_button("🧾 فاکتورهای اخیر", "nan:bills")],
            [colored_button("🔑 ثبت یا تغییر کلید موجودی", "nan:wallet")],
            [colored_button("➕ افزودن سرور خریداری‌شده", "nan:add")]]
    for key, name, ip in orders[:8]:
        rows.append([colored_button(f"{name[:23]} · {ip or 'بدون IP'}", f"nan:view:{key}")])
    pages = []
    if page:
        pages.append(colored_button("قبلی", f"nan:page:{page-1}"))
    if len(orders) > 8:
        pages.append(colored_button("بعدی", f"nan:page:{page+1}"))
    if pages:
        rows.append(pages)
    rows.append([colored_button("☁️ دیتاسنترها", "datacenters")])
    await message.reply_text("🖥 NanVPS\n📦 سرویس‌های من · خریدهای ربات خودکار اینجا ذخیره می‌شوند.",
                             reply_markup=InlineKeyboardMarkup(rows))


async def nan_details(message, state, key, name, order):
    server = order.get("server") or {}
    address = nan_address(order)
    state.clear()
    state.update(step="details", key=key, name=name)
    rows = []
    if order.get("status") == "active":
        if order["type"] == "vps":
            rows.append([("🔄 ساخت چرخه با این سرور", "cycle")])
        if (order.get("extend") or {}).get("prices"):
            rows.append([("📅 تمدید با موجودی", "extend")])
            if "1" in order["extend"]["prices"] and order["extend"].get("unit", "hours") == "hours":
                rows.append([("⏱ تمدید ساعتی پشت‌سرهم", "hourly")])
        rows.append([("🔔 هشدار ۶۰، ۳۰ و ۱۰ دقیقه · روشن" if nan_alert_enabled(key)
                      else "🔕 هشدار ۶۰، ۳۰ و ۱۰ دقیقه · خاموش", "alert")])
        actions = list(nanvps.POWER) if order["type"] == "vps" else ["reboot"]
        rows.append([(nanvps.POWER[action], action) for action in actions])
        if server.get("password"):
            rows.append([("🔑 نمایش رمز", "password")])
            if address:
                rows.append([("💾 ذخیره در سرورهای من", "save")])
    rows.extend([[("🔄 تازه‌سازی", "refresh"), ("✏️ تغییر نام", "rename")],
                 [("🗑 قطع اتصال از ربات", "forget")], [("⬅️ فهرست NanVPS", "list")]])
    markup = nonce_keyboard(state, rows, "nx")
    if order["type"] == "vps" and order.get("status") == "active":
        markup = datacenter_node_controls(state, markup, address)
    await message.reply_text(nanvps.describe(order, name), reply_markup=markup)


def init_cycles(db):
    # SQLite DDL needs an explicit transaction even inside a connection context.
    db.execute("SAVEPOINT migrate_cycles")
    try:
        columns = {row[1] for row in db.execute("PRAGMA table_info(nan_cycles)")}
        legacy = columns and "id" not in columns
        if legacy:
            db.execute("ALTER TABLE nan_cycles RENAME TO nan_cycles_legacy")
        db.execute("""CREATE TABLE IF NOT EXISTS nan_cycles(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, data TEXT NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS nan_cycles_owner ON nan_cycles(user_id,id)")
        db.execute("""CREATE TABLE IF NOT EXISTS nan_cycle_budget(
            user_id INTEGER PRIMARY KEY, cap TEXT, day TEXT, spent TEXT NOT NULL DEFAULT '0')""")
        if legacy:
            db.execute("INSERT INTO nan_cycles(user_id,data) SELECT user_id,data FROM nan_cycles_legacy")
            for uid, data in db.execute("SELECT user_id,data FROM nan_cycles_legacy"):
                plan = json.loads(data)
                db.execute("INSERT INTO nan_cycle_budget(user_id,day,spent) VALUES(?,?,?)",
                           (uid, plan.get("day"), plan.get("spent", "0")))
            db.execute("DROP TABLE nan_cycles_legacy")
    except Exception:
        db.execute("ROLLBACK TO migrate_cycles")
        raise
    finally:
        db.execute("RELEASE migrate_cycles")


def cycle_plans(uid):
    return [dict(json.loads(data), cycle_id=cid) for cid, data in ADMIN_DB.execute(
        "SELECT id,data FROM nan_cycles WHERE user_id=? ORDER BY id", (uid,))]


def cycle_load(uid, cid=None):
    if cid is None:
        plans = cycle_plans(uid)
        return plans[0] if len(plans) == 1 else None
    row = ADMIN_DB.execute("SELECT data FROM nan_cycles WHERE user_id=? AND id=?", (uid, cid)).fetchone()
    return dict(json.loads(row[0]), cycle_id=cid) if row else None


def cycle_available(uid, key, domain=None, *, exclude=None):
    for other in cycle_plans(uid):
        if other["cycle_id"] == exclude:
            continue
        if key is not None and key in (other.get("key"), other.get("new_key")):
            raise nanvps.APIError("این سرور در یک چرخه ثبت شده است. ابتدا آن برنامه را بررسی کن.")
        if domain and other["domain"].lower() == domain.lower():
            raise nanvps.APIError("این ساب در یک چرخه ثبت شده است. ساب دیگری انتخاب کن.")


def cycle_write(uid, plan):
    if not ADMIN_DB.execute("UPDATE nan_cycles SET data=? WHERE user_id=? AND id=?",
                            (json.dumps(plan), uid, plan["cycle_id"])).rowcount:
        raise nanvps.APIError("برنامه پیدا نشد.")


def cycle_save(uid, plan):
    with ADMIN_DB:
        if "cycle_id" in plan:
            cycle_write(uid, plan)
        else:
            cycle_available(uid, plan.get("key"), plan["domain"])
            plan["cycle_id"] = ADMIN_DB.execute(
                "INSERT INTO nan_cycles(user_id,data) VALUES(?,?)", (uid, json.dumps(plan))).lastrowid


def cycle_budget(uid, day):
    row = ADMIN_DB.execute("SELECT cap,day,spent FROM nan_cycle_budget WHERE user_id=?", (uid,)).fetchone()
    return (row[0], nanvps.amount(row[2]) if row[1] == day else Decimal(0)) if row else (None, Decimal(0))


def cycle_charge(uid, day, delta, plan=None):
    # Reserve before awaiting the provider. Unknown outcomes keep the reservation.
    with ADMIN_DB:
        cap, spent = cycle_budget(uid, day)
        if plan is not None:
            if cap is not None and spent + delta > nanvps.amount(cap):
                raise nanvps.APIError("سقف مشترک روزانه برای این پرداخت کافی نیست.")
            plan["phase"] = "locked"
            cycle_write(uid, plan)
        elif cycle_day() != day:
            return
        ADMIN_DB.execute("""INSERT INTO nan_cycle_budget(user_id,day,spent) VALUES(?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET day=excluded.day,spent=excluded.spent""",
            (uid, day, str(spent + delta)))


def cycle_day():
    return datetime.now(ZoneInfo("Asia/Tehran")).date().isoformat()


def cycle_wallet(uid):
    return hashlib.sha256(nanvps.wallet(ADMIN_DB, SERVER_CIPHER, uid).encode()).hexdigest()


def cycle_panel(uid):
    url, auth, core, _ = pasarguard.account(ADMIN_DB, SERVER_CIPHER, uid)
    if core is None:
        raise nanvps.APIError("اول اینباند و هسته پیش‌فرض پنل را تنظیم کن.")
    return url, auth, core


async def cycle_records(uid, p):
    token = cf_token(uid, p["account"])
    if not token or ADMIN_DB.execute(
        "SELECT 1 FROM dns_rotations WHERE zone_id=? AND name=? AND status='active'",
        (p["zone"], p["domain"])).fetchone():
        raise nanvps.APIError("حساب کلودفلر یا تداخل برنامه DNS را بررسی کن.")
    records = await cloudflare.records(token, p["zone"], p["domain"])
    rows = [r for r in records if r["name"].lower() == p["domain"] and r["type"] in ("A", "AAAA", "CNAME")]
    if any(r["type"] != "A" or r.get("proxied") for r in rows):
        raise nanvps.APIError("ساب باید فقط رکورد A با ابر خاموش داشته باشد.")
    return token, {r["id"]: r["content"] for r in rows}


async def cycle_origin(uid, p, lifetime):
    _, order = await nan_order(uid, p["key"])
    expiry = datetime.fromisoformat(order["expiresAt"].replace("Z", "+00:00")).timestamp()
    if (order["orderId"] != p["remote"] or nan_address(order) != p["ip"] or
            order["status"] != "active" or expiry < time.time() + lifetime):
        raise nanvps.APIError("IP، وضعیت یا زمان باقی‌ماندهٔ سرور قبلی مناسب نیست.")
    return order


async def cycle_input(update, context, state, value):
    uid, msg = update.effective_user.id, update.message
    try:
        domain, interval, overlap, limit = value.split()
        interval, overlap = int(interval), int(overlap)
        cap = nanvps.amount(limit)
        if not 1 <= overlap <= 40:
            raise nanvps.APIError("هم‌پوشانی باید بین ۱ تا ۴۰ دقیقه باشد.")
        if not (1 <= interval <= 21 and 0 < cap <= 10000):
            raise ValueError
        domain = cloudflare.domain(domain)
        cycle_available(uid, state["key"], domain)
        _, order = await nan_order(uid, state["key"])
        address = nan_address(order)
        if not address or ":" in address:
            raise nanvps.APIError("سرویس فعلی باید IPv4 عمومی داشته باشد.")
        token = cf_token(uid, state["account"])
        zones = [z for z in await cloudflare.zones(token) if cloudflare.is_subdomain(domain, z["name"])]
        if len(zones) != 1:
            raise nanvps.APIError("دامنه در حساب انتخابی پیدا نشد یا چند زون منطبق است.")
        url, _, core = cycle_panel(uid)
        p = dict(domain=domain, zone=zones[0]["id"], account=state["account"], key=state["key"],
                 remote=order["orderId"], ip=address, interval=interval*3600, overlap=overlap*60,
                 cap=str(cap), panel=url, core=core, wallet=cycle_wallet(uid), phase="wait", paused=False)
        _, rows = await cycle_records(uid, p)
        if list(rows.values()) != [address]:
            raise nanvps.APIError("ساب باید یک رکورد A با IP همین سرور داشته باشد.")
        p["record"] = next(iter(rows))
        await cycle_origin(uid, p, 120)
        p["renew_price"] = str(cycle_renew_price(order))
        catalog = (await nanvps.commerce("/catalog"))["vps"]
        catalog["plans"] = [x for x in catalog["plans"] if not x.get("ipv6Only")]
        state.update(step="cycle_choose", draft=p, catalog=catalog, form={"type":"vps"}, labels=[])
        state["choices"] = nanvps.options(catalog, state["form"])
        return await nan_picker(msg, state)
    except (nanvps.APIError, pasarguard.PanelError) as exc:
        await msg.reply_text(str(exc))
    except (ValueError, KeyError, TypeError, cloudflare.APIError, InvalidToken):
        await msg.reply_text("ورودی، اتصال کلودفلر و اطلاعات سرویس را بررسی کن.")


async def cycle_remaining(uid, current, prefix):
    label = "جایگزین" if prefix else "فعلی"
    ip = current.get(prefix + "ip") or "در انتظار IP"
    left = "زمان انقضا نامشخص است"
    try:
        remote, _, token = nanvps.credentials(ADMIN_DB, SERVER_CIPHER, uid, current[prefix + "key"])
        if remote == current[prefix + "remote"]:
            order = await nanvps.request(token)
            if order["orderId"] == remote:
                left = nanvps.remaining(order)
    except (nanvps.APIError, InvalidToken):
        pass
    return f"سرور {label} · {ip}\n⏳ {left}"


async def cycle_list(msg, uid, state, page=0):
    plans = cycle_plans(uid)
    page = min(page, max(0, (len(plans)-1)//8))
    state.clear()
    state.update(step="cycle_list", key=0, page=page)
    rows = [[(f'{"⏸" if p["paused"] else "🟢"} {p["domain"]} · {p["city"]}', f'plan{p["cycle_id"]}')]
            for p in plans[page*8:page*8+8]]
    pages = []
    if page:
        pages.append(("قبلی", f"cpage{page-1}"))
    if (page+1)*8 < len(plans):
        pages.append(("بعدی", f"cpage{page+1}"))
    if pages:
        rows.append(pages)
    rows.extend([[("💰 تنظیم سقف مشترک روزانه", "ccap")], [("➕ انتخاب سرور از فهرست NanVPS", "list")]])
    cap, spent = cycle_budget(uid, cycle_day())
    await msg.reply_text(f"چرخه‌های نود · {len(plans)} برنامه\n"
                         f"هزینه و رزرو امروز تهران · {spent} دلار · سقف مشترک {cap or 'نامحدود'}\n"
                         "برای افزودن چرخه، یک VPS فعال را باز کن و «ساخت چرخه» را بزن.",
                         reply_markup=nonce_keyboard(state, rows, "nx"))


def daily_renewals(plan):
    return plan.get("daily_renewals") is True


def cycle_renew_controls(plan):
    if daily_renewals(plan):
        return [[("🔙 بازگشت به محدودیت قبلی تمدید", "ratedaily")]]
    controls = [("🔁 تعویض بر اساس قیمت", "rateswitch")]
    if "replace_at" not in plan:
        controls.append(("سقف تمدید", "raterenew"))
    return [controls, [("💰 تمدید فقط با سقف روزانه", "ratedaily")]]


def renewal_description(plan):
    if daily_renewals(plan):
        return "تمدید فقط با سقف روزانه · بدون تعویض بر اساس قیمت"
    if "replace_at" in plan:
        return f'تمدید فقط زیر {plan["replace_at"]} دلار · از آستانه به بالا تعویض'
    return f'تمدید هر سرور تا {cycle_normal_limit(plan)} دلار'


def cycle_rate(plan, kind):
    if kind == "buy":
        return nanvps.amount(plan["price"])
    if daily_renewals(plan):
        return None
    if "replace_at" in plan:
        return nanvps.amount(plan["replace_at"])
    return cycle_normal_limit(plan)


def cycle_normal_limit(plan):
    if "renew_limit" in plan:
        return nanvps.amount(plan["renew_limit"])
    return max(nanvps.amount(plan["price"]), nanvps.amount(plan["renew_price"]))


def cycle_rate_plan(uid, state):
    plan = cycle_load(uid, state["cycle_id"])
    if (not plan or plan["version"] != state.get("version") or not plan["paused"]
            or "buy_at" not in plan or plan["phase"] == "locked"
            or (uid, plan["cycle_id"]) in CYCLE_BUSY):
        raise nanvps.APIError("فقط چرخه متوقف و بدون قفل قابل ویرایش است. دوباره باز کن.")
    return plan


async def cycle_rate_input(msg, uid, state, value):
    try:
        plan = cycle_rate_plan(uid, state)
        if state["rate_kind"] == "switch" and value == "خاموش":
            state.update(step="rate_confirm", rate=None)
            return await msg.reply_text(f'{plan["domain"]}\nتعویض بر اساس قیمت خاموش و سقف تمدید قبلی '
                                        f'{cycle_normal_limit(plan)} دلار برگردانده شود؟',
                                        reply_markup=nonce_keyboard(state, [[("تأیید تغییر", "rateok"), ("لغو", "cycles")]], "nx"))
        value = value.replace("٫", ".")
        if not re.fullmatch(r"\d{1,5}(?:\.\d{1,8})?", value):
            raise nanvps.APIError("فقط مبلغ دلاری مثل 0.02 بفرست.")
        rate = nanvps.amount(value)
        if not 0 < rate <= nanvps.amount(plan["cap"]):
            raise nanvps.APIError(f'مبلغ باید مثبت و حداکثر {plan["cap"]} دلار باشد.')
    except nanvps.APIError as exc:
        return await msg.reply_text(str(exc))
    kind = state["rate_kind"]
    label = "خرید سرور جدید" if kind == "buy" else "تمدید سرور فعلی و جایگزین، برای هر سرور"
    state.update(step="rate_confirm", rate=str(rate))
    if kind == "switch":
        return await msg.reply_text(
            f'{plan["domain"]}\nتمدید هر سرور فقط زیر {rate} دلار با احتساب ترافیکِ درج‌شده در قیمت تمدید. '
            f'این آستانه جای سقف تمدید معمولی را می‌گیرد. از {rate} دلار به بالا، در زمان تصمیم برای تمدید، '
            f'خرید زودتر با سقف {plan["price"]} دلار انجام می‌شود. اگر جایگزین موجود باشد خرید تکرار نمی‌شود. '
            'در صورت کمبود زمان ممکن است هم‌پوشانی کوتاه شود. سقف‌های روزانه و خرید تغییر نمی‌کنند. '
            'چرخه تا زدن «ادامه» متوقف می‌ماند.',
            reply_markup=nonce_keyboard(state, [[("تأیید تغییر", "rateok"), ("لغو", "cycles")]], "nx"))
    await msg.reply_text(f'{plan["domain"]}\nسقف یک ساعت {label} از {cycle_rate(plan, kind)} به {rate} دلار تغییر کند؟'
                         "\nاین تنظیم برای دفعات بعد هم می‌ماند. سقف روزانه تغییر نمی‌کند و چرخه متوقف می‌ماند.",
                         reply_markup=nonce_keyboard(state, [[("تأیید تغییر", "rateok"), ("لغو", "cycles")]], "nx"))


def cycle_edit_summary(p):
    form = p["form"]
    os_name = p.get("os_name", form.get("os", "—"))
    return (f'{p["domain"]} · {p["city"]}\nپلن {form.get("plan", "—")} · سیستم‌عامل {os_name}\n'
            f'خرید هر {p["interval"]//3600} ساعت · هم‌پوشانی بعدی {p.get("next_overlap", p["overlap"])//60} دقیقه\n'
            f'سقف روزانه {p["cap"]} دلار · خرید تا {p["price"]} دلار\n'
            + renewal_description(p))


async def cycle_edit_dns(uid, plan, account, domain):
    if plan["phase"] != "wait" or plan.get("new_key"):
        raise nanvps.APIError("برای تغییر حساب یا ساب، ابتدا انتقال فعلی را تمام کن.")
    try:
        domain = cloudflare.domain(domain)
        token = cf_token(uid, account)
        if not token:
            raise nanvps.APIError("حساب کلودفلر در دسترس نیست.")
        zones = [z for z in await cloudflare.zones(token) if cloudflare.is_subdomain(domain, z["name"])]
        if len(zones) != 1:
            raise nanvps.APIError("زون یکتا برای این ساب پیدا نشد.")
        patch = dict(account=account, domain=domain, zone=zones[0]["id"])
        _, rows = await cycle_records(uid, {**plan, **patch})
        if list(rows.values()) != [plan["ip"]]:
            raise nanvps.APIError("ساب باید فقط یک رکورد A بدون پروکسی با IP سرور فعلی داشته باشد.")
        patch["record"] = next(iter(rows))
        await cycle_origin(uid, plan, 0)
        cycle_available(uid, None, domain, exclude=plan["cycle_id"])
        return patch
    except (ValueError, InvalidToken, cloudflare.APIError):
        raise nanvps.APIError("نام ساب و دسترسی حساب کلودفلر را بررسی کن.") from None


async def cycle_preview(msg, state, plan, changes, detail):
    state.update(step="edit_confirm", changes=changes)
    await msg.reply_text(f'{plan["domain"]}\n{detail}\nذخیره شود؟ چرخه تا زدن «ادامه» متوقف می‌ماند.',
                         reply_markup=nonce_keyboard(state, [[("✅ ذخیره", "edsave"), ("لغو", "edit")]], "nx"))


async def cycle_edit_text(msg, uid, state, value):
    try:
        plan = cycle_rate_plan(uid, state)
        field = state["edit_field"]
        if field == "domain":
            account, label = state["edit_account"]
            changes = await cycle_edit_dns(uid, plan, account, value)
            detail = (f'حساب جدید · {label}\nساب · {plan["domain"]} ← {changes["domain"]}\n'
                      f'IP فعلی · {plan["ip"]}\nرکورد قبلی دست‌نخورده می‌ماند. '
                      'هاست پاسارگارد باید از ساب انتخابی استفاده کند. تنظیمات پنل تغییر نمی‌کند.')
        elif field == "cap":
            value = value.replace("٫", ".")
            if not re.fullmatch(r"\d{1,5}(?:\.\d{1,8})?", value):
                raise nanvps.APIError("مبلغ دلاری مثل 2.5 بفرست.")
            cap = nanvps.amount(value)
            spent = plan.get("spent","0") if plan.get("day") == cycle_day() else "0"
            if not 0 < cap <= 10000 or cap < nanvps.amount(spent):
                raise nanvps.APIError(f"سقف باید مثبت، حداکثر ۱۰۰۰۰ و کمتر از هزینه امروز ({spent} دلار) نباشد.")
            changes = {"cap":str(cap)}
            detail = (f'سقف روزانه · {plan["cap"]} ← {cap} دلار\nهزینهٔ امروز {spent} دلار حفظ می‌شود. '
                      'اگر اعتبار باقی‌مانده کافی نباشد، خرید و تمدید متوقف می‌شوند.')
        elif field == "interval":
            if not value.isdecimal() or not 1 <= int(value) <= 21:
                raise nanvps.APIError("فاصلهٔ خرید باید ۱ تا ۲۱ ساعت باشد.")
            changes = {"interval":int(value)*3600}
            detail = f'فاصله خرید · {plan["interval"]//3600} ← {int(value)} ساعت'
            if plan["phase"] == "wait":
                changes["buy_at"] = plan["buy_at"]-plan["interval"]+changes["interval"]
                next_at = changes["buy_at"]
            else:
                next_at = plan["started"]+changes["interval"]
            clock = datetime.fromtimestamp(next_at,ZoneInfo("Asia/Tehran")).strftime("%m/%d %H:%M")
            detail += f"\nموعد عادی خرید بعدی به وقت تهران · {clock}\nاگر موعد گذشته باشد، پس از ادامه ممکن است خرید فوری انجام شود."
        elif field == "overlap":
            if not value.isdecimal() or not 1 <= int(value) <= 40:
                raise nanvps.APIError("هم‌پوشانی باید ۱ تا ۴۰ دقیقه باشد.")
            current = plan.get("next_overlap", plan["overlap"])
            changes = {"overlap" if plan["phase"] == "wait" else "next_overlap":int(value)*60}
            detail = f'هم‌پوشانی از خرید بعدی · {current//60} ← {int(value)} دقیقه'
        else:
            raise nanvps.APIError("دوباره منوی ویرایش را باز کن.")
        return await cycle_preview(msg, state, plan, changes, detail)
    except (nanvps.APIError, ValueError, InvalidToken) as exc:
        return await msg.reply_text(str(exc) if isinstance(exc,nanvps.APIError) else "ورودی نامعتبر است.",
                                    reply_markup=nonce_keyboard(state, [[("برگشت", "edit")]], "nx"))


async def cycle_editor(msg, uid, state, action):
    plan = cycle_load(uid, state["cycle_id"])
    if (not plan or state.get("version") != plan["version"] or plan["phase"] == "locked"
            or "buy_at" not in plan or (uid, plan["cycle_id"]) in CYCLE_BUSY):
        raise nanvps.APIError("چرخه تغییر کرده، قفل است یا در حال اجراست. دوباره باز کن.")
    if action == "edit" and not plan["paused"]:
        return await msg.reply_text(f'{plan["domain"]}\nبرای ویرایش، چرخه و تمدید خودکار موقتاً متوقف می‌شوند. '
                                    'بعد از ویرایش «ادامه» را بزن. انقضای سرور تغییر نمی‌کند.',
                                    reply_markup=nonce_keyboard(state, [[("توقف و ویرایش", "edpause"),
                                                                         ("لغو", "cycles")]], "nx"))
    if action == "edpause" and not plan["paused"]:
        plan.update(paused=True, version=secrets.token_hex(8))
        cycle_save(uid, plan)
        state["version"] = plan["version"]
        action = "edit"
    plan = cycle_rate_plan(uid, state)
    if action == "edit":
        for key in ("changes","edit_field","edit_account","edit_form","edit_catalog","edit_city","edit_quote","choices"):
            state.pop(key, None)
        state["step"] = "edit_menu"
        rows = [[("⏱ فاصله خرید","edinterval"),("هم‌پوشانی","edoverlap")],
                [("💰 سقف روزانه","edcap"),("سقف خرید","ratebuy")],
                *cycle_renew_controls(plan),
                [("🌍 پلن، کشور، شهر و سیستم‌عامل","edspec")]]
        note = "چرخه متوقف است. پس از ویرایش به جزئیات برگرد و «ادامه» را بزن."
        if plan["phase"] == "wait":
            rows.append([("☁️ حساب کلودفلر و ساب‌دامنه","eddns")])
        else:
            note += "\nتغییر حساب و ساب پس از پایان انتقال ممکن است. تغییر پلن و زمان‌بندی از خرید بعدی اعمال می‌شود."
        rows.append([("برگشت به جزئیات","cycles")])
        account = dict(cf_accounts(uid)).get(plan.get("account"), "در دسترس نیست")
        return await msg.reply_text(cycle_edit_summary(plan)+f"\nکلودفلر · {account}\n"+note, reply_markup=nonce_keyboard(state, rows, "nx"))
    if action == "edsave" and state.get("step") == "edit_confirm":
        changes = state["changes"]
        if "domain" in changes:
            verified = await cycle_edit_dns(uid, plan, changes["account"], changes["domain"])
            if verified != changes:
                raise nanvps.APIError("رکورد تغییر کرده است. دوباره انتخاب کن.")
        if "form" in changes:
            quote = await cycle_price(changes["form"])
            if not quote or quote > cycle_rate(plan,"buy") or quote > nanvps.amount(plan["cap"]):
                raise nanvps.APIError(f"قیمت فعلی {quote} دلار است. سقف خرید یا روزانه را بررسی کن.")
            if quote != state["edit_quote"]:
                raise nanvps.APIError("قیمت از زمان پیش‌نمایش تغییر کرد. پلن را دوباره انتخاب کن.")
        plan = cycle_rate_plan(uid, state)
        plan.update(changes)
        if plan["phase"] == "wait":
            plan["due"] = int(time.time())
        plan.update(version=secrets.token_hex(8),note="تنظیمات ذخیره شد. برای فعال‌سازی «ادامه» را بزن.")
        cycle_save(uid,plan)
        state.pop("changes")
        return await cycle_ui(msg,uid,state,"cycles",plan["key"])
    prompts = {"edinterval":"فاصلهٔ خرید را به ساعت (۱ تا ۲۱) بفرست.",
               "edoverlap":"هم‌پوشانی را به دقیقه (۱ تا ۴۰) بفرست.",
               "edcap":"سقف روزانهٔ این چرخه را به دلار بفرست."}
    if action in prompts:
        state.update(step="edit_input",edit_field=action[2:])
        return await msg.reply_text(prompts[action], reply_markup=nonce_keyboard(state, [[("لغو","edit")]], "nx"))
    if action == "eddns":
        state.update(step="edit_pick",choices=("account","حساب کلودفلر",cf_accounts(uid)))
        return await nan_picker(msg,state)
    if action == "edspec":
        catalog = (await nanvps.commerce("/catalog"))["vps"]
        catalog["plans"] = [item for item in catalog["plans"] if not item.get("ipv6Only")]
        for region in catalog["regions"]:
            country = region.get("country") or region.get("countryCode")
            if country:
                region["city"] = f'{country} · {region["city"]}'
        form = {"type":"vps","hours":1}
        state.update(step="edit_pick", edit_catalog=catalog, edit_form=form, choices=nanvps.options(catalog,form))
        return await nan_picker(msg,state)
    if state.get("step") == "edit_pick":
        if action.startswith("more"):
            return await nan_picker(msg,state,int(action[4:]))
        field, _, choices = state["choices"]
        if action.startswith("pick") and int(action[4:]) < len(choices):
            value, label = choices[int(action[4:])]
            if field == "account":
                state.update(step="edit_input",edit_field="domain",edit_account=(value,label))
                return await msg.reply_text(f'ساب کامل را بفرست. برای حفظ ساب فعلی همین را بفرست\n{plan["domain"]}',
                                            reply_markup=nonce_keyboard(state, [[("لغو","edit")]], "nx"))
            form = {**state["edit_form"],field:value}
            if field == "region":
                state["edit_city"] = label
            if field != "os":
                state.update(edit_form=form,choices=nanvps.options(state["edit_catalog"],form))
                return await nan_picker(msg,state)
            quote = await cycle_price(form)
            if not quote or quote > cycle_rate(plan,"buy") or quote > nanvps.amount(plan["cap"]):
                return await msg.reply_text(f"قیمت {quote} دلار با سقف خرید یا روزانه سازگار نیست. "
                                            "برای تغییر سقف به ویرایش برگرد.",
                                            reply_markup=nonce_keyboard(state, [[("برگشت","edit")]], "nx"))
            state["edit_quote"] = quote
            changes = dict(form=form, city=state["edit_city"], os_name=label)
            detail = (f'از خرید بعدی · {form["plan"]} · {changes["city"]} · {label}\n'
                      f'استعلام یک ساعت {quote} دلار · سقف خرید {plan["price"]} دلار\nسرور فعلی تغییر نمی‌کند.')
            return await cycle_preview(msg,state,plan,changes,detail)
    raise nanvps.APIError("این مرحله منقضی شده است. دوباره ویرایش را باز کن.")


async def cycle_ui(msg, uid, state, action, key):
    if action.startswith("ed") or (state.get("step") == "edit_pick" and action.startswith(("pick", "more"))):
        return await cycle_editor(msg, uid, state, action)
    if action.startswith("cpage"):
        return await cycle_list(msg, uid, state, int(action[5:]))
    if action == "ccap":
        state.clear()
        state.update(step="cycle_cap", key=0)
        return await msg.reply_text("سقف روزانه مجموع خرید و تمدید همه چرخه‌ها را به دلار بفرست. "
                                    "برای برداشتن سقف مشترک «نامحدود» بفرست. "
                                    "کمبود سقف، چرخه نیازمند پرداخت و تمدید آن را متوقف می‌کند.",
                                    reply_markup=nonce_keyboard(state, [[("لغو", "cpage0")]], "nx"))
    if action in ("ratebuy", "raterenew", "rateswitch", "ratedaily", "rateok"):
        plan = cycle_rate_plan(uid, state)
        if action == "ratedaily":
            enable = not daily_renewals(plan)
            state.update(step="rate_confirm", rate_kind="daily", rate=enable)
            if enable:
                detail = (f'تمدید فعلی و جایگزین فقط با سقف روزانهٔ {plan["cap"]} دلار انجام شود؟ '
                          'حتی یک تمدید می‌تواند تمام بودجهٔ باقی‌مانده را مصرف کند. '
                          'سقف ساعتی تمدید و تعویض بر اساس قیمت نادیده گرفته می‌شوند. '
                          'سقف مشترک روزانه، سقف خرید و زمان‌بندی خرید تغییر نمی‌کنند.')
            else:
                detail = "محدودیت قبلی برگردد؟ " + renewal_description(dict(plan, daily_renewals=False))
            return await msg.reply_text(f'{plan["domain"]}\n{detail}\nپس از تأیید «ادامه» را بزن.',
                reply_markup=nonce_keyboard(state, [[("تأیید تغییر", "rateok"), ("لغو", "cycles")]], "nx"))
        if action == "rateok":
            if state.get("step") != "rate_confirm":
                raise nanvps.APIError("تأیید منقضی شده است.")
            # Freeze the legacy renewal ceiling before changing the purchase price.
            plan["renew_limit"] = str(cycle_normal_limit(plan))
            rate = state.pop("rate")
            if state["rate_kind"] == "daily":
                plan["daily_renewals"] = rate
                if plan["phase"] == "wait":
                    plan["due"] = int(time.time())
            elif state["rate_kind"] == "switch":
                if rate is None:
                    plan.pop("replace_at", None)
                else:
                    plan["replace_at"] = rate
                if plan["phase"] == "wait":
                    plan["due"] = int(time.time())
            else:
                plan["price" if state["rate_kind"] == "buy" else "renew_limit"] = rate
            plan.update(version=secrets.token_hex(8), note="سقف ذخیره شد. برای راه‌اندازی «ادامه» را بزن.")
            cycle_save(uid, plan)
            action = "cycles"
        else:
            kind = action[4:]
            if daily_renewals(plan) and kind != "buy":
                raise nanvps.APIError("ابتدا حالت تمدید فقط با سقف روزانه را خاموش کن.")
            if kind == "renew" and "replace_at" in plan:
                raise nanvps.APIError("ابتدا تعویض بر اساس قیمت را خاموش کن.")
            state.update(step="rate_input", rate_kind=kind)
            if kind == "switch":
                return await msg.reply_text(
                    f'آستانهٔ تعویض · {plan.get("replace_at", "خاموش")}\nمبلغ دلاری یک ساعت، مثلاً 0.08، یا «خاموش» را بفرست. '
                    'زیر آستانه تمدید و از خود آستانه به بالا جایگزین خریده می‌شود.',
                    reply_markup=nonce_keyboard(state, [[("لغو", "cycles")]], "nx"))
            label = "خرید" if kind == "buy" else "تمدید هر سرور (فعلی و جایگزین)"
            return await msg.reply_text(f'سقف فعلی {label} · {cycle_rate(plan, kind)} دلار\n'
                                        "سقف جدید یک ساعت را به دلار بفرست. نمونه 0.02",
                                        reply_markup=nonce_keyboard(state, [[("لغو", "cycles")]], "nx"))
    if action == "cycles" and "cycle_id" not in state:
        plans = cycle_plans(uid)
        if len(plans) != 1:
            return await cycle_list(msg, uid, state)
        state["cycle_id"] = plans[0]["cycle_id"]
    if action.startswith("plan"):
        if not 0 < int(action[4:]) < 2**63:
            raise nanvps.APIError("شناسه چرخه معتبر نیست.")
        state["cycle_id"] = int(action[4:])
        action = "cycles"
    current = cycle_load(uid, state["cycle_id"]) if "cycle_id" in state else None
    if action == "cycles":
        if not current:
            return await cycle_list(msg, uid, state)
        state.update(step="cycle_menu", key=current["key"], version=current["version"])
        rows = [[("🔄 تازه‌سازی زمان باقی‌مانده", "cycles")],
                [("▶️ ادامه" if current["paused"] else "⏸ توقف", "toggle")],
                [("حذف برنامه بدون تغییر DNS یا سرورها", "drop")],
                [("همه چرخه‌ها و سقف مشترک", f"cpage{state.get('page', 0)}")], [("برگشت", "list")]]
        rates = ""
        if "buy_at" in current and "price" in current and "renew_price" in current:
            rates = f'خرید تا {current["price"]} دلار · {renewal_description(current)}\n'
            if current["phase"] != "locked":
                rows.insert(2, [("✏️ ویرایش چرخه", "edit")])
                if current["paused"]:
                    rows[2:2] = [*cycle_renew_controls(current), [("سقف خرید", "ratebuy")]]
        funds = "نامشخص"
        try:
            funds = await nanvps.balance(nanvps.wallet(ADMIN_DB, SERVER_CIPHER, uid))
        except nanvps.APIError:
            pass
        prefixes = ("", "new_") if current.get("new_key") else ("",)
        servers = "\n".join(await asyncio.gather(*(cycle_remaining(uid, current, x) for x in prefixes)))
        today = current.get("day") == cycle_day()
        due = datetime.fromtimestamp(current["due"], ZoneInfo("Asia/Tehran")).strftime("%m/%d %H:%M")
        await msg.reply_text(f'{current["domain"]} · {current["city"]}\n{servers}\n'
            f'{"متوقف" if current["paused"] else "فعال"} · {current.get("note","انتظار برای خرید")}\n'
            f'موعد مرحله بعد به وقت تهران: {due}\n'
            f'امروز: {current.get("count",0) if today else 0} خرید · {current.get("spent","0") if today else 0} از {current["cap"]} دلار\n'
            f'{rates}موجودی: {funds} دلار', reply_markup=nonce_keyboard(state, rows, "nx"))
        return
    if action in ("toggle", "drop"):
        if not current or state.get("version") != current["version"] or (uid, current["cycle_id"]) in CYCLE_BUSY:
            raise nanvps.APIError("برنامه در حال اجرا یا تغییر است. دوباره باز کن.")
        if action == "drop":
            with ADMIN_DB:
                ADMIN_DB.execute("DELETE FROM nan_cycles WHERE user_id=? AND id=?", (uid, current["cycle_id"]))
        else:
            if "buy_at" not in current:
                raise nanvps.APIError("برنامه قدیمی را حذف کن و چرخه ساعتی بساز.")
            if current["phase"] == "locked":
                raise nanvps.APIError("نتیجه عملیات قطعی نیست. سفارش و DNS را دستی بررسی کن و برنامه را دوباره بساز.")
            current["paused"] = not current["paused"]
            current["version"] = secrets.token_hex(8)
            cycle_save(uid, current)
        return await cycle_list(msg, uid, state, state.get("page", 0))
    if action == "cycle":
        cycle_available(uid, key)
        choices = cf_accounts(uid)
        if not choices:
            raise nanvps.APIError("اول حساب کلودفلر را ثبت کن.")
        state.update(step="cycle_choose", choices=("account", "حساب کلودفلر", choices))
        return await nan_picker(msg, state)
    if action.startswith(("more", "pick")) and state.get("step") != "cycle_choose":
        raise nanvps.APIError("مرحله انتخاب منقضی شده است.")
    if action.startswith("more"):
        return await nan_picker(msg, state, int(action[4:]))
    if action == "confirm" and state["step"] == "cycle_confirm":
        p = state["draft"]
        p.update(version=secrets.token_hex(8), buy_at=int(time.time())+p["interval"], due=int(time.time()))
        cycle_save(uid, p)
        state.clear()
        return await msg.reply_text(f'✅ چرخه {p["domain"]} فعال شد. اولین خرید پس از فاصلهٔ انتخابی است.',
            reply_markup=InlineKeyboardMarkup([[colored_button("مدیریت چرخه‌ها", "nan:cycles")]]))
    field, _, choices = state["choices"]
    if not action.startswith("pick") or int(action[4:]) >= len(choices):
        raise nanvps.APIError("انتخاب نامعتبر است.")
    value, label = choices[int(action[4:])]
    if field == "account":
        state.update(step="cycle_input", account=value)
        state.pop("nonce", None)
        return await msg.reply_text("ساب کامل، فاصله خرید به ساعت، هم‌پوشانی به دقیقه (۱ تا ۴۰)، سقف دلار روزانه را با فاصله بفرست. نمونه\nweb1.example.com 3 5 5")
    state["form"][field] = value
    state["labels"].append(label)
    if field != "os":
        state["choices"] = nanvps.options(state["catalog"], state["form"])
        return await nan_picker(msg, state)
    p = state["draft"]
    state["form"]["hours"] = 1
    price = await cycle_price(state["form"])
    if not price or max(price, nanvps.amount(p["renew_price"])) > nanvps.amount(p["cap"]):
        raise nanvps.APIError("سقف روزانه از هزینه یک خرید کمتر است.")
    p.update(form=state["form"], price=str(price), city=state["labels"][1], os_name=label)
    state["step"] = "cycle_confirm"
    await msg.reply_text("\n".join(state["labels"]) +
        f'\n{p["domain"]} · {p["ip"]}\nهر {p["interval"]//3600} ساعت خرید یک‌ساعته به قیمت {price} دلار'
        f' · تمدیدهای یک‌ساعته تا {max(price,nanvps.amount(p["renew_price"]))} دلار برای هر ساعت'
        f' · سقف روزانه {p["cap"]} دلار\nبعد از {p["overlap"]//60} دقیقه هم‌پوشانی رکورد قبلی حذف و سرور قبلی خاموش می‌شود.'
        '\nبرای پوشش زمان هم‌پوشانی ممکن است هر دو سرور یک ساعت اضافه تمدید شوند. خرید و تمدید تا توقف برنامه تکرار می‌شوند. توقف چرخه تمدید را هم متوقف می‌کند.',
        reply_markup=nonce_keyboard(state, [[("تأیید خریدهای دوره‌ای", "confirm")], [("لغو", "list")]], "nx"))


async def cycle_price(form):
    quote = await nanvps.commerce("/price", params={k:v for k,v in form.items() if k != "os"})
    return nanvps.amount(quote["priceUsd"])


CYCLE_BUSY = set()
CYCLE_MIN_REMAINING = 300
CYCLE_OVERLAP_MARGIN = CYCLE_MIN_REMAINING + 60  # two scheduler ticks for jitter


def cycle_renewal_pending(p, prefix, expiry, now):
    marker = prefix + "renewed_from"
    if marker not in p:
        return False
    if expiry > p[marker]:
        # Keep the last paid expiry as a guard against later stale responses.
        p.pop(prefix + "confirm_by", None)
        return False
    # Poll only. A stale order response must never trigger a second payment.
    if now >= min(p.get(prefix + "confirm_by", 0), expiry - 60):
        raise nanvps.APIError("افزایش زمان سفارش هنوز تأیید نشده است. انقضا را بررسی کن.")
    p["due"] = now + 30
    return True


def cycle_install(ip, server, core):
    client = connect(ip, 22, server.get("username") or "root", server["password"])
    try:
        status, node, error = install_node(client, "")
        if status:
            raise nanvps.APIError(error)
        try:
            return dict(registration_node(ip, node), core_config_id=core)
        except (KeyError, ValueError):
            raise nanvps.APIError("پروتکل یا پورت نود معتبر نیست.") from None
    finally:
        client.close()


async def cycle_health(ip):
    nodes, results = await host_checks.ping_iran(ip)
    if host_monitor.ping_status(nodes, results) != "ok":
        raise nanvps.APIError("پینگ ایران تأیید نشد.")


def cycle_expiry(order):
    return int(datetime.fromisoformat(order["expiresAt"].replace("Z", "+00:00")).timestamp())


def cycle_renew_price(order):
    extension = order.get("extend") or {}
    price = (extension.get("prices") or {}).get("1")
    if extension.get("unit", "hours") != "hours" or not price or nanvps.amount(price) <= 0:
        raise nanvps.APIError("تمدید یک‌ساعته برای این سفارش ارائه نشده است.")
    return nanvps.amount(price)


def cycle_expensive(plan, order):
    return not daily_renewals(plan) and "replace_at" in plan and cycle_renew_price(order) >= cycle_rate(plan, "renew")


def cycle_review(plan, expiry):
    # Check early enough for a replacement, but don't renew a cheap lease early.
    lead = plan["overlap"] + CYCLE_OVERLAP_MARGIN + 480 if "replace_at" in plan and not daily_renewals(plan) else 600
    return expiry - lead


def cycle_window(plan, origin, now):
    overlap = plan["overlap"]
    if cycle_expensive(plan, origin):
        # Preserve at least 2 minutes for final health checks when the lease is short.
        available = cycle_expiry(origin) - now - 120
        if available < 60:
            raise nanvps.APIError("برای انتقال امن زمان کافی نیست. جایگزین موجود است. DNS و انقضا را بررسی کن.")
        overlap = min(overlap, available)
    return overlap


async def cycle_tick(uid, p, now):
    phase = p["phase"]
    if phase == "locked":
        raise nanvps.APIError("اجرای قبلی قطع شد. قبل از خرید مجدد سفارش‌ها و DNS را بررسی کن.")
    if p["form"].get("hours") != 1 or "buy_at" not in p:
        raise nanvps.APIError("برنامه قدیمی ۲۴ساعته متوقف شد. آن را حذف و چرخه ساعتی بساز.")
    url, auth, core = cycle_panel(uid)
    if (url, core, cycle_wallet(uid)) != (p["panel"], p["core"], p["wallet"]):
        raise nanvps.APIError("حساب یا تنظیمات پنل تغییر کرده است.")
    token, rows = await cycle_records(uid, p)
    expected = {p["record"]: p["ip"]}
    if phase == "overlap":
        expected[p["new_record"]] = p["new_ip"]
    if rows != expected:
        raise nanvps.APIError("رکوردهای دامنه تغییر کرده‌اند.")
    origin = await cycle_origin(uid, p, 0)

    def lock():
        p["phase"] = "locked"
        cycle_save(uid, p)

    async def payment(target=None, prefix=""):
        renew = target is not None
        price = cycle_renew_price(target) if renew else await cycle_price(p["form"])
        ceiling = cycle_rate(p, "renew" if renew else "buy")
        label = ("تمدید جایگزین" if prefix else "تمدید فعلی") if renew else "خرید"
        day = cycle_day()
        if p.get("day") != day:
            p.update(day=day, spent="0", count=0)
        total = nanvps.amount(p["spent"]) + price
        wallet = nanvps.wallet(ADMIN_DB, SERVER_CIPHER, uid)
        if not price:
            raise nanvps.APIError(f"قیمت {label} صفر است. استعلام را بررسی کن.")
        if renew and cycle_expensive(p, target):
            raise nanvps.APIError(f"{label} · {price} دلار به آستانه {ceiling} رسیده است. جایگزین موجود است. خرید تکراری انجام نشد.")
        if ceiling is not None and price > ceiling:
            raise nanvps.APIError(f"{label} · قیمت {price} دلار بیشتر از سقف ساعتی {ceiling} دلار است.")
        if total > nanvps.amount(p["cap"]):
            raise nanvps.APIError(f'{label} · هزینه امروز {p["spent"]} + {price} بیشتر از سقف روزانه {p["cap"]} دلار است.')
        if not user_has_access(uid) or cycle_wallet(uid) != p["wallet"]:
            raise nanvps.APIError("دسترسی یا کلید موجودی تغییر کرده است.")
        if await nanvps.balance(wallet) < price:
            raise nanvps.APIError("موجودی کافی نیست.")
        if cycle_day() != day or not user_has_access(uid) or cycle_wallet(uid) != p["wallet"]:
            raise nanvps.APIError("زمان یا دسترسی تغییر کرده است. وضعیت را بررسی کن.")
        if renew:
            previous_expiry = cycle_expiry(target)
            remote, _, bearer = nanvps.credentials(ADMIN_DB, SERVER_CIPHER, uid, p[prefix+"key"])
            if remote != p[prefix+"remote"]:
                raise nanvps.APIError("شناسه سرویس تغییر کرده است.")
            cycle_charge(uid, day, price, p)
            result = await nanvps.commerce("/extend", bearer=bearer,
                body=dict(hours=1, balanceToken=wallet, payinCurrency="BALANCE"))
            if result.get("orderId") != remote:
                raise nanvps.APIError("نتیجه تمدید نامشخص است. وضعیت را دستی بررسی کن.")
            actual = nanvps.amount(result.get("priceUsd", price))
            cycle_charge(uid, day, actual-price)
            p[prefix+"renewed_from"] = previous_expiry
            p[prefix+"confirm_by"] = int(time.time()) + 180
            p.update(phase=phase, due=int(time.time())+30, spent=str(total-price+actual))
            if actual > price:
                if not daily_renewals(p):
                    raise nanvps.APIError("مبلغ تمدید بیش از استعلام بود. تراکنش را بررسی کن.")
                shared_cap, shared_spent = cycle_budget(uid, day)
                if (nanvps.amount(p["spent"]) > nanvps.amount(p["cap"]) or
                        (shared_cap is not None and shared_spent > nanvps.amount(shared_cap))):
                    raise nanvps.APIError(f"برداشت واقعی تمدید {actual} دلار بود و از سقف روزانه عبور کرد. تراکنش را بررسی کن.")
            return f'تمدید یک ساعت · {nan_address(target)} · {actual} دلار'
        cycle_charge(uid, day, price, p)
        return price, wallet, total, day

    if phase == "wait":
        expiry = cycle_expiry(origin)
        if cycle_renewal_pending(p, "", expiry, now):
            return
        # Leave enough prepaid time for provisioning; recheck both leases before DNS overlap.
        reserve = 2520 if now >= p["buy_at"] else 600
        renew = expiry <= now + reserve
        review = cycle_review(p, expiry)
        switch = (renew or now >= review) and cycle_expensive(p, origin)
        if not switch:
            if renew:
                return await payment(origin)
            if now < p["buy_at"]:
                p["due"] = min(review if review > now else expiry - 600, p["buy_at"])
                return
        elif expiry - int(time.time()) < 180:
            raise nanvps.APIError("کمتر از سه دقیقه تا انقضا مانده و انتقال امن ممکن نیست. وضعیت سرور را دستی بررسی کن.")
        price, wallet, total, day = await payment()
        result = await nanvps.commerce("/buy", body=dict(p["form"], balanceToken=wallet, payinCurrency="BALANCE"))
        key = nanvps.store_purchase(ADMIN_DB, SERVER_CIPHER, uid, result)
        actual = nanvps.amount(result.get("priceUsd", price))
        cycle_charge(uid, day, actual-price)
        p.update(new_key=key, new_remote=result["orderId"], started=now, phase="delivery", due=now+30,
                 spent=str(total-price+actual), count=p["count"]+1)
        if actual > price:
            raise nanvps.APIError("مبلغ خرید بیش از استعلام بود. سفارش ذخیره شد. تراکنش را بررسی کن.")
        reason = (f'تمدید {cycle_renew_price(origin)} دلار · آستانه {p["replace_at"]} دلار · ' if switch else "")
        return reason + f'خرید {p["city"]} · {actual} دلار · در انتظار آماده‌سازی'
    _, order = await nan_order(uid, p["new_key"])
    ip, server = nan_address(order), order.get("server") or {}
    if order["orderId"] != p["new_remote"] or order["status"] in ("expired","cancelled","error","refunded","destroyed"):
        raise nanvps.APIError("سفارش جدید قابل استفاده نیست.")
    if phase != "overlap" and now > p["started"]+2400:
        raise nanvps.APIError("مهلت آماده‌سازی تمام شد. سرویس جدید را دستی بررسی کن.")
    if not ip or server.get("state") != "running" or order["status"] != "active":
        if phase != "delivery":
            raise nanvps.APIError("سرویس جدید فعال نیست.")
        p["due"] = now+30
        return
    if phase == "check":
        for prefix, target in (("", origin), ("new_", order)):
            if cycle_renewal_pending(p, prefix, cycle_expiry(target), now):
                return
    if cycle_expiry(order) <= now + CYCLE_MIN_REMAINING:
        raise nanvps.APIError("زمان کافی برای انتقال به سرویس جدید باقی نمانده است.")
    new_rate = cycle_renew_price(order)
    if not daily_renewals(p) and "replace_at" not in p and new_rate > cycle_rate(p, "renew"):
        raise nanvps.APIError(f'تمدید جایگزین · قیمت {new_rate} دلار بیشتر از سقف ساعتی {cycle_rate(p, "renew")} دلار است.')
    if ":" in ip or ip == p["ip"] or p.get("new_ip",ip) != ip:
        raise nanvps.APIError("IPv4 جدید معتبر نیست.")
    if phase == "delivery":
        # A running VM may still be booting. Only retry read-only readiness checks.
        try:
            if not server.get("password"):
                raise nanvps.APIError("رمز SSH آماده نیست.")
            await cycle_health(ip)
        except (nanvps.APIError, host_checks.CheckError):
            if now >= p.setdefault("ready_by", min(p["started"] + 2400, now + 180)):
                raise
            p["due"] = now + 30
            return
        p.pop("ready_by", None)
        lock()
        node = await asyncio.to_thread(cycle_install, ip, server, core)
        async with pasarguard.connect(url, auth) as panel:
            await panel.ensure_node(node)
        p.update(phase="check", new_ip=ip, due=int(time.time())+30)
        return f"پینگ ایران موفق · نود {ip} ثبت شد. در انتظار اتصال پنل"
    async with pasarguard.connect(url, auth) as panel:
        connected = any(n["address"] == ip and n["status"] == "connected" and n.get("core_config_id") == core
                        for n in await panel.nodes())
    if not connected:
        if phase == "check":
            p["due"] = now+30
            return
        raise nanvps.APIError("نود جدید در پنل متصل نیست.")
    await cycle_health(ip)
    token, rows = await cycle_records(uid, p)
    if rows != expected or not user_has_access(uid):
        raise nanvps.APIError("دسترسی یا رکوردها تغییر کرده‌اند.")
    if phase == "check":
        # Only publish the second A record once both leases cover the entire window.
        checked_at = int(time.time())
        window = cycle_window(p, origin, checked_at)
        deadline = checked_at + window + CYCLE_OVERLAP_MARGIN
        for prefix, target in (("", origin), ("new_", order)):
            if not prefix and cycle_expensive(p, origin):
                continue  # The origin already covers the bounded window. Do not renew it.
            expiry = cycle_expiry(target)
            if expiry <= deadline:
                return await payment(target, prefix)
        lock()
        response = await cloudflare.request("POST", cloudflare.records_path(p["zone"]), token,
            payload=dict(type="A", name=p["domain"], content=ip, proxied=False, ttl=60))
        record = response["result"]
        if record["content"] != ip or record["id"] == p["record"]:
            raise nanvps.APIError("ثبت رکورد جدید تأیید نشد.")
        due = int(time.time()) + window
        if cycle_expensive(p, origin):
            due = min(due, cycle_expiry(origin)-120)
        p.update(phase="overlap", new_record=record["id"], due=due)
        short = "هم‌پوشانی به دلیل نزدیک بودن انقضا کوتاه شد. " if window < p["overlap"] else ""
        return short + f'هم‌پوشانی شروع شد · {p["ip"]} + {ip}'
    if phase != "overlap":
        raise nanvps.APIError("مرحله نامعتبر است.")
    lock()
    await cloudflare.request("DELETE", cloudflare.records_path(p["zone"], p["record"]), token)
    _, remaining = await cycle_records(uid, p)
    if remaining != {p["new_record"]: ip}:
        raise nanvps.APIError("حذف رکورد قبلی تأیید نشد. سرور خاموش نشد.")
    await cycle_origin(uid, p, 0)
    _, _, old_token = nanvps.credentials(ADMIN_DB, SERVER_CIPHER, uid, p["key"])
    await nanvps.request(old_token, "stop")
    old = p["ip"]
    for field in ("key","remote","ip","record"):
        p[field] = p.pop("new_"+field)
    p.pop("renewed_from", None)
    if "new_renewed_from" in p:
        p["renewed_from"] = p.pop("new_renewed_from")
    if "next_overlap" in p:
        p["overlap"] = p.pop("next_overlap")
    p.update(phase="wait", buy_at=p["started"]+p["interval"],
             due=min(cycle_review(p, cycle_expiry(order)), p["started"]+p["interval"]))
    return f"رکورد {old} حذف و درخواست توقف آن ثبت شد. IP فعال {ip}"


async def dispatch_nan_cycles(context):
    # A long SSH install must not block future ticks for other plans.
    context.application.create_task(nan_cycle_job(context))


async def nan_cycle_job(context):
    rows = ADMIN_DB.execute("SELECT user_id,id FROM nan_cycles").fetchall()
    await asyncio.gather(*(run_nan_cycle(context, uid, cid) for uid, cid in rows))


async def run_nan_cycle(context, uid, cid):
    if (uid, cid) in CYCLE_BUSY or not user_has_access(uid):
        return
    p = cycle_load(uid, cid)
    now = int(time.time())
    if not p or p["paused"] or (p["due"] > now and "buy_at" in p):
        return
    if p.get("remote") in NAN_BATCHES or p.get("new_remote") in NAN_BATCHES:
        return
    CYCLE_BUSY.add((uid, cid))
    try:
        try:
            note = await cycle_tick(uid, p, now)
        except Exception as exc:
            p["paused"] = True
            note = "توقف چرخه و تمدید خودکار؛ انقضای سرویس را بررسی کن · " + (str(exc) if isinstance(exc, nanvps.APIError)
                else "سفارش، اتصال پنل و DNS را بررسی کن. " + type(exc).__name__)
        if note:
            p["note"] = note
        p["version"] = secrets.token_hex(8)
        cycle_save(uid, p)
        if note:
            try:
                await context.bot.send_message(chat_id=uid, text=f'NanVPS · {p["domain"]}\n{note}')
            except TelegramError:
                pass
    finally:
        CYCLE_BUSY.discard((uid, cid))


async def nan_picker(msg, state, page=0):
    field, title, choices = state["choices"]
    start = page * 8
    if start >= len(choices):
        raise nanvps.APIError("گزینه‌ای در دسترس نیست.")
    rows = [[(label, f"pick{i}")] for i, (_, label) in enumerate(choices[start:start+8], start)]
    pages = []
    if page:
        pages.append(("قبلی", f"more{page-1}"))
    if start + 8 < len(choices):
        pages.append(("بعدی", f"more{page+1}"))
    if pages:
        rows.append(pages)
    if field == "hours" and state.get("hourly"):
        rows.append([("⏱ تمدید ساعتی پشت‌سرهم", "hourly")])
    rows.append([("انصراف", "edit" if state.get("step") == "edit_pick" else "list")])
    hint = " برای جست‌وجو نماد ارز مثل USDT را بفرست." if field == "coin" else ""
    await msg.reply_text(f"NanVPS · {title} را انتخاب کن." + hint, reply_markup=nonce_keyboard(state, rows, "nx"))


# One manual batch per provider order, including orders shared across accounts.
NAN_BATCHES = {}


def batch_expiry(order):
    try:
        expiry = cycle_expiry(order)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise nanvps.APIError("زمان انقضای سرویس مشخص نیست.") from None
    if order.get("status") != "active" or expiry <= time.time():
        raise nanvps.APIError("سرویس فعال نیست یا زمان آن تمام شده.")
    return expiry


async def batch_quote(msg, uid, state, value):
    if not value.isdecimal() or len(value) > 4 or int(value) < 1:
        return await msg.reply_text("تعداد ساعت را با یک عدد صحیح از ۱ تا ۹۹۹۹ بفرست.")
    count = int(value)
    try:
        name, order = await nan_order(uid, state["key"])
        expiry = batch_expiry(order)
        unit = cycle_renew_price(order)
        wallet_id = cycle_wallet(uid)
        funds = await nanvps.balance(nanvps.wallet(ADMIN_DB, SERVER_CIPHER, uid))
    except (nanvps.APIError, InvalidToken) as exc:
        return await msg.reply_text(str(exc) if isinstance(exc, nanvps.APIError) else "کلید ذخیره‌شده خوانده نشد.")
    total = unit * count
    label = name + " · " + (nan_address(order) or order["orderId"])
    text = (f"تمدید ساعتی پشت‌سرهم · {label}\n{count} پرداخت یک‌ساعته با نرخ فعلی {unit} دلار"
            f"\nجمع برآوردی {total} دلار · موجودی {funds} دلار")
    if funds < total:
        return await msg.reply_text(text + "\nموجودی کافی نیست. تعداد کمتری بفرست.",
                                    reply_markup=nonce_keyboard(state, [[("انصراف","refresh")]], "nx"))
    state.update(step="batch_confirm", count=count, limit=total, remote=order["orderId"],
                 expiry=expiry, wallet_id=wallet_id, label=label, deadline=time.monotonic()+300)
    await msg.reply_text(text + "\nپرداخت‌ها همین حالا انجام می‌شوند. اگر هزینهٔ مرحلهٔ بعد از مبلغ باقی‌مانده بیشتر شود، ادامه نمی‌دهم."
                         "\nاین تمدید دستی جدا از بودجهٔ چرخه است.",
                         reply_markup=nonce_keyboard(state, [[("✅ تأیید و پرداخت", "confirm")],
                                                             [("تغییر تعداد", "hourly"), ("لغو", "refresh")]], "nx"))


async def batch_verify(uid, key, remote, previous):
    # Poll the order only. Never resend a charge on a stale or missing response.
    for delay in (0, 2, 4, 8, 15, 30, 30, 30):
        if delay:
            await asyncio.sleep(delay)
        try:
            _, order = await nan_order(uid, key)
        except nanvps.APIError:
            continue
        if order["orderId"] != remote:
            raise nanvps.APIError("شناسهٔ سفارش تغییر کرده است.")
        expiry = batch_expiry(order)
        if expiry >= previous + 3600:
            return order
    raise nanvps.APIError("افزایش یک‌ساعتهٔ انقضا هنوز تأیید نشده است.")


async def run_hourly_batch(app, uid, job):
    key, remote, count = job["key"], job["remote"], job["count"]
    done, spent, expiry = 0, Decimal(0), job["expiry"]
    pending = False
    progress = None
    status = "✅ تمدید کامل شد."
    cancel = InlineKeyboardMarkup([[colored_button("⏹ توقف بعد از پرداخت جاری", "nan:halt:"+job["stop_id"])]])
    try:
        progress = await app.bot.send_message(uid, f"⏳ {job['label']} · شروع {count} تمدید یک‌ساعته", reply_markup=cancel)
        _, order = await nan_order(uid, key)
        while done < count:
            if job["stop"] or not app.running:
                status = "تمدیدهای باقی‌مانده متوقف شدند."
                break
            if order["orderId"] != remote or batch_expiry(order) != expiry:
                raise nanvps.APIError("سفارش یا زمان انقضا تغییر کرد. وضعیت را دوباره بررسی کن.")
            price = cycle_renew_price(order)
            if spent + price > job["limit"]:
                raise nanvps.APIError("قیمت مرحلهٔ بعد از بودجهٔ تأییدشده بیشتر است.")
            wallet = nanvps.wallet(ADMIN_DB, SERVER_CIPHER, uid)
            if cycle_wallet(uid) != job["wallet_id"] or await nanvps.balance(wallet) < price:
                raise nanvps.APIError("کلید موجودی تغییر کرده یا موجودی کافی نیست.")
            current, _, token = nanvps.credentials(ADMIN_DB, SERVER_CIPHER, uid, key)
            if current != remote or cycle_wallet(uid) != job["wallet_id"] or not user_has_access(uid):
                raise nanvps.APIError("سفارش، دسترسی یا کلید موجودی تغییر کرد.")
            if job["stop"] or not app.running:
                status = "تمدیدهای باقی‌مانده متوقف شدند."
                break
            pending = True
            result = await nanvps.commerce("/extend", bearer=token,
                body=dict(hours=1, balanceToken=wallet, payinCurrency="BALANCE"))
            if result.get("orderId") != remote:
                raise nanvps.APIError("شناسهٔ پاسخ تمدید معتبر نیست.")
            actual = nanvps.amount(result.get("priceUsd", price))
            order = await batch_verify(uid, key, remote, expiry)
            expiry = batch_expiry(order)
            pending = False
            spent += actual
            done += 1
            if spent > job["limit"]:
                raise nanvps.APIError("مبلغ برداشت‌شده از جمع تأییدشده بیشتر شد. پرداخت را بررسی کن.")
            if done < count:
                try:
                    await progress.edit_text(f"{job['label']}\n{done} از {count} تمدید تأیید شد · {spent} دلار",
                                             reply_markup=cancel)
                except TelegramError:
                    pass
    except Exception as exc:
        status = "⏸ " + (str(exc) if isinstance(exc, nanvps.APIError) else "تمدید متوقف شد. وضعیت سرویس را بررسی کن.")
        if pending:
            status += f"\nمرحلهٔ {done+1} تأیید نشد. قبل از تکرار، انقضا و تراکنش‌ها را بررسی کن."
    finally:
        NAN_BATCHES.pop(remote, None)
    if progress is not None:
        try:
            await progress.edit_reply_markup(reply_markup=None)
        except TelegramError:
            pass
    until = datetime.fromtimestamp(expiry, ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M")
    await app.bot.send_message(uid, f"{job['label']}\n{status}\nتأییدشده {done} از {count} ساعت · جمع {spent} دلار"
                               f"\nآخرین انقضای تأییدشده به وقت تهران · {until}",
                               reply_markup=InlineKeyboardMarkup([[colored_button("مشاهدهٔ سرویس", f"nan:view:{key}")]]))


def launch_hourly_batch(app, uid, state):
    job = dict(state, uid=uid, stop=False, stop_id=secrets.token_hex(8))
    state.clear()
    remote = job["remote"]
    if time.monotonic() > job["deadline"]:
        raise nanvps.APIError("مهلت تأیید تمام شده. دوباره تعداد ساعت را انتخاب کن.")
    if remote in NAN_BATCHES:
        raise nanvps.APIError("تمدید همین سرویس در حال اجراست.")
    for owner, cid in CYCLE_BUSY:
        plan = cycle_load(owner, cid)
        if plan and remote in (plan.get("remote"), plan.get("new_remote")):
            raise nanvps.APIError("چرخه در حال اجرای عملیات است. بعد از پایان این مرحله دوباره تلاش کن.")
    for plan in cycle_plans(uid):
        for prefix in ("", "new_"):
            if plan.get(prefix+"remote") != remote:
                continue
            if (plan.get("phase") == "locked" or
                    job["expiry"] <= plan.get(prefix+"renewed_from", 0)):
                raise nanvps.APIError("نتیجهٔ عملیات قبلی چرخه هنوز مشخص نیست. وضعیت سرویس را بررسی کن.")
    NAN_BATCHES[remote] = job
    app.create_task(run_hourly_batch(app, uid, job))


async def nan_quote(uid, state):
    form = state["form"]
    if state["key"]:
        _, order = await nan_order(uid, state["key"])
        prices = (order.get("extend") or {}).get("prices") or {}
        value = prices.get(str(form["hours"]))
    else:
        params = {k: v for k, v in form.items() if k != "os"}
        value = (await nanvps.commerce("/price", params=params)).get("priceUsd")
    price = nanvps.amount(value)
    if price <= 0:
        raise nanvps.APIError("قیمت قابل تأیید نیست.")
    return price


async def nan_checkout(msg, uid, state, action, key):
    wallet = nanvps.wallet(ADMIN_DB, SERVER_CIPHER, uid)
    fingerprint = hashlib.sha256(wallet.encode()).hexdigest()
    if action in ("buy", "extend"):
        state.clear()
        state.update(step="choose", key=key, wallet_id=fingerprint, labels=[], form={})
        if action == "extend":
            name, order = await nan_order(uid, key)
            prices = (order.get("extend") or {}).get("prices") or {}
            state["hourly"] = "1" in prices and order["extend"].get("unit", "hours") == "hours"
            state["labels"].append(name + " · " + (nan_address(order) or order["orderId"]))
            state["choices"] = ("hours", "مدت تمدید", [
                (int(h), f"{h} ساعت · {nanvps.amount(p)} USD") for h, p in prices.items() if h.isdigit()])
        else:
            state["form"]["type"] = "vps"
            state["catalog"] = (await nanvps.commerce("/catalog")).get("vps")
            state["choices"] = nanvps.options(state["catalog"], state["form"])
        return await nan_picker(msg, state)
    if fingerprint != state.get("wallet_id"):
        raise nanvps.APIError("کلید موجودی تغییر کرده است. دوباره شروع کن.")
    if action.startswith("more") and state.get("step") == "choose":
        return await nan_picker(msg, state, int(action[4:]))
    if action.startswith("pick") and state.get("step") == "choose":
        field, _, choices = state["choices"]
        index = int(action[4:])
        if index >= len(choices):
            raise nanvps.APIError("گزینه معتبر نیست.")
        value, label = choices[index]
        state["form"][field] = value
        state["labels"].append(label)
        if field != "hours":
            state["choices"] = nanvps.options(state["catalog"], state["form"])
            return await nan_picker(msg, state)
        state.pop("catalog", None)
        price = await nan_quote(uid, state)
        funds = await nanvps.balance(wallet)
        state.update(step="confirm_payment", price=price)
        title = "تمدید" if key else "خرید"
        rows = [[("انصراف", "list")]]
        if funds >= price:
            rows.insert(0, [(f"✅ تأیید {title} و پرداخت", "confirm")])
        await msg.reply_text(f"{title} NanVPS\n" + "\n".join(state["labels"]) +
                             f"\nهزینه: {price} دلار · موجودی: {funds} دلار" +
                             ("\nموجودی کافی نیست." if funds < price else ""),
                             reply_markup=nonce_keyboard(state, rows, "nx"))
        return
    if action != "confirm" or state.get("step") != "confirm_payment":
        raise nanvps.APIError("انتخاب معتبر نیست.")
    state.pop("nonce")
    state["step"] = "paying"
    if await nan_quote(uid, state) != state["price"] or await nanvps.balance(wallet) < state["price"]:
        raise nanvps.APIError("قیمت تغییر کرده یا موجودی کافی نیست. دوباره بررسی کن.")
    body = dict(state["form"], balanceToken=wallet, payinCurrency="BALANCE")
    if key:
        remote, _, token = nanvps.credentials(ADMIN_DB, SERVER_CIPHER, uid, key)
        result = await nanvps.commerce("/extend", bearer=token, body=body)
        if result.get("orderId") != remote:
            raise nanvps.APIError("نتیجه تمدید مشخص نیست. انقضا را بررسی کن.")
        text = "درخواست تمدید ثبت شد."
    else:
        result = await nanvps.commerce("/buy", body=body)
        key = nanvps.store_purchase(ADMIN_DB, SERVER_CIPHER, uid, result)
        text = "✅ سفارش در «سرویس‌های من» ذخیره شد. پس از آماده شدن، اطلاعات SSH را می‌فرستم."
    state.clear()
    await msg.reply_text(text, reply_markup=InlineKeyboardMarkup([[colored_button("مشاهده سرویس", f"nan:view:{key}")]]))


def nan_alert_enabled(key):
    row = ADMIN_DB.execute("SELECT enabled FROM nan_expiry_alerts WHERE order_id=?", (key,)).fetchone()
    return row is None or bool(row[0])


NAN_ALERT_THRESHOLDS = (3600, 1800, 600)


def nan_alert_schedule(key, due, sent=None, threshold=None):
    with ADMIN_DB:
        if sent is None:
            ADMIN_DB.execute("UPDATE nan_expiry_alerts SET due=? WHERE order_id=?", (due, key))
        else:
            ADMIN_DB.execute("""UPDATE nan_expiry_alerts SET due=?, notified=?, last_threshold=?
                                WHERE order_id=?""", (due, sent, threshold, key))


async def nan_expiry_check(bot, uid, key, remote):
    now = int(time.time())
    if not user_has_access(uid):
        nan_alert_schedule(key, now + 900)
        return
    if remote in NAN_BATCHES:
        return
    try:
        name, order = await nan_order(uid, key)
        row = ADMIN_DB.execute("""SELECT a.notified,a.last_threshold FROM nan_expiry_alerts a
            JOIN nanvps_orders o ON o.id=a.order_id
            WHERE o.user_id=? AND o.id=? AND o.remote=? AND a.enabled=1""", (uid,key,remote)).fetchone()
        if (not row or order["orderId"] != remote or remote in NAN_BATCHES
                or not user_has_access(uid)):
            return
        now = int(time.time())
        if order.get("status") in ("expired","destroyed","refunded","cancelled","error"):
            nan_alert_schedule(key, 0)
            return
        if order.get("status") != "active":
            nan_alert_schedule(key, now + 120)
            return
        expiry = cycle_expiry(order)
        left = expiry - now
        if left <= 0:
            nan_alert_schedule(key, now + 300)
            return
        # If polling was delayed, deliver only the most relevant remaining warning.
        threshold = min((t for t in NAN_ALERT_THRESHOLDS if left <= t), default=None)
        next_threshold = max((t for t in NAN_ALERT_THRESHOLDS if t < left), default=0)
        due = min(expiry - next_threshold, now + (1800 if threshold is None else 300))
        if threshold is None or row[0] > expiry or (row[0] == expiry and row[1] <= threshold):
            nan_alert_schedule(key, due)
        else:
            until = datetime.fromtimestamp(expiry, ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M")
            minutes = (left + 59) // 60
            await bot.send_message(chat_id=uid, text=(
                f"⏰ هشدار انقضای NanVPS · {name}\n"
                f"IP · {nan_address(order) or '—'}\n"
                f"حدود {minutes} دقیقه تا انقضا\nزمان پایان به وقت تهران · {until}"),
                reply_markup=InlineKeyboardMarkup([[
                    colored_button("📅 مشاهده و تمدید سرویس", f"nan:view:{key}")
                ]]), protect_content=True)
            nan_alert_schedule(key, due, expiry, threshold)
    except (nanvps.APIError, InvalidToken, TelegramError, KeyError, ValueError, TypeError,
            AttributeError, OverflowError, OSError):
        # A failed lookup or Telegram delivery does not consume the reminder.
        nan_alert_schedule(key, now + 60)


async def nan_expiry_job(context):
    now = int(time.time())
    with ADMIN_DB:
        # Include orders saved before this update, imports and automatic purchases.
        ADMIN_DB.execute("""INSERT OR IGNORE INTO nan_expiry_alerts(order_id,due)
                            SELECT id,1 FROM nanvps_orders""")
        rows = ADMIN_DB.execute("""SELECT o.user_id,o.id,o.remote FROM nan_expiry_alerts a
            JOIN nanvps_orders o ON o.id=a.order_id WHERE a.enabled=1 AND a.due BETWEEN 1 AND ?
            ORDER BY a.due,o.id LIMIT 16""", (now,)).fetchall()
        ADMIN_DB.executemany("UPDATE nan_expiry_alerts SET due=? WHERE order_id=?",
                             [(now+30,key) for _,key,_ in rows])
    for i in range(0, len(rows), 4):
        await asyncio.gather(*(nan_expiry_check(context.bot,*row) for row in rows[i:i+4]))


async def nan_delivery_job(context):
    now = int(time.time())
    db = ADMIN_DB
    tasks = db.execute("""SELECT o.id,o.user_id,p.attempts FROM nanvps_pending p
        JOIN nanvps_orders o ON o.id=p.order_id WHERE p.due<=? ORDER BY p.due LIMIT 8""", (now,)).fetchall()
    for key, uid, attempts in tasks:
        with db:
            db.execute("UPDATE nanvps_pending SET due=?,attempts=attempts+1 WHERE order_id=?",
                       (now + min(300, 15 * (attempts + 1)), key))
        if not user_has_access(uid):
            continue
        try:
            name, order = await nan_order(uid, key)
            if not db.execute("SELECT 1 FROM nanvps_orders WHERE id=? AND user_id=? AND remote=?",
                              (key, uid, order["orderId"])).fetchone() or not user_has_access(uid):
                continue
            server = order.get("server") or {}
            password, address = server.get("password"), nan_address(order)
            if order.get("status") in ("expired", "destroyed", "refunded", "cancelled", "error"):
                text = f"سفارش NanVPS · {escape(name)} به وضعیت {escape(order['status'])} رسید."
            elif order.get("status") == "active" and server.get("state") == "running" and password and address:
                username = server.get("username") or "root"
                if db.execute("SELECT 1 FROM servers WHERE user_id=? AND host=? AND port=22 AND username=?",
                              (uid, address, username)).fetchone():
                    note = "ورودی SSH از قبل وجود داشت و تغییر نکرد."
                else:
                    cloud_saved.add(db, uid, "NanVPS", order["orderId"], "", name, username,
                                    SERVER_CIPHER.encrypt(password.encode()), address=address)
                    note = "در «سرورهای من» در پوشهٔ NanVPS ذخیره شد."
                text = (f"✅ NanVPS · {escape(name)} آماده شد. {note}\nIP: <code>{address}</code>"
                        f"\nکاربر: <code>{escape(username)}</code>\nرمز: <code>{escape(password)}</code>")
            elif attempts >= 300:
                text = "اطلاعات SSH هنوز کامل نیست. از جزئیات سرویس، ذخیره را دستی انجام بده."
            else:
                continue
            await context.bot.send_message(chat_id=uid, text=text, parse_mode="HTML", protect_content=True,
                reply_markup=InlineKeyboardMarkup([[colored_button("مشاهده سرویس", f"nan:view:{key}")]]))
            with db:
                db.execute("DELETE FROM nanvps_pending WHERE order_id=?", (key,))
        except (TelegramError, nanvps.APIError, InvalidToken):
            continue


def nan_invoice_buttons(key):
    return InlineKeyboardMarkup([[colored_button("🔄 بررسی پرداخت", f"nan:invoice:{key}")],
                                [colored_button("برگشت به NanVPS", "nan:list")]])


async def nan_topup(msg, uid, state, action):
    wallet = nanvps.wallet(ADMIN_DB, SERVER_CIPHER, uid)
    identity = hashlib.sha256(wallet.encode()).hexdigest()
    if action == "topup":
        catalog = await nanvps.commerce("/catalog")
        limits = catalog.get("topup") or {}
        low, high = (nanvps.amount(limits.get(k)) for k in ("minUsd", "maxUsd"))
        state.update(step="top_amount", key=0, wallet_id=identity, low=str(low), high=str(high),
                     coins=catalog.get("payinCurrencies") or [])
        return await msg.reply_text(f"💳 مبلغ شارژ به دلار را از {low} تا {high} بفرست. مثلاً ۲ یا ۵٫۵۰")
    if identity != state.get("wallet_id"):
        raise nanvps.APIError("کلید موجودی تغییر کرده. دوباره شروع کن.")
    if action.startswith("more") and state.get("step") == "top_coin":
        return await nan_picker(msg, state, int(action[4:]))
    if action.startswith("pick") and state.get("step") == "top_coin":
        index = int(action[4:])
        choices = state["choices"][2]
        if index >= len(choices):
            raise nanvps.APIError("ارز معتبر نیست.")
        ticker, label = choices[index]
        state.update(step="top_confirm", ticker=ticker)
        return await msg.reply_text(f"شارژ {state['usd']} دلار با {label}\nحداقل شبکه ممکن است مبلغ فاکتور را افزایش دهد. ساخت فاکتور برداشتی از کیف پول انجام نمی‌دهد.",
            reply_markup=nonce_keyboard(state, [[("ساخت فاکتور", "confirm")], [("لغو", "list")]], "nx"))
    if action != "confirm" or state.get("step") != "top_confirm":
        raise nanvps.APIError("دوباره از بخش شارژ شروع کن.")
    usd, ticker = state["usd"], state["ticker"]
    state.clear()
    data = await nanvps.commerce("/balance/topup", body=dict(amountUsd=float(usd), payinCurrency=ticker, balanceToken=wallet))
    remote = data.get("topupId")
    if not isinstance(remote, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", remote):
        raise nanvps.APIError("شناسه فاکتور دریافت نشد. وضعیت را در NanVPS بررسی کن.")
    with ADMIN_DB:
        key = ADMIN_DB.execute("INSERT INTO nan_topups(user_id,wallet,remote,usd,ticker,due,until_at) VALUES(?,?,?,?,?,?,?)",
            (uid, identity, remote, usd, ticker, int(time.time())+60, int(time.time())+86400)).lastrowid
    _, text = nanvps.invoice_text(data, ticker, usd)
    await msg.reply_text(text, protect_content=True, disable_web_page_preview=True, reply_markup=nan_invoice_buttons(key))


async def nan_top_amount(msg, state, value):
    value = value.replace("٫", ".")
    if not re.fullmatch(r"\d{1,6}(?:\.\d{1,2})?", value):
        return await msg.reply_text("مبلغ دلاری را با حداکثر دو رقم اعشار بفرست.")
    usd = nanvps.amount(value)
    if not nanvps.amount(state["low"]) <= usd <= nanvps.amount(state["high"]):
        return await msg.reply_text(f"مبلغ باید بین {state['low']} و {state['high']} دلار باشد.")
    choices = {}
    for coin in state["coins"]:
        ticker = coin["ticker"]
        minimum = coin.get("minUsd")
        choices[ticker] = ticker + (f" · حداقل {minimum} دلار" if minimum else "")
    try:
        currencies = await nanvps.commerce("/payin-currencies")
        for ticker in currencies.get("all") or []:
            if isinstance(ticker, str) and ticker != "BALANCE":
                choices.setdefault(ticker, ticker)
    except nanvps.APIError:
        pass
    state.update(step="top_coin", coins_all=list(choices.items()), usd=str(usd), choices=("coin", "ارز و شبکه", list(choices.items())))
    await nan_picker(msg, state)


async def nan_invoice(uid, key):
    row = ADMIN_DB.execute("SELECT wallet,remote,usd,ticker FROM nan_topups WHERE user_id=? AND id=?", (uid,key)).fetchone()
    if not row or row[0] != cycle_wallet(uid):
        raise nanvps.APIError("فاکتور متعلق به حساب فعلی نیست.")
    wallet = nanvps.wallet(ADMIN_DB, SERVER_CIPHER, uid)
    data = await nanvps.commerce("/balance/topup/" + row[1], bearer=wallet)
    if not user_has_access(uid) or cycle_wallet(uid) != row[0]:
        raise nanvps.APIError("حساب تغییر کرده است.")
    if not isinstance(data.get("payment"), dict):
        raise nanvps.APIError("وضعیت فاکتور دریافت نشد.")
    if data["payment"].get("status") == "fulfilled" and data.get("balanceUsd") is None:
        data["balanceUsd"] = await nanvps.balance(wallet)
    return nanvps.invoice_text(data, row[3], row[2])


async def nan_topup_job(context):
    now = int(time.time())
    db = ADMIN_DB
    for key, uid, until in db.execute("SELECT id,user_id,until_at FROM nan_topups WHERE due>0 AND due<=? ORDER BY due LIMIT 10", (now,)).fetchall():
        with db:
            db.execute("UPDATE nan_topups SET due=? WHERE id=?", (now+60,key))
        if not user_has_access(uid):
            continue
        try:
            status, text = await nan_invoice(uid,key)
            if status not in ("fulfilled", "failed", "fulfill-error", "expired"):
                if now < until:
                    continue
                text = "پیگیری خودکار ۲۴ساعته تمام شد. وضعیت فاکتور را دستی بررسی کن."
            await context.bot.send_message(chat_id=uid, text=text, protect_content=True,
                                           reply_markup=nan_invoice_buttons(key))
            with db:
                db.execute("UPDATE nan_topups SET due=0 WHERE id=?", (key,))
        except (nanvps.APIError, InvalidToken, TelegramError):
            if now >= until:
                with db:
                    db.execute("UPDATE nan_topups SET due=0 WHERE id=?", (key,))


async def nan_button(update, context):
    q = update.callback_query
    await q.answer()
    if not private_admin(update):
        return
    msg, uid = q.message, update.effective_user.id
    state = context.user_data.get("nanvps", {})
    try:
        if q.data.startswith("nan:halt:"):
            for job in NAN_BATCHES.values():
                if job["uid"] == uid and job["stop_id"] == q.data.split(":")[2]:
                    job["stop"] = True
                    return await msg.reply_text("پرداخت جدیدی شروع نمی‌شود. نتیجهٔ مرحلهٔ جاری را بررسی می‌کنم.")
            return await msg.reply_text("این تمدید دیگر فعال نیست.")
        if q.data.startswith("nx:"):
            _, nonce, action = q.data.split(":")
            if nonce != state.get("nonce"):
                await msg.reply_text("این دکمه قدیمی است. سرور را دوباره باز کن.")
                return
            key = state["key"]
        else:
            clear(context)
            state = context.user_data["nanvps"] = {}
            _, action, *args = q.data.split(":")
            key = int(args[0]) if args else 0
        if action == "hourly" and key and state.get("step") in ("details","choose","batch_confirm"):
            nanvps.wallet(ADMIN_DB, SERVER_CIPHER, uid)
            state.clear()
            state.update(step="batch_hours", key=key)
            return await msg.reply_text("چند بار یک ساعت تمدید کنم؟ عدد دلخواه را بفرست یا انتخاب کن.",
                reply_markup=nonce_keyboard(state, [[(f"{n} ساعت",f"hours{n}") for n in (3,5,7)],
                                                    [("لغو","refresh")]], "nx"))
        if action.startswith("hours") and state.get("step") == "batch_hours":
            return await batch_quote(msg, uid, state, action[5:])
        if action == "confirm" and state.get("step") == "batch_confirm":
            return launch_hourly_batch(context.application, uid, state)
        if key and action in ("confirm","extend") and NAN_BATCHES:
            remote, _, _ = nanvps.credentials(ADMIN_DB, SERVER_CIPHER, uid, key)
            if remote in NAN_BATCHES:
                raise nanvps.APIError("ابتدا تمدید ساعتی این سرویس را تمام یا متوقف کن.")
        if action == "invoice":
            _, text = await nan_invoice(uid, key)
            return await msg.reply_text(text, protect_content=True, disable_web_page_preview=True,
                                        reply_markup=nan_invoice_buttons(key))
        if action == "bills":
            bills = ADMIN_DB.execute("SELECT id,usd,ticker FROM nan_topups WHERE user_id=? AND wallet=? ORDER BY id DESC LIMIT 10",
                                     (uid, cycle_wallet(uid))).fetchall()
            rows = [[colored_button(f"#{i} · {usd} USD · {coin}", f"nan:invoice:{i}")] for i,usd,coin in bills]
            rows.append([colored_button("برگشت", "nan:list")])
            return await msg.reply_text("فاکتورهای اخیر" if bills else "هنوز فاکتوری نداری.", reply_markup=InlineKeyboardMarkup(rows))
        if action == "topup" or (state.get("step") in ("top_coin","top_confirm") and action != "list"):
            return await nan_topup(msg, uid, state, action)
        if (action in ("cycle", "cycles", "toggle", "drop", "ccap", "ratebuy", "raterenew", "rateswitch", "ratedaily", "rateok") or action.startswith(("plan", "cpage", "ed")) or
                (state.get("step") in ("cycle_choose","cycle_confirm","edit_pick") and action != "list")):
            try:
                return await cycle_ui(msg, uid, state, action, key)
            except (KeyError, ValueError, TypeError):
                raise nanvps.APIError("اطلاعات برنامه کامل نیست. دوباره از جزئیات سرویس وارد شو.") from None
        if action == "wallet":
            state["step"] = "wallet"
            return await msg.reply_text("کلید موجودی NanVPS با پیشوند nb_ را بفرست. این کلید اجازهٔ خرید و تمدید می‌دهد.")
        if action == "balance":
            funds = await nanvps.balance(nanvps.wallet(ADMIN_DB, SERVER_CIPHER, uid))
            return await msg.reply_text(f"موجودی NanVPS: {funds} دلار", reply_markup=InlineKeyboardMarkup([
                [colored_button("برگشت به NanVPS", "nan:list")]]))
        if (action in ("buy", "extend") or action.startswith(("pick", "more"))
                or (action == "confirm" and state.get("step") == "confirm_payment")):
            return await nan_checkout(msg, uid, state, action, key)
        if action in ("list", "page"):
            clear(context)
            return await nan_menu(msg, uid, key if action == "page" else 0)
        if action == "add":
            state["step"] = "token"
            await msg.reply_text("فقط توکن سفارش NanVPS با پیشوند nx_ را بفرست. توکن را نزد خودت هم نگه دار.")
            return
        if action == "rename":
            state.clear()
            state.update(step="rename", key=key)
            await msg.reply_text("نام نمایشی این سرور در هرمس را بفرست.")
            return
        if action in (*nanvps.POWER, "forget"):
            label = nanvps.POWER.get(action, "قطع اتصال از هرمس بدون حذف سرور یا اطلاعات SSH ذخیره‌شده")
            state.update(step="confirm", operation=action)
            await msg.reply_text(f"{label} برای «{state['name']}» انجام شود؟",
                                 reply_markup=nonce_keyboard(state, [[("تأیید", "confirm"), ("لغو", "refresh")]], "nx"))
            return
        if action == "confirm" and state.get("step") == "confirm":
            operation = state["operation"]
            state.clear()
            if operation == "forget":
                cycle_available(uid, key)
                with ADMIN_DB:
                    ADMIN_DB.execute("DELETE FROM nanvps_pending WHERE order_id IN (SELECT id FROM nanvps_orders WHERE id=? AND user_id=?)", (key, uid))
                    ADMIN_DB.execute("DELETE FROM nanvps_orders WHERE id=? AND user_id=?", (key, uid))
                return await nan_menu(msg, uid)
            _, _, token = nanvps.credentials(ADMIN_DB, SERVER_CIPHER, uid, key)
            await nanvps.request(token, operation)
            await msg.reply_text("درخواست عملیات در NanVPS ثبت شد.", reply_markup=InlineKeyboardMarkup([
                [colored_button("🔄 وضعیت سرور", f"nan:view:{key}")]]))
            return
        name, order = await nan_order(uid, key)
        if action == "alert" and state.get("step") == "details":
            enabled = not nan_alert_enabled(key)
            with ADMIN_DB:
                ADMIN_DB.execute("""INSERT INTO nan_expiry_alerts(order_id,enabled,due) VALUES(?,?,1)
                    ON CONFLICT(order_id) DO UPDATE SET enabled=excluded.enabled, due=1""", (key,int(enabled)))
        if action in ("password", "save"):
            server = order.get("server") or {}
            password = server.get("password")
            if order.get("status") != "active" or not isinstance(password, str) or not password:
                raise nanvps.APIError("رمز این سرور در دسترس نیست.")
            if action == "password":
                return await temporary_reply(msg, f"رمز ارائه‌شده توسط NanVPS برای {escape(name)}\n<code>{escape(password)}</code>",
                                             parse_mode="HTML", protect_content=True)
            address, username = nan_address(order), server.get("username") or "root"
            if not address:
                raise nanvps.APIError("هنوز IP عمومی ثبت نشده است.")
            if ADMIN_DB.execute("SELECT 1 FROM servers WHERE user_id=? AND host=? AND port=22 AND username=?",
                                (uid, address, username)).fetchone():
                await msg.reply_text("این سرور قبلاً ذخیره شده. اطلاعات ورود قبلی حفظ شد.")
                return
            cloud_saved.add(ADMIN_DB, uid, "NanVPS", order["orderId"], "", name, username,
                            SERVER_CIPHER.encrypt(password.encode()), address=address)
            await msg.reply_text("در پوشهٔ NanVPS در «سرورهای من» ذخیره شد.")
            return
        await nan_details(msg, state, key, name, order)
    except (nanvps.APIError, InvalidToken) as exc:
        await msg.reply_text(str(exc) if isinstance(exc, nanvps.APIError) else "توکن ذخیره‌شده خوانده نشد.",
                             reply_markup=InlineKeyboardMarkup([[colored_button("فهرست NanVPS", "nan:list")]]))


async def nan_text(update, context):
    msg, uid = update.message, update.effective_user.id
    state = context.user_data["nanvps"]
    value = msg.text.strip()
    if state["step"] == "batch_hours":
        return await batch_quote(msg, uid, state, value)
    if state["step"] == "top_amount":
        return await nan_top_amount(msg, state, value)
    if state["step"] == "top_coin":
        matches = [item for item in state["coins_all"] if value.upper() in item[0].upper()]
        if not matches:
            return await msg.reply_text("ارز یافت نشد. نماد دیگری بفرست.")
        state["choices"] = ("coin", "ارز و شبکه", matches)
        return await nan_picker(msg, state)
    if state["step"] == "edit_input":
        return await cycle_edit_text(msg, uid, state, value)
    if state["step"] == "rate_input":
        return await cycle_rate_input(msg, uid, state, value)
    if state["step"] == "cycle_cap":
        try:
            cap = None if value == "نامحدود" else nanvps.amount(value)
            if cap is not None and not 0 < cap <= 1000000:
                raise nanvps.APIError("سقف باید مثبت و حداکثر یک میلیون دلار باشد.")
        except nanvps.APIError as exc:
            return await msg.reply_text(str(exc))
        with ADMIN_DB:
            ADMIN_DB.execute("""INSERT INTO nan_cycle_budget(user_id,cap) VALUES(?,?)
                ON CONFLICT(user_id) DO UPDATE SET cap=excluded.cap""", (uid, str(cap) if cap else None))
        return await cycle_list(msg, uid, state)
    if state["step"] == "cycle_input":
        return await cycle_input(update, context, state, value)
    if state["step"] == "rename":
        if not value.isprintable() or not 1 <= len(value) <= 36:
            await msg.reply_text("نامی بین ۱ و ۳۶ حرف بفرست.")
            return
        with ADMIN_DB:
            ADMIN_DB.execute("UPDATE nanvps_orders SET name=? WHERE user_id=? AND id=?", (value, uid, state["key"]))
        clear(context)
        return await nan_menu(msg, uid)
    await delete_secret_message(msg)
    try:
        if state["step"] == "wallet":
            funds = await nanvps.balance(value)
            with ADMIN_DB:
                ADMIN_DB.execute("INSERT OR REPLACE INTO nanvps_balances VALUES(?,?)",
                                 (uid, SERVER_CIPHER.encrypt(value.encode())))
            clear(context)
            await msg.reply_text(f"کلید موجودی ذخیره شد. موجودی: {funds} دلار")
            return await nan_menu(msg, uid)
        order = await nanvps.request(value)
    except nanvps.APIError as exc:
        await msg.reply_text(str(exc))
        return
    key = nanvps.save(ADMIN_DB, SERVER_CIPHER, uid, value, order, nan_address(order))
    _, name, _ = nanvps.credentials(ADMIN_DB, SERVER_CIPHER, uid, key)
    nan_alert_schedule(key, 1)
    await nan_details(msg, state, key, name, order)


def gcore_profile(user_id, account_id):
    return ADMIN_DB.execute("SELECT name, token FROM gcore_profiles WHERE user_id=? AND id=?",
                            (user_id, account_id)).fetchone()


def gcore_profiles(user_id):
    with ADMIN_DB:
        legacy = ADMIN_DB.execute("SELECT token FROM gcore_accounts WHERE user_id=?", (user_id,)).fetchone()
        if legacy:
            name = "حساب قبلی"
            while ADMIN_DB.execute("SELECT 1 FROM gcore_profiles WHERE user_id=? AND name=?", (user_id, name)).fetchone():
                name += " (قدیمی)"
            ADMIN_DB.execute("INSERT INTO gcore_profiles(user_id,name,token) VALUES (?,?,?)", (user_id, name, legacy[0]))
            ADMIN_DB.execute("DELETE FROM gcore_accounts WHERE user_id=?", (user_id,))
    return ADMIN_DB.execute("SELECT id,name,token FROM gcore_profiles WHERE user_id=? ORDER BY id",
                            (user_id,)).fetchall()


async def gcore_accounts_menu(message, user_id, page=0):
    accounts = gcore_profiles(user_id)
    page = min(page, max(0, (len(accounts) - 1) // 8))
    rows = [[InlineKeyboardButton(name, callback_data=f"gc:account:{aid}")]
            for aid, name, _ in accounts[page * 8:(page + 1) * 8]]
    pages = []
    if page:
        pages.append(InlineKeyboardButton("قبلی", callback_data=f"gc:page:{page - 1}"))
    if (page + 1) * 8 < len(accounts):
        pages.append(InlineKeyboardButton("بعدی", callback_data=f"gc:page:{page + 1}"))
    if pages:
        rows.append(pages)
    rows.extend([[InlineKeyboardButton("🔎 جست‌وجوی همهٔ حساب‌ها", callback_data="gc:search")],
                 [InlineKeyboardButton("➕ افزودن حساب Gcore", callback_data="gc:add")],
                 [InlineKeyboardButton("⬅️ دیتاسنترها", callback_data="datacenters")]])
    await message.reply_text("☁️ حساب‌های Gcore CDN", reply_markup=InlineKeyboardMarkup(rows))


async def gcore_menu(message, account_id, name):
    await message.reply_text(f"☁️ Gcore CDN · {name}", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("🔑 تعویض کلید API", callback_data=f"gc:key:{account_id}"),
         InlineKeyboardButton("✏️ تغییر اسم حساب", callback_data=f"gc:rename:{account_id}")],
        [InlineKeyboardButton("➕ ساخت هاست Gcore برای XHTTP", callback_data=f"gc:new:{account_id}")],
        [InlineKeyboardButton("📋 CDNهای این حساب", callback_data=f"gc:list:{account_id}:0")],
        [InlineKeyboardButton("📊 مصرف CDN", callback_data=f"gc:usage:{account_id}"),
         InlineKeyboardButton("🔎 جست‌وجوی همهٔ حساب‌ها", callback_data="gc:search")],
        [InlineKeyboardButton("⬅️ حساب‌ها", callback_data="gcore")],
    ]))


async def show_gcore_usage(message, token, account_id, name):
    try:
        start, usage = await gcore.monthly_usage(token)
    except gcore.APIError as error:
        await message.reply_text(str(error))
        await gcore_menu(message, account_id, name)
        return
    try:
        names = await gcore.resource_names(token)
        names_error = False
    except gcore.APIError:
        names = {}
        names_error = True

    def traffic_size(value):
        if 0 < value < 1_000_000_000:
            return f"{value / 1_000_000:,.3f} MB"
        return f"{value / 1_000_000_000:,.3f} GB"

    total = sum(usage.values())
    await message.reply_text(
        f"📊 مصرف CDN ماه جاری · {name}\nاز {start:%Y-%m-%d} به وقت UTC"
        f"\nمصرف کل گزارش‌شده: {traffic_size(total)}"
        "\nآمار تجمیعی دو ساعت اخیر را پوشش نمی‌دهد."
        + ("\nنام هاست‌ها دریافت نشد. شناسهٔ منابع نمایش داده می‌شود." if names_error else ""),
    )
    resource_ids = sorted(names.keys() | usage.keys(), key=lambda key: (-usage.get(key, 0), names.get(key, key)))
    for offset in range(0, len(resource_ids), 10):
        lines = [f"• {names.get(key, f'منبع #{key}')[:250]} · {traffic_size(usage.get(key, 0))}"
                 for key in resource_ids[offset:offset + 10]]
        await message.reply_text("\n".join(lines))
    await gcore_menu(message, account_id, name)


async def show_gcore_resources(message, token, account_id, name, page=0):
    try:
        resources = await gcore.resources(token)
    except gcore.APIError as error:
        await message.reply_text(str(error))
        await gcore_menu(message, account_id, name)
        return
    resources.sort(key=lambda row: str(row.get("cname") or "").casefold())
    size = 8
    last = max(0, (len(resources) - 1) // size)
    page = min(page, last)
    lines = [f"📋 CDNهای حساب «{name}» · {len(resources)} هاست"]
    if resources:
        lines.append(f"صفحهٔ {page + 1} از {last + 1}\n")
        for row in resources[page * size:(page + 1) * size]:
            status = row.get("status") or "—"
            if row.get("deleted"):
                status = "حذف‌شده"
            elif row.get("suspended"):
                status = "معلق"
            elif row.get("active") is False:
                status = "غیرفعال"
            elif status == "active":
                status = "فعال"
            hostname = str(row.get("cname") or f"منبع #{row['id']}")[:253]
            lines.append(f"• {hostname} · {str(status)[:40]}")
    else:
        lines.append("هنوز هاست CDN در این حساب ثبت نشده.")
    pages = []
    if page:
        pages.append(InlineKeyboardButton("⬅️ قبلی", callback_data=f"gc:list:{account_id}:{page - 1}"))
    if page < last:
        pages.append(InlineKeyboardButton("بعدی ➡️", callback_data=f"gc:list:{account_id}:{page + 1}"))
    controls = [pages] if pages else []
    controls.append([InlineKeyboardButton("🔄 تازه‌سازی", callback_data=f"gc:list:{account_id}:{page}"),
                     InlineKeyboardButton("⬅️ منوی حساب", callback_data=f"gc:account:{account_id}")])
    await message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(controls),
                             link_preview_options=LinkPreviewOptions(is_disabled=True))


async def gcore_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    message = query.message
    user_id = update.effective_user.id
    action = query.data
    if action in {"gcore", "gc:add", "gc:search"} or action.startswith("gc:page:"):
        clear(context)
        if action == "gc:add":
            context.user_data["gcore"] = {"step": "account_name"}
            await message.reply_text("اسم حساب جدید جیکور را بفرست.")
        elif action == "gc:search":
            context.user_data["gcore"] = {"step": "search"}
            await message.reply_text("نام دامنه، بخشی از آن یا IP مبدأ را بفرست تا همهٔ حساب‌های Gcore را جست‌وجو کنم.")
        else:
            page = int(action.rsplit(":", 1)[1]) if action.startswith("gc:page:") else 0
            await gcore_accounts_menu(message, user_id, page)
        return
    _, operation, selected, *extra = action.split(":")
    if operation in {"account", "rename", "key", "new", "usage", "list"}:
        clear(context)
        account_id = int(selected)
        profile = gcore_profile(user_id, account_id)
        if profile is None:
            await gcore_accounts_menu(message, user_id)
            return
        name, encrypted = profile
        if operation == "account":
            await gcore_menu(message, account_id, name)
        elif operation == "rename":
            context.user_data["gcore"] = {"step": "rename", "account_id": account_id}
            await message.reply_text(f"اسم جدید حساب «{name}» را بفرست.")
        elif operation == "key":
            context.user_data["gcore"] = {"step": "token", "account_id": account_id}
            await message.reply_text(f"کلید API حساب «{name}» با دسترسی CDN را بفرست.")
        else:
            try:
                token = SERVER_CIPHER.decrypt(encrypted).decode()
            except InvalidToken:
                await message.reply_text("کلید ذخیره‌شده خوانده نشد. کلید همین حساب را تعویض کن.")
                await gcore_menu(message, account_id, name)
                return
            if operation == "usage":
                await show_gcore_usage(message, token, account_id, name)
            elif operation == "list":
                await show_gcore_resources(message, token, account_id, name, int(extra[0]))
            else:
                context.user_data["gcore"] = {
                    "step": "origin", "account_id": account_id, "account_name": name,
                    "token_marker": hashlib.sha256(token.encode()).digest(),
                }
                await message.reply_text("IP عمومی یا نام دامنهٔ سرور مبدأ را بدون پورت بفرست. پورت مبدأ 2020 است.")
        return
    draft = context.user_data.get("gcore", {})
    _, nonce, choice = action.split(":")
    if nonce != draft.get("nonce"):
        await message.reply_text("این درخواست منقضی شده. دوباره از منوی Gcore شروع کن.")
        return
    if draft.get("step") == "protocol" and choice in {"HTTP", "HTTPS"}:
        draft.update(step="confirm", protocol=choice)
        await message.reply_text(
            f"منبع CDN برای {draft['host']} در حساب «{draft['account_name']}» ساخته شود؟\nمبدأ: {draft['origin']}:2020 ({choice})\n"
            "ساخت و استفاده ممکن است طبق تعرفهٔ حساب هزینه داشته باشد.",
            reply_markup=nonce_keyboard(draft, [[("✅ تأیید ساخت", "confirm")]], "gc"),
        )
        return
    if draft.get("step") != "confirm" or choice != "confirm":
        return
    draft.pop("nonce", None)
    account_id = draft["account_id"]
    name = draft["account_name"]
    try:
        profile = gcore_profile(user_id, account_id)
        if not profile:
            raise gcore.APIError("حساب جیکور در دسترس نیست.")
        name, encrypted = profile
        token = SERVER_CIPHER.decrypt(encrypted).decode()
        if hashlib.sha256(token.encode()).digest() != draft["token_marker"]:
            raise gcore.APIError("کلید API تغییر کرده. ساخت هاست را دوباره شروع کن.")
        result = await gcore.create_host(token, draft["host"], draft["origin"], draft["protocol"])
    except (gcore.APIError, InvalidToken) as exc:
        await message.reply_text(str(exc) if isinstance(exc, gcore.APIError) else "کلید ذخیره‌شده خوانده نشد.")
        await gcore_menu(message, account_id, name)
        return
    finally:
        clear(context)
    await message.reply_text(f"✅ منبع CDN ساخته شد. شناسه: {result['id']}")
    await message.reply_text("آدرس هاست")
    await send_code(message, str(result["cname"]), copy=True)
    await message.reply_text("این هاست روی دامنهٔ آمادهٔ Gcore است. فعال‌شدن منبع ممکن است چند دقیقه طول بکشد.")
    await gcore_menu(message, account_id, name)


async def gcore_text(update, context):
    message = update.message
    draft = context.user_data["gcore"]
    value = message.text.strip()
    user_id = update.effective_user.id
    if draft["step"] == "search":
        if not value or len(value) > 253 or not value.isprintable():
            await message.reply_text("نام دامنه یا یک IP معتبر بفرست.")
            return
        profiles = gcore_profiles(user_id)
        if not profiles:
            await gcore_accounts_menu(message, user_id)
            return
        try:
            address = ip_address(value)
        except ValueError:
            address = None
        term = "" if address else value.rstrip(".").casefold()
        matches, errors = await search_gcore_profiles(profiles, address=address, term=term)
        lines = matches or ["هاست منطبقی در حساب‌های بررسی‌شده پیدا نشد."]
        if errors:
            lines.extend(f"بررسی کامل نشد · {label}" for label in errors)
        for offset in range(0, len(lines), 8):
            await message.reply_text("\n".join(line[:450] for line in lines[offset:offset + 8]),
                                     reply_markup=InlineKeyboardMarkup([[
                                         InlineKeyboardButton("⬅️ حساب‌های Gcore", callback_data="gcore"),
                                     ]]))
        return
    if draft["step"] in {"account_name", "rename"}:
        if not value.isprintable() or not 1 <= len(value) <= 48:
            await message.reply_text("اسم حساب باید ۱ تا ۴۸ کاراکتر باشد.")
            return
        try:
            if draft["step"] == "rename":
                with ADMIN_DB:
                    saved = ADMIN_DB.execute("UPDATE gcore_profiles SET name=? WHERE user_id=? AND id=?",
                                             (value, user_id, draft["account_id"])).rowcount
                clear(context)
                if saved:
                    await message.reply_text("✅ اسم حساب تغییر کرد.")
                    await gcore_menu(message, draft["account_id"], value)
                else:
                    await gcore_accounts_menu(message, user_id)
                return
            if ADMIN_DB.execute("SELECT 1 FROM gcore_profiles WHERE user_id=? AND name=?", (user_id, value)).fetchone():
                raise sqlite3.IntegrityError()
        except sqlite3.IntegrityError:
            await message.reply_text("این اسم قبلاً استفاده شده. اسم دیگری بفرست.")
            return
        draft.update(step="token", account_name=value)
        await message.reply_text("کلید API جیکور با دسترسی خواندن و ساخت منابع CDN را بفرست.")
        return
    if draft["step"] == "token":
        await delete_secret_message(message)
        if not re.fullmatch(r"[!-~]{8,512}", value):
            await message.reply_text("کلید API را بدون پیشوند و در یک خط بفرست.")
            return
        try:
            await gcore.account(value)
        except gcore.APIError as exc:
            await message.reply_text(str(exc))
            return
        secret = SERVER_CIPHER.encrypt(value.encode())
        account_id = draft.get("account_id")
        try:
            with ADMIN_DB:
                if account_id is None:
                    account_id = ADMIN_DB.execute(
                        "INSERT INTO gcore_profiles(user_id,name,token) VALUES (?,?,?)",
                        (user_id, draft["account_name"], secret),
                    ).lastrowid
                    saved = True
                else:
                    saved = ADMIN_DB.execute("UPDATE gcore_profiles SET token=? WHERE user_id=? AND id=?",
                                             (secret, user_id, account_id)).rowcount
        except sqlite3.IntegrityError:
            draft["step"] = "account_name"
            await message.reply_text("این اسم قبلاً استفاده شده. اسم دیگری بفرست.")
            return
        clear(context)
        if not saved:
            await gcore_accounts_menu(message, user_id)
            return
        name, _ = gcore_profile(user_id, account_id)
        await message.reply_text("✅ اتصال CDN تأیید و کلید رمزگذاری شد.")
        await gcore_menu(message, account_id, name)
    elif draft["step"] == "origin":
        try:
            draft["origin"] = gcore.origin(value)
        except ValueError:
            await message.reply_text("یک IP عمومی یا نام دامنهٔ معتبر بدون پورت بفرست.")
            return
        draft["step"] = "hostname"
        await message.reply_text("فقط اسم دلخواه قبل از .gcorecdn.com را بفرست، مثلاً my-node.")
    elif draft["step"] == "hostname":
        try:
            draft["host"] = gcore.shared_hostname(value)
        except ValueError:
            await message.reply_text("اسم را با ۵ تا ۶۳ حرف انگلیسی، عدد یا خط تیرهٔ میانی بفرست.")
            return
        if draft["host"] == draft["origin"]:
            await message.reply_text("هاست CDN و نام مبدأ باید متفاوت باشند.")
            return
        draft["step"] = "protocol"
        await message.reply_text(
            "پروتکل مبدأ روی پورت 2020 را انتخاب کن. اگر نود روی این پورت TLS دارد، HTTPS را بزن.",
            reply_markup=nonce_keyboard(draft, [[("HTTP", "HTTP"), ("HTTPS", "HTTPS")]], "gc"),
        )


def shelter_key(uid):
    row = ADMIN_DB.execute("SELECT token FROM shelter_accounts WHERE user_id=?", (uid,)).fetchone()
    return SERVER_CIPHER.decrypt(row[0]).decode() if row else None


async def balance_alert_job(context):
    db = ADMIN_DB
    for provider, label, api in (("mizbanertebat", "میزبان ارتباط", mizbanertebat), ("shelter", "شلتر کلود", shelter)):
        for uid, encrypted in db.execute(f"SELECT user_id,token FROM {provider}_accounts").fetchall():
            if not user_has_access(uid):
                continue
            try:
                value = await api.balance(SERVER_CIPHER.decrypt(encrypted).decode())
                if not user_has_access(uid) or not db.execute(
                        f"SELECT 1 FROM {provider}_accounts WHERE user_id=? AND token=?", (uid, encrypted)).fetchone():
                    continue
                row = db.execute("SELECT level FROM balance_levels WHERE user_id=? AND provider=?", (uid,provider)).fetchone()
                previous = row[0] if row else 0
                level = 2 if value < 100000 else 1 if value < 200000 else 0
                if level == previous:
                    continue
                if level > previous:
                    threshold = 100000 if level == 2 else 200000
                    await context.bot.send_message(chat_id=uid, text=(
                        f"⚠️ هشدار موجودی {label}\nموجودی از {threshold:,} تومان کمتر شده.\nموجودی فعلی: {value:,f} تومان"))
                with db:
                    db.execute("INSERT OR REPLACE INTO balance_levels VALUES(?,?,?)", (uid,provider,level))
            except (InvalidToken, TelegramError, shelter.APIError, mizbanertebat.APIError,
                    KeyError, ArithmeticError, TypeError, ValueError):
                continue


async def shelter_menu(msg, uid):
    rows = [[colored_button("🔑 ثبت یا تغییر کلید", "sh:key")]]
    if ADMIN_DB.execute("SELECT 1 FROM shelter_accounts WHERE user_id=?", (uid,)).fetchone():
        rows[:0] = [[colored_button("🖥 سرورها", "sh:list"),colored_button("💰 موجودی", "sh:wallet")],
                    [colored_button("ساخت ایران · ماهانه", "sh:monthly"),colored_button("ساخت ایران · ساعتی", "sh:hourly")]]
    rows.append([colored_button("برگشت به دیتاسنترها", "datacenters")])
    await msg.reply_text("🇮🇷 شلتر کلود\n🔔 هشدار زیر ۲۰۰ و ۱۰۰ هزار تومان", reply_markup=InlineKeyboardMarkup(rows))


async def shelter_choices(msg, state, step, choices, page=0):
    state.update(step=step, choices=choices)
    start = page*8
    rows = [[(label, f"pick{i}")] for i, (_,label) in enumerate(choices[start:start+8],start)]
    pages = []
    if page:
        pages.append(("قبلی", f"page{page-1}"))
    if len(choices) > start+8:
        pages.append(("بعدی", f"page{page+1}"))
    if pages:
        rows.append(pages)
    rows.append([("⬅️ شلتر کلود","menu")])
    title = {"servers":"سرورها","plan":"پلن","period":"دوره و هزینه","os":"سیستم‌عامل"}[step]
    await msg.reply_text(f"شلتر کلود · {title} · {len(choices)} مورد", reply_markup=nonce_keyboard(state, rows,"shx"))


async def shelter_text(update, context):
    uid, msg = update.effective_user.id, update.message
    state = context.user_data["shelter"]
    value = msg.text.strip()
    if state["step"] == "key":
        await delete_secret_message(msg)
        if not re.fullmatch(r"csk_[A-Za-z0-9_-]{43}",value):
            return await msg.reply_text("کلید کامل با پیشوند csk_ را بفرست.")
        try:
            ping = await shelter.request(value,"/ping")
            if not isinstance(ping,dict) or "customerNumber" not in ping:
                raise shelter.APIError("پاسخ شلتر معتبر نیست.")
        except shelter.APIError as exc:
            return await msg.reply_text(str(exc))
        try:
            previous = shelter_key(uid)
        except InvalidToken:
            previous = None
        if value != previous:
            with ADMIN_DB:
                ADMIN_DB.execute("INSERT OR REPLACE INTO shelter_accounts VALUES(?,?)", (uid,SERVER_CIPHER.encrypt(value.encode())))
                ADMIN_DB.execute("DELETE FROM balance_levels WHERE user_id=? AND provider='shelter'",(uid,))
        clear(context)
        await msg.reply_text(f"✅ اتصال شلتر تأیید شد · دسترسی {ping.get('keyScope','—')}")
        return await shelter_menu(msg,uid)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{2,62}",value):
        return await msg.reply_text("نام ۳ تا ۶۳ حرفی مثل web-01 بفرست.")
    state.update(step="confirm", operation="create", hostname=value, request_id=secrets.token_hex(16))
    summary = f"ساخت سرور ایران · {value}\n{state['plan_label']}\n{state['os_label']}\n{state['cost']}"
    if state["hourly"]:
        summary += "\n" + shelter.HOURLY + "\nترافیک اضافه جداگانه محاسبه می‌شود."
    await msg.reply_text(summary, reply_markup=nonce_keyboard(state,[[("تأیید ساخت و هزینه","confirm"),("لغو","menu")]],"shx"))


async def shelter_button(update, context):
    q = update.callback_query
    await q.answer()
    if not private_admin(update):
        return
    uid, msg = update.effective_user.id, q.message
    try:
        if q.data.startswith("sh:"):
            clear(context)
            state = context.user_data["shelter"] = {}
            action = q.data.split(":")[1]
            if action == "key":
                state["step"] = "key"
                return await msg.reply_text("کلید csk_ را بفرست. برای مدیریت و خرید، کلید Full بساز و IP خروجی ربات را در فهرست مجاز قرار بده.",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("ساخت کلید شلتر",url="https://cloud.sheltertm.com/account/api")]]))
        else:
            _, nonce, action = q.data.split(":")
            state = context.user_data.get("shelter",{})
            if state.get("nonce") != nonce:
                raise shelter.APIError("دکمه قدیمی است. دوباره انتخاب کن.")
            state.pop("nonce")
        if action == "menu":
            clear(context)
            return await shelter_menu(msg,uid)
        token = shelter_key(uid)
        if not token:
            raise shelter.APIError("ابتدا کلید شلتر را ثبت کن.")
        account = hashlib.sha256(token.encode()).hexdigest()
        if state.setdefault("account",account) != account:
            raise shelter.APIError("حساب تغییر کرد. دوباره انتخاب کن.")
        if action == "wallet":
            funds = await shelter.balance(token)
            return await msg.reply_text(f"💰 موجودی شلتر: {funds:,f} تومان\nشارژ از پنل شلتر انجام می‌شود.",
                reply_markup=InlineKeyboardMarkup([[colored_button("تازه‌سازی","sh:wallet"),colored_button("برگشت","sh:menu")]]))
        if action == "list":
            rows = await shelter.servers(token)
            return await shelter_choices(msg,state,"servers",[(r["id"],datacenter_server_label(
                r["hostname"],r["status"],next(iter(r.get("ips") or []),""))) for r in rows])
        if action in ("monthly","hourly"):
            state["hourly"] = action == "hourly"
            return await shelter_choices(msg,state,"plan",await shelter.plans(token,state["hourly"]))
        step = state.get("step")
        if action.startswith("page"):
            return await shelter_choices(msg,state,step,state["choices"],int(action[4:]))
        if action.startswith("pick"):
            value,label = state["choices"][int(action[4:])]
            if step == "plan":
                prices, images = await shelter.plan(token,state["hourly"],value)
                state.update(slug=value,plan_label=label,images=images)
                choices = [((months,irr), ("هر ساعت" if not months else f"{months} ماه") +
                            f" · {shelter.toman(irr):,f} تومان") for months,irr in prices]
                return await shelter_choices(msg,state,"period",choices)
            if step == "period":
                state.update(period=value,cost=label)
                return await shelter_choices(msg,state,"os",state["images"])
            if step == "os":
                state.update(step="name",image=value,os_label=label)
                return await msg.reply_text("نام سرور را بفرست. مثال web-01")
            if step == "servers":
                state["id"] = value
                action = "detail"
        if action == "confirm" and step == "confirm" and state["operation"] == "create":
            clear(context)
            prices, images = await shelter.plan(token,state["hourly"],state["slug"])
            if tuple(state["period"]) not in prices or (state["image"],state["os_label"]) not in images:
                raise shelter.APIError("قیمت یا سیستم‌عامل تغییر کرده. دوباره انتخاب کن.")
            body = dict(planSlug=state["slug"], hostname=state["hostname"], osVirtId=state["image"])
            if not state["hourly"]:
                body["periodMonths"] = state["period"][0]
            with ADMIN_DB:
                ADMIN_DB.execute("INSERT INTO shelter_orders VALUES(?,?,?,?)",
                    (uid,state["request_id"],state["hostname"],int(time.time())))
            await shelter.request(token,"/servers/hourly" if state["hourly"] else "/servers",
                                  body=body,purchase=state["request_id"])
            return await msg.reply_text("✅ سفارش شلتر ثبت شد. رمز اولیه را از پنل شلتر بگیر.",
                reply_markup=InlineKeyboardMarkup([[colored_button("مشاهده سرورها","sh:list")]]))
        path = "/servers/"+shelter.path(state["id"])
        if action == "detail":
            row = await shelter.request(token,path)
            if row["id"] != state["id"]:
                raise shelter.APIError("شناسه سرور مطابقت ندارد.")
            state.update(step="detail",hostname=row["hostname"],hourly=row["billing"]=="hourly")
            ips = row.get("ips") or []
            lines = [escape(row["hostname"]), f'{row["status"]} · {row["region"]} · {row["billing"]}',
                     shelter.specs(row), escape(row["plan"]["name"])]
            lines.extend(f"<code>{escape(ip)}</code>" for ip in ips)
            if row.get("expiresAt"):
                lines.append("انقضا: "+escape(row["expiresAt"]))
            rows = []
            if row["status"] == "active":
                rows.append([(v,k) for k,v in shelter.POWER.items()])
                rows.append([("📊 مصرف منابع و ترافیک","usage")])
            if state["hourly"] and row["status"] != "ended":
                lines.append(shelter.HOURLY)
                rows.append([("🗑 حذف سرور ساعتی","delete")])
            rows.append([("تازه‌سازی","detail"),("فهرست","list")])
            markup = datacenter_node_controls(state,nonce_keyboard(state,rows,"shx"),cloud_saved.public_address(ips))
            return await msg.reply_text("\n".join(lines),parse_mode="HTML",reply_markup=markup)
        if action == "usage" and step == "detail":
            usage = await shelter.request(token,path+"/usage")
            traffic = usage["traffic"]
            lines = [state["hostname"],str(usage["powerState"]),f'{traffic["usedGb"]} / {traffic["limitGb"]} GB']
            for k in ("cpu","ram"):
                if usage.get(k):
                    lines.append(f'{k.upper()}: {usage[k][-1]["pct"]}%')
            return await msg.reply_text("\n".join(lines),reply_markup=nonce_keyboard(state,[[("برگشت","detail")]],"shx"))
        if step == "detail" and (action in shelter.POWER or (action=="delete" and state["hourly"])):
            state.update(step="confirm",operation=action)
            warning = shelter.POWER.get(action,"حذف همیشگی سرور و دیسک")
            if action=="stop" and state["hourly"]:
                warning += "\n"+shelter.HOURLY
            return await msg.reply_text(f'{state["hostname"]}\n{warning}؟',
                reply_markup=nonce_keyboard(state,[[("تأیید","confirm"),("لغو","detail")]],"shx"))
        if step=="confirm" and action=="confirm":
            clear(context)
            if state["operation"]=="delete":
                await shelter.request(token,path+"/delete",body={"hostname":state["hostname"]})
            elif state["operation"] in shelter.POWER:
                await shelter.request(token,path+"/power",body={"action":state["operation"]})
            else:
                raise shelter.APIError("عملیات معتبر نیست.")
            return await msg.reply_text("درخواست ثبت شد.",reply_markup=InlineKeyboardMarkup([[colored_button("سرورها","sh:list")]]))
    except (shelter.APIError, InvalidToken, ArithmeticError, KeyError, TypeError, IndexError, ValueError, sqlite3.IntegrityError) as exc:
        await msg.reply_text(str(exc) if isinstance(exc,shelter.APIError) else "اطلاعات شلتر را بررسی کن. قبل از تکرار، فهرست سرورها را ببین.",
                             reply_markup=InlineKeyboardMarkup([[colored_button("منوی شلتر","sh:menu")]]))


def mizbanertebat_token(user_id):
    row = ADMIN_DB.execute(
        "SELECT token FROM mizbanertebat_accounts WHERE user_id = ?", (user_id,),
    ).fetchone()
    return row[0] if row else None


async def mizbanertebat_menu(message, user_id):
    saved = mizbanertebat_token(user_id) is not None
    rows = [[InlineKeyboardButton("🔑 تعویض کلید API" if saved else "🔑 ثبت کلید API", callback_data="miz:key")]]
    if saved:
        rows[:0] = [[colored_button("🖥 سرورهای من", "miz:list"), colored_button("💰 موجودی و حساب", "miz:balance")],
                    [colored_button("➕ ساخت سرور", "miz:create")]]
        rows.append([InlineKeyboardButton("🔄 آزمایش اتصال", callback_data="miz:test")])
    rows.append([InlineKeyboardButton("⬅️ دیتاسنترها", callback_data="datacenters")])
    await message.reply_text("🇮🇷 میزبان ارتباط\n🔔 هشدار زیر ۲۰۰ و ۱۰۰ هزار تومان", reply_markup=InlineKeyboardMarkup(rows))


async def miz_picker(message, state, page=0):
    choices = state["choices"]
    start = page * 8
    if start and start >= len(choices):
        raise mizbanertebat.APIError("این صفحه دیگر موجود نیست.")
    rows = [[(label, f"pick{i}")] for i, (_, label) in enumerate(choices[start:start+8],start)]
    pages = []
    if page:
        pages.append(("قبلی", f"page{page-1}"))
    if len(choices) > start+8:
        pages.append(("بعدی", f"page{page+1}"))
    if pages:
        rows.append(pages)
    if state["step"] == "servers":
        rows.append([("🔄 تازه‌سازی", "list")])
    rows.append([("⬅️ میزبان ارتباط", "menu")])
    title = {"servers":"سرورها", "plans":"انتخاب پلن", "images":"انتخاب سیستم‌عامل"}[state["step"]]
    await message.reply_text(f"🇮🇷 {title} · {len(choices)} مورد", reply_markup=nonce_keyboard(state, rows, "mz"))


async def miz_action(update, context):
    api = mizbanertebat
    uid, msg = update.effective_user.id, update.callback_query.message
    data = update.callback_query.data
    encrypted = mizbanertebat_token(uid)
    if not encrypted:
        raise api.APIError("ابتدا کلید API را ثبت کن.")
    fingerprint = hashlib.sha256(encrypted).hexdigest()
    token = SERVER_CIPHER.decrypt(encrypted).decode()
    if data.startswith("miz:"):
        clear(context)
        state = context.user_data["miz"] = {"account":fingerprint}
        action = data.split(":")[1]
    else:
        _, nonce, action = data.split(":")
        state = context.user_data.get("miz", {})
        if state.get("nonce") != nonce or state.get("account") != fingerprint:
            raise api.APIError("دکمه قدیمی است. دوباره از منو انتخاب کن.")
        state.pop("nonce")
    if action == "menu":
        clear(context)
        return await mizbanertebat_menu(msg,uid)
    if action == "balance":
        return await msg.reply_text(await api.account(token), reply_markup=InlineKeyboardMarkup([
            [colored_button("🔄 تازه‌سازی","miz:balance"),colored_button("⬅️ میزبان ارتباط","mizbanertebat")]]))
    if action == "list":
        servers = await api.servers(token)
        choices = [(api.identifier(row),datacenter_server_label(api.label(row),api.field(row,"status","state"),
                    api.address(row))) for row in servers]
        state.update(step="servers",choices=choices)
        return await miz_picker(msg,state)
    if action == "create":
        plans = await api.collection(token,"plans")
        state.update(step="plans", choices=[(api.identifier(row,"plan"),
            (api.label(row) + " · " + api.field(row,"price_formatted","monthly_price","price",default="قیمت اعلام نشده")
             + " " + api.field(row,"currency",default="")).strip()) for row in plans])
        return await miz_picker(msg,state)
    step = state.get("step")
    if step in ("servers","plans","images"):
        if action.startswith("page"):
            return await miz_picker(msg,state,int(action[4:]))
        if not action.startswith("pick") or int(action[4:]) >= len(state["choices"]):
            raise api.APIError("انتخاب معتبر نیست.")
        key, label = state["choices"][int(action[4:])]
        if step == "plans":
            images = await api.collection(token,"images")
            state.update(step="images",plan=key,plan_label=label,
                         choices=[(api.identifier(row,"image"),api.label(row)) for row in images])
            return await miz_picker(msg,state)
        if step == "images":
            state.update(step="name",image=key,image_label=label)
            return await msg.reply_text("نام سرور را با حروف انگلیسی، عدد و خط تیره بفرست. نمونه web-01")
        state.update(key=key)
        action = "refresh"
    if action == "refresh" and "key" in state:
        row = await api.detail(token,state["key"])
        state.update(step="detail", name=api.label(row), ip=api.address(row))
        rows = [[(api.ACTIONS[k],k) for k in ("start","stop","reboot")],
                [("🗑 حذف سرور","delete")], [("🔄 تازه‌سازی","refresh"),("⬅️ فهرست","list")]]
        markup = datacenter_node_controls(state,nonce_keyboard(state,rows,"mz"),
                                          cloud_saved.public_address([state["ip"]]))
        return await msg.reply_text(api.describe(row),parse_mode="HTML",reply_markup=markup)
    if step == "detail" and action in api.ACTIONS:
        state.update(step="confirm",operation=action)
        warning = "حذف سرور و داده‌های آن برگشت‌ناپذیر است.\n" if action == "delete" else ""
        return await msg.reply_text(f"{warning}{api.ACTIONS[action]} برای {state['name']} · {state['ip']}؟",
            reply_markup=nonce_keyboard(state,[[("تأیید","confirm"),("لغو","refresh")]],"mz"))
    if step == "confirm" and action == "confirm":
        clear(context)
        if state["operation"] == "create":
            await api.create(token,state["name"],state["plan"],state["image"])
        else:
            row = await api.detail(token,state["key"])
            if (api.label(row),api.address(row)) != (state["name"],state["ip"]):
                raise api.APIError("اطلاعات سرور تغییر کرده؛ دوباره انتخاب کن.")
            await api.operate(token,state["key"],state["operation"])
        return await msg.reply_text("✅ درخواست ثبت شد.",reply_markup=InlineKeyboardMarkup([
            [colored_button("🖥 فهرست سرورها","miz:list")]]))
    raise api.APIError("دوباره از منو انتخاب کن.")


async def miz_name(update, context):
    state = context.user_data["miz"]
    value = update.message.text.strip()
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?",value):
        return await update.message.reply_text("نام معتبر مثل web-01 بفرست.")
    state.update(step="confirm",operation="create",name=value)
    await update.message.reply_text(f"ساخت سرور {value}\nپلن: {state['plan_label']}\nسیستم‌عامل: {state['image_label']}\n"
        "هزینه طبق تعرفه پنل از حسابت کسر می‌شود. قبل از تأیید قیمت را بررسی کن.",
        reply_markup=nonce_keyboard(state,[[("تأیید ساخت و هزینه","confirm"),("لغو","menu")]],"mz"))


async def mizbanertebat_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    if query.data.startswith("mz:") or query.data in ("miz:list","miz:balance","miz:create"):
        try:
            return await miz_action(update, context)
        except (mizbanertebat.APIError, InvalidToken) as error:
            await query.message.reply_text(str(error) or "کلید ذخیره‌شده خوانده نشد.")
            return await mizbanertebat_menu(query.message, update.effective_user.id)
    clear(context)
    user_id = update.effective_user.id
    message = query.message
    if query.data == "miz:key":
        context.user_data["mizbanertebat_key"] = True
        await message.reply_text(
            "کلید API میزبان ارتباط را در یک خط بفرست. می‌توانی کلید را از مدیریت کلیدها در پنل ابری بگیری.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("مدیریت کلیدها", url="https://cloud.mizbanertebat.com/account#api"),
            ]]),
        )
        return
    if query.data == "miz:test":
        encrypted = mizbanertebat_token(user_id)
        if encrypted:
            try:
                await mizbanertebat.check_token(SERVER_CIPHER.decrypt(encrypted).decode())
            except mizbanertebat.APIError as error:
                await message.reply_text(str(error))
            except InvalidToken:
                await message.reply_text("کلید ذخیره‌شده خوانده نشد. دوباره آن را ثبت کن.")
            else:
                await message.reply_text("✅ اتصال API میزبان ارتباط برقرار است.")
    await mizbanertebat_menu(message, user_id)


async def mizbanertebat_text(update, context):
    message = update.message
    token = message.text.strip()
    await delete_secret_message(message)
    if not re.fullmatch(r"[!-~]{8,512}", token):
        await message.reply_text("کلید API را بدون عنوان و در یک خط بفرست.")
        return
    try:
        await mizbanertebat.check_token(token)
    except mizbanertebat.APIError as error:
        await message.reply_text(str(error))
        return
    user_id = update.effective_user.id
    with ADMIN_DB:
        previous = mizbanertebat_token(user_id)
        try:
            unchanged = previous and SERVER_CIPHER.decrypt(previous).decode() == token
        except InvalidToken:
            unchanged = False
        if not unchanged:
            ADMIN_DB.execute("DELETE FROM balance_levels WHERE user_id=? AND provider='mizbanertebat'", (user_id,))
        ADMIN_DB.execute("""
            INSERT INTO mizbanertebat_accounts VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET token = excluded.token
        """, (user_id, SERVER_CIPHER.encrypt(token.encode())))
    clear(context)
    await message.reply_text("✅ کلید API تأیید شد و به‌صورت رمزگذاری‌شده ذخیره شد.")
    await mizbanertebat_menu(message, user_id)


def doprax_token(user_id):
    row = ADMIN_DB.execute("SELECT token FROM doprax_accounts WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        raise doprax.APIError("ابتدا کلید API دوپراکس را ثبت کن.")
    return SERVER_CIPHER.decrypt(row[0]).decode()


async def doprax_menu(message):
    await message.reply_text("☁️ Doprax", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("🔑 ثبت یا تعویض کلید API", callback_data="dop:key")],
        [InlineKeyboardButton("📋 سرورهای موجود", callback_data="dop:list"),
         InlineKeyboardButton("💳 موجودی", callback_data="dop:balance")],
        [InlineKeyboardButton("➕ ساخت VPS", callback_data="dop:new")],
        [InlineKeyboardButton("⬅️ دیتاسنترها", callback_data="datacenters")],
    ]))


def datacenter_node_controls(state, markup, address, *, ssh_endpoint=None):
    state.pop("node_shortcut", None)
    if not address and not ssh_endpoint:
        return markup
    nonce = secrets.token_hex(8)
    endpoint = ssh_endpoint or (address, 22)
    state["node_shortcut"] = (nonce, address, endpoint)
    buttons = [colored_button("🛠 نود کردن این سرور", f"dcnode:{nonce}:install")]
    if address:
        buttons.append(colored_button("📊 مصرف در پنل", f"dcnode:{nonce}:usage"))
    return InlineKeyboardMarkup([*markup.inline_keyboard, buttons])


async def datacenter_node_button(update, context):
    query = update.callback_query
    if not private_admin(update):
        await query.answer()
        return
    _, nonce, action = query.data.split(":")
    shortcut = next((
        entry["node_shortcut"] for entry in context.user_data.values()
        if isinstance(entry, dict) and entry.get("node_shortcut", (None,))[0] == nonce
    ), None)
    if shortcut is None:
        await query.answer("جزئیات سرور را دوباره باز کن.")
        return
    await query.answer()
    _, address, endpoint = shortcut
    clear(context)
    if action == "usage":
        if address:
            await ask_panel_ip_usage_window(query.message, context, address)
        return
    context.user_data.update(action="node", address=endpoint)
    await query.message.reply_text(
        f"برای نصب نود پاسارگارد روی {endpoint[0]}، نام کاربری SSH را بفرست. مثلاً root یا ubuntu.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("لغو", callback_data="cancel")]]),
    )


def datacenter_server_label(name, status, address):
    if not address:
        return f"{name} · {status}"[:64]
    suffix = f" · {address}"
    return (f"{str(name)[:min(24, 64 - len(suffix))]}{suffix} · {status}")[:64]


async def doprax_show_list(message, state, token, page=1):
    rows, has_next = await doprax.instances(token, page)
    state.update(step="instances", choices=[row[0] for row in rows], page=page)
    keyboard = [
        [(datacenter_server_label(name, status, address), f"pick:{i}")]
        for i, (_, name, status, address) in enumerate(rows)
    ]
    pages = []
    if page > 1:
        pages.append(("⬅️ قبلی", f"list:{page - 1}"))
    if has_next:
        pages.append(("بعدی ➡️", f"list:{page + 1}"))
    if pages:
        keyboard.append(pages)
    keyboard.append([("منوی Doprax", "menu")])
    await message.reply_text(
        f"سرورهای Doprax · صفحهٔ {page}" if rows else "سروری در این صفحه نیست.",
        reply_markup=nonce_keyboard(state, keyboard, "dp"),
    )


async def doprax_show_details(message, state, token, instance):
    result = await doprax.details(token, instance)
    vm = result["service"]
    net = result.get("access") or {}
    vm_code = (vm.get("metadata") or {}).get("vm_code")
    state.update(step="detail", instance=instance, vm_code=vm_code, name=str(vm.get("name") or instance)[:120])
    rows = [[("روشن", "start"), ("خاموش", "stop"), ("ری‌استارت", "reboot")],
            [("🗑 حذف", "delete"), ("🔄 تازه‌سازی", "refresh")]]
    if vm_code:
        rows.append([("🔑 اطلاعات ورود", "access")])
    rows.append([("سرورهای موجود", f"list:{state.get('page', 1)}"), ("منوی Doprax", "menu")])
    await message.reply_text(
        f"{state['name']}\nشناسه: {instance}\nوضعیت: {vm.get('status') or '—'}"
        f"\nIPv4: {net.get('public_ipv4') or '—'}\nIPv6: {net.get('public_ipv6') or '—'}",
        reply_markup=datacenter_node_controls(state, nonce_keyboard(state, rows, "dp"), cloud_saved.public_address([net.get("public_ipv4"), net.get("public_ipv6")])),
    )


async def doprax_creation_picker(message, state, step, choices, prompt):
    state.update(step=step, choices=choices, prompt=prompt)
    await show_cloud_picker(message, state, 0, prompt, "dp", "منوی Doprax", "doprax")


async def doprax_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    message = query.message
    user_id = update.effective_user.id
    action = query.data
    if action.startswith("dp:"):
        _, nonce, action = action.split(":", 2)
        state = context.user_data.get("doprax", {})
        if nonce != state.get("nonce"):
            await message.reply_text("این دکمه قدیمی است. منوی Doprax را دوباره باز کن.")
            return
    else:
        clear(context)
        state = context.user_data["doprax"] = {}
        action = action.removeprefix("dop:")
    if action in {"doprax", "menu"}:
        clear(context)
        await doprax_menu(message)
        return
    if action == "key":
        state["step"] = "key"
        await message.reply_text("کلید API دوپراکس را از Account ← API Keys بگیر و در یک خط بفرست.")
        return
    try:
        token = doprax_token(user_id)
        step = state.get("step")
        if action == "balance":
            balance = await doprax.balance(token)
            await message.reply_text(
                f"موجودی قابل استفاده: {balance['available_balance_cents'] / 100:.2f} {balance['currency']}"
            )
            await doprax_menu(message)
        elif action == "list" or action.startswith("list:"):
            await doprax_show_list(message, state, token, int(action.split(":")[1]) if ":" in action else 1)
        elif action == "new":
            plans = await doprax.plans(token)
            await doprax_creation_picker(message, state, "plan", [
                (row, f"{row['plan']} · {row.get('monthly_price', '—')} {row.get('currency', '')}/ماه") for row in plans
            ], "پلن ProVM برای Ubuntu 24.04 را انتخاب کن.")
        elif action.startswith("page:") and step in {"plan", "location"}:
            page = int(action.split(":")[1])
            if page * 8 < len(state["choices"]):
                await show_cloud_picker(message, state, page, state["prompt"], "dp", "منوی Doprax", "doprax")
        elif action.startswith("pick:"):
            index = int(action.split(":")[1])
            if index >= len(state["choices"]):
                return
            value = state["choices"][index]
            if step == "instances":
                await doprax_show_details(message, state, token, value)
            elif step == "plan":
                row, label = value
                state.update(form={"plan": row["plan"]}, plan_label=label)
                await doprax_creation_picker(message, state, "location", [
                    (item["code"], item["name"]) for item in row["locations"]
                ], "موقعیت سرور را انتخاب کن.")
            elif step == "location":
                code, label = value
                state["form"]["location"] = code
                state.update(step="name", location_label=label, nonce=None)
                await message.reply_text("نام سرور را بفرست، مثلاً web-01.")
        elif action == "refresh" and step in {"detail", "confirm_password"}:
            await doprax_show_details(message, state, token, state["instance"])
        elif action == "access" and step == "detail":
            result = await doprax.access(token, state["vm_code"])
            text = f"نام کاربری: {result.get('vmUsername') or '—'}"
            password = result.get("tempPass")
            if password:
                text += f"\nرمز موقت: {password}"
            else:
                text += "\nبرای این سرور رمز موقت ارائه نشده."
            await message.reply_text(text, protect_content=True)
        elif action in doprax.OPERATIONS and step == "detail":
            state.update(step="confirm_operation", operation=action, request_id=secrets.token_hex(16))
            await message.reply_text(
                f"{doprax.OPERATIONS[action]} سرور «{state['name']}»؟\nشناسه: {state['instance']}",
                reply_markup=nonce_keyboard(state, [[("تأیید", "confirm"), ("لغو", f"list:{state['page']}")]], "dp"),
            )
        elif action == "confirm" and step in {"confirm_create", "confirm_operation"}:
            if step == "confirm_create":
                result = await doprax.create(token, state["form"], state["request_id"])
                instance = doprax.service_id(result["service_id"])
            else:
                instance = state["instance"]
                await doprax.operation(token, instance, state["operation"], state["request_id"])
            clear(context)
            await message.reply_text(f"✅ درخواست در صف Doprax ثبت شد.\nشناسهٔ سرور: {instance}")
            await doprax_menu(message)
    except doprax.APIError as error:
        await message.reply_text(str(error))
        await doprax_menu(message)
    except (InvalidToken, KeyError, TypeError, AttributeError):
        await message.reply_text("اطلاعات ذخیره‌شده یا پاسخ Doprax قابل خواندن نبود.")
        await doprax_menu(message)


async def doprax_text(update, context):
    message = update.message
    state = context.user_data["doprax"]
    value = message.text.strip()
    if state["step"] == "key":
        await delete_secret_message(message)
        if not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", value) or len(value) > 512:
            await message.reply_text("کلید API دوپراکس را در قالب prefix.secret بفرست.")
            return
        try:
            await doprax.balance(value)
        except doprax.APIError as error:
            await message.reply_text(str(error))
            return
        with ADMIN_DB:
            ADMIN_DB.execute("""
                INSERT INTO doprax_accounts VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET token = excluded.token
            """, (update.effective_user.id, SERVER_CIPHER.encrypt(value.encode())))
        clear(context)
        await message.reply_text("✅ اتصال Doprax تأیید شد و کلید رمزگذاری و ذخیره شد.")
        await doprax_menu(message)
        return
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}", value):
        await message.reply_text("نامی حداکثر ۶۳ کاراکتری با حروف انگلیسی، عدد یا خط تیره بفرست.")
        return
    state["form"]["name"] = value
    state.update(step="confirm_create", request_id=secrets.token_hex(16))
    await message.reply_text(
        f"VPS هزینه‌دار ساخته شود؟\nنام: {value}\nپلن: {state['plan_label']}"
        f"\nموقعیت: {state['location_label']}\nسیستم‌عامل: Ubuntu 24.04",
        reply_markup=nonce_keyboard(state, [[("✅ تأیید ساخت", "confirm"), ("لغو", "menu")]], "dp"),
    )


async def nocthost_menu(message):
    rows = [
        [("🔑 ثبت یا تعویض کلید API", "key")],
        [("📋 سرورهای موجود", "list"), ("➕ ساخت سرور", "new")],
        [("💰 موجودی حساب", "balance"), ("💳 شارژ حساب", "topup")],
        [("🧾 وضعیت پرداخت‌ها", "deposits")],
    ]
    await message.reply_text("☁️ nocthost", reply_markup=InlineKeyboardMarkup([
        *[[InlineKeyboardButton(label, callback_data=f"nh:{action}") for label, action in row] for row in rows],
        [InlineKeyboardButton("⬅️ دیتاسنترها", callback_data="datacenters")],
    ]))


def nocthost_token(user_id):
    row = ADMIN_DB.execute("SELECT token FROM nocthost_accounts WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        raise nocthost.APIError("اول کلید API حساب NoctHost را ثبت کن.")
    return SERVER_CIPHER.decrypt(row[0]).decode()


async def nocthost_picker(message, state, step, choices, prompt, page=0):
    state.update(step=step, choices=choices, prompt=prompt)
    await show_cloud_picker(message, state, page, prompt, "np", "⬅️ منوی nocthost", "nocthost")


async def nocthost_details(message, state, server):
    instance = server["id"]
    label = str(server.get("label") or instance)
    state.update(step="detail", instance=instance, label=label)
    nat = server.get("nat") or {}
    provider = str(server.get("provider") or "").lower()
    region = server.get("region")
    location = hetzner.location_label(region) if provider == "hetzner" else region or "—"
    text = (
        f"{label}\nشناسه: {instance}\nوضعیت: {server.get('status') or '—'}"
        f"\nدیتاسنتر: {server.get('provider') or '—'} · {location}"
        f"\nIPv4: {server.get('ipv4') or '—'}\nIPv6: {server.get('ipv6') or '—'}"
        f"\nهزینهٔ ساعتی: ${server.get('hourlyPrice', '—')}"
    )
    if nat.get("ipv4") and nat.get("sshPort"):
        text += f"\nورودی SSH: {nat['ipv4']}:{nat['sshPort']}"
    buttons = [[("🔄 تازه‌سازی", "refresh")]]
    if nocthost.can_change_root_password(server):
        buttons.append([("🔑 تغییر رمز root", "root_password")])
    if str(server.get("status", "")).upper() == "ACTIVE":
        buttons.append([("خاموش", "stop"), ("ری‌استارت", "reboot")])
        if str(server.get("accessType", "")).lower() == "rdp" and server.get("provider") == "vultr":
            buttons.append([("🔑 رمز ویندوز", "windows")])
    elif str(server.get("status", "")).upper() == "STOPPED":
        buttons.append([("روشن", "start")])
    buttons.append([("🗑 حذف", "delete")])
    nat_ip = cloud_saved.public_address([nat.get("ipv4")])
    endpoint = None
    if nat_ip and str(nat.get("sshPort") or "").isdigit():
        port = int(nat["sshPort"])
        if 1 <= port <= 65535:
            endpoint = (nat_ip, port)
    await message.reply_text(
        text,
        reply_markup=datacenter_node_controls(
            state, nonce_keyboard(state, buttons + [[("⬅️ سرورها", "list")]], "np"),
            cloud_saved.public_address([server.get("ipv4"), server.get("ipv6"), nat_ip]),
            ssh_endpoint=endpoint,
        ),
    )


async def nocthost_deposit(message, deposit, *, network=None):
    text = f"درخواست شارژ #{deposit['id']}\nوضعیت: {deposit.get('status', '—')}"
    for label, value in (
        ("مبلغ دلاری", deposit.get("amountUsd") or deposit.get("priceUsd")),
        ("ارز", deposit.get("coin")),
        ("شبکه", network),
        ("مقدار دقیق پرداخت", deposit.get("amountCrypto")),
        ("آدرس پرداخت", deposit.get("address")),
        ("انقضا", deposit.get("expiresAt")),
    ):
        if value is not None:
            text += f"\n{label}: {value}"
    url = deposit.get("invoiceUrl")
    rows = []
    if isinstance(url, str) and url.startswith("https://"):
        rows.append([InlineKeyboardButton("باز کردن صفحهٔ پرداخت", url=url)])
    if deposit.get("address"):
        rows.append([InlineKeyboardButton("📋 کپی آدرس پرداخت", copy_text=CopyTextButton(deposit["address"]))])
    rows.append([InlineKeyboardButton("🔄 وضعیت پرداخت‌ها", callback_data="nh:deposits")])
    await message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))


async def nocthost_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    message = query.message
    user_id = update.effective_user.id
    action = query.data
    if action.startswith("np:"):
        _, nonce, action = action.split(":", 2)
        state = context.user_data.get("nocthost", {})
        if nonce != state.get("nonce"):
            await message.reply_text("این دکمه قدیمی است. منوی nocthost را دوباره باز کن.")
            return
    else:
        clear(context)
        state = context.user_data["nocthost"] = {}
        action = action.removeprefix("nh:")
    if action == "nocthost":
        await nocthost_menu(message)
        return
    if action == "key":
        state["step"] = "key"
        await message.reply_text("کلید nh_… را از Profile ← API Keys بفرست. دسترسی‌های read، deploy، destroy و billing قابلیت‌های مربوط را فعال می‌کنند.")
        return
    step = state.get("step")
    try:
        token = nocthost_token(user_id)
        if action == "balance":
            result = await nocthost.request(token, "GET", "/billing")
            await message.reply_text(f"موجودی: ${result.get('balance', '—')}\nمصرف ساعتی: ${result.get('hourlySpend', '—')}")
            await nocthost_menu(message)
        elif action == "list":
            servers = (await nocthost.request(token, "GET", "/servers"))["servers"]
            await nocthost_picker(message, state, "instances", [
                (vm["id"], datacenter_server_label(
                    vm.get("label") or vm["id"], vm.get("status", "—"),
                    cloud_saved.public_address([vm.get("ipv4"), (vm.get("nat") or {}).get("ipv4"), vm.get("ipv6")]),
                )) for vm in servers
            ], "سرور NoctHost را انتخاب کن.")
        elif action == "new":
            pricing = await nocthost.request(token, "GET", "/pricing")
            offers = pricing["offers"]
            await nocthost_picker(message, state, "provider", [(p, p) for p in sorted({
                offer["providerId"] for offer in offers
            })], "ارائه‌دهنده را انتخاب کن.")
        elif action == "topup":
            catalog = await nocthost.request(token, "GET", "/billing/currencies")
            if catalog.get("blocked") or not catalog.get("sanctionsAttestedAt"):
                await message.reply_text("شرایط پرداخت و کشور صورتحساب را در داشبورد NoctHost بررسی و در صورت واجد شرایط بودن تأیید کن.")
                await nocthost_menu(message)
                return
            minimums = catalog.get("coinMinUsd") or {}
            choices = []
            if catalog.get("cardEnabled"):
                choices.append(({"body": {"method": "card"}, "minimum": catalog.get("cardMinUsd") or catalog["minUsd"]}, "💳 کارت بانکی"))
            for coin in catalog["currencies"]:
                label = " · ".join(filter(None, (coin.get("name") or coin["id"], coin.get("network"), coin["id"])))
                choices.append(({
                    "body": {"payCurrency": coin["id"]}, "minimum": minimums.get(coin["id"], catalog["minUsd"]),
                    "network": coin.get("network"),
                }, label))
            await nocthost_picker(message, state, "payment", choices, "ارز و شبکهٔ پرداخت یا کارت را انتخاب کن.")
        elif action == "deposits":
            deposits = (await nocthost.request(token, "GET", "/billing/deposits"))["deposits"]
            await nocthost_picker(message, state, "deposits", [
                (d["id"], f"{d.get('coin') or 'Card'} · ${d.get('amountUsd') or d.get('priceUsd')} · {d.get('status')} · {d['id'][:8]}")
                for d in deposits
            ], "پرداخت را انتخاب کن.")
        elif action.startswith("page:"):
            page = int(action.split(":")[1])
            if page * 8 < len(state.get("choices", [])):
                await nocthost_picker(message, state, step, state["choices"], state["prompt"], page)
        elif action.startswith("pick:"):
            index = int(action.split(":")[1])
            if index < len(state.get("choices", [])):
                choice, label = state["choices"][index]
                await nocthost_pick(message, state, token, choice, label)
        elif action in {"ipv4", "nat"} and step == "network":
            state["form"]["publicIpv4"] = action == "ipv4"
            await nocthost_picker(message, state, "image", nocthost.images("nocthost", state["form"]["planId"], {}), "سیستم‌عامل را انتخاب کن.")
        elif action == "refresh" and step == "detail":
            path = nocthost.item_path("servers", state["instance"])
            await nocthost_details(message, state, (await nocthost.request(token, "GET", path))["server"])
        elif action == "windows" and step == "detail":
            path = nocthost.item_path("servers", state["instance"])
            result = await nocthost.request(token, "GET", path + "/windows-password")
            await message.reply_text(f"نام کاربری: Administrator\nرمز: {result.get('password') or 'هنوز آماده نیست'}", protect_content=True)
        elif action == "root_password" and step == "detail":
            state.update(step="confirm_password")
            await message.reply_text(
                f"رمز root سرور «{state['label']}» تغییر کند؟ بعد از تأیید، رمز جدید در همین گفت‌وگو نمایش داده می‌شود.",
                reply_markup=nonce_keyboard(state, [[("تأیید تغییر رمز", "confirm"), ("انصراف", "refresh")]], "np"),
            )
        elif action in nocthost.OPERATIONS and step == "detail":
            state.update(step="confirm_operation", operation=action)
            await message.reply_text(
                f"{nocthost.OPERATIONS[action]} سرور «{state['label']}» انجام شود؟",
                reply_markup=nonce_keyboard(state, [[("تأیید", "confirm")]], "np"),
            )
        elif action == "confirm":
            await nocthost_confirm(message, state, token)
    except (nocthost.APIError, InvalidToken, KeyError, TypeError, ValueError) as error:
        await message.reply_text(str(error) if isinstance(error, nocthost.APIError) else "اطلاعات NoctHost قابل پردازش نبود.")
        await nocthost_menu(message)


async def nocthost_pick(message, state, token, choice, label):
    step = state["step"]
    if step == "instances":
        path = nocthost.item_path("servers", choice)
        await nocthost_details(message, state, (await nocthost.request(token, "GET", path))["server"])
    elif step == "provider":
        state["form"] = {"providerId": choice}
        pricing = await nocthost.request(token, "GET", "/pricing", params={"provider": choice})
        regions = sorted({offer["regionId"] for offer in pricing["offers"]})
        await nocthost_picker(message, state, "region", [
            (region, hetzner.location_label(region) if choice == "hetzner" else region) for region in regions
        ], "موقعیت سرور را انتخاب کن.")
    elif step == "region":
        state["form"]["regionId"] = choice
        pricing = await nocthost.request(
            token, "GET", "/pricing", params={"provider": state["form"]["providerId"], "region": choice},
        )
        offers = pricing["offers"]
        await nocthost_picker(message, state, "plan", [
            (offer, f"{offer['planId']} · {offer.get('vcpu', '—')} vCPU · {offer.get('ramGb', '—')} GB · ${offer.get('yourHourlyPrice', offer.get('hourlyPrice', '—'))}/h")
            for offer in offers
        ], "پلن سرور را انتخاب کن.")
    elif step == "plan":
        provider = state["form"]["providerId"]
        state["form"]["planId"] = choice["planId"]
        state.pop("choices", None)
        if provider == "nocthost":
            state["step"] = "network"
            buttons = [[("IPv6 + پورت‌های IPv4", "nat")]]
            if choice.get("withPublicIpv4") or choice.get("publicIpv4"):
                buttons.append([("IPv4 عمومی اختصاصی", "ipv4")])
            await message.reply_text("شبکهٔ سرور را انتخاب کن.", reply_markup=nonce_keyboard(state, buttons, "np"))
        else:
            await nocthost_picker(message, state, "image", nocthost.images(provider, choice["planId"], choice), "سیستم‌عامل را انتخاب کن.")
    elif step == "image":
        state["form"]["osId"] = choice
        state.update(step="label", image_label=label)
        await message.reply_text("اسم سرور را با حروف انگلیسی یا عدد بفرست.")
    elif step == "payment":
        state.update(step="amount", payment=choice, payment_label=label)
        await message.reply_text(f"مبلغ دلاری شارژ را بفرست. حداقل این روش ${choice['minimum']} است.")
    elif step == "deposits":
        path = nocthost.item_path("billing/deposits", choice)
        await nocthost_deposit(message, (await nocthost.request(token, "GET", path))["deposit"])


async def nocthost_confirm(message, state, token):
    step = state["step"]
    if step == "confirm_create":
        form = state["form"]
        result = await nocthost.request(token, "POST", "/servers", body=form, request_id=state["request_id"])
        state.pop("nonce", None)
        password = form.pop("password", None)
        state.pop("form", None)
        if password:
            await message.reply_text(f"رمز root سرور {form['label']}\n{password}", protect_content=True)
        await nocthost_details(message, state, result["server"])
    elif step == "confirm_topup":
        state.pop("nonce", None)
        try:
            result = await nocthost.request(token, "POST", "/billing/deposit", body=state["payment_body"])
        except nocthost.APIError:
            await message.reply_text("قبل از ثبت دوباره، «وضعیت پرداخت‌ها» را بررسی کن.")
            raise
        await nocthost_deposit(message, result["deposit"], network=state["payment"].get("network"))
    elif step == "confirm_password":
        state.pop("nonce", None)
        path = nocthost.item_path("servers", state["instance"])
        server = (await nocthost.request(token, "GET", path))["server"]
        if not nocthost.can_change_root_password(server):
            await message.reply_text("تغییر رمز root در وضعیت فعلی این سرور در دسترس نیست.")
            await nocthost_details(message, state, server)
            return
        try:
            result = await nocthost.request(
                token, "POST", path + "/root-password", body={"password": "Nh9!" + secrets.token_urlsafe(24)},
            )
        except nocthost.APIError:
            await message.reply_text(
                "اگر گزینهٔ تغییر رمز در داشبورد NoctHost فعال نیست، دسترسی بازیابی این سرور را بررسی کن. "
                "بعضی سرورهای Linode باید ابتدا خاموش شوند."
            )
            raise
        password = result.get("password")
        if not isinstance(password, str) or not password:
            raise nocthost.APIError("NoctHost رمز جدید را برنگرداند. وضعیت تغییر رمز را در داشبورد بررسی کن.")
        await message.reply_text(
            f"رمز جدید root سرور {state['label']}\n{password}",
            protect_content=True,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("📋 کپی رمز", copy_text=CopyTextButton(password)),
            ]]),
        )
        await nocthost_menu(message)
    elif step == "confirm_operation":
        state.pop("nonce", None)
        path = nocthost.item_path("servers", state["instance"])
        operation = state["operation"]
        if operation == "delete":
            await nocthost.request(token, "DELETE", path)
            await message.reply_text("درخواست حذف سرور پذیرفته شد.")
            await nocthost_menu(message)
        else:
            result = await nocthost.request(token, "POST", f"{path}/{operation}")
            await nocthost_details(message, state, result["server"])


async def nocthost_text(update, context):
    message = update.message
    state = context.user_data["nocthost"]
    value = message.text.strip()
    user_id = update.effective_user.id
    try:
        if state["step"] == "key":
            await delete_secret_message(message)
            if not re.fullmatch(r"nh_[A-Za-z0-9_-]{1,508}", value):
                await message.reply_text("کلید API را با پیشوند nh_ بفرست.")
                return
            await nocthost.request(value, "GET", "/billing")
            with ADMIN_DB:
                ADMIN_DB.execute("""
                    INSERT INTO nocthost_accounts VALUES (?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET token = excluded.token
                """, (user_id, SERVER_CIPHER.encrypt(value.encode())))
            clear(context)
            await message.reply_text("✅ اتصال NoctHost تأیید شد.")
            await nocthost_menu(message)
        elif state["step"] == "label":
            if not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", value):
                await message.reply_text("نام باید ۱ تا ۶۴ کاراکتر از حروف انگلیسی، عدد، نقطه، خط تیره یا زیرخط باشد.")
                return
            form = state["form"]
            form["label"] = value
            quote = await nocthost.request(nocthost_token(user_id), "POST", "/servers/quote", body=form)
            if quote.get("refusal") or quote.get("covers") is not True:
                await message.reply_text("NoctHost ساخت این ترکیب را تأیید نکرد. موجودی، پلن و سیستم‌عامل را بررسی کن.")
                await nocthost_menu(message)
                return
            if form["osId"] not in nocthost.WINDOWS:
                form["password"] = "Nh9!" + secrets.token_urlsafe(24)
            state.update(step="confirm_create", request_id=secrets.token_hex(16))
            await message.reply_text(
                f"سرور هزینه‌دار ساخته شود؟\n{value} · {form['providerId']} · {form['regionId']} · {form['planId']}"
                f"\n{state['image_label']}\nساعتی: ${quote.get('hourlyPrice')}\nبرداشت اولیه: ${quote.get('firstChargeUsd')}",
                reply_markup=nonce_keyboard(state, [[("✅ تأیید ساخت", "confirm")]], "np"),
            )
        elif state["step"] == "amount":
            if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,2})?", value) or Decimal(value) < Decimal(str(state["payment"]["minimum"])):
                await message.reply_text(f"مبلغ معتبر دلاری وارد کن. حداقل ${state['payment']['minimum']}.")
                return
            # Copy the user-confirmed amount into the API's JSON number field.
            state.update(step="confirm_topup", payment_body={**state["payment"]["body"], "amountUsd": float(value)})
            await message.reply_text(
                f"درخواست پرداخت ${value} با {state['payment_label']} ساخته شود؟",
                reply_markup=nonce_keyboard(state, [[("✅ ساخت درخواست پرداخت", "confirm")]], "np"),
            )
    except (nocthost.APIError, InvalidToken, KeyError, TypeError, ValueError, InvalidOperation) as error:
        await message.reply_text(str(error) if isinstance(error, nocthost.APIError) else "اطلاعات NoctHost قابل پردازش نبود.")


TUNNEL_STATUSES = {
    "pending": "منتظر تأیید مدیر", "provisioning": "در انتظار تکمیل ساخت",
    "active": "فعال", "disabled": "غیرفعال", "rejected": "رد شده",
}


async def port_tunnel_menu(message, state, user_id):
    admin = state["admin"]
    state["step"] = "menu"
    if admin:
        gateway_id = port_tunnel.gateway(ADMIN_DB)
        row = port_tunnel_source(gateway_id)
        gateway = f"\nورودی مشترک: {server_label(*row[:3])}" if row else "\nهنوز سرور ورودی انتخاب نشده."
        text = "🔀 مدیریت پورت تانل اشتراکی" + gateway + "\nبازهٔ انتخاب خودکار TCP: 20000–20999"
        buttons = [
            [("➕ افزودن سرور جدید", "add_gateway"), ("🖥 انتخاب سرور ورودی", "gateway")],
            [("📋 همهٔ درخواست‌ها و تانل‌ها", "list")],
        ]
    else:
        text = "🔀 پورت تانل اشتراکی"
        buttons = [[("➕ درخواست تانل", "new"), ("📋 تانل‌های من و مصرف", "list")]]
    await message.reply_text(text, reply_markup=nonce_keyboard(state, buttons, "pt"))


def port_tunnel_source(gateway_id):
    return ADMIN_DB.execute("""
        SELECT host, port, username, secret FROM servers WHERE user_id = ? AND id = ?
    """, (MAIN_OWNER_ID, gateway_id)).fetchone()


async def port_tunnel_gateway_picker(message, state):
    rows = ADMIN_DB.execute(
        "SELECT id, host, port, username FROM servers WHERE user_id = ? ORDER BY id DESC", (MAIN_OWNER_ID,),
    ).fetchall()
    state.update(step="gateway", choices=[(sid, server_label(host, port, username)) for sid, host, port, username in rows])
    await port_tunnel_picker(message, state)


async def port_tunnel_picker(message, state, page=0):
    if state["step"] == "gateway":
        prompt = "سرور ورودی اشتراکی را از سرورهای ذخیره‌شدهٔ خودت انتخاب کن."
    else:
        prompt = "تانل یا درخواست را انتخاب کن."
    await show_cloud_picker(
        message, state, page, prompt, "pt", "⬅️ منوی پورت تانل",
        "pt_admin" if state["admin"] else "port_tunnel",
    )


def run_shared_tunnel(row, source, operation, *, unit_port, new_port=None):
    _, _, target, target_port, status, _, listen, entry, marker = row
    host, ssh_port, username, secret = source
    password, pkey = ssh_auth.decode(SERVER_CIPHER.decrypt(secret) if secret is not None else None)
    client = connect(host, ssh_port, username, password, pkey)
    try:
        peer = ip_address(client.get_transport().sock.getpeername()[0].split("%", 1)[0])
        public_port = new_port if operation == "move" else listen
        if operation in {"install", "move"} and str(peer) == target and public_port == target_port:
            return 78, ""
        sudo = "" if username == "root" else "sudo -n "
        command = port_tunnel.command(
            sudo, operation, unit_port, marker, target, target_port, peer.version,
            move=(listen, new_port, status) if operation == "move" else None,
        )
        code, output = run(client, command, timeout=50)
        if operation == "install" and not code:
            output = port_tunnel.endpoint(str(peer) if peer.is_global else host, listen)
        if operation == "move" and not code:
            output = port_tunnel.endpoint(parse_address(entry)[0], new_port)
        return code, output
    finally:
        client.close()


async def shared_tunnel_ingress(entry):
    host, port = parse_address(entry)
    try:
        addresses = await host_checks.public_ips(host)
    except host_checks.CheckError:
        return False

    async def probe(address):
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(address, port), timeout=5)
        except (OSError, asyncio.TimeoutError):
            return False
        writer.close()
        return True

    return any(await asyncio.gather(*(probe(ip) for ip in addresses[:4])))


async def port_tunnel_detail(message, state, row):
    tunnel_id, user_id, target, target_port, status, _, _, entry, _ = row
    state.update(step="detail", tunnel_id=tunnel_id)
    text = f"تانل #{tunnel_id}\nمقصد: {port_tunnel.endpoint(target, target_port)}\nوضعیت: {TUNNEL_STATUSES[status]}"
    if state["admin"]:
        text += f"\nآیدی کاربر: {user_id}"
    requested = port_tunnel.requested_port(ADMIN_DB, tunnel_id)
    if entry:
        text += f"\nورودی کانفیگ: {entry}"
    elif requested is not None:
        text += f"\nپورت ورودی درخواستی: {requested}"
    _, new_port = port_tunnel.port_settings(ADMIN_DB, tunnel_id)
    if new_port is not None:
        text += f"\nآخرین پورت واردشده برای تغییر: {new_port}"
    buttons = [[("⬅️ فهرست", "list")]]
    if status in {"active", "disabled"}:
        buttons.insert(0, [("📊 حجم ارسالی", "stats")])
    if status == "active":
        buttons[0].append(("🧪 تست اتصال", "test"))
    if status in {"active", "disabled"}:
        buttons.insert(-1, [("✏️ تغییر پورت", "other_port")])
    buttons.insert(-1, [("🗑 حذف تانل", "delete")])
    if state["admin"]:
        if status in {"pending", "provisioning", "disabled"}:
            buttons.insert(0, [("✅ تأیید و فعال‌سازی", "approve")])
        if status == "pending":
            buttons.insert(1, [("رد درخواست", "reject")])
        if status == "active":
            buttons.insert(1, [("⏹ غیرفعال‌کردن", "disable")])
    keyboard = nonce_keyboard(state, buttons, "pt")
    if entry:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 کپی آدرس کانفیگ", copy_text=CopyTextButton(entry))],
            *keyboard.inline_keyboard,
        ])
    await message.reply_text(text, reply_markup=keyboard)


async def provision_shared_tunnel(message, row):
    tunnel_id, _, _, _, status, gateway_id, listen, _, _ = row
    gateway_id = gateway_id if gateway_id is not None else port_tunnel.gateway(ADMIN_DB)
    source = port_tunnel_source(gateway_id)
    if not source:
        await message.reply_text("سرور ورودی تنظیم نشده یا دیگر در فهرست سرورها در دسترس نیست.")
        return
    if source[3] is None and not os.getenv("SSH_KEY_PATH"):
        await message.reply_text("اطلاعات ورود SSH سرور ورودی در دسترس نیست.")
        return
    requested = port_tunnel.requested_port(ADMIN_DB, tunnel_id)
    if requested == source[1]:
        await message.reply_text("پورت درخواستی همان پورت SSH سرور ورودی است. یک پورت دیگر انتخاب کن.")
        return
    excluded = set()
    for _ in range(5):
        if listen is None:
            listen = port_tunnel.reserve(ADMIN_DB, tunnel_id, gateway_id, excluded, requested=requested)
            if listen is None:
                await message.reply_text(
                    "پورت درخواستی قبلاً به تانل دیگری اختصاص داده شده است."
                    if requested is not None else "پورت آزادی در بازهٔ انتخاب خودکار باقی نمانده."
                )
                return
        row = port_tunnel.get(ADMIN_DB, tunnel_id)
        unit_port, _ = port_tunnel.port_settings(ADMIN_DB, tunnel_id)
        code, output = await asyncio.to_thread(run_shared_tunnel, row, source, "install", unit_port=unit_port)
        if not code:
            with ADMIN_DB:
                ADMIN_DB.execute("UPDATE shared_tunnels SET status = 'active', endpoint = ? WHERE id = ?", (output, tunnel_id))
            await message.reply_text("✅ تانل فعال شد. کاربر آدرس ورودی را در «تانل‌های من» می‌بیند.")
            return
        if code != 74 or status == "disabled":
            await message.reply_text(port_tunnel.ERRORS.get(code, "فعال‌سازی تانل تأیید نشد. همان درخواست را دوباره بررسی کن."))
            return
        excluded.add(listen)
        listen = None
        with ADMIN_DB:
            ADMIN_DB.execute("UPDATE shared_tunnels SET listen_port = NULL, unit_port = NULL WHERE id = ?", (tunnel_id,))
        if requested is not None:
            await message.reply_text("پورت درخواستی روی سرور ورودی اشغال است. برای یک پورت دیگر درخواست بده.")
            return
    await message.reply_text("پنج پورت بررسی‌شده روی سرور اشغال بودند. بازهٔ ورودی سرور را بررسی کن.")


def tunnel_move_error(row, new_port):
    tunnel_id, _, _, _, _, gateway_id, listen, _, _ = row
    source = port_tunnel_source(gateway_id)
    if source is None:
        return "سرور ورودی این تانل در دسترس نیست."
    if new_port == listen:
        return "این شماره همان پورت فعلی تانل است."
    if new_port == source[1]:
        return "این شماره پورت SSH سرور ورودی است. یک پورت دیگر انتخاب کن."
    if new_port in port_tunnel.occupied_ports(ADMIN_DB, gateway_id, except_id=tunnel_id):
        return "این پورت به تانل دیگری اختصاص داده شده است."
    return None


async def port_tunnel_request_action(update):
    if not private_operator(update):
        return
    query = update.callback_query
    _, tunnel_id, action = query.data.split(":")
    row = port_tunnel.get(ADMIN_DB, int(tunnel_id))
    if row and row[4] in {"pending", "provisioning"}:
        if action == "approve":
            try:
                await provision_shared_tunnel(query.message, row)
            except (OSError, EOFError, InvalidToken, UnsupportedAlgorithm, paramiko.SSHException, ValueError, TypeError):
                await query.message.reply_text("دسترسی SSH به سرور ورودی کامل نشد. دوباره تلاش کن.")
            row = port_tunnel.get(ADMIN_DB, row[0])
            if row and row[4] in {"pending", "provisioning"}:
                return
        elif row[4] == "pending":
            with ADMIN_DB:
                ADMIN_DB.execute("UPDATE shared_tunnels SET status = 'rejected' WHERE id = ?", (row[0],))
            await query.message.reply_text(f"درخواست تانل #{row[0]} رد شد.")
        else:
            await query.message.reply_text("فعال‌سازی قبلاً شروع شده. برای پاک‌کردن این تانل، از گزینهٔ حذف استفاده کن.")
            return
    else:
        await query.message.reply_text("این درخواست دیگر در انتظار بررسی نیست.")
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass


async def port_tunnel_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    message = query.message
    user_id = update.effective_user.id
    if query.data.startswith("pt_request:"):
        await port_tunnel_request_action(update)
        return
    if query.data in {"port_tunnel", "pt_admin"}:
        admin = query.data == "pt_admin"
        if admin and not private_operator(update):
            return
        clear(context)
        state = context.user_data["port_tunnel"] = {"admin": admin}
        await port_tunnel_menu(message, state, user_id)
        return
    _, nonce, action = query.data.split(":", 2)
    state = context.user_data.get("port_tunnel", {})
    if nonce != state.get("nonce"):
        await message.reply_text("این دکمه قدیمی است. دوباره منوی پورت تانل را باز کن.")
        return
    admin = state["admin"] and private_operator(update)
    if state["admin"] and not admin:
        return
    if action == "add_gateway" and admin:
        clear(context)
        context.user_data["action"] = "add_tunnel_gateway"
        await ask_address(message)
        return
    if action == "auto_port" and not admin and state.get("step") == "listen_port":
        await submit_port_tunnel(context.bot, message, state, user_id)
        return
    if action == "new" and not admin:
        if not port_tunnel_source(port_tunnel.gateway(ADMIN_DB)):
            await message.reply_text("مدیر هنوز سرور ورودی را تنظیم نکرده.")
            return
        state.pop("gateway_id", None)
        state.update(step="target", nonce=None)
        await message.reply_text("IP عمومی نود خودت را بفرست.")
        return
    if action == "gateway":
        if admin:
            await port_tunnel_gateway_picker(message, state)
        return
    if action == "list":
        scope = "" if admin else " WHERE user_id = ?"
        rows = ADMIN_DB.execute(
            "SELECT id, target, target_port, status FROM shared_tunnels" + scope + " ORDER BY id DESC",
            () if admin else (user_id,),
        ).fetchall()
        choices = [(tid, f"#{tid} · {port_tunnel.endpoint(host, port)} · {TUNNEL_STATUSES[status]}")
                   for tid, host, port, status in rows]
        state.update(step="list", choices=choices)
        await port_tunnel_picker(message, state)
        return
    if action.startswith(("pick:", "page:")) and state["step"] in {"list", "gateway"}:
        verb, raw = action.split(":")
        index = int(raw)
        if verb == "page":
            if index * 8 < len(state["choices"]):
                await port_tunnel_picker(message, state, index)
            return
        if index >= len(state["choices"]):
            return
        chosen = state["choices"][index][0]
        if state["step"] == "gateway":
            source = port_tunnel_source(chosen)
            if not source or (source[3] is None and not os.getenv("SSH_KEY_PATH")):
                await message.reply_text("اول اتصال SSH این سرور را ذخیره کن.")
                return
            port_tunnel.set_gateway(ADMIN_DB, chosen)
            await port_tunnel_menu(message, state, user_id)
            return
        row = port_tunnel.get(ADMIN_DB, chosen)
        if row and (admin or row[1] == user_id):
            await port_tunnel_detail(message, state, row)
        return
    if state.get("step") not in {"detail", "confirm_operation"}:
        return
    row = port_tunnel.get(ADMIN_DB, state["tunnel_id"])
    if not row or (not admin and row[1] != user_id):
        return
    tunnel_id, _, _, _, status, gateway_id, _, _, _ = row
    unit_port, _ = port_tunnel.port_settings(ADMIN_DB, tunnel_id)
    if action == "other_port" and status in {"active", "disabled"} and state["step"] == "detail":
        state.update(step="move_port")
        await message.reply_text(
            "شمارهٔ پورت ورودی جدید را بفرست.",
            reply_markup=nonce_keyboard(state, [[("⬅️ فهرست", "list")]], "pt"),
        )
        return
    if state["step"] == "detail" and (action == "delete" or (
        admin and action in {"approve", "disable", "reject"}
    )):
        state.update(step="confirm_operation", operation=action, expected_status=status)
        label = {"approve": "فعال‌سازی", "disable": "غیرفعال‌کردن", "reject": "رد درخواست", "delete": "حذف"}[action]
        text = f"عملیات «{label}» برای تانل #{tunnel_id} انجام شود؟"
        if action == "delete":
            text += "\nآدرس ورودی و آمار این تانل بعد از حذف از دسترس خارج می‌شوند."
        await message.reply_text(text, reply_markup=nonce_keyboard(state, [[("تأیید", "confirm"), ("لغو", "list")]], "pt"))
        return
    try:
        if action == "test" and status == "active":
            source = port_tunnel_source(gateway_id)
            if source and row[7]:
                (code, _), ingress = await asyncio.gather(
                    asyncio.to_thread(run_shared_tunnel, row, source, "test", unit_port=unit_port),
                    shared_tunnel_ingress(row[7]),
                )
                public = "✅ پورت ورودی از میزبان ربات در دسترس است." if ingress else "❌ پورت ورودی از میزبان ربات در دسترس نیست."
                remote = "✅ سرویس ورودی فعال است و از سرور ورودی به مقصد اتصال TCP برقرار شد." if not code else (
                    "❌ " + port_tunnel.ERRORS.get(code, "بررسی اتصال از سرور ورودی کامل نشد.")
                )
                await message.reply_text(f"{public}\n{remote}")
            else:
                await message.reply_text("سرور یا آدرس ورودی این تانل در دسترس نیست.")
        elif action == "stats" and status in {"active", "disabled"}:
            source = port_tunnel_source(gateway_id)
            if source:
                code, output = await asyncio.to_thread(run_shared_tunnel, row, source, "stats", unit_port=unit_port)
                amount = output.strip()
                if not code and re.fullmatch(r"[0-9]{1,24}", amount):
                    number = int(amount)
                    await message.reply_text(f"📊 حجم ارسالی از نود به سمت کلاینت\n{number / 1024**3:.3f} GiB ({number:,} بایت)")
                else:
                    await message.reply_text(port_tunnel.ERRORS.get(code, "آمار مصرف در دسترس نیست."))
            else:
                await message.reply_text("سرور ورودی این تانل در دسترس نیست.")
        elif (
            action == "confirm" and state["step"] == "confirm_operation" and status == state["expected_status"]
            and (admin or state["operation"] == "delete")
        ):
            state.pop("nonce", None)
            operation = state["operation"]
            if operation == "delete":
                if row[6] is not None:
                    source = port_tunnel_source(gateway_id)
                    if source is None:
                        await message.reply_text("سرور ورودی در دسترس نیست. حذف تانل تأیید نشد.")
                        await port_tunnel_detail(message, state, row)
                        return
                    code, _ = await asyncio.to_thread(run_shared_tunnel, row, source, "delete", unit_port=unit_port)
                    if code:
                        await message.reply_text(port_tunnel.ERRORS.get(code, "حذف تانل روی سرور تأیید نشد."))
                        await port_tunnel_detail(message, state, row)
                        return
                with ADMIN_DB:
                    ADMIN_DB.execute("DELETE FROM shared_tunnels WHERE id = ?", (tunnel_id,))
                await message.reply_text(f"✅ تانل #{tunnel_id} حذف شد.")
                await port_tunnel_menu(message, state, user_id)
                return
            if operation == "approve" and status in {"pending", "provisioning", "disabled"}:
                await provision_shared_tunnel(message, row)
            elif operation == "disable" and status == "active":
                source = port_tunnel_source(gateway_id)
                if source:
                    code, _ = await asyncio.to_thread(run_shared_tunnel, row, source, "disable", unit_port=unit_port)
                    if not code:
                        with ADMIN_DB:
                            ADMIN_DB.execute("UPDATE shared_tunnels SET status = 'disabled' WHERE id = ?", (tunnel_id,))
                    else:
                        await message.reply_text(port_tunnel.ERRORS.get(code, "غیرفعال‌کردن تانل تأیید نشد."))
                else:
                    await message.reply_text("سرور ورودی این تانل در دسترس نیست.")
            elif operation == "reject" and status == "pending":
                with ADMIN_DB:
                    ADMIN_DB.execute("UPDATE shared_tunnels SET status = 'rejected' WHERE id = ?", (tunnel_id,))
    except (OSError, EOFError, InvalidToken, UnsupportedAlgorithm, paramiko.SSHException, ValueError, TypeError):
        await message.reply_text("دسترسی SSH به سرور ورودی کامل نشد. وضعیت همان درخواست را از منو دوباره بررسی کن.")
    await port_tunnel_detail(message, state, port_tunnel.get(ADMIN_DB, tunnel_id))


async def submit_port_tunnel(bot, message, state, user_id, requested=None):
    tunnel_id = port_tunnel.add(
        ADMIN_DB, user_id, state["target"], state["target_port"], requested=requested, gateway_id=state.get("gateway_id"),
    )
    target = port_tunnel.endpoint(state["target"], state["target_port"])
    ingress = requested if requested is not None else "خودکار"
    try:
        await bot.send_message(
            chat_id=MAIN_OWNER_ID,
            text=f"🔀 درخواست جدید تانل #{tunnel_id}\nآیدی کاربر: {user_id}\nمقصد: {target}\nپورت ورودی: {ingress}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ تأیید و فعال‌سازی", callback_data=f"pt_request:{tunnel_id}:approve"),
                InlineKeyboardButton("❌ رد درخواست", callback_data=f"pt_request:{tunnel_id}:reject"),
            ]]),
        )
    except TelegramError as exc:
        logging.warning("Could not notify operator about shared tunnel %s (%s)", tunnel_id, type(exc).__name__)
    await message.reply_text("درخواست ثبت شد. بعد از تأیید مدیر، آدرس ورودی در «تانل‌های من» نمایش داده می‌شود.")
    await port_tunnel_detail(message, state, port_tunnel.get(ADMIN_DB, tunnel_id))


async def port_tunnel_text(update, context):
    message = update.message
    state = context.user_data["port_tunnel"]
    value = message.text.strip()
    if state["step"] == "target":
        try:
            state.update(target=port_tunnel.destination(value), step="target_port")
        except ValueError:
            await message.reply_text("یک IPv4 یا IPv6 عمومی بدون پورت بفرست.")
            return
        await message.reply_text("پورت سرویس نود خودت را بفرست، مثلاً 443.")
        return
    try:
        target_port = port_tunnel.port(value)
    except ValueError:
        await message.reply_text("شمارهٔ پورت را از ۱ تا ۶۵۵۳۵ بفرست.")
        return
    if state["step"] == "target_port":
        state.update(step="listen_port", target_port=target_port)
        await message.reply_text(
            "پورت ورودی کانفیگ روی سرور مشترک را بفرست، مثلاً 8443.",
            reply_markup=nonce_keyboard(state, [[("انتخاب خودکار پورت", "auto_port")]], "pt"),
        )
        return
    if state["step"] == "move_port":
        row = port_tunnel.get(ADMIN_DB, state["tunnel_id"])
        admin = state["admin"] and private_operator(update)
        if not row or row[4] not in {"active", "disabled"}:
            await message.reply_text("این تانل دیگر برای تغییر پورت در دسترس نیست.")
            return
        if (state["admin"] and not admin) or (not admin and row[1] != update.effective_user.id):
            return
        if error := tunnel_move_error(row, target_port):
            await message.reply_text(error)
            return
        with ADMIN_DB:
            ADMIN_DB.execute("UPDATE shared_tunnels SET move_port = ? WHERE id = ?", (target_port, row[0]))
        unit_port, _ = port_tunnel.port_settings(ADMIN_DB, row[0])
        try:
            code, output = await asyncio.to_thread(
                run_shared_tunnel, row, port_tunnel_source(row[5]), "move",
                unit_port=unit_port, new_port=target_port,
            )
        except (OSError, EOFError, InvalidToken, UnsupportedAlgorithm, paramiko.SSHException, ValueError, TypeError):
            await message.reply_text("دسترسی SSH به سرور ورودی کامل نشد. دوباره تلاش کن.")
            return
        if code:
            await message.reply_text(port_tunnel.ERRORS.get(code, "تغییر پورت روی سرور تأیید نشد."))
            return
        with ADMIN_DB:
            ADMIN_DB.execute(
                """UPDATE shared_tunnels SET listen_port = ?, endpoint = ?, requested_port = ?, move_port = NULL
                   WHERE id = ?""",
                (target_port, output, target_port, row[0]),
            )
        await message.reply_text("✅ پورت ورودی تغییر کرد. شمارهٔ پورت را در کانفیگ هم به‌روز کن.")
        await port_tunnel_detail(message, state, port_tunnel.get(ADMIN_DB, row[0]))
        return
    await submit_port_tunnel(context.bot, message, state, update.effective_user.id, target_port)


PUBLISH_PROMPTS = {
    "destination": "لینک عمومی t.me/example، آیدی کانال مثل @example یا شناسهٔ عددی کانال با پیشوند -100 را بفرست. شما و ربات باید مجوز انتشار داشته باشید.",
    "hours": "فاصلهٔ انتشار را به ساعت از ۱ تا ۱۶۸ بفرست.",
    "count": "تعداد کانفیگ در هر نوبت را از ۱ تا ۲۰ بفرست.",
    "name": "نام مشترک کانفیگ‌ها را بفرست (حداکثر ۶۴ حرف).",
    "header": "متن بالای کانفیگ را بفرست (حداکثر ۵۰۰ حرف). برای حذف، یک خط تیره بفرست.",
    "footer": "متن زیر پست را بفرست (حداکثر ۵۰۰ حرف). برای حذف، یک خط تیره بفرست.",
}


async def education_button(update, context):
    query = update.callback_query
    if query.data.startswith("edu:vote:"):
        await editorial.vote(query, ADMIN_DB)
        return
    await query.answer()
    if not private_admin(update):
        return
    clear(context)
    uid = update.effective_user.id
    message = query.message
    if query.data == "edu:menu":
        await message.reply_text("کانال آموزش و فناوری را انتخاب کن.", reply_markup=editorial.keyboard([
            [("کانال اول", "1:menu"), ("کانال دوم", "2:menu")],
        ]))
        return
    _, raw_slot, action, *args = query.data.split(":")
    slot = int(raw_slot)
    cfg = editorial.settings(ADMIN_DB, uid, slot)
    prompts = {
        "limit": "حداکثر پست روزانه از ۱ تا ۲۰",
        "gap": "حداقل فاصلهٔ پست‌ها به دقیقه از ۱ تا ۱۴۴۰",
        "window": "ساعت شروع و پایان به وقت تهران، مثلاً 9 23",
        "times": "ساعت‌های ثابت را با فاصله بفرست، مثلاً 10:30 16:00 22:00 یا برای زمان تصادفی عدد 0 را بفرست.",
        "length": "حداکثر طول کل پست از ۳۰۰ تا ۱۸۰۰ حرف",
        "footer": "امضای آموزشی تا ۲۰۰ حرف یا - برای حذف",
        "edit": f"متن کامل جایگزین همراه با منبع و امضا، تا {cfg['length']} حرف",
    }
    if action in {"send", "rewrite", "edit", "reject"}:
        row = editorial.draft(ADMIN_DB, uid, slot)
        if not row or args != [row[0]]:
            await message.reply_text("این پیش‌نویس بسته شده.")
            return
    if action == "destination":
        context.user_data.update(publish_field=(slot, action), education_destination=True)
        await message.reply_text(PUBLISH_PROMPTS[action] + "\nمقصد با بخش کانفیگ مشترک است. تغییر کانال، زمان‌بندی هر دو بخش این کانال را متوقف می‌کند.")
        return
    if action == "ask" and slot == 0:
        if uid in editorial.DIAG_BUSY:
            await message.reply_text("بررسی قبلی هنوز تمام نشده.")
            return
        if editorial.active_model(ADMIN_DB, uid, cfg) == "بدون کلید":
            await message.reply_text("اول کلید سرویس را در بخش مدل و کلید ثبت کن.",
                                     reply_markup=editorial.keyboard([[("مدل و کلید", "0:models")]]))
            return
        context.user_data["education"] = (0, "ask", [cfg["provider"], cfg.get("fallback")])
        await message.reply_text(f"شرح مشکل، سیستم‌عامل و متن خطا رو در یک پیام بفرست. فقط همین پیام به {cfg['provider']} "
                                 f"ارسال می‌شه. جایگزین در صورت خطا: {cfg.get('fallback') or 'خاموش'}.\n"
                                 "رمز، کلید، توکن و اطلاعات شخصی رو حذف کن. درخواست ممکنه هزینه داشته باشه.",
                                 reply_markup=editorial.keyboard([[("انصراف", "0:menu")]]))
        return
    if action in {"list", "pick", "try", "dslist", "dspick", "dstry", "dsbalance", "vblist", "vbprice", "vbpick", "vbtry"}:
        provider = {"ds": "DeepSeek", "vb": "Vibi"}.get(action[:2], "Gemini")
        await temporary_reply(message, f"در حال بررسی {provider}…")
        context.application.create_task(editorial.model_picker(
            ADMIN_DB, SERVER_CIPHER, context.bot, uid, slot, action.removeprefix("ds").removeprefix("vb"),
            args[0] if args else "0", provider))
        return
    if action == "backup":
        if not args:
            rows = [[(name, f"{slot}:backup:{name}")] for name in editorial.MODELS if name != cfg["provider"]]
            rows.append([("خاموش", f"{slot}:backup:off"), ("بازگشت", f"{slot}:models")])
            await message.reply_text("اگر سرویس اصلی خطا بدهد، متن درخواست به سرویس انتخابی هم ارسال می‌شود و ممکن است هزینه داشته باشد. جایگزین را انتخاب کن.", reply_markup=editorial.keyboard(rows))
            return
        if args[0] == "off":
            cfg.pop("fallback", None)
        elif args[0] == cfg["provider"] or not ADMIN_DB.execute(
                "SELECT 1 FROM ai_keys WHERE uid=? AND provider=?", (uid, args[0])).fetchone():
            await message.reply_text("جایگزین باید کلید ثبت‌شده داشته باشد و با سرویس اصلی فرق کند.")
            return
        else:
            cfg["fallback"] = args[0]
        editorial.save(ADMIN_DB, uid, slot, cfg)
        await editorial.menu(ADMIN_DB, context.bot, uid, slot)
        return
    if action == "models":
        rows = [[(name, f"{slot}:model:{name}"), ("ثبت کلید", f"{slot}:key:{name}")] for name in editorial.MODELS]
        rows.insert(0, [("📋 مدل و تعرفه Vibi", f"{slot}:vblist:0")])
        rows.insert(0, [("📋 مدل Gemini", f"{slot}:list:0"), ("📋 مدل DeepSeek", f"{slot}:dslist:0")])
        rows.append([("💰 موجودی DeepSeek", f"{slot}:dsbalance"),
                     (f"جایگزین: {cfg.get('fallback') or 'خاموش'}", f"{slot}:backup")])
        rows.append([(f"🔌 تست اتصال {cfg['provider']}", f"{slot}:check")])
        rows.append([("بازگشت", f"{slot}:menu")])
        await message.reply_text("سرویس را انتخاب کن یا کلیدش را ثبت کن. تست یک درخواست کوتاه با احتمال هزینه می‌فرستد.", reply_markup=editorial.keyboard(rows))
        return
    if action == "check":
        await temporary_reply(message, "در حال بررسی اتصال مدل…")
        context.application.create_task(editorial.check_model(ADMIN_DB, SERVER_CIPHER, context.bot, uid, cfg["provider"], editorial.active_model(ADMIN_DB, uid, cfg)))
        return
    if action == "key":
        prompts["key"] = f"کلید {args[0]} را بفرست. در خط دوم می‌توانی نام مدل را وارد کنی. پیش‌فرض {editorial.MODELS[args[0]]}"
        if args[0] == "Vibi":
            prompts["key"] = "فقط کلید API از Vibi را بفرست. Claude Kiro نام گروه است. مدل را بعد از ثبت کلید با دکمه انتخاب کن."
    if action in prompts:
        context.user_data["education"] = (slot, action, args)
        await message.reply_text(prompts[action])
        return
    if action == "model":
        cfg["provider"] = args[0]
        if cfg.get("fallback") == args[0]:
            cfg.pop("fallback")
    elif action in {"topics", "topic"}:
        selected = list(cfg["topics"])
        if args:
            topic = args[0]
            if topic not in editorial.TOPICS:
                return
            if topic in selected:
                if len(selected) > 1:
                    selected.remove(topic)
            else:
                selected.append(topic)
            cfg["topics"] = selected
            editorial.save(ADMIN_DB, uid, slot, cfg)
        rows = [[(("✅ " if key in selected else "▫️ ") + label, f"{slot}:topic:{key}")]
                for key, label in editorial.TOPICS.items()]
        await message.reply_text("حداقل یک موضوع فعال بماند.", reply_markup=editorial.keyboard(
            rows + [[("بازگشت", f"{slot}:menu")]]))
        return
    elif action == "free":
        cfg["free"] = not cfg["free"]
    elif action == "tone":
        tones = ["خودمونی", "رسمی", "هیجانی"]
        cfg["tone"] = tones[(tones.index(cfg["tone"]) + 1) % len(tones)]
    elif action in {"manual", "auto", "review"}:
        if action != "manual" and (not config_publish.settings(ADMIN_DB, uid, slot).destination or not ADMIN_DB.execute(
                "SELECT 1 FROM ai_keys WHERE uid=? AND provider=?", (uid, cfg["provider"])).fetchone()):
            await message.reply_text("اول مقصد و کلید سرویس را ثبت کن.")
            return
        cfg["mode"] = action
        cfg["next"] = editorial.next_time(cfg, int(time.time()))
    elif action == "reject":
        with ADMIN_DB:
            ADMIN_DB.execute("UPDATE ai_posts SET status='rejected' WHERE id=?", (row[0],))
    elif action in {"make", "send", "rewrite"}:
        if uid in editorial.BUSY:
            await message.reply_text("درخواست قبلی در حال اجراست.")
            return
        await temporary_reply(message, "در حال پردازش…")
        context.application.create_task(editorial.run(ADMIN_DB, SERVER_CIPHER, context.bot, uid, slot,
                                                      user_has_access, action, args[0] if args else ""))
        return
    editorial.save(ADMIN_DB, uid, slot, cfg)
    await editorial.menu(ADMIN_DB, context.bot, uid, slot)


async def education_text(update, context):
    message = update.message
    uid = update.effective_user.id
    slot, field, args = context.user_data["education"]
    cfg = editorial.settings(ADMIN_DB, uid, slot)
    value = message.text.strip()
    if field == "ask" and slot == 0:
        if args != [cfg["provider"], cfg.get("fallback")] or uid in editorial.DIAG_BUSY:
            clear(context)
            await editorial.menu(ADMIN_DB, context.bot, uid, slot)
            return
        try:
            prompt = editorial.diagnostic_prompt(value)
        except editorial.EditorialError as exc:
            await delete_secret_message(message)
            await message.reply_text(str(exc))
            return
        clear(context)
        await temporary_reply(message, "🔍 در حال بررسی مشکل…")
        editorial.DIAG_BUSY.add(uid)
        context.application.create_task(editorial.diagnose(ADMIN_DB, SERVER_CIPHER, context.bot, uid,
                                                           cfg, prompt, user_has_access))
        return
    try:
        if field == "key":
            await delete_secret_message(message)
            provider = args[0]
            key, selected = editorial.parse_model_key(value, provider)
            model = selected or editorial.MODELS[provider]
            with ADMIN_DB:
                ADMIN_DB.execute("INSERT OR REPLACE INTO ai_keys VALUES(?,?,?,?)",
                                 (uid, provider, model, SERVER_CIPHER.encrypt(key.encode())))
            cfg["provider"] = provider
            if cfg.get("fallback") == provider:
                cfg.pop("fallback")
            if provider in {"Gemini", "DeepSeek", "Vibi"} and selected:
                cfg[provider.lower() + "_model"] = model.removeprefix("models/")
        elif field == "edit":
            row = editorial.draft(ADMIN_DB, uid, slot)
            if not row or row[0] != args[0] or not value or len(value) > cfg["length"]:
                raise ValueError
            with ADMIN_DB:
                ADMIN_DB.execute("UPDATE ai_posts SET body=? WHERE id=?", (value, row[0]))
            clear(context)
            await editorial.preview(context.bot, uid, slot, editorial.draft(ADMIN_DB, uid, slot))
            return
        elif field == "window":
            start, end = map(int, value.split())
            if not 0 <= start < end <= 24:
                raise ValueError
            cfg.update(start=start, end=end)
        elif field == "times":
            times = set()
            for item in ([] if value == "0" else value.split()):
                hour, minute = map(int, item.split(":"))
                if not 0 <= hour < 24 or not 0 <= minute < 60:
                    raise ValueError
                times.add(hour * 60 + minute)
            cfg["times"] = sorted(times)
        elif field == "footer":
            if len(value) > 200:
                raise ValueError
            cfg["footer"] = "" if value == "-" else value
        else:
            low, high = {"limit": (1, 20), "length": (300, 1800), "gap": (1, 1440)}[field]
            if not low <= int(value) <= high:
                raise ValueError
            cfg[field] = int(value)
        if field in {"times", "window"} and any(not cfg["start"] <= t // 60 < cfg["end"] for t in cfg["times"]):
            raise ValueError
    except editorial.EditorialError as exc:
        await message.reply_text(str(exc))
        return
    except ValueError:
        error = ("زمان‌های ثابت باید در بازهٔ فعالیت باشند." if field in {"times", "window"}
                 else "ورودی برای این تنظیم معتبر نیست.")
        await message.reply_text(error)
        return
    if field in {"times", "window", "limit"}:
        cfg["next"] = editorial.next_time(cfg, int(time.time()))
    editorial.save(ADMIN_DB, uid, slot, cfg)
    clear(context)
    if field == "key":
        await message.reply_text(f"کلید {provider} ذخیره شد. برای بررسی دسترسی، تست اتصال را بزن.")
    await editorial.menu(ADMIN_DB, context.bot, uid, slot)
    if field == "key" and args[0] in {"Gemini", "DeepSeek", "Vibi"}:
        context.application.create_task(editorial.model_picker(ADMIN_DB, SERVER_CIPHER, context.bot, uid, slot, provider=args[0]))


async def education_job(context):
    now = int(time.time())
    pending = set(editorial.BUSY)
    for uid, slot, data in ADMIN_DB.execute("SELECT uid,slot,data FROM ai_settings WHERE slot IN (1,2)").fetchall():
        cfg = json.loads(data)
        if not cfg["next"] or cfg["next"] > now or uid in pending or not user_has_access(uid):
            continue
        reason = editorial.blocked(ADMIN_DB, uid, slot, cfg, now, True)
        if reason and not cfg["times"]:
            cfg["next"] = now + 300
        else:
            cfg["next"] = editorial.next_time(cfg, now)
        editorial.save(ADMIN_DB, uid, slot, cfg)
        if not reason and not editorial.draft(ADMIN_DB, uid, slot):
            pending.add(uid)
            context.application.create_task(editorial.run(ADMIN_DB, SERVER_CIPHER, context.bot, uid, slot, user_has_access))


async def config_vote_button(update, context):
    query = update.callback_query
    message = query.message
    if not message or message.chat.type != "channel":
        await query.answer("از پست اصلی کانال رأی بده.")
        return
    counts = config_publish.record_vote(
        ADMIN_DB, message.chat.id, message.message_id, query.from_user.id, int(query.data[-1]),
    )
    await query.answer("رأی شما ثبت شد.")
    markup = config_publish.vote_keyboard(*counts)
    if getattr(message, "reply_markup", None) != markup:
        try:
            await query.edit_message_reply_markup(reply_markup=markup)
        except TelegramError:
            # The vote is committed even if Telegram temporarily rejects an edit.
            pass


async def publish_menu(message, uid, slot):
    cfg = config_publish.settings(ADMIN_DB, uid, slot)
    rows = [
        [("📦 تغییر به گروهی", "group") if not cfg.grouped else ("📄 تغییر به تکی", "single")],
        [("📢 کانال مقصد", "destination"), ("✏️ نام کانفیگ", "name")],
        [("⏰ فاصلهٔ ارسال", "hours"), ("🔢 تعداد", "count")],
        [("📝 امضای بالا", "header"), ("📝 امضای پایین", "footer")],
        [("🇮🇷 تغییر فیلتر پینگ", "ping")],
        [("⏸ توقف", "stop") if cfg.due else ("▶️ شروع خودکار", "start"), ("📤 انتشار فوری", "now")],
    ]
    markup = [[InlineKeyboardButton(label, callback_data=f"publish:{slot}:{action}") for label, action in row] for row in rows]
    markup.append([InlineKeyboardButton("⬅️ انتخاب کانال", callback_data="publish:menu")])
    await message.reply_text(
        f"📢 کانال {slot} · انتشار خودکار {'فعال' if cfg.due else 'خاموش'}\nمقصد: {cfg.destination or 'ثبت نشده'}"
        f"\n{config_publish.next_publication(cfg.due)}"
        f"\nهر {cfg.hours} ساعت، حداکثر {cfg.count} کانفیگ\nنوع انتشار: {'گروهی' if cfg.grouped else 'تکی'}\nفیلتر پینگ ایران: {'فعال' if cfg.ping else 'خاموش'}"
        f"\nنام: {cfg.name}\nامضای بالا: {cfg.header or 'ندارد'}\nامضای پایین: {cfg.footer or 'ندارد'}",
        reply_markup=InlineKeyboardMarkup(markup),
    )


async def publish_report(bot, uid, slot):
    report = await config_publish.publish(ADMIN_DB, bot, uid, user_has_access, slot)
    upcoming = config_publish.next_publication(config_publish.settings(ADMIN_DB, uid, slot).due)
    if upcoming:
        report += "\n" + upcoming
    try:
        await bot.send_message(uid, f"کانال {slot}\n{report}")
    except TelegramError:
        pass


async def publish_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    uid = update.effective_user.id
    parts = query.data.split(":")
    message = query.message
    clear(context)
    if len(parts) == 2:
        rows = []
        for slot in (1, 2):
            destination = config_publish.settings(ADMIN_DB, uid, slot).destination or "ثبت کانال"
            rows.append([InlineKeyboardButton(f"کانال {slot} · {destination}", callback_data=f"publish:{slot}:menu")])
        rows.append([InlineKeyboardButton("⬅️ جمع‌آوری کانفیگ", callback_data="collect:menu")])
        await message.reply_text("کانال مقصد را انتخاب کن.", reply_markup=InlineKeyboardMarkup(rows))
        return
    slot, action = int(parts[1]), parts[2]
    cfg = config_publish.settings(ADMIN_DB, uid, slot)
    if action in PUBLISH_PROMPTS:
        context.user_data["publish_field"] = (slot, action)
        await message.reply_text(PUBLISH_PROMPTS[action])
        return
    if action in {"start", "now"} and (not cfg.destination or not channel_configs.sources(ADMIN_DB, uid)):
        await message.reply_text("ابتدا کانال مقصد و منابع را ثبت کن.")
    elif action == "now":
        await temporary_reply(message, "بررسی و انتشار شروع شد. گزارش را همین‌جا می‌فرستم.")
        context.application.create_task(publish_report(context.bot, uid, slot))
    elif action == "start" and not cfg.due:
        config_publish.save(ADMIN_DB, uid, cfg._replace(due=int(time.time()) + cfg.hours * 3600), slot)
    elif action == "stop":
        config_publish.save(ADMIN_DB, uid, cfg._replace(due=0), slot)
    elif action in {"group", "single"}:
        config_publish.save(ADMIN_DB, uid, cfg._replace(grouped=int(action == "group")), slot)
    elif action == "ping":
        config_publish.save(ADMIN_DB, uid, cfg._replace(ping=1 - cfg.ping), slot)
    await publish_menu(message, uid, slot)


async def publish_text(update, context):
    uid = update.effective_user.id
    slot, field = context.user_data["publish_field"]
    value = update.message.text.strip()
    cfg = config_publish.settings(ADMIN_DB, uid, slot)
    try:
        if field == "destination":
            value = await config_publish.verify(context.bot, uid, config_publish.destination_id(value))
            if value == config_publish.settings(ADMIN_DB, uid, 3 - slot).destination:
                await update.message.reply_text("این کانال قبلاً ثبت شده. کانال دیگری بفرست.")
                return
            if value != cfg.destination:
                education = editorial.settings(ADMIN_DB, uid, slot)
                education.update(mode="manual", next=0)
                editorial.save(ADMIN_DB, uid, slot, education)
                with ADMIN_DB:
                    ADMIN_DB.execute("DELETE FROM ai_posts WHERE uid=? AND slot=? AND status='draft'", (uid, slot))
                cfg = cfg._replace(due=0)
        elif field in {"hours", "count"}:
            value = int(value)
            if not 1 <= value <= (168 if field == "hours" else 20):
                raise ValueError
            if field == "hours" and cfg.due:
                cfg = cfg._replace(due=int(time.time()) + value * 3600)
        elif field == "name" and (not value or len(value) > 64 or not value.isprintable()):
            raise ValueError
        elif field in {"header", "footer"}:
            if len(value) > 500:
                raise ValueError
            if value == "-":
                value = ""
    except config_publish.DestinationError as exc:
        await update.message.reply_text(str(exc))
        return
    except (ValueError, TelegramError):
        await update.message.reply_text("مقدار یا دسترسی تأیید نشد. " + PUBLISH_PROMPTS[field])
        return
    config_publish.save(ADMIN_DB, uid, cfg._replace(**{field: value}), slot)
    education_target = context.user_data.get("education_destination")
    clear(context)
    if field == "destination":
        await update.message.reply_text(f"✅ کانال {slot} با شناسهٔ {value} تأیید شد و مجوز ارسال بررسی شد.")
    if education_target:
        return await editorial.menu(ADMIN_DB, context.bot, uid, slot)
    await publish_menu(update.message, uid, slot)


async def publish_job(context):
    now = int(time.time())
    pending = set(config_publish.busy)
    for uid, slot in ADMIN_DB.execute(
        "SELECT user_id, slot FROM config_publish WHERE due BETWEEN 1 AND ? ORDER BY due, slot", (now,),
    ).fetchall():
        if uid in pending:
            continue
        cfg = config_publish.settings(ADMIN_DB, uid, slot)
        config_publish.save(ADMIN_DB, uid, cfg._replace(due=now + cfg.hours * 3600), slot)
        if user_has_access(uid):
            pending.add(uid)
            context.application.create_task(publish_report(context.bot, uid, slot))


async def collector_menu(message, uid):
    channels = channel_configs.sources(ADMIN_DB, uid)
    schedule = ADMIN_DB.execute("SELECT hours FROM config_schedule WHERE user_id=?", (uid,)).fetchone()
    interval = f"هر {schedule[0]} ساعت" if schedule else "خاموش"
    rows = [[InlineKeyboardButton(f"📋 مدیریت منابع ({len(channels)})", callback_data="collect:sources")]]
    rows.append([InlineKeyboardButton("📢 انتشار در کانال", callback_data="publish:menu")])
    if channels:
        rows.extend([
            [InlineKeyboardButton("📄 دریافت TXT", callback_data="collect:file"),
             InlineKeyboardButton("📋 متن کپی‌شونده", callback_data="collect:text")],
            [InlineKeyboardButton("⏰ زمان‌بندی", callback_data="collect:time")],
        ])
    rows.append([InlineKeyboardButton("منوی اصلی", callback_data="cancel")])
    await message.reply_text(
        f"جمع‌آوری کانفیگ از پیام‌های اخیر کانال‌های عمومی\nارسال خودکار فایل‌های جدید: {interval}\n"
        "نام کانفیگ‌ها vmessprotocol است. متن طولانی به‌صورت فایل ارسال می‌شود.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def collector_sources(message, uid):
    channels = channel_configs.sources(ADMIN_DB, uid)
    rows = [[InlineKeyboardButton("➕ افزودن کانال", callback_data="collect:add")]]
    rows.extend([InlineKeyboardButton(f"حذف @{name}", callback_data=f"collect:remove:{name}")]
                for name in channels)
    rows.append([InlineKeyboardButton("⬅️ جمع‌آوری کانفیگ", callback_data="collect:menu")])
    await message.reply_text(f"کانال‌های منبع ({len(channels)})", reply_markup=InlineKeyboardMarkup(rows))


async def collector_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    uid = update.effective_user.id
    message = query.message
    clear(context)
    _, action, *args = query.data.split(":")
    if action == "add":
        context.user_data["collector_add"] = True
        await message.reply_text("لینک عمومی یا @username کانال‌ها را هرکدام در یک خط بفرست.")
        return
    if action == "time":
        rows = [[InlineKeyboardButton(f"هر {hours} ساعت", callback_data=f"collect:set:{hours}")]
                for hours in channel_configs.INTERVALS]
        rows.append([InlineKeyboardButton("خاموش", callback_data="collect:set:0")])
        await message.reply_text("فاصلهٔ ارسال کانفیگ‌های جدید را انتخاب کن.", reply_markup=InlineKeyboardMarkup(rows))
        return
    if action in {"file", "text"}:
        await temporary_reply(message, "در حال بررسی پیش‌نمایش کانال‌ها…")
        await channel_configs.collect(ADMIN_DB, context.bot, uid, action, user_has_access)
    with ADMIN_DB:
        if action == "remove":
            ADMIN_DB.execute("DELETE FROM config_sources WHERE user_id=? AND channel=?", (uid, args[0]))
        if action == "set" and int(args[0]) in channel_configs.INTERVALS:
            hours = int(args[0])
            ADMIN_DB.execute("INSERT OR REPLACE INTO config_schedule VALUES (?,?,?)",
                             (uid, hours, int(time.time()) + hours * 3600))
        if (action == "set" and args[0] == "0") or not channel_configs.sources(ADMIN_DB, uid):
            ADMIN_DB.execute("DELETE FROM config_schedule WHERE user_id=?", (uid,))
    if action in {"sources", "remove"}:
        await collector_sources(message, uid)
    else:
        await collector_menu(message, uid)


async def collector_add(update, context):
    uid = update.effective_user.id
    names = set(channel_configs.sources(ADMIN_DB, uid))
    for value in update.message.text.split():
        match = channel_configs.CHANNEL.fullmatch(value)
        if not match:
            await update.message.reply_text("لینک عمومی معتبر بفرست. نمونه: https://t.me/example")
            return
        names.add(match[1].lower())
    if len(names) > 20:
        await update.message.reply_text("حداکثر ۲۰ کانال می‌توانی ثبت کنی.")
        return
    with ADMIN_DB:
        ADMIN_DB.executemany("INSERT OR IGNORE INTO config_sources VALUES (?,?)", [(uid, name) for name in names])
    clear(context)
    await collector_sources(update.message, uid)


async def collector_job(context):
    now = int(time.time())
    for uid, hours in ADMIN_DB.execute("SELECT user_id, hours FROM config_schedule WHERE due<=?", (now,)).fetchall():
        with ADMIN_DB:
            ADMIN_DB.execute("UPDATE config_schedule SET due=? WHERE user_id=? AND due<=?",
                             (now + hours * 3600, uid, now))
        if user_has_access(uid):
            try:
                await channel_configs.collect(ADMIN_DB, context.bot, uid, "auto", user_has_access)
            except TelegramError:
                continue


async def config_rename_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    clear(context)
    context.user_data["config_rename"] = {"step": "links"}
    await query.message.reply_text(
        "لینک‌های کانفیگ را در یک پیام بفرست. هر لینک روی یک خط باشد. "
        "می‌توانی بین لینک‌ها سه خط خالی یا بیشتر بگذاری."
    )


async def config_rename_text(update, context):
    message = update.message
    state = context.user_data["config_rename"]
    if state["step"] == "links":
        links = [line.strip() for line in message.text.splitlines() if line.strip()]
        if not links:
            await message.reply_text("حداقل یک لینک کانفیگ بفرست.")
            return
        invalid = []
        for index, link in enumerate(links, 1):
            try:
                config_rename.rename(link, "test")
            except ValueError:
                invalid.append(str(index))
        if invalid:
            await message.reply_text(
                "این لینک‌ها معتبر نیستند یا قالبشان پشتیبانی نمی‌شود: "
                + "، ".join(invalid) + "\nفهرست را دوباره بفرست."
            )
            return
        state.update(step="name", config_urls=links)
        await message.reply_text(f"{len(links)} کانفیگ شناسایی شد. اسم مشترک جدید را بفرست.")
        return
    name = message.text.strip()
    if not 1 <= len(name) <= 128 or any(ord(char) < 32 or ord(char) == 127 for char in name):
        await message.reply_text("اسم را در یک خط و حداکثر ۱۲۸ کاراکتر بفرست.")
        return
    links = [config_rename.rename(link, name) for link in state["config_urls"]]
    result = "\n\n\n\n".join(links)
    clear(context)
    await message.reply_text(f"✅ اسم {len(links)} کانفیگ تغییر کرد.")
    if len(result.encode("utf-16-le")) // 2 <= 3500:
        keyboard = None
        if len(result) <= 256:
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("کپی", copy_text=CopyTextButton(result))]])
        await message.reply_text(f"<pre>{escape(result)}</pre>", parse_mode="HTML", reply_markup=keyboard)
    else:
        await message.reply_document(document=result.encode(), filename="renamed-configs.txt")


async def navigation_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    chat_id = update.effective_chat.id
    page = navigation.previous(chat_id) if query.data == navigation.BACK else None
    clear(context)
    if page is None:
        navigation.reset(chat_id)
        await query.message.reply_text("عملیات سرور را انتخاب کن.", reply_markup=menu(private_operator(update)))
        return
    state, markup = navigation.reissue(page, context.bot)
    context.user_data.update(state)
    await query.message.reply_text(page.text, reply_markup=markup)


async def servers_command(update, context):
    if private_admin(update):
        clear(context)
        await show_server_folders(update, context)


async def register_commands(application):
    public = [
        BotCommand("start", "🏠 شروع و نمایش منوی اصلی"),
        BotCommand("servers", "🖥 سرورهای من"),
        BotCommand("datacenters", "☁️ دیتاسنترها"),
        BotCommand("ip", "🔎 جست‌وجوی سراسری IP"),
        BotCommand("license", "🎟 ثبت لایسنس"),
        BotCommand("cancel", "❌ لغو عملیات جاری"),
        BotCommand("menu", "🏠 بازگشت به منوی اصلی"),
    ]
    owner = public + [
        BotCommand("uploads", "⚙️ مدیریت آپلود پیشرفته"),
        BotCommand("downloads", "📥 دانلود منیجر"),
        BotCommand("backpack", "🔗 تانل هوشمند BackPack"),
        BotCommand("movies", "🎬 فیلم و سریال"),
        BotCommand("resources", "📊 منابع میزبان ربات"),
        BotCommand("update", "🔄 به‌روزرسانی هرمس"),
    ]
    for scope, commands in ((BotCommandScopeAllPrivateChats(), public),
                            (BotCommandScopeChat(MAIN_OWNER_ID), owner)):
        try:
            await application.bot.set_my_commands(commands, scope=scope)
        except TelegramError as exc:
            logging.warning("Telegram command registration failed for %s (%s)", scope.type, type(exc).__name__)
    try:
        await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except TelegramError as exc:
        logging.warning("Telegram menu registration failed (%s)", type(exc).__name__)


async def start(update, context):
    if update.effective_chat.type == "private":
        user = update.effective_user
        with ADMIN_DB:
            ADMIN_DB.execute("""
                INSERT INTO bot_users VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET display_name = excluded.display_name,
                    username = excluded.username, seen_at = excluded.seen_at
            """, (user.id, user.full_name, user.username, int(time.time())))
    if private_admin(update):
        navigation.reset(update.effective_chat.id)
        clear(context)
        await update.message.reply_text("Hermes Agent | هرمس ایجنت\nعملیات سرور را انتخاب کن.", reply_markup=menu(private_operator(update)))
    elif update.effective_chat.type == "private":
        clear(context)
        user_id = update.effective_user.id
        rows = [[InlineKeyboardButton("🎟 وارد کردن کد لایسنس", callback_data="redeem_license")]]
        await update.message.reply_text(
            f"برای استفاده از امکانات مدیریت سرور به لایسنس نیاز داری. آیدی عددی تو: {update.effective_user.id}\n"
            "کد لایسنس را وارد کن یا آیدی‌ات را برای مدیر بفرست.",
            reply_markup=InlineKeyboardMarkup(rows),
        )


def shared_totp_choices(user_id):
    return [(aid, f"{name} · از {owner}") for aid, owner, name in totp_accounts.shared(ADMIN_DB, user_id)
            if user_has_access(owner)]


async def totp_menu(message, user_id):
    rows = [[InlineKeyboardButton("🤝 استفادهٔ چندنفره", callback_data="twofa:shared")]]
    if user_has_access(user_id):
        rows.insert(0, [InlineKeyboardButton("🔐 حساب‌های من", callback_data="twofa:mine"),
                        InlineKeyboardButton("➕ افزودن حساب", callback_data="twofa:add")])
        rows.insert(1, [InlineKeyboardButton("☑️ اشتراک گروهی", callback_data="twofa:bulk")])
    await message.reply_text("🔐 کدهای 2FA", reply_markup=InlineKeyboardMarkup(rows))


async def totp_picker(message, state, step, choices, prompt, page=0):
    state.update(step=step, choices=choices, prompt=prompt)
    await show_cloud_picker(message, state, page, prompt, "tfa", "🔐 کدهای 2FA", "twofa")


async def totp_show_code(message, state, row, own):
    account_id, _, name, encrypted = row
    code, seconds = totp_accounts.current(SERVER_CIPHER.decrypt(encrypted))
    state.update(step="code", account_id=account_id, own=own)
    buttons = [[("🔄 کد جدید", "refresh")]]
    if own:
        buttons.append([("✏️ تغییر اسم", "rename"), ("🤝 مدیریت اشتراک", "sharing")])
        buttons.append([("🗑 حذف حساب", "delete")])
    buttons.append([("بازگشت به فهرست", "mine" if own else "shared")])
    await message.reply_text(
        f"{escape(name)}\n<code>{code}</code>\nاعتبار هنگام ارسال: {seconds} ثانیه",
        parse_mode="HTML", protect_content=True, reply_markup=nonce_keyboard(state, buttons, "tfa"),
    )


async def totp_sharing_menu(message, state, account_id, name, page=0):
    recipients = ADMIN_DB.execute(
        "SELECT recipient FROM totp_shares WHERE account_id = ? ORDER BY recipient", (account_id,),
    ).fetchall()
    state.update(step="recipients", account_id=account_id, choices=[(row[0], str(row[0])) for row in recipients],
                 prompt=f"گیرندگان «{name}». برای لغو اشتراک، آیدی گیرنده را انتخاب کن.")
    page = min(page, max(0, (len(recipients) - 1) // 8))
    offset = page * 8
    rows = [[(str(row[0]), f"pick:{index}")] for index, row in enumerate(recipients[offset:offset + 8], offset)]
    pages = []
    if page:
        pages.append(("قبلی", f"page:{page - 1}"))
    if offset + 8 < len(recipients):
        pages.append(("بعدی", f"page:{page + 1}"))
    if pages:
        rows.append(pages)
    rows.extend([[("➕ اشتراک با آیدی عددی", "grant")], [("⬅️ کد حساب", "refresh")]])
    await message.reply_text(state["prompt"], reply_markup=nonce_keyboard(state, rows, "tfa"))


def totp_bulk_page(state, page):
    choices = state["choices"]
    selected = state["selected"]
    offset = page * 8
    rows = [
        [(f"{'✅' if account_id in selected else '⬜'} {name[:60]}", f"toggle:{index}")]
        for index, (account_id, name) in enumerate(choices[offset:offset + 8], offset)
    ]
    pages = []
    if page:
        pages.append(("قبلی", f"bulk_page:{page - 1}"))
    if offset + 8 < len(choices):
        pages.append(("بعدی", f"bulk_page:{page + 1}"))
    if pages:
        rows.append(pages)
    if selected:
        rows.append([("ادامه و ورود آیدی", "bulk_next")])
    rows.append([("لغو", "menu")])
    state["page"] = page
    return f"حساب‌های 2FA را انتخاب کن. تعداد انتخاب‌شده: {len(selected)}", nonce_keyboard(state, rows, "tfa")


async def totp_button(update, context):
    query = update.callback_query
    await query.answer()
    if update.effective_chat.type != "private":
        return
    message = query.message
    user_id = update.effective_user.id
    action = query.data
    if action.startswith("tfa:"):
        _, nonce, action = action.split(":", 2)
        state = context.user_data.get("totp", {})
        if nonce != state.get("nonce"):
            await message.reply_text("این دکمه قدیمی است. منوی کدهای 2FA را دوباره باز کن.")
            return
    else:
        clear(context)
        state = context.user_data["totp"] = {}
        action = action.removeprefix("twofa:")
    if action in {"twofa", "menu"}:
        clear(context)
        await totp_menu(message, user_id)
        return
    if action == "shared":
        await totp_picker(message, state, "shared", shared_totp_choices(user_id), "حساب‌های به‌اشتراک‌گذاشته‌شده با تو")
        return
    if action == "mine" and user_has_access(user_id):
        rows = ADMIN_DB.execute("SELECT id, name FROM totp_accounts WHERE owner_id = ? ORDER BY name", (user_id,)).fetchall()
        await totp_picker(message, state, "mine", rows, "حساب‌های 2FA خودت")
        return
    if action == "bulk" and user_has_access(user_id):
        choices = ADMIN_DB.execute(
            "SELECT id, name FROM totp_accounts WHERE owner_id = ? ORDER BY name, id", (user_id,),
        ).fetchall()
        if not choices:
            await message.reply_text("اول یک حساب 2FA اضافه کن.")
            await totp_menu(message, user_id)
            return
        state.update(step="bulk_select", choices=choices, selected=[])
        text, keyboard = totp_bulk_page(state, 0)
        await message.reply_text(text, reply_markup=keyboard)
        return
    if state.get("step") == "bulk_select" and user_has_access(user_id):
        if action.startswith(("toggle:", "bulk_page:")):
            verb, raw = action.split(":")
            index = int(raw)
            page = state["page"]
            if verb == "toggle" and page * 8 <= index < min((page + 1) * 8, len(state["choices"])):
                selected = state["selected"]
                account_id = state["choices"][index][0]
                if account_id in selected:
                    selected.remove(account_id)
                else:
                    selected.append(account_id)
            elif verb == "bulk_page" and index * 8 < len(state["choices"]):
                page = index
            else:
                return
            text, keyboard = totp_bulk_page(state, page)
            await query.edit_message_text(text, reply_markup=keyboard)
        elif action == "bulk_next" and state["selected"]:
            state.update(step="bulk_recipient", nonce=None)
            await message.reply_text(f"آیدی عددی تلگرام گیرنده برای {len(state['selected'])} حساب را بفرست.")
        return
    if action == "add" and user_has_access(user_id):
        state["step"] = "name"
        await message.reply_text("یک نام برای این حساب بفرست، مثلاً پنل تیم.")
        return

    step = state.get("step")
    account_id = state.get("account_id")
    owners_only = user_has_access(user_id)
    try:
        if action.startswith(("pick:", "page:")) and step in {"mine", "shared", "recipients"}:
            verb, raw = action.split(":")
            index = int(raw)
            if step == "recipients":
                row = totp_accounts.owned(ADMIN_DB, user_id, account_id) if owners_only else None
                if row is None:
                    return
                if verb == "pick" and index < len(state["choices"]):
                    recipient = state["choices"][index][0]
                    with ADMIN_DB:
                        ADMIN_DB.execute("DELETE FROM totp_shares WHERE account_id = ? AND recipient = ?", (account_id, recipient))
                    await message.reply_text(f"دسترسی {recipient} لغو شد.")
                await totp_sharing_menu(message, state, account_id, row[2], index if verb == "page" else index // 8)
                return
            if verb == "page":
                if index * 8 < len(state["choices"]):
                    await show_cloud_picker(message, state, index, state["prompt"], "tfa", "🔐 کدهای 2FA", "twofa")
                return
            if index >= len(state["choices"]):
                return
            account_id = state["choices"][index][0]
            state["own"] = step == "mine"
            action = "refresh"
        if action == "refresh":
            if state.get("own"):
                row = totp_accounts.owned(ADMIN_DB, user_id, account_id) if owners_only else None
            else:
                share = totp_accounts.shared(ADMIN_DB, user_id, account_id) if account_id is not None else None
                row = totp_accounts.owned(ADMIN_DB, share[1], account_id) if share and user_has_access(share[1]) else None
            if row is None:
                await message.reply_text("دسترسی به این حساب در دسترس نیست.")
                return
            await totp_show_code(message, state, row, state.get("own"))
            return
        row = totp_accounts.owned(ADMIN_DB, user_id, account_id) if owners_only else None
        if row is None:
            return
        if action == "rename" and step == "code" and state.get("own"):
            state["step"] = "rename"
            await message.reply_text(
                f"نام جدید حساب «{row[2]}» را بفرست.",
                reply_markup=nonce_keyboard(state, [[("انصراف", "refresh")]], "tfa"),
            )
        elif action == "sharing" and step == "code":
            await totp_sharing_menu(message, state, account_id, row[2])
        elif action == "grant" and step == "recipients":
            state.update(step="recipient", nonce=None)
            await message.reply_text("آیدی عددی تلگرام گیرنده را بفرست. می‌تواند آیدی‌اش را با /start در ربات ببیند.")
        elif action == "delete" and step == "code":
            state["step"] = "confirm_delete"
            await message.reply_text(
                f"حساب «{row[2]}» و دسترسی گیرندگان از ربات حذف شود؟",
                reply_markup=nonce_keyboard(state, [[("تأیید حذف", "confirm"), ("انصراف", "refresh")]], "tfa"),
            )
        elif action == "confirm" and step == "confirm_delete":
            with ADMIN_DB:
                ADMIN_DB.execute("DELETE FROM totp_accounts WHERE id = ? AND owner_id = ?", (account_id, user_id))
            clear(context)
            await message.reply_text("حساب 2FA از ربات حذف شد.")
            await totp_menu(message, user_id)
    except InvalidToken:
        await message.reply_text("خواندن کلید رمزگذاری‌شده ناموفق بود.")


async def totp_text(update, context):
    state = context.user_data["totp"]
    message = update.message
    user_id = update.effective_user.id
    value = message.text.strip()
    step = state["step"]
    if step in {"name", "rename"}:
        if not 1 <= len(value) <= 64 or not value.isprintable():
            await message.reply_text("نام حساب را در یک خط و حداکثر ۶۴ کاراکتر بفرست.")
            return
        if step == "rename":
            account_id = state["account_id"]
            try:
                with ADMIN_DB:
                    changed = ADMIN_DB.execute(
                        "UPDATE totp_accounts SET name = ? WHERE id = ? AND owner_id = ?",
                        (value, account_id, user_id),
                    ).rowcount
            except sqlite3.IntegrityError:
                await message.reply_text("این نام قبلاً ثبت شده. نام دیگری بفرست.")
                return
            clear(context)
            await message.reply_text(f"نام حساب به «{value}» تغییر کرد." if changed else "حساب پیدا نشد.")
            await totp_menu(message, user_id)
            return
        state.update(step="secret", name=value)
        await message.reply_text("کلید راه‌اندازی Base32 را بفرست. چت ربات تلگرام رمزنگاری سرتاسری ندارد.")
    elif step == "secret":
        await delete_secret_message(message)
        try:
            secret = totp_accounts.decode_setup_key(value)
            with ADMIN_DB:
                ADMIN_DB.execute("INSERT INTO totp_accounts(owner_id, name, secret) VALUES (?, ?, ?)",
                                 (user_id, state["name"], SERVER_CIPHER.encrypt(secret)))
        except ValueError:
            await message.reply_text("کلید Base32 معتبر نیست. کلید راه‌اندازی را دوباره بفرست.")
            return
        except sqlite3.IntegrityError:
            state["step"] = "name"
            await message.reply_text("این نام قبلاً ثبت شده. نام دیگری بفرست.")
            return
        clear(context)
        await message.reply_text("حساب 2FA ذخیره شد.")
        await totp_menu(message, user_id)
    elif step in {"recipient", "bulk_recipient"}:
        if not re.fullmatch(r"[0-9]{1,16}", value) or not 0 < int(value) < 2**52 or int(value) == user_id:
            await message.reply_text("آیدی عددی معتبر گیرنده را بفرست.")
            return
        recipient = int(value)
        if step == "bulk_recipient":
            selected = state["selected"]
            owned_ids = {row[0] for row in ADMIN_DB.execute(
                "SELECT id FROM totp_accounts WHERE owner_id = ?", (user_id,),
            )}
            if not selected or not owned_ids.issuperset(selected):
                clear(context)
                await message.reply_text("فهرست حساب‌ها تغییر کرده است. دوباره حساب‌ها را انتخاب کن.")
                await totp_menu(message, user_id)
                return
            count = len(selected)
            totp_accounts.grant(ADMIN_DB, user_id, selected, recipient)
            clear(context)
            await message.reply_text(
                f"اشتراک {count} حساب برای آیدی {recipient} ثبت شد. گیرنده از «استفادهٔ چندنفره» حساب‌ها را می‌بیند."
            )
            await totp_menu(message, user_id)
            return
        account_id = state["account_id"]
        row = totp_accounts.owned(ADMIN_DB, user_id, account_id)
        if row is None:
            clear(context)
            return
        totp_accounts.grant(ADMIN_DB, user_id, [account_id], recipient)
        await message.reply_text("اشتراک ثبت شد. گیرنده با /start و «استفادهٔ چندنفره» حساب را می‌بیند.")
        await totp_sharing_menu(message, state, account_id, row[2])


def update_progress_text(percent, stage):
    filled = percent // 10
    return f"🔄 آپدیت ربات · {percent}٪\n{'█' * filled}{'░' * (10 - filled)}\n{stage}"


async def finish_bot_update(context):
    chat_id, message_id, expected = context.job.data
    text = update_progress_text(100, "✅ نسخهٔ جدید ربات اجرا شد.")
    if context.bot_data["update_startup_revision"] != expected:
        text = "⚠️ راه‌اندازی نسخهٔ مورد انتظار تأیید نشد."
    try:
        try:
            await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)
        except BadRequest as error:
            if "message is not modified" not in str(error).lower():
                await context.bot.send_message(chat_id=chat_id, text=text)
    except Forbidden:
        pass
    except TelegramError:
        return
    with ADMIN_DB:
        ADMIN_DB.execute(
            "DELETE FROM bot_update_progress WHERE id = 1 AND chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )
    context.job.schedule_removal()


async def update_bot(message, context):
    clear(context)
    if os.getenv("ENABLE_UPDATE") != "1":
        await message.reply_text("آپدیت در تنظیمات سرویس فعال نشده است.")
        return
    progress_message = await message.reply_text(update_progress_text(0, "در حال بررسی وضعیت ربات"))
    percent = 0

    async def progress(value, stage):
        nonlocal percent
        percent = value
        try:
            await progress_message.edit_text(update_progress_text(percent, stage))
        except TelegramError:
            pass

    try:
        revision = await update_checkout(progress)
    except (ValueError, SyntaxError, OSError, subprocess.SubprocessError):
        await progress(percent, "❌ آپدیت ناموفق بود. وضعیت Git، دسترسی origin و شاخه را بررسی کن.")
        return
    if not revision:
        await progress(100, "✅ ربات از قبل به‌روز است.")
        return
    with ADMIN_DB:
        ADMIN_DB.execute(
            "INSERT OR REPLACE INTO bot_update_progress VALUES (1, ?, ?, ?)",
            (progress_message.chat_id, progress_message.message_id, revision),
        )
    try:
        await progress(90, "نسخهٔ جدید اعمال شد. منتظر راه‌اندازی دوبارهٔ ربات…")
    finally:
        context.application.stop_running()


async def update_command(update, context):
    if private_operator(update):
        await update_bot(update.message, context)


async def select(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update) or query.data not in LABELS:
        return
    if query.data == "update":
        if private_operator(update):
            await update_bot(query.message, context)
        return
    clear(context)
    context.user_data["action"] = query.data
    if query.data == "ssl":
        await query.message.reply_text("ایمیل Certbot را بفرست. برای لغو /cancel را بزن.")
        return
    await show_servers(update, context)


async def ask_address(message):
    await message.reply_text(
        "آی‌پی یا آدرس سرور را بفرست. "
        "برای پورت سفارشی از host:port یا [IPv6]:port استفاده کن.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("بازگشت", callback_data="cancel")]]),
    )


def server_list_token(state):
    state["servers_token"] = secrets.token_hex(6)
    return state["servers_token"]


async def show_server_folders(update, context, page=0, *, moving=None):
    message = update.callback_query.message if update.callback_query else update.message
    state = context.user_data
    user_id = update.effective_user.id
    folders = ADMIN_DB.execute("""
        SELECT id, name FROM server_folders WHERE user_id = ? ORDER BY id LIMIT 9 OFFSET ?
    """, (user_id, page * 8)).fetchall()
    token = server_list_token(state)
    if moving is None:
        state.pop("moving_server", None)
        state.pop("folder_id", None)
        state.pop("server_search_ip", None)
        rows = [
            [InlineKeyboardButton("📁 ساخت پوشه", callback_data=f"s:{token}:folder_new:0")],
            [InlineKeyboardButton("🔎 جست‌وجوی سرور با IP", callback_data=f"s:{token}:search:0")],
        ]
        verb = "folder"
        page_verb = "folders_page"
    else:
        state["moving_server"] = moving
        rows = []
        verb = "move_to"
        page_verb = "move_page"
    rows.append([InlineKeyboardButton("📄 بدون پوشه", callback_data=f"s:{token}:{verb}:0")])
    rows.extend(
        [InlineKeyboardButton(f"📂 {name}", callback_data=f"s:{token}:{verb}:{folder_id}")]
        for folder_id, name in folders[:8]
    )
    navigation = []
    if page:
        navigation.append(InlineKeyboardButton("قبلی", callback_data=f"s:{token}:{page_verb}:{page - 1}"))
    if len(folders) > 8:
        navigation.append(InlineKeyboardButton("بعدی", callback_data=f"s:{token}:{page_verb}:{page + 1}"))
    if navigation:
        rows.append(navigation)
    back = "cancel" if moving is None else f"s:{token}:pick:{moving}"
    rows.append([InlineKeyboardButton("بازگشت", callback_data=back)])
    await message.reply_text(
        "سرورهای من" if moving is None else "پوشهٔ مقصد را انتخاب کن.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def create_server_folder(update, context):
    message = update.message
    name = message.text.strip()
    if not name or len(name) > 48 or not name.isprintable():
        await message.reply_text("نام پوشه را در یک خط و با حداکثر ۴۸ کاراکتر بفرست.")
        return
    try:
        with ADMIN_DB:
            ADMIN_DB.execute(
                "INSERT INTO server_folders (user_id, name) VALUES (?, ?)", (update.effective_user.id, name),
            )
    except sqlite3.IntegrityError:
        await message.reply_text("پوشه‌ای با این نام داری. نام دیگری بفرست.")
        return
    context.user_data.pop("folder_pending", None)
    await message.reply_text(f"پوشهٔ «{name}» ساخته شد.")
    await show_server_folders(update, context)


def move_server_to_folder(db, user_id, server_id, folder_id):
    with db:
        server = db.execute("SELECT 1 FROM servers WHERE user_id = ? AND id = ?", (user_id, server_id)).fetchone()
        if server is None:
            return False
        if not folder_id:
            db.execute("DELETE FROM server_folder_members WHERE server_id = ?", (server_id,))
            return True
        folder = db.execute("SELECT 1 FROM server_folders WHERE user_id = ? AND id = ?", (user_id, folder_id)).fetchone()
        if folder is None:
            return False
        db.execute("""
            INSERT INTO server_folder_members (server_id, folder_id) VALUES (?, ?)
            ON CONFLICT (server_id) DO UPDATE SET folder_id = excluded.folder_id
        """, (server_id, folder_id))
    return True


async def show_servers(update, context, page=0):
    message = update.effective_message
    user_id = update.effective_user.id
    state = context.user_data
    folder_id = state.get("folder_id")
    search_ip = state.get("server_search_ip")
    if search_ip is not None:
        candidates = ADMIN_DB.execute("""
            SELECT s.id, s.host, s.port, s.username, n.name FROM servers s
            LEFT JOIN cloud_saved_names n ON n.server_id = s.id
            WHERE s.user_id = ? ORDER BY s.id DESC
        """, (user_id,))
        matches = [row for row in candidates if inventory_ip_matches(search_ip, [row[1]])]
        rows = matches[page * 8:page * 8 + 9]
    elif folder_id is None:
        rows = ADMIN_DB.execute(
            """
            SELECT s.id, s.host, s.port, s.username, n.name FROM servers s
            LEFT JOIN cloud_saved_names n ON n.server_id = s.id
            WHERE s.user_id = ? ORDER BY s.id DESC LIMIT 9 OFFSET ?
            """,
            (user_id, page * 8),
        ).fetchall()
    else:
        rows = ADMIN_DB.execute("""
            SELECT s.id, s.host, s.port, s.username, n.name FROM servers s
            LEFT JOIN cloud_saved_names n ON n.server_id = s.id
            LEFT JOIN server_folder_members m ON m.server_id = s.id
            WHERE s.user_id = ? AND COALESCE(m.folder_id, 0) = ?
            ORDER BY s.id DESC LIMIT 9 OFFSET ?
        """, (user_id, folder_id, page * 8)).fetchall()
    if not rows and page:
        return await show_servers(update, context, page - 1)
    installing_panel = state.get("action") == "panel_install"
    if not rows and state.get("action") and not installing_panel:
        await ask_address(message)
        return
    token = server_list_token(state)
    keyboard = [
        [InlineKeyboardButton((f"{name} · {host}" if name else server_label(host, port, username))[:64], callback_data=f"s:{token}:pick:{row_id}")]
        for row_id, host, port, username, name in rows[:8]
    ]
    navigation = []
    if page:
        navigation.append(InlineKeyboardButton("قبلی", callback_data=f"s:{token}:page:{page - 1}"))
    if len(rows) > 8:
        navigation.append(InlineKeyboardButton("بعدی", callback_data=f"s:{token}:page:{page + 1}"))
    if navigation:
        keyboard.append(navigation)
    if state.get("action"):
        keyboard.append([InlineKeyboardButton("➕ سرور جدید", callback_data=f"s:{token}:new:0")])
    back = "cancel" if folder_id is None and search_ip is None else f"s:{token}:folders_page:0"
    keyboard.append([InlineKeyboardButton("بازگشت", callback_data=back)])
    title = "یک سرور انتخاب کن." if rows else "در این پوشه سروری نیست."
    if installing_panel:
        title = ("برای نصب پنل پاسارگارد، سرور ذخیره‌شده را انتخاب کن یا «سرور جدید» را بزن."
                 if rows else "برای نصب پنل پاسارگارد روی یک VPS، «سرور جدید» را بزن.")
    if search_ip is not None:
        title = f"نتیجهٔ جست‌وجوی {search_ip}\n" + (
            "یک سرور انتخاب کن." if rows else "سروری با این IP پیدا نشد."
        )
        keyboard.insert(0, [InlineKeyboardButton("🔎 جست‌وجوی IP دیگر", callback_data=f"s:{token}:search:0")])
    elif folder_id is not None:
        folder = ADMIN_DB.execute(
            "SELECT name FROM server_folders WHERE user_id = ? AND id = ?", (user_id, folder_id),
        ).fetchone()
        name = folder[0] if folder else "بدون پوشه"
        title = f"📂 {name}\n{title}"
        if folder_id:
            counts = ADMIN_DB.execute("""
                SELECT status, COUNT(*) FROM cloud_saved_pending
                WHERE user_id = ? AND folder_id = ? GROUP BY status
            """, (user_id, folder_id)).fetchall()
            for status, count in counts:
                title += f"\n{count} سرور منتظر IP" if status == "pending" else f"\nدریافت IP برای {count} سرور ناموفق بود."
    await message.reply_text(
        title,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def my_servers(update, context):
    await update.callback_query.answer()
    if private_admin(update):
        clear(context)
        await show_server_folders(update, context)


async def show_saved_password_retry(message, state):
    token = server_list_token(state)
    server_id = state["saved_server_id"]
    await message.reply_text(
        "اطلاعات ورود جدید را انتخاب کن تا دوباره اتصال را تست کنم.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔑 تغییر رمز یا کلید SSH", callback_data=f"s:{token}:new_password:{server_id}")],
            [InlineKeyboardButton("لغو", callback_data="cancel")],
        ]),
    )


def warp_dependencies():
    return SimpleNamespace(private_operator=private_operator, ADMIN_DB=ADMIN_DB, server_label=server_label,
                           ssh_auth=ssh_auth, SERVER_CIPHER=SERVER_CIPHER, connect=connect,
                           run=run, show_servers=show_servers)


async def warp_button(update, context):
    return await hermes_warp.callback(update, context, warp_dependencies())


async def server_button(update, context):
    query = update.callback_query
    state = context.user_data
    _, token, verb, value = query.data.split(":")
    if not private_admin(update) or token != state.get("servers_token"):
        await query.answer("این منو بسته شده است.")
        return
    await query.answer()
    user_id = update.effective_user.id
    number = int(value)
    if verb == "folders_page":
        await show_server_folders(update, context, number)
        return
    if verb == "search":
        state.pop("servers_token", None)
        state["server_search_pending"] = True
        await query.message.reply_text(
            "IP سرور را بفرست.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("بازگشت", callback_data="my_servers")]]),
        )
        return
    if verb == "folder_new":
        state.pop("servers_token", None)
        state["folder_pending"] = True
        await query.message.reply_text("نام پوشه را بفرست. برای لغو /cancel را بزن.")
        return
    if verb == "folder":
        if number and not ADMIN_DB.execute(
            "SELECT 1 FROM server_folders WHERE user_id = ? AND id = ?", (user_id, number),
        ).fetchone():
            await show_server_folders(update, context)
            return
        state["folder_id"] = number
        await show_servers(update, context)
        return
    if verb == "move_page":
        await show_server_folders(update, context, number, moving=state["moving_server"])
        return
    if verb == "move_to":
        server_id = state.pop("moving_server")
        if move_server_to_folder(ADMIN_DB, user_id, server_id, number):
            state["folder_id"] = number
            state.pop("server_search_ip", None)
            await query.message.reply_text("پوشهٔ سرور به‌روزرسانی شد.")
        else:
            await query.message.reply_text("سرور یا پوشه پیدا نشد.")
        await show_servers(update, context)
        return
    if verb == "page":
        await show_servers(update, context, number)
        return
    if verb == "new":
        state.pop("servers_token")
        if state.get("action") == "panel_install":
            clear(context)
            state.update(action="panel_install", new_panel_server=True)
        await ask_address(query.message)
        return
    server_id = number
    row = ADMIN_DB.execute(
        "SELECT host, port, username, secret FROM servers WHERE user_id = ? AND id = ?", (user_id, server_id),
    ).fetchone()
    if row is None:
        await show_servers(update, context)
        return
    host, port, username, secret = row
    action = state.get("action")
    if verb == "warp" and not action and private_operator(update):
        return await hermes_warp.begin(query.message, state, server_id, row, warp_dependencies())
    if verb == "delete" and not action:
        with ADMIN_DB:
            ADMIN_DB.execute("DELETE FROM servers WHERE user_id = ? AND id = ?", (user_id, server_id))
        await query.message.reply_text("سرور از فهرست ذخیره‌شده حذف شد.")
        await show_servers(update, context)
        return
    if verb == "move" and not action:
        await show_server_folders(update, context, moving=server_id)
        return
    if verb == "pick" and not action:
        state.pop("moving_server", None)
        token = server_list_token(state)
        folder = ADMIN_DB.execute("""
            SELECT f.name FROM server_folder_members m JOIN server_folders f ON f.id = m.folder_id
            WHERE m.server_id = ? AND f.user_id = ?
        """, (server_id, user_id)).fetchone()
        await query.message.reply_text(
            f"{server_label(host, port, username)}\nپوشه: {folder[0] if folder else 'بدون پوشه'}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("اتصال SSH", callback_data=f"s:{token}:connect:{server_id}")],
                *([[InlineKeyboardButton("⚡ مدیریت وارپ نود", callback_data=f"s:{token}:warp:{server_id}")]]
                  if private_operator(update) else []),
                [InlineKeyboardButton("📂 افزودن به پوشه", callback_data=f"s:{token}:move:{server_id}")],
                [InlineKeyboardButton("حذف سرور", callback_data=f"s:{token}:delete:{server_id}")],
                [InlineKeyboardButton("بازگشت به فهرست", callback_data=f"s:{token}:page:0")],
            ]),
        )
        return
    if verb == "new_password" and state.get("saved_server_id") == server_id:
        state.pop("servers_token")
        await ask_password(query.message, state, private_owner(update))
        return
    if verb == "pick" and action == "panel_install":
        state.pop("servers_token")
        state.update(address=(host, port), username=username, saved_server_id=server_id, panel_install_step="domain")
        await query.message.reply_text("ساب‌دامنهٔ پنل را بفرست. مثلاً panel.example.com.")
        return
    if verb == "connect" or (verb == "pick" and action):
        state.pop("servers_token")
        state.update(action=action or "ssh", address=(host, port), username=username, saved_server_id=server_id)
        await login_saved_server(update, context, secret)


async def show_sudoku_servers(message, context, user_id, page=0, *, expires):
    rows = ADMIN_DB.execute(
        """
        SELECT s.id, s.host, s.port, s.username, n.name FROM servers s
        LEFT JOIN cloud_saved_names n ON n.server_id = s.id
        WHERE s.user_id = ? ORDER BY s.id DESC LIMIT 9 OFFSET ?
        """,
        (user_id, page * 8),
    ).fetchall()
    token = secrets.token_hex(8)
    context.user_data["sudoku_picker"] = {
        "token": token, "expires": expires, "targets": {row[0]: tuple(row[1:4]) for row in rows[:8]},
    }
    keyboard = [
        [colored_button(
            (f"{name} · {host}" if name else server_label(host, port, username))[:64],
            f"sd:{token}:pick:{server_id}",
        )]
        for server_id, host, port, username, name in rows[:8]
    ]
    paging = []
    if page:
        paging.append(InlineKeyboardButton("قبلی", callback_data=f"sd:{token}:page:{page - 1}"))
    if len(rows) > 8:
        paging.append(InlineKeyboardButton("بعدی", callback_data=f"sd:{token}:page:{page + 1}"))
    if paging:
        keyboard.append(paging)
    keyboard.append([InlineKeyboardButton("➕ افزودن سرور جدید", callback_data="sudoku_add_server")])
    keyboard.append([InlineKeyboardButton("بازگشت", callback_data="cancel")])
    await message.reply_text(
        "روی سرور آزمایشی بزن تا نصب شروع شود. پورت 8443/TCP، بدون WARP."
        if rows else "سروری در این صفحه نیست. برای ثبت VPS از دکمهٔ افزودن سرور جدید استفاده کن.",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def sudoku_button(update, context):
    query = update.callback_query
    if not private_operator(update):
        await query.answer("فقط صاحب ربات به نصب Sudoku دسترسی دارد.")
        return
    if query.data == "sudoku_add_server":
        clear(context)
        context.user_data["action"] = "add_sudoku_server"
        await query.answer()
        await ask_address(query.message)
        return
    if query.data == "sudoku_install":
        clear(context)
        await query.answer()
        await show_sudoku_servers(query.message, context, update.effective_user.id, expires=time.monotonic() + sudoku_install.PICKER_TTL)
        return

    _, token, action, value = query.data.split(":")
    state = context.user_data
    pending = state.get("sudoku_picker")
    if not pending or pending["token"] != token or time.monotonic() >= pending["expires"]:
        await query.answer("فهرست منقضی شده. دوباره «نصب Sudoku» را بزن.")
        return
    number = int(value)
    if action == "page":
        state.pop("sudoku_picker", None)
        await query.answer()
        await show_sudoku_servers(query.message, context, update.effective_user.id, number, expires=pending["expires"])
        return
    user_id = update.effective_user.id
    row = ADMIN_DB.execute(
        "SELECT host, port, username, secret FROM servers WHERE user_id = ? AND id = ?",
        (user_id, number),
    ).fetchone()
    if row is None or tuple(row[:3]) != pending["targets"].get(number):
        await query.answer("سرور در فهرست نیست یا تغییر کرده. دوباره انتخابش کن.")
        return
    # Consume the picker before awaiting so a duplicate click cannot repeat installation.
    state.pop("sudoku_picker", None)
    await query.answer()
    await query.message.reply_text(f"نصب Sudoku روی {server_label(*row[:3])} شروع شد.")
    context.application.create_task(run_sudoku_install(query.message, row, sudoku_install.DEFAULT_PORT, state=state), update=update)


async def offer_host_key_update(message, state, host, port, error, *, sudoku=False):
    nonce = secrets.token_hex(8)
    state["ssh_host_change"] = {
        "nonce": nonce, "expires": time.monotonic() + 300, "host": host, "port": port,
        "expected": error.expected_key, "replacement": error.key, "sudoku": sudoku,
    }
    await message.reply_text(
        f"کلید هویت SSH برای {known_host_name(host, port)} تغییر کرده.\n"
        f"کلید ارائه‌شده ({error.key.get_name()})\n{error.key.fingerprint}",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🔑 تأیید کلید جدید", callback_data=f"ssh_host:{nonce}"),
        ]]),
    )


async def ssh_host_key_button(update, context):
    query = update.callback_query
    if not private_operator(update):
        await query.answer()
        return
    pending = context.user_data.get("ssh_host_change")
    if (not pending or pending["nonce"] != query.data.split(":")[1]
            or time.monotonic() >= pending["expires"]):
        await query.answer("این درخواست منقضی شده. دوباره اتصال را امتحان کن.")
        return
    await query.answer()
    pending["waiting"] = True
    await query.message.reply_text(
        "اثر انگشت SHA256 را از کنسول دیتاسنتر بگیر و همین‌جا بفرست. "
        "نوع کلید در پیام قبلی نوشته شده. برای دیدن اثر انگشت همهٔ کلیدهای میزبان، در کنسول بزن:\n"
        'for key in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf "$key"; done',
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("لغو", callback_data="cancel")]]),
    )


async def ssh_host_key_text(update, context):
    pending = context.user_data["ssh_host_change"]
    message = update.message
    if time.monotonic() >= pending["expires"]:
        context.user_data.pop("ssh_host_change", None)
        await message.reply_text("درخواست منقضی شده. دوباره اتصال را امتحان کن.")
        return
    fingerprints = re.findall(r"(?<!\S)SHA256:[A-Za-z0-9+/]{43}(?!\S)", message.text.strip())
    if len(fingerprints) != 1 or not secrets.compare_digest(fingerprints[0], pending["replacement"].fingerprint):
        await message.reply_text("اثر انگشت مطابقت ندارد. اثر انگشت همان نوع کلید را دوباره از کنسول بفرست.")
        return
    context.user_data.pop("ssh_host_change", None)
    try:
        await asyncio.to_thread(update_known_host, pending["host"], pending["port"],
                                pending["expected"], pending["replacement"])
    except (OSError, ValueError, paramiko.SSHException):
        await message.reply_text("کلید ذخیره نشد. ممکن است کلید در known_hosts سیستم باشد یا از زمان بررسی تغییر کرده باشد.")
        return
    clear(context)
    label, callback = ("نصب Sudoku", "sudoku_install") if pending["sudoku"] else ("اتصال SSH", "ssh")
    await message.reply_text("✅ کلید هویت جدید ثبت شد. می‌تونی دوباره اتصال رو شروع کنی.",
                             reply_markup=InlineKeyboardMarkup([
                                 [InlineKeyboardButton(label, callback_data=callback)],
                                 [InlineKeyboardButton("سرورهای من", callback_data="my_servers")],
                             ]))


async def run_sudoku_install(message, row, install_port, *, state=None):
    client = None
    host, ssh_port, username, secret = row
    try:
        try:
            if secret is None and not os.getenv("SSH_KEY_PATH"):
                await message.reply_text("برای این سرور روش ورود ذخیره نشده است. ابتدا یک بار از منوی SSH متصل شو.")
                return
            password, pkey = ssh_auth.decode(SERVER_CIPHER.decrypt(secret) if secret is not None else None)
        except (InvalidToken, ValueError, TypeError, UnsupportedAlgorithm, paramiko.SSHException):
            await message.reply_text("اطلاعات ورود ذخیره‌شده خوانده نشد. از منوی سرور به‌روزش کن.")
            return
        client = await asyncio.to_thread(
            connect, host, ssh_port, username, password, pkey, require_known_host=True,
        )
        link = await asyncio.to_thread(sudoku_install.install, run, client, username, install_port)
    except sudoku_install.InstallError as exc:
        await message.reply_text(str(exc))
        return
    except paramiko.BadHostKeyException as error:
        if state is not None:
            await offer_host_key_update(message, state, host, ssh_port, error, sudoku=True)
        else:
            await message.reply_text("کلید میزبان SSH عوض شده است. هویت سرور را از کنسول بررسی کن.")
        return
    except paramiko.AuthenticationException:
        await message.reply_text("SSH در دسترس است، ولی ورود پذیرفته نشد. اطلاعات ذخیره‌شده را به‌روز کن.")
        return
    except (OSError, paramiko.SSHException, ValueError):
        await message.reply_text(
            "اتصال برقرار نشد یا عملیات کامل تأیید نشد. قبل از تلاش دوباره، "
            "پورت SSH، کلید شناخته‌شدهٔ میزبان و وضعیت Sudoku را روی VPS بررسی کن."
        )
        return
    finally:
        if client is not None:
            client.close()
    await message.reply_text(
        f"✅ سرویس Sudoku فعاله و روی {install_port}/TCP گوش می‌ده. "
        "دسترسی از اپراتور یا فایروال دیتاسنتر جداگانه تست بشه.\n"
        f"<pre>{escape(link)}</pre>",
        parse_mode="HTML",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


def host_cpu_ticks():
    with open("/proc/stat", encoding="ascii") as proc_stat:
        fields = proc_stat.readline().split()
    if len(fields) < 9 or fields[0] != "cpu":
        raise ValueError("Missing aggregate CPU counters")
    ticks = [int(value) for value in fields[1:9]]
    return sum(ticks), ticks[3] + ticks[4]


def host_route_ip(family, destination):
    # UDP connect selects the source address without transmitting a packet.
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.connect((destination, 443))
            address = ip_address(sock.getsockname()[0])
            if address.is_global and not address.is_multicast:
                return str(address)
    except (OSError, ValueError):
        pass
    return None


async def host_address_lines():
    ipv4 = host_route_ip(socket.AF_INET, "1.1.1.1")
    ipv6 = host_route_ip(socket.AF_INET6, "2606:4700:4700::1111")
    lines = []
    if ipv4:
        lines.append(f"🌐 IPv4 · {ipv4}")
    else:
        # A NAT gateway's public address may differ from the inbound SSH address.
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
                response = await asyncio.wait_for(client.get("https://api.ipify.org"), 2)
                response.raise_for_status()
                address = ip_address(response.text.strip())
                if address.version == 4 and address.is_global and not address.is_multicast:
                    lines.append(f"🌐 IPv4 خروجی · {address}")
        except (httpx.HTTPError, OSError, ValueError, asyncio.TimeoutError):
            pass
    if ipv6:
        lines.append(f"🌐 IPv6 · {ipv6}")
    return lines or ["🌐 IP عمومی · در دسترس نیست"]


def host_resource_report():
    total_before, idle_before = host_cpu_ticks()
    time.sleep(1)
    total_after, idle_after = host_cpu_ticks()
    elapsed = total_after - total_before
    cpu = 100 * (1 - (idle_after - idle_before) / elapsed) if elapsed > 0 else None
    memory = {}
    for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
        key, value = line.split(":", 1)
        if key in {"MemTotal", "MemAvailable"}:
            memory[key] = int(value.split()[0]) * 1024
    ram_total = memory["MemTotal"]
    ram_used = ram_total - memory["MemAvailable"]

    def usage(label, used, total):
        gib = 1024 ** 3
        return f"{label} · {used / gib:.2f} از {total / gib:.2f} GiB ({used / total:.1%})"

    root_disk = disk_usage("/")
    lines = [
        "📊 منابع میزبان ربات",
        f"CPU · {max(0, min(100, cpu)):.1f}٪" if cpu is not None else "CPU · در دسترس نیست",
        usage("رم", ram_used, ram_total),
        usage("دیسک /", root_disk.used, root_disk.total),
    ]
    if ROOT.stat().st_dev != Path("/").stat().st_dev:
        bot_disk = disk_usage(ROOT)
        lines.append(usage("دیسک محل نصب ربات", bot_disk.used, bot_disk.total))
    return "\n".join(lines)


async def host_resources_button(update, context):
    if update.callback_query:
        await update.callback_query.answer()
    if not private_operator(update):
        return
    clear(context)
    try:
        report, addresses = await asyncio.gather(
            asyncio.to_thread(host_resource_report), host_address_lines(),
        )
        lines = report.splitlines()
        lines[1:1] = addresses
        report = "\n".join(lines)
    except (OSError, KeyError, ValueError, ZeroDivisionError):
        report = "خواندن منابع میزبان ربات ناموفق بود."
    await update.effective_message.reply_text(
        report, reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🔄 تازه‌سازی", callback_data="host_resources"),
        ]]),
    )


BUTTON_THEMES = {"original": "پیش‌فرض هرمس", "primary": "🔵 آبی", "success": "🟢 سبز",
                 "danger": "🔴 قرمز", "plain": "بدون رنگ"}
BACKUP_TIME = datetime_time(0, 0, tzinfo=ZoneInfo("Asia/Tehran"))


def bot_preferences():
    row = ADMIN_DB.execute("SELECT theme, nightly FROM bot_preferences WHERE id=1").fetchone()
    if not row:
        return "original", True
    return (row[0] if row[0] in BUTTON_THEMES else "original"), bool(row[1])


def save_preferences(*, theme=None, nightly=None):
    current, enabled = bot_preferences()
    with ADMIN_DB:
        ADMIN_DB.execute("INSERT OR REPLACE INTO bot_preferences VALUES(1,?,?)",
                         (theme or current, int(enabled if nightly is None else nightly)))


async def nightly_backup(context):
    owner = MAIN_OWNER_ID
    if owner <= 0 or not bot_preferences()[1]:
        return
    password = secrets.token_urlsafe(24)
    day = datetime.now(BACKUP_TIME.tzinfo).date().isoformat()
    try:
        rows = database_backup.snapshot(ADMIN_DB)
        data = await asyncio.to_thread(database_backup.export_file, rows, SERVER_CIPHER, password)
        if not bot_preferences()[1]:
            return
        await context.bot.send_document(
            chat_id=owner, document=data, filename=f"hermes-{day}.tvps",
            caption=f"🌙 پشتیبان شبانهٔ هرمس · {day} تهران\nرمز بازیابی\n<code>{password}</code>\n"
                    "فایل و رمز را جداگانه در جای امن نگه دار.",
            parse_mode="HTML", disable_notification=True, write_timeout=90,
        )
    except Exception as exc:
        logging.warning("Nightly backup failed (%s)", type(exc).__name__)
        try:
            await context.bot.send_message(owner, "⚠️ تحویل پشتیبان شبانه تأیید نشد. اگر فایل نرسیده، از پنل مدیریت پشتیبان دستی بگیر.")
        except TelegramError:
            pass


def stickers_enabled():
    row = ADMIN_DB.execute("SELECT stickers FROM menu_settings WHERE id=1").fetchone()
    return row is None or bool(row[0])


def custom_sticker():
    row = ADMIN_DB.execute("SELECT file_id FROM menu_sticker WHERE id=1").fetchone()
    return row[0] if row and re.fullmatch(r"[A-Za-z0-9_-]{10,1024}", row[0]) else None


async def receive_menu_sticker(update, context):
    if not private_operator(update) or not context.user_data.get("license", {}).get("waiting_sticker"):
        return
    file_id = update.message.sticker.file_id
    with ADMIN_DB:
        ADMIN_DB.execute("INSERT OR REPLACE INTO menu_sticker VALUES (1, ?)", (file_id,))
    clear(context)
    await update.message.reply_text("✅ استیکر منو برای همهٔ کاربران ذخیره شد.")
    await license_panel(update.message)


async def license_panel(message):
    stickers = stickers_enabled()
    await message.reply_text("👑 پنل مدیریت ربات\n🔒 ورود فقط با لایسنس معتبر", reply_markup=InlineKeyboardMarkup([
        [colored_button("🎨 رنگ دکمه‌ها", "lic:colors")],
        [colored_button("🤖 استیکر منو روشن است · خاموش کن", "lic:stickers_off") if stickers else
         colored_button("🤖 استیکر منو خاموش است · روشن کن", "lic:stickers_on")],
        [colored_button("🎨 تغییر استیکر", "lic:sticker_set"),
         colored_button("↩️ استیکر پیش‌فرض", "lic:sticker_reset")],
        [InlineKeyboardButton("🔀 مدیریت پورت تانل", callback_data="pt_admin")],
        [InlineKeyboardButton("👥 فهرست کاربران", callback_data="operator:users"),
         InlineKeyboardButton("✉️ ارسال پیام", callback_data="operator:compose")],
        [InlineKeyboardButton("👥 کاربران دارای لایسنس", callback_data="operator:licensed")],
        [InlineKeyboardButton("🎟 ساخت کد لایسنس", callback_data="lic:create")],
        [InlineKeyboardButton("➕ فعال‌سازی با آیدی", callback_data="lic:add"),
         InlineKeyboardButton("📋 لایسنس‌های فعال", callback_data="lic:list")],
        [InlineKeyboardButton("💾 پشتیبان‌گیری و بازیابی", callback_data="backup"),
         InlineKeyboardButton(LABELS["update"], callback_data="update")],
        [InlineKeyboardButton("بازگشت", callback_data="cancel")],
    ]))


async def operator_users_list(message, state, page=0):
    offset = page * 8
    title = "👥 کاربران ربات"
    active = {}
    if state.get("licensed_only"):
        active = active_license_labels()
        title = f"👥 کاربران دارای لایسنس فعال · {len(active)} نفر\nزمان انقضا به وقت تهران است."
        ids = sorted(active, key=lambda uid: (active[uid], uid))
        if offset >= len(ids):
            page = offset = 0
        rows = []
        for uid in ids[offset:offset + 9]:
            info = ADMIN_DB.execute(
                "SELECT display_name, username FROM bot_users WHERE user_id = ?", (uid,)
            ).fetchone()
            rows.append((uid, *(info or (None, None))))
    else:
        rows = ADMIN_DB.execute("""
            SELECT ids.user_id, u.display_name, u.username FROM (
                SELECT user_id FROM bot_users UNION SELECT user_id FROM admins
                UNION SELECT user_id FROM timed_licenses
            ) ids LEFT JOIN bot_users u ON u.user_id = ids.user_id
            ORDER BY u.seen_at DESC, ids.user_id LIMIT 9 OFFSET ?
        """, (offset,)).fetchall()
    state.update(step="list", page=page, choices=[row[0] for row in rows[:8]])
    keyboard = []
    for index, (user_id, name, username) in enumerate(rows[:8]):
        label = ("@" + username) if username else name or "کاربر"
        validity = f" · {active[user_id]}" if active else ""
        keyboard.append([(f"{label[:35]} · {user_id}{validity}", f"pick:{index}")])
    pages = []
    if page:
        pages.append(("⬅️ قبلی", f"page:{page - 1}"))
    if len(rows) > 8:
        pages.append(("بعدی ➡️", f"page:{page + 1}"))
    if pages:
        keyboard.append(pages)
    keyboard.append([("✉️ ارسال با آیدی عددی", "compose"), ("بازگشت به مدیریت", "back")])
    await message.reply_text(
        title + ("\nبرای دیدن مشخصات، روی آیدی کاربر بزن." if rows else "\nفهرست خالی است."),
        reply_markup=nonce_keyboard(state, keyboard, "op"),
    )


async def operator_user_profile(message, state, user_id):
    row = ADMIN_DB.execute(
        "SELECT display_name, username, seen_at FROM bot_users WHERE user_id = ?", (user_id,),
    ).fetchone()
    text = f"👤 آیدی عددی: {user_id}"
    if row:
        name, username, seen_at = row
        seen = datetime.fromtimestamp(seen_at, ZoneInfo("Asia/Tehran"))
        handle = f"@{username}" if username else "ندارد"
        text += f"\nنام: {name}\nنام کاربری: {handle}\nآخرین تعامل با ربات: {seen:%Y-%m-%d %H:%M} به وقت تهران"
    else:
        text += "\nهنوز تعاملی از این کاربر در ربات ثبت نشده."
    state.update(step="profile", recipient=user_id)
    buttons = []
    if user_id != MAIN_OWNER_ID:
        if user_has_license(user_id):
            validity = active_license_labels().get(user_id, "فعال")
            text += f"\nاعتبار لایسنس: {validity}"
        elif not user_has_access(user_id):
            text += "\nبرای ورود به لایسنس نیاز دارد."
    buttons.append([("✉️ ارسال پیام", "write"), ("⬅️ فهرست کاربران", "list")])
    markup = nonce_keyboard(state, buttons, "op")
    await message.reply_text(
        text, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("👤 باز کردن پروفایل تلگرام", url=f"tg://user?id={user_id}")],
            *markup.inline_keyboard,
        ]),
    )


async def operator_users_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_operator(update):
        return
    message = query.message
    action = query.data
    if action.startswith("op:"):
        _, nonce, action = action.split(":", 2)
        state = context.user_data.get("operator_users", {})
        if nonce != state.get("nonce"):
            await message.reply_text("این دکمه قدیمی است. دوباره از پنل مدیریت وارد شو.")
            return
    else:
        clear(context)
        state = context.user_data["operator_users"] = {}
        action = action.removeprefix("operator:")
    if action in {"users", "licensed"}:
        state["licensed_only"] = action == "licensed"
        await operator_users_list(message, state)
    elif action.startswith("page:") and state.get("step") == "list":
        await operator_users_list(message, state, int(action.split(":")[1]))
    elif action.startswith("pick:") and state.get("step") == "list":
        index = int(action.split(":")[1])
        if index < len(state["choices"]):
            user_id = state["choices"][index]
            await operator_user_profile(message, state, user_id)
    elif action == "list" and state.get("step") == "profile":
        await operator_users_list(message, state, state["page"])
    elif action == "write" and state.get("step") == "profile":
        state.update(step="body", nonce=None)
        await message.reply_text(f"متن پیام برای کاربر {state['recipient']} را بفرست.")
    elif action == "compose":
        state.update(step="recipient", nonce=None)
        await message.reply_text("آیدی عددی تلگرام گیرنده را بفرست.")
    elif action == "back":
        clear(context)
        await license_panel(message)
    elif action == "confirm" and state.get("step") == "confirm":
        recipient = state["recipient"]
        body = state["body"]
        clear(context)
        try:
            await context.bot.send_message(chat_id=recipient, text=body)
        except (Forbidden, BadRequest):
            await message.reply_text("ارسال انجام نشد. بررسی کن گیرنده قبلاً ربات را Start کرده باشد و ربات را بلاک نکرده باشد.")
        except TelegramError:
            await message.reply_text("تلگرام نتیجهٔ ارسال را تأیید نکرد.")
        else:
            await message.reply_text(f"✅ پیام به کاربر {recipient} ارسال شد.")
        await license_panel(message)


async def operator_users_text(update, context):
    message = update.message
    state = context.user_data["operator_users"]
    if state["step"] == "recipient":
        value = message.text.strip()
        if not re.fullmatch(r"[0-9]{1,16}", value) or not 0 < int(value) < 2**52:
            await message.reply_text("آیدی عددی معتبر تلگرام را بفرست.")
            return
        state.update(step="body", recipient=int(value))
        await message.reply_text("متن پیامی که می‌خواهی ارسال شود را بفرست.")
        return
    body = message.text
    if not body.strip() or len(body.encode("utf-16-le")) // 2 > 3500:
        await message.reply_text("متن پیام باید بین ۱ تا ۳۵۰۰ کاراکتر باشد.")
        return
    state.update(step="confirm", body=body)
    recipient = state["recipient"]
    await message.reply_text(
        f"پیش‌نمایش پیام برای {recipient}\n\n{body}",
        protect_content=True,
        reply_markup=nonce_keyboard(state, [[("✅ ارسال پیام", "confirm"), ("لغو", "back")]], "op"),
    )


def active_license_labels():
    active = {user_id: license_expiry_label(expiry) for user_id, expiry in license_codes.list_active(ADMIN_DB)}
    active.update({user_id: "دائمی" for user_id in ADDED_ADMINS})
    active.pop(MAIN_OWNER_ID, None)
    return active


async def list_licenses(message, state, page=0):
    active = active_license_labels()
    choices = [(user_id, f"{user_id} · {active[user_id]}") for user_id in sorted(active)]
    state["choices"] = choices
    await show_cloud_picker(message, state, page, "لایسنس فعال را انتخاب کن.", "licp", "پنل مدیریت", "license_panel")


async def license_button(update, context):
    query = update.callback_query
    if not private_operator(update):
        await query.answer()
        return
    message = query.message
    action = query.data
    state = context.user_data.get("license", {})
    if action.startswith("licp:"):
        _, nonce, action = action.split(":", 2)
        if nonce != state.get("nonce"):
            await query.answer("این منو بسته شده است.")
            return
    else:
        clear(context)
        state = context.user_data["license"] = {}
    await query.answer()
    if action == "license_panel":
        await license_panel(message)
    elif action == "lic:colors":
        current, _ = bot_preferences()
        rows = []
        for theme, label in BUTTON_THEMES.items():
            text = ("✅ " if current == theme else "") + label
            target = f"lic:theme_{theme}"
            rows.append([colored_button(text, target, theme) if theme in {"primary", "danger", "success"}
                         else InlineKeyboardButton(text, callback_data=target)])
        rows.append([InlineKeyboardButton("بازگشت", callback_data="license_panel")])
        await message.reply_text("رنگ منوهای جدید همهٔ کاربران را انتخاب کن. رنگ هشدار و تأیید حفظ می‌شود.",
                                 reply_markup=InlineKeyboardMarkup(rows))
    elif action.startswith("lic:theme_"):
        theme = action.removeprefix("lic:theme_")
        if theme in BUTTON_THEMES:
            save_preferences(theme=theme)
            await license_panel(message)
    elif action == "lic:sticker_set":
        state["waiting_sticker"] = True
        await message.reply_text(
            "استیکر ثابت، متحرک یا ویدیویی دلخواهت رو از تلگرام بفرست. برای همهٔ کاربران جایگزین می‌شه و ۵ ثانیه نمایش داده می‌شه.",
            reply_markup=InlineKeyboardMarkup([[colored_button("انصراف", "license_panel")]]))
    elif action == "lic:sticker_reset":
        with ADMIN_DB:
            ADMIN_DB.execute("DELETE FROM menu_sticker WHERE id=1")
        await message.reply_text("✅ استیکر پیش‌فرض هرمس برگشت.")
        await license_panel(message)
    elif action in {"lic:stickers_on", "lic:stickers_off"}:
        with ADMIN_DB:
            ADMIN_DB.execute("INSERT OR REPLACE INTO menu_settings(id, stickers) VALUES (1, ?)",
                             (int(action == "lic:stickers_on"),))
        await license_panel(message)
    elif action == "lic:add":
        state["enter_id"] = True
        await message.reply_text("آیدی عددی تلگرام کاربر را بفرست. برای لغو /cancel را بزن.")
    elif action == "lic:create":
        state["create_code"] = True
        await message.reply_text("اعتبار لایسنس چند روز باشد؟ عددی بین ۱ تا ۳۶۵۰ بفرست.")
    elif action == "lic:list":
        await list_licenses(message, state)
    elif action.startswith("page:"):
        page = int(action.split(":")[1])
        if page * 8 < len(state["choices"]):
            await list_licenses(message, state, page)
    elif action.startswith("pick:"):
        index = int(action.split(":")[1])
        if index >= len(state["choices"]):
            return
        user_id = state["choices"][index][0]
        state["revoke_id"] = user_id
        await message.reply_text(
            f"لایسنس {user_id} فعال است. دسترسی این کاربر لغو شود؟",
            reply_markup=nonce_keyboard(state, [[("لغو لایسنس", "revoke"), ("انصراف", "back")]], "licp"),
        )
    elif action == "back":
        await list_licenses(message, state)
    elif action == "revoke":
        state.pop("nonce", None)
        user_id = state.pop("revoke_id")
        async with ROTATION_LOCK:
            with ADMIN_DB:
                ADMIN_DB.execute("DELETE FROM admins WHERE user_id = ?", (user_id,))
                ADMIN_DB.execute("DELETE FROM timed_licenses WHERE user_id = ?", (user_id,))
                ADMIN_DB.execute(
                    "UPDATE dns_rotations SET status = 'cancelled', note = ? WHERE user_id = ? AND status = 'active'",
                    ("لایسنس کاربر لغو شد.", user_id),
                )
            ADDED_ADMINS.discard(user_id)
            navigation.reset(user_id)
            user_state = context.application.user_data.get(user_id)
            if user_state is not None:
                clear_user_data(user_state)
        await message.reply_text(f"لایسنس {user_id} لغو شد.")
        await list_licenses(message, state)


def license_expiry_label(timestamp):
    return datetime.fromtimestamp(timestamp, ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M")


async def create_license_text(update, context):
    message = update.message
    value = message.text.strip()
    if not re.fullmatch(r"\d{1,4}", value) or not 1 <= int(value) <= license_codes.MAX_DAYS:
        await message.reply_text("مدت اعتبار را به روز و با عددی بین ۱ تا ۳۶۵۰ بفرست.")
        return
    days = int(value)
    code = license_codes.create(ADMIN_DB, days)
    clear(context)
    await message.reply_text(f"کد یک‌بارمصرف {days} روزه ساخته شد. مدت اعتبار از زمان ورود کد شروع می‌شود.")
    await send_code(message, code, copy=True)
    await license_panel(message)


async def redeem_license(update, context, code):
    message = update.effective_message
    user_id = update.effective_user.id
    if update.message:
        await delete_secret_message(message)
    if user_id == MAIN_OWNER_ID or user_id in ADDED_ADMINS:
        await message.reply_text("دسترسی فعلی تو دائمی است و نیازی به مصرف کد نیست.")
        return
    expiry = license_codes.redeem(ADMIN_DB, code, user_id)
    if expiry is None:
        await message.reply_text("کد معتبر نیست یا قبلاً استفاده شده است. دوباره کد را بفرست.")
        return
    clear(context)
    navigation.reset(update.effective_chat.id)
    await message.reply_text(
        f"لایسنس فعال شد. اعتبار تا {license_expiry_label(expiry)} به وقت تهران.",
        reply_markup=menu(False),
    )


async def redeem_license_entry(update, context):
    if update.callback_query:
        await update.callback_query.answer()
    if update.effective_chat.type != "private":
        return
    if not update.callback_query and context.args:
        await redeem_license(update, context, " ".join(context.args))
        return
    clear(context)
    context.user_data["enter_license_code"] = True
    await update.effective_message.reply_text("کد لایسنس را بفرست.")


async def activate_license(update, context):
    value = update.message.text.strip()
    if not re.fullmatch(r"\d{1,16}", value) or not 0 < int(value) < 2**52:
        await update.message.reply_text("فقط آیدی عددی معتبر تلگرام را بفرست.")
        return
    user_id = int(value)
    if user_id == MAIN_OWNER_ID:
        await update.message.reply_text("این کاربر از قبل دسترسی ادمین اصلی دارد. آیدی دیگری بفرست.")
        return
    with ADMIN_DB:
        ADMIN_DB.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (user_id,))
    ADDED_ADMINS.add(user_id)
    clear(context)
    await update.message.reply_text(f"لایسنس {user_id} فعال است. کاربر می‌تواند /start را در چت خصوصی ربات بزند.")
    await license_panel(update.message)


async def cancel(update, context):
    if not private_admin(update):
        return
    if update.callback_query:
        await update.callback_query.answer()
    navigation.reset(update.effective_chat.id)
    clear(context)
    await update.effective_message.reply_text("اتصال بسته شد. عملیات بعدی را انتخاب کن.", reply_markup=menu(private_operator(update)))


def parse_address(value):
    host = value.strip()
    if ":" in host and not host.startswith("[") and host.count(":") > 1:
        return str(IPv6Address(host)), 22
    match = re.fullmatch(r"(?:\[([0-9a-fA-F:.]+)\]|([a-zA-Z0-9_.-]+))(?::([0-9]{1,5}))?", host)
    if not match:
        raise ValueError
    port = int(match[3] or 22)
    if not 1 <= port <= 65535:
        raise ValueError
    return str(IPv6Address(match[1])) if match[1] else match[2], port


async def ask_password(message, state, owner):
    state.pop("ssh_key_data", None)
    state["ssh_method"] = "choose"
    rows = [[("🔑 پسورد", "password"), ("📎 آپلود فایل SSH", "upload")]]
    if owner and os.getenv("SSH_KEY_PATH"):
        rows.append([("🔐 کلید تنظیم‌شده روی ربات", "local")])
    await message.reply_text(
        "روش ورود SSH را انتخاب کن. اطلاعات ورود پس از اتصال موفق رمزگذاری و ذخیره می‌شود. "
        "چت با ربات تلگرام رمزنگاری سرتاسری ندارد.",
        reply_markup=nonce_keyboard(state, rows, "sa"),
    )


async def ssh_auth_button(update, context):
    query = update.callback_query
    state = context.user_data
    _, nonce, method = query.data.split(":")
    if (not private_admin(update) or state.get("ssh_method") not in {"choose", "password", "upload", "passphrase"}
            or nonce != state.get("nonce") or "client" in state or "servers_token" in state):
        await query.answer("این منو بسته شده است.")
        return
    await query.answer()
    state.pop("ssh_key_data", None)
    if method == "local":
        if private_owner(update) and os.getenv("SSH_KEY_PATH"):
            await finish_ssh_auth(update, context)
        return
    state["ssh_method"] = method
    if method == "upload":
        await query.message.reply_text("فایل کلید خصوصی SSH را به‌صورت فایل بفرست. کلید عمومی با پسوند .pub کافی نیست.")
    else:
        await query.message.reply_text("رمز عبور SSH را بفرست. ربات تلاش می‌کند پیام رمز را حذف کند.")


async def finish_ssh_auth(update, context, password=None, *, pkey=None, key_data=None):
    state = context.user_data
    state.pop("ssh_key_data", None)
    state.pop("ssh_method", None)
    state.pop("nonce", None)
    if not await login_server(update, context, password, pkey=pkey, key_data=key_data):
        if "saved_server_id" in state:
            await show_saved_password_retry(update.effective_message, state)
        else:
            await ask_password(update.effective_message, state, private_owner(update))


async def accept_ssh_key(update, context, data, passphrase=None):
    message = update.effective_message
    state = context.user_data
    try:
        pkey, normalized = await asyncio.to_thread(ssh_auth.load_key, data, passphrase)
    except TypeError:
        if passphrase is None:
            state.update(ssh_method="passphrase", ssh_key_data=data)
            await message.reply_text("کلید رمز دارد. رمز خود فایل کلید (Passphrase) را بفرست.")
            return
        await message.reply_text("رمز فایل کلید پذیرفته نشد. دوباره بفرست.")
    except (ValueError, UnsupportedAlgorithm, paramiko.SSHException):
        if passphrase is not None:
            await message.reply_text("رمز فایل کلید پذیرفته نشد یا کلید قابل خواندن نیست.")
        else:
            await message.reply_text("فایل کلید قابل خواندن نیست. یک کلید خصوصی RSA، ECDSA یا Ed25519 بفرست.")
    else:
        await finish_ssh_auth(update, context, pkey=pkey, key_data=normalized)


async def ssh_or_backup_document(update, context):
    state = context.user_data
    if ((not state or state.get("torrent_input")) and private_operator(update) and
            (update.message.document.file_name or "").lower().endswith(".torrent")):
        state.pop("torrent_input", None)
        msg = update.message
        manager = context.bot_data.get("downloader")
        if not manager:
            return await msg.reply_text("دانلود منیجر در دسترس نیست.")
        try:
            if not 0 < (msg.document.file_size or 0) <= torrent_manager.worker.MAX_META:
                raise hermes_downloader.Rejected("حداکثر اندازهٔ فایل تورنت ۴ میبی‌بایت است.")
            remote = await msg.document.get_file()
            job = manager.torrents.add(await remote.download_as_bytearray())
        except hermes_downloader.Rejected as exc:
            return await msg.reply_text(str(exc))
        except (TelegramError, OSError):
            return await msg.reply_text("دریافت فایل تورنت ناموفق بود.")
        finally:
            await delete_secret_message(msg)
        return await manager.report(job)
    if state.get("ssh_method") != "upload" or not private_admin(update):
        await backup_document(update, context)
        return
    message = update.message
    doc = message.document
    try:
        if not doc.file_size or not 0 < doc.file_size <= ssh_auth.MAX_KEY_SIZE:
            await message.reply_text("فایل کلید باید حداکثر ۶۴ کیلوبایت باشد.")
            return
        remote = await doc.get_file()
        data = bytes(await remote.download_as_bytearray())
    except TelegramError:
        await message.reply_text("دریافت فایل ناموفق بود. دوباره آن را بفرست.")
        return
    finally:
        await delete_secret_message(message)
    if not 0 < len(data) <= ssh_auth.MAX_KEY_SIZE:
        await message.reply_text("اندازهٔ فایل کلید معتبر نیست.")
        return
    await accept_ssh_key(update, context, data)


async def login_saved_server(update, context, secret):
    state = context.user_data
    message = update.effective_message
    if secret is None and not (private_owner(update) and os.getenv("SSH_KEY_PATH")):
        await ask_password(message, state, private_owner(update))
        return
    try:
        password, pkey = ssh_auth.decode(SERVER_CIPHER.decrypt(secret) if secret is not None else None)
    except (InvalidToken, ValueError, TypeError, UnsupportedAlgorithm, paramiko.SSHException):
        await message.reply_text("اطلاعات ورود ذخیره‌شده خوانده نشد.")
        await show_saved_password_retry(message, state)
        return
    if not await login_server(update, context, password, remember=False, pkey=pkey):
        await show_saved_password_retry(message, state)


async def send_code(message, value, copy=False, *, markup=None):
    for offset in range(0, len(value), 1800):
        chunk = value[offset:offset + 1800]
        keyboard = markup if offset + 1800 >= len(value) else None
        if copy and len(value) <= 256:
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("کپی", copy_text=CopyTextButton(chunk))]])
        await message.reply_text(f"<pre>{escape(chunk)}</pre>", parse_mode="HTML", reply_markup=keyboard)


SSL_CERT_CHAIN = re.compile(
    r"(?:-----BEGIN CERTIFICATE-----\n(?:[A-Za-z0-9+/=]+\n)+-----END CERTIFICATE-----\n+)+"
)
SSL_PRIVATE_KEY = re.compile(
    r"-----BEGIN (PRIVATE KEY|RSA PRIVATE KEY|EC PRIVATE KEY)-----\n"
    r"(?:[A-Za-z0-9+/=]+\n)+-----END \1-----\n"
)
SSL_EMAIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._%+\-]{0,63}@[A-Za-z0-9.-]+")


def ssl_domain(value):
    domain = cloudflare.domain(value)
    if "." not in domain or not any(char.isalpha() for char in domain.rsplit(".", 1)[-1]):
        raise ValueError
    return domain


def issue_ssl_certificate(client, sudo, email, domain):
    certbot_command = shlex.join([
        "certbot", "certonly", "--standalone", "--non-interactive", "--agree-tos",
        "--no-directory-hooks", "--keep-until-expiring", "--email", email,
        "--cert-name", domain, "-d", domain,
    ])
    for command, timeout, label in (
        ("apt update", 600, "apt update"),
        ("env DEBIAN_FRONTEND=noninteractive apt install -y certbot", 600, "نصب Certbot"),
        (certbot_command, 300, "صدور گواهی Certbot"),
        ("certbot certificates", 90, "بررسی گواهی Certbot"),
    ):
        status, output = run(client, sudo + command, timeout=timeout)
        if status:
            return None, f"خطا در {label} (کد {status})\n{output.strip()[-3000:]}"

    path = f"/etc/letsencrypt/live/{domain}"
    pem_values = []
    for filename, pattern in (("fullchain.pem", SSL_CERT_CHAIN), ("privkey.pem", SSL_PRIVATE_KEY)):
        status, output = run(client, sudo + "cat -- " + shlex.quote(f"{path}/{filename}"))
        pem = output.strip() + "\n"
        if status or len(output) >= 65536 or not pattern.fullmatch(pem):
            return None, f"خواندن کامل فایل {filename} ناموفق بود."
        pem_values.append(pem)
    return tuple(pem_values), None


async def send_ssl_pem(message, label, value):
    # Keep complete PEM lines and reserve space below Telegram's 4096-character limit.
    chunks = [""]
    for line in value.splitlines(keepends=True):
        if len(chunks[-1]) + len(line) > 3500:
            chunks.append("")
        chunks[-1] += line
    for index, chunk in enumerate(chunks, 1):
        title = f"{label} ({index}/{len(chunks)})" if len(chunks) > 1 else label
        markup = None
        if len(chunks) == 1 and len(value) <= 256:
            markup = InlineKeyboardMarkup([[InlineKeyboardButton("کپی", copy_text=CopyTextButton(value))]])
        await message.reply_text(
            f"{title}\n<pre>{escape(chunk)}</pre>", parse_mode="HTML", reply_markup=markup,
        )


async def ssl_request_text(update, context):
    state = context.user_data
    message = update.message
    value = (message.text or "").strip()
    if "ssl_email" not in state:
        try:
            if not SSL_EMAIL.fullmatch(value) or ".." in value or value.split("@")[0].endswith("."):
                raise ValueError
            email_domain = ssl_domain(value.split("@")[1])
            email = value.split("@")[0] + "@" + email_domain
            if len(email) > 254:
                raise ValueError
        except ValueError:
            await message.reply_text("یک آدرس ایمیل معتبر بفرست.")
            return
        state["ssl_email"] = email
        await message.reply_text("ساب‌دامنهٔ گواهی را بفرست. مثلاً node.example.com.")
        return
    try:
        state["ssl_domain"] = ssl_domain(value)
    except ValueError:
        await message.reply_text("نام کامل دامنه یا ساب‌دامنه را بدون URL، پورت یا wildcard بفرست.")
        return
    await message.reply_text(
        "برای ادامه، سروری را انتخاب کن که DNS این نام به آن اشاره می‌کند و پورت ۸۰ آن در دسترس است. "
        "ادامهٔ صدور به معنی پذیرش شرایط Let’s Encrypt است."
    )
    await show_servers(update, context)


async def operate(message, state, client, command=None):
    action = state["action"]
    sudo = "" if state["username"] == "root" else "sudo -n "
    if action == "panel_install":
        await message.reply_text("نصب پنل شروع شد. این مرحله ممکن است چند دقیقه طول بکشد.")
        try:
            url, username, password = await asyncio.to_thread(
                panel_install.install, run, client, sudo, state["panel_domain"], state["panel_email"],
            )
        except panel_install.InstallError as error:
            await message.reply_text(str(error))
            return
        for label, value in (("آدرس ورود", url), ("نام کاربری", username), ("رمز مدیر", password)):
            await message.reply_text(
                f"{label}\n<pre>{escape(value)}</pre>", parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("کپی", copy_text=CopyTextButton(value))]]),
            )
        return
    if action == "ssl":
        pem, error = await asyncio.to_thread(
            issue_ssl_certificate, client, sudo, state["ssl_email"], state["ssl_domain"],
        )
        if error:
            await send_code(message, error)
        else:
            await send_ssl_pem(message, "Certificate content", pem[0])
            await send_ssl_pem(message, "Key content", pem[1])
        return
    if action in ("node", "node_read", "node_recreate"):
        host, ssh_port = state["address"]
        if action == "node_read":
            status, data, error = await asyncio.to_thread(read_node, client, sudo)
        else:
            await message.reply_text("نصب یا بازسازی نود شروع شد. این مرحله ممکن است چند دقیقه طول بکشد.")
            status, data, error = await asyncio.to_thread(install_node, client, sudo, recreate=action == "node_recreate")
        if status:
            await message.reply_text(error, reply_markup=node_management_link())
            return
        try:
            ip = str(ip_address(host))
        except ValueError:
            try:
                ip = str(ip_address(client.get_transport().sock.getpeername()[0]))
            except (AttributeError, OSError, ValueError, EOFError):
                ip = None
        markup = node_management_link()
        try:
            if not ip:
                raise ValueError
            node = registration_node(ip, data)
            ticket = pasarguard.save_install(ADMIN_DB, SERVER_CIPHER, message.chat_id, node)
            markup = node_management_link(ticket)
        except (ValueError, KeyError):
            ticket = None
            await message.reply_text("آدرس، پروتکل یا پورت‌های نود معتبر نیست. بعد از بررسی، بازیابی ثبت را بزن.")
        except sqlite3.Error:
            ticket = None
            await message.reply_text("ذخیرهٔ درخواست ثبت ناموفق بود. از مدیریت نودها دوباره بازیابی کن.")
        try:
            with ADMIN_DB:
                ADMIN_DB.execute("""
                    INSERT INTO installed_nodes(server_id, last_seen, ticket)
                    SELECT id, ?, ? FROM servers WHERE user_id=? AND host=? AND port=? AND username=?
                    ON CONFLICT(server_id) DO UPDATE SET last_seen=excluded.last_seen, ticket=excluded.ticket
                """, (int(time.time()), ticket, message.chat_id, host, ssh_port, state["username"]))
        except sqlite3.Error:
            logging.warning("Could not update installed node history")
        if action == "node_read":
            if ticket:
                await message.reply_text(f"ثبت نود {ip} آماده است. تنظیمات سرور تغییر نکرد.",
                                         reply_markup=markup, protect_content=True)
            else:
                await message.reply_text("مدیریت نودها", reply_markup=markup)
            return
        await message.reply_text("کلید API")
        await send_code(message, data[0], copy=True)
        await message.reply_text("گواهی TLS (PEM)")
        await send_code(message, data[1], markup=markup)
        return
    if action == "on":
        command = ENABLE.replace("SUDO ", sudo)
    elif action == "off":
        command = sudo + "ufw --force disable && " + sudo + "ufw status"
    status, output = await asyncio.to_thread(run, client, command)
    await message.reply_text(f"کد خروج: {status}")
    if output.strip():
        await send_code(message, output.strip()[-6000:])


def kamatera_account(user_id, account_id=None):
    if account_id:
        return ADMIN_DB.execute(
            "SELECT credentials, command_id, name FROM kamatera_profiles WHERE user_id = ? AND id = ?",
            (user_id, account_id),
        ).fetchone()
    return ADMIN_DB.execute(
        "SELECT credentials, command_id, 'حساب قبلی' FROM kamatera_accounts WHERE user_id = ?", (user_id,),
    ).fetchone()


async def kamatera_token(user_id, account_id=None):
    account = kamatera_account(user_id, account_id)
    if not account:
        raise kamatera.APIError()
    client_id, secret = SERVER_CIPHER.decrypt(account[0]).decode().split("\n", 1)
    return await kamatera.authenticate(client_id, secret)


async def kamatera_accounts_menu(message, user_id, page=0, *, creating=False):
    accounts = ADMIN_DB.execute(
        "SELECT id, name FROM kamatera_profiles WHERE user_id = ? ORDER BY id", (user_id,),
    ).fetchall()
    if kamatera_account(user_id):
        accounts.insert(0, (0, "حساب قبلی"))
    verb = "new" if creating else "account"
    visible = accounts[page * 8:(page + 1) * 8]
    rows = [[InlineKeyboardButton(name, callback_data=f"km:{verb}:{aid}")] for aid, name in visible]
    navigation = []
    pages = "create_page" if creating else "accounts_page"
    if page:
        navigation.append(InlineKeyboardButton("⬅️ قبلی", callback_data=f"km:{pages}:{page - 1}"))
    if (page + 1) * 8 < len(accounts):
        navigation.append(InlineKeyboardButton("بعدی ➡️", callback_data=f"km:{pages}:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton("➕ افزودن حساب کاماترا", callback_data="km:key")])
    await message.reply_text("حساب کاماترا را انتخاب کن." if accounts else "برای شروع یک حساب کاماترا اضافه کن.",
                             reply_markup=InlineKeyboardMarkup(rows))


async def kamatera_profile_menu(message, account_id, name):
    await message.reply_text(f"مدیریت کاماترا · {name}", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("ساخت VPS", callback_data=f"km:new:{account_id}")],
        [InlineKeyboardButton("سرورهای موجود", callback_data=f"km:servers:{account_id}")],
        [InlineKeyboardButton("وضعیت آخرین درخواست", callback_data=f"km:status:{account_id}")],
        [InlineKeyboardButton("تعویض کلید API این حساب", callback_data=f"km:key:{account_id}")],
        [InlineKeyboardButton("⬅️ حساب‌ها", callback_data="kamatera")],
    ]))


def store_created_server(user_id, provider, remote_id, region, name, *, instance=None, password=None,
                         account_id=None, username="root"):
    address = cloud_saved.instance_address(provider, instance) if instance else None
    secret = SERVER_CIPHER.encrypt(password.encode()) if isinstance(password, str) and password else None
    try:
        cloud_saved.add(
            ADMIN_DB, user_id, provider, remote_id, region, name, username, secret,
            account_id=account_id, address=address,
        )
    except sqlite3.Error:
        return "VPS ساخته شد، اما ذخیرهٔ آن در «سرورهای من» ناموفق بود."
    if address:
        return f"در «سرورهای من ← {cloud_saved.provider_folder(provider)}» ذخیره شد."
    return f"پس از تخصیص IP، در «سرورهای من ← {cloud_saved.provider_folder(provider)}» ذخیره می‌شود."


async def kamatera_created_instance(pending):
    token = await kamatera_token(pending.user_id, pending.account_id)
    command = await kamatera.command_status(token, pending.remote_id)
    if command["status"] != "complete":
        return None, command["status"] == "error"
    match = re.search(r"^Name:\s*([^\r\n]+)", str(command.get("log") or ""), re.M)
    name = match[1].strip() if match else command.get("server") or pending.name
    candidates = [
        row for row in await kamatera.list_servers(token)
        if row.get("name") == name and str(row.get("datacenter")).casefold() == pending.region.casefold()
    ]
    if len(candidates) != 1:
        return None, False
    return await kamatera.server_details(token, candidates[0]["id"]), False


async def resolve_created_server(pending):
    user_id = pending.user_id
    if not user_has_access(user_id):
        cloud_saved.finish(ADMIN_DB, pending, failed=True)
        return
    failed = False
    instance = None
    try:
        if pending.provider == "kamatera":
            instance, failed = await kamatera_created_instance(pending)
        elif pending.provider == "linode":
            token = linode_token(user_id, pending.account_id)
            if token:
                instance = await linode.details(token, int(pending.remote_id))
        elif pending.provider == "hetzner":
            token = hetzner_token(user_id, pending.account_id)
            if token:
                instance = await hetzner.server_details(token, int(pending.remote_id))
        elif pending.provider == "vultr":
            token = vultr_token(user_id)
            if token:
                instance = await vultr.details(token, pending.remote_id)
        elif pending.provider == "cherry":
            token = cherry_token(user_id)
            if token:
                instance = await cherry.details(token, int(pending.remote_id))
                failed = instance.get("status") == "failed deployment"
    except (kamatera.APIError, linode.APIError, hetzner.APIError, vultr.APIError, cherry.APIError, InvalidToken):
        pass
    address = cloud_saved.instance_address(pending.provider, instance) if instance else None
    secret = None
    if address and pending.provider in {"vultr", "cherry"}:
        password = instance.get("password" if pending.provider == "cherry" else "default_password")
        if isinstance(password, str) and password:
            secret = SERVER_CIPHER.encrypt(password.encode())
    if not user_has_access(user_id):
        cloud_saved.finish(ADMIN_DB, pending, failed=True)
        return
    cloud_saved.finish(ADMIN_DB, pending, address, secret, failed=failed)


async def cloud_saved_job(context):
    await asyncio.gather(*(resolve_created_server(pending) for pending in cloud_saved.due(ADMIN_DB)))


async def kamatera_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    message = query.message
    user_id = update.effective_user.id
    state = context.user_data
    action = query.data
    if action.startswith("km:make:"):
        draft = state.get("kamatera", {})
        if draft.get("confirmation") != action:
            await message.reply_text("این تأیید قدیمی است. از منوی کاماترا دوباره شروع کن.")
            return
        form = draft["form"]
        account_id = draft["account_id"]
        try:
            token = await kamatera_token(user_id, account_id)
        except (kamatera.APIError, InvalidToken):
            await message.reply_text("ورود به API ناموفق بود. کلید کاماترا را بررسی کن.")
            return
        if await offer_replacement(message, context, user_id, "kamatera", form, token, account=account_id or None, image=draft["image"]):
            draft.pop("confirmation", None)
            return
        clear(context)
        try:
            command_id = await kamatera.create_server(token, form)
        except kamatera.APIError as exc:
            if exc.status and 400 <= exc.status < 500:
                await message.reply_text(f"کاماترا درخواست ساخت را با خطای HTTP {exc.status} رد کرد.")
            else:
                await message.reply_text("نتیجهٔ ساخت مشخص نیست. قبل از ارسال دوباره، صف عملیات را در پنل کاماترا بررسی کن.")
            return
        try:
            with ADMIN_DB:
                if account_id:
                    ADMIN_DB.execute("UPDATE kamatera_profiles SET command_id = ? WHERE user_id = ? AND id = ?",
                                     (command_id, user_id, account_id))
                else:
                    ADMIN_DB.execute("UPDATE kamatera_accounts SET command_id = ? WHERE user_id = ?", (command_id, user_id))
        except sqlite3.Error:
            await message.reply_text(f"درخواست ساخت ثبت شد، اما ذخیرهٔ شناسه در ربات ناموفق بود. شناسه: {command_id}")
            return
        storage = store_created_server(
            user_id, "kamatera", command_id, form["datacenter"], form["name"], password=form["password"], account_id=account_id or None,
            username="Administrator" if "windows" in draft["image"].casefold() else "root",
        )
        await message.reply_text(
            f"درخواست ساخت ثبت شد. شناسهٔ عملیات: {command_id}\n{storage}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("بررسی وضعیت", callback_data=f"km:status:{account_id}")]]),
        )
        return

    if action in {"kamatera", "km:new"} or action.startswith(("km:accounts_page:", "km:create_page:")):
        creating = action == "km:new" or action.startswith("km:create_page:")
        if creating:
            clear_for_creation(context, "kamatera")
        else:
            clear(context)
        page = int(action.rsplit(":", 1)[1]) if "_page:" in action else 0
        await kamatera_accounts_menu(message, user_id, page, creating=creating)
        return
    if action == "km:key":
        clear(context)
        state["kamatera"] = {"step": "account_name"}
        await message.reply_text("یک نام برای حساب جدید کاماترا بفرست.")
        return
    _, operation, raw_id = action.split(":")
    account_id = int(raw_id)
    if operation == "new":
        clear_for_creation(context, "kamatera")
    else:
        clear(context)
    account = kamatera_account(user_id, account_id)
    if not account:
        await message.reply_text("این حساب کاماترا در دسترس نیست.")
        return
    if operation == "account":
        await kamatera_profile_menu(message, account_id, account[2])
        return
    if operation == "key":
        state["kamatera"] = {"step": "key", "account_id": account_id, "account_name": account[2]}
        await message.reply_text(f"Access Key حساب «{account[2]}» را بفرست.")
        return
    try:
        token = await kamatera_token(user_id, account_id)
        if operation == "servers":
            servers = await kamatera.list_servers(token)
            state["kamatera_servers"] = {"servers": servers, "account_id": account_id, "account_name": account[2]}
            await show_kamatera_servers(message, state["kamatera_servers"], bearer=token)
            return
        if operation == "status":
            if not account[1]:
                await message.reply_text("هنوز درخواست ساختی ثبت نشده است.")
                return
            result = await kamatera.command_status(token, account[1])
            status = {"complete": "ساخت کامل شد", "error": "ساخت ناموفق بود"}.get(
                result["status"], "در صف یا در حال انجام",
            )
            name = str(result.get("server") or "")[:120]
            await message.reply_text(f"عملیات {account[1]} — {status}" + (f"\nسرور: {name}" if name else ""))
            return
        data = await kamatera.options(token, "datacenters")
        if not isinstance(data, dict):
            raise kamatera.APIError()
    except (kamatera.APIError, InvalidToken):
        await message.reply_text("دریافت اطلاعات از کاماترا ناموفق بود. کلید API را بررسی کن.")
        return
    locations = {
        code: f"{details.get('city', '')} {details.get('country', '')}".strip()
        for code, details in data.items() if isinstance(details, dict)
    }
    if not locations:
        await message.reply_text("کاماترا دیتاسنتری برای این حساب برنگرداند.")
        return
    state["kamatera"] = {"step": "location", "locations": locations, "form": {}, "account_id": account_id}
    await show_kamatera_create(message, state["kamatera"])


CREATE_STEPS = ("location", "family", "image", "cpu", "ram", "disk", "name")
CREATE_PROMPTS = {
    "location": "دیتاسنتر را انتخاب کن.",
    "family": "خانوادهٔ سیستم‌عامل را انتخاب کن.",
    "image": "ایمیج سیستم‌عامل را انتخاب کن.",
    "cpu": "تعداد و نوع CPU را انتخاب کن.",
    "ram": "مقدار رم را انتخاب کن.",
    "disk": "حجم دیسک را انتخاب کن.",
    "name": "نام VPS را بفرست.",
}


def kamatera_image_groups(images):
    families = ("Ubuntu", "Debian", "Windows", "AlmaLinux", "Rocky", "CentOS",
                "Fedora", "FreeBSD", "SUSE", "Red Hat", "Oracle Linux", "Alpine")
    groups = {}
    for key, image in images.items():
        label = str(image.get("description") or key)
        text = re.sub(r"[ _-]", "", f"{label} {key}".casefold())
        family = next((name for name in families if name.lower().replace(" ", "") in text), "سایر")
        groups.setdefault(family, []).append((key, label))
    return {name: groups[name] for name in (*families, "سایر") if name in groups}


def kamatera_create_choices(draft):
    step = draft["step"]
    if step == "location":
        return [(code, f"{label} · {code}" if label else code) for code, label in draft["locations"].items()]
    if step == "family":
        return [(name, f"{name} ({len(items)})") for name, items in draft["groups"].items()]
    if step == "image":
        return draft["groups"][draft["family"]]
    if step == "cpu":
        return [(cpu, cpu) for cpu in draft["cpu_choices"]]
    if step == "ram":
        return [(ram, f"{ram} MB") for ram in draft["cpu_choices"][draft["form"]["cpu"]]]
    if step == "disk":
        return [(disk, f"{disk} GB") for disk in draft["disks"]]
    return []


async def show_kamatera_create(message, draft, page=0, *, edit=False, notice=None):
    step = draft["step"]
    choices = kamatera_create_choices(draft)
    page_size = 8
    offset = page * page_size
    token = draft["picker"] = secrets.token_hex(8)
    rows = [
        [InlineKeyboardButton(label[:64], callback_data=f"kmc:{token}:pick:{index}")]
        for index, (_, label) in enumerate(choices[offset:offset + page_size], offset)
    ]
    nav = []
    if page:
        nav.append(InlineKeyboardButton("◀ قبلی", callback_data=f"kmc:{token}:page:{page - 1}"))
    if offset + page_size < len(choices):
        nav.append(InlineKeyboardButton("بعدی ▶", callback_data=f"kmc:{token}:page:{page + 1}"))
    if nav:
        rows.append(nav)
    back = [InlineKeyboardButton("لغو", callback_data="cancel")]
    if step != "location":
        back.insert(0, InlineKeyboardButton("بازگشت", callback_data=f"kmc:{token}:back:0"))
    rows.append(back)
    prompt = CREATE_PROMPTS[step]
    if notice:
        prompt = notice + "\n\n" + prompt
    send = message.edit_text if edit else message.reply_text
    await send(prompt, reply_markup=InlineKeyboardMarkup(rows))


async def kamatera_create_button(update, context):
    query = update.callback_query
    if not private_admin(update):
        await query.answer()
        return
    draft = context.user_data.get("kamatera", {})
    _, token, action, raw_index = query.data.split(":")
    if token != draft.get("picker") or draft.get("step") not in CREATE_STEPS:
        await query.answer("این منو بسته شده است.")
        return
    await query.answer()
    message = query.message
    step = draft["step"]
    if action == "back":
        draft["step"] = CREATE_STEPS[CREATE_STEPS.index(step) - 1]
        await show_kamatera_create(message, draft, edit=True)
        return
    index = int(raw_index)
    choices = kamatera_create_choices(draft)
    if action == "page":
        if index * 8 < len(choices):
            await show_kamatera_create(message, draft, index, edit=True)
        return
    if index >= len(choices):
        return
    value = choices[index][0]
    form = draft["form"]
    if step in {"location", "image"}:
        try:
            bearer = await kamatera_token(update.effective_user.id, draft["account_id"])
            if step == "location":
                data = await kamatera.options(bearer, "images/" + quote(value, safe=""))
                if not isinstance(data, list):
                    raise kamatera.APIError()
                images = {i["id"]: i for i in data if isinstance(i, dict) and isinstance(i.get("id"), str)}
                if not images:
                    await show_kamatera_create(message, draft, index // 8, edit=True, notice="این دیتاسنتر ایمیجی ندارد.")
                    return
                draft["images"] = images
                draft["groups"] = kamatera_image_groups(images)
                form["datacenter"] = value
            else:
                data = await kamatera.options(bearer, "image/" + quote(value, safe=""))
                image = draft["images"][value]
                cpu, disks = kamatera_sizes(data, image)
                if not cpu or not disks:
                    await show_kamatera_create(
                        message, draft, index // 8, edit=True, notice="این ایمیج گزینهٔ سازگار برای ساخت ساعتی ندارد.",
                    )
                    return
                draft.update(cpu_choices=cpu, disks=disks, image=str(image.get("description") or value))
                form["disk_src_0"] = value
        except (kamatera.APIError, InvalidToken):
            await show_kamatera_create(message, draft, index // 8, edit=True, notice="دریافت گزینه‌ها ناموفق بود. دوباره تلاش کن.")
            return
    elif step == "family":
        draft["family"] = value
    else:
        form[{"cpu": "cpu", "ram": "ram", "disk": "disk_size_0"}[step]] = value
    draft["step"] = CREATE_STEPS[CREATE_STEPS.index(step) + 1]
    await show_kamatera_create(message, draft, edit=True)


def kamatera_sizes(data, image):
    if not isinstance(data, dict):
        raise kamatera.APIError()
    billing, cpu, ram, disk = (data.get(name) for name in ("billing", "cpu", "ram", "disk"))
    if not isinstance(billing, list) or not isinstance(cpu, list) or not isinstance(ram, dict) or not isinstance(disk, list):
        raise kamatera.APIError()
    if "hourly" not in billing:
        return {}, []
    requirements = data.get("imageRequirements") or {}
    try:
        min_cpu = int(requirements.get("minCpu") or 0)
        min_ram = int(requirements.get("minRamMb") or 0)
        min_disk = max(int(requirements.get("minDiskSize") or 0), int(image.get("sizeGB") or 0))
    except (AttributeError, ValueError, TypeError):
        raise kamatera.APIError() from None
    choices = {}
    for option in cpu:
        if not isinstance(option, str) or not re.fullmatch(r"[0-9]{1,4}[A-Z]", option) or int(option[:-1]) < min_cpu:
            continue
        sizes = ram.get(option[-1], [])
        if not isinstance(sizes, list):
            continue
        compatible = sorted({size for size in sizes if type(size) is int and size >= max(1, min_ram)})
        if compatible:
            choices[option] = compatible
    return choices, sorted({size for size in disk if type(size) is int and size >= max(1, min_disk)})


POWER_LABELS = {"on": "روشن کردن", "off": "خاموش کردن", "restart": "ری‌استارت"}
POWER_STATUS = {"on": "روشن", "off": "خاموش"}


def kamatera_controls(state, rows):
    token = state["token"] = secrets.token_hex(8)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=f"kms:{token}:{action}") for label, action in row]
        for row in rows
    ])


async def show_kamatera_servers(message, state, page=0, *, bearer):
    servers = state["servers"]
    offset = page * 8
    visible = servers[offset:offset + 8]

    async def server_address(row):
        address = cloud_saved.instance_address("kamatera", row)
        if address:
            return address
        try:
            detail = await kamatera.server_details(bearer, row["id"])
        except kamatera.APIError:
            return None
        return cloud_saved.instance_address("kamatera", detail)

    addresses = await asyncio.gather(*(server_address(row) for row in visible))
    rows = [
        [(datacenter_server_label(row.get("name") or row["id"],
                                  POWER_STATUS.get(row.get("power"), "نامشخص"), address), f"detail:{index}")]
        for index, (row, address) in enumerate(zip(visible, addresses), offset)
    ]
    navigation = []
    if page:
        navigation.append(("قبلی", f"page:{page - 1}"))
    if offset + 8 < len(servers):
        navigation.append(("بعدی", f"page:{page + 1}"))
    if navigation:
        rows.append(navigation)
    markup = kamatera_controls(state, rows) if rows else None
    keyboard = list(markup.inline_keyboard) if markup else []
    keyboard.append([
        InlineKeyboardButton("به‌روزرسانی فهرست", callback_data=f"km:servers:{state['account_id']}"),
        InlineKeyboardButton("منوی کاماترا", callback_data="kamatera"),
    ])
    await message.reply_text(
        f"حساب {state['account_name']} · سرور را انتخاب کن." if servers else "برای این حساب سرور کاماترایی پیدا نشد.",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


def kamatera_operation_controls(state, index, status_label):
    rows = [[(status_label, "status:0")]]
    if not state["deleting"]:
        rows[0].append(("وضعیت سرور", f"detail:{index}"))
    markup = kamatera_controls(state, rows)
    if state["deleting"]:
        return InlineKeyboardMarkup([
            *markup.inline_keyboard,
            [InlineKeyboardButton("به‌روزرسانی فهرست سرورها", callback_data=f"km:servers:{state['account_id']}")],
        ])
    return markup


async def kamatera_server_button(update, context):
    query = update.callback_query
    if not private_admin(update):
        await query.answer()
        return
    state = context.user_data.get("kamatera_servers")
    _, token, action, value = query.data.split(":")
    if not state or token != state["token"]:
        await query.answer("این منو بسته شده است.")
        return
    await query.answer()
    message = query.message
    if action == "page":
        try:
            bearer = await kamatera_token(update.effective_user.id, state["account_id"])
            await show_kamatera_servers(message, state, int(value), bearer=bearer)
        except (kamatera.APIError, InvalidToken):
            await message.reply_text("دریافت فهرست سرورهای کاماترا ناموفق بود.")
        return
    index = int(value) if action == "detail" else state["selected"]
    server = state["servers"][index]
    server_id = server["id"]
    name = str(server.get("name") or server_id)[:120]
    if action == "power":
        state["power"] = value
        await message.reply_text(
            f"عملیات «{POWER_LABELS[value]}» روی «{name}» انجام شود؟",
            reply_markup=kamatera_controls(state, [
                [("تأیید عملیات", "confirm:0"), ("انصراف", f"detail:{index}")],
            ]),
        )
        return
    if action == "delete":
        await message.reply_text(
            f"سرور «{name}» با شناسهٔ {server_id} و داده‌های آن برای همیشه حذف می‌شوند. "
            "اگر سرور روشن باشد، کاماترا آن را هم متوقف می‌کند.",
            reply_markup=kamatera_controls(state, [
                [("🗑 تأیید حذف دائمی", "confirm:delete"), ("انصراف", f"detail:{index}")],
            ]),
        )
        return
    if action == "confirm":
        state["token"] = None
    try:
        bearer = await kamatera_token(update.effective_user.id, state["account_id"])
        if action == "confirm":
            deleting = value == "delete"
            if deleting:
                command_id = await kamatera.terminate_server(bearer, server_id)
            else:
                command_id = await kamatera.set_power(bearer, server_id, state.pop("power"))
            state.update(command_id=command_id, deleting=deleting)
            label = "درخواست حذف ثبت شد" if deleting else "درخواست ثبت شد"
            await message.reply_text(
                f"{label}. شناسهٔ عملیات: {command_id}",
                reply_markup=kamatera_operation_controls(state, index, "وضعیت عملیات"),
            )
            return
        if action == "status":
            result = await kamatera.command_status(bearer, state["command_id"])
            status = {"complete": "انجام شد", "error": "ناموفق بود"}.get(result["status"], "در صف یا در حال انجام")
            await message.reply_text(
                f"عملیات {state['command_id']} — {status}",
                reply_markup=kamatera_operation_controls(state, index, "بررسی دوباره"),
            )
            return
        detail = await kamatera.server_details(bearer, server_id)
    except (kamatera.APIError, InvalidToken) as exc:
        if action == "confirm":
            status = exc.status if isinstance(exc, kamatera.APIError) else None
            text = (
                f"درخواست با خطای HTTP {status} رد شد." if status and 400 <= status < 500
                else "نتیجهٔ درخواست مشخص نیست. وضعیت سرور یا صف پنل کاماترا را بررسی کن."
            )
        else:
            text = "دریافت اطلاعات سرور از کاماترا ناموفق بود."
        await message.reply_text(text, reply_markup=kamatera_controls(state, [[("بازگشت به فهرست", f"page:{index // 8}")]]))
        return

    state["selected"] = index
    server["name"] = str(detail.get("name") or name)[:120]
    networks = detail.get("networks") or []
    addresses = [
        ip for network in networks if isinstance(network, dict)
        for ip in (network.get("ips") or []) if isinstance(ip, str)
    ]
    await message.reply_text(
        f"سرور: {str(detail.get('name') or name)[:120]}\n"
        f"وضعیت: {POWER_STATUS.get(detail.get('power'), 'نامشخص')}\n"
        f"دیتاسنتر: {detail.get('datacenter') or '—'}\n"
        f"آدرس‌ها: {', '.join(addresses)[:1500] or '—'}\n"
        f"دیسک (GB): {detail.get('disks') or '—'}\n"
        f"تعرفه: {detail.get('billing') or '—'}",
        reply_markup=datacenter_node_controls(state, kamatera_controls(state, [
            [(label, f"power:{power}") for power, label in POWER_LABELS.items()],
            [("🗑 حذف سرور", "delete:0")],
            [("تازه‌سازی وضعیت", f"detail:{index}"), ("بازگشت به فهرست", f"page:{index // 8}")],
        ]), cloud_saved.public_address(addresses)),
    )


async def delete_secret_message(message):
    try:
        await message.delete()
    except TelegramError:
        await message.reply_text("حذف پیام ممکن نشد. پیام حاوی اطلاعات محرمانه را دستی پاک کن.")


async def kamatera_text(update, context):
    message = update.message
    draft = context.user_data["kamatera"]
    step = draft["step"]
    value = message.text.strip()
    user_id = update.effective_user.id
    if step == "account_name":
        if not value.isprintable() or not 1 <= len(value) <= 48:
            await message.reply_text("نام حساب باید ۱ تا ۴۸ کاراکتر باشد.")
            return
        if ADMIN_DB.execute("SELECT 1 FROM kamatera_profiles WHERE user_id=? AND name=?", (user_id, value)).fetchone():
            await message.reply_text("این نام قبلاً ثبت شده. نام دیگری بفرست.")
            return
        draft.update(step="key", account_name=value)
        await message.reply_text("Access Key مربوط به API سرور را بفرست. می‌توانی Access Key و Secret Key را در دو خط بفرستی.")
        return
    if step in {"key", "key_secret"}:
        await delete_secret_message(message)
        fields = [field.strip() for field in value.splitlines()]
        if step == "key" and len(fields) == 1 and fields[0]:
            draft.update(step="key_secret", client_id=fields[0])
            await message.reply_text("حالا Secret Key کاماترا را بفرست.")
            return
        if step == "key_secret":
            if len(fields) != 1 or not fields[0]:
                await message.reply_text("فقط مقدار Secret Key را در یک خط بفرست.")
                return
            fields.insert(0, draft["client_id"])
        if len(fields) != 2 or not all(fields):
            await message.reply_text("اول Access Key را بفرست. همچنین می‌توانی Access Key و Secret Key را در دو خطِ یک پیام بفرستی.")
            return
        try:
            await kamatera.authenticate(*fields)
        except kamatera.APIError:
            draft.pop("client_id", None)
            draft["step"] = "key"
            await message.reply_text("احراز هویت ناموفق بود. Access Key مربوط به API سرور را دوباره بفرست. کلیدهای Object Storage برای این بخش نیستند.")
            return
        account_id = draft.get("account_id")
        name = draft["account_name"]
        secret = SERVER_CIPHER.encrypt("\n".join(fields).encode())
        try:
            with ADMIN_DB:
                if account_id is None:
                    account_id = ADMIN_DB.execute(
                        "INSERT INTO kamatera_profiles(user_id, name, credentials) VALUES (?, ?, ?)",
                        (user_id, name, secret),
                    ).lastrowid
                elif account_id:
                    ADMIN_DB.execute("UPDATE kamatera_profiles SET credentials=? WHERE user_id=? AND id=?",
                                     (secret, user_id, account_id))
                else:
                    ADMIN_DB.execute("UPDATE kamatera_accounts SET credentials=? WHERE user_id=?", (secret, user_id))
        except sqlite3.IntegrityError:
            draft.update(step="account_name")
            draft.pop("client_id", None)
            await message.reply_text("این نام قبلاً ثبت شده. نام دیگری بفرست.")
            return
        clear(context)
        await kamatera_profile_menu(message, account_id, name)
        return

    form = draft["form"]
    if step in CREATE_STEPS[:-1]:
        await message.reply_text("برای انتخاب از دکمه‌های همین مرحله استفاده کن.")
        return
    if step == "name":
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}", value):
            await message.reply_text("نام سرور را با حروف انگلیسی، عدد، خط تیره یا زیرخط بفرست.")
            return
        form["name"] = value
        draft.pop("picker", None)
        draft["step"] = "password"
        await message.reply_text("رمز اولیهٔ VPS را بفرست. ۹ تا ۳۲ کاراکتر با حرف کوچک، حرف بزرگ و عدد. ربات تلاش می‌کند پیام رمز را حذف کند.")
        return
    if step == "password":
        await delete_secret_message(message)
        if not (9 <= len(value) <= 32 and re.search(r"[a-z]", value) and re.search(r"[A-Z]", value) and re.search(r"[0-9]", value)):
            await message.reply_text("رمز باید ۹ تا ۳۲ کاراکتر و شامل حرف کوچک، حرف بزرگ و عدد باشد.")
            return
        form["password"] = value
        confirmation = "km:make:" + secrets.token_hex(8)
        draft.update(step="confirm", confirmation=confirmation)
        await message.reply_text(
            f"سرور: {form['name']}\nدیتاسنتر: {form['datacenter']}\nایمیج: {draft['image']}\n"
            f"CPU: {form['cpu']} | RAM: {form['ram']} MB | Disk: {form['disk_size_0']} GB\n"
            "یک VPS با IP عمومی و تعرفهٔ ساعتی ساخته می‌شود. هزینه طبق تعرفهٔ حسابت در کاماترا محاسبه می‌شود.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(replacement_confirm_label(context), callback_data=confirmation)],
                [InlineKeyboardButton("لغو", callback_data="cancel")],
            ]),
        )


LINODE_PICKERS = {
    "resize": "پلن بالاتر را برای ارتقای RAM یا vCPU انتخاب کن.",
    "region": "منطقهٔ Linode را انتخاب کن.",
    "image": "ایمیج سیستم‌عامل را انتخاب کن.",
    "type": "پلن Linode را انتخاب کن.",
    "servers": "یک VPS را انتخاب کن.",
}


def linode_default(user_id, account_id):
    row = ADMIN_DB.execute("SELECT secret FROM linode_passwords WHERE user_id=? AND account_id=?",
                           (user_id, account_id)).fetchone()
    if row:
        try:
            return SERVER_CIPHER.decrypt(row[0]).decode()
        except (InvalidToken, UnicodeError):
            return None


def linode_saved_password(user_id, state, address):
    row = ADMIN_DB.execute("""
        SELECT secret FROM cloud_saved_pending WHERE user_id=? AND provider='linode'
        AND account_id=? AND remote_id=? AND status='pending' AND username='root'
        AND secret IS NOT NULL ORDER BY id DESC LIMIT 1
    """, (user_id, state["account_id"], str(state["instance"]))).fetchone()
    if not row and address:
        row = ADMIN_DB.execute("""
            SELECT secret FROM servers WHERE user_id=? AND host=? AND port=22 AND username='root'
        """, (user_id, address)).fetchone()
    if row and row[0]:
        try:
            data = SERVER_CIPHER.decrypt(row[0])
            if not data.startswith(ssh_auth.KEY_PREFIX):
                return data.decode()
        except (InvalidToken, UnicodeError):
            return None


def linode_accounts(user_id):
    return ADMIN_DB.execute("""
        SELECT 0, name FROM linode_accounts WHERE user_id = ?
        UNION ALL SELECT id, name FROM linode_profiles WHERE user_id = ?
        ORDER BY 1
    """, (user_id, user_id)).fetchall()


def linode_token(user_id, account_id=None):
    if account_id:
        row = ADMIN_DB.execute(
            "SELECT token FROM linode_profiles WHERE user_id = ? AND id = ?", (user_id, account_id),
        ).fetchone()
    else:
        row = ADMIN_DB.execute("SELECT token FROM linode_accounts WHERE user_id = ?", (user_id,)).fetchone()
    return SERVER_CIPHER.decrypt(row[0]).decode() if row else None


async def show_linode_accounts(message, user_id, page=0, *, creating=False):
    accounts = linode_accounts(user_id)
    page = min(page, max(0, (len(accounts) - 1) // 8))
    action = "new" if creating else "account"
    paging = "creation" if creating else "accounts"
    rows = [[InlineKeyboardButton("➕ افزودن حساب Linode", callback_data="li:add")]]
    rows.extend([InlineKeyboardButton(name, callback_data=f"li:{action}:{aid}")]
                for aid, name in accounts[page * 8:(page + 1) * 8])
    controls = []
    if page:
        controls.append(InlineKeyboardButton("قبلی", callback_data=f"li:{paging}:{page - 1}"))
    if (page + 1) * 8 < len(accounts):
        controls.append(InlineKeyboardButton("بعدی", callback_data=f"li:{paging}:{page + 1}"))
    if controls:
        rows.append(controls)
    rows.append([InlineKeyboardButton("بازگشت", callback_data="cancel")])
    await message.reply_text("حساب Linode را انتخاب کن.", reply_markup=InlineKeyboardMarkup(rows))


def linode_account_menu(account_id):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("ساخت VPS", callback_data=f"li:new:{account_id}"),
         InlineKeyboardButton("سرورهای موجود", callback_data=f"li:servers:{account_id}")],
        [InlineKeyboardButton("💳 بیلینگ و اعتبار تریال", callback_data=f"li:billing:{account_id}")],
        [InlineKeyboardButton("🔐 رمز پیش‌فرض ساخت سرور", callback_data=f"li:default:{account_id}")],
        [InlineKeyboardButton("✏️ تغییر نام حساب", callback_data=f"li:rename:{account_id}"),
         InlineKeyboardButton("🔑 تعویض توکن", callback_data=f"li:key:{account_id}")],
        [InlineKeyboardButton("⬅️ حساب‌های Linode", callback_data="linode")],
    ])


def nonce_keyboard(state, rows, prefix):
    nonce = state["nonce"] = secrets.token_hex(8)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=f"{prefix}:{nonce}:{action}") for label, action in row]
        for row in rows
    ])


def linode_keyboard(state, rows):
    return nonce_keyboard(state, rows, "lp")


async def show_linode_picker(message, state, page=0):
    resizing = state["step"] == "resize"
    await show_cloud_picker(
        message, state, page, LINODE_PICKERS[state["step"]], "lp",
        "انصراف و بازگشت به سرورها" if resizing else "منوی Linode",
        f"li:servers:{state['account_id']}" if resizing else f"li:account:{state['account_id']}",
        empty_prompt="پلن بالاتر سازگار در این منطقه پیدا نشد." if resizing else "گزینه‌ای برای نمایش پیدا نشد.",
    )


async def show_cloud_picker(
    message, state, page, prompt, prefix, menu_label, menu_action, *,
    extra_buttons=(), empty_prompt="گزینه‌ای برای نمایش پیدا نشد.", search=False,
):
    choices = state["choices"]
    offset = page * 8
    rows = [
        [(label[:64], f"pick:{index}")]
        for index, (_, label) in enumerate(choices[offset:offset + 8], offset)
    ]
    navigation = []
    if page:
        navigation.append(("قبلی", f"page:{page - 1}"))
    if offset + 8 < len(choices):
        navigation.append(("بعدی", f"page:{page + 1}"))
    if navigation:
        rows.append(navigation)
    if search:
        rows.append([("🔍 جست‌وجوی ساب‌دامنه", "search")])
    markup = nonce_keyboard(state, rows, prefix)
    keyboard = [*markup.inline_keyboard, *extra_buttons, [InlineKeyboardButton(menu_label, callback_data=menu_action)]]
    await message.reply_text(
        prompt if choices else empty_prompt,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


AWS_STEPS = {
    "image": ("سیستم‌عامل را انتخاب کن.", aws_ec2.images),
    "subnet": ("Subnet سرور را انتخاب کن.", aws_ec2.subnets),
    "type": ("نوع سرور را انتخاب کن.", aws_ec2.types),
    "group": ("Security Group همین VPC را انتخاب کن.", aws_ec2.groups),
    "key": ("کلید SSH موجود در این منطقه را انتخاب کن.", aws_ec2.keys),
}


def aws_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 سرورهای موجود", callback_data="aws:list")],
        [InlineKeyboardButton("➕ ساخت سرور EC2", callback_data="aws:new")],
        [InlineKeyboardButton("🔑 تنظیم اتصال AWS", callback_data="aws:key")],
    ])


def aws_credentials(user_id):
    row = ADMIN_DB.execute("SELECT credentials FROM aws_accounts WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        raise aws_ec2.APIError("اول اتصال AWS را از بخش «تنظیم اتصال AWS» ثبت کن.")
    return row[0]


async def aws_picker(message, state, step, choices, prompt):
    state.update(step=step, choices=choices, prompt=prompt)
    await show_cloud_picker(message, state, 0, prompt, "awp", "☁️ منوی AWS", "aws")


async def aws_show_instance(message, state, instance):
    if not instance:
        await message.reply_text("این سرور در منطقهٔ انتخاب‌شده پیدا نشد.", reply_markup=aws_menu())
        return
    status = instance["State"]["Name"]
    state.update(step="detail", instance_id=instance["InstanceId"])
    buttons = [[("🔄 تازه‌سازی وضعیت", "refresh")]]
    allowed = {"running": ("stop", "reboot", "terminate"), "stopped": ("start", "terminate"),
               "pending": ("terminate",), "stopping": ("terminate",)}
    buttons.extend([[(aws_ec2.ACTIONS[action][1], action)] for action in allowed.get(status, ())])
    buttons.append([("📋 فهرست این منطقه", "list")])
    ipv6 = [addr["Ipv6Address"] for interface in instance.get("NetworkInterfaces", [])
            for addr in interface.get("Ipv6Addresses", [])]
    await message.reply_text(
        f"{aws_ec2.name(instance)}\nشناسه: {instance['InstanceId']}\n"
        f"منطقه: {state['region']}\nنوع: {instance.get('InstanceType', '—')}\nوضعیت: {status}\n"
        f"IPv4 عمومی: {instance.get('PublicIpAddress', '—')}\nIPv4 خصوصی: {instance.get('PrivateIpAddress', '—')}"
        + (f"\nIPv6: {', '.join(ipv6)}" if ipv6 else ""),
        reply_markup=datacenter_node_controls(state, nonce_keyboard(state, buttons, "awp"), cloud_saved.public_address([instance.get("PublicIpAddress"), *ipv6])),
    )


async def aws_list(message, state, call):
    rows = await call(aws_ec2.instances)
    await aws_picker(message, state, "instances", [
        (row["InstanceId"], datacenter_server_label(
            aws_ec2.name(row), row["State"]["Name"], cloud_saved.public_address([
                row.get("PublicIpAddress"), row.get("Ipv6Address"),
                *(item.get("Ipv6Address") for interface in row.get("NetworkInterfaces", [])
                  for item in interface.get("Ipv6Addresses", [])),
            ]),
        ))
        for row in rows
    ], f"سرورهای EC2 در {state['region']}")


async def aws_create_step(message, state, step, call):
    prompt, load = AWS_STEPS[step]
    args = [state["form"]["subnet"]] if step in {"type", "group"} else []
    choices = await call(load, *args)
    await aws_picker(message, state, step, choices, prompt)


async def aws_text(update, context):
    state = context.user_data["aws"]
    message = update.message
    value = message.text.strip()
    if state["step"] == "credentials":
        credentials = value.splitlines()
        await delete_secret_message(message)
        if len(credentials) not in (2, 3) or any(not re.fullmatch(r"[!-~]{8,4096}", item) for item in credentials):
            await message.reply_text("Access Key ID و Secret Access Key را در دو خط بفرست. برای کلید موقت، Session Token را خط سوم بفرست.")
            return
        try:
            await asyncio.to_thread(aws_ec2.call, credentials, "us-east-1", aws_ec2.regions)
        except aws_ec2.APIError as exc:
            await message.reply_text(str(exc))
            return
        with ADMIN_DB:
            ADMIN_DB.execute("""
                INSERT INTO aws_accounts VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET credentials = excluded.credentials
            """, (update.effective_user.id, SERVER_CIPHER.encrypt(json.dumps(credentials).encode())))
        clear(context)
        await message.reply_text("اتصال AWS ذخیره شد.", reply_markup=aws_menu())
    elif state["step"] == "name":
        if not 1 <= len(value) <= 100 or not re.fullmatch(r"[\w .-]+", value):
            await message.reply_text("یک نام حداکثر ۱۰۰ حرفی با حروف، عدد، فاصله یا خط تیره بفرست.")
            return
        form = state["form"]
        form["name"] = value
        state.update(step="confirm_create", request_id=secrets.token_hex(16))
        await message.reply_text(
            f"یک VPS هزینه‌دار در {state['region']} ساخته شود؟\n"
            f"نام: {value}\nایمیج: {state['image_label']} ({form['image']})\n"
            f"نوع: {form['type']}\nSubnet: {form['subnet']}\n"
            f"Security Group: {form['group']}\nکلید SSH: {form['key']}\nIPv4 عمومی: فعال",
            reply_markup=nonce_keyboard(state, [[("✅ تأیید ساخت EC2", "confirm")]], "awp"),
        )


async def aws_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    message = query.message
    action = query.data
    user_id = update.effective_user.id
    if action == "aws":
        clear(context)
        await message.reply_text("☁️ Amazon EC2", reply_markup=aws_menu())
        return
    if action == "aws:key":
        clear(context)
        context.user_data["aws"] = {"step": "credentials"}
        await message.reply_text(
            "Access Key ID و Secret Access Key حساب IAM را در دو خط بفرست. "
            "اگر اعتبارنامه موقت است، Session Token را در خط سوم بفرست."
        )
        return

    try:
        encrypted = aws_credentials(user_id)
        account_marker = hashlib.sha256(encrypted).hexdigest()
        credentials = json.loads(SERVER_CIPHER.decrypt(encrypted))
        if action in {"aws:list", "aws:new"}:
            clear(context)
            state = context.user_data["aws"] = {"intent": action, "account": account_marker}
            regions = await asyncio.to_thread(aws_ec2.call, credentials, "us-east-1", aws_ec2.regions)
            await aws_picker(message, state, "region", [(region, region) for region in regions], "منطقهٔ AWS را انتخاب کن.")
            return

        _, nonce, action = action.split(":", 2)
        state = context.user_data.get("aws", {})
        if nonce != state.get("nonce") or account_marker != state.get("account"):
            await message.reply_text("این دکمه منقضی شده است. دوباره از منوی AWS وارد شو.", reply_markup=aws_menu())
            return

        async def call(operation, *args):
            return await asyncio.to_thread(aws_ec2.call, credentials, state["region"], operation, *args)

        step = state["step"]
        if action.startswith("page:"):
            page = int(action.split(":")[1])
            if page * 8 < len(state["choices"]):
                await show_cloud_picker(message, state, page, state["prompt"], "awp", "☁️ منوی AWS", "aws")
        elif action.startswith("pick:"):
            index = int(action.split(":")[1])
            if index >= len(state["choices"]):
                return
            value, label = state["choices"][index]
            if step == "region":
                state.update(region=value, form={})
                if state["intent"] == "aws:list":
                    await aws_list(message, state, call)
                else:
                    await aws_create_step(message, state, "image", call)
            elif step == "instances":
                await aws_show_instance(message, state, await call(aws_ec2.details, value))
            elif step in AWS_STEPS:
                state["form"][step] = value
                if step == "image":
                    state["image_label"] = label
                if step == "key":
                    state.update(step="name", nonce=None)
                    await message.reply_text("نام سرور را بفرست.")
                else:
                    steps = tuple(AWS_STEPS)
                    await aws_create_step(message, state, steps[steps.index(step) + 1], call)
        elif action == "confirm" and step == "confirm_create":
            instance_id = await call(aws_ec2.create, state["form"], state["request_id"])
            region = state["region"]
            clear(context)
            await message.reply_text(
                f"درخواست ساخت EC2 ثبت شد.\nشناسه: {instance_id}\nمنطقه: {region}\n"
                "برای دیدن IP پس از آماده‌شدن، سرورهای موجود همین منطقه را باز کن.",
                reply_markup=aws_menu(),
            )
        elif action == "list":
            await aws_list(message, state, call)
        elif action == "refresh" and step == "detail":
            await aws_show_instance(message, state, await call(aws_ec2.details, state["instance_id"]))
        elif action in aws_ec2.ACTIONS and step == "detail":
            state.update(step="confirm_action", operation=action)
            caption = aws_ec2.ACTIONS[action][1]
            await message.reply_text(
                f"{caption}\nسرور {state['instance_id']} در {state['region']}\nتأیید می‌کنی؟",
                reply_markup=nonce_keyboard(state, [[("✅ تأیید عملیات", "confirm"), ("لغو و بازگشت", "list")]], "awp"),
            )
        elif action == "confirm" and step == "confirm_action":
            operation = state["operation"]
            instance_id = state["instance_id"]
            await call(aws_ec2.change, instance_id, operation)
            state.update(step="detail", nonce=None)
            await message.reply_text("درخواست در AWS ثبت شد.", reply_markup=nonce_keyboard(state, [
                [("📋 فهرست این منطقه", "list"), ("🔄 تازه‌سازی وضعیت", "refresh")],
            ], "awp"))
    except aws_ec2.APIError as exc:
        await message.reply_text(str(exc), reply_markup=aws_menu())
    except InvalidToken:
        await message.reply_text("اعتبارنامه AWS باز نشد. دوباره آن را ثبت کن.", reply_markup=aws_menu())


def node_management_link(ticket=None):
    rows = [[InlineKeyboardButton("🔄 مدیریت نودهای نصب‌شده", callback_data="node_history")]]
    if ticket:
        rows.insert(0, [InlineKeyboardButton("➕ اضافه‌کردن به پنل پاسارگارد", callback_data=f"pg:add:{ticket}")])
    return InlineKeyboardMarkup(rows)


async def node_history_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    user_id = update.effective_user.id
    message = query.message
    parts = query.data.split(":")
    if parts[0] == "node_history":
        clear(context)
        page = int(parts[1]) if len(parts) > 1 else 0
        rows = ADMIN_DB.execute("""
            SELECT s.id, s.host, s.port, s.username, i.last_seen FROM servers s
            LEFT JOIN installed_nodes i ON i.server_id=s.id
            WHERE s.user_id=? ORDER BY i.last_seen DESC, s.id DESC LIMIT 9 OFFSET ?
        """, (user_id, page*8)).fetchall()
        buttons = [[InlineKeyboardButton(
            (("✅ " if seen else "") + server_label(host, port, user))[:64],
            callback_data=f"nm:pick:{sid}")] for sid, host, port, user, seen in rows[:8]]
        pages = []
        if page:
            pages.append(InlineKeyboardButton("قبلی", callback_data=f"node_history:{page-1}"))
        if len(rows) > 8:
            pages.append(InlineKeyboardButton("بعدی", callback_data=f"node_history:{page+1}"))
        if pages:
            buttons.append(pages)
        buttons.append([InlineKeyboardButton("➕ نصب روی سرور جدید", callback_data="node")])
        return await message.reply_text(
            "🔄 مدیریت نودهای نصب‌شده\n✅ نودهای ثبت‌شده در سابقهٔ هرمس اول فهرست هستند. "
            "برای نصب‌های قدیمی، سرور ذخیره‌شده را انتخاب کن.",
            reply_markup=InlineKeyboardMarkup(buttons))
    _, operation, sid, *nonce = parts
    row = ADMIN_DB.execute("""
        SELECT s.host, s.port, s.username, s.secret, p.id FROM servers s
        LEFT JOIN installed_nodes i ON i.server_id=s.id
        LEFT JOIN pasarguard_installs p ON p.id=i.ticket AND p.user_id=s.user_id AND p.expires>?
        WHERE s.user_id=? AND s.id=?
    """, (int(time.time()), user_id, int(sid))).fetchone()
    if not row:
        return await message.reply_text("سرور پیدا نشد.", reply_markup=node_management_link())
    host, port, user, secret, ticket = row
    label = server_label(host, port, user)
    if operation == "pick":
        clear(context)
        buttons = []
        if ticket:
            buttons.append([InlineKeyboardButton("➕ ادامهٔ ثبت در پاسارگارد", callback_data=f"pg:add:{ticket}")])
        buttons.extend([
            [InlineKeyboardButton("🔎 بازیابی دکمهٔ ثبت بدون نصب", callback_data=f"nm:read:{sid}")],
            [InlineKeyboardButton("🔄 نود کردن دوباره", callback_data=f"nm:rebuild:{sid}")],
            [InlineKeyboardButton("بازگشت به فهرست", callback_data="node_history")],
        ])
        return await message.reply_text(label, reply_markup=InlineKeyboardMarkup(buttons))
    if operation == "rebuild":
        clear(context)
        token = secrets.token_hex(8)
        context.user_data["node_confirmation"] = (sid, host, port, user, token, time.monotonic()+300)
        return await message.reply_text(
            f"نود روی {label} دوباره ساخته شود؟\nکانتینر با تنظیمات، کلید و گواهی قبلی بازسازی می‌شود. "
            "اتصال ممکن است موقتاً قطع شود. روی سرور خالی نصب جدید انجام می‌شود.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("تأیید بازسازی", callback_data=f"nm:confirm:{sid}:{token}"),
                InlineKeyboardButton("لغو", callback_data="node_history"),
            ]]))
    if operation == "confirm":
        pending = context.user_data.pop("node_confirmation", None)
        if not pending or pending[:5] != (sid, host, port, user, nonce[0]) or pending[5] < time.monotonic():
            return await message.reply_text("تأیید منقضی شده. سرور را دوباره انتخاب کن.", reply_markup=node_management_link())
    clear(context)
    context.user_data.update(action="node_read" if operation == "read" else "node_recreate",
                             saved_server_id=int(sid), address=(host, port), username=user)
    await login_saved_server(update, context, secret)


def panel_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📦 نصب پاسارگارد", callback_data="pg:install")],
        [InlineKeyboardButton("🔄 مدیریت نودهای نصب‌شده", callback_data="node_history")],
        [InlineKeyboardButton("🌐 دامنه‌های آماده", callback_data="pg:domains")],
        [InlineKeyboardButton("🏷 قالب‌های نام Host", callback_data="pg:templates")],
        [InlineKeyboardButton("🔑 تنظیم اتصال پنل", callback_data="pg:key")],
        [InlineKeyboardButton("🔌 نودهای قطع", callback_data="pg:disconnected")],
        [InlineKeyboardButton("📉 کم‌مصرف‌ترین نودها", callback_data="pg:usage-low"),
         InlineKeyboardButton("📈 پرمصرف‌ترین نودها", callback_data="pg:usage-high")],
        [InlineKeyboardButton("🔎 مصرف نود با IP", callback_data="pg:usage-ip")],
        [InlineKeyboardButton("🎯 اینباند پیش‌فرض Host نودها", callback_data="pg:default")],
        [InlineKeyboardButton("🔀 تغییر اینباند Host موجود", callback_data="pg:hosts")],
    ])


async def panel_install_text(update, context):
    state = context.user_data
    message = update.message
    value = message.text.strip()
    step = state["panel_install_step"]
    if step == "domain":
        try:
            state["panel_domain"] = ssl_domain(value)
        except ValueError:
            await message.reply_text("نام کامل ساب‌دامنه را بدون URL یا پورت بفرست.")
            return
        state["panel_install_step"] = "email"
        await message.reply_text("ایمیل صدور گواهی Let’s Encrypt را بفرست.")
    elif step == "email":
        try:
            if len(value) > 254 or not SSL_EMAIL.fullmatch(value) or ".." in value:
                raise ValueError
            local, domain = value.split("@")
            if local.endswith("."):
                raise ValueError
            state["panel_email"] = f"{local}@{ssl_domain(domain)}"
        except ValueError:
            await message.reply_text("یک آدرس ایمیل معتبر بفرست.")
            return
        state["panel_install_step"] = "confirm"
        nonce = state["panel_install_nonce"] = secrets.token_hex(8)
        host, port = state["address"]
        await message.reply_text(
            f"پنل روی {server_label(host, port, state['username'])} نصب شود؟\n"
            f"ساب‌دامنه: {state['panel_domain']}\nایمیل گواهی: {state['panel_email']}\n"
            "DNS ساب‌دامنه باید به سرور اشاره کند. پورت ۸۰ برای صدور گواهی و ۸۰۰۰ برای پنل باید از اینترنت در دسترس باشند. "
            "ادامه به معنی پذیرش شرایط Let’s Encrypt است.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ تأیید نصب", callback_data=f"pg:install:confirm:{nonce}"),
            ]]),
        )
    else:
        await message.reply_text("برای شروع نصب، دکمهٔ تأیید را بزن.")


async def panel_install_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    state = context.user_data
    if query.data == "pg:install":
        clear(context)
        state["action"] = "panel_install"
        await show_servers(update, context)
        return
    if (state.get("panel_install_step") != "confirm"
            or query.data.rsplit(":", 1)[1] != state.get("panel_install_nonce")):
        await query.message.reply_text("این درخواست نصب منقضی شده است.", reply_markup=panel_menu())
        return
    if state.get("new_panel_server"):
        state["panel_install_step"] = "connect"
        state.pop("panel_install_nonce")
        return await ask_password(query.message, state, private_owner(update))
    row = ADMIN_DB.execute(
        "SELECT host, port, username, secret FROM servers WHERE user_id = ? AND id = ?",
        (update.effective_user.id, state["saved_server_id"]),
    ).fetchone()
    if not row or row[:3] != (*state["address"], state["username"]):
        clear(context)
        await query.message.reply_text("سرور انتخاب‌شده تغییر کرده است. دوباره انتخابش کن.", reply_markup=panel_menu())
        return
    state["panel_install_step"] = "connect"
    await login_saved_server(update, context, row[3])


async def panel_credentials_text(update, context):
    message = update.message
    values = message.text.strip().splitlines()
    await delete_secret_message(message)
    try:
        if len(values) not in (2, 3) or not all(line.strip() for line in values):
            raise pasarguard.PanelError("آدرس و توکن را در دو خط یا آدرس، نام کاربری و رمز را در سه خط بفرست.")
        url, *credentials = (line.strip() for line in values)
        async with pasarguard.connect(url, credentials) as panel:
            await panel.cores()
        pasarguard.save_account(ADMIN_DB, SERVER_CIPHER, update.effective_user.id, url.rstrip("/"), credentials)
    except (pasarguard.PanelError, KeyError, TypeError) as error:
        await message.reply_text(str(error) if isinstance(error, pasarguard.PanelError) else "پاسخ API پنل معتبر نبود.")
        return
    clear(context)
    await message.reply_text("اتصال پنل ذخیره شد. حالا اینباند پیش‌فرض را انتخاب کن.", reply_markup=panel_menu())


async def panel_picker(message, state, step, choices, prompt):
    state.update(step=step, choices=choices, prompt=prompt)
    await show_cloud_picker(message, state, 0, prompt, "pgp", "🛡 منوی پاسارگارد", "pg")


async def saved_domain_menu(message, state, uid, page=0):
    accounts = dict(cf_accounts(uid))
    state.update(step="saved_list", choices=[
        (key, f"{name} · {kind} · {accounts.get(account, 'حساب حذف شده')}")
        for key, name, kind, account in saved_domains.entries(ADMIN_DB, uid)])
    await show_cloud_picker(message, state, page, "🌐 دامنه‌های آماده · برای حذف از فهرست انتخاب کن.",
                            "pgd", "🛡 پاسارگارد", "pg",
                            extra_buttons=[[colored_button("➕ افزودن از Cloudflare", "pg:save-domain")]],
                            empty_prompt="هنوز دامنه‌ای ذخیره نکردی. یک رکورد موجود را از کلودفلر انتخاب کن.")


async def saved_domain_records(message, state, uid, search=""):
    records = await cloudflare.records(pg_dns_token(uid, state["cf_id"]), state["zone_id"], search)
    choices = []
    for address in ("0.0.0.0", "::"):
        choices.extend(panel_dns.candidates(records, state["zone"], address))
    state.update(step="saved_records", choices=choices, prompt="ساب‌دامنهٔ موردنظر را ذخیره کن. IP فعلاً تغییر نمی‌کند.")
    await saved_domain_picker(message, state)


async def saved_domain_picker(message, state, page=0):
    await show_cloud_picker(message, state, page, state["prompt"], "pgd", "🌐 دامنه‌های آماده",
                            "pg:domains", search=state["step"] == "saved_records",
                            empty_prompt="رکوردی پیدا نشد. حساب، دامنه یا عبارت جست‌وجو را بررسی کن.")


async def saved_domain_input(update, context):
    query = update.callback_query
    if query:
        await query.answer()
    if not private_admin(update):
        return
    uid, message = update.effective_user.id, update.effective_message
    state = context.user_data.get("pasarguard", {})
    try:
        if not query:
            if state.get("step") == "saved_search":
                await saved_domain_records(message, state, uid, message.text.strip().lower().rstrip("."))
            return
        if query.data in ("pg:domains", "pg:save-domain"):
            clear(context)
            state = context.user_data["pasarguard"] = {}
            if query.data == "pg:domains":
                return await saved_domain_menu(message, state, uid)
            accounts = cf_accounts(uid)
            if not accounts:
                return await message.reply_text("اول حساب کلودفلر را اضافه کن.",
                    reply_markup=InlineKeyboardMarkup([[colored_button("☁️ کلودفلر", "cloudflare")]]))
            state.update(step="saved_account", choices=accounts, prompt="حساب Cloudflare را انتخاب کن.")
            return await saved_domain_picker(message, state)
        _, nonce, action = query.data.split(":", 2)
        step = state.get("step", "")
        if state.get("nonce") != nonce or not step.startswith("saved_"):
            raise pasarguard.PanelError("این دکمه قدیمی است. فهرست دامنه‌ها را دوباره باز کن.")
        if step == "saved_remove" and action == "confirm":
            with ADMIN_DB:
                ADMIN_DB.execute("DELETE FROM pg_saved_domains WHERE user_id=? AND id=?", (uid,state["remove_id"]))
            return await saved_domain_menu(message, state, uid)
        if action == "search" and step == "saved_records":
            state["step"] = "saved_search"
            return await message.reply_text("بخشی از نام ساب‌دامنه را بفرست.")
        if action.startswith("page:"):
            page = int(action.split(":")[1])
            if step == "saved_list":
                return await saved_domain_menu(message, state, uid, page)
            return await saved_domain_picker(message, state, page)
        if not action.startswith("pick:"):
            return
        value, label = state["choices"][int(action.split(":")[1])]
        if step == "saved_list":
            _, _, _, name, kind = saved_domains.get(ADMIN_DB, uid, value)
            state.update(step="saved_remove", remove_id=value)
            markup = nonce_keyboard(state, [[("تأیید حذف از فهرست", "confirm")]], "pgd")
            return await message.reply_text(f"{name} · {kind}\nفقط از فهرست حذف شود؟ رکورد کلودفلر باقی می‌ماند.",
                reply_markup=InlineKeyboardMarkup([*markup.inline_keyboard,[colored_button("لغو", "pg:domains")]]))
        if step == "saved_account":
            zones = await cloudflare.zones(pg_dns_token(uid, value))
            state.update(step="saved_zone", cf_id=value, choices=[(z["id"],z["name"]) for z in zones],
                         prompt="دامنه را انتخاب کن.")
            return await saved_domain_picker(message, state)
        if step == "saved_zone":
            state.update(zone_id=value, zone=label)
            return await saved_domain_records(message, state, uid)
        if step == "saved_records":
            saved_domains.save(ADMIN_DB, uid, state["cf_id"], state["zone_id"], value)
            await message.reply_text(f"✅ {value['name']} ذخیره شد. DNS تغییر نکرد.")
            return await saved_domain_menu(message, state, uid)
    except (cloudflare.APIError, InvalidToken, pasarguard.PanelError, ValueError, KeyError, IndexError, TypeError) as exc:
        await message.reply_text(str(exc) if isinstance(exc, pasarguard.PanelError) else
                                 "خواندن دامنه‌ها ناموفق بود. دسترسی حساب کلودفلر را بررسی کن.",
                                 reply_markup=panel_menu())


async def choose_config_address(message, state, uid, draft, domain):
    ticket = state["ticket"]
    ip = draft["node"]["address"]
    draft.pop("confirm_nonce", None)
    draft.pop("host_address", None)
    pasarguard.update_install(ADMIN_DB, SERVER_CIPHER, uid, ticket, draft)
    state.update(step="config_address", config_domain=domain)
    markup = nonce_keyboard(state, [[(f"🌐 دامنه · {domain}"[:64], "domain")],
                                    [(f"📍 IP · {ip}", "ip")]], "pgdns")
    note = (f"پس از تأیید نهایی، {domain} در هر دو حالت به {ip} اشاره می‌کند."
            if draft.get("dns") else "DNS دامنهٔ دستی تغییر نمی‌کند.")
    await message.reply_text(f"کانفیگ کاربران در پاسارگارد با چه آدرسی ساخته شود؟\n{note}",
        reply_markup=InlineKeyboardMarkup([*markup.inline_keyboard,
            [InlineKeyboardButton("بازگشت به انتخاب آدرس", callback_data=f"pg:address:{ticket}")]]))


async def pg_dns_list(message, state, page=0):
    state.update(page=page)
    await show_cloud_picker(
        message, state, page, state["prompt"], "pgdns", "⬅️ انتخاب آدرس Host",
        f"pg:address:{state['ticket']}", search=state["step"] == "dns_records",
        empty_prompt="گزینه‌ای پیدا نشد. حساب، دامنه یا عبارت جست‌وجو را بررسی کن.",
    )


def pg_dns_token(uid, account):
    token = cf_token(uid, account)
    if not token:
        raise pasarguard.PanelError("اتصال Cloudflare در دسترس نیست.")
    return token


async def pg_dns_records(message, state, uid, search=""):
    token = pg_dns_token(uid, state["cf_id"])
    records = await cloudflare.records(token, state["zone_id"], search)
    state.update(step="dns_records", prompt=f"ساب‌دامنهٔ {state['kind']} را برای جایگزینی انتخاب کن.",
                 choices=panel_dns.candidates(records, state["zone"], state["ip"]))
    await pg_dns_list(message, state)


async def pg_dns_input(update, context):
    uid = update.effective_user.id
    state = context.user_data.get("pasarguard", {})
    message = update.effective_message
    query = update.callback_query
    if query:
        await query.answer()
    if not private_admin(update):
        return
    try:
        ticket = state["ticket"]
        draft = pasarguard.load_install(ADMIN_DB, SERVER_CIPHER, uid, ticket)
        url, _, core, inbound = pasarguard.account(ADMIN_DB, SERVER_CIPHER, uid)
        if draft.get("started") or draft.get("completed") or draft.get("target") != [url, core, inbound]:
            raise pasarguard.PanelError("تنظیمات نود یا پنل تغییر کرده است.")
        if not query:
            if state["step"] == "dns_search":
                await pg_dns_records(message, state, uid, message.text.strip().lower().rstrip("."))
            return
        _, nonce, action = query.data.split(":", 2)
        if nonce != state.get("nonce"):
            raise pasarguard.PanelError("دکمه قدیمی است. از آخرین پیام انتخاب کن.")
        if action in ("domain", "ip") and state["step"] == "config_address":
            domain = state["config_domain"]
            if draft.get("dns") and draft["dns"]["name"] != domain:
                raise pasarguard.PanelError("انتخاب دامنه تغییر کرده. دوباره آدرس را انتخاب کن.")
            draft["host_address"] = domain if action == "domain" else draft["node"]["address"]
            clear(context)
            return await show_panel_host_confirmation(message, uid, ticket, draft, inbound)
        if action.startswith("savedpage:") and state["step"] == "host_address":
            return await ask_panel_host_address(message, state, uid, ticket, draft, int(action.split(":")[1]))
        if action.startswith("saved:") and state["step"] == "host_address":
            entry = saved_domains.get(ADMIN_DB, uid, int(action.split(":")[1]))
            account = entry[0]
            token = pg_dns_token(uid, account)
            draft["dns"] = await saved_domains.resolve(entry, token, dict(cf_accounts(uid))[account],
                                                       draft["node"]["address"])
            return await choose_config_address(message, state, uid, draft, draft["dns"]["name"])
        if action in ("new", "replace") and state["step"] == "host_address":
            choices = cf_accounts(uid)
            if not choices:
                await message.reply_text("اول از بخش Cloudflare یک حساب اضافه کن.",
                    reply_markup=InlineKeyboardMarkup([[colored_button("☁️ اتصال Cloudflare", "cloudflare")]]))
                return
            ip = str(ip_address(draft["node"]["address"]))
            state.update(step="dns_account", mode=action, choices=choices, ip=ip, kind=panel_dns.kind(ip),
                         prompt="حساب Cloudflare را انتخاب کن.")
            await pg_dns_list(message, state)
            return
        if action.startswith("page:"):
            await pg_dns_list(message, state, int(action.split(":")[1]))
            return
        if action == "search" and state["step"] == "dns_records":
            state["step"] = "dns_search"
            await message.reply_text("بخشی از نام ساب‌دامنه را بفرست. مثلاً web یا web583")
            return
        if not action.startswith("pick:"):
            return
        value, label = state["choices"][int(action.split(":")[1])]
        if state["step"] == "dns_account":
            zones = await cloudflare.zones(pg_dns_token(uid, value))
            state.update(step="dns_zone", cf_id=value, cf_name=label, prompt="دامنه را انتخاب کن.",
                         choices=[(z["id"], z["name"]) for z in zones])
            await pg_dns_list(message, state)
            return
        if state["step"] == "dns_zone":
            state.update(zone_id=value, zone=label)
            if state["mode"] == "replace":
                await pg_dns_records(message, state, uid)
                return
            records = await cloudflare.records(pg_dns_token(uid, state["cf_id"]), value, "web")
            selected = {"name": panel_dns.available_name(label, records)}
        elif state["step"] == "dns_records":
            selected = value
        else:
            return
        draft["dns"] = dict(selected, account=state["cf_id"], account_name=state["cf_name"],
                            zone_id=state["zone_id"])
        await choose_config_address(message, state, uid, draft, selected["name"])
    except (cloudflare.APIError, InvalidToken, pasarguard.PanelError, ValueError, KeyError, IndexError, TypeError) as exc:
        await message.reply_text(str(exc) if isinstance(exc, pasarguard.PanelError) else
                                 "انتخاب Cloudflare ناموفق بود. دسترسی خواندن دامنه و DNS و اعتبار مرحله را بررسی کن.")


async def show_panel_host_confirmation(message, user_id, ticket, draft, inbound):
    nonce = draft["confirm_nonce"] = secrets.token_hex(8)
    pasarguard.update_install(ADMIN_DB, SERVER_CIPHER, user_id, ticket, draft)
    summary = ""
    if plan := draft.get("dns"):
        mode = ("تعویض IP از " + plan["old"] + " با حفظ تنظیمات رکورد" if plan.get("id")
                else "ساخت رکورد جدید با پروکسی خاموش")
        summary = f"☁️ {plan['account_name']} · {plan['name']} · {mode}\nIP مقصد: {draft['node']['address']}\n"
    rows = [[InlineKeyboardButton("✅ ثبت DNS، نود و Host" if summary else "✅ ثبت نود و Host", callback_data=f"pg:confirm:{ticket}:{nonce}")]]
    if not draft.get("started"):
        rows.append([
            InlineKeyboardButton("✏️ تغییر اسم", callback_data=f"pg:rename:{ticket}"),
            InlineKeyboardButton("🌐 تغییر آدرس", callback_data=f"pg:address:{ticket}"),
        ])
    await message.reply_text(
        f"نود: {draft['node']['address']}\n"
        "وضعیت‌های Host جدید · Active و On Hold\n"
        f"نام Host: {draft['remark']}\nآدرس Host: {draft['host_address']}\n"
        f"اینباند: {inbound}\n{summary}ثبت شود؟",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def show_host_templates(message, state, uid, page=0):
    picking = state["step"] == "host_name"
    entries = host_templates.page(ADMIN_DB, uid, page)
    verb = "pick" if picking else "manage"
    rows = []
    for row_id, sample, last in entries[:8]:
        label = sample
        if picking:
            try:
                label = host_templates.generate(sample, last, ())[0]
            except pasarguard.PanelError:
                label = "⚠️ " + sample
        rows.append([(label[:64], f"{verb}:{row_id}")])
    pages = []
    if page:
        pages.append(("قبلی", f"page:{page-1}"))
    if len(entries) > 8:
        pages.append(("بعدی", f"page:{page+1}"))
    if pages:
        rows.append(pages)
    if picking:
        text = "اسم Host را دستی بفرست یا یک قالب انتخاب کن. شمارهٔ پیشنهادی بعد از بررسی نام‌های پنل به‌روز می‌شود."
        if not entries:
            text += "\nبرای ذخیرهٔ قالب به «پاسارگارد ← قالب‌های نام Host» برو."
    else:
        text = "🏷 قالب‌های نام Host\nبرای ویرایش یا حذف، یک قالب را انتخاب کن."
        rows.append([("➕ قالب جدید", "add")])
    buttons = nonce_keyboard(state, rows, "pgt").inline_keyboard if rows else ()
    await message.reply_text(text, reply_markup=InlineKeyboardMarkup([
        *buttons, [InlineKeyboardButton("🛡 پاسارگارد", callback_data="pg")],
    ]))


async def host_template_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    uid, message = update.effective_user.id, query.message
    if query.data == "pg:templates":
        clear(context)
        state = context.user_data["pasarguard"] = {"step": "templates"}
        return await show_host_templates(message, state, uid)
    state = context.user_data.get("pasarguard", {})
    _, nonce, verb, *args = query.data.split(":")
    picking = state.get("step") == "host_name"
    if (state.get("nonce") != nonce or state.get("step") not in ("templates", "host_name")
            or (verb != "page" and picking != (verb == "pick"))):
        return await message.reply_text("این دکمه قدیمی است. فهرست را دوباره باز کن.")
    try:
        if verb == "page":
            return await show_host_templates(message, state, uid, int(args[0]))
        row_id = int(args[0]) if args else None
        if row_id is not None:
            sample, last = host_templates.get(ADMIN_DB, uid, row_id)
        if picking:
            url, credentials, core, inbound = pasarguard.account(ADMIN_DB, SERVER_CIPHER, uid)
            ticket = state["ticket"]
            draft = pasarguard.load_install(ADMIN_DB, SERVER_CIPHER, uid, ticket)
            if draft.get("started") or draft.get("completed") or draft.get("target") != [url, core, inbound]:
                raise pasarguard.PanelError("مقصد یا وضعیت ثبت تغییر کرده. دوباره از ثبت نود وارد شو.")
            async with pasarguard.connect(url, credentials) as panel:
                name, number = host_templates.generate(sample, last, await panel.hosts())
            draft.update(remark=name, host_template=[row_id, sample, number])
            return await ask_panel_host_address(message, state, uid, ticket, draft)
        if verb == "manage":
            return await message.reply_text(f"{sample}\nآخرین شمارهٔ ذخیره‌شده · {last}",
                reply_markup=nonce_keyboard(state, [[("✏️ ویرایش", f"edit:{row_id}"),
                                                     ("🗑 حذف", f"delete:{row_id}")],
                                                    [("بازگشت", "page:0")]], "pgt"))
        if verb == "delete":
            return await message.reply_text(f"قالب {sample} حذف شود؟ هاست‌های پنل باقی می‌مانند.",
                reply_markup=nonce_keyboard(state, [[("تأیید حذف", f"confirm:{row_id}"), ("لغو", "page:0")]], "pgt"))
        if verb == "confirm":
            with ADMIN_DB:
                ADMIN_DB.execute("DELETE FROM pg_host_templates WHERE user_id=? AND id=?", (uid, row_id))
            return await show_host_templates(message, state, uid)
        if verb in ("edit", "add"):
            state.update(step="template_input", template_id=row_id)
            return await message.reply_text(
                (f"قالب فعلی · {sample}\n" if row_id else "") +
                "نمونهٔ کامل با آخرین شماره را بفرست. مثلاً 🇺🇸 ┃ US-14┊ Gemini\n"
                "فقط اولین عدد بعد از خط تیره زیاد می‌شود. برای شروع از ۱ به‌جای عدد {n} بگذار. "
                "اگر شمارهٔ بزرگ‌تری در پنل باشد، از آن ادامه می‌دهم.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("لغو", callback_data="pg:templates")]]))
    except (pasarguard.PanelError, InvalidToken, KeyError, TypeError, IndexError) as exc:
        await message.reply_text(str(exc) if isinstance(exc, pasarguard.PanelError) else "اطلاعات پنل خوانده نشد.")


async def host_template_text(update, context):
    state = context.user_data["pasarguard"]
    uid = update.effective_user.id
    try:
        host_templates.save(ADMIN_DB, uid, update.message.text, state["template_id"])
    except pasarguard.PanelError as exc:
        return await update.message.reply_text(str(exc))
    state.update(step="templates")
    await show_host_templates(update.message, state, uid)


async def ask_panel_host_address(message, state, user_id, ticket, draft, page=0):
    draft.pop("dns", None)
    draft.pop("host_address", None)
    draft.pop("confirm_nonce", None)
    pasarguard.update_install(ADMIN_DB, SERVER_CIPHER, user_id, ticket, draft)
    state.update(step="host_address", ticket=ticket)
    ip = draft["node"]["address"]
    entries = saved_domains.entries(ADMIN_DB, user_id, panel_dns.kind(ip))
    accounts = dict(cf_accounts(user_id))
    rows = [[(f"🌐 {name} · {accounts.get(account, 'حذف شده')}"[:64], f"saved:{key}")]
            for key, name, _, account in entries[page*8:page*8+8]]
    pages = []
    if page:
        pages.append(("قبلی", f"savedpage:{page-1}"))
    if len(entries) > (page+1)*8:
        pages.append(("بعدی", f"savedpage:{page+1}"))
    if pages:
        rows.append(pages)
    buttons = nonce_keyboard(state, [
        *rows,
        [("☁️ ساخت ساب‌دامنهٔ Cloudflare", "new")],
        [("🔄 جایگزینی IP ساب‌دامنه", "replace")],
    ], "pgdns")
    await message.reply_text(
        f"نام Host · {draft['remark']}\nبرای تغییر DNS، یک دامنه انتخاب کن. برای تونل، IP یا دامنه را دستی بفرست. ورودی دستی DNS را تغییر نمی‌دهد.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(f"📍 IP مستقیم بدون تغییر DNS ({ip})", callback_data=f"pg:nodeip:{ticket}")],
            *buttons.inline_keyboard,
        ]),
    )


def parse_panel_host_address(value):
    if "%" in value:
        raise ValueError
    try:
        return str(ip_address(value))
    except ValueError:
        return ssl_domain(value)


async def panel_host_text(update, context):
    state = context.user_data["pasarguard"]
    user_id = update.effective_user.id
    message = update.message
    value = message.text.strip()
    entering_name = state["step"] == "host_name"
    if entering_name:
        if not 1 <= len(value) <= 256 or any(ord(char) < 32 or ord(char) == 127 for char in value):
            await message.reply_text("اسم Host را در یک خط، حداکثر ۲۵۶ کاراکتر بفرست. مثلاً 🇩🇪 آلمان ۱")
            return
    else:
        try:
            value = parse_panel_host_address(value)
        except ValueError:
            await message.reply_text("یک IPv4، IPv6 یا ساب‌دامنه بفرست. مثلاً tunnel.example.com")
            return
    try:
        ticket = state["ticket"]
        draft = pasarguard.load_install(ADMIN_DB, SERVER_CIPHER, user_id, ticket)
        url, _, core_id, inbound = pasarguard.account(ADMIN_DB, SERVER_CIPHER, user_id)
        if draft.get("completed") or draft.get("started") or draft.get("target") != [url, core_id, inbound]:
            raise pasarguard.PanelError("این مرحله دیگر فعال نیست. دوباره دکمهٔ اضافه‌کردن به پنل را بزن.")
        if entering_name:
            draft.pop("host_template", None)
            draft["remark"] = value
            draft.pop("host_address", None)
            await ask_panel_host_address(message, state, user_id, ticket, draft)
        else:
            draft.pop("dns", None)
            try:
                ip_address(value)
            except ValueError:
                return await choose_config_address(message, state, user_id, draft, value)
            draft["host_address"] = value
            clear(context)
            await show_panel_host_confirmation(message, user_id, ticket, draft, inbound)
    except (pasarguard.PanelError, InvalidToken) as error:
        clear(context)
        await message.reply_text(
            str(error) if isinstance(error, pasarguard.PanelError) else "اطلاعات ثبت نود خوانده نشد.",
            reply_markup=panel_menu(),
        )


def panel_usage_size(total):
    if total >= 1024 ** 3:
        return f"{total / 1024 ** 3:.2f} GiB"
    if total >= 1024 ** 2:
        return f"{total / 1024 ** 2:.2f} MiB"
    return f"{total / 1024:.1f} KiB" if total >= 1024 else f"{total} B"


PANEL_USAGE_HOURS = {1: "۱", 3: "۳", 6: "۶", 24: "۲۴"}


def panel_usage_period_keyboard(nonce, *, for_ip=True):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{label} ساعت", callback_data=f"pg:usage-window:{nonce}:{hours}")
         for hours, label in PANEL_USAGE_HOURS.items()],
        ([InlineKeyboardButton("🔎 IP دیگر", callback_data="pg:usage-ip")] if for_ip else [])
        + [InlineKeyboardButton("⬅️ پاسارگارد", callback_data="pg")],
    ])


async def panel_ip_usage_text(update, context):
    message = update.message
    value = message.text.strip()
    try:
        if "%" in value:
            raise ValueError()
        address = ip_address(value)
    except ValueError:
        await message.reply_text("یک IPv4 یا IPv6 معتبر و بدون پورت بفرست.")
        return
    await ask_panel_ip_usage_window(message, context, address)


async def ask_panel_ip_usage_window(message, context, address):
    nonce = secrets.token_hex(8)
    context.user_data["pasarguard"] = {"step": "usage_window", "usage_address": str(address), "usage_nonce": nonce}
    await message.reply_text(f"بازهٔ مصرف {address} رو انتخاب کن.",
                             reply_markup=panel_usage_period_keyboard(nonce))


async def show_panel_ip_usage(message, user_id, address, hours, nonce):
    markup = panel_usage_period_keyboard(nonce)
    try:
        url, credentials, _, _ = pasarguard.account(ADMIN_DB, SERVER_CIPHER, user_id)
        async with pasarguard.connect(url, credentials) as panel:
            result = await panel.recent_ip_usage(address, hours)
        if result is None:
            await message.reply_text(f"نود وصل نیست. آدرس {address} در فهرست نودهای پنل پیدا نشد.",
                                     reply_markup=markup)
            return
        start, end, rows = result
        tehran = ZoneInfo("Asia/Tehran")
        period = " تا ".join(moment.astimezone(tehran).strftime("%m-%d %H:%M") for moment in (start, end))
        heading = f"📊 مصرف {PANEL_USAGE_HOURS[hours]} ساعتهٔ {address}\n{period} به وقت تهران"
        for index in range(0, len(rows), 8):
            lines = [heading]
            for node, totals in rows[index:index + 8]:
                status = PANEL_DISCONNECTED_STATES.get(node.get("status"), node.get("status") or "—")
                if node.get("status") == "connected":
                    status = "وصل"
                lines.append(f"{node['name'][:120]} · {status}")
                if totals is None:
                    lines.append("در این بازه آماری ثبت نشده.")
                else:
                    uplink, downlink = totals
                    lines.append(f"آپلود: {panel_usage_size(uplink)} · دانلود: {panel_usage_size(downlink)}"
                                 f"\nمجموع: {panel_usage_size(uplink + downlink)}")
            await message.reply_text("\n".join(lines), reply_markup=markup)
    except (pasarguard.PanelError, InvalidToken, KeyError, TypeError) as error:
        await message.reply_text(str(error) if isinstance(error, pasarguard.PanelError)
                                 else "خواندن اطلاعات پنل ناموفق بود.", reply_markup=markup)


async def show_panel_node_usage(message, panel, *, highest, hours, nonce):
    start, end, rows, missing = await panel.recent_node_usage(hours)
    tehran = ZoneInfo("Asia/Tehran")
    title = "📈 پرمصرف‌ترین نودها" if highest else "📉 کم‌مصرف‌ترین نودها"
    period = " تا ".join(moment.astimezone(tehran).strftime("%m-%d %H:%M") for moment in (start, end))
    lines = [f"{title} در {PANEL_USAGE_HOURS[hours]} ساعت گذشته", f"{period} به وقت تهران", ""]
    ordered = sorted(rows, key=lambda row: (-row[2] if highest else row[2], row[0].casefold(), row[1]))
    for index, (name, address, total) in enumerate(ordered[:5], 1):
        lines.append(f"{index}. {name[:120]} · {address[:253]}\n   {panel_usage_size(total)}")
    if not rows:
        lines.append("در این بازه آماری برای نودهای فعلی ثبت نشده است.")
    if missing:
        lines.append(f"نودهای بدون آمار در این بازه: {missing}")
    await message.reply_text("\n".join(lines), reply_markup=panel_usage_period_keyboard(nonce, for_ip=False))


PANEL_DISCONNECTED_STATES = {
    "error": "خطای اتصال",
    "disabled": "غیرفعال",
    "disconnected": "قطع",
    "offline": "آفلاین",
}


PANEL_BULK_DELETE_STATES = PANEL_DISCONNECTED_STATES.keys() - {"disabled"}


async def temporary_reply(message, text, **kwargs):
    sent = await message.reply_text(text, **kwargs)
    if sent.chat.type == "private":
        temporary_messages.schedule(ADMIN_DB, sent)


async def cleanup_messages_job(context):
    await temporary_messages.cleanup(ADMIN_DB, context.bot)


async def show_disconnected_nodes(message, state, panel, page=0):
    nodes = [node for node in await panel.nodes() if node["status"] in PANEL_DISCONNECTED_STATES]
    nodes.sort(key=lambda node: (node["name"].casefold(), node["id"]))
    size = 5
    page = min(page, max(0, (len(nodes) - 1) // size))
    offset = page * size
    nonce = secrets.token_hex(8)
    for key in ("replace_source", "replace_choices", "replace_target", "replace_ids", "confirm_id", "bulk_delete"):
        state.pop(key, None)
    state.update(nonce=nonce, page=page, visible={
        node["id"]: (node["name"], node["address"]) for node in nodes[offset:offset + size]
    })
    visible = nodes[offset:offset + size]
    networks = await host_checks.node_networks([node["address"] for node in visible])
    for node in visible:
        node_id = node["id"]
        await temporary_reply(message,
            f"{node['name'][:256]}\nآدرس: {node['address'][:256]}\n"
            f"🏢 دیتاسنتر / شبکهٔ IP: {networks[node['address']]}\n"
            f"وضعیت: {PANEL_DISCONNECTED_STATES[node['status']]}",
            reply_markup=InlineKeyboardMarkup([[
                colored_button("🔄 اتصال مجدد", f"pn:{nonce}:reconnect:{node_id}"),
                colored_button("🗑 حذف نود", f"pn:{nonce}:delete:{node_id}", "danger"),
            ], [colored_button("🔁 جایگزینی هاست", f"pn:{nonce}:replace:{node_id}")]]),
        )
    controls = []
    if page:
        controls.append(InlineKeyboardButton("⬅️ صفحهٔ قبل", callback_data=f"pn:{nonce}:page:{page - 1}"))
    if offset + size < len(nodes):
        controls.append(InlineKeyboardButton("صفحهٔ بعد ➡️", callback_data=f"pn:{nonce}:page:{page + 1}"))
    rows = [controls] if controls else []
    state["bulk_candidates"] = {
        node["id"]: (node["name"], node["address"])
        for node in nodes if node["status"] in PANEL_BULK_DELETE_STATES
    }
    if state["bulk_candidates"]:
        rows.append([colored_button(
            f"🗑 حذف دسته‌جمعی ({len(state['bulk_candidates'])})",
            f"pn:{nonce}:bulk:0", "danger",
        )])
    rows.append([InlineKeyboardButton("🔄 تازه‌سازی", callback_data=f"pn:{nonce}:page:{page}"),
                 InlineKeyboardButton("🛡 پاسارگارد", callback_data="pg")])
    text = f"نودهای قطع یا غیرفعال: {len(nodes)}" if nodes else "نود قطع یا غیرفعالی پیدا نشد."
    await temporary_reply(message, text, reply_markup=InlineKeyboardMarkup(rows))


async def show_host_replacement_nodes(message, state, panel, page=0):
    source_id = state["replace_source"]
    old = state["visible"][source_id][1]
    nodes = sorted(
        (node for node in await panel.nodes()
         if node["status"] == "connected" and node["address"] and node["address"] != old),
        key=lambda node: (node["name"].casefold(), node["id"]),
    )
    size = 8
    page = min(page, max(0, (len(nodes) - 1) // size))
    choices = nodes[page * size:(page + 1) * size]
    nonce = state["nonce"] = secrets.token_hex(8)
    state["replace_choices"] = {node["id"]: node["address"] for node in choices}
    rows = [[InlineKeyboardButton(
        f"{node['name']} · {node['address']}"[:64], callback_data=f"pn:{nonce}:target:{node['id']}",
    )] for node in choices]
    controls = []
    if page:
        controls.append(InlineKeyboardButton("⬅️ قبلی", callback_data=f"pn:{nonce}:targets:{page - 1}"))
    if (page + 1) * size < len(nodes):
        controls.append(InlineKeyboardButton("بعدی ➡️", callback_data=f"pn:{nonce}:targets:{page + 1}"))
    if controls:
        rows.append(controls)
    rows.append([InlineKeyboardButton("⬅️ نودهای قطع", callback_data=f"pn:{nonce}:page:{state['page']}")])
    await message.reply_text(
        f"نود وصل را برای جایگزینی آدرس {old} انتخاب کن." if choices else "نود وصل با آدرس متفاوت پیدا نشد.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def handle_host_replacement(message, state, panel, action, value):
    if action == "targets":
        await show_host_replacement_nodes(message, state, panel, value)
        return
    if action == "target":
        expected = state.get("replace_choices", {}).get(value)
    else:
        selected = state.get("replace_target")
        expected = selected[1] if selected and selected[0] == value else None
    if not expected:
        return
    source_id = state["replace_source"]
    source = await panel.request("GET", f"node/{source_id}")
    target = await panel.request("GET", f"node/{value}")
    old = state["visible"][source_id][1]
    if (source["status"] not in PANEL_DISCONNECTED_STATES or source["address"] != old
            or target["status"] != "connected" or target["address"] != expected or old == expected):
        raise pasarguard.PanelError("آدرس یا وضعیت نودها تغییر کرده است. فهرست را تازه‌سازی کن.")
    hosts = [host for host in await panel.hosts() if old in (host.get("address") or [])]
    ids = {host["id"] for host in hosts}
    if not ids:
        raise pasarguard.PanelError("هاستی با آدرس این نود قطع پیدا نشد.")
    if action == "target":
        nonce = state["nonce"] = secrets.token_hex(8)
        state.update(replace_target=(value, expected), replace_ids=sorted(ids), replace_choices={})
        await message.reply_text(
            f"آدرس {old} در {len(ids)} هاست با {expected} جایگزین شود؟"
            f"\nنود مقصد: {target['name'][:120]}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ تأیید جایگزینی", callback_data=f"pn:{nonce}:apply:{value}"),
                InlineKeyboardButton("انصراف", callback_data=f"pn:{nonce}:targets:0"),
            ]]),
        )
        return
    state.pop("nonce", None)
    if ids != set(state["replace_ids"]):
        raise pasarguard.PanelError("فهرست هاست‌های منطبق تغییر کرده است. دوباره جایگزینی را بررسی کن.")
    updated = 0
    for host_id in sorted(ids):
        try:
            updated += await panel.replace_host_address(host_id, old, expected)
        except pasarguard.PanelError as error:
            await message.reply_text(f"تغییر {updated} از {len(ids)} هاست تأیید شد. {error}")
            break
    else:
        await message.reply_text(f"✅ آدرس {expected} در {updated} از {len(ids)} هاست جایگزین شد.")
    await show_disconnected_nodes(message, state, panel, state["page"])


async def handle_disconnected_bulk_delete(message, state, panel, action):
    if action == "bulk":
        candidates = state.pop("bulk_candidates", {})
        if not candidates:
            return
        nonce = state["nonce"] = secrets.token_hex(8)
        state["bulk_delete"] = candidates
        await message.reply_text(
            f"همهٔ {len(candidates)} نود قطع در تمام صفحه‌ها از پنل پاسارگارد حذف شوند؟"
            "\nنودهایی که دوباره وصل شده‌اند یا غیرفعال‌اند، حفظ می‌شوند.",
            reply_markup=InlineKeyboardMarkup([[
                colored_button("🗑 تأیید حذف دسته‌جمعی", f"pn:{nonce}:bulkconfirm:0", "danger"),
                InlineKeyboardButton("لغو", callback_data=f"pn:{nonce}:page:{state['page']}"),
            ]]),
        )
        return

    candidates = state.pop("bulk_delete", {})
    if not candidates:
        return
    state.pop("nonce", None)
    deleted = skipped = failed = 0
    for node_id, identity in candidates.items():
        try:
            node = await panel.request("GET", f"node/{node_id}")
            if ((node["name"], node["address"]) != identity
                    or node["status"] not in PANEL_BULK_DELETE_STATES):
                skipped += 1
                continue
            await panel.request("DELETE", f"node/{node_id}")
            deleted += 1
        except (pasarguard.PanelError, KeyError, TypeError):
            failed += 1
    await message.reply_text(
        f"حذف‌شده: {deleted}\nکنار گذاشته‌شده به‌دلیل تغییر وضعیت یا مشخصات: {skipped}"
        f"\nحذف تأیید نشد: {failed}",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🔄 فهرست نودهای قطع", callback_data="pg:disconnected"),
        ]]),
    )


async def disconnected_nodes_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    message = query.message
    user_id = update.effective_user.id
    try:
        url, credentials, _, _ = pasarguard.account(ADMIN_DB, SERVER_CIPHER, user_id)
        if query.data == "pg:disconnected":
            clear(context)
            state = context.user_data["panel_disconnected"] = {"url": url}
            async with pasarguard.connect(url, credentials) as panel:
                await show_disconnected_nodes(message, state, panel)
            return
        _, nonce, action, raw_id = query.data.split(":")
        state = context.user_data.get("panel_disconnected", {})
        if nonce != state.get("nonce") or url != state.get("url"):
            raise pasarguard.PanelError("این دکمه قدیمی است. فهرست نودهای قطع را دوباره باز کن.")
        value = int(raw_id)
        async with pasarguard.connect(url, credentials) as panel:
            if action in {"bulk", "bulkconfirm"}:
                if nonce == state.get("nonce"):
                    await handle_disconnected_bulk_delete(message, state, panel, action)
                return
            if action == "page":
                await show_disconnected_nodes(message, state, panel, value)
                return
            if action in {"targets", "target", "apply"}:
                if "replace_source" in state:
                    await handle_host_replacement(message, state, panel, action, value)
                return
            if value not in state["visible"] or (action == "confirm" and value != state.get("confirm_id")):
                return
            node = await panel.request("GET", f"node/{value}")
            if (node["name"], node["address"]) != state["visible"][value] or node["status"] not in PANEL_DISCONNECTED_STATES:
                raise pasarguard.PanelError("وضعیت یا مشخصات نود تغییر کرده است. فهرست را تازه‌سازی کن.")
            if action == "replace":
                state["replace_source"] = value
                await show_host_replacement_nodes(message, state, panel)
                return
            if action == "delete":
                nonce = state["nonce"] = secrets.token_hex(8)
                state["confirm_id"] = value
                await message.reply_text(
                    f"نود «{node['name']}» با آدرس {node['address']} از پنل پاسارگارد حذف شود؟",
                    reply_markup=InlineKeyboardMarkup([[
                        colored_button("🗑 تأیید حذف نود", f"pn:{nonce}:confirm:{value}", "danger"),
                        InlineKeyboardButton("لغو", callback_data=f"pn:{nonce}:page:{state['page']}"),
                    ]]),
                )
                return
            state.pop("nonce", None)
            state.pop("confirm_id", None)
            if action == "confirm":
                await panel.request("DELETE", f"node/{value}")
                result = f"نود «{node['name']}» از پنل حذف شد."
            else:
                await panel.request("POST", f"node/{value}/reconnect")
                result = f"درخواست اتصال مجدد نود «{node['name']}» به پنل ارسال شد."
            await message.reply_text(result, reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔄 فهرست نودهای قطع", callback_data="pg:disconnected"),
            ]]))
    except (pasarguard.PanelError, InvalidToken, KeyError, TypeError) as error:
        await message.reply_text(
            str(error) if isinstance(error, pasarguard.PanelError) else "خواندن اطلاعات پنل ناموفق بود.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔄 فهرست نودهای قطع", callback_data="pg:disconnected"),
                InlineKeyboardButton("🛡 پاسارگارد", callback_data="pg"),
            ]]),
        )


async def panel_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    user_id = update.effective_user.id
    message = query.message
    action = query.data
    if action.startswith("pg:usage-window:"):
        _, _, nonce, raw_hours = action.split(":")
        state = context.user_data.get("pasarguard", {})
        hours = int(raw_hours)
        if state.get("step") != "usage_window" or nonce != state.get("usage_nonce"):
            await message.reply_text("این انتخاب منقضی شده. گزارش مصرف را دوباره از منوی پاسارگارد باز کن.", reply_markup=panel_menu())
            return
        if "usage_address" in state:
            await show_panel_ip_usage(message, user_id, ip_address(state["usage_address"]), hours, nonce)
        else:
            try:
                url, credentials, _, _ = pasarguard.account(ADMIN_DB, SERVER_CIPHER, user_id)
                async with pasarguard.connect(url, credentials) as panel:
                    await show_panel_node_usage(message, panel, highest=state["usage_highest"], hours=hours, nonce=nonce)
            except (pasarguard.PanelError, InvalidToken, KeyError, TypeError) as error:
                await message.reply_text(
                    str(error) if isinstance(error, pasarguard.PanelError) else "خواندن اطلاعات پنل ناموفق بود.",
                    reply_markup=panel_usage_period_keyboard(nonce, for_ip=False),
                )
        return
    if action in {"pg:usage-low", "pg:usage-high"}:
        clear(context)
        nonce = secrets.token_hex(8)
        highest = action == "pg:usage-high"
        context.user_data["pasarguard"] = {"step": "usage_window", "usage_nonce": nonce, "usage_highest": highest}
        title = "پرمصرف‌ترین نودها" if highest else "کم‌مصرف‌ترین نودها"
        await message.reply_text(f"بازهٔ گزارش {title} رو انتخاب کن.",
                                 reply_markup=panel_usage_period_keyboard(nonce, for_ip=False))
        return
    if action == "pg:usage-ip":
        clear(context)
        context.user_data["pasarguard"] = {"step": "usage_ip"}
        await message.reply_text("IP ثبت‌شدهٔ نود را بفرست تا بازهٔ مصرف را انتخاب کنی.",
                                 reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ پاسارگارد", callback_data="pg")]]))
        return
    try:
        if action in ("pg", "pg:key"):
            clear(context)
            if action == "pg":
                await message.reply_text("پنل پاسارگارد", reply_markup=panel_menu())
            else:
                context.user_data["pasarguard"] = {"step": "credentials"}
                await message.reply_text(
                    "آدرس HTTPS پنل و کلید API یا توکن دسترسی را در دو خط بفرست. "
                    "برای ورود خودکار می‌توانی آدرس، نام کاربری و رمز پنل را در سه خط بفرستی."
                )
            return
        url, credentials, core_id, inbound = pasarguard.account(ADMIN_DB, SERVER_CIPHER, user_id)
        state = context.user_data.get("pasarguard", {})
        if action.startswith("pgp:"):
            _, nonce, selection = action.split(":", 2)
            if nonce != state.get("nonce"):
                raise pasarguard.PanelError("این دکمه قدیمی است. دوباره از منوی پاسارگارد وارد شو.")
            if selection.startswith("page:"):
                await show_cloud_picker(
                    message, state, int(selection.split(":")[1]), state["prompt"], "pgp", "🛡 منوی پاسارگارد", "pg",
                )
                return
        elif not action.startswith("pg:nodeip:"):
            clear(context)
            state = context.user_data["pasarguard"] = {"url": url}
        if action.startswith(("pg:add:", "pg:rename:", "pg:address:", "pg:nodeip:", "pg:confirm:")):
            if not inbound or core_id is None:
                raise pasarguard.PanelError("ابتدا Core و اینباند پیش‌فرض Host را انتخاب کن.")
            _, operation, ticket, *confirmation = action.split(":")
            draft = pasarguard.load_install(ADMIN_DB, SERVER_CIPHER, user_id, ticket)
            node = draft["node"]
            target = [url, core_id, inbound]
            if draft.get("target", target) != target:
                raise pasarguard.PanelError("تنظیمات مقصد این ثبت تغییر کرده است. تنظیمات قبلی را بررسی کن.")
            if draft.get("completed"):
                await message.reply_text(f"نود و Host {draft['remark']} قبلاً ثبت شده‌اند.")
                return
            if operation == "nodeip":
                if state.get("step") != "host_address" or state.get("ticket") != ticket or draft.get("started"):
                    raise pasarguard.PanelError("این دکمه قدیمی است. مرحلهٔ انتخاب آدرس Host را دوباره باز کن.")
                draft.pop("dns", None)
                draft["host_address"] = node["address"]
                clear(context)
                await show_panel_host_confirmation(message, user_id, ticket, draft, inbound)
                return
            if draft.get("started") and not draft.get("host_address"):
                draft["host_address"] = node["address"]
            if operation != "confirm" or not draft.get("remark") or not draft.get("host_address") or not confirmation:
                draft["target"] = target
                if (operation == "rename" or not draft.get("remark")) and not draft.get("started"):
                    draft.pop("confirm_nonce", None)
                    pasarguard.update_install(ADMIN_DB, SERVER_CIPHER, user_id, ticket, draft)
                    state.update(step="host_name", ticket=ticket)
                    await show_host_templates(message, state, user_id)
                elif not draft.get("started") and (operation == "address" or not draft.get("host_address")):
                    await ask_panel_host_address(message, state, user_id, ticket, draft)
                else:
                    await show_panel_host_confirmation(message, user_id, ticket, draft, inbound)
                return
            if confirmation[0] != draft.get("confirm_nonce"):
                raise pasarguard.PanelError("این تأیید قدیمی است. دوباره دکمهٔ اضافه‌کردن به پنل را بزن.")
            async with pasarguard.connect(url, credentials) as panel:
                if inbound not in await panel.inbounds(core_id):
                    raise pasarguard.PanelError("اینباند پیش‌فرض دیگر روی Core انتخابی در دسترس نیست.")
                hosts = await panel.hosts()
                plan, address = draft.get("dns"), draft["host_address"]
                existing = panel_dns.existing_host(hosts, address, inbound) if plan else None
                if existing is None:
                    panel.host_exists(draft["remark"], address, inbound, hosts)
                else:
                    draft["remark"] = existing["remark"]
                if plan:
                    if address not in (plan["name"], node["address"]):
                        raise pasarguard.PanelError("آدرس Host تغییر کرده است. دوباره انتخاب کن.")
                    if any(p.get("zone") == plan["zone_id"] and p.get("domain") == plan["name"]
                           and not p.get("paused") for p in cycle_plans(user_id)):
                        raise pasarguard.PanelError("این دامنه چرخهٔ فعال NanVPS دارد. ابتدا چرخه را متوقف کن.")
                    dns_token = pg_dns_token(user_id, plan["account"])
                    if plan.get("id") and ADMIN_DB.execute(
                        "SELECT 1 FROM dns_rotations WHERE zone_id=? AND record_id=? AND status='active'",
                        (plan["zone_id"], plan["id"]),
                    ).fetchone():
                        raise pasarguard.PanelError("این رکورد برنامهٔ تعویض IP فعال دارد. ابتدا برنامه را متوقف کن.")
                    try:
                        await panel_dns.apply(dns_token, plan, node["address"], preview=True,
                                              retry=bool(draft.get("started")))
                    except (cloudflare.APIError, ValueError):
                        raise pasarguard.PanelError("بررسی رکورد Cloudflare ناموفق بود. دسترسی DNS را بررسی کن.") from None
                await panel.ensure_node(dict(node, core_config_id=core_id))
                retry = bool(draft.get("started"))
                draft["started"] = True
                pasarguard.update_install(ADMIN_DB, SERVER_CIPHER, user_id, ticket, draft)
                if plan:
                    try:
                        rid = await panel_dns.apply(dns_token, plan, node["address"], retry=retry)
                    except (cloudflare.APIError, pasarguard.PanelError, ValueError) as exc:
                        detail = str(exc) if isinstance(exc, pasarguard.PanelError) else "رکورد و مجوز ویرایش DNS را بررسی کن."
                        raise pasarguard.PanelError(
                            f"نود ثبت شد، اما تغییر DNS تأیید نشد. {detail} برای ادامه دوباره ثبت را بزن."
                        ) from None
                    plan.update(id=rid, old=node["address"], proxied=plan.get("proxied", False))
                    pasarguard.update_install(ADMIN_DB, SERVER_CIPHER, user_id, ticket, draft)
                try:
                    if existing is None:
                        await panel.ensure_host(draft["remark"], address, inbound, hosts)
                except pasarguard.PanelError as error:
                    done = "نود و DNS ثبت شدند" if plan else "نود ثبت شد"
                    raise pasarguard.PanelError(
                        f"{done}، اما ثبت Host کامل نشد. {error} برای تلاش دوباره همان دکمهٔ ثبت را بزن."
                    ) from None
            if existing is None:
                with ADMIN_DB:
                    host_templates.complete(ADMIN_DB, user_id, draft)
            draft["completed"] = True
            draft["node"] = {"name": node["name"], "address": node["address"]}
            pasarguard.update_install(ADMIN_DB, SERVER_CIPHER, user_id, ticket, draft)
            result = "از Host موجود استفاده شد" if existing is not None else "Host ثبت شد"
            await message.reply_text(
                f"✅ نود {escape(node['name'])} ثبت شد. {result}.\n{escape(draft['remark'])} · {escape(inbound)}\n"
                f"Host: <code>{escape(address)}</code>"
                + (f"\n☁️ DNS · <code>{escape(plan['name'])}</code> → {escape(node['address'])}" if plan else ""),
                parse_mode="HTML",
            )
            return
        async with pasarguard.connect(url, credentials) as panel:
            if action == "pg:default":
                await panel_picker(message, state, "core", [
                    (core["id"], f"{core['name']} · {core['id']}") for core in await panel.cores()
                ], "Core نودهای جدید را انتخاب کن.")
                return
            if action == "pg:hosts":
                await panel_picker(message, state, "host", [
                    (host["id"], f"{host['remark']} · {host['inbound_tag'] or '—'}") for host in await panel.hosts()
                ], "Host موردنظر را برای تغییر اینباند انتخاب کن.")
                return
            if state["url"] != url:
                raise pasarguard.PanelError("اتصال پنل تغییر کرده است. فهرست را دوباره باز کن.")
            if selection == "confirm":
                if state["step"] != "confirm_host":
                    return
                host_id, tag = state["host_id"], state["tag"]
                host = await panel.request("GET", f"host/{host_id}")
                if host["inbound_tag"] != state["previous_tag"]:
                    raise pasarguard.PanelError("اینباند Host در پنل تغییر کرده است. Host را دوباره انتخاب کن.")
                await panel.request("PUT", f"host/{host_id}", json=dict(host, inbound_tag=tag))
                clear(context)
                await message.reply_text(f"اینباند Host {host['remark']} به {tag} تغییر کرد.", reply_markup=panel_menu())
                return
            index = int(selection.split(":")[1])
            value, _ = state["choices"][index]
            if state["step"] == "core":
                state["core_id"] = value
                await panel_picker(message, state, "default_inbound", [
                    (tag, tag) for tag in await panel.inbounds(value)
                ], "اینباندی را انتخاب کن که Host نودهای جدید روی آن ساخته شود.")
            elif state["step"] == "default_inbound":
                with ADMIN_DB:
                    ADMIN_DB.execute(
                        "UPDATE pasarguard_accounts SET core_id = ?, inbound = ? WHERE user_id = ?",
                        (state["core_id"], value, user_id),
                    )
                clear(context)
                await message.reply_text(
                    f"اینباند پیش‌فرض {value} ذخیره شد. اسم Host هر نود هنگام ثبت ازت پرسیده می‌شود.",
                    reply_markup=panel_menu(),
                )
            elif state["step"] == "host":
                host = await panel.request("GET", f"host/{value}")
                state.update(host_id=value, previous_tag=host["inbound_tag"], host_remark=host["remark"])
                tags = set()
                for core in await panel.cores():
                    tags.update(await panel.inbounds(core["id"]))
                await panel_picker(message, state, "host_inbound", [
                    (tag, tag) for tag in sorted(tags) if tag != host["inbound_tag"]
                ], f"اینباند جدید برای {host['remark']} را انتخاب کن.")
            elif state["step"] == "host_inbound":
                state.update(step="confirm_host", tag=value)
                await message.reply_text(
                    f"اینباند Host {state['host_remark']} به {value} تغییر کند؟",
                    reply_markup=nonce_keyboard(state, [[("✅ تأیید تغییر", "confirm")]], "pgp"),
                )
    except (pasarguard.PanelError, InvalidToken, KeyError, TypeError, IndexError) as error:
        await message.reply_text(
            str(error) if isinstance(error, pasarguard.PanelError) else "خواندن تنظیمات یا پاسخ پنل ناموفق بود.",
            reply_markup=panel_menu(),
        )


def linode_plan_specs(plan):
    cores = plan.get("vcpus")
    memory = plan.get("memory")
    cpu = str(cores) if type(cores) is int and cores > 0 else "—"
    ram = f"{memory / 1024:g}" if type(memory) in (int, float) and memory > 0 else "—"
    return f"{cpu} vCPU · {ram} GB RAM"


def linode_plan_label(plan, region):
    price = linode.price(plan, region)["monthly"]
    suffix = f" · {linode_plan_specs(plan)} · ${price:g}/mo"
    return str(plan.get("label") or plan["id"])[:max(0, 64 - len(suffix))] + suffix


def linode_server_label(instance):
    name = str(instance.get("label") or instance["id"])
    address = cloud_saved.instance_address("linode", instance)
    specs = linode_plan_specs(instance.get("specs") or {})
    status = instance.get("status") or "—"
    suffix = " · " + " · ".join(filter(None, [address, specs, status]))
    if len(suffix) > 56:
        suffix = f" · {address} · {specs}" if address else f" · {specs}"
    if len(suffix) >= 64:
        return f"{address} · {specs.replace(' RAM', '')}"
    return name[:64 - len(suffix)] + suffix


async def show_linode_resize(message, state, token):
    instance = await linode.details(token, state["instance"])
    if instance.get("status") not in {"running", "offline"}:
        await message.reply_text("تا پایدار شدن وضعیت سرور صبر کن و دوباره تلاش کن.")
        return
    specs = instance["specs"]
    region = instance["region"]
    plans = [
        plan for plan in await linode.available_types(region)
        if plan["id"] != instance["type"] and plan["disk"] >= specs["disk"]
        and plan["vcpus"] >= specs["vcpus"] and plan["memory"] >= specs["memory"]
        and (plan["vcpus"] > specs["vcpus"] or plan["memory"] > specs["memory"])
    ]
    plans.sort(key=lambda plan: linode.price(plan, region)["monthly"])
    state.update(
        step="resize", source_type=instance["type"], resize_region=region, source_specs=linode_plan_specs(specs),
        server_choices=state["choices"], choices=[
            (plan, f"{linode_plan_specs(plan)} · ${linode.price(plan, region)['monthly']:g}/mo · {plan['id']}")
            for plan in plans
        ],
    )
    await show_linode_picker(message, state)


async def show_linode_details(message, state, token):
    instance = await linode.details(token, state["instance"])
    if "server_choices" in state:
        state["choices"] = state.pop("server_choices")
    state.update(step="instance", instance_label=str(instance.get("label") or state["instance"])[:120])
    ips = ", ".join(str(ip) for ip in (instance.get("ipv4") or []))
    if instance.get("ipv6"):
        ips = f"{ips}, {instance['ipv6']}" if ips else instance["ipv6"]
    address = cloud_saved.instance_address("linode", instance)
    password = linode_saved_password(state["viewer"], state, address) if "viewer" in state else None
    text = (
        f"سرور: {state['instance_label']}\nوضعیت: {instance.get('status', '—')}\n"
        f"منطقه: {instance.get('region', '—')}\nپلن: {instance.get('type', '—')}\n{linode_plan_specs(instance.get('specs') or {})}"
    )
    text = escape(text) + f"\nIP: <code>{escape(ips or '—')}</code>"
    if password:
        text += f"\n🔑 رمز root ذخیره‌شده در هرمس: <code>{escape(password)}</code>"
    else:
        text += "\nرمز root در هرمس ذخیره نشده یا قابل خواندن نیست."
    await temporary_reply(
        message, text, parse_mode="HTML", protect_content=bool(password),
        reply_markup=datacenter_node_controls(state, linode_keyboard(state, [
            [(label, operation) for operation, label in linode.POWER.items()],
            [("⬆️ ارتقای RAM و CPU", "resize"), ("🗑 حذف سرور", "delete")],
            [("تازه‌سازی وضعیت", "refresh"), ("بازگشت به فهرست", "list")],
        ]), address),
    )


async def linode_button(update, context):
    query = update.callback_query
    if not private_admin(update):
        await query.answer()
        return
    message = query.message
    user_id = update.effective_user.id
    action = query.data
    state = context.user_data.get("linode", {})
    if action.startswith("lp:"):
        _, nonce, action = action.split(":", 2)
        if nonce != state.get("nonce"):
            await query.answer("این منو بسته شده است.")
            return
    else:
        _, _, suffix = action.partition(":")
        action, _, raw_id = suffix.partition(":") if suffix else ("accounts", "", "")
        creating = action in {"new", "creation", "add"}
        if creating:
            clear_for_creation(context, "linode")
        else:
            clear(context)
        state = context.user_data["linode"] = {}
        if action == "details":
            raw_id, instance_id = raw_id.split(":")
            state.update(instance=int(instance_id), choices=[])
        if raw_id:
            state["account_id"] = int(raw_id)
    await query.answer()
    account_id = state.get("account_id")
    if account_id is None and action in {"accounts", "creation", "new", "servers", "key"}:
        await show_linode_accounts(message, user_id, creating=action == "new")
        return
    if action in {"accounts", "creation"}:
        await show_linode_accounts(message, user_id, account_id, creating=action == "creation")
        return
    if action == "add":
        state["step"] = "add_name"
        await message.reply_text("نام حساب جدید Linode را بفرست.")
        return
    accounts = dict(linode_accounts(user_id))
    if account_id not in accounts:
        await show_linode_accounts(message, user_id)
        return
    state["viewer"] = user_id
    if action == "default":
        state["step"] = "default_password"
        existing = linode_default(user_id, account_id)
        rows = [[("🗑 حذف رمز پیش‌فرض", "forget")]] if existing else []
        rows.append([("⬅️ منوی حساب", "account")])
        await message.reply_text(
            f"🔐 {accounts[account_id]} · رمز پیش‌فرض {'تنظیم شده' if existing else 'تنظیم نشده'} است.\n"
            "برای ثبت یا تغییر، رمز قوی ۷ تا ۱۲۸ کاراکتری بفرست. این کار رمز سرورهای موجود را تغییر نمی‌دهد.",
            reply_markup=linode_keyboard(state, rows))
        return
    if action == "forget" and state.get("step") == "default_password":
        with ADMIN_DB:
            ADMIN_DB.execute("DELETE FROM linode_passwords WHERE user_id=? AND account_id=?", (user_id, account_id))
        clear(context)
        await message.reply_text("رمز پیش‌فرض حذف شد.", reply_markup=linode_account_menu(account_id))
        return
    if action.startswith("count:") and state.get("step") == "count":
        await linode_count(message, state, action.split(":")[1])
        return
    if action == "use_default" and state.get("step") == "password":
        password = linode_default(user_id, account_id)
        if not password:
            await message.reply_text("رمز پیش‌فرض موجود نیست. رمز را دستی بفرست.")
            return
        await confirm_linode_creation(message, context, state, password)
        return
    if action == "account":
        clear(context)
        await message.reply_text(f"حساب Linode · {accounts[account_id]}", reply_markup=linode_account_menu(account_id))
        return
    if action == "rename":
        state["step"] = "rename"
        await message.reply_text("نام جدید حساب Linode را بفرست.")
        return
    if action == "key":
        state["step"] = "key"
        await ask_linode_key(message)
        return
    try:
        token = linode_token(user_id, account_id)
    except InvalidToken:
        token = None
    if not token:
        await message.reply_text("توکن این حساب Linode در دسترس نیست.")
        return
    if action == "billing":
        try:
            report = await linode.billing(token)
        except linode.APIError as error:
            if error.status in {401, 403}:
                report = "توکن و مجوز Account: Read Only را در Linode بررسی کن و در صورت نیاز توکن را تعویض کن."
            else:
                report = "دریافت اطلاعات مالی لینود ناموفق بود. دوباره تلاش کن."
        for offset in range(0, len(report), 1800):
            await message.reply_text(
                f"💳 Linode · {accounts[account_id]}\n{report[offset:offset + 1800]}",
                reply_markup=linode_account_menu(account_id),
            )
        return
    try:
        if action == "details":
            await show_linode_details(message, state, token)
            return
        if action in {"new", "servers", "list"}:
            if action == "new":
                rows = await linode.regions()
                state.update(step="region", form={}, choices=[
                    (row["id"], f"{row.get('label') or row['id']} · {row['id']}") for row in rows
                ])
            else:
                rows = await linode.catalog("/linode/instances", token)
                state.update(step="servers", choices=[
                    (row["id"], linode_server_label(row)) for row in rows
                ])
            context.user_data["linode"] = state
            await show_linode_picker(message, state)
            return
        if action.startswith("page:"):
            page = int(action.split(":")[1])
            if page * 8 < len(state["choices"]):
                await show_linode_picker(message, state, page)
            return
        if action.startswith("pick:"):
            await linode_pick(message, state, token, int(action.split(":")[1]),
                              replacing=context.user_data.get("replacement", {}).get("provider") == "linode")
            return
        if action == "refresh":
            await show_linode_details(message, state, token)
            return
        if action == "resize" and state["step"] == "instance":
            await show_linode_resize(message, state, token)
            return
        if action == "delete" and state["step"] == "instance":
            state["step"] = "delete_confirm"
            await message.reply_text(
                f"سرور «{state['instance_label']}» با شناسهٔ {state['instance']} و داده‌های روی آن برای همیشه حذف می‌شوند.",
                reply_markup=linode_keyboard(state, [[("تأیید حذف دائمی", "confirm"), ("انصراف", "refresh")]]),
            )
            return
        if action in linode.POWER and state["step"] == "instance":
            state.update(step="power_confirm", operation=action)
            await message.reply_text(
                f"عملیات «{linode.POWER[action]}» روی «{state['instance_label']}» انجام شود؟",
                reply_markup=linode_keyboard(state, [[("تأیید عملیات", "confirm"), ("انصراف", "refresh")]]),
            )
            return
        if action != "confirm":
            return
        step = state["step"]
        state.pop("nonce", None)
        if step == "create_confirm":
            form = state["form"]
            if await offer_replacement(message, context, user_id, "linode", form, token, account=account_id, image=state["image_label"]):
                return
            clear(context)
            if state.get("count", 1) > 1:
                await create_linode_batch(message, user_id, account_id, token, form, state["count"])
                return
            result = await linode.create(token, form)
            storage = store_created_server(
                user_id, "linode", result["id"], form["region"], form["label"],
                instance=result, password=form["root_pass"], account_id=account_id,
            )
            await message.reply_text(
                f"درخواست ساخت Linode ثبت شد. شناسه: {result.get('id', '—')}. "
                f"\n{storage}",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🖥 جزئیات سرور", callback_data=f"li:details:{account_id}:{result['id']}")],
                    [InlineKeyboardButton("⬅️ منوی حساب لینود", callback_data=f"li:account:{account_id}")],
                ]),
            )
        elif step == "resize_confirm":
            current = await linode.details(token, state["instance"])
            if (current.get("type") != state["source_type"] or current.get("region") != state["resize_region"]
                    or current.get("status") not in {"running", "offline"}):
                await message.reply_text("پلن فعلی یا وضعیت سرور تغییر کرده است. دوباره پلن را انتخاب کن.")
                await show_linode_details(message, state, token)
                return
            await linode.resize(token, state["instance"], state["resize_plan"])
            await message.reply_text(
                "درخواست ارتقای Linode ثبت شد. تکمیل ارتقا را از وضعیت سرور بررسی کن.",
                reply_markup=linode_keyboard(state, [[("تازه‌سازی وضعیت", "refresh")]]),
            )
        elif step == "delete_confirm":
            instance_id = state["instance"]
            clear(context)
            await linode.delete_instance(token, instance_id)
            await message.reply_text(
                f"سرور Linode با شناسهٔ {instance_id} حذف شد.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("سرورهای موجود", callback_data=f"li:servers:{account_id}")],
                ]),
            )
        elif step == "power_confirm":
            await linode.set_power(token, state["instance"], state["operation"])
            await message.reply_text(
                "درخواست تغییر وضعیت ثبت شد.",
                reply_markup=linode_keyboard(state, [[("تازه‌سازی وضعیت", "refresh")]]),
            )
    except linode.APIError as exc:
        if action == "confirm" and (exc.status is None or exc.status >= 500):
            text = "نتیجهٔ درخواست مشخص نیست. پیش از تکرار، وضعیت را در «سرورهای موجود» یا پنل Linode بررسی کن."
        else:
            text = "دریافت اطلاعات یا اجرای درخواست Linode ناموفق بود."
            if exc.status:
                text += f" HTTP {exc.status}"
        await message.reply_text(text)


async def linode_pick(message, state, token, index, *, replacing=False):
    choices = state["choices"]
    if index >= len(choices):
        return
    value = choices[index][0]
    step = state["step"]
    if step == "servers":
        state["instance"] = value
        await show_linode_details(message, state, token)
        return
    if step == "resize":
        state.update(step="resize_confirm", resize_plan=value["id"])
        monthly = linode.price(value, state["resize_region"])["monthly"]
        await message.reply_text(
            f"ارتقای سرور «{state['instance_label']}»\n"
            f"فعلی: {state['source_specs']}\n"
            f"جدید: {linode_plan_specs(value)} · {value['id']}\n"
            f"قیمت پلن جدید: ${monthly:g}/ماه\n"
            "در زمان ارتقا ممکن است اتصال موقتاً قطع شود.",
            reply_markup=linode_keyboard(state, [[("تأیید ارتقا", "confirm"), ("انصراف", "refresh")]]),
        )
        return
    form = state["form"]
    if step == "region":
        plans, images = await linode.region_options(value)
        if not plans or not images:
            await message.reply_text("برای این منطقه پلن یا ایمیج سازگار پیدا نشد. منطقهٔ دیگری را انتخاب کن.")
            return
        form["region"] = value
        state.update(step="image", plans=plans, choices=[(row, str(row.get("label") or row["id"])) for row in images])
        await show_linode_picker(message, state)
        return
    if step == "image":
        form["image"] = value["id"]
        state["image_label"] = str(value.get("label") or value["id"])[:120]
        plans = [row for row in state["plans"] if row.get("disk", 0) >= (value.get("size") or 0)]
        if not plans:
            await message.reply_text("برای این ایمیج پلن سازگار پیدا نشد. ایمیج دیگری انتخاب کن.")
            return
        state.update(step="type", choices=[
            (row, linode_plan_label(row, form["region"]))
            for row in plans
        ])
        await show_linode_picker(message, state)
        return
    form["type"] = value["id"]
    state.update(step="count", plan=value)
    if replacing:
        await linode_count(message, state, "1")
        return
    await message.reply_text(
        f"پلن انتخابی: {linode_plan_specs(value)}\nچند سرور می‌خوای؟ عدد ۱ تا ۲۰ را بفرست یا انتخاب کن.",
        reply_markup=linode_keyboard(state, [[(str(n), f"count:{n}") for n in (1, 2, 3, 5, 10)]]),
    )


async def linode_count(message, state, value):
    if not re.fullmatch(r"\d{1,2}", value) or not 1 <= int(value) <= 20:
        await message.reply_text("تعداد معتبر نیست. عدد صحیح بین ۱ تا ۲۰ بفرست.")
        return
    count = int(value)
    state.update(step="name", count=count)
    state.pop("nonce", None)
    await message.reply_text(
        "نام VPS را بفرست." if count == 1 else
        f"نام پایهٔ {count} سرور را بفرست. مثلاً با web، نام‌ها از web-01 تا web-{count:02d} می‌شوند."
    )


def linode_labels(base, count):
    return [base] if count == 1 else [f"{base}-{i:02d}" for i in range(1, count + 1)]


async def create_linode_batch(message, user_id, account_id, token, form, count):
    labels = linode_labels(form["label"], count)
    results, rows = [], []
    for index, label in enumerate(labels):
        try:
            server = await linode.create(token, dict(form, label=label))
        except linode.APIError as exc:
            if exc.status and 400 <= exc.status < 500 and exc.status != 408:
                results.append(f"❌ {label} · درخواست رد شد (HTTP {exc.status})")
            else:
                results.append(f"⚠️ {label} · نتیجه نامشخص است. قبل از تکرار، فهرست سرورها را بررسی کن.")
            results.append(f"ساخت متوقف شد. ارسال‌نشده: {count-index-1}")
            break
        sid = server["id"]
        storage = store_created_server(user_id, "linode", sid, form["region"], label,
                                       instance=server, password=form["root_pass"], account_id=account_id)
        address = cloud_saved.instance_address("linode", server) or "در انتظار IP"
        results.append(f"✅ {label} · {sid} · {address}\n{storage}")
        rows.append([InlineKeyboardButton(f"🖥 {label}", callback_data=f"li:details:{account_id}:{sid}")])
    rows.append([InlineKeyboardButton("سرورهای موجود", callback_data=f"li:servers:{account_id}")])
    await message.reply_text(
        f"درخواست‌های ثبت‌شده در Linode: {len(rows)-1} از {count}\n" + "\n".join(results),
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def ask_linode_key(message):
    await message.reply_text(
        "Personal Access Token با دسترسی Linodes: Read/Write را بفرست. برای بیلینگ، Account: Read Only را هم فعال کن. "
        "ربات تلاش می‌کند پیام را حذف کند. چت ربات رمزنگاری سرتاسری ندارد."
    )


async def confirm_linode_creation(message, context, state, value):
    form = state["form"]
    form["root_pass"] = value
    price = linode.price(state["plan"], form["region"])
    count = state.get("count", 1)
    labels = linode_labels(form["label"], count)
    state["step"] = "create_confirm"
    button = replacement_confirm_label(context) if count == 1 else f"تأیید هزینه و ساخت {count} سرور"
    await message.reply_text(
        f"تعداد: {count}\nنام‌ها: {', '.join(labels)}\nمنطقه: {form['region']}\nایمیج: {state['image_label']}\n"
        f"پلن: {state['plan'].get('label') or form['type']}\n{linode_plan_specs(state['plan'])}\n"
        f"هر سرور: ${price['hourly']:g}/h · ${price['monthly']:g}/m\n"
        f"مجموع: ${price['hourly']*count:g}/h · ${price['monthly']*count:g}/m (USD)"
        + ("\nهمهٔ سرورها با یک رمز root ساخته می‌شوند." if count > 1 else ""),
        reply_markup=linode_keyboard(state, [[(button, "confirm")]]),
    )


async def linode_text(update, context):
    message = update.message
    state = context.user_data["linode"]
    step = state.get("step")
    value = message.text.strip()
    user_id = update.effective_user.id
    account_id = state.get("account_id")
    if step in {"add_name", "rename"}:
        if not value or len(value) > 48 or not value.isprintable():
            await message.reply_text("نام حساب را در یک خط و با حداکثر ۴۸ کاراکتر بفرست.")
            return
        if any(name.casefold() == value.casefold() and aid != account_id for aid, name in linode_accounts(user_id)):
            await message.reply_text("این نام قبلاً برای حساب دیگری استفاده شده است.")
            return
        if step == "add_name":
            state.update(step="add_key", account_name=value)
            await ask_linode_key(message)
            return
        with ADMIN_DB:
            if account_id == 0:
                ADMIN_DB.execute("UPDATE linode_accounts SET name = ? WHERE user_id = ?", (value, user_id))
            else:
                ADMIN_DB.execute("UPDATE linode_profiles SET name = ? WHERE user_id = ? AND id = ?", (value, user_id, account_id))
        clear(context)
        await message.reply_text(f"نام حساب به «{value}» تغییر کرد.", reply_markup=linode_account_menu(account_id))
    elif step in {"key", "add_key"}:
        await delete_secret_message(message)
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", value):
            await message.reply_text("توکن Linode را در یک خط بفرست.")
            return
        try:
            await linode.verify(value)
        except linode.APIError:
            await message.reply_text("توکن تأیید نشد. توکن و دسترسی Linodes را بررسی کن.")
            return
        encrypted = SERVER_CIPHER.encrypt(value.encode())
        with ADMIN_DB:
            if step == "add_key":
                account_id = ADMIN_DB.execute(
                    "INSERT INTO linode_profiles (user_id, name, token) VALUES (?, ?, ?)",
                    (user_id, state["account_name"], encrypted),
                ).lastrowid
            elif account_id == 0:
                ADMIN_DB.execute("UPDATE linode_accounts SET token = ? WHERE user_id = ?", (encrypted, user_id))
            else:
                ADMIN_DB.execute("UPDATE linode_profiles SET token = ? WHERE user_id = ? AND id = ?", (encrypted, user_id, account_id))
        draft = context.user_data.get("replacement")
        clear_for_creation(context, "linode")
        markup = linode_account_menu(account_id)
        if draft and draft.get("provider") == "linode":
            markup = InlineKeyboardMarkup([[
                InlineKeyboardButton("ادامهٔ تنظیم جایگزینی", callback_data=f"li:new:{account_id}"),
            ]])
        await message.reply_text("توکن Linode تأیید و رمزگذاری شد.", reply_markup=markup)
    elif step == "count":
        await linode_count(message, state, value)
    elif step == "name":
        if state.get("count", 1) > 1 and (len(value) > 61 or value.endswith("-")):
            await message.reply_text("نام پایه حداکثر ۶۱ کاراکتر باشد و با خط تیره تمام نشود.")
            return
        if not re.fullmatch(r"[A-Za-z](?:(?!--|__|\.\.)[A-Za-z0-9_.-]){2,63}", value):
            await message.reply_text("نامی بین ۳ تا ۶۴ کاراکتر بفرست که با حرف انگلیسی شروع شود. خط تیره، نقطه و زیرخطِ تکراری مجاز نیست.")
            return
        state["form"]["label"] = value
        state["step"] = "password"
        keyboard = None
        if linode_default(user_id, account_id):
            keyboard = linode_keyboard(state, [[("🔐 استفاده از رمز پیش‌فرض این حساب", "use_default")]])
        await message.reply_text("رمز root را بفرست (۷ تا ۱۲۸ کاراکتر). رمز پیش‌فرض را در منوی حساب تنظیم کن.",
                                 reply_markup=keyboard)
    elif step in ("password", "default_password"):
        await delete_secret_message(message)
        if not 7 <= len(value) <= 128 or not value.isprintable() or value != message.text:
            await message.reply_text("رمز باید ۷ تا ۱۲۸ کاراکتر و بدون فاصله در ابتدا و انتها باشد.")
            return
        if step == "default_password":
            if account_id not in dict(linode_accounts(user_id)):
                clear(context)
                await message.reply_text("حساب پیدا نشد.")
                return
            with ADMIN_DB:
                ADMIN_DB.execute("INSERT OR REPLACE INTO linode_passwords VALUES (?,?,?)",
                                 (user_id, account_id, SERVER_CIPHER.encrypt(value.encode())))
            clear(context)
            await message.reply_text("رمز پیش‌فرض این حساب رمزگذاری و ذخیره شد.", reply_markup=linode_account_menu(account_id))
            return
        await confirm_linode_creation(message, context, state, value)
    else:
        await message.reply_text("از دکمه‌های همین مرحله استفاده کن یا /cancel را بزن.")


HETZNER_CPU_TYPES = {"shared": "CPU اشتراکی (Shared)", "dedicated": "CPU اختصاصی (Dedicated)"}


HETZNER_PROMPTS = {
    "cpu_type": "نوع CPU سرور را انتخاب کن.",
    "accounts": "حساب یا پروژهٔ هتزنر را انتخاب کن.",
    "location": "لوکیشن را انتخاب کن.",
    "type": "پلن را انتخاب کن.",
    "image": "سیستم‌عامل را انتخاب کن.",
    "ssh": "کلید SSH پروژه را انتخاب کن. برای دریافت رمز اولیهٔ root، گزینهٔ بدون کلید را بزن.",
    "floating_location": "موقعیت IP شناور را انتخاب کن.",
    "floating_list": "یک IP شناور را انتخاب کن.",
    "floating_servers": "سرور مقصد را برای اتصال IP شناور انتخاب کن.",
    "servers": "یک VPS هتزنر را انتخاب کن.",
}
HETZNER_OPERATIONS = {
    **hetzner.POWER, "delete": "حذف دائمی", "password": "بازنشانی رمز root",
}


def hetzner_token(user_id, account_id):
    row = ADMIN_DB.execute(
        "SELECT token FROM hetzner_projects WHERE user_id = ? AND id = ?", (user_id, account_id),
    ).fetchone()
    return SERVER_CIPHER.decrypt(row[0]).decode() if row else None


def hetzner_keyboard(state, rows):
    return nonce_keyboard(state, rows, "hp")


async def show_hetzner_picker(message, state, page=0):
    step = state["step"]
    if step == "accounts":
        await show_cloud_picker(message, state, page, HETZNER_PROMPTS[step], "hp", "➕ افزودن حساب", "he:add")
    else:
        prompt = f"حساب: {state['account_name']}\n{HETZNER_PROMPTS[step]}"
        if step in {"image", "ssh"} and state.get("plan_label"):
            prompt = f"پلن انتخابی: {state['plan_label']}\n{prompt}"
        await show_cloud_picker(message, state, page, prompt, "hp", "تغییر حساب", "hetzner")


async def show_hetzner_account(message, state):
    state["step"] = "account"
    await message.reply_text(
        f"حساب هتزنر: {state['account_name']}",
        reply_markup=hetzner_keyboard(state, [
            [("ساخت VPS", "new"), ("سرورهای موجود", "list")],
            [("🌐 IP شناور", "floating"), ("💳 بیلینگ و مصرف", "billing")],
            [("تعویض توکن همین حساب", "replace"), ("تغییر حساب", "accounts")],
        ]),
    )


async def show_hetzner_server(message, state, token):
    server = await hetzner.server_details(token, state["instance"])
    state.update(step="instance", name=str(server.get("name") or state["instance"])[:120])
    net = server.get("public_net") or {}
    addresses = [(net.get(key) or {}).get("ip") for key in ("ipv4", "ipv6")]
    loc = server.get("location") or (server.get("datacenter") or {}).get("location") or {}
    location = hetzner.location_label(loc.get("name"), loc.get("city"))
    plan = hetzner.plan_label(server.get("server_type") or {})
    rows = [[(label, operation) for operation, label in hetzner.POWER.items()]]
    if not (server.get("protection") or {}).get("delete"):
        rows.append([("🗑 حذف سرور", "delete")])
    rows.append([("🔑 بازنشانی رمز root", "password")])
    rows.append([("تازه‌سازی", "refresh"), ("بازگشت به فهرست", "list")])
    await message.reply_text(
        f"حساب: {state['account_name']}\nسرور: {state['name']}\nوضعیت: {server.get('status') or '—'}\n"
        f"لوکیشن: {location or '—'}\nپلن: {plan or '—'}\nIP: {', '.join(ip for ip in addresses if ip) or '—'}"
        + "\n\n" + hetzner.traffic_report([server])
        + ("\nمحافظت در برابر حذف فعال است." if (server.get("protection") or {}).get("delete") else ""),
        reply_markup=datacenter_node_controls(state, hetzner_keyboard(state, rows), cloud_saved.public_address(addresses)),
    )


async def hetzner_floating_menu(message, state):
    state["step"] = "floating_menu"
    await message.reply_text(
        f"🌐 IP شناور · حساب {state['account_name']}",
        reply_markup=hetzner_keyboard(state, [
            [("➕ ساخت IP شناور", "float_new"), ("📋 IPهای شناور موجود", "float_list")],
            [("⬅️ منوی پروژه", "project_menu")],
        ]),
    )


def floating_ip_identity(row):
    return row["id"], row["ip"], row.get("server")


def configure_floating_ip_ssh(row, floating_ip, *, remove=False):
    host, port, username, secret = row
    password, pkey = ssh_auth.decode(SERVER_CIPHER.decrypt(secret) if secret is not None else None)
    client = connect(host, port, username, password, pkey)
    try:
        code, _ = run(client, hetzner_floating_ssh.command(username, floating_ip, remove=remove), timeout=30)
        return code
    finally:
        client.close()


async def configure_hetzner_floating_guest(message, state, token, update, *, remove=False):
    ip_id, target_id = state["floating_ip_id"], state["floating_server_id"]
    floating_ip = await hetzner.floating_ip_details(token, ip_id)
    expected = None if remove else target_id
    if floating_ip.get("server") != expected:
        await message.reply_text("وضعیت اتصال IP در هتزنر تأیید نشد. تنظیم شبکهٔ VPS بررسی نشد.")
        return
    server = await hetzner.server_details(token, target_id)
    networks = hetzner_floating_ssh.primary_networks(server)
    rows = ADMIN_DB.execute(
        "SELECT host, port, username, secret FROM servers WHERE user_id = ? ORDER BY id DESC",
        (update.effective_user.id,),
    ).fetchall()
    matching = False
    for row in rows:
        try:
            address = ip_address(row[0])
        except ValueError:
            continue
        if not any(address in network for network in networks) or (
            row[3] is None and not (private_owner(update) and os.getenv("SSH_KEY_PATH"))
        ):
            continue
        matching = True
        try:
            code = await asyncio.to_thread(configure_floating_ip_ssh, row, floating_ip, remove=remove)
        except (OSError, EOFError, paramiko.SSHException, InvalidToken, UnsupportedAlgorithm, ValueError, TypeError):
            continue
        if remove and code in {0, 78}:
            text = "✅ تنظیم IP شناور از داخل VPS هم پاک شد." if not code else "روی VPS تنظیمی برای این IP از طرف ربات پیدا نشد."
            await message.reply_text(text)
            return
        if code:
            await message.reply_text(hetzner_floating_ssh.ERRORS.get(
                code, "ثبت تنظیم IP داخل VPS کامل نشد. دسترسی sudo و تنظیمات شبکه را بررسی کن.",
            ))
            return
        _, address = hetzner_floating_ssh.guest_address(floating_ip)
        await message.reply_text(f"✅ IP شناور {address} داخل VPS تنظیم شد و بعد از ری‌استارت دوباره اعمال می‌شود.")
        return
    if matching:
        await message.reply_text("اتصال SSH به VPS برقرار نشد. رمز یا کلید ذخیره‌شده را بررسی کن.")
    else:
        await message.reply_text("اتصال SSH ذخیره‌شده برای IP اصلی این VPS پیدا نشد. سرور را با IP اصلی‌اش در «سرورهای من» ذخیره کن.")


async def show_floating_assignment(message, state, result, token, update):
    status = result.get("status")
    remove = state.get("floating_operation") == "detach"
    if status == "success":
        ip = state["floating_identity"][1]
        text = (
            f"✅ IP شناور {ip} از سرور جدا شد و در پروژه باقی ماند."
            if remove else f"✅ IP شناور {ip} به «{state['floating_server_name']}» متصل شد."
        )
    elif status == "error":
        text = "هتزنر گزارش داد عملیات IP شناور ناموفق بود."
    else:
        text = "درخواست ثبت شد. وضعیت را پس از تکمیل بررسی کن."
    buttons = [[("📋 IPهای شناور موجود", "float_list")]]
    if status not in {"success", "error"}:
        state.update(step="floating_assignment_pending", floating_action_id=result["id"])
        buttons.insert(0, [("🔄 وضعیت عملیات", "float_status")])
    else:
        state["step"] = "floating_assignment_result"
    await message.reply_text(text, reply_markup=hetzner_keyboard(state, buttons))
    if status == "success":
        await configure_hetzner_floating_guest(message, state, token, update, remove=remove)


async def finish_floating_action(message, state, result, token, update):
    for _ in range(5):
        if result.get("status") in {"success", "error"}:
            break
        await asyncio.sleep(1)
        try:
            result = await hetzner.action_status(token, result["id"])
        except hetzner.APIError:
            break
    await show_floating_assignment(message, state, result, token, update)


async def hetzner_floating_button(message, state, token, action, update):
    step = state["step"]
    if action == "floating":
        await hetzner_floating_menu(message, state)
    elif action == "float_new":
        state["step"] = "floating_type"
        await message.reply_text(
            "نوع IP شناور را انتخاب کن.",
            reply_markup=hetzner_keyboard(state, [[("IPv4", "float_ipv4"), ("IPv6", "float_ipv6")],
                                                  [("بازگشت", "floating")]]),
        )
    elif action in {"float_ipv4", "float_ipv6"} and step == "floating_type":
        locations = await hetzner.catalog(token, "locations")
        state.update(step="floating_location", floating_type=action.removeprefix("float_"), choices=[
            (row["name"], hetzner.location_label(row["name"], row.get("city"))) for row in locations
        ])
        await show_hetzner_picker(message, state)
    elif action == "float_list":
        rows = await hetzner.catalog(token, "floating_ips")
        state.update(step="floating_list", choices=[
            (row["id"], f"{row['ip']} · {row['type']}") for row in rows
        ])
        await show_hetzner_picker(message, state)
    elif action == "float_assign" and step == "floating_detail":
        floating_ip, servers, locations = await asyncio.gather(
            hetzner.floating_ip_details(token, state["floating_ip_id"]),
            hetzner.catalog(token, "servers"),
            hetzner.catalog(token, "locations"),
        )
        zones = {row["name"]: row.get("network_zone") for row in locations}
        state.update(step="floating_servers", floating_identity=floating_ip_identity(floating_ip),
                     floating_network_zones=zones, choices=[
            (server["id"], f"{server.get('name') or server['id']} · {server['id']}")
            for server in servers if server["id"] != floating_ip.get("server")
            and hetzner.floating_ip_compatible(floating_ip, server, zones)
        ])
        if not state["choices"]:
            await message.reply_text("سرور سازگار دیگری در این پروژه پیدا نشد.")
            await hetzner_floating_menu(message, state)
            return
        await show_hetzner_picker(message, state)
    elif action.startswith("pick:") and step in {"floating_location", "floating_list", "floating_servers"}:
        index = int(action.split(":")[1])
        if index >= len(state["choices"]):
            return
        value, label = state["choices"][index]
        if step == "floating_servers":
            current = state["floating_identity"][2]
            state.update(step="floating_assign_review", floating_server_id=value, floating_server_name=label)
            note = f"\nIP از سرور {current} به مقصد جدید منتقل می‌شود." if current is not None else ""
            await message.reply_text(
                f"IP شناور {state['floating_identity'][1]} به «{label}» در حساب {state['account_name']} متصل شود؟" + note,
                reply_markup=hetzner_keyboard(state, [[("✅ تأیید اتصال", "confirm"), ("لغو", "float_list")]]),
            )
        elif step == "floating_location":
            state.update(step="floating_create_review", floating_location=value)
            await message.reply_text(
                f"یک IP شناور هزینه‌دار ساخته شود؟\nحساب: {state['account_name']}"
                f"\nنوع: {state['floating_type']}\nموقعیت: {label}",
                reply_markup=hetzner_keyboard(state, [[("✅ تأیید ساخت", "confirm"), ("لغو", "floating")]]),
            )
        else:
            row = await hetzner.floating_ip_details(token, value)
            state.update(step="floating_detail", floating_ip_id=value)
            server = row.get("server")
            attached = f"متصل به سرور {server}" if server is not None else "بدون سرور"
            protected = (row.get("protection") or {}).get("delete")
            buttons = [[("🔗 اتصال به سرور", "float_assign")], [("📋 IPهای موجود", "float_list")]]
            if server is not None:
                buttons.insert(1, [("➖ جدا کردن IP از سرور", "float_detach"), ("⚙️ تنظیم IP داخل VPS", "float_guest")])
            if not protected:
                buttons[0].append(("🗑 حذف IP شناور", "float_delete"))
            await message.reply_text(
                f"حساب: {state['account_name']}\nIP: {row['ip']} · {row['type']}\n{attached}"
                + ("\nمحافظت در برابر حذف فعال است." if protected else ""),
                reply_markup=hetzner_keyboard(state, buttons),
            )
    elif action == "float_delete" and step == "floating_detail":
        row = await hetzner.floating_ip_details(token, state["floating_ip_id"])
        if (row.get("protection") or {}).get("delete"):
            await message.reply_text("محافظت در برابر حذف این IP فعال است.")
            return
        state.update(step="floating_delete_review", floating_identity=floating_ip_identity(row))
        attached = f"\nاین IP به سرور {row['server']} متصل است." if row.get("server") is not None else ""
        await message.reply_text(
            f"IP شناور {row['ip']} از حساب {state['account_name']} برای همیشه حذف شود؟" + attached,
            reply_markup=hetzner_keyboard(state, [[("🗑 تأیید حذف", "confirm"), ("لغو", "float_list")]]),
        )
    elif action == "float_detach" and step == "floating_detail":
        floating_ip = await hetzner.floating_ip_details(token, state["floating_ip_id"])
        target_id = floating_ip.get("server")
        if target_id is None:
            await message.reply_text("این IP همین حالا به سروری متصل نیست.")
            return
        state.update(step="floating_detach_review", floating_server_id=target_id,
                     floating_identity=floating_ip_identity(floating_ip))
        await message.reply_text(
            f"IP شناور {floating_ip['ip']} از سرور {target_id} جدا شود؟ IP در پروژه باقی می‌ماند.",
            reply_markup=hetzner_keyboard(state, [[("✅ تأیید جداسازی", "confirm"), ("لغو", "float_list")]]),
        )
    elif action == "confirm" and step == "floating_detach_review":
        state.pop("nonce", None)
        ip_id = state["floating_ip_id"]
        floating_ip = await hetzner.floating_ip_details(token, ip_id)
        if floating_ip_identity(floating_ip) != state["floating_identity"]:
            await message.reply_text("اتصال IP تغییر کرده است. دوباره از فهرست انتخابش کن.")
            await hetzner_floating_menu(message, state)
            return
        state["floating_operation"] = "detach"
        result = await hetzner.unassign_floating_ip(token, ip_id)
        await finish_floating_action(message, state, result, token, update)
    elif action == "float_guest" and step == "floating_detail":
        floating_ip = await hetzner.floating_ip_details(token, state["floating_ip_id"])
        if floating_ip.get("server") is None:
            await message.reply_text("ابتدا IP را به یک VPS متصل کن.")
            return
        state["floating_server_id"] = floating_ip["server"]
        await configure_hetzner_floating_guest(message, state, token, update)
    elif action == "float_status" and step == "floating_assignment_pending":
        result = await hetzner.action_status(token, state["floating_action_id"])
        await show_floating_assignment(message, state, result, token, update)
    elif action == "confirm" and step == "floating_assign_review":
        state.pop("nonce", None)
        ip_id, _, _ = state["floating_identity"]
        server_id = state["floating_server_id"]
        row, server = await asyncio.gather(
            hetzner.floating_ip_details(token, ip_id), hetzner.server_details(token, server_id),
        )
        if (floating_ip_identity(row) != state["floating_identity"]
                or not hetzner.floating_ip_compatible(row, server, state["floating_network_zones"])):
            await message.reply_text("مشخصات IP یا سرور تغییر کرده است. دوباره از فهرست انتخاب کن.")
            await hetzner_floating_menu(message, state)
            return
        state["floating_operation"] = "attach"
        result = await hetzner.assign_floating_ip(token, ip_id, server_id)
        await finish_floating_action(message, state, result, token, update)
    elif action == "confirm" and step in {"floating_create_review", "floating_delete_review"}:
        state.pop("nonce", None)
        if step == "floating_create_review":
            row = await hetzner.create_floating_ip(token, state["floating_type"], state["floating_location"])
            await message.reply_text(f"✅ IP شناور ساخته شد.\n{row['ip']}")
        else:
            ip_id = state["floating_ip_id"]
            row = await hetzner.floating_ip_details(token, ip_id)
            if floating_ip_identity(row) != state["floating_identity"] or (row.get("protection") or {}).get("delete"):
                await message.reply_text("مشخصات یا محافظت IP تغییر کرده است. دوباره از فهرست انتخابش کن.")
            else:
                await hetzner.delete_floating_ip(token, ip_id)
                await message.reply_text(f"✅ IP شناور {row['ip']} حذف شد.")
        await hetzner_floating_menu(message, state)


async def hetzner_button(update, context):
    query = update.callback_query
    if not private_admin(update):
        await query.answer()
        return
    state = context.user_data.get("hetzner", {})
    action = query.data
    if action.startswith("hp:"):
        _, nonce, action = action.split(":", 2)
        if nonce != state.get("nonce"):
            await query.answer("این منو بسته شده است.")
            return
    else:
        if action == "hetzner":
            clear_for_creation(context, "hetzner")
        else:
            clear(context)
        state = {}
    await query.answer()
    message = query.message
    user_id = update.effective_user.id
    if action in {"hetzner", "accounts"}:
        rows = ADMIN_DB.execute(
            "SELECT id, name FROM hetzner_projects WHERE user_id = ? ORDER BY id", (user_id,),
        ).fetchall()
        state = {"step": "accounts", "choices": rows}
        context.user_data["hetzner"] = state
        await show_hetzner_picker(message, state)
        return
    if action == "he:add":
        context.user_data["hetzner"] = {"step": "account_name"}
        await message.reply_text("یک نام برای حساب یا پروژهٔ هتزنر بفرست. برای لغو /cancel را بزن.")
        return
    if action == "replace":
        state.pop("nonce", None)
        state["step"] = "key"
        await ask_hetzner_token(message, state["account_name"])
        return
    if action.startswith("page:"):
        page = int(action.split(":")[1])
        if page * 8 < len(state["choices"]):
            await show_hetzner_picker(message, state, page)
        return
    if state.get("step") == "accounts" and action.startswith("pick:"):
        index = int(action.split(":")[1])
        if index < len(state["choices"]):
            account_id, account_name = state["choices"][index]
            state = {"account_id": account_id, "account_name": account_name}
            context.user_data["hetzner"] = state
            await show_hetzner_account(message, state)
        return
    if action == "project_menu" and state.get("step") == "billing":
        await show_hetzner_account(message, state)
        return
    try:
        token = hetzner_token(user_id, state.get("account_id"))
    except InvalidToken:
        token = None
    if not token:
        await message.reply_text("اول توکن هتزنر را ثبت کن.")
        return
    try:
        if action == "billing":
            state["step"] = "billing"
            report = await hetzner.usage_report(token)
            back = hetzner_keyboard(state, [[("🔄 تازه‌سازی", "billing")], [("⬅️ بازگشت به حساب", "project_menu")]])
            await message.reply_text(
                f"💳 بیلینگ هتزنر · {state['account_name']}\n"
                + report,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("کنسول هتزنر", url="https://console.hetzner.cloud/")],
                    [InlineKeyboardButton("صورتحساب‌های هتزنر", url="https://accounts.hetzner.com/invoice")],
                    *back.inline_keyboard,
                ]),
            )
            return
        if action == "project_menu":
            await show_hetzner_account(message, state)
            return
        if action == "floating" or action.startswith("float_") or (
            state.get("step", "").startswith("floating_") and (action == "confirm" or action.startswith("pick:"))
        ):
            await hetzner_floating_button(message, state, token, action, update)
            return
        if action == "new":
            locations, plans = await asyncio.gather(
                hetzner.catalog(token, "locations"), hetzner.catalog(token, "server_types"),
            )
            categories = {
                plan.get("cpu_type") for plan in plans
                if any(hetzner.regional_price(plan, loc["name"]) for loc in locations)
            }
            state.update(step="cpu_type", form={}, plans=plans, locations=locations, choices=[
                (kind, label) for kind, label in HETZNER_CPU_TYPES.items() if kind in categories
            ])
        elif action == "list":
            servers = await hetzner.catalog(token, "servers")
            state.update(step="servers", choices=[
                (row["id"], datacenter_server_label(
                    row.get("name") or row["id"], row.get("status", "—"),
                    cloud_saved.instance_address("hetzner", row),
                )) for row in servers
            ])
        elif action.startswith("pick:"):
            await hetzner_pick(message, state, token, int(action.split(":")[1]))
            return
        elif action == "refresh":
            await show_hetzner_server(message, state, token)
            return
        elif action == "reset_status":
            result = await hetzner.action_status(token, state["reset_action_id"])
            await show_hetzner_reset_result(message, state, result)
            return
        elif action in HETZNER_OPERATIONS and state["step"] == "instance":
            state.update(step="operation_confirm", operation=action)
            prompt = f"حساب: {state['account_name']}\nعملیات «{HETZNER_OPERATIONS[action]}» روی «{state['name']}» با شناسهٔ {state['instance']} انجام شود؟"
            if action == "delete":
                prompt += "\nسرور و داده‌های روی دیسک آن برای همیشه حذف می‌شوند."
            elif action == "password":
                prompt += "\nهتزنر رمز جدید تولید می‌کند و رمز قبلی جایگزین می‌شود."
            await message.reply_text(prompt, reply_markup=hetzner_keyboard(state, [
                [("تأیید", "confirm"), ("انصراف", "refresh")],
            ]))
            return
        elif action == "confirm":
            await hetzner_confirm(message, context, state, token, user_id)
            return
        else:
            return
        context.user_data["hetzner"] = state
        await show_hetzner_picker(message, state)
    except hetzner.APIError as exc:
        if action == "confirm" and (exc.status is None or exc.status >= 500):
            text = "نتیجهٔ درخواست مشخص نیست. پیش از تکرار، وضعیت را در پنل هتزنر بررسی کن."
        else:
            text = "درخواست هتزنر ناموفق بود."
            if exc.status:
                text += f" HTTP {exc.status}"
        await message.reply_text(text)


async def hetzner_pick(message, state, token, index):
    if index >= len(state["choices"]):
        return
    value, label = state["choices"][index]
    step = state["step"]
    if step == "servers":
        state["instance"] = value
        await show_hetzner_server(message, state, token)
        return
    form = state["form"]
    if step == "cpu_type":
        plans = [plan for plan in state["plans"] if plan.get("cpu_type") == value]
        state.update(step="location", plans=plans, choices=[
            (loc["name"], hetzner.location_label(loc["name"], loc.get("city")))
            for loc in state["locations"] if any(hetzner.regional_price(plan, loc["name"]) for plan in plans)
        ])
    elif step == "location":
        form["location"] = value
        state.update(step="type", choices=[
            (plan, f"{hetzner.plan_label(plan)} · €{price[1]}/mo")
            for plan in state["plans"] if (price := hetzner.regional_price(plan, value))
        ])
    elif step == "type":
        images = await hetzner.catalog(token, "images", type="system", architecture=value["architecture"], status="available")
        choices = [
            (row["id"], str(row.get("description") or row.get("name") or row["id"]))
            for row in images if not row.get("deprecated") and (row.get("disk_size") or 0) <= value["disk"]
        ]
        if not choices:
            await message.reply_text("ایمیج سازگار پیدا نشد. پلن دیگری انتخاب کن.")
            return
        form["server_type"] = value["name"]
        state.update(step="image", choices=choices, plan_label=hetzner.plan_label(value),
                     price=hetzner.regional_price(value, form["location"]))
    elif step == "image":
        keys = await hetzner.catalog(token, "ssh_keys")
        form["image"] = value
        state.update(step="ssh", image=label, choices=[
            (None, "بدون کلید SSH — دریافت رمز root"),
            *((row["id"], str(row.get("name") or row["id"])) for row in keys),
        ])
    elif step == "ssh":
        form["ssh_keys"] = [value] if value is not None else []
        state.update(step="name", ssh_label=label)
        state.pop("nonce")
        await message.reply_text(f"پلن انتخابی: {state['plan_label']}\nنام VPS را بفرست. برای لغو /cancel را بزن.")
        return
    await show_hetzner_picker(message, state)


async def hetzner_confirm(message, context, state, token, user_id):
    state.pop("nonce", None)
    account = {key: state[key] for key in ("account_id", "account_name")}
    if state["step"] == "create_confirm":
        form = state["form"]
        if await offer_replacement(message, context, user_id, "hetzner", form, token, account=state["account_id"], image=state["image"]):
            return
        clear(context)
        result = await hetzner.create(token, form)
        instance_id = result["server"]["id"]
        password = result.get("root_password")
        storage = store_created_server(
            user_id, "hetzner", instance_id, form["location"], form["name"],
            instance=result["server"], password=password, account_id=account["account_id"],
        )
        if password:
            instance_state = {**account, "step": "instance", "instance": instance_id, "name": form["name"]}
            context.user_data["hetzner"] = instance_state
            controls = hetzner_keyboard(instance_state, [[("🔑 بازنشانی رمز root", "password")]])
            await message.reply_text(
                f"درخواست ساخت سرور {instance_id} ثبت شد.\n{storage}\n\nرمز اولیهٔ root:\n{password}",
                protect_content=True,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("کپی رمز", copy_text=CopyTextButton(password))],
                    *controls.inline_keyboard,
                ]),
            )
        else:
            context.user_data["hetzner"] = account
            await message.reply_text(
                f"درخواست ساخت سرور {instance_id} ثبت شد.\n{storage}",
                reply_markup=hetzner_keyboard(account, [[("سرورهای موجود", "list")]]),
            )
        return
    operation = state["operation"]
    instance = state["instance"]
    if operation == "password":
        action, password = await hetzner.reset_root_password(token, instance)
        state["reset_action_id"] = action["id"]
        await show_hetzner_reset_result(message, state, action, password)
        return
    await hetzner.change_server(token, instance, operation)
    if operation == "delete":
        clear(context)
        context.user_data["hetzner"] = account
        await message.reply_text(
            f"درخواست حذف سرور {instance} ثبت شد.",
            reply_markup=hetzner_keyboard(account, [[("سرورهای موجود", "list")]]),
        )
    else:
        await message.reply_text(
            "درخواست تغییر وضعیت ثبت شد.",
            reply_markup=hetzner_keyboard(state, [[("تازه‌سازی وضعیت", "refresh")]]),
        )


async def show_hetzner_reset_result(message, state, action, password=None):
    status = action.get("status")
    rows = []
    if status == "success":
        title = "بازنشانی رمز root در هتزنر انجام شد."
    elif status == "error":
        title = "هتزنر گزارش داد بازنشانی رمز root ناموفق بود."
        password = None
    else:
        title = "درخواست بازنشانی ثبت شد. تا اعلام موفقیت هتزنر صبر کن."
        rows.append([("بررسی وضعیت بازنشانی", "reset_status")])
    rows.append([("جزئیات سرور", "refresh")])
    markup = hetzner_keyboard(state, rows)
    text = f"حساب: {state['account_name']}\nسرور: {state['name']}\n{title}"
    if password:
        text += f"\n\nرمز جدید اعلام‌شده از هتزنر:\n{password}"
        markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("کپی رمز", copy_text=CopyTextButton(password))],
            *markup.inline_keyboard,
        ])
    await message.reply_text(text, protect_content=bool(password), reply_markup=markup)


async def ask_hetzner_token(message, account_name):
    await message.reply_text(
        f"توکن API حساب «{account_name}» با دسترسی Read & Write را بفرست. "
        "ربات تلاش می‌کند پیام را حذف کند. چت ربات رمزنگاری سرتاسری ندارد."
    )


async def hetzner_text(update, context):
    message = update.message
    state = context.user_data["hetzner"]
    value = message.text.strip()
    if state.get("step") == "account_name":
        if not 1 <= len(value) <= 40 or not value.isprintable():
            await message.reply_text("نام حساب را در یک خط و حداکثر ۴۰ کاراکتر بفرست.")
            return
        if ADMIN_DB.execute(
            "SELECT 1 FROM hetzner_projects WHERE user_id = ? AND name = ?", (update.effective_user.id, value),
        ).fetchone():
            await message.reply_text("این نام برای حساب دیگری ثبت شده است. نام دیگری بفرست.")
            return
        state.update(step="key", account_name=value)
        await ask_hetzner_token(message, value)
        return
    if state.get("step") == "key":
        await delete_secret_message(message)
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", value):
            await message.reply_text("توکن هتزنر را در یک خط بفرست.")
            return
        try:
            await hetzner.request("GET", "/servers", value, params={"per_page": 1})
        except hetzner.APIError:
            await message.reply_text("توکن تأیید نشد. توکن پروژه و دسترسی آن را بررسی کن.")
            return
        user_id = update.effective_user.id
        encrypted = SERVER_CIPHER.encrypt(value.encode())
        account_id = state.get("account_id")
        with ADMIN_DB:
            if account_id is None:
                cursor = ADMIN_DB.execute(
                    "INSERT INTO hetzner_projects (user_id, name, token) VALUES (?, ?, ?)",
                    (user_id, state["account_name"], encrypted),
                )
                state["account_id"] = cursor.lastrowid
            else:
                ADMIN_DB.execute(
                    "UPDATE hetzner_projects SET token = ? WHERE user_id = ? AND id = ?",
                    (encrypted, user_id, account_id),
                )
        await message.reply_text("توکن این حساب تأیید و رمزگذاری شد.")
        await show_hetzner_account(message, state)
    elif state.get("step") == "name":
        if len(value) > 63 or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", value):
            await message.reply_text("نام را با حروف انگلیسی، عدد و خط تیره بفرست. با خط تیره شروع یا تمام نشود.")
            return
        state["form"]["name"] = value
        state["step"] = "create_confirm"
        form = state["form"]
        hourly, monthly = state["price"]
        await message.reply_text(
            f"حساب: {state['account_name']}\nسرور: {value}\nلوکیشن: {form['location']}\nپلن: {state.get('plan_label', form['server_type'])}\n"
            f"ایمیج: {state['image']}\nورود: {state['ssh_label']}\n"
            f"قیمت پلن با مالیات: €{hourly}/ساعت، €{monthly}/ماه\n"
            "IPv4 عمومی فعال است و جداگانه طبق تعرفهٔ هتزنر حساب می‌شود.",
            reply_markup=hetzner_keyboard(state, [[(replacement_confirm_label(context), "confirm")]]),
        )
    else:
        await message.reply_text("از دکمه‌های همین مرحله استفاده کن یا /cancel را بزن.")


ROTATION_LOCK = asyncio.Lock()
ROTATION_STATUS = {"active": "فعال", "done": "تمام‌شده", "failed": "متوقف با خطا", "cancelled": "لغوشده"}


async def dns_rotation_job(context):
    for user_id, rotation_id in dns_rotation.due(ADMIN_DB):
        async with ROTATION_LOCK:
            row = dns_rotation.get(ADMIN_DB, user_id, rotation_id)
            if not row or row.status != "active" or row.due_at > int(time.time()):
                continue
            try:
                token = cf_token(user_id, row.account_id) if user_has_access(user_id) else None
            except InvalidToken:
                token = None
            await dns_rotation.apply_step(ADMIN_DB, row, token)


async def cf_rotation_list(message, state, user_id, page=0):
    if page == 0:
        entries = dns_rotation.for_zone(ADMIN_DB, user_id, state["zone"]["id"], state["account_id"])
        state.update(step="rotation_list", choices=[
            (rotation_id, f"{name} · {ROTATION_STATUS.get(status, status)}") for rotation_id, name, status in entries
        ])
    await show_cloud_picker(
        message, state, page, f"برنامه‌های تعویض IP · {state['zone']['name']}", "cp",
        "منوی Cloudflare", "cloudflare",
    )


async def cf_rotation_details(message, state, user_id, rotation_id):
    row = dns_rotation.get(ADMIN_DB, user_id, rotation_id)
    if not row or (row.zone_id, row.account_id) != (state["zone"]["id"], state["account_id"]):
        await cf_rotation_list(message, state, user_id)
        return
    state.update(step="rotation_details", rotation_id=row.id, rotation_steps_shown=row.steps)
    steps = dns_rotation.read_steps(row)
    text = f"{row.name} · {row.kind}\nوضعیت: {ROTATION_STATUS.get(row.status, row.status)}\nمرحله‌های باقی‌مانده: {len(steps)}"
    rows = [[("🔄 تازه‌سازی", "rot_refresh"), ("↩️ فهرست برنامه‌ها", "rot_list")]]
    if row.status == "active":
        date = datetime.fromtimestamp(row.due_at, ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M:%S")
        text += f"\nIP مرحلهٔ بعد: {steps[0][1]}\nزمان اجرای بعدی: {date} به وقت تهران"
        rows.insert(0, [("⚡ الان عوض کن", "rot_now"), ("🛑 لغو برنامه", "rot_cancel")])
    if row.status in {"active", "done"}:
        rows.append([("🔁 جایگزینی خودکار نود", "rot_replace")])
    rows.append([("🗑 حذف برنامه", "rot_delete")])
    if row.note:
        text += "\n" + row.note
    await message.reply_text(text, reply_markup=cf_keyboard(state, rows))


async def cf_rotation_next(message, state):
    state["step"] = "rotation_delay"
    state.pop("nonce", None)
    prompt = (
        "چند ساعت بعد از فعال‌شدن برنامه، IP عوض شود؟"
        if not state["rotation_steps"] else "چند ساعت بعد از اعمال موفق مرحلهٔ قبلی، IP بعدی تنظیم شود؟"
    )
    await message.reply_text(prompt + " مثلاً ۳ یا ۱.۵. برای لغو /cancel را بزن.")


async def cf_rotation_text(message, state, value):
    if state["step"] == "rotation_delay":
        try:
            value = value.replace("٫", ".")
            if not re.fullmatch(r"\d{1,7}(?:\.\d{1,4})?", value):
                raise ValueError
            seconds = int(Decimal(value) * 3600)
            if not 1 <= seconds <= dns_rotation.MAX_DELAY:
                raise ValueError
        except (ValueError, InvalidOperation):
            await message.reply_text("تعداد ساعت را با عددی مثبت و حداکثر ۸۷۶۰۰ وارد کن.")
            return
        state.update(step="rotation_ip", rotation_delay=seconds)
        await message.reply_text(f"IP بعدی رکورد {state['record']['type']} را بفرست.")
        return
    try:
        target = cloudflare.destination(value, state["record"]["type"])
    except ValueError:
        await message.reply_text("IP با نوع رکورد سازگار نیست. دوباره بفرست.")
        return
    steps = state["rotation_steps"]
    previous = steps[-1][1] if steps else cloudflare.destination(state["record"]["content"], state["record"]["type"])
    if target == previous:
        await message.reply_text("این IP با مرحلهٔ قبلی یکی است. IP دیگری بفرست.")
        return
    steps.append((state.pop("rotation_delay"), target))
    state["step"] = "rotation_add"
    await message.reply_text(
        f"مرحلهٔ {len(steps)} اضافه شد. IP بعدی هم اضافه شود؟",
        reply_markup=cf_keyboard(state, [[("➕ IP بعدی", "rot_next"), ("🏁 اتمام", "rot_review")]]),
    )


async def cf_rotation_review(message, state, page=0):
    state["step"] = "rotation_review"
    steps = state["rotation_steps"]
    start = page * 10
    lines = [
        f"{index}. {seconds / 3600:.6g} ساعت بعد ← {target}"
        for index, (seconds, target) in enumerate(steps[start:start + 10], start + 1)
    ]
    nav = []
    if page:
        nav.append(("◀ قبلی", f"rot_page:{page - 1}"))
    if start + 10 < len(steps):
        nav.append(("بعدی ▶", f"rot_page:{page + 1}"))
    rows = [nav] if nav else []
    rows.extend([[("✅ تأیید و فعال‌سازی", "rot_confirm")], [("➕ IP بعدی", "rot_next"), ("انصراف", "dns")]])
    await message.reply_text(
        f"تعویض IP برای {state['record']['name']} · {len(steps)} مرحله\n"
        + "\n".join(lines) + "\nزمان هر مرحله از اجرای موفق مرحلهٔ قبل حساب می‌شود.",
        reply_markup=cf_keyboard(state, rows),
    )


async def cf_rotation_button(message, state, token, user_id, action, context):
    if action == "rot_list":
        await cf_rotation_list(message, state, user_id)
    elif action == "rot_replace":
        row = dns_rotation.get(ADMIN_DB, user_id, state["rotation_id"])
        if not row or (row.zone_id, row.account_id) != (state["zone"]["id"], state["account_id"]):
            return
        targets = list(dict.fromkeys([row.expected, *(ip for _, ip in dns_rotation.read_steps(row))]))
        clear(context)
        draft = context.user_data["replacement"] = {
            "mode": "targets", "rotation_id": row.id, "choices": [(ip, ip) for ip in targets],
        }
        await show_cloud_picker(message, draft, 0, "IP مورد پایش را انتخاب کن.", "rp", "منوی Cloudflare", "cloudflare")
    elif action == "rot_refresh":
        await cf_rotation_details(message, state, user_id, state["rotation_id"])
    elif action == "rot_now":
        state.pop("nonce", None)
        rotation_id = state["rotation_id"]
        async with ROTATION_LOCK:
            row = dns_rotation.get(ADMIN_DB, user_id, rotation_id)
            same_step = (
                row and (row.zone_id, row.account_id) == (state["zone"]["id"], state["account_id"]) and row.status == "active"
                and row.steps == state["rotation_steps_shown"]
            )
            if same_step:
                await dns_rotation.apply_step(ADMIN_DB, row, token)
                updated = dns_rotation.get(ADMIN_DB, user_id, rotation_id)
        if not same_step:
            await message.reply_text("این مرحله دیگر در صف نیست. وضعیت برنامه تازه شد.")
        elif updated.steps != row.steps:
            await message.reply_text(f"IP رکورد در Cloudflare به {updated.expected} تغییر کرد.")
        elif updated.status == "active":
            await message.reply_text("تغییر فوری تأیید نشد. ربات در زمان نمایش‌داده‌شده دوباره تلاش می‌کند.")
        await cf_rotation_details(message, state, user_id, rotation_id)
    elif action == "rot_delete":
        row = dns_rotation.get(ADMIN_DB, user_id, state["rotation_id"])
        if not row or (row.zone_id, row.account_id) != (state["zone"]["id"], state["account_id"]):
            await cf_rotation_list(message, state, user_id)
            return
        await message.reply_text(
            f"برنامهٔ تعویض IP «{row.name}» حذف شود؟ مرحله‌های باقی‌مانده اجرا نخواهند شد.",
            reply_markup=cf_keyboard(state, [
                [("🗑 تأیید حذف برنامه", "rot_remove"), ("انصراف", "rot_refresh")],
            ]),
        )
    elif action == "rot_remove":
        state.pop("nonce", None)
        async with ROTATION_LOCK:
            removed = dns_rotation.delete(ADMIN_DB, user_id, state["zone"]["id"], state["rotation_id"], state["account_id"])
        if removed:
            await message.reply_text("برنامهٔ تعویض IP حذف شد.")
        await cf_rotation_list(message, state, user_id)
    elif action == "rot_cancel":
        async with ROTATION_LOCK:
            row = dns_rotation.get(ADMIN_DB, user_id, state["rotation_id"])
            if row and (row.zone_id, row.account_id) == (state["zone"]["id"], state["account_id"]):
                dns_rotation.stop(ADMIN_DB, row, "cancelled")
        await cf_rotation_details(message, state, user_id, state["rotation_id"])
    elif action == "rotate":
        record = state["record"]
        if record["type"] in {"A", "AAAA"}:
            state["rotation_steps"] = []
            await cf_rotation_next(message, state)
    elif action == "rot_next":
        await cf_rotation_next(message, state)
    elif action == "rot_review":
        await cf_rotation_review(message, state)
    elif action.startswith("rot_page:"):
        page = int(action.split(":")[1])
        if page * 10 < len(state["rotation_steps"]):
            await cf_rotation_review(message, state, page)
    elif action == "rot_confirm":
        state.pop("nonce", None)
        original = state["record"]
        try:
            async with ROTATION_LOCK:
                latest = await cloudflare.record(token, state["zone"]["id"], original["id"])
                if any(latest.get(key) != original.get(key) for key in ("name", "type", "content")):
                    await message.reply_text("رکورد تغییر کرده است. دوباره انتخابش کن.")
                    await cf_dns_menu(message, state)
                    return
                latest["content"] = cloudflare.destination(latest["content"], latest["type"])
                rotation_id = dns_rotation.schedule(
                    ADMIN_DB, user_id, state["zone"]["id"], latest, state["rotation_steps"], state["account_id"],
                )
        except sqlite3.IntegrityError:
            await message.reply_text("برای این رکورد از قبل برنامهٔ فعال وجود دارد.")
            await cf_rotation_list(message, state, user_id)
            return
        await cf_rotation_details(message, state, user_id, rotation_id)


CF_FIELDS = {"name": "نام ساب‌دامنه", "content": "مقصد", "proxied": "Proxy", "ttl": "TTL"}


def cf_token(user_id, account_id=None):
    if account_id is None:
        row = ADMIN_DB.execute("SELECT token FROM cloudflare_accounts WHERE user_id = ?", (user_id,)).fetchone()
    else:
        row = ADMIN_DB.execute(
            "SELECT token FROM cloudflare_profiles WHERE user_id = ? AND id = ?", (user_id, account_id),
        ).fetchone()
    return SERVER_CIPHER.decrypt(row[0]).decode() if row else None


def cf_accounts(user_id):
    choices = ADMIN_DB.execute(
        "SELECT id, name FROM cloudflare_profiles WHERE user_id = ? ORDER BY id", (user_id,),
    ).fetchall()
    if ADMIN_DB.execute("SELECT 1 FROM cloudflare_accounts WHERE user_id = ?", (user_id,)).fetchone():
        choices.insert(0, (None, "پیش‌فرض"))
    return choices


async def cf_account_list(message, state, user_id, page=0):
    choices = cf_accounts(user_id)
    state.update(step="accounts", choices=choices)
    await show_cloud_picker(
        message, state, page, "حساب Cloudflare را انتخاب کن.", "cp", "➕ افزودن حساب", "cf:add",
    )


async def cf_account_menu(message, state):
    state["step"] = "account"
    await message.reply_text(
        f"حساب Cloudflare: {state['account_name']}",
        reply_markup=cf_keyboard(state, [
            [("🌐 مدیریت DNS", "zones"), ("➕ افزودن دامنه", "add_zone")],
            [("🔑 تعویض توکن همین حساب", "replace")],
            [("تغییر حساب", "accounts")],
        ]),
    )


async def cf_ask_token(message, state):
    state["step"] = "key"
    state.pop("nonce", None)
    await message.reply_text(
        f"API Token حساب «{state['account_name']}» را با دسترسی Zone Read و DNS Edit بفرست. "
        "ربات تلاش می‌کند پیام حاوی توکن را حذف کند."
    )


def cf_keyboard(state, rows):
    return nonce_keyboard(state, rows, "cp")


async def cf_picker(message, state, page=0):
    prompt = f"حساب {state['account_name']} · دامنه را انتخاب کن." if state["step"] == "zones" else f"ساب‌دامنه‌های {state['zone']['name']} را انتخاب کن."
    address = state.get("record_search_ip") if state["step"] == "records" else None
    if address:
        prompt = f"ساب‌دامنه‌های {state['zone']['name']} با IP {address}"
    await show_cloud_picker(
        message, state, page, prompt, "cp", "منوی Cloudflare", "cloudflare",
        empty_prompt=f"ساب‌دامنه‌ای با IP {address} در این دامنه پیدا نشد." if address else "گزینه‌ای برای نمایش پیدا نشد.",
    )


async def cf_dns_menu(message, state):
    state["step"] = "dns"
    await message.reply_text(
        f"مدیریت DNS · {state['zone']['name']}\nحساب: {state['account_name']}",
        reply_markup=cf_keyboard(state, [
            [("➕ افزودن ساب‌دامنه", "add"), ("✏️ تغییر ساب‌دامنه", "edit_list")],
            [("🔍 جست‌وجوی نام", "search"), ("🔎 جست‌وجو با IP", "search_ip")],
            [("📋 نمایش ساب‌دامنه‌ها", "list")],
            [("🕒 برنامه‌های تعویض IP", "rot_list"), ("تغییر دامنه", "zones")],
            [("تغییر حساب", "accounts")],
        ]),
    )


async def cf_list_records(message, state, token, search="", *, editable=False, address=None):
    zone = state["zone"]
    records = (await cloudflare.records_by_ip(token, zone["id"], address) if address is not None
               else await cloudflare.records(token, zone["id"], search))
    state.update(step="records", record_search_ip=str(address) if address is not None else None, choices=[
        (row["id"], f"{row['name']} · {row['type']}")
        for row in records if cloudflare.is_subdomain(row["name"], zone["name"])
        and (not editable or row["type"] in cloudflare.HOST_TYPES)
    ])
    await cf_picker(message, state)


async def cf_record_menu(message, state, token, record_id):
    zone = state["zone"]
    row = await cloudflare.record(token, zone["id"], record_id)
    if not cloudflare.is_subdomain(row["name"], zone["name"]):
        await cf_dns_menu(message, state)
        return
    state.update(step="record", record=row, changes={})
    rows = []
    if row["type"] in cloudflare.HOST_TYPES:
        rows.append([("تغییر نام", "field:name"), ("تغییر مقصد", "field:content")])
        settings = []
        if row["type"] != "NS" and row.get("proxiable"):
            settings.append(("تغییر Proxy", "field:proxied"))
        if not row.get("proxied"):
            settings.append(("تغییر TTL", "field:ttl"))
        if settings:
            rows.append(settings)
    if row["type"] in {"A", "AAAA"}:
        rows.append([("🔁 تعویض خودکار IP", "rotate")])
    rows.extend([[("🗑 حذف رکورد", "delete")], [("بازگشت به DNS", "dns")]])
    proxy = "" if row["type"] == "NS" else f"Proxy: {'روشن' if row.get('proxied') else 'خاموش'}\n"
    await message.reply_text(
        f"{row['name']} · {row['type']}\nمقصد: {str(row.get('content') or '—')[:1000]}\n"
        f"{proxy}TTL: {cf_ttl_label(row.get('ttl'))}",
        reply_markup=cf_keyboard(state, rows),
    )


def cf_ttl_label(value):
    return "خودکار" if value == 1 else f"{value} ثانیه" if value is not None else "—"


async def cf_input(message, state, field):
    state["step"] = field
    if field in {"name", "content"}:
        state.pop("nonce", None)
        if field == "name":
            prompt = "نام ساب‌دامنه را بفرست، مثل app یا app.example.com."
        else:
            kind = state["form"]["type"] if state["mode"] == "create" else state["record"]["type"]
            prompt = (
                "نام کامل Nameserver را بفرست، مثلاً ns1.example.net."
                if kind == "NS" else f"مقصد رکورد {kind} را بفرست."
            )
        await message.reply_text(prompt + " برای لغو /cancel را بزن.")
        return
    rows = (
        [[("☁️ Proxy روشن", "proxy:on"), ("DNS only", "proxy:off")]]
        if field == "proxied" else
        [[(cf_ttl_label(value), f"ttl:{value}") for value in cloudflare.TTL_VALUES[i:i + 2]]
         for i in range(0, len(cloudflare.TTL_VALUES), 2)]
    )
    rows.append([("انصراف", "dns")])
    await message.reply_text(f"{CF_FIELDS[field]} را انتخاب کن.", reply_markup=cf_keyboard(state, rows))


async def cf_review(message, state):
    state["step"] = "review"
    mode = state["mode"]
    labels = {"create": "ساخت", "edit": "ویرایش", "delete": "حذف"}
    current = state.get("record") or {}
    fields = state["form"] if mode == "create" else state.get("changes", {})
    row = {**current, **fields}
    text = f"حساب: {state['account_name']}\nدامنه: {state['zone']['name']}\nعملیات: {labels[mode]} رکورد\nنام: {row['name']} · {row['type']}"
    if row["name"] != current.get("name") and current:
        text += f"\nنام قبلی: {current['name']}"
    if mode != "delete":
        text += f"\nمقصد: {row.get('content', '—')}"
        if row["type"] != "NS":
            text += f"\nProxy: {'روشن' if row.get('proxied') else 'خاموش'}"
        text += f"\nTTL: {cf_ttl_label(row.get('ttl'))}"
    await message.reply_text(
        text, reply_markup=cf_keyboard(state, [[("تأیید", "confirm"), ("انصراف", "dns")]]),
    )


async def cf_commit(message, state, token):
    state.pop("nonce", None)
    zone = state["zone"]
    mode = state["mode"]
    if mode == "create":
        await cloudflare.request("POST", cloudflare.records_path(zone["id"]), token, payload=state["form"])
    else:
        original = state["record"]
        latest = await cloudflare.record(token, zone["id"], original["id"])
        if not cloudflare.is_subdomain(latest["name"], zone["name"]) or any(
            original.get(key) != latest.get(key)
            for key in ("modified_on", "name", "type", "content", "proxied", "ttl")
        ):
            await message.reply_text("رکورد از زمان انتخاب تغییر کرده است. آن را دوباره انتخاب کن.")
            await cf_dns_menu(message, state)
            return
        path = cloudflare.records_path(zone["id"], original["id"])
        if mode == "delete":
            await cloudflare.request("DELETE", path, token)
        else:
            await cloudflare.request("PATCH", path, token, payload=state["changes"])
    await message.reply_text("تغییر DNS در Cloudflare ثبت شد.")
    await cf_dns_menu(message, state)


async def cloudflare_button(update, context):
    query = update.callback_query
    if not private_admin(update):
        await query.answer()
        return
    action = query.data
    state = context.user_data.get("cloudflare", {})
    if action.startswith("cp:"):
        _, nonce, action = action.split(":", 2)
        if nonce != state.get("nonce"):
            await query.answer("این منو بسته شده است.")
            return
    else:
        clear(context)
        state = {}
        context.user_data["cloudflare"] = state
    await query.answer()
    message = query.message
    user_id = update.effective_user.id
    if action in {"cloudflare", "cf:zones", "accounts"}:
        state.clear()
        await cf_account_list(message, state, user_id)
        return
    if action in {"cf:key", "cf:add"}:
        state["step"] = "account_name"
        await message.reply_text("یک نام برای حساب Cloudflare بفرست. برای لغو /cancel را بزن.")
        return
    if state.get("step") == "accounts" and action.startswith(("pick:", "page:")):
        verb, raw = action.split(":")
        index = int(raw)
        if verb == "page":
            if index * 8 < len(state["choices"]):
                await cf_account_list(message, state, user_id, index)
        elif index < len(state["choices"]):
            account_id, account_name = state["choices"][index]
            state.clear()
            state.update(account_id=account_id, account_name=account_name)
            await cf_account_menu(message, state)
        return
    if action == "replace":
        await cf_ask_token(message, state)
        return
    try:
        token = cf_token(user_id, state["account_id"])
    except InvalidToken:
        token = None
    if not token:
        await message.reply_text("ابتدا API Token را ثبت کن.")
        return
    try:
        if action == "add_zone" and state.get("step") == "account":
            state.update(step="zone_account_id")
            state.pop("nonce", None)
            await message.reply_text(
                "Account ID کلودفلر را بفرست. این شناسهٔ ۳۲ کاراکتری در داشبورد حساب Cloudflare نمایش داده می‌شود."
            )
        elif action == "zone_confirm" and state.get("step") == "zone_review":
            state.pop("nonce", None)
            result = await cloudflare.create_zone(token, state["zone_account_id"], state["zone_name"])
            nameservers = [name for name in (result.get("name_servers") or []) if isinstance(name, str)]
            text = f"دامنهٔ {state['zone_name']} به Cloudflare اضافه شد."
            if nameservers:
                text += ("\n\nNameserverهای Cloudflare را در پنل ثبت‌کنندهٔ دامنه وارد کن:"
                         + "\n" + "\n".join(nameservers))
            else:
                text += "\nNameserverهای فعال‌سازی را در داشبورد Cloudflare ببین."
            text += "\nقبل از تغییر Nameserverها، رکوردهای فعلی DNS را در Cloudflare بررسی کن."
            state["step"] = "account"
            await message.reply_text(text, reply_markup=cf_keyboard(state, [
                [("🌐 فهرست دامنه‌ها", "zones"), ("بازگشت به حساب", "account_menu")],
            ]))
        elif action == "account_menu":
            await cf_account_menu(message, state)
        elif action == "zones":
            rows = await cloudflare.zones(token)
            state.update(step="zones", choices=[(row, row["name"]) for row in rows])
            await cf_picker(message, state)
        elif action.startswith(("pick:", "page:")):
            verb, raw = action.split(":")
            index = int(raw)
            if verb == "page":
                if index * 8 < len(state["choices"]):
                    if state["step"] == "rotation_list":
                        await cf_rotation_list(message, state, update.effective_user.id, index)
                    else:
                        await cf_picker(message, state, index)
            elif index < len(state["choices"]):
                value = state["choices"][index][0]
                if state["step"] == "zones":
                    state["zone"] = value
                    await cf_dns_menu(message, state)
                elif state["step"] == "rotation_list":
                    await cf_rotation_details(message, state, update.effective_user.id, value)
                else:
                    await cf_record_menu(message, state, token, value)
        elif action in {"list", "edit_list"}:
            await cf_list_records(message, state, token, editable=action == "edit_list")
        elif action in {"search", "search_ip"}:
            state["step"] = action
            state.pop("nonce", None)
            prompt = ("یک IPv4 یا IPv6 بفرست تا در دامنهٔ انتخاب‌شده جست‌وجو کنم." if action == "search_ip"
                      else "تمام یا بخشی از نام ساب‌دامنه را بفرست. برای لغو /cancel را بزن.")
            await message.reply_text(prompt)
        elif action == "dns":
            await cf_dns_menu(message, state)
        elif action == "add":
            state.update(step="type", mode="create", form={}, record=None)
            await message.reply_text("نوع رکورد را انتخاب کن.", reply_markup=cf_keyboard(state, [
                [(kind, f"type:{kind}") for kind in cloudflare.HOST_TYPES], [("انصراف", "dns")],
            ]))
        elif action.startswith("type:"):
            state["form"]["type"] = action.split(":")[1]
            await cf_input(message, state, "name")
        elif action.startswith("field:"):
            state.update(mode="edit", changes={})
            await cf_input(message, state, action.split(":")[1])
        elif action.startswith("proxy:"):
            values = state["form"] if state["mode"] == "create" else state["changes"]
            values["proxied"] = action.endswith(":on")
            if values["proxied"]:
                values["ttl"] = 1
            if state["mode"] == "create" and not values["proxied"]:
                await cf_input(message, state, "ttl")
            else:
                await cf_review(message, state)
        elif action.startswith("ttl:"):
            values = state["form"] if state["mode"] == "create" else state["changes"]
            values["ttl"] = int(action.split(":")[1])
            await cf_review(message, state)
        elif action == "delete":
            state.update(mode="delete", changes={})
            await cf_review(message, state)
        elif action == "confirm":
            async with ROTATION_LOCK:
                await cf_commit(message, state, token)
        elif action == "rotate" or action.startswith("rot_"):
            await cf_rotation_button(message, state, token, update.effective_user.id, action, context)
    except cloudflare.APIError as exc:
        await cf_error(message, state, exc, action in {"confirm", "rot_confirm", "zone_confirm"})


async def cf_error(message, state, exc, writing=False):
    if writing and (exc.status is None or exc.status >= 500 or (200 <= exc.status < 300 and not exc.codes)):
        text = "نتیجهٔ تغییر مشخص نیست. پیش از تکرار، فهرست رکوردها را بررسی کن."
    else:
        codes = ", ".join(str(code) for code in exc.codes)
        text = "درخواست Cloudflare ناموفق بود." + (f" کد Cloudflare: {codes}" if codes else "")
    markup = cf_keyboard(state, [[("بازگشت به DNS", "dns")]]) if state.get("zone") else None
    await message.reply_text(text, reply_markup=markup)


async def cloudflare_text(update, context):
    message = update.message
    state = context.user_data["cloudflare"]
    step = state.get("step")
    value = message.text.strip()
    user_id = update.effective_user.id
    if step == "zone_account_id":
        if not re.fullmatch(r"[a-fA-F0-9]{32}", value):
            await message.reply_text("Account ID باید ۳۲ کاراکتر از اعداد و حروف a تا f باشد.")
            return
        state.update(step="zone_name", zone_account_id=value.lower())
        await message.reply_text("دامنهٔ اصلی را بفرست، مثلاً example.com.")
        return
    if step == "zone_name":
        try:
            state["zone_name"] = ssl_domain(value)
        except ValueError:
            await message.reply_text("یک دامنهٔ معتبر بدون URL یا پورت بفرست.")
            return
        state["step"] = "zone_review"
        await message.reply_text(
            f"دامنهٔ {state['zone_name']} به حساب «{state['account_name']}» اضافه شود؟"
            f"\nAccount ID: {state['zone_account_id']}",
            reply_markup=cf_keyboard(state, [[("✅ تأیید افزودن دامنه", "zone_confirm"), ("لغو", "account_menu")]]),
        )
        return
    if step == "account_name":
        if not 1 <= len(value) <= 40 or not value.isprintable():
            await message.reply_text("نام حساب را در یک خط و حداکثر ۴۰ کاراکتر بفرست.")
            return
        if value == "پیش‌فرض" or ADMIN_DB.execute(
            "SELECT 1 FROM cloudflare_profiles WHERE user_id = ? AND name = ?", (user_id, value),
        ).fetchone():
            await message.reply_text("این نام در دسترس نیست. نام دیگری بفرست.")
            return
        state["account_name"] = value
        await cf_ask_token(message, state)
        return
    if step == "key":
        await delete_secret_message(message)
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", value):
            await message.reply_text("API Token را در یک خط بفرست.")
            return
        try:
            await cloudflare.request("GET", "/zones", value, params={"per_page": 5})
        except cloudflare.APIError:
            await message.reply_text("توکن تأیید نشد. دسترسی Zone Read و محدودهٔ دامنه‌ها را بررسی کن.")
            return
        encrypted = SERVER_CIPHER.encrypt(value.encode())
        async with ROTATION_LOCK:
            with ADMIN_DB:
                if "account_id" not in state:
                    cursor = ADMIN_DB.execute(
                        "INSERT INTO cloudflare_profiles (user_id, name, token) VALUES (?, ?, ?)",
                        (user_id, state["account_name"], encrypted),
                    )
                    state["account_id"] = cursor.lastrowid
                elif state["account_id"] is None:
                    ADMIN_DB.execute("UPDATE cloudflare_accounts SET token = ? WHERE user_id = ?", (encrypted, user_id))
                else:
                    ADMIN_DB.execute(
                        "UPDATE cloudflare_profiles SET token = ? WHERE user_id = ? AND id = ?",
                        (encrypted, user_id, state["account_id"]),
                    )
        await message.reply_text("توکن این حساب رمزگذاری و ذخیره شد.")
        await cf_account_menu(message, state)
        return
    if step in {"rotation_delay", "rotation_ip"}:
        await cf_rotation_text(message, state, value)
        return
    if step in {"search", "search_ip"}:
        address = None
        if step == "search_ip":
            try:
                if "%" in value:
                    raise ValueError()
                address = ip_address(value)
            except ValueError:
                await message.reply_text("یک IPv4 یا IPv6 معتبر و بدون پورت بفرست.")
                return
        elif not value or len(value) > 253 or not value.isprintable():
            await message.reply_text("بخشی از نام ساب‌دامنه را در یک خط بفرست.")
            return
        try:
            token = cf_token(user_id, state["account_id"])
            if not token:
                raise cloudflare.APIError()
            search = ""
            if address is None:
                try:
                    search = cloudflare.domain(value, wildcard=True)
                except ValueError:
                    search = value
            await cf_list_records(message, state, token, search, address=address)
        except InvalidToken:
            await message.reply_text("توکن خوانده نشد. دوباره آن را ثبت کن.")
        except cloudflare.APIError as exc:
            await cf_error(message, state, exc)
        return
    if step not in {"name", "content"}:
        await message.reply_text("از دکمه‌های همین مرحله استفاده کن یا /cancel را بزن.")
        return
    values = state["form"] if state["mode"] == "create" else state["changes"]
    try:
        if step == "name":
            values["name"] = cloudflare.subdomain(value, state["zone"]["name"])
        else:
            kind = state["form"]["type"] if state["mode"] == "create" else state["record"]["type"]
            values["content"] = cloudflare.destination(value, kind)
    except (UnicodeError, ValueError):
        await message.reply_text("مقدار معتبر نیست. دوباره بفرست.")
        return
    if state["mode"] == "edit":
        await cf_review(message, state)
    else:
        next_step = "content" if step == "name" else "ttl" if state["form"]["type"] == "NS" else "proxied"
        await cf_input(message, state, next_step)


async def backup_button(update, context):
    query = update.callback_query
    if not private_operator(update):
        await query.answer()
        return
    await query.answer()
    action = query.data
    message = query.message
    if action.startswith("db:apply:"):
        state = context.user_data.get("backup", {})
        if state.get("confirmation") != action or time.monotonic() >= state["deadline"]:
            await message.reply_text("این تأیید منقضی شده است. بازیابی را دوباره شروع کن.")
            return
        rows = state["rows"]
        clear(context)
        try:
            async with ROTATION_LOCK:
                if CYCLE_BUSY or NAN_BATCHES:
                    await message.reply_text("چرخه یا تمدید NanVPS در حال اجراست. پس از پایان مرحله دوباره تلاش کن.")
                    return
                database_backup.replace_data(ADMIN_DB, rows)
        except sqlite3.Error:
            await message.reply_text("بازیابی ناموفق بود. اطلاعات قبلی در پایگاه داده حفظ شد.")
            return
        ADDED_ADMINS.clear()
        ADDED_ADMINS.update(row[0] for row in rows["admins"])
        navigation.reset()
        for user_state in context.application.user_data.values():
            clear_user_data(user_state)
        await message.reply_text("دیتابیس بازیابی شد.", reply_markup=menu(True))
        return

    clear(context)
    if action in {"backup", "db:night_on", "db:night_off"}:
        if action != "backup":
            save_preferences(nightly=action == "db:night_on")
        _, enabled = bot_preferences()
        await message.reply_text("پشتیبان‌گیری و بازیابی دیتابیس\nهر شب ساعت ۰۰:۰۰ تهران فایل و رمز با هم به چت خصوصی مالک ارسال می‌شوند.", reply_markup=InlineKeyboardMarkup([
            [colored_button("🌙 بک‌اپ شبانه روشن است · خاموش کن", "db:night_off") if enabled else
             colored_button("🌙 بک‌اپ شبانه خاموش است · روشن کن", "db:night_on")],
            [InlineKeyboardButton("⬇️ دریافت فایل پشتیبان", callback_data="db:export")],
            [InlineKeyboardButton("⬆️ بازیابی از فایل", callback_data="db:import")],
            [InlineKeyboardButton("بازگشت", callback_data="cancel")],
        ]))
    elif action == "db:export":
        context.user_data["backup"] = {"step": "export", "deadline": time.monotonic() + 600}
        await message.reply_text(
            "یک عبارت عبور قوی با حداقل ۱۲ کاراکتر برای رمزگذاری فایل بفرست. "
            "برای بازیابی به همان عبارت نیاز داری. ربات تلاش می‌کند پیام عبارت عبور را حذف کند."
        )
    elif action == "db:import":
        context.user_data["backup"] = {"step": "document", "deadline": time.monotonic() + 600}
        await message.reply_text("فایل پشتیبان ربات با پسوند .tvps را به‌صورت فایل بفرست. برای لغو /cancel را بزن.")


async def backup_document(update, context):
    if not private_operator(update):
        return
    state = context.user_data.get("backup", {})
    if state.get("step") != "document":
        return
    message = update.message
    if time.monotonic() >= state["deadline"]:
        clear(context)
        await message.reply_text("مهلت بارگذاری تمام شد. بازیابی را دوباره شروع کن.")
        return
    doc = message.document
    if not (doc.file_name or "").lower().endswith(database_backup.SUFFIX) or not (
        doc.file_size is not None and 0 < doc.file_size <= database_backup.MAX_SIZE
    ):
        await message.reply_text("یک فایل پشتیبان .tvps با حجم حداکثر ۸ مگابایت بفرست.")
        return
    try:
        telegram_file = await doc.get_file()
        data = await telegram_file.download_as_bytearray()
    except TelegramError:
        await message.reply_text("دریافت فایل از تلگرام ناموفق بود. دوباره بفرست.")
        return
    if len(data) > database_backup.MAX_SIZE or not data.startswith(database_backup.MAGIC):
        await message.reply_text("فایل معتبر نیست. فایل پشتیبان ربات را بفرست.")
        return
    state.update(step="import", document=bytes(data), deadline=time.monotonic() + 600)
    await message.reply_text("عبارت عبور فایل پشتیبان را بفرست. ربات تلاش می‌کند پیام را حذف کند.")


async def backup_text(update, context):
    state = context.user_data["backup"]
    message = update.message
    step = state["step"]
    if step in {"export", "import"}:
        await delete_secret_message(message)
    if time.monotonic() >= state["deadline"]:
        clear(context)
        await message.reply_text("مهلت این مرحله تمام شد. از منوی پشتیبان‌گیری دوباره شروع کن.")
        return
    if step not in {"export", "import"}:
        await message.reply_text("فایل را بفرست یا از دکمه‌های بازیابی استفاده کن. برای لغو /cancel را بزن.")
        return
    password = message.text
    if not 12 <= len(password) <= 256 or not password.strip():
        await message.reply_text("عبارت عبور را با ۱۲ تا ۲۵۶ کاراکتر بفرست.")
        return
    if step == "export":
        try:
            rows = database_backup.snapshot(ADMIN_DB)
            data = await asyncio.to_thread(database_backup.export_file, rows, SERVER_CIPHER, password)
        except (database_backup.BackupError, sqlite3.Error):
            await message.reply_text("ساخت بکاپ ناموفق بود. حجم داده یا کلید رمزگذاری را بررسی کن.")
            return
        clear(context)
        await message.reply_document(
            document=data, filename="telegram-vps-backup.tvps",
            caption="فایل رمزگذاری‌شدهٔ دیتابیس. برای بازیابی روی VPS جدید، فایل و عبارت عبور را لازم داری.",
        )
        return
    try:
        rows = await asyncio.to_thread(database_backup.restore_file, state["document"], password, SERVER_CIPHER)
    except database_backup.BackupDataError as error:
        await message.reply_text(
            f"رمز درست است، اما اطلاعات بخش {error.section} با بازیابی سازگار نیست. "
            "دیتابیس تغییر نکرد. فقط نام بخش را برای بررسی بفرست."
        )
        return
    except database_backup.BackupError:
        await message.reply_text("باز کردن فایل ممکن نشد. فقط رمز همان بک‌اپ را بدون فاصلهٔ اضافی بفرست. ممکن است فایل آسیب دیده باشد.")
        return
    confirmation = "db:apply:" + secrets.token_hex(8)
    state.clear()
    state.update(step="confirm", rows=rows, confirmation=confirmation, deadline=time.monotonic() + 600)
    await message.reply_text(
        f"بکاپ خوانده شد: {len(rows['servers'])} سرور ذخیره‌شده، "
        f"{len(rows['admins'])} ادمین اضافه‌شده و "
        f"{sum(len(rows[name]) for name in ('kamatera_accounts', 'kamatera_profiles', 'linode_accounts', 'linode_profiles', 'hetzner_projects', 'cloudflare_accounts', 'cloudflare_profiles', 'vultr_accounts', 'cherry_accounts', 'aws_accounts', 'mizbanertebat_accounts', 'doprax_accounts', 'nocthost_accounts', 'nanvps_orders', 'gcore_accounts', 'gcore_profiles'))} حساب سرویس.\n"
        "با تأیید، اطلاعات ذخیره‌شدهٔ فعلی ربات با اطلاعات این فایل جایگزین می‌شود. چرخه‌های خرید NanVPS پاک می‌شوند و باید دوباره تنظیم شوند.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("تأیید جایگزینی دیتابیس", callback_data=confirmation)],
            [InlineKeyboardButton("لغو", callback_data="cancel")],
        ]),
    )


VULTR_PROMPTS = {
    "region": "منطقهٔ Vultr را انتخاب کن.",
    "image": "سیستم‌عامل را انتخاب کن.",
    "plan": "پلن موجود در منطقه را انتخاب کن.",
    "servers": "یک سرور Vultr را انتخاب کن.",
}
VULTR_OPERATIONS = {**vultr.POWER, "delete": "حذف دائمی"}


def vultr_token(user_id):
    row = ADMIN_DB.execute("SELECT token FROM vultr_accounts WHERE user_id = ?", (user_id,)).fetchone()
    return SERVER_CIPHER.decrypt(row[0]).decode() if row else None


def vultr_keyboard(state, rows):
    return nonce_keyboard(state, rows, "vp")


async def vultr_picker(message, state, page=0):
    await show_cloud_picker(message, state, page, VULTR_PROMPTS[state["step"]], "vp", "منوی Vultr", "vultr")


async def show_vultr_instance(message, state, token):
    instance = await vultr.details(token, state["instance"])
    state.update(step="instance", label=str(instance.get("label") or instance["id"])[:120])
    ips = [value for key in ("main_ip", "v6_main_ip") if (value := instance.get(key)) and value not in {"0.0.0.0", "::"}]
    await message.reply_text(
        f"سرور: {state['label']}\nوضعیت ساخت: {instance.get('status') or '—'}\n"
        f"وضعیت برق: {instance.get('power_status') or '—'}\nمنطقه: {instance.get('region') or '—'}\n"
        f"پلن: {instance.get('plan') or '—'}\nIP: {', '.join(ips) or '—'}",
        reply_markup=datacenter_node_controls(state, vultr_keyboard(state, [
            [(label, operation) for operation, label in vultr.POWER.items()],
            [("🔑 رمز اولیه", "password"), ("🗑 حذف سرور", "delete")],
            [("🔄 تازه‌سازی", "refresh"), ("بازگشت به فهرست", "list")],
        ]), cloud_saved.public_address(ips)),
    )


async def show_vultr_password(message, state, password, title):
    buttons = list(vultr_keyboard(state, [[("جزئیات سرور", "refresh"), ("سرورهای موجود", "list")]]).inline_keyboard)
    if isinstance(password, str) and password:
        title += f"\n\nرمز اولیه:\n{password}"
        if len(password) <= 256:
            buttons.insert(0, [InlineKeyboardButton("کپی رمز", copy_text=CopyTextButton(password))])
    else:
        title += "\nVultr هنوز رمز اولیه را برنگردانده است. بعد از آماده‌شدن سرور «رمز اولیه» را بررسی کن."
    await message.reply_text(title, protect_content=bool(password), reply_markup=InlineKeyboardMarkup(buttons))


async def vultr_button(update, context):
    query = update.callback_query
    if not private_admin(update):
        await query.answer()
        return
    action = query.data
    state = context.user_data.get("vultr", {})
    if action.startswith("vp:"):
        _, nonce, action = action.split(":", 2)
        if nonce != state.get("nonce"):
            await query.answer("این منو بسته شده است.")
            return
    else:
        if action == "vu:new":
            clear_for_creation(context, "vultr")
        else:
            clear(context)
        state = {}
        context.user_data["vultr"] = state
    await query.answer()
    message = query.message
    if action == "vultr":
        await message.reply_text("مدیریت Vultr", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔑 ثبت یا تعویض API Key", callback_data="vu:key")],
            [InlineKeyboardButton("➕ ساخت VPS", callback_data="vu:new"),
             InlineKeyboardButton("🖥 سرورهای موجود", callback_data="vu:list")],
            [InlineKeyboardButton("بازگشت", callback_data="cancel")],
        ]))
        return
    if action == "vu:key":
        state["step"] = "key"
        await message.reply_text("API Key ولتر را بفرست. ربات تلاش می‌کند پیام حاوی کلید را حذف کند.")
        return
    try:
        token = vultr_token(update.effective_user.id)
    except InvalidToken:
        token = None
    if not token:
        await message.reply_text("ابتدا API Key ولتر را ثبت کن.")
        return
    try:
        if action == "vu:new":
            rows = await vultr.catalog("/regions", "regions")
            state.update(step="region", form={}, choices=[
                (row["id"], f"{row.get('city') or row['id']} · {row.get('country', row['id'])}") for row in rows
            ])
            await vultr_picker(message, state)
        elif action in {"vu:list", "list"}:
            rows = await vultr.catalog("/instances", "instances", token)
            state.update(step="servers", choices=[
                (row["id"], datacenter_server_label(
                    row.get("label") or row["id"], row.get("power_status") or row.get("status", "—"),
                    cloud_saved.instance_address("vultr", row),
                )) for row in rows
            ])
            await vultr_picker(message, state)
        elif action.startswith(("page:", "pick:")):
            verb, index = action.split(":")
            index = int(index)
            if verb == "page":
                if index * 8 < len(state["choices"]):
                    await vultr_picker(message, state, index)
            elif index < len(state["choices"]):
                await vultr_pick(message, state, token, index)
        elif action == "refresh":
            await show_vultr_instance(message, state, token)
        elif action == "password":
            instance = await vultr.details(token, state["instance"])
            await show_vultr_password(message, state, instance.get("default_password"), f"رمز اولیهٔ سرور {state['label']}")
        elif action in VULTR_OPERATIONS and state["step"] == "instance":
            state.update(step="operation_confirm", operation=action)
            text = f"«{VULTR_OPERATIONS[action]}» برای سرور «{state['label']}» با شناسهٔ {state['instance']} انجام شود؟"
            if action == "delete":
                text += "\nسرور و داده‌های روی دیسک آن برای همیشه حذف می‌شوند."
            await message.reply_text(
                text, reply_markup=vultr_keyboard(state, [[("تأیید", "confirm"), ("انصراف", "refresh")]]),
            )
        elif action == "confirm":
            await vultr_confirm(message, context, state, token, update.effective_user.id)
    except vultr.APIError as exc:
        text = "درخواست Vultr ناموفق بود."
        if action == "confirm" and (exc.status is None or exc.status >= 500):
            text = "نتیجهٔ درخواست مشخص نیست. پیش از تکرار، وضعیت را در فهرست سرورها بررسی کن."
        elif exc.status:
            text += f" HTTP {exc.status}"
        await message.reply_text(text, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("منوی Vultr", callback_data="vultr")],
        ]))


async def vultr_pick(message, state, token, index):
    value, label = state["choices"][index]
    step = state["step"]
    if step == "servers":
        state["instance"] = value
        await show_vultr_instance(message, state, token)
        return
    form = state["form"]
    if step == "region":
        plans, images = await vultr.region_options(value)
        if not plans or not images:
            await message.reply_text("در این منطقه پلن و ایمیج سازگار پیدا نشد. منطقهٔ دیگری انتخاب کن.")
            return
        form["region"] = value
        state.update(step="image", plans=plans, choices=[(row["id"], row["name"]) for row in images])
    elif step == "image":
        form["os_id"] = value
        state.update(step="plan", image=label, choices=[
            (plan, f"{plan['id']} · ${vultr.monthly_price(plan, form['region']):g}/mo") for plan in state["plans"]
        ])
    else:
        form["plan"] = value["id"]
        state.update(step="name", price=vultr.monthly_price(value, form["region"]))
        state.pop("nonce", None)
        await message.reply_text("نام VPS را بفرست. برای لغو /cancel را بزن.")
        return
    await vultr_picker(message, state)


async def vultr_confirm(message, context, state, token, user_id):
    state.pop("nonce", None)
    if state["step"] == "create_confirm":
        form = state["form"]
        if await offer_replacement(message, context, user_id, "vultr", form, token, image=state["image"]):
            return
        clear(context)
        instance = await vultr.create(token, form)
        storage = store_created_server(
            user_id, "vultr", instance["id"], form["region"], form["label"],
            instance=instance, password=instance.get("default_password"),
        )
        state = {"step": "instance", "instance": instance["id"], "label": form["label"]}
        context.user_data["vultr"] = state
        await show_vultr_password(message, state, instance.get("default_password"),
                                  f"درخواست ساخت VPS ثبت شد. شناسه: {instance['id']}\n{storage}")
        return
    operation = state["operation"]
    await vultr.change_instance(token, state["instance"], operation)
    if operation == "delete":
        clear(context)
        await message.reply_text("درخواست حذف VPS ثبت شد.", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("بازگشت به سرورها", callback_data="vu:list")],
        ]))
    else:
        await message.reply_text("درخواست تغییر وضعیت ثبت شد.", reply_markup=vultr_keyboard(state, [
            [("🔄 تازه‌سازی", "refresh"), ("بازگشت به فهرست", "list")],
        ]))


async def vultr_text(update, context):
    message = update.message
    state = context.user_data["vultr"]
    value = message.text.strip()
    step = state.get("step")
    if step == "key":
        await delete_secret_message(message)
        try:
            value = vultr.parse_api_key(value)
        except ValueError:
            await message.reply_text(
                "مقدار کامل API Key را در یک خط بفرست. نام‌هایی مثل mybot که در فهرست کلیدها می‌بینی، مقدار کلید نیستند."
            )
            return
        try:
            await vultr.verify_api_key(value)
        except vultr.APIError as exc:
            if exc.ip_restricted:
                reason = "Vultr دسترسی IP را رد کرد. IP عمومی خروجی VPS ربات را در Access Control List مجاز کن."
            elif exc.status in {401, 403}:
                reason = (
                    "Vultr دسترسی را رد کرد. مقدار کامل کلید، مجوز دسترسی به Instances و "
                    "مجاز بودن IP عمومی خروجی VPS ربات در Access Control List را بررسی کن."
                )
            elif exc.status == 429:
                reason = "Vultr تعداد درخواست‌ها را محدود کرده است. کمی بعد دوباره تلاش کن."
            elif exc.status is None or exc.status >= 500:
                reason = "ارتباط با API ولتر ناموفق بود. بعداً دوباره تلاش کن."
            else:
                reason = "Vultr درخواست بررسی کلید را نپذیرفت."
            if exc.status:
                reason += f" (HTTP {exc.status})"
            await message.reply_text(reason)
            return
        with ADMIN_DB:
            ADMIN_DB.execute(
                "INSERT INTO vultr_accounts VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET token=excluded.token",
                (update.effective_user.id, SERVER_CIPHER.encrypt(value.encode())),
            )
        clear(context)
        await message.reply_text("کلید Vultr تأیید و رمزگذاری شد.", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("منوی Vultr", callback_data="vultr")],
        ]))
    elif step == "name":
        if len(value) > 63 or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", value):
            await message.reply_text("نام را با حروف انگلیسی، عدد و خط تیره بفرست. با خط تیره شروع یا تمام نشود.")
            return
        form = state["form"]
        form.update(label=value, hostname=value)
        state["step"] = "create_confirm"
        await message.reply_text(
            f"نام: {value}\nمنطقه: {form['region']}\nسیستم‌عامل: {state['image']}\n"
            f"پلن: {form['plan']}\nقیمت اعلام‌شدهٔ پلن: ${state['price']:g} در ماه (USD)\n"
            f"شبکه: {'فقط IPv6' if form['plan'].endswith('-v6') else 'IPv4 عمومی'}",
            reply_markup=vultr_keyboard(state, [[(replacement_confirm_label(context), "confirm")],
                                                  [("انصراف", "list")]]),
        )
    else:
        await message.reply_text("از دکمه‌های همین مرحله استفاده کن یا /cancel را بزن.")


HOST_CHECKS_ACTIVE = set()


async def host_check_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    clear(context)
    if query.data == "host_checks":
        await query.message.reply_text("پینگ و اطلاعات IP", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🇮🇷 پینگ از ایران", callback_data="hc:ping"),
             InlineKeyboardButton("ℹ️ اطلاعات IP", callback_data="hc:info")],
            [InlineKeyboardButton("🕒 پایش دوره‌ای", callback_data="hc:monitor")],
            [InlineKeyboardButton("🌐 پایش IP ساب‌دامنه", callback_data="dw:menu")],
            [InlineKeyboardButton("📊 گزارش کیفیت ۲۴ ساعته", callback_data="quality:menu")],
            [InlineKeyboardButton("🔔 هشدار CPU و رم", callback_data="resource_watch")],
            [InlineKeyboardButton("بازگشت", callback_data="cancel")],
        ]))
        return
    context.user_data["host_check"] = query.data.split(":")[1]
    await query.message.reply_text("یک IP عمومی یا نام دامنه بفرست. برای لغو /cancel را بزن.")


async def dns_watch_menu(message, user_id):
    row = dns_watch.get(ADMIN_DB, user_id)
    rows = [[InlineKeyboardButton("✏️ تنظیم پایش" if row else "➕ تنظیم پایش", callback_data="dw:setup")]]
    text = "🌐 پایش IP ساب‌دامنه"
    if row:
        _, host, interval, due_at, _ = row
        date = datetime.fromtimestamp(due_at, ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M")
        text += f"\n{host}\nهر {interval / 3600:g} ساعت\nبررسی بعدی: {date} به وقت تهران"
        rows.append([InlineKeyboardButton("⏹ توقف پایش", callback_data="dw:stop")])
    rows.append([InlineKeyboardButton("بازگشت", callback_data="host_checks")])
    await message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))


async def dns_watch_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    clear(context)
    user_id = update.effective_user.id
    if query.data == "dw:setup":
        context.user_data["dns_watch"] = {"step": "hostname"}
        await query.message.reply_text("ساب‌دامنهٔ موردنظر را بفرست، مثلاً node.example.com.")
        return
    if query.data == "dw:stop":
        dns_watch.remove(ADMIN_DB, user_id)
        await query.message.reply_text("پایش IP متوقف شد.")
    await dns_watch_menu(query.message, user_id)


async def dns_watch_text(update, context):
    state = context.user_data["dns_watch"]
    message = update.message
    value = message.text.strip()
    if state["step"] == "hostname":
        try:
            state["hostname"] = ssl_domain(value)
        except ValueError:
            await message.reply_text("یک ساب‌دامنهٔ معتبر، بدون URL یا پورت، بفرست.")
            return
        state["step"] = "interval"
        await message.reply_text("هر چند ساعت گزارش بفرستم؟ عددی بین ۰٫۲۵ و ۷۲۰ بفرست. مثلاً ۳.")
        return
    try:
        value = value.replace("٫", ".")
        if not re.fullmatch(r"d{1,3}(?:.d{1,4})?", value):
            raise ValueError
        interval = int(Decimal(value) * 3600)
        if not host_monitor.MIN_INTERVAL <= interval <= host_monitor.MAX_INTERVAL:
            raise ValueError
    except (ValueError, InvalidOperation):
        await message.reply_text("یک عدد بین ۰٫۲۵ و ۷۲۰ ساعت بفرست.")
        return
    user_id = update.effective_user.id
    hostname = state["hostname"]
    addresses = await dns_watch.resolve(hostname)
    dns_watch.save(ADMIN_DB, user_id, hostname, interval, addresses)
    clear(context)
    await message.reply_text(dns_watch.report(hostname, addresses, None)[:3500])
    await dns_watch_menu(message, user_id)


async def run_dns_watch(bot, row):
    user_id, hostname, _, _, previous = row
    if not user_has_access(user_id):
        dns_watch.advance(ADMIN_DB, row)
        return
    addresses = await dns_watch.resolve(hostname)
    if not user_has_access(user_id) or dns_watch.get(ADMIN_DB, user_id) != row:
        return
    try:
        text = dns_watch.report(hostname, addresses, json.loads(previous) if previous is not None else None)
        await send_monitor_report(bot, user_id, text)
    except TelegramError:
        dns_watch.advance(ADMIN_DB, row, retry=True)
    else:
        dns_watch.advance(ADMIN_DB, row, addresses)


async def dns_watch_job(context):
    await asyncio.gather(*(run_dns_watch(context.bot, row) for row in dns_watch.due(ADMIN_DB)))


async def quality_menu(message, user_id):
    targets = node_quality.targets(ADMIN_DB, user_id)
    rows = [
        [InlineKeyboardButton("📊 نمایش گزارش", callback_data="quality:report")],
        [InlineKeyboardButton("➕ افزودن نود یا تونل", callback_data="quality:add")],
    ]
    rows.extend([
        [InlineKeyboardButton(f"حذف پایش {server_label(host, port, '')}"[:64], callback_data=f"quality:remove:{target_id}")]
        for target_id, host, port in targets
    ])
    await message.reply_text(
        "📊 کیفیت ۲۴ ساعته · تست TCP از ایران\n"
        "هر ۱۵ دقیقه دسترسی به پورت بررسی می‌شود. گزارش از زمان افزودن هر مقصد شروع می‌شود.",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def quality_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    clear(context)
    user_id = update.effective_user.id
    action = query.data
    message = query.message
    if action == "quality:add":
        if len(node_quality.targets(ADMIN_DB, user_id)) >= 10:
            await message.reply_text("حداکثر ۱۰ مقصد را می‌توانی پایش کنی.")
            return
        context.user_data["quality"] = True
        await message.reply_text("نام ساب‌دامنه یا IP و پورت کانفیگ را بفرست، مثلاً node.example.com:443")
        return
    if action.startswith("quality:remove:"):
        node_quality.remove(ADMIN_DB, user_id, int(action.rsplit(":", 1)[1]))
    if action == "quality:report":
        now = int(time.time())
        lines = ["📊 کیفیت اتصال TCP از ایران در ۲۴ ساعت گذشته"]
        for target_id, host, port in node_quality.targets(ADMIN_DB, user_id):
            ok, failed, latency, outages, unknown, count = node_quality.summary(ADMIN_DB, target_id, now)
            lines.append(f"\n{server_label(host, port, '')}")
            if not count:
                lines.append("هنوز نمونه‌ای ثبت نشده است.")
                continue
            rate = f"{ok / (ok + failed):.1%} ({ok}/{ok + failed})" if ok + failed else "نامشخص"
            speed = f"{latency:.0f} میلی‌ثانیه" if latency is not None else "—"
            lines.append(
                f"اتصال موفق: {rate} · میانگین زمان اتصال: {speed}\n"
                f"دوره‌های قطعی مشاهده‌شده: {outages} · بررسی نامشخص: {unknown} از {count}"
            )
        if len(lines) == 1:
            lines.append("اول یک مقصد برای پایش اضافه کن.")
        await send_monitor_report(context.bot, user_id, "\n".join(lines))
    await quality_menu(message, user_id)


async def quality_text(update, context):
    message = update.message
    user_id = update.effective_user.id
    value = message.text.strip()
    try:
        # The quality report measures the listener used by the configuration, so a port is required.
        if not re.fullmatch(r"(?:\[[a-fA-F0-9:.]+\]|[^\s:]+):[0-9]{1,5}", value):
            raise ValueError
        host, port = parse_address(value)
        host = host_checks.parse_host(host)
        if len(node_quality.targets(ADMIN_DB, user_id)) >= 10:
            await message.reply_text("حداکثر ۱۰ مقصد را می‌توانی پایش کنی.")
            return
        node_quality.add(ADMIN_DB, user_id, host, port)
    except ValueError:
        await message.reply_text("مقصد معتبر همراه پورت بفرست، مثلاً node.example.com:443 یا [2001:db8::1]:443.")
        return
    except sqlite3.IntegrityError:
        await message.reply_text("این مقصد از قبل در فهرست پایش است.")
        return
    clear(context)
    await message.reply_text("مقصد ذخیره شد. اولین نمونه تا نوبت بعدی زمان‌بند ثبت می‌شود.")
    await quality_menu(message, user_id)


async def quality_job(context):
    async def sample(row):
        ok = user_has_access(row[1])
        result = await node_quality.probe(row[2], row[3]) if ok else None
        if user_has_access(row[1]) or result is None:
            node_quality.save_sample(ADMIN_DB, row, result, int(time.time()))

    await asyncio.gather(*(sample(row) for row in node_quality.due(ADMIN_DB, int(time.time()))))


async def idle_servers_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    clear(context)
    rows = ADMIN_DB.execute("""
        SELECT s.id, s.host, n.name, w.status FROM servers s
        LEFT JOIN cloud_saved_names n ON n.server_id=s.id
        LEFT JOIN server_resource_watches w ON w.server_id=s.id
        WHERE s.user_id=? ORDER BY s.id
    """, (update.effective_user.id,)).fetchall()
    now = int(time.time())
    idle = []
    disabled = missing = 0
    for server_id, host, name, status in rows:
        if status is None:
            disabled += 1
            continue
        usage = resource_watch.daily_activity(ADMIN_DB, server_id, now)
        if status != "ok" or usage is None:
            missing += 1
            continue
        cpu, traffic = usage
        if cpu < 5 and traffic < 100 * 1024 ** 2:
            idle.append(f"• {(name or '')[:60]} {host[:253]}\nCPU: {cpu:.2f}٪ · ترافیک: {panel_usage_size(traffic)}")
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔔 انتخاب سرورها برای پایش CPU و رم", callback_data="resource_watch")],
        [InlineKeyboardButton("🔄 تازه‌سازی", callback_data="idle_servers"),
         InlineKeyboardButton("⬅️ دیتاسنترها", callback_data="datacenters")],
    ])
    summary = (
        f"💤 سرورهای کم‌مصرف: {len(idle)}\nمیانگین CPU زیر ۵٪ و مجموع ارسال و دریافت زیر ۱۰۰ MiB در حدود ۲۴ ساعت"
        f"\nآمار ناکافی یا اتصال ناموفق: {missing} · پایش خاموش: {disabled}"
        "\nبرای اولین گزارش، پایش سرور ذخیره‌شده را حداقل ۲۴ ساعت فعال بگذار."
    )
    for offset in range(0, max(1, len(idle)), 8):
        await query.message.reply_text("\n\n".join([summary, *idle[offset:offset + 8]]), reply_markup=keyboard)


async def resource_watch_menu(message, state, user_id, page=0):
    rows = ADMIN_DB.execute("""
        SELECT s.id, s.host, s.port, s.username, n.name, w.status
        FROM servers s
        LEFT JOIN cloud_saved_names n ON n.server_id = s.id
        LEFT JOIN server_resource_watches w ON w.server_id = s.id
        WHERE s.user_id = ? ORDER BY s.id DESC
    """, (user_id,)).fetchall()
    choices = []
    for server_id, host, port, username, name, status in rows:
        marker = "⚪" if status is None else "⚠️" if status == "unavailable" else "✅"
        label = f"{name} · {host}" if name else server_label(host, port, username)
        choices.append((server_id, f"{marker} {label}"))
    state["choices"] = choices
    page = min(page, max(0, (len(choices) - 1) // 8))
    await show_cloud_picker(
        message, state, page,
        "🔔 هشدار CPU و رم · ۸۵٪\nبرای روشن یا خاموش‌کردن پایش، سرور را انتخاب کن.\n"
        "✅ فعال · ⚪ خاموش · ⚠️ آخرین بررسی ناموفق\nبررسی هر پنج دقیقه از طریق SSH انجام می‌شود.",
        "rw", "پینگ و اطلاعات IP", "host_checks",
        empty_prompt="ابتدا سرورهای لینوکسی را با اتصال SSH موفق در «سرورهای من» ذخیره کن.",
    )


async def resource_watch_button(update, context):
    query = update.callback_query
    await query.answer()
    if not private_admin(update):
        return
    user_id = update.effective_user.id
    action = query.data
    if action == "resource_watch":
        clear(context)
        state = context.user_data["resource_watch"] = {}
        await resource_watch_menu(query.message, state, user_id)
        return
    state = context.user_data.get("resource_watch", {})
    _, nonce, verb, value = action.split(":")
    if nonce != state.get("nonce"):
        return
    index = int(value)
    if verb == "page":
        await resource_watch_menu(query.message, state, user_id, index)
        return
    if index >= len(state["choices"]):
        return
    server_id = state["choices"][index][0]
    row = ADMIN_DB.execute(
        "SELECT secret FROM servers WHERE id = ? AND user_id = ?", (server_id, user_id),
    ).fetchone()
    if row:
        with ADMIN_DB:
            removed = ADMIN_DB.execute(
                "DELETE FROM server_resource_watches WHERE server_id = ?", (server_id,),
            ).rowcount
            if not removed and (row[0] is not None or (user_id in OWNER_IDS and os.getenv("SSH_KEY_PATH"))):
                ADMIN_DB.execute(
                    "INSERT INTO server_resource_watches (server_id, next_at) VALUES (?, ?)",
                    (server_id, int(time.time())),
                )
        if not removed and row[0] is None and not (user_id in OWNER_IDS and os.getenv("SSH_KEY_PATH")):
            await query.message.reply_text("اول یک‌بار با رمز یا کلید SSH به این سرور وصل شو تا اطلاعات ورود ذخیره شود.")
    await resource_watch_menu(query.message, state, user_id, index // 8)


def read_remote_resources(host, port, username, secret):
    password, pkey = ssh_auth.decode(SERVER_CIPHER.decrypt(secret) if secret is not None else None)
    client = connect(host, port, username, password, pkey)
    try:
        code, output = run(client, resource_watch.ACTIVITY_COMMAND, timeout=12)
        if code:
            raise ValueError("Linux resource read failed")
        cpu, ram = resource_watch.parse("\n".join(output.splitlines()[:4]))
        try:
            sample = resource_watch.activity(output)
        except (ValueError, IndexError):
            sample = None
        return cpu, ram, sample
    finally:
        client.close()


async def run_resource_watch(bot, row):
    server_id, user_id, host, port, username, secret, next_at, alerted = row
    state = "unavailable"
    sample = None
    if user_has_access(user_id) and (secret is not None or (user_id in OWNER_IDS and os.getenv("SSH_KEY_PATH"))):
        try:
            cpu, ram, sample = await asyncio.to_thread(read_remote_resources, host, port, username, secret)
        except (OSError, EOFError, ValueError, TypeError, KeyError, InvalidToken, UnsupportedAlgorithm, paramiko.SSHException):
            pass
        else:
            state = "ok"
            current = resource_watch.high_metrics(cpu, ram)
            crossed = current & ~alerted
            alerted &= current
            if crossed and user_has_access(user_id) and ADMIN_DB.execute(
                "SELECT 1 FROM server_resource_watches WHERE server_id = ? AND next_at = ?", (server_id, next_at),
            ).fetchone():
                label = "CPU و رم" if crossed == 3 else "CPU" if crossed == 1 else "رم"
                try:
                    await bot.send_message(
                        chat_id=user_id,
                        text=f"🚨 هشدار مصرف {label}\n{server_label(host, port, username)}\nCPU: {cpu:.1f}٪ · رم: {ram:.1f}٪",
                    )
                except TelegramError:
                    pass
                else:
                    alerted |= crossed
    with ADMIN_DB:
        updated = ADMIN_DB.execute("""
            UPDATE server_resource_watches SET next_at = ?, alerted = ?, status = ?
            WHERE server_id = ? AND next_at = ?
        """, (int(time.time()) + resource_watch.INTERVAL, alerted, state, server_id, next_at))
        if updated.rowcount and state == "ok" and sample:
            resource_watch.record_activity(ADMIN_DB, server_id, int(time.time()), sample)


async def resource_watch_job(context):
    rows = ADMIN_DB.execute("""
        SELECT s.id, s.user_id, s.host, s.port, s.username, s.secret, w.next_at, w.alerted
        FROM server_resource_watches w JOIN servers s ON s.id = w.server_id
        WHERE w.next_at <= ? ORDER BY w.next_at, s.id LIMIT 6
    """, (int(time.time()),)).fetchall()
    await asyncio.gather(*(run_resource_watch(context.bot, row) for row in rows))


async def host_check_text(update, context):
    message = update.message
    try:
        host = host_checks.parse_host(message.text)
    except ValueError:
        await message.reply_text("فقط یک IP عمومی یا نام دامنه بفرست، بدون پورت یا آدرس کامل URL.")
        return
    user_id = update.effective_user.id
    if user_id in HOST_CHECKS_ACTIVE:
        await message.reply_text("هنوز درخواست قبلی‌ات در حال اجراست.")
        return
    action = context.user_data["host_check"]
    await temporary_reply(message, "در حال بررسی…")
    clear(context)
    HOST_CHECKS_ACTIVE.add(user_id)
    context.application.create_task(run_host_check(message, user_id, action, host), update=update)


async def run_host_check(message, user_id, action, host):
    try:
        if action == "ping":
            nodes, results = await host_checks.ping_iran(host)
            if not nodes:
                text = "در حال حاضر هیچ نود ایرانی برای پینگ در دسترس نیست."
            else:
                lines = [f"🇮🇷 پینگ {host} از ایران"]
                for node, city in sorted(nodes.items()):
                    summary = host_checks.ping_summary(results.get(node))
                    lines.append(f"{city} ({node.split('.')[0]}): {summary}")
                text = "\n".join(lines)
        else:
            rows = await host_checks.ip_information(host)
            if not rows:
                text = "برای این مقصد IP عمومی پیدا نشد."
            else:
                sections = [f"ℹ️ اطلاعات IP · {host}"]
                for ip, info in rows:
                    if not info:
                        sections.append(f"IP: {ip}\nاطلاعات موقعیت و شبکه در دسترس نیست.")
                        continue
                    connection = info.get("connection") or {}
                    location = "، ".join(str(info[key])[:100] for key in ("country", "region", "city") if info.get(key))
                    asn = connection.get("asn")
                    organization = str(connection.get("org") or connection.get("isp") or "—")[:180]
                    sections.append(
                        f"IP: {ip}\nموقعیت تقریبی: {location or '—'}\n"
                        f"شبکه: {('AS' + str(asn)) if asn else '—'} · {organization}"
                    )
                text = "\n\n".join(sections) + "\n\nمنبع اطلاعات IP: ipwho.is"
        await message.reply_text(text, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("بررسی دوباره", callback_data=f"hc:{action}"),
             InlineKeyboardButton("بازگشت", callback_data="host_checks")],
        ]))
    except host_checks.CheckError:
        await message.reply_text("دریافت نتیجه ناموفق بود. کمی بعد دوباره امتحان کن.")
    finally:
        HOST_CHECKS_ACTIVE.discard(user_id)


HOST_MONITORS_ACTIVE = set()


async def host_monitor_menu(message, state, user_id, page=0):
    hosts, next_at = host_monitor.get(ADMIN_DB, user_id)
    state.update(step="list", hosts=hosts)
    offset = page * 8
    rows = [[("➕ افزودن ساب‌دامنه", "add"), ("⚡ تست درجا", "test")], [("⏱ فاصلهٔ پایش", "interval")]]
    rows.extend([(f"🗑 {host[:60]}", f"remove:{index}")] for index, host in enumerate(hosts[offset:offset + 8], offset))
    nav = []
    if page:
        nav.append(("قبلی", f"page:{page - 1}"))
    if offset + 8 < len(hosts):
        nav.append(("بعدی", f"page:{page + 1}"))
    if nav:
        rows.append(nav)
    keyboard = nonce_keyboard(state, rows, "hm")
    text = f"پایش از ایران هر {host_monitor.interval(ADMIN_DB, user_id) / 3600:g} ساعت · {len(hosts)} مقصد"
    if next_at:
        date = datetime.fromtimestamp(next_at, ZoneInfo("Asia/Tehran"))
        text += f"\nبررسی بعدی: {date:%Y-%m-%d %H:%M} به وقت تهران"
    if hosts:
        text += "\nبرای حذف یک مقصد، دکمهٔ 🗑 کنار نام آن را بزن."
    await message.reply_text(text, reply_markup=InlineKeyboardMarkup([
        *keyboard.inline_keyboard,
        [InlineKeyboardButton("🔁 برنامه‌های جایگزینی نود", callback_data="replacement_list")],
        [InlineKeyboardButton("بازگشت", callback_data="host_checks")],
    ]))


async def host_monitor_button(update, context):
    query = update.callback_query
    if not private_admin(update):
        await query.answer()
        return
    user_id = update.effective_user.id
    message = query.message
    if query.data == "hc:monitor":
        await query.answer()
        clear(context)
        state = context.user_data["host_monitor"] = {}
        await host_monitor_menu(message, state, user_id)
        return
    state = context.user_data.get("host_monitor", {})
    _, nonce, action = query.data.split(":", 2)
    if nonce != state.get("nonce"):
        await query.answer("این منو بسته شده است.")
        return
    await query.answer()
    if action == "add":
        state.pop("nonce", None)
        state["step"] = "add"
        await message.reply_text("ساب‌دامنه‌ها را یک‌به‌یک در خط‌های جداگانه بفرست. برای لغو /cancel را بزن.")
    elif action == "interval":
        state.pop("nonce", None)
        state["step"] = "interval"
        await message.reply_text("فاصلهٔ پایش را به ساعت بفرست، مثلاً ۱.۵. حداقل ۰.۲۵ و حداکثر ۷۲۰ ساعت.")
    elif action == "test":
        hosts, _ = host_monitor.get(ADMIN_DB, user_id)
        if not hosts:
            await message.reply_text("اول یک ساب‌دامنه به فهرست پایش اضافه کن.")
            return
        if user_id in HOST_MONITORS_ACTIVE:
            await message.reply_text("یک بررسی در حال اجراست.")
            return
        await temporary_reply(message, "تست درجا شروع شد. گزارش در همین چت ارسال می‌شود.")
        HOST_MONITORS_ACTIVE.add(user_id)
        context.application.create_task(run_host_monitor(context.bot, user_id, hosts), update=update)
    else:
        verb, value = action.split(":")
        index = int(value)
        if verb == "page":
            await host_monitor_menu(message, state, user_id, index)
        elif index < len(state["hosts"]):
            host = state["hosts"][index]
            hosts, _ = host_monitor.get(ADMIN_DB, user_id)
            host_monitor.save(ADMIN_DB, user_id, [item for item in hosts if item != host])
            await host_monitor_menu(message, state, user_id)


async def host_monitor_text(update, context):
    state = context.user_data["host_monitor"]
    message = update.message
    if state.get("step") == "interval":
        try:
            value = message.text.strip().replace("٫", ".")
            if not re.fullmatch(r"\d{1,3}(?:\.\d{1,4})?", value):
                raise ValueError
            seconds = int(Decimal(value) * 3600)
            host_monitor.set_interval(ADMIN_DB, update.effective_user.id, seconds)
        except (ValueError, InvalidOperation):
            await message.reply_text("یک عدد بین ۰.۲۵ و ۷۲۰ ساعت بفرست.")
            return
        await host_monitor_menu(message, state, update.effective_user.id)
        return
    if state.get("step") != "add":
        await message.reply_text("برای مدیریت پایش از دکمه‌ها استفاده کن.")
        return
    try:
        targets = [host_checks.parse_host(item) for item in message.text.split()]
        if not targets:
            raise ValueError
    except ValueError:
        await message.reply_text("یک یا چند ساب‌دامنه یا IP عمومی معتبر بفرست، بدون URL یا پورت.")
        return
    user_id = update.effective_user.id
    existing, _ = host_monitor.get(ADMIN_DB, user_id)
    host_monitor.save(ADMIN_DB, user_id, list(dict.fromkeys(existing + targets)))
    await host_monitor_menu(message, state, user_id)


async def send_monitor_report(bot, user_id, text):
    chunk = ""
    for line in text.splitlines(keepends=True):
        if len(chunk) + len(line) > 3500:
            await bot.send_message(chat_id=user_id, text=chunk.rstrip())
            chunk = ""
        chunk += line
    if chunk:
        await bot.send_message(chat_id=user_id, text=chunk.rstrip())


async def run_host_monitor(bot, user_id, hosts, due_at=None):
    try:
        result = await host_monitor.run(hosts)
        if not user_has_access(user_id):
            return
        current, current_due = host_monitor.get(ADMIN_DB, user_id)
        if current != hosts or (due_at is not None and current_due != due_at):
            return
        title = "📡 گزارش پایش دوره‌ای" if due_at is not None else "⚡ نتیجهٔ تست درجا"
        await send_monitor_report(bot, user_id, f"{title}\n\n{host_monitor.report(result)}")
        if due_at is not None:
            host_monitor.move_due(ADMIN_DB, user_id, due_at)
    except TelegramError:
        if due_at is not None:
            host_monitor.move_due(ADMIN_DB, user_id, due_at, retry=True)
        else:
            raise
    finally:
        HOST_MONITORS_ACTIVE.discard(user_id)


async def host_monitor_job(context):
    runs = []
    for (user_id,) in host_monitor.due(ADMIN_DB):
        if user_id in HOST_MONITORS_ACTIVE:
            continue
        hosts, due_at = host_monitor.get(ADMIN_DB, user_id)
        if not user_has_access(user_id):
            host_monitor.move_due(ADMIN_DB, user_id, due_at)
            continue
        HOST_MONITORS_ACTIVE.add(user_id)
        runs.append(run_host_monitor(context.bot, user_id, hosts, due_at))
    await asyncio.gather(*runs)


CHERRY_PROMPTS = {
    "team": "تیم Cherry Servers را انتخاب کن.",
    "project": "پروژه را انتخاب کن.",
    "region": "دیتاسنتر را انتخاب کن.",
    "plan": "یک پلن مجازی موجود را انتخاب کن.",
    "image": "سیستم‌عامل را انتخاب کن.",
    "cycle": "دورهٔ پرداخت را انتخاب کن.",
    "servers": "سرور پروژه را انتخاب کن.",
}
CHERRY_OPERATIONS = {**cherry.POWER, "delete": "حذف دائمی"}


def cherry_token(user_id):
    row = ADMIN_DB.execute("SELECT token FROM cherry_accounts WHERE user_id = ?", (user_id,)).fetchone()
    return SERVER_CIPHER.decrypt(row[0]).decode() if row else None


def cherry_keyboard(state, rows):
    return nonce_keyboard(state, rows, "chp")


async def cherry_picker(message, state, page=0):
    await show_cloud_picker(message, state, page, CHERRY_PROMPTS[state["step"]], "chp", "منوی Cherry Servers", "cherry")


def cherry_price_label(cycle, price):
    period = "ساعتی" if cycle == "hourly" else "ماهانه"
    tax = "با مالیات" if price.get("taxed") else "بدون مالیات"
    return f"{period}: {price['price']:g} {price['currency']} · {tax}"


async def show_cherry_server(message, state, token):
    server = await cherry.details(token, state["instance"])
    state.update(step="instance", label=str(server.get("hostname") or server.get("name") or server["id"])[:120])
    addresses = [
        entry["address"] for entry in server.get("ip_addresses") or []
        if isinstance(entry, dict) and isinstance(entry.get("address"), str)
    ]
    region = server.get("region") or {}
    await message.reply_text(
        f"سرور: {state['label']}\nوضعیت: {server.get('status') or server.get('state') or '—'}\n"
        f"دیتاسنتر: {region.get('location') or region.get('slug') or '—'}\nIP: {', '.join(addresses)[:1500] or '—'}",
        reply_markup=datacenter_node_controls(state, cherry_keyboard(state, [
            [(caption, action) for action, caption in cherry.POWER.items()],
            [("🔑 رمز اولیه", "password"), ("🗑 حذف سرور", "delete")],
            [("🔄 تازه‌سازی", "refresh"), ("بازگشت به فهرست", "list")],
        ]), cloud_saved.instance_address("cherry", server)),
    )


async def show_cherry_password(message, state, server, title):
    password = server.get("password")
    keyboard = list(cherry_keyboard(state, [[("جزئیات سرور", "refresh"), ("سرورهای پروژه", "list")]]).inline_keyboard)
    if isinstance(password, str) and password:
        title += f"\n\nکاربر: {server.get('username') or 'root'}\nرمز اولیه:\n{password}"
        if len(password) <= 256:
            keyboard.insert(0, [InlineKeyboardButton("کپی رمز", copy_text=CopyTextButton(password))])
    else:
        title += "\nAPI هنوز رمز اولیه‌ای برنگردانده است. بعد از آماده‌شدن سرور می‌توانی دوباره بررسی کنی."
    await message.reply_text(title, protect_content=bool(password), reply_markup=InlineKeyboardMarkup(keyboard))


async def show_cherry_balance(message, state, token):
    name, balances = await cherry.team_balance(token, state["team"])
    state["step"] = "balance"
    lines = [
        f"💳 موجودی Cherry Servers · {name}",
        f"اعتبار حساب: {balances.get('account', 'اعلام نشده')}",
    ]
    if "promo" in balances:
        lines.append(f"اعتبار تشویقی: {balances['promo']}")
    await message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup([
            *cherry_keyboard(state, [[("🔄 تازه‌سازی موجودی", "balance")]]).inline_keyboard,
            [InlineKeyboardButton("انتخاب تیم", callback_data="ch:balance")],
        ]),
    )


async def cherry_button(update, context):
    query = update.callback_query
    if not private_admin(update):
        await query.answer()
        return
    user_id = update.effective_user.id
    message = query.message
    state = context.user_data.get("cherry", {})
    action = query.data
    if action.startswith("chp:"):
        _, nonce, action = action.split(":", 2)
        if nonce != state.get("nonce"):
            await query.answer("این منو بسته شده است.")
            return
    else:
        if action == "ch:new":
            clear_for_creation(context, "cherry")
        else:
            clear(context)
        state = context.user_data["cherry"] = {}
    await query.answer()
    if action == "cherry":
        await message.reply_text("مدیریت Cherry Servers", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔑 ثبت یا تعویض توکن API", callback_data="ch:key")],
            [InlineKeyboardButton("💳 موجودی حساب", callback_data="ch:balance")],
            [InlineKeyboardButton("➕ ساخت VPS", callback_data="ch:new"),
             InlineKeyboardButton("🖥 سرورهای موجود", callback_data="ch:servers")],
        ]))
        return
    if action == "ch:key":
        state["step"] = "key"
        await message.reply_text("توکن API پنل Cherry Servers را بفرست. ربات تلاش می‌کند پیام توکن را حذف کند.")
        return
    try:
        token = cherry_token(user_id)
    except InvalidToken:
        token = None
    if not token:
        await message.reply_text("ابتدا توکن Cherry Servers را ثبت کن.")
        return
    try:
        if action in {"ch:new", "ch:servers", "ch:balance"}:
            teams = await cherry.catalog("/teams", token)
            state.update(step="team", mode=action, form={}, choices=[
                (row["id"], str(row.get("name") or row["id"])) for row in teams
            ])
            await cherry_picker(message, state)
        elif action.startswith(("pick:", "page:")):
            verb, raw = action.split(":")
            index = int(raw)
            if verb == "page":
                if index * 8 < len(state["choices"]):
                    await cherry_picker(message, state, index)
            elif index < len(state["choices"]):
                await cherry_pick(message, state, token, index)
        elif action == "balance":
            await show_cherry_balance(message, state, token)
        elif action == "list":
            await cherry_list_servers(message, state, token)
        elif action == "refresh":
            await show_cherry_server(message, state, token)
        elif action == "password":
            server = await cherry.details(token, state["instance"])
            await show_cherry_password(message, state, server, f"سرور: {state['label']}")
        elif action in CHERRY_OPERATIONS and state["step"] == "instance":
            state.update(step="operation_confirm", operation=action)
            text = f"«{CHERRY_OPERATIONS[action]}» برای سرور «{state['label']}» با شناسهٔ {state['instance']} انجام شود؟"
            if action == "delete":
                text += "\nسرور و داده‌های روی دیسک آن برای همیشه حذف می‌شوند."
            await message.reply_text(text, reply_markup=cherry_keyboard(state, [[("تأیید", "confirm"), ("انصراف", "refresh")]]))
        elif action == "confirm":
            await cherry_confirm(message, context, state, token, user_id)
    except cherry.APIError as exc:
        text = "درخواست Cherry Servers ناموفق بود."
        if action == "confirm" and (exc.status is None or exc.status >= 500):
            text = "نتیجهٔ درخواست مشخص نیست. قبل از تکرار، فهرست سرورها یا پنل Cherry Servers را بررسی کن."
        elif exc.status:
            text += f" HTTP {exc.status}"
        await message.reply_text(text)


async def cherry_list_servers(message, state, token):
    rows = await cherry.catalog(f"/projects/{state['project']}/servers", token)
    state.update(step="servers", choices=[
        (row["id"], datacenter_server_label(
            row.get("hostname") or row.get("name") or row["id"], row.get("status", "—"),
            cloud_saved.instance_address("cherry", row),
        )) for row in rows
    ])
    await cherry_picker(message, state)


async def cherry_pick(message, state, token, index):
    value, label = state["choices"][index]
    step = state["step"]
    form = state["form"]
    if step == "team":
        if state["mode"] == "ch:balance":
            state["team"] = int(value)
            await show_cherry_balance(message, state, token)
            return
        projects = await cherry.catalog(f"/teams/{int(value)}/projects", token)
        state.update(team=int(value), step="project", choices=[
            (row["id"], str(row.get("name") or row["id"])) for row in projects
        ])
    elif step == "project":
        state.update(project=int(value), project_name=label)
        if state["mode"] == "ch:servers":
            await cherry_list_servers(message, state, token)
            return
        regions = await cherry.catalog("/regions", token)
        state.update(step="region", choices=[
            (row["slug"], f"{row.get('location') or row.get('name') or row['slug']} · {row['slug']}") for row in regions
        ])
    elif step == "region":
        plans = await cherry.plans(token, state["team"], value)
        if not plans:
            await message.reply_text("این دیتاسنتر پلن مجازی با قیمت قابل نمایش ندارد. منطقهٔ دیگری را انتخاب کن.")
            return
        form["region"] = value
        state.update(step="plan", choices=[(row, str(row.get("name") or row["slug"])) for row in plans])
    elif step == "plan":
        images = await cherry.images(token, state["team"], value["slug"])
        if not images:
            await message.reply_text("ایمیج لینوکسی بدون هزینهٔ جداگانه پیدا نشد. پلن دیگری را انتخاب کن.")
            return
        form["plan"] = value["slug"]
        state.update(step="image", plan_prices=cherry.prices(value), plan_label=label, choices=[
            (row["slug"], str(row.get("name") or row["slug"])) for row in images
        ])
    elif step == "image":
        form["image"] = value
        state.update(step="cycle", image_label=label, choices=[
            (cycle, cherry_price_label(cycle, price)) for cycle, price in state["plan_prices"].items()
        ])
    elif step == "cycle":
        form["cycle"] = value
        state.update(step="name", price_label=label)
        state.pop("nonce", None)
        await message.reply_text("نام VPS را بفرست. برای لغو /cancel را بزن.")
        return
    elif step == "servers":
        state["instance"] = value
        await show_cherry_server(message, state, token)
        return
    await cherry_picker(message, state)


async def cherry_confirm(message, context, state, token, user_id):
    state.pop("nonce", None)
    if state["step"] == "create_confirm":
        form = state["form"]
        if await offer_replacement(message, context, user_id, "cherry", form, token, project=state["project"], image=state["image_label"]):
            return
        server = await cherry.create(token, state["project"], form)
        storage = store_created_server(
            user_id, "cherry", server["id"], form["region"], form["hostname"], instance=server,
            password=server.get("password"), username=server.get("username") or "root",
        )
        state.update(step="instance", instance=server["id"], label=form["hostname"])
        await show_cherry_password(message, state, server, f"درخواست ساخت VPS ثبت شد. شناسه: {server['id']}\n{storage}")
        return
    operation = state["operation"]
    await cherry.change_server(token, state["instance"], operation)
    if operation == "delete":
        rows = [[("بازگشت به فهرست", "list")]]
        title = "درخواست حذف VPS ثبت شد."
    else:
        rows = [[("🔄 تازه‌سازی وضعیت", "refresh"), ("بازگشت به فهرست", "list")]]
        title = "درخواست تغییر وضعیت ثبت شد."
    await message.reply_text(title, reply_markup=cherry_keyboard(state, rows))


async def cherry_text(update, context):
    message = update.message
    state = context.user_data["cherry"]
    value = message.text.strip()
    if state.get("step") == "key":
        await delete_secret_message(message)
        value = re.sub(r"^Bearer\s+", "", value, flags=re.IGNORECASE)
        if not re.fullmatch(r"[A-Za-z0-9._~+/=\-]{16,4096}", value):
            await message.reply_text("مقدار کامل توکن را در یک خط بفرست.")
            return
        try:
            result = await cherry.request("GET", "/teams", value, params={"limit": 1})
            if not isinstance(result, list):
                raise cherry.APIError()
        except cherry.APIError as exc:
            suffix = f" (HTTP {exc.status})" if exc.status else ""
            await message.reply_text(f"توکن تأیید نشد. دسترسی توکن به تیم‌ها را بررسی کن.{suffix}")
            return
        with ADMIN_DB:
            ADMIN_DB.execute(
                "INSERT INTO cherry_accounts VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET token=excluded.token",
                (update.effective_user.id, SERVER_CIPHER.encrypt(value.encode())),
            )
        clear(context)
        await message.reply_text("توکن Cherry Servers تأیید و رمزگذاری شد.", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("منوی Cherry Servers", callback_data="cherry")],
        ]))
    elif state.get("step") == "name":
        if len(value) > 63 or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", value):
            await message.reply_text("نام VPS را با حروف انگلیسی، عدد و خط تیره بفرست. با خط تیره شروع یا تمام نشود.")
            return
        form = state["form"]
        form["hostname"] = value
        state["step"] = "create_confirm"
        await message.reply_text(
            f"نام: {value}\nپروژه: {state['project_name']}\nدیتاسنتر: {form['region']}\n"
            f"سیستم‌عامل: {state['image_label']}\nپلن: {state['plan_label']}\nقیمت پلن: {state['price_label']}",
            reply_markup=cherry_keyboard(state, [[(replacement_confirm_label(context), "confirm")]]),
        )
    else:
        await message.reply_text("از دکمه‌های همین مرحله استفاده کن یا /cancel را بزن.")


def replacement_confirm_label(context):
    if context.user_data.get("replacement", {}).get("provider"):
        return "ادامهٔ تنظیم جایگزینی"
    return "تأیید ساخت و هزینه"


REPLACEMENT_CHECKS = set()
REPLACEMENT_ERRORS = (
    kamatera.APIError, linode.APIError, hetzner.APIError, vultr.APIError, cherry.APIError,
    cloudflare.APIError, InvalidToken,
)
REPLACEMENT_START = {
    "hetzner": "hetzner", "linode": "li:new", "kamatera": "km:new", "vultr": "vu:new", "cherry": "ch:new",
}
REPLACEMENT_STATUS = {
    "watching": "منتظر پایش", "creating": "در حال ثبت ساخت", "provisioning": "در انتظار VPS",
    "installing": "در حال نصب نود", "deleting": "در حال درخواست حذف", "done": "انجام شد",
    "failed": "متوقف با خطا", "cancelled": "لغوشده",
}


def clear_for_creation(context, provider):
    draft = context.user_data.get("replacement")
    clear(context)
    if draft and draft.get("provider") == provider:
        context.user_data["replacement"] = draft


async def replacement_token(rule):
    if rule.provider == "kamatera":
        return await kamatera_token(rule.user_id, rule.account_id)
    if rule.provider == "hetzner":
        return hetzner_token(rule.user_id, rule.account_id)
    if rule.provider == "linode":
        return linode_token(rule.user_id, rule.account_id)
    return {"vultr": vultr_token, "cherry": cherry_token}[rule.provider](rule.user_id)


async def replacement_servers(rule, token):
    if rule.provider == "hetzner":
        return await hetzner.catalog(token, "servers")
    if rule.provider == "kamatera":
        return await kamatera.list_servers(token)
    if rule.provider == "linode":
        return await linode.catalog("/linode/instances", token)
    if rule.provider == "vultr":
        return await vultr.catalog("/instances", "instances", token)
    return await cherry.catalog(f"/projects/{rule.project_id}/servers", token)


async def replacement_details(rule, token, remote_id):
    if rule.provider in {"linode", "hetzner", "cherry"}:
        remote_id = int(remote_id)
    if rule.provider == "hetzner":
        return await hetzner.server_details(token, remote_id)
    if rule.provider == "kamatera":
        return await kamatera.server_details(token, remote_id)
    return await {"linode": linode.details, "vultr": vultr.details, "cherry": cherry.details}[rule.provider](token, remote_id)


def replacement_region(provider, row):
    value = row.get("datacenter") if provider == "kamatera" else row.get("region")
    if provider == "hetzner":
        value = row.get("location") or (row.get("datacenter") or {}).get("location")
    if isinstance(value, dict):
        return value.get("slug") or value.get("name")
    return value


def replacement_ips(provider, row):
    if provider == "linode":
        values = [*(row.get("ipv4") or []), row.get("ipv6")]
    elif provider == "hetzner":
        net = row.get("public_net") or {}
        values = [(net.get(key) or {}).get("ip") for key in ("ipv4", "ipv6")]
    elif provider == "kamatera":
        values = [ip for entry in row.get("networks") or [] for ip in entry.get("ips") or []]
    elif provider == "cherry":
        values = [entry.get("address") for entry in row.get("ip_addresses") or []]
    else:
        values = [row.get("main_ip"), row.get("v6_main_ip")]
    return {address for value in values if (address := cloud_saved.public_address([value]))}


async def replacement_find_old(rule, token, region):
    candidates = []
    for row in await replacement_servers(rule, token):
        if str(replacement_region(rule.provider, row)).casefold() != region.casefold():
            continue
        if rule.provider == "kamatera":
            row = await replacement_details(rule, token, row["id"])
        if rule.target in replacement_ips(rule.provider, row):
            candidates.append(str(row["id"]))
    return candidates[0] if len(candidates) == 1 else None


async def offer_replacement(message, context, user_id, provider, form, token, *, account=None, project=None, image=""):
    draft = context.user_data.get("replacement")
    if not draft or draft.get("provider") != provider:
        return False
    if "windows" in image.casefold() or (provider == "cherry" and "bsd" in image.casefold()):
        await message.reply_text("برای نصب خودکار نود، یک ایمیج لینوکسی سازگار با نصب‌کنندهٔ پاسارگارد انتخاب کن.")
        return True
    region = form[replacement.REGION_KEY.get(provider, "region")]
    probe = replacement.Rule(0, user_id, draft["rotation_id"], draft["target"], provider,
                             account, project, None, None, "", 0, None, 0, 0, "")
    try:
        old_id = await replacement_find_old(probe, token, region)
    except REPLACEMENT_ERRORS:
        old_id = None
    draft.update(account=account, project=project, form=dict(form), old_id=old_id)
    rows = [[("سرور قبلی را نگه دار", "keep")]]
    text = (
        f"IP مورد پایش: {draft['target']}\nسرویس: {replacement.PROVIDERS[provider]} · دیتاسنتر: {region}\n"
        "تأیید، یک برنامهٔ یک‌بارمصرف ثبت می‌کند. پس از بی‌پاسخ‌ماندن پینگ و تأیید دوبارهٔ آن، "
        "حداکثر یک VPS هزینه‌دار ساخته می‌شود و نصب نود شروع می‌شود. رکورد Cloudflare عوض نمی‌شود."
    )
    if old_id:
        rows.append([("بعد از آماده‌شدن نود، حذف کن", "auto")])
        text += f"\nشناسهٔ سرور قبلی: {old_id}. حذف خودکار می‌تواند DNS را روی IP قدیمی و غیرفعال بگذارد."
    else:
        text += "\nسرور قبلی در این حساب و دیتاسنتر به‌صورت یکتا پیدا نشد. حذف آن دستی خواهد بود."
    await message.reply_text(text, reply_markup=nonce_keyboard(draft, rows, "rp"))
    return True


async def replacement_menu(message, state, user_id, page=0):
    state.update(mode="list", choices=[
        (rule_id, f"{target} · {replacement.PROVIDERS.get(provider, provider)} · {REPLACEMENT_STATUS.get(status, status)}")
        for rule_id, target, provider, status in replacement.for_user(ADMIN_DB, user_id)
    ])
    await show_cloud_picker(
        message, state, page, "برنامه‌های جایگزینی نود", "rp", "پایش IP", "hc:monitor",
        extra_buttons=([InlineKeyboardButton("➕ افزودن IP", callback_data="replacement_add")],),
        empty_prompt="هنوز برنامه‌ای ثبت نشده است. با «افزودن IP» شروع کن.",
    )


async def replacement_choose_provider(message, draft, target):
    draft.update(target=target, mode="provider")
    await message.reply_text(
        f"IP مورد پایش: {target}\nسرویس ساخت VPS جایگزین را انتخاب کن.",
        reply_markup=nonce_keyboard(
            draft, [[(caption, f"provider:{provider}")] for provider, caption in replacement.PROVIDERS.items()], "rp",
        ),
    )


async def replacement_ip_text(update, context):
    message = update.message
    target = cloud_saved.public_address([message.text.strip()])
    if target is None or "/" in message.text or "%" in message.text:
        await message.reply_text("یک آدرس IPv4 یا IPv6 عمومی بفرست، بدون دامنه یا پورت.")
        return
    await replacement_choose_provider(message, context.user_data["replacement"], target)


async def replacement_button(update, context):
    query = update.callback_query
    if not private_admin(update):
        await query.answer()
        return
    message = query.message
    user_id = update.effective_user.id
    if query.data == "replacement_list":
        await query.answer()
        clear(context)
        await replacement_menu(message, context.user_data.setdefault("replacement", {}), user_id)
        return
    if query.data == "replacement_add":
        await query.answer()
        clear(context)
        context.user_data["replacement"] = {"mode": "enter_ip", "rotation_id": replacement.DIRECT}
        await message.reply_text("IP عمومی سروری را که می‌خواهی پایش شود بفرست. برای لغو /cancel را بزن.")
        return
    draft = context.user_data.get("replacement", {})
    _, nonce, action = query.data.split(":", 2)
    if nonce != draft.get("nonce"):
        await query.answer("این منو بسته شده است.")
        return
    await query.answer()
    if action.startswith("page:"):
        page = int(action.split(":")[1])
        if page * 8 < len(draft["choices"]):
            if draft.get("mode") == "list":
                await replacement_menu(message, draft, user_id, page)
            else:
                await show_cloud_picker(message, draft, page, "IP مورد پایش را انتخاب کن.", "rp", "منوی Cloudflare", "cloudflare")
        return
    if action.startswith("pick:"):
        index = int(action.split(":")[1])
        if index >= len(draft["choices"]):
            return
        value = draft["choices"][index][0]
        if draft.get("mode") == "list":
            row = replacement.get(ADMIN_DB, user_id, value)
            if not row:
                return
            draft["rule_id"] = row.id
            buttons = [[("بازگشت به فهرست", "list")]]
            if row.state == "watching":
                buttons[:0] = [[("📡 پینگ دستی", "ping")], [("لغو برنامه", "cancel")]]
            await message.reply_text(
                f"{row.target} · {replacement.PROVIDERS[row.provider]}\n{REPLACEMENT_STATUS[row.state]}"
                + (f"\nشناسهٔ VPS جدید: {row.remote_id}" if row.remote_id else "") + (f"\n{row.note}" if row.note else ""),
                reply_markup=nonce_keyboard(draft, buttons, "rp"),
            )
        else:
            await replacement_choose_provider(message, draft, value)
        return
    if action.startswith("provider:"):
        provider = action.split(":")[1]
        draft.update(provider=provider)
        draft.pop("nonce", None)
        await message.reply_text(
            "مشخصات VPS جایگزین را انتخاب کن. در این مسیر دکمهٔ تأیید فقط برنامه را ثبت می‌کند.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("انتخاب مشخصات", callback_data=REPLACEMENT_START[provider])]]),
        )
    elif action == "list":
        await replacement_menu(message, draft, user_id)
    elif action == "ping":
        row = replacement.get(ADMIN_DB, user_id, draft["rule_id"])
        if not row or row.state != "watching":
            await message.reply_text("این برنامه دیگر در انتظار پایش نیست.")
        elif row.id in REPLACEMENT_CHECKS:
            await message.reply_text("پایش این برنامه در حال اجراست. کمی بعد دوباره بزن.")
        else:
            await run_replacement(context.bot, row, manual=(message, draft))
    elif action == "cancel":
        row = replacement.get(ADMIN_DB, user_id, draft["rule_id"])
        if row and row.state == "watching":
            replacement.update(ADMIN_DB, row, state="cancelled", recipe=None)
        await replacement_menu(message, draft, user_id)
    elif action in {"keep", "auto"}:
        if action == "auto" and not draft.get("old_id"):
            return
        rotation_id = draft["rotation_id"]
        if rotation_id != replacement.DIRECT:
            row = dns_rotation.get(ADMIN_DB, user_id, rotation_id)
            if not row or row.status not in {"active", "done"}:
                await message.reply_text("برنامهٔ تعویض IP دیگر فعال یا قابل استفاده نیست.")
                return
            if draft["target"] != row.expected and (
                row.status != "active" or all(ip != draft["target"] for _, ip in dns_rotation.read_steps(row))
            ):
                await message.reply_text("این IP دیگر در برنامه نیست. دوباره از برنامهٔ تعویض IP انتخاب کن.")
                return
        secret = SERVER_CIPHER.encrypt(json.dumps(draft["form"]).encode())
        try:
            replacement.add(
                ADMIN_DB, user_id, rotation_id, draft["target"], draft["provider"], draft["account"], draft["project"],
                secret, draft["old_id"] if action == "auto" else None, host_monitor.interval(ADMIN_DB, user_id),
            )
        except sqlite3.IntegrityError:
            await message.reply_text("برای این IP در این برنامه از قبل یک جایگزینی ثبت شده است.")
            return
        clear(context)
        await message.reply_text("برنامهٔ جایگزینی ثبت شد.", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("برنامه‌های جایگزینی", callback_data="replacement_list")],
        ]))


def replacement_private_key(recipe):
    return paramiko.RSAKey.from_private_key(StringIO(recipe["_ssh_key"]))


def prepare_replacement(rule, recipe):
    form = {key: value for key, value in recipe.items() if not key.startswith("_")}
    name_key = replacement.NAME_KEY.get(rule.provider, "label")
    suffix = f"-r{rule.id}-{secrets.token_hex(3)}"
    form[name_key] = form[name_key][:63 - len(suffix)].rstrip("-_.") + suffix
    if rule.provider == "vultr":
        form["hostname"] = form[name_key]
    if rule.provider == "hetzner":
        key = paramiko.RSAKey.generate(2048)
        raw = StringIO()
        key.write_private_key(raw)
        recipe["_ssh_key"] = raw.getvalue()
        marker = f"telegram-vps-replacement-{rule.id}"
        form["user_data"] = (
            "#!/bin/sh\nset -e\ninstall -d -m 700 /root/.ssh\n"
            f"printf '%s\\n' 'ssh-rsa {key.get_base64()} {marker}' >> /root/.ssh/authorized_keys\n"
            "chmod 600 /root/.ssh/authorized_keys\n"
        )
    return form


async def create_replacement(rule, token, form):
    if rule.provider == "kamatera":
        return await kamatera.create_server(token, form), None
    if rule.provider == "hetzner":
        result = await hetzner.create(token, form)
        return str(result["server"]["id"]), result.get("root_password")
    if rule.provider == "cherry":
        result = await cherry.create(token, rule.project_id, form)
        return str(result["id"]), result.get("password")
    create = linode.create if rule.provider == "linode" else vultr.create
    result = await create(token, form)
    return str(result["id"]), result.get("default_password")


async def delete_replacement_origin(rule, token):
    if rule.provider == "hetzner":
        await hetzner.change_server(token, int(rule.old_id), "delete")
    elif rule.provider == "linode":
        await linode.delete_instance(token, int(rule.old_id))
    elif rule.provider == "kamatera":
        await kamatera.terminate_server(token, rule.old_id)
    elif rule.provider == "vultr":
        await vultr.change_instance(token, rule.old_id, "delete")
    else:
        await cherry.change_server(token, int(rule.old_id), "delete")


async def replacement_active(rule):
    if rule.rotation_id == replacement.DIRECT:
        return True, True
    rotation = dns_rotation.get(ADMIN_DB, rule.user_id, rule.rotation_id)
    if not rotation or rotation.status not in {"active", "done"}:
        return False, False
    if rotation.expected != rule.target:
        upcoming = rotation.status == "active" and any(step[1] == rule.target for step in dns_rotation.read_steps(rotation))
        return False, upcoming
    token = cf_token(rule.user_id, rotation.account_id)
    if not token:
        return False, True
    record = await cloudflare.record(token, rotation.zone_id, rotation.record_id)
    active = (
        record.get("name") == rotation.name and record.get("type") == rotation.kind
        and cloudflare.destination(record.get("content") or "", rotation.kind) == rule.target
    )
    return active, True


async def replacement_notify(bot, rule, text):
    if user_has_access(rule.user_id):
        try:
            await bot.send_message(chat_id=rule.user_id, text=f"🔁 جایگزینی {rule.target}\n{text}")
        except TelegramError:
            pass


async def replacement_fail(bot, rule, text):
    if replacement.update(ADMIN_DB, rule, state="failed", note=text, recipe=None):
        await replacement_notify(bot, rule, text)


async def replacement_watch(bot, rule, recipe, now, *, manual=None):
    if manual:
        message, draft = manual
        previous = draft.get("manual_down")
        first = previous[1] if previous and previous[0] == rule.id else None
        if first is not None and now < first + 120:
            await message.reply_text(f"برای پینگ دوم حدود {first + 120 - now} ثانیه صبر کن.")
            return
    delay = host_monitor.interval(ADMIN_DB, rule.user_id)
    try:
        active, upcoming = await replacement_active(rule)
        if not upcoming:
            replacement.update(ADMIN_DB, rule, state="cancelled", recipe=None, note="این IP دیگر در برنامه نیست.")
            if manual:
                await message.reply_text("این IP دیگر در برنامهٔ تعویض نیست.")
            return
        if not active:
            if manual:
                draft.pop("manual_down", None)
                await message.reply_text("این IP هنوز مقصد فعال برنامهٔ تعویض نیست.")
            else:
                replacement.update(ADMIN_DB, rule, next_at=now + delay, evidence=0)
            return
        async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
            networks = await host_monitor.aws_networks(client)
            status = await host_monitor.check_ip(client, rule.target, networks, minimum_timeout_nodes=2)
    except (*REPLACEMENT_ERRORS, ValueError):
        status = "unknown"
    notes = {
        "down": "حداقل دو نود ایران تایم‌اوت دادند. بررسی تأییدی حدود دو دقیقه دیگر انجام می‌شود.",
        "ok": "در آخرین پایش دست‌کم یک نود ایران پاسخ گرفت.",
        "aws": "IP متعلق به Amazon/AWS است و از پایش کنار گذاشته شد.",
        "provider_unknown": "در آخرین بررسی، سرویس تشخیص ISP نتیجه نداد.",
    }
    inconclusive = "آخرین پایش نتیجهٔ قطعی نداشت. برای جایگزینی حداقل دو تایم‌اوت لازم است."
    if manual:
        draft.pop("manual_down", None)
        if status != "down":
            await message.reply_text(notes.get(status, inconclusive))
            return
        if first is None or now - first > delay:
            draft["manual_down"] = (rule.id, int(time.time()))
            await message.reply_text(
                "قطع پینگ یک‌بار تأیید شد. دو دقیقه بعد دوباره «پینگ دستی» را بزن. "
                "اگر بار دوم هم قطع پینگ تأیید شود، ساخت VPS هزینه‌دار شروع می‌شود."
            )
            return
    elif status != "down" or not rule.evidence:
        replacement.update(
            ADMIN_DB, rule, evidence=int(status == "down"),
            next_at=now + (120 if status == "down" else delay),
            note=notes.get(status, inconclusive),
        )
        return
    try:
        token = await replacement_token(rule)
    except REPLACEMENT_ERRORS:
        token = None
    if not token:
        await replacement_fail(bot, rule, "توکن سرویس برای ساخت VPS در دسترس نیست.")
        return
    form = await asyncio.to_thread(prepare_replacement, rule, recipe)
    recipe["_name"] = form[replacement.NAME_KEY.get(rule.provider, "label")]
    encoded = SERVER_CIPHER.encrypt(json.dumps(recipe).encode())
    try:
        still_active, _ = await replacement_active(rule)
    except (*REPLACEMENT_ERRORS, ValueError):
        still_active = False
    if not still_active or not user_has_access(rule.user_id):
        replacement.update(ADMIN_DB, rule, next_at=now + delay, evidence=0)
        return
    claim = replacement.update(ADMIN_DB, rule, state="creating", recipe=encoded, next_at=now + 180)
    if not claim:
        return
    try:
        remote_id, initial_password = await create_replacement(claim, token, form)
    except REPLACEMENT_ERRORS:
        await replacement_fail(bot, claim, "ساخت VPS تأیید نشد. برای جلوگیری از ساخت تکراری، پنل سرویس را بررسی کن.")
        return
    if isinstance(initial_password, str) and initial_password:
        recipe["_initial_password"] = initial_password
        encoded = SERVER_CIPHER.encrypt(json.dumps(recipe).encode())
    if replacement.update(ADMIN_DB, claim, state="provisioning", remote_id=remote_id, recipe=encoded,
                          next_at=int(time.time()) + 30, deadline=int(time.time()) + 3600):
        await replacement_notify(bot, claim, f"درخواست VPS جایگزین ثبت شد. شناسه: {remote_id}")


async def replacement_instance(rule, token, recipe):
    if rule.provider != "kamatera":
        return await replacement_details(rule, token, rule.remote_id)
    pending = SimpleNamespace(user_id=rule.user_id, account_id=rule.account_id, remote_id=rule.remote_id,
                              region=recipe["datacenter"], name=recipe["_name"])
    instance, failed = await kamatera_created_instance(pending)
    if failed:
        raise kamatera.APIError(409)
    return instance


async def replacement_install(bot, rule, recipe, now):
    if now >= rule.deadline:
        await replacement_fail(bot, rule, "VPS یا دسترسی SSH در مهلت بررسی آماده نشد. سرور قبلی حفظ شد.")
        return
    client = None
    try:
        token = await replacement_token(rule)
        instance = await replacement_instance(rule, token, recipe) if token else None
        ip = cloud_saved.instance_address(rule.provider, instance) if instance else None
        if not ip:
            replacement.update(ADMIN_DB, rule, next_at=now + replacement.POLL)
            return
        password = (recipe.get("root_pass") or recipe.get("password") or recipe.get("_initial_password")
                    or instance.get("default_password") or instance.get("password"))
        key = replacement_private_key(recipe) if rule.provider == "hetzner" else None
        if key or password:
            client = await asyncio.to_thread(connect, ip, 22, "root", None if key else password, key)
    except (OSError, ValueError, paramiko.SSHException, *REPLACEMENT_ERRORS):
        pass
    if client is None:
        replacement.update(ADMIN_DB, rule, next_at=now + replacement.POLL)
        return
    claim = None
    try:
        if user_has_access(rule.user_id):
            claim = replacement.update(ADMIN_DB, rule, state="installing", next_at=now + 1900)
        if not claim:
            return
        status, node, error = await asyncio.to_thread(install_node, client, "")
        if status:
            await replacement_fail(bot, claim, f"{error} سرور قبلی حفظ شد.")
            return
        if key:
            marker = f"telegram-vps-replacement-{rule.id}"
            cleanup, _ = await asyncio.to_thread(run, client, f"sed -i '/ {marker}$/d' /root/.ssh/authorized_keys")
            if cleanup:
                await replacement_fail(bot, claim, "نود نصب شد، اما پاک‌کردن کلید موقت SSH تأیید نشد. سرور قبلی حفظ شد.")
                return
    except (OSError, paramiko.SSHException):
        if claim:
            await replacement_fail(bot, claim, "ارتباط در زمان نصب یا آماده‌سازی نود قطع شد. سرور قبلی حفظ شد.")
        return
    finally:
        client.close()
    if not user_has_access(rule.user_id) or replacement.get(ADMIN_DB, claim.user_id, claim.id) != claim:
        return
    region = recipe[replacement.REGION_KEY.get(rule.provider, "region")]
    store_created_server(
        rule.user_id, rule.provider, rule.remote_id, region, recipe["_name"], instance=instance,
        password=password, account_id=rule.account_id,
    )
    try:
        await bot.send_message(chat_id=rule.user_id, text=f"✅ نود جایگزین آماده شد.\nIP: {ip}\nAPI Key: {node[0]}")
        await bot.send_message(chat_id=rule.user_id, text=node[1])
    except TelegramError:
        await replacement_fail(bot, claim, "نود نصب شد، اما ارسال اطلاعات نود تأیید نشد. سرور قبلی حفظ شد.")
        return
    if not rule.old_id:
        replacement.update(ADMIN_DB, claim, state="done", recipe=None, note=f"نود جایگزین: {ip} · سرور قبلی حفظ شد.")
        return
    try:
        nodes, results = await host_checks.ping_iran(ip)
        old = await replacement_details(rule, token, rule.old_id)
        active, _ = await replacement_active(rule)
    except (host_checks.CheckError, *REPLACEMENT_ERRORS, ValueError):
        nodes, results, old, active = {}, {}, {}, False
    if (
        not user_has_access(rule.user_id) or not active or host_monitor.ping_status(nodes, results) != "ok"
        or rule.target not in replacement_ips(rule.provider, old)
        or str(replacement_region(rule.provider, old)).casefold() != region.casefold()
        or str(instance.get("id")) == rule.old_id
    ):
        replacement.update(ADMIN_DB, claim, state="done", recipe=None, note=f"نود جایگزین: {ip} · حذف خودکار تأیید نشد.")
        await replacement_notify(bot, claim, "شرایط حذف خودکار تأیید نشد. سرور قبلی حفظ شد.")
        return
    deleting = replacement.update(ADMIN_DB, claim, state="deleting", recipe=None, next_at=int(time.time()) + 180)
    if not deleting:
        return
    try:
        await delete_replacement_origin(deleting, token)
    except REPLACEMENT_ERRORS:
        await replacement_fail(bot, deleting, "نتیجهٔ درخواست حذف مشخص نیست. وضعیت VPS قبلی را در پنل بررسی کن.")
        return
    replacement.update(ADMIN_DB, deleting, state="done", note=f"نود جایگزین: {ip} · درخواست حذف VPS قبلی ثبت شد.")
    await replacement_notify(bot, deleting, "درخواست حذف VPS قبلی ثبت شد. رکورد Cloudflare تغییر نکرد.")


async def run_replacement(bot, rule, *, manual=None):
    if rule.id in REPLACEMENT_CHECKS:
        return
    REPLACEMENT_CHECKS.add(rule.id)
    try:
        if not user_has_access(rule.user_id):
            replacement.update(ADMIN_DB, rule, state="cancelled", recipe=None, note="دسترسی کاربر فعال نیست.")
            return
        if rule.state not in {"watching", "provisioning"}:
            await replacement_fail(bot, rule, "اجرای قبلی کامل ثبت نشد. وضعیت VPSها را در پنل بررسی کن.")
            return
        recipe = json.loads(SERVER_CIPHER.decrypt(rule.recipe))
        now = int(time.time())
        if rule.state == "watching":
            await replacement_watch(bot, rule, recipe, now, manual=manual)
        else:
            await replacement_install(bot, rule, recipe, now)
    except (TypeError, ValueError, InvalidToken):
        current = replacement.get(ADMIN_DB, rule.user_id, rule.id)
        if current and current.state not in replacement.TERMINAL:
            await replacement_fail(bot, current, "برنامه یا اطلاعات ذخیره‌شده قابل خواندن نبود.")
    finally:
        REPLACEMENT_CHECKS.discard(rule.id)


async def replacement_job(context):
    for rule in replacement.due(ADMIN_DB):
        if rule.id not in REPLACEMENT_CHECKS:
            task = context.application.create_task(run_replacement(context.bot, rule))
            # Start the task so it reserves the rule before a subsequent job tick.
            if not task.done():
                await asyncio.sleep(0)


def inventory_ip_matches(address, values):
    for value in values:
        try:
            if ip_address(str(value).removesuffix("/128").removesuffix("/32")) == address:
                return True
        except ValueError:
            continue
    return False


def inventory_accounts(db, user_id):
    cloud_accounts = [(key, None, display) for key, display, table in (
        ("shelter", "شلتر کلود", "shelter_accounts"),
        ("vultr", "Vultr", "vultr_accounts"),
        ("cherry", "Cherry Servers", "cherry_accounts"), ("aws", "AWS", "aws_accounts"),
        ("doprax", "Doprax", "doprax_accounts"), ("nocthost", "NoctHost", "nocthost_accounts"),
        ("kamatera", "کاماترا · حساب قبلی", "kamatera_accounts"),
    ) if db.execute(f"SELECT 1 FROM {table} WHERE user_id = ?", (user_id,)).fetchone()]
    for key, display, table in (("hetzner", "هتزنر", "hetzner_projects"), ("kamatera", "کاماترا", "kamatera_profiles")):
        cloud_accounts.extend((key, aid, f"{display} · {name[:60]}") for aid, name in db.execute(
            f"SELECT id, name FROM {table} WHERE user_id = ?", (user_id,),
        ))
    cloud_accounts.extend(("linode", aid, f"Linode · {name}") for aid, name in linode_accounts(user_id))
    cloud_accounts.extend(("nanvps", key, f"NanVPS · {name}") for key, name in db.execute(
        "SELECT id,name FROM nanvps_orders WHERE user_id=?", (user_id,)))
    return cloud_accounts


DASHBOARD_BUSY = set()


def server_state(row):
    value = next((row.get(k) for k in ("power_status", "power", "status", "state")
                  if row.get(k) not in (None, "")), None)
    state = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    if state in {"on", "running", "powered_on", "poweredon", "active", "started", "online", "true"}:
        return "on"
    if state in {"off", "stopped", "powered_off", "poweredoff", "offline", "shutdown", "shutoff", "false"}:
        return "off"
    if state in {"error", "failed", "disconnected", "down", "unreachable", "crashed", "fault"}:
        return "fault"
    if state in {"starting", "stopping", "pending", "provisioning", "booting", "rebooting",
                 "shutting_down", "migrating", "initializing", "creating", "resizing", "rebuilding"}:
        return "changing"
    return "unknown"


def dashboard_text(results):
    states = [s for provider, _, rows, _ in results if provider != "gcore" for s in rows]
    failed = sum(bool(errors) for _, _, _, errors in results)
    now = datetime.now(ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M")
    lines = ["📊 داشبورد دیتاسنترها", f"🕒 {now} تهران",
             f"حساب‌های کامل {len(results)-failed} از {len(results)}",
             f"🖥 سرورهای گزارش‌شده {len(states)}",
             "🟢 روشن   ⚫ خاموش   🔴 خطا یا قطع",
             "🟡 در حال تغییر   ⚪ نامشخص",
             "وضعیت از پنل دیتاسنتر است. پینگ بررسی نشده."]
    if failed:
        lines.append("⚠️ گزارش ناقص است. آمار فقط شامل پاسخ‌های دریافت‌شده است.")

    def counts(rows):
        return "  ".join(f"{icon} {rows.count(key)}" for icon, key in zip(
            "🟢⚫🔴🟡⚪", ("on", "off", "fault", "changing", "unknown")))

    lines.insert(4, counts(states))
    for provider, label, rows, errors in results:
        lines.append("")
        lines.append(" ".join(label.split())[:90])
        if rows or not errors:
            if provider == "gcore":
                lines.append(f"🌐 هاست CDN · {len(rows)}")
            else:
                lines.append(f"{len(rows)} سرور  ·  {counts(rows)}")
        if errors:
            lines.append("⚠️ دریافت ناموفق" + (f" در {len(errors)} بخش" if rows else ""))
    return "\n".join(lines)


async def dashboard_report(uid):
    accounts = inventory_accounts(ADMIN_DB, uid)
    if mizbanertebat_token(uid):
        accounts.append(("mizbanertebat", None, "میزبان ارتباط"))
    accounts.extend(("gcore", aid, f"Gcore · {name}") for aid, name, _ in gcore_profiles(uid))
    if not accounts:
        return "هنوز حسابی متصل نکردی. از منوی دیتاسنترها یک حساب اضافه کن."
    limit = asyncio.Semaphore(5)

    async def load(provider, aid, label):
        if provider == "gcore":
            _, encrypted = gcore_profile(uid, aid)
            resources = await gcore.resources(SERVER_CIPHER.decrypt(encrypted).decode())
            return [None] * len(resources), []
        if provider == "mizbanertebat":
            rows = await mizbanertebat.servers(SERVER_CIPHER.decrypt(mizbanertebat_token(uid)).decode())
            return [server_state(row) for row in rows], []
        return await inventory_datacenter(provider, aid, label, uid, None)

    async def scan(provider, aid, label):
        async with limit:
            try:
                rows, errors = await asyncio.wait_for(load(provider, aid, label), timeout=75)
            except Exception as exc:
                logging.warning("Dashboard %s failed (%s)", provider, type(exc).__name__)
                rows, errors = [], [label]
            return provider, label, rows, errors

    return dashboard_text(await asyncio.gather(*(scan(*account) for account in accounts)))


async def dashboard_button(update, context):
    query = update.callback_query
    if not private_admin(update):
        await query.answer()
        return
    uid = update.effective_user.id
    if uid in DASHBOARD_BUSY:
        await query.answer("گزارش در حال آماده شدن است.")
        return
    await query.answer()
    clear(context)
    DASHBOARD_BUSY.add(uid)

    async def send():
        try:
            report = await dashboard_report(uid)
            if not user_has_access(uid):
                return
            markup = InlineKeyboardMarkup([[colored_button("🔄 تازه‌سازی", "dashboard"),
                                           colored_button("☁️ دیتاسنترها", "datacenters")]])
            while len(report) > 3500:
                part = report.rfind("\n\n", 0, 3500)
                await context.bot.send_message(uid, report[:part])
                report = report[part+2:]
            await context.bot.send_message(uid, report, reply_markup=markup)
        finally:
            DASHBOARD_BUSY.discard(uid)

    try:
        await temporary_reply(query.message, "📡 در حال دریافت وضعیت حساب‌های متصل…")
    finally:
        context.application.create_task(send())


async def inventory_scan(label, scan):
    try:
        return await asyncio.wait_for(scan(), timeout=70), []
    except (asyncio.TimeoutError, TimeoutError, InvalidToken, KeyError, ValueError, TypeError, AttributeError,
            kamatera.APIError, hetzner.APIError, linode.APIError, vultr.APIError, cherry.APIError,
            aws_ec2.APIError, doprax.APIError, nocthost.APIError, nanvps.APIError, shelter.APIError, cloudflare.APIError, pasarguard.PanelError):
        return [], [label]


async def inventory_children(items, scan):
    semaphore = asyncio.Semaphore(5)

    async def run(item, label):
        async with semaphore:
            return await inventory_scan(label, lambda: scan(item))

    results = await asyncio.gather(*(run(item, label) for item, label in items))
    return ([line for rows, _ in results for line in rows],
            [label for _, errors in results for label in errors])


def inventory_server_lines(label, rows, address, addresses):
    # None requests power states only, without filtering the inventory by IP.
    if address is None:
        return [server_state(row) for row in rows]
    return [f"{label} · {str(row.get('name') or row.get('label') or row.get('hostname') or row.get('id') or '—')[:100]}"
            f" · {row.get('status') or row.get('power') or '—'}"
            for row in rows if inventory_ip_matches(address, addresses(row))]


async def inventory_datacenter(provider, account_id, label, user_id, address):
    if provider == "shelter":
        servers = await shelter.servers(shelter_key(user_id))
        return inventory_server_lines(label,servers,address,lambda row: row.get("ips") or []), []
    if provider == "aws":
        credentials = json.loads(SERVER_CIPHER.decrypt(aws_credentials(user_id)))
        regions = await asyncio.to_thread(aws_ec2.call, credentials, "us-east-1", aws_ec2.regions)

        async def scan(region):
            rows = await asyncio.to_thread(aws_ec2.call, credentials, region, aws_ec2.instances)
            return inventory_server_lines(f"{label} · {region}", [
                {**row, "name": aws_ec2.name(row), "status": row["State"]["Name"]} for row in rows
            ], address, lambda row: [
                row.get("PublicIpAddress"), row.get("PrivateIpAddress"),
                *(item.get("Ipv6Address") for interface in row.get("NetworkInterfaces", [])
                  for item in interface.get("Ipv6Addresses", [])),
            ])

        return await inventory_children([(region, f"{label} · {region}") for region in regions], scan)
    if provider == "doprax":
        token = doprax_token(user_id)
        rows = []
        page = 1
        seen = set()
        while True:
            batch, more = await doprax.instances(token, page)
            signature = tuple(row[0] for row in batch)
            if signature in seen or not batch:
                return rows, [label] if more or signature in seen else []
            seen.add(signature)
            if address is None:
                rows.extend(server_state({"status": status}) for _, _, status, _ in batch)
            else:
                rows.extend(f"{label} · {name[:100]} · {status}" for _, name, status, ip in batch
                            if inventory_ip_matches(address, [ip]))
            if not more:
                return rows, []
            page += 1
    if provider == "nanvps":
        _, order = await nan_order(user_id, account_id)
        server = order.get("server") or {}
        row = dict(server, status=server.get("state") or order.get("status"))
        return inventory_server_lines(label, [row], address, lambda r: [r.get("ip"), r.get("ipv6")]), []
    if provider == "nocthost":
        rows = (await nocthost.request(nocthost_token(user_id), "GET", "/servers"))["servers"]
        return inventory_server_lines(label, rows, address, lambda row: [
            row.get("ipv4"), row.get("ipv6"), (row.get("nat") or {}).get("ipv4"),
        ]), []
    if provider == "cherry":
        token = cherry_token(user_id)
        teams = await cherry.catalog("/teams", token)
        projects, errors = [], []
        for team in teams:
            try:
                projects.extend(await cherry.catalog(f"/teams/{int(team['id'])}/projects", token))
            except cherry.APIError:
                errors.append(f"{label} · {str(team.get('name') or team['id'])[:60]}")

        async def scan(project):
            rows = await cherry.catalog(f"/projects/{int(project['id'])}/servers", token)
            return inventory_server_lines(f"{label} · {str(project.get('name') or project['id'])[:60]}", rows, address,
                                          lambda row: [item.get("address") for item in row.get("ip_addresses") or []])

        matches, failed = await inventory_children([(row, f"{label} · {row['id']}") for row in projects], scan)
        return matches, errors + failed
    if provider == "kamatera":
        token = await kamatera_token(user_id, account_id)
        rows = await kamatera.list_servers(token)
        if address is None:
            return [server_state(row) for row in rows], []

        async def scan(row):
            detail = await kamatera.server_details(token, row["id"])
            return inventory_server_lines(label, [{**row, **detail}], address, lambda server: [
                ip for net in server.get("networks") or [] for ip in net.get("ips") or []
            ])

        return await inventory_children([(row, f"{label} · {str(row.get('name') or row['id'])[:60]}")
                                         for row in rows], scan)
    if provider == "hetzner":
        token = hetzner_token(user_id, account_id)
        rows = await hetzner.catalog(token, "servers")
        matches = inventory_server_lines(label, rows, address, lambda row: [
            ((row.get("public_net") or {}).get(key) or {}).get("ip") for key in ("ipv4", "ipv6")
        ])
        if address is None:
            return matches, []
        floating, errors = await inventory_scan(f"{label} · IP شناور", lambda: hetzner.catalog(token, "floating_ips"))
        matches.extend(f"{label} · IP شناور · سرور {row.get('server') or '—'}" for row in floating
                       if inventory_ip_matches(address, [row.get("ip")]))
        return matches, errors
    if provider == "linode":
        rows = await linode.catalog("/linode/instances", linode_token(user_id, account_id))
        return inventory_server_lines(label, rows, address, lambda row: [
            *(row.get("ipv4") or []), row.get("ipv6"),
        ]), []
    rows = await vultr.catalog("/instances", "instances", vultr_token(user_id))
    return inventory_server_lines(label, rows, address, lambda row: [row.get("main_ip"), row.get("v6_main_ip")]), []


async def inventory_cloudflare(user_id, account_id, label, address):
    token = cf_token(user_id, account_id)
    zones = await cloudflare.zones(token)

    async def scan(zone):
        rows = await cloudflare.records_by_ip(token, zone["id"], address)
        return [f"{label} · {row['name']} · {row['type']}" for row in rows]

    return await inventory_children([(zone, f"{label} · {zone['name']}") for zone in zones], scan)


async def inventory_panel(user_id, address):
    url, credentials, _, _ = pasarguard.account(ADMIN_DB, SERVER_CIPHER, user_id)
    async with pasarguard.connect(url, credentials) as panel:
        nodes = [node for node in await panel.nodes() if inventory_ip_matches(address, [node["address"]])]
        if not nodes:
            return [], []
        result, errors = await inventory_scan("آمار پاسارگارد", panel.usage_window)
        stats = result[2] if not errors else {}
        rows = []
        for node in nodes:
            totals = panel.usage_totals(stats, node["id"])
            status = "وصل" if node.get("status") == "connected" else PANEL_DISCONNECTED_STATES.get(
                node.get("status"), node.get("status") or "—",
            )
            usage = panel_usage_size(sum(totals)) if totals is not None else "آمار در دسترس نیست"
            rows.append(f"{node['name'][:120]} · {status} · مصرف ۶ ساعت: {usage}")
        return rows, errors


async def search_gcore_profiles(profiles, *, address=None, term=""):
    limiter = asyncio.Semaphore(6)

    async def limited(call):
        async with limiter:
            return await asyncio.wait_for(call(), timeout=25)

    async def scan(profile, label):
        _, _, encrypted = profile
        token = SERVER_CIPHER.decrypt(encrypted).decode()
        resources = await limited(lambda: gcore.resources(token))
        selected = []
        for row in resources:
            hosts = [row.get("cname"), *(row.get("secondaryHostnames") or [])]
            hosts = [host for host in hosts if isinstance(host, str) and term in host.casefold()]
            if hosts:
                selected.append((row, hosts))
        group_ids = sorted({str(row["originGroup"]) for row, _ in selected if row.get("originGroup")})
        async def get_group(group):
            try:
                return group, await limited(lambda: gcore.origin_sources(token, group)), None
            except (gcore.APIError, TimeoutError):
                return group, [], f"{label} · مبدأ گروه {group}"
        groups = await asyncio.gather(*(get_group(group) for group in group_ids))
        sources = {group: values for group, values, _ in groups}
        errors = [error for _, _, error in groups if error]
        pairs = [(hosts, sources.get(str(row.get("originGroup")), [row["origin"]] if isinstance(row.get("origin"), str) else []))
                 for row, hosts in selected]
        names = {hostname for _, origins in pairs for source in origins
                 if (hostname := gcore.source_hostname(source))}

        async def resolve(hostname):
            try:
                return hostname, [ip_address(hostname)]
            except ValueError:
                pass
            try:
                ips = await limited(lambda: host_checks.public_ips(hostname))
                return hostname, [ip_address(ip) for ip in ips]
            except (host_checks.CheckError, TimeoutError, ValueError):
                return hostname, []

        addresses = dict(await asyncio.gather(*(resolve(name) for name in sorted(names))))
        lines = []
        for hosts, origins in pairs:
            origin_labels = []
            for source in origins:
                hostname = gcore.source_hostname(source)
                ips = addresses.get(hostname, [])
                if address is not None and address not in ips:
                    if not ips and hostname:
                        errors.append(f"{label} · DNS مبدأ {hostname}")
                    continue
                if address is not None:
                    ips = [address]
                suffix = ", ".join(str(ip) for ip in ips[:8])
                origin_labels.append(f"{source} ({suffix})" if suffix and hostname != suffix else
                                     source if ips else f"{source} (IP در دسترس نیست)")
            if origin_labels or address is None:
                lines.extend(f"{label} · {host} ← {'، '.join(origin_labels) or 'مبدأ در دسترس نیست'}" for host in hosts)
        return lines, list(dict.fromkeys(errors))

    async def one(profile):
        label = profile[1][:60]
        try:
            return await asyncio.wait_for(scan(profile, label), timeout=70)
        except (gcore.APIError, TimeoutError, InvalidToken, KeyError, TypeError, ValueError, AttributeError):
            return [], [label]

    results = await asyncio.gather(*(one(profile) for profile in profiles))
    return ([line for matches, _ in results for line in matches],
            [label for _, errors in results for label in errors])


async def global_ip_button(update, context):
    if update.callback_query:
        await update.callback_query.answer()
    if not private_admin(update):
        return
    clear(context)
    context.user_data["global_ip_input"] = True
    await update.effective_message.reply_text("IPv4 یا IPv6 رو برای جست‌وجو در حساب‌های متصل بفرست.")


async def global_ip_text(update, context):
    message = update.message
    value = message.text.strip()
    try:
        if "%" in value:
            raise ValueError()
        address = ip_address(value.removesuffix("/32").removesuffix("/128"))
    except ValueError:
        await message.reply_text("یک IP معتبر و بدون پورت بفرست.")
        return
    clear(context)
    user_id = update.effective_user.id
    await temporary_reply(message, f"🔎 دارم {address} رو در حساب‌های متصل جست‌وجو می‌کنم…")
    db = ADMIN_DB
    saved = [server_label(host, port, username) for host, port, username in db.execute(
        "SELECT host, port, username FROM servers WHERE user_id = ?", (user_id,),
    ) if inventory_ip_matches(address, [host])]
    cloud_accounts = inventory_accounts(db, user_id)
    dns_accounts = db.execute("SELECT id, name FROM cloudflare_profiles WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()
    if db.execute("SELECT 1 FROM cloudflare_accounts WHERE user_id = ?", (user_id,)).fetchone():
        dns_accounts.insert(0, (None, "پیش‌فرض"))
    has_panel = db.execute("SELECT 1 FROM pasarguard_accounts WHERE user_id = ?", (user_id,)).fetchone()

    async def group(items, search):
        limit = asyncio.Semaphore(5)

        async def one(item, label):
            async with limit:
                result, failed = await inventory_scan(label, lambda: search(item))
                if failed:
                    return [], failed
                return result

        rows = await asyncio.gather(*(one(item, name) for item, name in items))
        return [line for matches, _ in rows for line in matches], [name for _, errors in rows for name in errors]

    (cloud, cloud_errors), (dns, dns_errors), (panel, panel_errors), (gcore_rows, gcore_errors) = await asyncio.gather(
        group([(item, item[2]) for item in cloud_accounts], lambda item: inventory_datacenter(*item, user_id, address)),
        group([(item, item[1]) for item in dns_accounts], lambda item: inventory_cloudflare(
            user_id, item[0], item[1][:60], address,
        )),
        group([(user_id, "پاسارگارد")] if has_panel else [], lambda uid: inventory_panel(uid, address)),
        search_gcore_profiles(gcore_profiles(user_id), address=address),
    )
    lines = [f"نتیجهٔ جست‌وجوی {address}"]
    for title, matches in (("🖥 سرورهای من", saved), ("☁️ دیتاسنترها", cloud),
                           ("🌐 Cloudflare", dns), ("☁️ Gcore CDN", gcore_rows), ("🛡 پاسارگارد", panel)):
        if matches:
            lines.extend(("", title, *(f"• {line[:340]}" for line in matches)))
    errors = cloud_errors + dns_errors + panel_errors + [f"Gcore · {label}" for label in gcore_errors]
    if len(lines) == 1:
        lines.append("در بخش‌های بررسی‌شده مورد منطبقی پیدا نشد.")
    if errors:
        lines.extend(("", "بخش‌هایی که کامل بررسی نشدند", *(f"• {label[:120]}" for label in errors)))
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("🖥 سرورهای من", callback_data="my_servers"),
         InlineKeyboardButton("☁️ دیتاسنترها", callback_data="datacenters")],
        [InlineKeyboardButton("🌐 Cloudflare", callback_data="cloudflare"),
         InlineKeyboardButton("🛡 پاسارگارد", callback_data="pg")],
        [InlineKeyboardButton("🔎 جست‌وجوی IP دیگر", callback_data="global_ip"),
         InlineKeyboardButton("☁️ Gcore CDN", callback_data="gcore")],
    ])
    for index in range(0, len(lines), 10):
        await message.reply_text("\n".join(lines[index:index + 10]), reply_markup=buttons)


async def cinema_button(update, context):
    query = update.callback_query
    if query:
        await query.answer()
    if not private_operator(update):
        return
    manager = context.bot_data.get("downloader")
    msg = query.message if query else update.effective_message
    if not manager:
        return await msg.reply_text("دانلود منیجر در دسترس نیست.")
    if not query or query.data == "film:home" or query.data.startswith("film:again:"):
        term = ""
        if query and query.data.startswith("film:again:"):
            if query.data.split(":")[-1] != manager.search.token or time.monotonic() >= manager.search.expires:
                return await msg.reply_text("نتیجه قدیمی است. /movies را بزن.")
            term = manager.search.term
        clear(context)
        manager.search.reset()
        if term:
            return await manager.cinema.begin(msg,context.user_data,context.application,term)
        return await manager.cinema.prompt(msg,context.user_data)
    return await manager.cinema.select(query,manager,context.application)


async def downloader_button(update, context):
    query = update.callback_query
    if query:
        await query.answer()
    if not private_operator(update):
        return
    manager = context.bot_data.get("downloader")
    if manager and query and query.data.startswith(("dl:result:", "dl:results:")):
        return await manager.search.select(query,manager)
    clear(context)
    if not manager:
        await update.effective_message.reply_text("دانلود منیجر در دسترس نیست. فضای دیسک و مجوز پوشه را بررسی کن.")
    elif query and query.data.startswith("dl:up:"):
        return await manager.uploads.action(query.message, query.data.split(":")[-1], context.application)
    elif not query and update.effective_message.text.split("@")[0].split()[0] == "/uploads":
        return await manager.uploads.action(update.effective_message, "menu", context.application)
    elif query:
        if query.data == "dl:find":
            return await manager.search.prompt(query.message,context.user_data)
        if query.data == "dl:torrent":
            context.user_data["torrent_input"] = True
        await manager.action(query)
    else:
        await manager.menu(update.effective_message)


async def backpack_button(update, context):
    role = await backpack.wizard(update, context, MAIN_OWNER_ID, torrent_servers, torrent_login, run)
    if role in ("iran", "out"):
        picker = context.user_data["backpack"]
        clear(context)
        context.user_data.update(action="add_backpack_server", backpack=picker, backpack_role=role)
        await ask_address(update.effective_message)


def torrent_servers():
    return [(sid, server_label(host, port, user)) for sid, host, port, user in ADMIN_DB.execute(
        "SELECT id,host,port,username FROM servers WHERE user_id=? ORDER BY id DESC", (MAIN_OWNER_ID,))]


def torrent_login(sid):
    host, port, user, secret = port_tunnel_source(sid)
    password, key = ssh_auth.decode(SERVER_CIPHER.decrypt(secret) if secret is not None else None)
    return lambda: connect(host, port, user, password, key, require_known_host=True)


async def start_services(application):
    await register_commands(application)
    try:
        manager = hermes_downloader.Downloader(
            Path.home() / ".local/share/telegram-vps-bot/downloads",
            SERVER_CIPHER, application.bot, MAIN_OWNER_ID, local=LOCAL_TELEGRAM,
            base=os.getenv("HERMES_DOWNLOAD_BASE", ""), servers=torrent_servers, login=torrent_login,
        )
        await manager.start()
        application.bot_data["downloader"] = manager
        import upload_control
        if upload_control.managed:
            manager.uploads.watchdog = asyncio.create_task(manager.uploads.watch(application))
    except Exception as exc:
        logging.warning("Downloader startup failed (%s)", type(exc).__name__)


async def stop_services(application):
    manager = application.bot_data.get("downloader")
    if manager:
        await manager.close()
        await manager.uploads.finish()


async def handle_text(update, context):
    state = context.user_data
    message = update.message
    if update.effective_chat.type == "private" and (
        state.get("enter_license_code") or (
            not user_has_access(update.effective_user.id) and license_codes.FORMAT.fullmatch(message.text.strip().upper())
        )
    ):
        await redeem_license(update, context, message.text)
        return
    if not private_admin(update):
        return
    if state.get("hermes_warp", {}).get("input") and private_operator(update):
        return await hermes_warp.text(update, context, warp_dependencies())
    if state.get("cinema_input") and private_operator(update):
        manager = context.bot_data.get("downloader")
        if not manager:
            return await message.reply_text("دانلود منیجر در دسترس نیست.")
        await delete_secret_message(message)
        return await manager.cinema.begin(message,state,context.application,message.text)
    if state.get("torrent_search") and private_operator(update):
        manager = context.bot_data.get("downloader")
        if not manager:
            return await message.reply_text("دانلود منیجر در دسترس نیست.")
        await delete_secret_message(message)
        return await manager.search.begin(message,state,context.application)
    if (not state or state.get("torrent_input")) and private_operator(update) and re.fullmatch(r"(?:https?://|magnet:\?)\S+", message.text.strip(), re.I):
        manager = context.bot_data.get("downloader")
        if not manager:
            await message.reply_text("دانلود منیجر در دسترس نیست.")
            return
        await delete_secret_message(message)
        try:
            raw = message.text.strip()
            job = manager.torrents.add(raw) if state.pop("torrent_input", False) else manager.enqueue(raw, choose=True)
        except hermes_downloader.Rejected as exc:
            await message.reply_text(str(exc))
            return
        text, keyboard = manager.view(job)
        sent = await message.reply_text(text, reply_markup=keyboard, protect_content=True)
        if not job.message and job.key in manager.jobs:
            job.message = sent.message_id
            manager.save(job)
        return
    if private_operator(update) and state.get("ssh_host_change", {}).get("waiting"):
        await ssh_host_key_text(update, context)
        return
    if state.get("server_search_pending"):
        try:
            address = ip_address(message.text.strip())
        except ValueError:
            await message.reply_text("یک آدرس معتبر IPv4 یا IPv6 بفرست.")
            return
        state.pop("server_search_pending")
        state.pop("folder_id", None)
        state["server_search_ip"] = address
        await show_servers(update, context)
        return
    if state.get("global_ip_input"):
        await global_ip_text(update, context)
        return
    if private_operator(update) and state.get("operator_users", {}).get("step") in {"recipient", "body"}:
        await operator_users_text(update, context)
        return
    if state.get("totp", {}).get("step") in {"name", "rename", "secret", "recipient", "bulk_recipient"}:
        await totp_text(update, context)
        return
    if state.get("gcore", {}).get("step") in {"token", "origin", "hostname", "account_name", "rename", "search"}:
        await gcore_text(update, context)
        return
    if state.get("nanvps", {}).get("step") in ("token", "wallet", "rename", "cycle_input", "cycle_cap", "rate_input", "edit_input", "batch_hours", "top_amount", "top_coin"):
        await nan_text(update, context)
        return
    if state.get("nocthost", {}).get("step") in {"key", "label", "amount"}:
        await nocthost_text(update, context)
        return
    if state.get("doprax", {}).get("step") in {"key", "name"}:
        await doprax_text(update, context)
        return
    if state.get("port_tunnel", {}).get("step") in {"target", "target_port", "listen_port", "move_port"}:
        await port_tunnel_text(update, context)
        return
    if state.get("education"):
        await education_text(update, context)
        return
    if state.get("publish_field"):
        await publish_text(update, context)
        return
    if state.get("collector_add"):
        await collector_add(update, context)
        return
    if "config_rename" in state:
        await config_rename_text(update, context)
        return
    if state.get("shelter", {}).get("step") in ("key","name"):
        return await shelter_text(update,context)
    if state.get("miz", {}).get("step") == "name":
        return await miz_name(update, context)
    if state.get("mizbanertebat_key"):
        await mizbanertebat_text(update, context)
        return
    if state.get("aws", {}).get("step") in {"credentials", "name"}:
        await aws_text(update, context)
        return
    if state.get("panel_install_step") in {"domain", "email", "confirm"}:
        await panel_install_text(update, context)
        return
    if state.get("pasarguard", {}).get("step") == "template_input":
        return await host_template_text(update, context)
    if state.get("pasarguard", {}).get("step") == "saved_search":
        return await saved_domain_input(update, context)
    if state.get("pasarguard", {}).get("step") == "dns_search":
        await pg_dns_input(update, context)
        return
    if state.get("pasarguard", {}).get("step") in {"host_name", "host_address"}:
        await panel_host_text(update, context)
        return
    if state.get("pasarguard", {}).get("step") == "usage_ip":
        await panel_ip_usage_text(update, context)
        return
    if state.get("pasarguard", {}).get("step") == "credentials":
        await panel_credentials_text(update, context)
        return
    if state.get("action") == "ssl" and "ssl_domain" not in state:
        await ssl_request_text(update, context)
        return
    if state.get("replacement", {}).get("mode") == "enter_ip":
        await replacement_ip_text(update, context)
        return
    if "host_monitor" in state:
        await host_monitor_text(update, context)
        return
    if state.get("quality"):
        await quality_text(update, context)
        return
    if "dns_watch" in state:
        await dns_watch_text(update, context)
        return
    if "host_check" in state:
        await host_check_text(update, context)
        return
    if state.get("folder_pending"):
        await create_server_folder(update, context)
        return
    if "cherry" in state:
        await cherry_text(update, context)
        return
    if "vultr" in state:
        await vultr_text(update, context)
        return
    if private_operator(update) and "backup" in state:
        await backup_text(update, context)
        return
    if "cloudflare" in state:
        await cloudflare_text(update, context)
        return
    if "hetzner" in state:
        await hetzner_text(update, context)
        return
    if "linode" in state:
        await linode_text(update, context)
        return
    if "kamatera" in state:
        await kamatera_text(update, context)
        return
    if private_operator(update) and state.get("license", {}).get("create_code"):
        await create_license_text(update, context)
        return
    if private_operator(update) and state.get("license", {}).get("enter_id"):
        await activate_license(update, context)
        return
    if "action" not in state or "servers_token" in state:
        return
    if "client" in state and time.monotonic() >= state["expires"]:
        clear(context)
        await message.reply_text("مهلت اتصال تمام شد.", reply_markup=menu(private_operator(update)))
        return
    if "address" not in state:
        try:
            state["address"] = parse_address(message.text)
        except ValueError:
            await message.reply_text("آدرس معتبر نیست. آی‌پی، نام میزبان یا آدرس به‌همراه پورت را بفرست.")
            return
        await message.reply_text("نام کاربری SSH را بفرست. مثلاً root یا ubuntu.")
        return
    if "username" not in state:
        username = message.text.strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", username):
            await message.reply_text("نام کاربری معتبر نیست. دوباره بفرست.")
            return
        if state["action"] == "add_backpack_server" and username != "root":
            await message.reply_text("برای نصب BackPack نام کاربری root لازم است.")
            return
        state["username"] = username
        if state.get("new_panel_server"):
            state["panel_install_step"] = "domain"
            return await message.reply_text("ساب‌دامنهٔ پنل را بفرست. مثلاً panel.example.com. پس از تأیید نصب، روش ورود SSH را انتخاب می‌کنی.")
        await ask_password(message, state, private_owner(update))
        return
    if "client" not in state:
        method = state.get("ssh_method")
        if method == "upload":
            await message.reply_text("کلید SSH را به‌صورت فایل بفرست.")
            return
        if method == "passphrase":
            await delete_secret_message(message)
            await accept_ssh_key(update, context, state["ssh_key_data"], message.text.encode())
            return
        use_key = method != "password" and private_owner(update) and message.text == "." and os.getenv("SSH_KEY_PATH")
        if not use_key:
            await delete_secret_message(message)
        await finish_ssh_auth(update, context, None if use_key else message.text)
        return
    try:
        await operate(message, state, state["client"], message.text)
    except (OSError, paramiko.SSHException):
        await cancel(update, context)


async def login_server(update, context, password, remember=True, *, pkey=None, key_data=None):
    state = context.user_data
    message = update.effective_message
    if state.get("action") == "panel_install" and state.get("panel_install_step") != "connect":
        await message.reply_text("ابتدا مشخصات نصب پنل را تأیید کن.")
        return False
    try:
        client = await asyncio.to_thread(
            connect, *state["address"], state["username"], password, pkey,
        )
    except paramiko.BadHostKeyException as error:
        if private_operator(update):
            await offer_host_key_update(message, state, *state["address"], error,
                                        sudoku=state.get("action") == "add_sudoku_server")
        else:
            await message.reply_text("کلید SSH این سرور تغییر کرده است. از صاحب ربات بخواه آن را بررسی کند.")
        return False
    except paramiko.BadAuthenticationType as error:
        if password is not None and set(error.allowed_types) == {"publickey"}:
            await message.reply_text("سرور فقط ورود با کلید SSH را می‌پذیرد. از «آپلود فایل SSH» استفاده کن.")
        else:
            await message.reply_text("سرور این روش ورود SSH را نپذیرفت. روش دسترسی را در کنسول سرور بررسی کن.")
        return False
    except paramiko.AuthenticationException:
        if password is not None:
            await message.reply_text(
                "اتصال به SSH رسید، اما ورود با رمز کامل نشد. نام کاربری و رمز فعلی را بررسی کن. "
                "اگر هتزنر در ورود اول یا بعد از بازنشانی درخواست تغییر رمز می‌دهد، "
                "آن مرحله را در Termux یا کنسول هتزنر کامل کن و بعد رمز جدید را به ربات بده."
            )
        else:
            await message.reply_text("اتصال به SSH رسید، اما سرور کلید را نپذیرفت. نام کاربری و کلید را بررسی کن.")
        return False
    except OSError:
        await message.reply_text(
            "ربات به پورت SSH دسترسی پیدا نکرد. IP، پورت و دسترسی فایروال به IP میزبان ربات را بررسی کن."
        )
        return False
    except (paramiko.SSHException, ValueError):
        await message.reply_text("نشست SSH کامل نشد. همان IP و نام کاربری را در Termux یا کنسول سرور امتحان کن.")
        return False
    if state["action"] == "add_backpack_server":
        try:
            if not private_operator(update):
                clear(context)
                return True
            uid = update.effective_user.id
            address, username = state["address"], state["username"]
            save_server(uid, address, username, password, key_data)
            sid, = ADMIN_DB.execute(
                "SELECT id FROM servers WHERE user_id=? AND host=? AND port=? AND username=?",
                (uid, *address, username),
            ).fetchone()
        except sqlite3.Error:
            await message.reply_text("اتصال برقرار شد، اما ذخیرهٔ سرور ناموفق بود.")
            return False
        finally:
            client.close()
        role, picker = state["backpack_role"], state["backpack"]
        clear(context)
        context.user_data["backpack"] = picker
        if sid == picker.get("iran"):
            await message.reply_text("این سرور برای ایران انتخاب شده. سرور دیگری برای خارج انتخاب کن.")
        else:
            await message.reply_text("✅ سرور ذخیره و برای " + ("ایران" if role == "iran" else "خارج") + " انتخاب شد.")
        await backpack.wizard(update, context, MAIN_OWNER_ID, torrent_servers, torrent_login, run,
                              added=(role, sid))
        return True
    if state["action"] == "add_sudoku_server":
        try:
            save_server(update.effective_user.id, state["address"], state["username"], password, key_data)
        except sqlite3.Error:
            await message.reply_text("اتصال برقرار شد، اما ذخیرهٔ سرور ناموفق بود.")
            return False
        finally:
            client.close()
        clear(context)
        await message.reply_text("✅ سرور ذخیره شد. برای نصب Sudoku، آن را از فهرست انتخاب کن.")
        await show_sudoku_servers(message, context, update.effective_user.id,
                                  expires=time.monotonic() + sudoku_install.PICKER_TTL)
        return True
    if state["action"] == "add_tunnel_gateway":
        try:
            save_server(update.effective_user.id, state["address"], state["username"], password, key_data)
        except sqlite3.Error:
            await message.reply_text("اتصال برقرار شد، اما ذخیرهٔ سرور ناموفق بود.")
            return False
        finally:
            client.close()
        clear(context)
        tunnel_state = context.user_data["port_tunnel"] = {"admin": True}
        await message.reply_text("✅ سرور ذخیره شد. برای استفاده به‌عنوان ورودی تانل، آن را از فهرست انتخاب کن.")
        await port_tunnel_gateway_picker(message, tunnel_state)
        return True
    if remember:
        try:
            save_server(update.effective_user.id, state["address"], state["username"], password, key_data)
        except sqlite3.Error:
            await message.reply_text("اتصال برقرار شد، اما ذخیرهٔ سرور ناموفق بود.")
    if state["action"] == "ssh":
        state["client"] = client
        state["expires"] = time.monotonic() + 600
        state["expiry_job"] = context.application.job_queue.run_once(
            expire, 600, data=client, user_id=update.effective_user.id,
        )
        await message.reply_text("متصل شدی. هر پیام یک دستور جداگانه است. برای بستن اتصال /cancel را بزن.")
        return True
    action = state["action"]
    try:
        await operate(message, state, client)
    except (OSError, paramiko.SSHException):
        await message.reply_text("ارتباط قطع شد یا مهلت عملیات تمام شد.")
    finally:
        client.close()
        clear(context)
    if action == "panel_install":
        await message.reply_text("پنل پاسارگارد", reply_markup=panel_menu())
    elif action != "ssl":
        await message.reply_text("عملیات بعدی را انتخاب کن.", reply_markup=menu(private_operator(update)))
    return True


async def expire(context):
    client = context.job.data
    if context.user_data.get("client") is client:
        context.user_data.pop("expiry_job", None)
        clear(context)


async def report_error(update, context):
    # Exception messages and update bodies can include credentials.
    logging.error("Bot handler failed (%s)", type(context.error).__name__)
    if getattr(update, "effective_message", None) and private_admin(update):
        try:
            await update.effective_message.reply_text("ادامهٔ این مرحله ناموفق بود. از مرحلهٔ قبل یا منوی اصلی دوباره شروع کن.")
        except TelegramError:
            pass


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    configured_owners = [int(value) for value in os.environ["TELEGRAM_ADMIN_IDS"].split(",")]
    MAIN_OWNER_ID = configured_owners[0]
    OWNER_IDS = set(configured_owners)
    ADMIN_DB, ADDED_ADMINS = load_admins()
    SERVER_CIPHER = init_servers(ADMIN_DB)
    import upload_control
    LOCAL_TELEGRAM, port = upload_control.startup()
    hermes_downloader.LOCAL_API = f"http://127.0.0.1:{port}"
    api = hermes_downloader.LOCAL_API
    options = dict(base_url=api + "/bot", base_file_url=api + "/file/bot", local_mode=True) if LOCAL_TELEGRAM else {}
    telegram_bot = navigation.NavigationBot(
        os.environ["TELEGRAM_BOT_TOKEN"], user_has_access, lambda: bot_preferences()[0], cleanup_db=ADMIN_DB, **options,
    )
    application = Application.builder().bot(telegram_bot).post_init(start_services).post_stop(stop_services).build()

    application.add_handler(TypeHandler(Update, license_gate), group=-2)
    application.add_handler(MessageHandler(
        filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE & ~filters.StatusUpdate.ALL,
        navigation.like_message, block=False,
    ), group=-1)

    def add(handler):
        handler.callback = navigation.track(handler.callback, user_has_access, stickers_enabled, custom_sticker)
        application.add_handler(handler)

    add(CommandHandler("backpack", backpack_button))
    add(CallbackQueryHandler(backpack_button, pattern=r"^bp:"))
    add(CommandHandler("movies", cinema_button))
    add(CallbackQueryHandler(cinema_button,pattern=cinema.PATTERN))
    add(CommandHandler(["downloads", "uploads"], downloader_button))
    add(CallbackQueryHandler(downloader_button, pattern=r"^dl:up:(?:menu|video|split_local|split_cloud|clean|install|on|off|confirm_on|confirm_off)\Z"))
    add(CallbackQueryHandler(downloader_button,pattern="^"+torrent_search.PATTERN+r"\Z"))
    add(CallbackQueryHandler(downloader_button, pattern=r"^(?:dl:torrent|" + torrent_manager.PATTERN + r")\Z"))
    add(CallbackQueryHandler(downloader_button, pattern=(
        r"^dl:(?:menu|page:[0-9]|pick:[a-f0-9]{20}:(?:qualities|photo|best|mp3|m4a|[0-9]{1,5})|(?:pause|resume|cancel|delete|info|link|audio|send):[a-f0-9]{20})\Z"
    )))
    application.add_handler(CallbackQueryHandler(
        education_button, pattern=r"^edu:vote:[0-9a-f]{16}:[01]$",
    ))
    add(CallbackQueryHandler(
        education_button, pattern=(
            r"^edu:(?:menu|0:ask|[12]:(?:destination|topics|manual|review|auto|make|free|tone|gap|limit|window|times|length|footer|topic:[a-z]+|(?:send|edit|rewrite|reject):[a-f0-9]{16})"
            r"|[012]:(?:menu|check|dsbalance|models|backup(?::off)?|(?:ds|vb)?list:[0-9]{1,4}"
            r"|(?:(?:ds|vb)?(?:pick|try)|vbprice):[a-f0-9]{16}|(?:backup|key|model):(?:Vibi|DeepSeek|Gemini|Claude|OpenAI|OpenRouter)))$"
        ),
    ))
    application.add_handler(CallbackQueryHandler(config_vote_button, pattern=CHANNEL_VOTE))
    application.add_handler(CallbackQueryHandler(navigation_button, pattern=r"^nav:(?:back|main)$"))
    add(CommandHandler(["start", "menu"], start))
    add(CommandHandler("servers", servers_command))
    add(CommandHandler("datacenters", datacenters_button))
    add(CommandHandler("ip", global_ip_button))
    add(CommandHandler("resources", host_resources_button))
    add(CommandHandler("cancel", cancel))
    add(CommandHandler("update", update_command))
    add(CommandHandler("license", redeem_license_entry))
    add(CallbackQueryHandler(redeem_license_entry, pattern=r"^redeem_license$"))
    add(CallbackQueryHandler(cancel, pattern=r"^cancel$"))
    add(CallbackQueryHandler(
        totp_button,
        pattern=r"^(?:twofa(?::(?:mine|shared|add|bulk))?|tfa:[a-f0-9]{16}:(?:menu|mine|shared|refresh|sharing|grant|rename|delete|confirm|bulk_next|(?:pick|page|toggle|bulk_page):[0-9]{1,8}))$",
    ))
    add(CallbackQueryHandler(
        doprax_button,
        pattern=r"^(?:doprax|dop:(?:key|balance|list|new)|dp:[a-f0-9]{16}:(?:(?:pick|page|list):[0-9]{1,8}|menu|refresh|access|start|stop|reboot|delete|confirm))$",
    ))
    add(CallbackQueryHandler(gcore_button, pattern=r"^(?:gcore|gc:(?:add|search|list:[0-9]{1,18}:[0-9]{1,8}|(?:account|key|new|usage|rename|page):[0-9]{1,18}|[a-f0-9]{16}:(?:HTTP|HTTPS|confirm)))$"))
    add(CallbackQueryHandler(nan_button, pattern=(
        r"^(?:nan:(?:halt:[a-f0-9]{16}|topup|bills|cycles|list|add|buy|balance|wallet|(?:invoice|view|page):[0-9]{1,19})|nx:[a-f0-9]{16}:"
        r"(?:list|rename|refresh|password|save|start|stop|reboot|forget|confirm|cycle|cycles|toggle|drop|ccap|ratebuy|raterenew|rateswitch|ratedaily|rateok|ed(?:it|pause|save|interval|overlap|cap|dns|spec)|(?:plan|cpage)[0-9]{1,19}|extend|alert|hourly|hours[357]|(?:pick|more)[0-9]{1,5}))$"
    )))
    add(CallbackQueryHandler(nocthost_button, pattern=r"^(?:nocthost|nh:(?:key|list|new|balance|topup|deposits)|np:[a-f0-9]{16}:(?:(?:pick|page):[0-9]{1,8}|list|ipv4|nat|refresh|windows|root_password|start|stop|reboot|delete|confirm))$"))
    add(CallbackQueryHandler(datacenter_node_button, pattern=r"^dcnode:[a-f0-9]{16}:(?:install|usage)$"))
    add(CallbackQueryHandler(shelter_button, pattern=(
        r"^(?:sh:(?:menu|wallet|key|list|monthly|hourly)|shx:[a-f0-9]{16}:"
        r"(?:menu|list|confirm|usage|detail|delete|restart|start|stop|(?:pick|page)[0-9]{1,6}))$")))
    add(CallbackQueryHandler(mizbanertebat_button, pattern=r"^(?:mizbanertebat|miz:(?:key|test|list|balance|create)|mz:[a-f0-9]{16}:(?:menu|list|refresh|start|stop|reboot|delete|confirm|(?:pick|page)[0-9]{1,6}))$"))
    add(CallbackQueryHandler(
        port_tunnel_button,
        pattern=r"^(?:port_tunnel|pt_admin|pt_request:[0-9]+:(?:approve|reject)|pt:[a-f0-9]{16}:(?:gateway|add_gateway|new|list|stats|test|auto_port|other_port|approve|disable|reject|delete|confirm|(?:pick|page):[0-9]{1,8}))$",
    ))
    add(CallbackQueryHandler(publish_button, pattern=r"^publish:(?:menu|[12]:(?:menu|group|single|destination|hours|count|name|header|footer|ping|start|stop|now))$"))
    add(CallbackQueryHandler(collector_button, pattern=r"^collect:(?:menu|sources|add|time|file|text|set:(?:0|1|3|6|12|24)|remove:[a-z0-9_]{4,32})$"))
    add(CallbackQueryHandler(config_rename_button, pattern=r"^config_rename$"))
    add(CallbackQueryHandler(dashboard_button, pattern=r"^dashboard$"))
    add(CallbackQueryHandler(idle_servers_button, pattern=r"^idle_servers$"))
    add(CallbackQueryHandler(datacenters_button, pattern=r"^datacenters$"))
    add(CallbackQueryHandler(
        replacement_button,
        pattern=r"^(?:replacement_(?:list|add)|rp:[a-f0-9]{16}:(?:(?:pick|page):[0-9]{1,8}|provider:(?:hetzner|linode|kamatera|vultr|cherry)|keep|auto|list|cancel|ping))$",
    ))
    add(CallbackQueryHandler(
        host_monitor_button, pattern=r"^(?:hc:monitor|hm:[a-f0-9]{16}:(?:add|test|interval|(?:remove|page):[0-9]{1,8}))$",
    ))
    add(CallbackQueryHandler(
        host_check_button, pattern=r"^(?:host_checks|hc:(?:ping|info))$",
    ))
    add(CallbackQueryHandler(
        aws_button,
        pattern=r"^(?:aws(?::(?:list|new|key))?|awp:[a-f0-9]{16}:(?:(?:pick|page):[0-9]{1,8}|confirm|list|refresh|start|stop|reboot|terminate))$",
    ))
    add(CallbackQueryHandler(resource_watch_button, pattern=r"^(?:resource_watch|rw:[a-f0-9]{16}:(?:pick|page):[0-9]{1,8})$"))
    add(CallbackQueryHandler(quality_button, pattern=r"^quality:(?:menu|add|report|remove:[0-9]{1,19})$"))
    add(CallbackQueryHandler(dns_watch_button, pattern=r"^dw:(?:menu|setup|stop)$"))
    add(CallbackQueryHandler(
        disconnected_nodes_button,
        pattern=r"^(?:pg:disconnected|pn:[a-f0-9]{16}:(?:page|reconnect|delete|confirm|replace|targets|target|apply|bulk|bulkconfirm):[0-9]{1,19})$",
    ))
    add(CallbackQueryHandler(node_history_button, pattern=(
        r"^(?:node_history(?::[0-9]{1,8})?|nm:(?:pick|read|rebuild):[0-9]{1,19}|nm:confirm:[0-9]{1,19}:[a-f0-9]{16})$"
    )))
    add(CallbackQueryHandler(host_template_button, pattern=(
        r"^(?:pg:templates|pgt:[a-f0-9]{16}:(?:add|page:[0-9]{1,8}|(?:manage|edit|delete|confirm|pick):[0-9]{1,19}))$"
    )))
    add(CallbackQueryHandler(panel_install_button, pattern=r"^pg:install(?::confirm:[a-f0-9]{16})?$"))
    add(CallbackQueryHandler(select, pattern=r"^(ssh|node|ssl|on|off|update)$"))
    add(CallbackQueryHandler(saved_domain_input, pattern=(
        r"^(?:pg:(?:domains|save-domain)|pgd:[a-f0-9]{16}:(?:search|confirm|(?:pick|page):[0-9]{1,8}))$"
    )))
    add(CallbackQueryHandler(pg_dns_input, pattern=(
        r"^pgdns:[a-f0-9]{16}:(?:new|replace|search|domain|ip|saved:[0-9]{1,19}|(?:pick|page|savedpage):[0-9]{1,8})$"
    )))
    add(CallbackQueryHandler(
        panel_button,
        pattern=r"^(?:pg|pg:(?:key|default|hosts|usage-low|usage-high|usage-ip|usage-window:[a-f0-9]{16}:(?:1|3|6|24)|(?:add|rename|address|nodeip):[a-f0-9]{24}|confirm:[a-f0-9]{24}(?::[a-f0-9]{16})?)|pgp:[a-f0-9]{16}:(?:(?:pick|page):[0-9]{1,8}|confirm))$",
    ))
    add(CallbackQueryHandler(
        cherry_button,
        pattern=r"^(?:cherry|ch:(?:key|new|servers|balance)|chp:[a-f0-9]{16}:(?:(?:pick|page):[0-9]{1,8}|power-on|power-off|reboot|delete|password|refresh|list|balance|confirm))$",
    ))
    add(CallbackQueryHandler(
        vultr_button,
        pattern=r"^(?:vultr|vu:(?:key|new|list)|vp:[a-f0-9]{16}:(?:(?:pick|page):[0-9]{1,8}|start|halt|reboot|delete|password|refresh|list|confirm))$",
    ))
    add(CallbackQueryHandler(
        backup_button, pattern=r"^(?:backup|db:(?:night_on|night_off|export|import|apply:[a-f0-9]{16}))$",
    ))
    add(CallbackQueryHandler(
        cloudflare_button,
        pattern=r"^(?:cloudflare|cf:(?:key|zones|add)|cp:[a-f0-9]{16}:(?:(?:pick|page):[0-9]{1,8}|accounts|replace|zones|add_zone|zone_confirm|account_menu|list|edit_list|search|search_ip|dns|add|type:(?:A|AAAA|CNAME|NS)|field:(?:name|content|proxied|ttl)|proxy:(?:on|off)|ttl:(?:1|60|300|600|1800|3600)|delete|confirm|rotate|rot_(?:next|review|confirm|list|refresh|now|cancel|delete|remove|replace|page:[0-9]{1,8})))$",
    ))
    add(CallbackQueryHandler(
        hetzner_button,
        pattern=r"^(?:hetzner|he:add|hp:[a-f0-9]{16}:(?:(?:pick|page):[0-9]{1,8}|new|replace|accounts|project_menu|billing|floating|float_(?:new|list|ipv4|ipv6|delete|assign|status|guest|detach)|poweron|shutdown|reboot|refresh|list|delete|password|reset_status|confirm))$",
    ))
    add(CallbackQueryHandler(
        linode_button, pattern=r"^(?:linode|li:(?:details:[0-9]{1,19}:[0-9]{1,19}|add|key|new|servers|(?:account|default|billing|new|servers|key|rename|accounts|creation):[0-9]{1,19})|lp:[a-f0-9]{16}:(?:(?:pick|page):[0-9]{1,8}|count:[0-9]{1,2}|boot|shutdown|reboot|refresh|list|delete|resize|confirm|forget|account|use_default))$",
    ))
    add(CallbackQueryHandler(kamatera_button, pattern=r"^(?:kamatera|km:(?:key|new|(?:account|key|new|servers|status|accounts_page|create_page):[0-9]{1,18}|make:[a-f0-9]{16}))$"))
    add(CallbackQueryHandler(
        kamatera_create_button,
        pattern=r"^kmc:[a-f0-9]{16}:(?:pick|page|back):[0-9]{1,8}$",
    ))
    add(CallbackQueryHandler(
        kamatera_server_button,
        pattern=r"^kms:[a-f0-9]{16}:(?:(?:page|detail):[0-9]+|power:(?:on|off|restart)|(?:confirm|status|delete):0|confirm:delete)$",
    ))
    add(CallbackQueryHandler(
        operator_users_button,
        pattern=r"^(?:operator:(?:users|licensed|compose)|op:[a-f0-9]{16}:(?:(?:pick|page):[0-9]{1,8}|compose|write|list|back|confirm))$",
    ))
    add(CallbackQueryHandler(global_ip_button, pattern=r"^global_ip$"))
    add(CallbackQueryHandler(host_resources_button, pattern=r"^host_resources$"))
    add(CallbackQueryHandler(my_servers, pattern=r"^my_servers$"))
    add(CallbackQueryHandler(sudoku_button, pattern=sudoku_install.CALLBACK_PATTERN))
    add(CallbackQueryHandler(warp_button, pattern=hermes_warp.PATTERN))
    add(CallbackQueryHandler(
        server_button,
        pattern=r"^s:[0-9a-f]{12}:(?:pick|page|new|connect|warp|delete|folder_new|folders_page|search|folder|move|move_page|move_to|new_password):[0-9]{1,19}$",
    ))
    add(CallbackQueryHandler(
        license_button,
        pattern=r"^(?:license_panel|lic:(?:add|list|create|colors|theme_(?:original|primary|success|danger|plain)|stickers_on|stickers_off|sticker_set|sticker_reset)|licp:[a-f0-9]{16}:(?:(?:page|pick):[0-9]{1,8}|back|revoke))$",
    ))
    add(CallbackQueryHandler(ssh_host_key_button, pattern=r"^ssh_host:[a-f0-9]{16}$"))
    add(CallbackQueryHandler(ssh_auth_button, pattern=r"^sa:[a-f0-9]{16}:(?:password|upload|local)$"))
    add(MessageHandler(filters.Sticker.ALL & filters.ChatType.PRIVATE, receive_menu_sticker))
    add(MessageHandler(filters.Document.ALL, ssh_or_backup_document))
    add(MessageHandler(filters.TEXT, handle_text))
    application.add_error_handler(report_error)
    application.job_queue.run_daily(nightly_backup, time=BACKUP_TIME, job_kwargs={"misfire_grace_time": 3600})
    application.job_queue.run_repeating(cleanup_messages_job, interval=10, first=5)
    application.job_queue.run_repeating(dns_rotation_job, interval=15, first=1)
    application.job_queue.run_repeating(host_monitor_job, interval=60, first=5)
    application.job_queue.run_repeating(dns_watch_job, interval=60, first=10)
    application.job_queue.run_repeating(quality_job, interval=60, first=20)
    application.job_queue.run_repeating(resource_watch_job, interval=60, first=25)
    application.job_queue.run_repeating(education_job, interval=60, first=35)
    application.job_queue.run_repeating(publish_job, interval=60, first=25)
    application.job_queue.run_repeating(collector_job, interval=60, first=20)
    application.job_queue.run_repeating(dispatch_nan_cycles, interval=30, first=20)
    application.job_queue.run_repeating(balance_alert_job, interval=900, first=35)
    application.job_queue.run_repeating(nan_topup_job, interval=60, first=25)
    application.job_queue.run_repeating(nan_expiry_job, interval=30, first=12)
    application.job_queue.run_repeating(nan_delivery_job, interval=15, first=8)
    application.job_queue.run_repeating(cloud_saved_job, interval=60, first=10)
    application.job_queue.run_repeating(replacement_job, interval=30, first=15)
    pending_update = ADMIN_DB.execute(
        "SELECT chat_id, message_id, revision FROM bot_update_progress WHERE id = 1",
    ).fetchone()
    if pending_update:
        try:
            startup_revision = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, check=True,
                capture_output=True, text=True, timeout=5,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            startup_revision = None
        application.bot_data["update_startup_revision"] = startup_revision
        application.job_queue.run_repeating(finish_bot_update, interval=20, first=1, data=pending_update)
    application.run_polling(drop_pending_updates=True, allowed_updates=["message", "callback_query"])
