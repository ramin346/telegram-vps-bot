"""Shared TCP gateway configuration and request records."""

import base64
from ipaddress import ip_address
from pathlib import Path
import re
import secrets
import shlex

PORTS = range(20000, 21000)
FIELDS = "id, user_id, target, target_port, status, gateway_id, listen_port, endpoint, marker"

REMOTE = r"""
set -eu
[ "$(id -u)" = 0 ] || exit 77
command -v systemctl >/dev/null && [ -d /run/systemd/system ] || exit 69
operation=$1
listen=$2
marker=$3
unit="telegram-vps-shared-$listen"
socket="/etc/systemd/system/$unit.socket"
service="/etc/systemd/system/$unit.service"
counter="/var/lib/$unit/sent-bytes"
relay_dir=/usr/local/lib/telegram-vps-tunnel
relay="$relay_dir/$unit.py"
matches() { [ -f "$service" ] && grep -Fxq "# Telegram relay $marker" "$service"; }

if [ "$operation" = stats ]; then
    matches || exit 79
    if [ -f "$counter" ]; then cat "$counter"; else printf '0\n'; fi
    exit 0
fi

if [ "$operation" = test ]; then
    matches || exit 79
    systemctl is-active --quiet "$unit.socket" || exit 80
    timeout 5 bash -c 'exec 3<>"/dev/tcp/$1/$2"' probe "$4" "$5" || exit 76
    exit 0
fi

command -v flock >/dev/null || exit 69
exec 9>/run/lock/telegram-vps-port-tunnel.lock
flock -w 8 9 || exit 75
if [ "$operation" = move ]; then
    matches && [ -f "$socket" ] && [ ! -L "$socket" ] || exit 79
    old=$4
    next=$5
    mode=$6
    current=$(sed -n 's/^ListenStream=//p' "$socket")
    case "$current" in
        "0.0.0.0:$old"|"[::]:$old"|"0.0.0.0:$next"|"[::]:$next") ;;
        *) exit 79 ;;
    esac
    bind="${current%:*}:$next"
    if [ "$current" = "$bind" ]; then
        if [ "$mode" = active ]; then
            systemctl start "$unit.socket"
            systemctl is-active --quiet "$unit.socket"
        fi
        exit 0
    fi
    command -v ss >/dev/null || exit 69
    listeners=$(ss -H -ltn "sport = :$next")
    [ -z "$listeners" ] || exit 74
    stage=$(mktemp -d)
    committed=0
    cp -- "$socket" "$stage/original"
    rollback_move() {
        if [ "$committed" = 0 ]; then
            install -m 644 "$stage/original" "$socket"
            systemctl daemon-reload || true
            if [ "$mode" = active ]; then systemctl start "$unit.socket" || true; fi
        fi
        rm -rf -- "$stage"
    }
    trap rollback_move EXIT
    sed "s/^ListenStream=.*/ListenStream=$bind/" "$stage/original" >"$stage/new"
    systemctl stop "$unit.socket"
    systemctl stop "$unit.service"
    install -m 644 "$stage/new" "$socket"
    systemctl daemon-reload
    if [ "$mode" = active ]; then
        systemctl start "$unit.socket"
        systemctl is-active --quiet "$unit.socket"
    fi
    committed=1
    exit 0
fi
if [ "$operation" = disable ]; then
    matches || exit 79
    systemctl disable --now "$unit.socket"
    systemctl stop "$unit.service"
    exit 0
fi
if [ "$operation" = delete ]; then
    if ! matches; then
        for item in "$service" "$socket" "$relay" "/var/lib/$unit" "/var/lib/private/$unit"; do
            if [ -e "$item" ] || [ -L "$item" ]; then exit 79; fi
        done
        exit 0
    fi
    if [ -f "$socket" ]; then systemctl disable --now "$unit.socket"; fi
    systemctl stop "$unit.service"
    if [ -e "/var/lib/$unit" ] || [ -d "/var/lib/private/$unit" ]; then
        systemctl clean --what=state "$unit.service"
    fi
    rm -f -- "$socket" "$relay" "$service"
    systemctl daemon-reload
    exit 0
fi
[ "$operation" = install ] || exit 64
destination=$4
target_port=$5
family=$6
command -v ss >/dev/null && command -v timeout >/dev/null && [ -x /usr/bin/python3 ] || exit 69
if matches && [ -f "$socket" ]; then
    systemctl enable --now "$unit.socket"
    systemctl is-active --quiet "$unit.socket"
    exit 0
fi
if [ -e "$socket" ] || [ -L "$socket" ] || [ -e "$service" ] || [ -L "$service" ]; then
    exit 74
fi
listeners=$(ss -H -ltn "sport = :$listen")
[ -z "$listeners" ] || exit 74
timeout 5 bash -c 'exec 3<>"/dev/tcp/$1/$2"' probe "$destination" "$target_port" || exit 76

stage=$(mktemp -d)
committed=0
rollback() {
    if [ "$committed" = 0 ]; then
        systemctl disable --now "$unit.socket" >/dev/null 2>&1 || true
        systemctl stop "$unit.service" >/dev/null 2>&1 || true
        rm -f -- "$socket" "$service" "$relay"
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi
    rm -rf -- "$stage"
}
trap rollback EXIT
if [ "$family" = 6 ]; then bind="[::]:$listen"; else bind="0.0.0.0:$listen"; fi
cat >"$stage/socket" <<EOF
[Socket]
ListenStream=$bind

[Install]
WantedBy=sockets.target
EOF
cat >"$stage/service" <<EOF
# Telegram relay $marker
[Service]
ExecStart=/usr/bin/python3 $relay $destination $target_port
DynamicUser=yes
NoNewPrivileges=yes
StateDirectory=$unit
UMask=0077
TimeoutStopSec=15s
EOF
printf '%s' "$7" | base64 -d >"$stage/relay"
install -d -m 755 "$relay_dir"
install -m 644 "$stage/relay" "$relay"
install -m 644 "$stage/service" "$service"
install -m 644 "$stage/socket" "$socket"
systemctl daemon-reload
systemctl enable --now "$unit.socket"
systemctl is-active --quiet "$unit.socket"
committed=1
"""

ERRORS = {
    69: "سرور ورودی به Linux، systemd و Python 3 نیاز دارد.",
    74: "پورت روی سرور ورودی اشغال است.",
    75: "یک تغییر دیگر روی سرور ورودی در حال اجراست.",
    76: "سرور ورودی نتوانست به IP و پورت مقصد وصل شود.",
    77: "ساخت و مدیریت تانل به root یا sudo بدون رمز نیاز دارد.",
    78: "پورت ورودی و پورت مقصد روی یک آدرس یکسان‌اند و باعث حلقه می‌شوند.",
    79: "تنظیمات این تانل روی سرور ورودی قابل شناسایی نبود.",
    80: "سوکت ورودی تانل روی سرور فعال نیست.",
}


def init(db):
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS shared_tunnel_settings (
                id INTEGER PRIMARY KEY CHECK(id = 1), gateway_id INTEGER NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS shared_tunnels (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                target TEXT NOT NULL, target_port INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                gateway_id INTEGER, listen_port INTEGER, endpoint TEXT, marker TEXT NOT NULL UNIQUE,
                UNIQUE (gateway_id, listen_port)
            )
        """)

        columns = {row[1] for row in db.execute("PRAGMA table_info(shared_tunnels)")}
        if "requested_port" not in columns:
            db.execute("ALTER TABLE shared_tunnels ADD COLUMN requested_port INTEGER")
        if "unit_port" not in columns:
            db.execute("ALTER TABLE shared_tunnels ADD COLUMN unit_port INTEGER")
            db.execute("UPDATE shared_tunnels SET unit_port = listen_port")
        if "move_port" not in columns:
            db.execute("ALTER TABLE shared_tunnels ADD COLUMN move_port INTEGER")


def requested_port(db, tunnel_id):
    return db.execute("SELECT requested_port FROM shared_tunnels WHERE id = ?", (tunnel_id,)).fetchone()[0]


def port_settings(db, tunnel_id):
    return db.execute("SELECT unit_port, move_port FROM shared_tunnels WHERE id = ?", (tunnel_id,)).fetchone()


def occupied_ports(db, gateway_id, except_id=0):
    return {port for row in db.execute(
        "SELECT listen_port, unit_port FROM shared_tunnels WHERE gateway_id = ? AND id != ?",
        (gateway_id, except_id),
    ) for port in row if port is not None}


def destination(value):
    if "%" in value:
        raise ValueError
    ip = ip_address(value.strip())
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if not ip.is_global or ip.is_multicast:
        raise ValueError
    return str(ip)


def port(value):
    if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
        raise ValueError
    return int(value)


def endpoint(host, number):
    return f"[{host}]:{number}" if ":" in host else f"{host}:{number}"


def gateway(db):
    row = db.execute("SELECT gateway_id FROM shared_tunnel_settings WHERE id = 1").fetchone()
    return row[0] if row else None


def set_gateway(db, gateway_id):
    with db:
        db.execute("INSERT OR REPLACE INTO shared_tunnel_settings VALUES (1, ?)", (gateway_id,))


def add(db, user_id, host, target_port, *, requested=None, gateway_id=None):
    with db:
        return db.execute(
            "INSERT INTO shared_tunnels(user_id, target, target_port, marker, requested_port, gateway_id) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, host, target_port, secrets.token_hex(16), requested, gateway_id),
        ).lastrowid


def get(db, tunnel_id):
    return db.execute(f"SELECT {FIELDS} FROM shared_tunnels WHERE id = ?", (tunnel_id,)).fetchone()


def reserve(db, tunnel_id, gateway_id, excluded, *, requested=None):
    used = occupied_ports(db, gateway_id)
    options = (requested,) if requested is not None else PORTS
    listen = next((number for number in options if number not in used and number not in excluded), None)
    if listen is not None:
        with db:
            db.execute("""
                UPDATE shared_tunnels SET gateway_id = ?, listen_port = ?, unit_port = ?, status = 'provisioning' WHERE id = ?
            """, (gateway_id, listen, listen, tunnel_id))
    return listen


def command(sudo, operation, listen, marker, target, target_port, family, *, move=None):
    args = ["bash", "-c", REMOTE, "shared-tunnel", operation, str(listen), marker]
    if operation == "move":
        old, next_port, status = move
        args.extend([str(old), str(next_port), status])
    if operation == "test":
        args.extend([target, str(target_port)])
    if operation == "install":
        relay = Path(__file__).with_name("tunnel_relay.py").read_bytes()
        args.extend([target, str(target_port), str(family), base64.b64encode(relay).decode("ascii")])
    return sudo + shlex.join(args)
