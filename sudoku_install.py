"""Install the pinned Sudoku setup on a separately confirmed, saved VPS."""

import re
import shlex

INSTALLER_REV = "9bdb79327995816f55528a8bd96076c9014d29f7"
INSTALLER_SHA256 = "34595ab0e688865a15ab5e1f9949c27b7ca32e42dabc54c134dca67f1b0a8154"
INSTALLER_URL = f"https://raw.githubusercontent.com/SUDOKU-ASCII/easy-install/{INSTALLER_REV}/install.sh"
KERNEL_VERSION = "v0.5.2-1"
DEFAULT_PORT = 8443
PICKER_TTL = 300
CALLBACK_PATTERN = r"^(?:sudoku_install|sudoku_add_server|sd:[a-f0-9]{16}:(?:pick:[0-9]{1,19}|page:[0-9]{1,8}))$"

_ERRORS = {
    71: "این VPS باید Linux با systemd فعال، curl، ss، flock و sha256sum داشته باشد.",
    72: "روی VPS اثری از نصب قبلی Sudoku پیدا شد. چیزی بازنویسی نکردم.",
    73: "پورت 8443/TCP اشغال است؛ سرویس فعلی را دست نزدم. یک VPS آزمایشی دیگر را انتخاب کن.",
    74: "دانلود نسخهٔ مشخص نصب‌کننده از GitHub یا بررسی هش آن ناموفق بود.",
    75: "نصب‌کننده کامل نشد. ممکن است بخشی از نصب انجام شده باشد؛ قبل از تلاش دوباره وضعیت سرویس را در کنسول بررسی کن.",
    76: "یک نصب Sudoku دیگر روی همین VPS در حال اجراست.",
    77: "نصب تمام شد، اما سرویس فعال و شنود روی پورت انتخاب‌شده تأیید نشد.",
    78: "دسترسی root برای نصب تأیید نشد. از root یا sudo بدون رمز استفاده کن.",
}
_LINK = re.compile(r"sudoku://[A-Za-z0-9_.~:/?&=+@%#\-]{8,1700}")

_SCRIPT = r"""
set -eu
port=$1
case "$port" in 8443) ;; *) exit 73;; esac
export LC_ALL=C
[ "$(id -u)" -eq 0 ] || exit 78
for prog in curl ss systemctl sha256sum grep timeout mktemp; do
    command -v "$prog" >/dev/null || exit 71
done
[ -d /run/systemd/system ] || exit 71
if [ -e /etc/sudoku ] || [ -e /usr/local/bin/sudoku ] ||
   [ -e /usr/local/bin/sudoku-dash ] || [ -e /usr/local/bin/sudoku-sing-box ] ||
   systemctl cat sudoku.service >/dev/null 2>&1 ||
   systemctl cat sudoku-sing-box.service >/dev/null 2>&1; then
    exit 72
fi
ss -H -ltn "sport = :$port" > /dev/null || exit 71
if [ -n "$(ss -H -ltn "sport = :$port")" ]; then exit 73; fi
umask 077
bundle=$(mktemp -d)
trap 'rm -rf -- "$bundle"' EXIT
curl -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 15 --max-time 90 "$2" -o "$bundle/install.sh" || exit 74
printf '%s  %s\n' "$3" "$bundle/install.sh" | sha256sum -c >/dev/null || exit 74
timeout --kill-after=15s 20m env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C TERM=dumb \
    SUDOKU_PORT="$port" SUDOKU_WARP=false SUDOKU_AEAD=chacha20-poly1305 \
    SUDOKU_VERSION="$4" SUDOKU_DASH_URL="$2" \
    bash "$bundle/install.sh" install </dev/null || exit 75
systemctl is-active --quiet sudoku.service || exit 77
[ -n "$(ss -H -ltn "sport = :$port")" ] || exit 77
"""


class InstallError(Exception):
    """Safe message that can be sent in Telegram."""


def install(run, client, username, port):
    if type(port) is not int or port != DEFAULT_PORT:
        raise ValueError("Invalid Sudoku port")
    # Quote all arguments and do not accept executable text from the chat.
    command = shlex.join([
        "flock", "-n", "-E", "76", "/run/hermes-sudoku.lock",
        "bash", "-c", _SCRIPT, "hermes-sudoku", str(port),
        INSTALLER_URL, INSTALLER_SHA256, KERNEL_VERSION,
    ])
    if username != "root":
        command = "sudo -n " + command
    status, output = run(client, command, timeout=1320)
    if status:
        raise InstallError(_ERRORS.get(status, f"نصب با کد {status} کامل یا تأیید نشد. خروجی خام ممکن است کلید داشته باشد."))
    links = {line.strip() for line in output.splitlines() if _LINK.fullmatch(line.strip())}
    if len(links) != 1:
        raise InstallError("سرویس و پورت فعال‌اند، اما لینک اتصال مطمئن پیدا نشد. از sudoku-dash روی VPS بگیر.")
    return links.pop()
