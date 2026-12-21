"""Resolve a single public Instagram or YouTube post in an isolated worker."""
import asyncio
import json
import os
import re
import signal
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


def canonical(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".").lower()
    path = parsed.path.rstrip("/")
    if host in ("instagram.com", "www.instagram.com", "m.instagram.com"):
        match = re.fullmatch(r"/(?:[\w.]+/)?(?:p|reels?|tv)/([\w-]{4,28})", path, re.ASCII)
        if match:
            return "https://www.instagram.com/p/" + match[1] + "/"
    elif host in ("youtube.com", "m.youtube.com", "www.youtube.com", "music.youtube.com",
                  "youtu.be", "www.youtu.be", "www.youtube-nocookie.com"):
        if host.endswith("youtu.be"):
            video = path[1:]
        elif path == "/watch":
            video = parse_qs(parsed.query).get("v", [""])[0]
        else:
            match = re.fullmatch(r"/(?:shorts|embed|live)/([\w-]+)", path)
            video = match[1] if match else ""
        if re.fullmatch(r"[a-zA-Z0-9_-]{11}", video):
            return "https://www.youtube.com/watch?v=" + video
    else:
        return None
    raise ValueError("لینک یک ویدیو، ریلز یا پست عمومی را بفرست. صفحهٔ کاربر و فهرست پخش پشتیبانی نمی‌شوند.")


def track(fmt, ext):
    headers = fmt.get("http_headers") or {}
    return {"url": fmt["url"], "ext": ext, "headers": {
        k: v for k, v in headers.items() if k.lower() in ("user-agent", "referer", "origin", "accept-language")
    }}


def video_options(formats):
    # Keep one direct MP4 per actual resolution, never synthesize higher qualities.
    choices = {}
    for fmt in sorted(formats, key=lambda f: (f.get("fps") or 0, f.get("tbr") or 0)):
        height = fmt.get("height")
        if isinstance(height, int) and 0 < height <= 99999:
            choices[str(height)] = track(fmt, "mp4")
    return choices


def select(data, instagram):
    if data.get("is_live") or data.get("live_status") in ("is_live", "is_upcoming"):
        raise ValueError
    entries = list(data.get("entries") or [data]) if instagram else [data]
    if not 1 <= len(entries) <= 20:
        raise ValueError
    items = []
    for entry in entries:
        formats = [f for f in entry.get("formats", []) if f.get("url", "").startswith("https://")
                   and f.get("protocol", "https") == "https" and not f.get("has_drm")
                   and not f.get("fragments")]
        if instagram:
            if not formats:
                raise ValueError
            best = max(formats, key=lambda f: (f.get("width") or 0, f.get("tbr") or 0))
            video = track(best, "jpg" if best.get("photo") else "mp4")
            if not best.get("photo"):
                video["variants"] = video_options([f for f in formats if not f.get("photo")])
            items.append([video])
            continue
        videos = [f for f in formats if f.get("ext") == "mp4" and f.get("vcodec") != "none"]
        audio = [f for f in formats if f.get("ext") in ("m4a", "mp4", "webm")
                 and f.get("vcodec") == "none" and f.get("acodec") != "none"]
        videos = [f for f in videos if audio or f.get("acodec") != "none"]
        if not videos and not audio:
            raise ValueError

        def has_audio(fmt):
            return fmt.get("acodec") not in (None, "", "none", "unknown")

        pair = []
        if videos:
            best = max(videos, key=lambda f: (f.get("height") or 0, f.get("fps") or 0,
                                              has_audio(f), f.get("tbr") or 0))
            pair.append(dict(track(best, "mp4"), variants=video_options(videos)))
        if audio:
            sound = max(audio, key=lambda f: (f.get("language_preference") or 0,
                        f["ext"] != "webm", f.get("abr") or f.get("tbr") or 0))
            pair.append(track(sound, "webm" if sound["ext"] == "webm" else "m4a"))
        items.append(pair)
    return items


def extract(url):
    import nodejs_wheel
    from yt_dlp import YoutubeDL
    from yt_dlp.extractor.instagram import InstagramIE

    class Post(InstagramIE):
        def _extract_product_media(self, product_media):
            result = super()._extract_product_media(product_media)
            if not result["formats"] and result.get("thumbnails") and product_media.get("media_type") != 2:
                result["formats"] = [dict(t, photo=True) for t in result["thumbnails"]]
            return result

    instagram = url.startswith("https://www.instagram.com/")
    node = Path(nodejs_wheel.__file__).parent / "bin/node"
    options = dict(quiet=True, no_warnings=True, cachedir=False, proxy="", noplaylist=True,
                   socket_timeout=15, extractor_retries=1, js_runtimes={"node": {"path": str(node)}})
    with YoutubeDL(options) as ydl:
        # Keep network traffic in Python so the socket audit also covers redirects.
        for key in list(ydl._request_director.handlers):
            if key not in {"Urllib", "Requests"}:
                ydl._request_director.handlers.pop(key)
        if instagram:
            data = Post(ydl).extract(url)
        else:
            data = ydl.extract_info(url, download=False, process=False, ie_key="Youtube")
        return select(data, instagram)


async def child(*args, payload=b"", timeout=100):
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
        env={k: os.environ[k] for k in ("PATH", "LANG", "SSL_CERT_FILE") if k in os.environ})
    try:
        out, _ = await asyncio.wait_for(proc.communicate(payload), timeout)
        if proc.returncode:
            raise ValueError
        return out
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()


async def resolve(url):
    raw = await child(sys.executable, str(Path(__file__).resolve()), payload=url.encode())
    return json.loads(raw)


async def convert_audio(source, container, output, fmt):
    import imageio_ffmpeg
    codec = ("libmp3lame", "mp3") if fmt == "mp3" else ("aac", "ipod")
    demuxer = {"webm": "matroska", "mkv": "matroska", "avi": "avi"}.get(container, "mov")
    await child(imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-v", "error", "-y",
                "-protocol_whitelist", "file", "-f", demuxer,
                "-i", str(source), "-map", "0:a:0", "-vn", "-map_metadata", "-1",
                "-c:a", codec[0], "-b:a", "160k", "-f", codec[1], str(output), timeout=1800)


async def audio_only(video, output):
    import imageio_ffmpeg
    await child(imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-v", "error", "-y",
                "-protocol_whitelist", "file", "-f", "mov", "-i", str(video),
                "-map", "0:a:0", "-c:a", "copy", "-map_metadata", "-1",
                "-f", "ipod", str(output), timeout=600)


async def playable_audio(video):
    """Require decoded samples, even when format metadata claims audio is present."""
    import imageio_ffmpeg
    try:
        pcm = await child(imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-v", "error",
                          "-protocol_whitelist", "file", "-f", "mov", "-i", str(video),
                          "-map", "0:a:0", "-frames:a", "1", "-ac", "1", "-ar", "8000",
                          "-f", "s16le", "pipe:1", timeout=30)
    except ValueError:
        return False
    return bool(pcm)


async def merge(video, audio, output, audio_ext="m4a"):
    import imageio_ffmpeg
    local = ("-protocol_whitelist", "file", "-f")
    container = "matroska" if audio_ext == "webm" else "mov"
    codec = ("-c:a", "aac", "-b:a", "160k") if audio_ext == "webm" else ("-c:a", "copy")
    await child(imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-v", "error", "-y",
                *local, "mov", "-i", str(video), *local, container, "-i", str(audio),
                "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", *codec,
                "-map_metadata", "-1", "-f", "mp4", str(output), timeout=900)


if __name__ == "__main__":
    from hermes_downloader import public_ip

    def audit(event, args):
        if event == "socket.connect":
            address = args[1]
            if not isinstance(address, tuple) or address[1] not in (80, 443):
                raise PermissionError
            public_ip(address[0])

    sys.addaudithook(audit)
    url = sys.stdin.read(8192)
    if canonical(url) != url:
        sys.exit(1)
    print(json.dumps(extract(url)))
