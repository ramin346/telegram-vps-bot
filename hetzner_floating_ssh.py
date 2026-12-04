"""Configure an assigned Hetzner Floating IP on the guest OS."""

from ipaddress import ip_address, ip_interface, ip_network
import shlex


SCRIPT = r"""
set -eu
[ "$(id -u)" = 0 ] || exit 77
command -v systemctl >/dev/null && [ -d /run/systemd/system ] || exit 69
ip=$(command -v ip) || exit 69
family=$1
address=$2
unit="telegram-vps-hetzner-fip-$3.service"
path="/etc/systemd/system/$unit"
devices=$("$ip" "-$family" -o route show default | awk '{for (i=1;i<NF;i++) if ($i=="dev") print $(i+1)}' | sort -u)
case "$devices" in ''|*[!a-zA-Z0-9_.:-]*) exit 73;; esac
if [ -L "$path" ]; then exit 75; fi
if [ -e "$path" ]; then
    grep -Fxq '# Managed by telegram-vps-bot (Hetzner Floating IP)' "$path" || exit 75
fi
tmp=$(mktemp /etc/systemd/system/.telegram-vps-fip.XXXXXX)
trap 'rm -f -- "$tmp"' EXIT
cat >"$tmp" <<EOF
# Managed by telegram-vps-bot (Hetzner Floating IP)
[Unit]
Description=Configure Hetzner Floating IP $address
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=$ip -$family address replace $address dev $devices

[Install]
WantedBy=multi-user.target
EOF
chmod 644 "$tmp"
"$ip" "-$family" address replace "$address" dev "$devices"
mv -f -- "$tmp" "$path"
systemctl daemon-reload
systemctl enable "$unit"
"""

ERRORS = {
    69: "برای ذخیرهٔ تنظیم، VPS باید Linux با systemd و ابزار ip داشته باشد.",
    73: "کارت شبکهٔ مسیر پیش‌فرض به‌صورت یکتا پیدا نشد.",
    75: "فایل سرویس هم‌نام روی VPS وجود دارد.",
    77: "برای تنظیم IP به root یا sudo بدون رمز نیاز است.",
}


def guest_address(floating_ip):
    value = floating_ip["ip"]
    if floating_ip["type"] == "ipv4":
        address = ip_address(value)
        if address.version != 4:
            raise ValueError
        return 4, f"{address}/32"
    if floating_ip["type"] != "ipv6":
        raise ValueError
    network = ip_interface(value if "/" in value else value + "/64").network
    if network.version != 6 or network.prefixlen != 64:
        raise ValueError
    return 6, f"{network.network_address + 1}/64"


def primary_networks(server):
    networks = []
    for family, prefix in (("ipv4", 32), ("ipv6", 64)):
        value = ((server.get("public_net") or {}).get(family) or {}).get("ip")
        if value:
            networks.append(ip_network(value if "/" in value else f"{value}/{prefix}", strict=False))
    return networks


def command(username, floating_ip):
    family, address = guest_address(floating_ip)
    sudo = "" if username == "root" else "sudo -n "
    return sudo + shlex.join(["bash", "-c", SCRIPT, "hetzner-floating-ip", str(family), address, str(int(floating_ip["id"]))])
