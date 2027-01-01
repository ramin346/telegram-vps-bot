"""Owner-only BackPack wizard. No SSH credentials or setup links in callback data."""

import asyncio
import hashlib
import json
import secrets
import time
from contextlib import ExitStack
from ipaddress import ip_address
from pathlib import Path

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K
from telegram.error import TelegramError

REV = "01256adbb7d218b1de40f5e3cca0905a45aaeacb"
BIN = "/usr/local/bin/backpack"
PORTS = "15621,29985,27036"
BUSY = set()
JOBS = set()


class Failed(Exception):
    pass


def select(ids, mode, manual=()):
    if mode not in ("reverse", "direct", "both", "manual"):
        raise Failed("انتخاب نامعتبر")
    result = [
        i
        for i in ids
        if i.partition("/")[0] in ("reverse", "direct")
        and (
            mode == "both"
            or (mode == "manual" and i in manual)
            or i.startswith(mode + "/")
        )
    ]
    if not result:
        raise Failed("حداقل یک مدل انتخاب کن.")
    return result


def addresses(interfaces, peer):
    result = {}
    for item in interfaces:
        for addr in item.get("addr_info", []):
            ip = ip_address(addr["local"])
            if ip.is_global and not ip.is_multicast and addr["scope"] == "global":
                result.setdefault(str(ip.version), str(ip))
    ip = ip_address(peer)
    if ip.is_global:
        result[str(ip.version)] = str(ip)
    return result


def check(client, run, iran):
    command = 'test "$(id -u)" = 0 && test -d /run/systemd/system && command -v timeout >/dev/null && ip -j addr'
    code, out = run(client, command)
    if code:
        raise Failed("هر دو سرور به root، systemd، timeout و iproute2 نیاز دارند.")
    if iran:
        status, listeners = run(
            client, "ss -H -lntu 'sport = :15621 or sport = :29985 or sport = :27036'"
        )
        if status or listeners.strip():
            raise Failed("پورت‌های ایران آزاد نیستند یا ss در دسترس نیست.")
    return addresses(json.loads(out), client.get_transport().getpeername()[0])


def prepare(client, run):
    source = (
        Path(__file__)
        .with_name("backpack_bridge.go")
        .read_bytes()
        .replace(b"\r\n", b"\n")
    )
    key = hashlib.sha256(REV.encode() + source).hexdigest()
    script = f"""
set -eu
umask 077
exec 9>/run/hermes-backpack-build.lock
flock -n 9
if test -e {BIN}; then
    test -f /root/.hermes-bp-{key} && sha256sum -c /root/.hermes-bp-{key} >/dev/null || exit 42
    exit 0
fi
command -v git >/dev/null
command -v curl >/dev/null
tmp=$(mktemp -d /root/hermes-bp.XXXXXXXX)
trap 'rm -rf -- "$tmp"' EXIT
cd "$tmp"
git init -q
git fetch -q --depth=1 https://github.com/AminMGMT/BackPack.git {REV}
git checkout -q --detach FETCH_HEAD
test "$(git rev-parse HEAD)" = {REV}
cat >backpack_bridge.go <<'END_GO'
{source.decode()}
END_GO
# Keep the installer's Go toolchain and build output inside our staging area.
sed -i "s|/tmp/go-bp.tgz|$tmp/go-bp.tgz|g; s|/usr/local/go|$tmp/go|g; s|tar -C /usr/local |tar -C $tmp |g; s|^BIN_PATH=.*|BIN_PATH=$tmp/hermes-bin|" install.sh
BP_BUILD_FROM_SOURCE=1 bash install.sh </dev/null
"$tmp/hermes-bin" hermes-json <<<'{{"Op":"list"}}' >/dev/null
test ! -e {BIN}
install -m 755 "$tmp/hermes-bin" {BIN}
sha256sum {BIN} > /root/.hermes-bp-{key}
"""
    code, _ = run(
        client, "timeout 1800 bash -s", timeout=1810, input_data=script.encode()
    )
    if code == 42:
        raise Failed(
            "نسخهٔ دیگری از BackPack نصب است. برای حفظ تانل‌های قبلی، جایگزین نشد."
        )
    if code:
        raise Failed(
            "نصب BackPack ناموفق بود. دسترسی GitHub، Go، git، curl و فضای دیسک را بررسی کن."
        )
    return call(client, run, "list")


def request(op, **data):
    return json.dumps(dict(Op=op, **data)).encode() + b"\n"


def call(client, run, op, **data):
    limit = 10800 if op == "join" else 240
    code, out = run(
        client,
        f"timeout -k 30 {limit} {BIN} hermes-json",
        timeout=limit + 45,
        input_data=request(op, **data),
    )
    if not code:
        for line in reversed(out.splitlines()):
            if line.startswith("HERMES: "):
                return json.loads(line[8:])
    raise Failed("مرحلهٔ " + op + " در BackPack کامل نشد.")


def read_event(stream):
    for line in stream:
        if line.startswith("HERMES: "):
            return json.loads(line[8:])
    raise Failed("نتیجهٔ تست ایران دریافت نشد.")


def measure(iran, abroad, run, hosts, only, report):
    with iran.get_transport().open_session(timeout=20) as channel:
        channel.settimeout(10900)
        channel.set_combine_stderr(True)
        channel.exec_command(f"timeout -k 30 10800 {BIN} hermes-json")
        channel.sendall(request("test", Hosts=hosts, Only=only))
        channel.shutdown_write()
        with channel.makefile("r") as stream:
            link = read_event(stream)
            report("⏳ تست سرعت و پایداری بین دو سرور در حال اجراست…")
            call(abroad, run, "join", Link=link)
            result = read_event(stream)
            if channel.recv_exit_status():
                raise Failed("تست کامل نشد.")
            return result


def deploy(pair, run, state, report):
    iran, abroad = pair
    ips, peers = [check(c, run, i == 0) for i, c in enumerate(pair)]
    families = state["ip"]
    if any(v not in ips or v not in peers for v in families):
        raise Failed("آدرس عمومی برای مسیر انتخابی روی هر دو سرور پیدا نشد.")
    hosts = [ips[v] for v in families]
    ids = state["only"]
    for c in pair:
        if not set(ids).issubset(call(c, run, "list")):
            raise Failed("فهرست مدل‌ها تغییر کرده. دوباره شروع کن.")
    winner, host, mbps, rtt = measure(iran, abroad, run, hosts, ids, report)
    model = winner.replace(" ", "/")
    if (
        model not in ids
        or host not in hosts
        or model.startswith(("direct/awg", "direct/kernel-"))
    ):
        raise Failed("مدل موفق و قابل ساخت پیدا نشد. تانلی ساخته نشد.")
    name = "hermes-" + secrets.token_hex(5)
    report(f"🏆 {model} · {host}\nدر حال ساخت {name}")
    try:
        link = call(
            iran,
            run,
            "create",
            Model=model,
            Host=host,
            Name=name,
            Peer=peers[str(ip_address(host).version)],
        )
        call(abroad, run, "apply", Name=name, Link=link)
        for client in pair:
            if call(client, run, "health", Name=name) is not True:
                raise Failed()
        code, _ = run(
            iran,
            "for p in 15621 29985 27036; do ss -Hlnt sport = :$p | grep -q . || exit 1; done",
        )
        if code:
            raise Failed()
    except Exception:
        raise Failed(
            f"ساخت یا سلامت تأیید نشد. پیش از تلاش مجدد {name} را در Manage هر دو سرور بررسی کن."
        ) from None
    return (
        f"✅ اتصال دو سمت تأیید شد\n{name} · {model}\n{host}\n"
        f"{mbps:.1f} Mbps · {rtt} ms\nTCP: {PORTS}"
    )


async def wizard(update, context, owner, servers, login, run, *, added=None):
    q = update.callback_query if added is None else None
    if update.effective_user.id != owner or update.effective_chat.type != "private":
        if q:
            await q.answer("فقط مالک اصلی")
        return
    msg = update.effective_message
    action = q.data[3:] if q else "new"
    s = context.user_data.get("backpack")
    if q:
        await q.answer()
    if added is not None:
        role, sid = added
        if not s or role not in ("iran", "out"):
            return
        action = f"pick{role}-{sid}" if sid != s.get("iran") else "out0"
    elif action == "new":
        s = context.user_data["backpack"] = {
            "key": secrets.token_hex(4),
            "manual": set(),
        }
        action = "iran0"
    elif (
        not s
        or not action.startswith(s["key"] + ":")
        or action.split(":", 1)[1] not in s["options"]
    ):
        return
    else:
        action = action.split(":", 1)[1]
    s["options"] = set()
    s["key"] = secrets.token_hex(4)

    def button(title, value):
        s["options"].add(value)
        return B(title, callback_data=f"bp:{s['key']}:{value}")

    async def show(title, rows, fresh=False):
        rows.append([button("انصراف", "cancel")])
        send = msg.reply_text if fresh or not q else msg.edit_text
        await send(title, reply_markup=K(rows))

    if action == "cancel":
        context.user_data.pop("backpack", None)
        return await msg.edit_text("لغو شد.")
    if action in ("addiran", "addout"):
        return action[3:]
    saved = dict(servers())
    if action.startswith("pick"):
        role, sid = action[4:].split("-")
        s[role] = int(sid)
        s[role + "_label"] = saved.get(int(sid))
        action = "out0" if role == "iran" else "path"
    if action.startswith(("iran", "out")):
        role = "iran" if action.startswith("iran") else "out"
        start = int(action[len(role) :])
        items = [(i, label) for i, label in saved.items() if i != s.get("iran")]
        rows = [
            [button(label, f"pick{role}-{i}")] for i, label in items[start : start + 8]
        ]
        nav = []
        if start:
            nav.append(button("قبلی", role + str(start - 8)))
        if start + 8 < len(items):
            nav.append(button("بعدی", role + str(start + 8)))
        if nav:
            rows.append(nav)
        title = "🇮🇷 سرور ایران" if role == "iran" else "🌍 سرور خارج"
        rows.insert(0, [button("➕ افزودن سرور جدید", "add" + role)])
        return await show(title + " را انتخاب کن یا با دسترسی root اضافه کن.", rows)
    if action == "path":
        return await show(
            "مسیر تست",
            [[button("IPv4", "ip4"), button("IPv6", "ip6"), button("هردو", "ip46")]],
        )
    if action.startswith("ip"):
        s["ip"] = action[2:]
        return await show(
            "نوع اتصال · Full Test / Turbo",
            [
                [button("Reverse", "reverse"), button("Direct", "direct")],
                [button("هردو", "both"), button("انتخاب دستی", "manual")],
            ],
        )
    if action in ("both", "reverse", "direct", "manual"):
        s["mode"] = action
        s["summary"] = (
            f"🇮🇷 {s['iran_label']}\n🌍 {s['out_label']}\n"
            f"IPv{' + IPv'.join(s['ip'])} · {action}\nFull Test · Turbo · TCP\n{PORTS}"
        )
        return await show(
            s["summary"]
            + "\nنصب از سورس روی دو سرور با root؛ نیازمند git، curl و دسترسی GitHub. نسخهٔ قبلی جایگزین نمی‌شود.",
            [[button("نصب و دریافت مدل‌ها", "prepare")]],
        )
    if action.startswith("toggle"):
        s["manual"].symmetric_difference_update([s["ids"][int(action[6:])]])
        action = "choices"
    if action == "choices":
        rows = [
            [button(("✅ " if i in s["manual"] else "") + i, "toggle" + str(n))]
            for n, i in enumerate(s["ids"])
        ]
        if s["manual"]:
            rows.insert(0, [button("ادامه", "review")])
        return await show("مدل‌ها را انتخاب کن. awg و kernel فقط تست می‌شوند.", rows)
    if action == "review":
        s["only"] = select(s["ids"], s["mode"], s["manual"])
        return await show(
            s["summary"] + "\n" + ", ".join(s["only"]),
            [[button("تست و ساخت خودکار", "start")]],
        )

    pair = (s["iran"], s["out"])
    if pair[0] == pair[1] or any(
        saved.get(s[r]) != s[r + "_label"] or not saved.get(s[r])
        for r in ("iran", "out")
    ):
        return await msg.edit_text("مشخصات سرور تغییر کرده. دوباره شروع کن.")
    if BUSY.intersection(pair):
        return await msg.edit_text("عملیات دیگری روی این سرورها در جریان است.")
    try:
        logins = [login(i) for i in pair]
    except Exception:
        return await msg.edit_text("اطلاعات SSH در دسترس نیست.")
    BUSY.update(pair)
    loop = asyncio.get_running_loop()
    status = ["بررسی SSH و آدرس‌ها"]

    def worker():
        with ExitStack() as stack:
            clients = [stack.enter_context(fn()) for fn in logins]
            for c in clients:
                c.get_transport().set_keepalive(25)
            if (
                clients[0].get_transport().get_remote_server_key()
                == clients[1].get_transport().get_remote_server_key()
            ):
                raise Failed("کلید میزبان دو سرور یکسان است.")
            if action == "prepare":
                for i, c in enumerate(clients):
                    ips = check(c, run, i == 0)
                    if not all(v in ips for v in s["ip"]):
                        raise Failed("مسیر IP انتخاب‌شده روی هر دو سرور موجود نیست.")
                ids = []
                for i, c in enumerate(clients):
                    status[0] = "آماده‌سازی " + ("ایران" if not i else "خارج")
                    ids.append(prepare(c, run))
                if ids[0] != ids[1]:
                    raise Failed("مدل‌های دو سرور یکسان نیستند.")
                return ids[0]
            return deploy(clients, run, s, status.append)

    async def job():
        started = time.monotonic()
        try:
            task = loop.run_in_executor(None, worker)
            while not task.done():
                try:
                    await msg.edit_text(
                        f"⏳ {status[-1]}\n{int(time.monotonic()-started)} ثانیه"
                    )
                except TelegramError:
                    pass
                await asyncio.wait([task], timeout=45)
            result = task.result()
            if action == "prepare":
                if context.user_data.get("backpack") is not s:
                    return await msg.reply_text(
                        "آماده‌سازی تمام شد. برای شروع دوباره /backpack را بزن."
                    )
                s["ids"] = result
                if s["mode"] == "manual":
                    return await show(
                        "آماده‌سازی کامل شد.",
                        [[button("انتخاب مدل‌ها", "choices")]],
                        True,
                    )
                s["only"] = select(result, s["mode"])
                return await show(
                    s["summary"]
                    + f"\n{len(s['only'])} مدل · ممکن است بیش از یک ساعت طول بکشد.",
                    [[button("تست و ساخت خودکار", "start")]],
                    True,
                )
            text = result
        except Failed as exc:
            text = "❌ " + str(exc)
        except Exception:
            text = "❌ عملیات کامل نشد. اتصال SSH، کلید میزبان و وضعیت BackPack را بررسی کن."
        finally:
            BUSY.difference_update(pair)
        await msg.reply_text(text)

    task = asyncio.create_task(job())
    JOBS.add(task)
    task.add_done_callback(JOBS.discard)
