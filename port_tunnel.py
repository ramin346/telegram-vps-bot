"""Manage fixed TCP relays on a Linux source host using systemd."""

from ipaddress import ip_address
import re
import shlex


INSTALL = r"""
set -eu
[ "$(id -u)" = 0 ] || exit 77
command -v systemctl >/dev/null && [ -d /run/systemd/system ] || exit 69
command -v flock >/dev/null && command -v ss >/dev/null && command -v timeout >/dev/null || exit 69
proxy=/usr/lib/systemd/systemd-socket-proxyd
[ -x "$proxy" ] || proxy=/lib/systemd/systemd-socket-proxyd
[ -x "$proxy" ] || exit 69

listen=$1
destination=$2
destination_port=$3
target=$4
family=$5
unit="telegram-vps-tunnel-$listen"
socket="/etc/systemd/system/$unit.socket"
service="/etc/systemd/system/$unit.service"
exec 9>/run/lock/telegram-vps-port-tunnel.lock
flock -w 5 9 || exit 75

if [ -e "$socket" ] || [ -L "$socket" ] || [ -e "$service" ] || [ -L "$service" ]; then
    exit 73
fi
listeners=$(ss -H -ltn "sport = :$listen")
[ -z "$listeners" ] || exit 74
timeout 5 bash -c 'exec 3<>"/dev/tcp/$1/$2"' probe "$destination" "$destination_port" || exit 76

stage=$(mktemp -d)
committed=0
rollback() {
    if [ "$committed" = 0 ]; then
        systemctl disable --now "$unit.socket" >/dev/null 2>&1 || true
        rm -f -- "$socket" "$service"
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi
    rm -rf -- "$stage"
}
trap rollback EXIT
if [ "$family" = 6 ]; then
    bind="[::]:$listen"
else
    bind="0.0.0.0:$listen"
fi

cat >"$stage/$unit.socket" <<EOF
[Unit]
Description=Telegram VPS TCP tunnel on port $listen

[Socket]
ListenStream=$bind

[Install]
WantedBy=sockets.target
EOF
cat >"$stage/$unit.service" <<EOF
[Unit]
Description=Telegram VPS TCP tunnel to $target

[Service]
ExecStart=$proxy $target
DynamicUser=yes
NoNewPrivileges=yes
EOF
install -m 644 "$stage/$unit.service" "$service"
install -m 644 "$stage/$unit.socket" "$socket"
systemctl daemon-reload
systemctl enable --now "$unit.socket"
systemctl is-active --quiet "$unit.socket"
committed=1
"""

LIST = r"""
for service in /etc/systemd/system/telegram-vps-tunnel-*.service; do
    [ -f "$service" ] || continue
    unit=${service##*/}
    unit=${unit%.service}
    port=${unit##*-}
    target=$(sed -n 's|^ExecStart=/\(usr/\)\?lib/systemd/systemd-socket-proxyd ||p' "$service")
    [ -n "$target" ] || continue
    status=$(systemctl is-active "$unit.socket" 2>/dev/null || :)
    printf '%s %s %s\n' "$port" "$target" "${status:-unknown}"
done
"""

INSTALL_ERRORS = {
    69: "این میزبان به systemd و systemd-socket-proxyd نیاز دارد.",
    73: "برای این پورت قبلاً تانل ساخته شده است.",
    74: "پورت ورودی روی سرور A اشغال است.",
    75: "یک تغییر دیگر در تانل‌های سرور در حال اجراست. دوباره امتحان کن.",
    76: "سرور A نتوانست به IP و پورت سرور B وصل شود.",
    77: "برای ساخت تانل، نام کاربری SSH باید root یا دارای sudo بدون رمز باشد.",
}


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


def install_command(sudo, listen, host, remote_port, family):
    return sudo + shlex.join([
        "bash", "-c", INSTALL, "port-tunnel", str(listen), host, str(remote_port),
        endpoint(host, remote_port), str(family),
    ])
