"""Standalone libtorrent worker. One private directory and one process per job."""
import base64
import json
import os
import re
import signal
import shutil
import sys
import time
import zipfile
from pathlib import Path

MIB = 1024**2
MAX_META = 4*MIB
RESERVE = 512*MIB
MAX_BYTES = 20*1024*MIB
ENGINE = "libtorrent>=2.0.15,<2.1"


class Invalid(Exception):
    pass


def emit(**data):
    print(json.dumps(data, ensure_ascii=True), flush=True)


def network(lt, speed):
    settings = dict(enable_ip_notifier=False, enable_upnp=False, enable_natpmp=False, enable_lsd=False,
                    enable_dht=False, listen_interfaces="0.0.0.0:0", connections_limit=80,
                    ssrf_mitigation=True, apply_ip_filter_to_trackers=True, validate_https_trackers=True,
                    max_metadata_size=MAX_META, max_web_seed_connections=0,
                    download_rate_limit=speed*MIB, upload_rate_limit=128*1024,
                    alert_mask=int(lt.alert.category_t.storage_notification), stop_tracker_timeout=1)
    session = lt.session(settings)
    from ipaddress import ip_network
    rules = lt.ip_filter()
    for subnet in ("0.0.0.0/8","10.0.0.0/8","100.64.0.0/10","127.0.0.0/8",
                   "169.254.0.0/16","168.63.129.16/32","172.16.0.0/12","192.0.0.0/24",
                   "192.0.2.0/24","192.88.99.0/24","192.168.0.0/16","198.18.0.0/15",
                   "198.51.100.0/24","203.0.113.0/24","224.0.0.0/3","::/0"):
        net = ip_network(subnet)
        rules.add_rule(str(net.network_address), str(net.broadcast_address), 1)
    session.set_ip_filter(rules)
    session.apply_settings({"enable_dht": True})
    return session


def manifest(lt, ti, allowed):
    files = ti.files()
    if files.num_files() > 512 or ti.total_size() > MAX_BYTES or ti.piece_length() > 32*MIB:
        raise Invalid("حداکثر ۵۱۲ فایل، ۲۰ گیبی‌بایت و قطعه‌های ۳۲ میبی‌بایتی مجاز است.")
    rows = []
    for i in range(files.num_files()):
        flags = files.file_flags(i)
        if flags & lt.file_storage.flag_symlink:
            raise Invalid("پیوند نمادین مجاز نیست.")
        if flags & lt.file_storage.flag_pad_file or not files.file_size(i):
            continue
        path = Path(files.file_path(i))
        if path.is_absolute() or ".." in path.parts:
            raise Invalid("مسیر نامعتبر در تورنت.")
        ext = path.suffix[1:].lower()
        if ext not in allowed:
            continue
        name = re.sub(r"[^\w -]", "_", path.stem)[:44].strip() or "file"
        rows.append([i, f"{i+1:03}-{name}.{ext}", files.file_size(i)])
    if not rows:
        raise Invalid("هیچ فایل مجازی در این تورنت نیست.")
    return rows


def params(lt, src, directory):
    if src.startswith("magnet:"):
        p = lt.parse_magnet_uri(src)
        # Discard peer hints, web seeds, explicit sources and injected resume state.
        clean = lt.add_torrent_params()
        clean.info_hashes = p.info_hashes
        clean.trackers = list(p.trackers)[:32]
        p = clean
    else:
        raw = base64.b64decode(src, validate=True)
        if len(raw) > MAX_META:
            raise Invalid("فایل تورنت بیش از ۴ میبی‌بایت است.")
        p = lt.add_torrent_params()
        p.ti = lt.torrent_info(raw)
        p.trackers = [t["url"] for t in p.ti.trackers()][:32]
        p.ti.set_web_seeds([])
    p.trackers = [u for u in p.trackers if len(u) <= 1500 and
                  re.fullmatch(r"(?:https?|udp)://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[^\s\\]*)?", u)]
    p.save_path = str(directory.resolve())
    f = lt.torrent_flags
    p.flags |= (f.override_web_seeds | f.override_trackers | f.apply_ip_filter |
                f.default_dont_download | f.upload_mode | f.disable_lsd)
    p.flags &= ~(f.paused | f.auto_managed)
    return p


def check_space(directory, need):
    if shutil.disk_usage(directory).free < need + RESERVE:
        raise Invalid("فضای کافی برای دانلود یا بسته‌بندی وجود ندارد.")


def download(lt, cfg, directory):
    p = params(lt, cfg["source"], directory)
    selected = cfg["selected"]
    if not p.ti:
        meta = network(lt, cfg["speed"])
        handle = meta.add_torrent(p)
        try:
            deadline = time.monotonic()+180
            while not handle.status().has_metadata:
                if time.monotonic() > deadline or handle.status().errc.value():
                    raise Invalid("اطلاعات تورنت دریافت نشد. سیدها یا لینک را بررسی کن.")
                time.sleep(.5)
            p.ti = handle.torrent_file()
            p.ti.set_web_seeds([])
        finally:
            meta.remove_torrent(handle)
            meta.pause()
    ti = p.ti
    rows = manifest(lt, ti, cfg["allowed"])
    if not selected:
        return emit(files=rows)
    wanted = [row for row in rows if row[0] in selected]
    if wanted != cfg["expected"] or not wanted:
        raise Invalid("فهرست فایل‌ها تغییر کرده است.")
    start = time.monotonic()
    session = network(lt, cfg["speed"])
    h = None
    try:
        need = sum(row[2] for row in wanted)
        pack = len(wanted) > 1 or cfg["zip"]
        present = 0
        priorities = [0]*ti.num_files()
        renamed = {}
        for i in range(ti.num_files()):
            # Never write a peer-provided path. Re-check existing pieces on resume.
            if ti.files().file_flags(i) & lt.file_storage.flag_pad_file:
                continue
            renamed[i] = f"piece-{i}"
            if i in selected:
                priorities[i] = 4
                file = directory/f"piece-{i}"
                if file.is_file():
                    present += file.stat().st_blocks*512
        check_space(directory, max(0, need-present) + (need if pack else 0))
        p.renamed_files = renamed
        p.file_priorities = priorities
        p.flags &= ~(lt.torrent_flags.upload_mode | lt.torrent_flags.default_dont_download)
        h = session.add_torrent(p)
        while True:
            if session.is_paused():
                raise Invalid("موتور تورنت به شبکه دسترسی ندارد.")
            status = h.status()
            if status.errc.value():
                raise Invalid("خطای ذخیره یا دریافت قطعات تورنت.")
            if time.monotonic()-start > 43200:
                raise Invalid("مهلت ۱۲ ساعته تمام شد. برای ادامه دوباره تلاش کن.")
            check_space(directory, 0)
            progress = h.file_progress()
            done = sum(progress[i] for i, _, _ in wanted)
            if done == need and status.is_finished and status.total_wanted == need:
                break
            emit(done=done, rate=status.download_payload_rate, up=status.upload_payload_rate,
                 seeds=status.num_seeds, peers=status.num_peers)
            time.sleep(1)
        h.pause()
        h.flush_cache()
        end = time.monotonic()+30
        while not any(isinstance(a, lt.cache_flushed_alert) for a in session.pop_alerts()):
            if time.monotonic() >= end:
                raise Invalid("ثبت نهایی فایل کامل نشد.")
            time.sleep(.1)
    finally:
        if h is not None:
            session.remove_torrent(h)
        session.pause()
    return wanted, pack


def package(directory, wanted, pack, inspect):
    for i, name, length in wanted:
        file = directory/f"piece-{i}"
        if file.is_symlink() or not file.is_file() or file.stat().st_size != length:
            raise Invalid("فایل ناقص یا نامعتبر است.")
        with file.open("rb") as stream:
            ext = name.rsplit(".",1)[1]
            if ext == "iso":
                stream.seek(32769)
                if stream.read(5) != b"CD001":
                    raise Invalid("تصویر ISO معتبر نیست.")
            else:
                inspect(stream.read(8192), "jpg" if ext == "jpeg" else ext)
    output = directory/"output"
    output.unlink(missing_ok=True)
    if pack:
        emit(packing=True)
        check_space(directory, sum(row[2] for row in wanted))
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            for i, name, _ in wanted:
                z.write(directory/f"piece-{i}", name)
        name = "Hermes-torrent.zip"
    else:
        i, name, _ = wanted[0]
        os.link(directory/f"piece-{i}", output)
    for file in directory.glob("piece-*"):
        file.unlink()
    emit(complete=name, size=output.stat().st_size)


class Rejected(Exception):
    pass


def inspect_header(data, ext):
    signatures = {
        "mp4": b"ftyp", "m4v": b"ftyp", "m4a": b"ftyp", "mov": b"ftyp",
        "mkv": b"\x1aE\xdf\xa3", "webm": b"\x1aE\xdf\xa3", "pdf": b"%PDF-",
        "png": b"\x89PNG\r\n\x1a\n", "jpg": b"\xff\xd8\xff", "gif": b"GIF8",
        "flac": b"fLaC", "ogg": b"OggS", "wav": b"WAVE", "avi": b"AVI ", "webp": b"WEBP",
        "mp3": (b"ID3", b"\xff"), "aac": (b"ID3", b"\xff"),
        "zip": b"PK", "gz": b"\x1f\x8b", "7z": b"7z\xbc\xaf", "rar": b"Rar!",
    }
    offset = 4 if ext in ("mp4", "m4v", "m4a", "mov") else 8 if ext in ("wav", "avi", "webp") else 0
    if (not data or data.lstrip().lower().startswith((b"mz", b"\x7felf", b"#!", b"<html", b"<!doctype", b"<script"))
            or b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE" in data
            or (ext in signatures and not data[offset:].startswith(signatures[ext]))
            or (ext not in signatures and b"\0" in data)):
        raise Rejected("محتوای مشکوک یا ناسازگار با نوع فایل رد شد.")


def main():
    import threading
    os.umask(0o077)
    signal.alarm(13*3600)
    cfg = json.loads(sys.stdin.buffer.readline(8*MIB))
    # The controlling process holds stdin open. A dropped SSH session stops P2P.
    def watchdog():
        os.read(0, 1)
        os._exit(1)
    threading.Thread(target=watchdog, daemon=True).start()
    directory = Path.cwd()
    import libtorrent as lt
    result = download(lt, cfg, directory)
    if result:
        package(directory, *result, inspect_header)


if __name__ == "__main__":
    try:
        main()
    except (Invalid, Rejected) as exc:
        emit(error=str(exc))
    except ImportError:
        emit(error="موتور تورنت نصب نشده است. راهنمای نصب را بررسی کن.")
    except Exception:
        emit(error="اطلاعات تورنت یا وضعیت موتور معتبر نیست.")
