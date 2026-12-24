"""Crewler music worker — دانلود از YouTube Music و ارسال با Bot API.

این اسکریپت را روی Colab (یا هر سرور) اجرا کنید. ورودی آن فایل
``selection.json`` است که از بخش «کشف موسیقی» برنامه ساخته می‌شود.

نمونهٔ اجرا در Colab::

    !pip -q install -U yt-dlp ytmusicapi mutagen pillow requests
    import os
    os.environ["CREWLER_BOT_TOKEN"] = "123456:ABC..."
    !python worker.py --selection selection.json

توکن ربات فقط با Bot API کار می‌کند و به api_id/api_hash یا سشن تلگرام
نیازی ندارد. ربات باید در کانال مقصد ادمین باشد و اجازهٔ ارسال پست داشته باشد.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from difflib import SequenceMatcher
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse

import requests
from PIL import Image

try:  # روی Colab نصب می‌شود؛ برای --dry-run بدون آن هم قابل اجراست.
    import yt_dlp
except ImportError:  # pragma: no cover
    yt_dlp = None

try:
    from ytmusicapi import YTMusic
except ImportError:  # pragma: no cover
    YTMusic = None

try:
    from mutagen.id3 import APIC, ID3, TALB, TDRC, TIT2, TPE1, TXXX
    from mutagen.mp3 import MP3
except ImportError:  # pragma: no cover
    APIC = ID3 = TALB = TDRC = TIT2 = TPE1 = TXXX = MP3 = None

BOT_API = "https://api.telegram.org/bot{token}/{method}"
MAX_UPLOAD = 49 * 1024 * 1024
COVER_HOSTS = (
    "mzstatic.com",
    "scdn.co",
    "spotifycdn.com",
    "ytimg.com",
    "googleusercontent.com",
    "ggpht.com",
)

_YT = None
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "CrewlerMusicWorker/1.0"})


# --------------------------------------------------------------- text utils
_EXTRA = re.compile(r"[\(\[\{].*?[\)\]\}]")


def clean(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def base_title(value: str) -> str:
    text = unicodedata.normalize("NFKC", clean(value)).casefold()
    text = _EXTRA.sub(" ", text)
    text = re.sub(r"\b(feat\.?|ft\.?|featuring)\b.*$", " ", text)
    text = re.sub(r"\b(remaster(ed)?|radio edit|official video|lyrics?|audio)\b", " ", text)
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def norm_text(value: str) -> str:
    text = unicodedata.normalize("NFKC", clean(value)).casefold()
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def split_artists(value: str) -> list[str]:
    text = re.sub(r"\b(feat\.?|ft\.?|featuring)\b", ",", clean(value), flags=re.IGNORECASE)
    return [part for part in re.split(r"[,&/;]+", text) if clean(part)]


def similarity(a: str, b: str) -> float:
    left, right = norm_text(a), norm_text(b)
    if not left or not right:
        return 0.0
    if left in right or right in left:
        return max(0.9, SequenceMatcher(None, left, right).ratio())
    return SequenceMatcher(None, left, right).ratio()


def artist_similarity(target: str, candidate: str) -> float:
    target_parts = split_artists(target)
    candidate_parts = split_artists(candidate)
    if not target_parts or not candidate_parts:
        return 0.0
    return max(similarity(left, right) for left in target_parts for right in candidate_parts)


def parse_duration(value) -> int:
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = clean(value)
    if not text:
        return 0
    parts = text.split(":")
    try:
        total = 0
        for part in parts:
            total = total * 60 + int(float(part))
        return total
    except ValueError:
        return 0


# --------------------------------------------------------------- candidates
def _ytmusic() -> "YTMusic | None":
    global _YT
    if YTMusic is None:
        return None
    if _YT is None:
        try:
            _YT = YTMusic(language="en")
        except Exception:
            _YT = False
    return _YT or None


def _from_ytmusic(row: dict) -> dict | None:
    if not isinstance(row, dict) or not row.get("videoId"):
        return None
    artists = row.get("artists") or []
    if isinstance(artists, list):
        artist = ", ".join(
            clean(item.get("name")) if isinstance(item, dict) else clean(item)
            for item in artists
            if (isinstance(item, dict) and item.get("name")) or isinstance(item, str)
        )
    else:
        artist = clean(artists)
    album = row.get("album") or {}
    if isinstance(album, dict):
        album = clean(album.get("name"))
    thumbnails = row.get("thumbnails") or []
    thumb = ""
    if isinstance(thumbnails, list):
        urls = [clean(item.get("url")) for item in thumbnails if isinstance(item, dict) and item.get("url")]
        thumb = urls[-1] if urls else ""
    return {
        "video_id": row["videoId"],
        "title": clean(row.get("title")),
        "artist": artist,
        "album": clean(album),
        "duration": parse_duration(row.get("duration_seconds") or row.get("duration")),
        "thumbnail": thumb,
        "url": f"https://music.youtube.com/watch?v={row['videoId']}",
        "source": "ytmusic",
    }


def _from_ydl(row: dict) -> dict | None:
    if not isinstance(row, dict) or not row.get("id"):
        return None
    thumb = clean(row.get("thumbnail"))
    if not thumb:
        thumbnails = row.get("thumbnails") or []
        if thumbnails and isinstance(thumbnails[-1], dict):
            thumb = clean(thumbnails[-1].get("url"))
    return {
        "video_id": row["id"],
        "title": clean(row.get("title")),
        "artist": clean(row.get("artist") or row.get("creator") or row.get("uploader") or ""),
        "album": clean(row.get("album") or ""),
        "duration": parse_duration(row.get("duration")),
        "thumbnail": thumb,
        "url": f"https://www.youtube.com/watch?v={row['id']}",
        "source": "youtube",
    }


def score_candidate(item: dict, candidate: dict) -> float:
    title_score = similarity(item.get("title", ""), candidate.get("title", ""))
    artist_score = artist_similarity(item.get("artist", ""), candidate.get("artist", ""))
    target_duration = int(item.get("duration") or 0)
    candidate_duration = int(candidate.get("duration") or 0)
    duration_score = 0.5
    if target_duration and candidate_duration:
        diff = abs(target_duration - candidate_duration)
        if diff <= 4:
            duration_score = 1.0
        elif diff <= 8:
            duration_score = 0.8
        elif diff <= 16:
            duration_score = 0.5
        else:
            duration_score = 0.0
    if split_artists(item.get("artist", "")):
        score = 0.58 * title_score + 0.27 * artist_score + 0.15 * duration_score
    else:
        score = 0.85 * title_score + 0.15 * duration_score
    if target_duration and candidate_duration and abs(target_duration - candidate_duration) > 35:
        score -= 0.12
    if item.get("album") and candidate.get("album"):
        if similarity(item["album"], candidate["album"]) > 0.85:
            score += 0.03
    return round(max(0.0, min(1.0, score)), 4)


def find_candidates(item: dict, limit: int = 8) -> list[dict]:
    query = clean(f"{item.get('artist', '')} {item.get('title', '')}") or clean(item.get("query"))
    candidates: list[dict] = []
    seen: set[str] = set()

    provider = clean(item.get("provider")).lower()
    direct_url = clean(item.get("url"))
    selected_video = clean(item.get("video_id"))
    if provider in ("youtube", "ytmusic") and not selected_video and item.get("id"):
        selected_video = clean(item.get("id"))
    if provider in ("youtube", "ytmusic") and selected_video:
        candidates.append(
            {
                "video_id": selected_video,
                "url": f"https://music.youtube.com/watch?v={selected_video}",
                "title": clean(item.get("title")),
                "artist": clean(item.get("artist")),
                "album": clean(item.get("album")),
                "duration": int(item.get("duration") or 0),
                "thumbnail": clean(item.get("cover")),
                "source": "selected",
            }
        )
        seen.add(selected_video)
    elif provider == "soundcloud" and direct_url:
        # SoundCloud با yt-dlp مستقیم قابل دانلود است؛ اگر نشد، جستجوی یوتیوب جایگزین می‌شود.
        candidates.append(
            {
                "video_id": "",
                "url": direct_url,
                "title": clean(item.get("title")),
                "artist": clean(item.get("artist")),
                "album": clean(item.get("album")),
                "duration": int(item.get("duration") or 0),
                "thumbnail": clean(item.get("cover")),
                "source": "soundcloud",
            }
        )

    yt = _ytmusic()
    if yt is not None:
        queries = []
        if item.get("artist"):
            queries.append(f"{item['artist']} {item.get('title', '')}")
        queries.append(clean(item.get("title") or query))
        if item.get("query"):
            queries.append(clean(item["query"]))
        for text in queries[:2]:
            try:
                rows = yt.search(text, filter="songs", limit=limit)
            except Exception:
                try:
                    rows = yt.search(text, limit=limit)
                except Exception:
                    rows = []
            for row in rows or []:
                candidate = _from_ytmusic(row)
                if candidate and candidate["video_id"] not in seen:
                    seen.add(candidate["video_id"])
                    candidates.append(candidate)
            if candidates:
                break

    if not candidates and yt_dlp is not None:
        try:
            options = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "extract_flat": True,
                "noplaylist": True,
                "socket_timeout": 25,
            }
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
            for row in (info or {}).get("entries") or []:
                candidate = _from_ydl(row)
                if candidate and candidate["video_id"] not in seen:
                    seen.add(candidate["video_id"])
                    candidates.append(candidate)
        except Exception as exc:
            print(f"    [warn] جستجوی yt-dlp ناموفق: {exc}")

    for candidate in candidates:
        candidate["score"] = score_candidate(item, candidate)
    candidates.sort(key=lambda row: row.get("score", 0), reverse=True)
    return candidates


def choose_candidate(item: dict, candidates: list[dict]) -> tuple[str, dict | None, float]:
    if not candidates:
        return "no_match", None, 0.0
    best = candidates[0]
    best_score = float(best.get("score") or 0)
    second = float(candidates[1].get("score") or 0) if len(candidates) > 1 else 0.0
    if best_score < 0.60:
        return "no_match", best, best_score
    if best_score < 0.73 and best_score - second < 0.06:
        return "ambiguous", best, best_score
    return "match", best, best_score


RATE_LIMIT_RE = re.compile(
    r"rate[- ]?limit|too many requests|http error 429|status code 429",
    re.IGNORECASE,
)
BOT_CHECK_RE = re.compile(
    r"not a bot|confirm you.?re not a bot|sign in to confirm",
    re.IGNORECASE,
)


class YtBlockedError(RuntimeError):
    """خطای سراسری یوتیوب (rate-limit یا bot-check) که تلاش بیشتر را بی‌فایده/مضر می‌کند."""

    def __init__(self, kind: str, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.detail = detail


def classify_download_error(text: str) -> str:
    value = str(text or "")
    if RATE_LIMIT_RE.search(value):
        return "rate_limited"
    if BOT_CHECK_RE.search(value):
        return "bot_check"
    return ""


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(os.environ.get(name, "") or default))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(float(os.environ.get(name, "") or default)))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ download
def _js_runtime_options() -> dict:
    """رانتایم JS برای حل چالش‌های یوتیوب (روی سرور Deno نصب است؛ در ویندوز Node)."""
    raw = os.environ.get("CREWLER_YT_JS_RUNTIMES", "").strip()
    names = []
    if raw:
        names = [part.strip().lower() for part in raw.split(",") if part.strip()]
    elif os.name == "nt":
        for name in ("node", "deno", "bun"):
            if shutil.which(name):
                names = [name]
                break
    return {name: {} for name in names if name in ("node", "deno", "bun", "quickjs")}


def _ydl_options(workdir: Path, proxy: str, cookies: str, client: str | None) -> dict:
    options = {
        "format": "bestaudio/best",
        "outtmpl": str(workdir / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": _env_int("CREWLER_YT_RETRIES", 2, 0),
        "fragment_retries": _env_int("CREWLER_YT_FRAGMENT_RETRIES", 2, 0),
        "extractor_retries": _env_int("CREWLER_YT_EXTRACTOR_RETRIES", 1, 0),
        "sleep_interval_requests": _env_float("CREWLER_YT_REQUEST_DELAY", 0.5),
        "socket_timeout": 30,
        "prefer_ffmpeg": True,
    }
    if proxy:
        options["proxy"] = proxy
    if cookies:
        # yt-dlp after each request rewrites/rotates the cookiefile (for example
        # __Secure-1PSIDTS). Never let it touch the shared source file: work on
        # a throwaway copy per workdir so concurrent/next jobs keep the full
        # original login cookie set.
        source = Path(cookies)
        try:
            if source.is_file():
                copy = workdir / f".cookies-{client or 'default'}.txt"
                shutil.copyfile(source, copy)
                cookies = str(copy)
        except OSError:
            pass
        options["cookiefile"] = cookies
    if client:
        options["extractor_args"] = {"youtube": {"player_client": [client]}}
    js_runtimes = _js_runtime_options()
    if js_runtimes:
        options["js_runtimes"] = js_runtimes
    return options


DEFAULT_CLIENTS = (
    "tv_samsung",
    "visionos",
    "web_embedded",
    "mweb",
    "android_vr",
    "android",
    "web_safari",
)


def _client_order() -> list[str | None]:
    """کلاینت‌های yt-dlp که به ترتیب امتحان می‌شوند.

    با متغیر محیطی CREWLER_YT_CLIENTS می‌توان فهرست را بدون تغییر کد عوض کرد
    (مثلاً ``tv_samsung,visionos``). None یعنی تنظیم پیش‌فرض خود yt-dlp.
    """
    raw = os.environ.get("CREWLER_YT_CLIENTS", "").strip()
    if raw:
        clients = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        clients = list(DEFAULT_CLIENTS)
    order: list[str | None] = [None, *clients]
    return list(dict.fromkeys(order))


def _download_pairs(urls: list[str]) -> list[tuple[str | None, str]]:
    """جفت (کلاینت، آدرس) به ترتیب؛ اول همهٔ کلاینت‌ها روی آدرس اصلی."""
    pairs: list[tuple[str | None, str]] = []
    for url in dict.fromkeys(urls):
        for client in _client_order():
            pair = (client if "youtu" in url else None, url)
            if pair not in pairs:
                pairs.append(pair)
    return pairs


def download_audio(candidate: dict, workdir: Path, proxy: str = "", cookies: str = "") -> tuple[Path, dict]:
    if yt_dlp is None:
        raise RuntimeError("yt-dlp نصب نیست؛ ابتدا «pip install -U yt-dlp» را اجرا کنید.")
    video_id = candidate.get("video_id")
    urls = [candidate.get("url") or f"https://music.youtube.com/watch?v={video_id}"]
    if video_id and "music.youtube.com" not in urls[0]:
        urls.insert(0, f"https://music.youtube.com/watch?v={video_id}")
    if video_id:
        urls.append(f"https://www.youtube.com/watch?v={video_id}")

    attempts = _download_pairs(urls)
    max_attempts = _env_int("CREWLER_YT_MAX_ATTEMPTS", 3, 1)
    attempts = attempts[:max_attempts]
    retry_delay = _env_float("CREWLER_YT_RETRY_DELAY", 1.0)
    errors: list[str] = []
    bot_checks = 0
    for index, (client, url) in enumerate(attempts, start=1):
        try:
            with yt_dlp.YoutubeDL(_ydl_options(workdir, proxy, cookies, client)) as ydl:
                info = ydl.extract_info(url, download=True)
            path = Path(ydl.prepare_filename(info))
            if not path.exists():
                matches = list(workdir.glob(f"{info.get('id', video_id)}.*"))
                path = matches[0] if matches else path
            if path.exists():
                return path, info
            errors.append(f"فایل دانلودشده پیدا نشد ({url})")
        except Exception as exc:
            text = str(exc)
            kind = classify_download_error(text)
            errors.append(text[:240])
            if kind == "rate_limited":
                raise YtBlockedError(
                    "rate_limited",
                    "یوتیوب دانلود را موقتاً محدود کرده است (rate-limit)؛ چند دقیقه صبر کنید و دوباره تلاش کنید.",
                    text[:240],
                ) from exc
            if kind == "bot_check":
                # This can be specific to one video/client, not a dead session:
                # try the remaining attempts and let the caller try other
                # candidates before deciding the whole job is blocked.
                bot_checks += 1
        if index < len(attempts) and retry_delay:
            time.sleep(retry_delay)
    if bot_checks:
        raise YtBlockedError(
            "bot_check",
            "یوتیوب این نسخه از آهنگ را بدون نشست ورود نپذیرفت (Sign in to confirm you're not a bot)؛ "
            "کوکی یوتیوب کامل/معتبر نیست یا این نسخه از آهنگ محدود شده است.",
            " | ".join(errors[:2])[:240],
        )
    raise RuntimeError("دانلود ناموفق بود: " + " | ".join(errors[:3]))


def fetch_cover(item: dict, candidate: dict) -> tuple[bytes, bytes] | None:
    urls = [clean(item.get("cover")), clean(candidate.get("thumbnail"))]
    for url in urls:
        if not url:
            continue
        parsed = urlparse(url)
        if parsed.scheme != "https" or not any(host in parsed.netloc for host in COVER_HOSTS):
            continue
        try:
            response = _SESSION.get(url, timeout=25)
            response.raise_for_status()
            if len(response.content) > 8 * 1024 * 1024:
                continue
            image = Image.open(BytesIO(response.content)).convert("RGB")
        except Exception:
            continue
        embed = BytesIO()
        thumb = BytesIO()
        image.save(embed, "JPEG", quality=90)
        small = image.copy()
        small.thumbnail((320, 320), Image.LANCZOS)
        small.save(thumb, "JPEG", quality=84)
        return embed.getvalue(), thumb.getvalue()
    return None


def convert_mp3(source: Path, target: Path, item: dict, cover: bytes | None) -> int:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg پیدا نشد؛ در Colab معمولاً از قبل نصب است.")
    command = [
        ffmpeg, "-y", "-i", str(source), "-vn", "-acodec", "libmp3lame",
        "-b:a", "192k", "-map_metadata", "-1", str(target),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0 or not target.exists():
        raise RuntimeError("تبدیل به MP3 ناموفق بود: " + (result.stderr or "")[-400:])

    duration = 0
    if MP3 is not None:
        try:
            tags = ID3()
            title = clean(item.get("title"))[:250]
            artist = clean(item.get("artist"))[:250]
            album = clean(item.get("album"))[:250]
            tags.add(TIT2(encoding=3, text=title))
            if artist:
                tags.add(TPE1(encoding=3, text=artist))
            if album:
                tags.add(TALB(encoding=3, text=album))
            if item.get("release"):
                tags.add(TDRC(encoding=3, text=clean(item["release"])[:20]))
            marker = f"crewler:{item.get('provider', 'music')}:{item.get('id', '')}"
            tags.add(TXXX(encoding=3, desc="CREWLER", text=marker))
            if cover:
                tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover))
            tags.save(str(target))
            duration = int(round(MP3(str(target)).info.length))
        except Exception as exc:
            print(f"    [warn] نوشتن تگ/کاور ناموفق: {exc}")
    if not duration:
        try:
            audio = MP3(str(target))
            duration = int(round(audio.info.length))
        except Exception:
            duration = int(item.get("duration") or 0)
    return duration


def ensure_upload_size(path: Path) -> None:
    if path.stat().st_size <= MAX_UPLOAD:
        return
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("حجم فایل بیش از ۵۰ مگابایت است و ffmpeg برای فشرده‌سازی نیست.")
    temp = path.with_name(path.stem + "_small.mp3")
    command = [
        ffmpeg, "-y", "-i", str(path), "-vn", "-acodec", "libmp3lame",
        "-b:a", "96k", str(temp),
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0 or not temp.exists():
        raise RuntimeError("فشرده‌سازی فایل برای محدودیت Bot API ناموفق بود.")
    temp.replace(path)


# -------------------------------------------------------------------- upload
def upload_audio(token: str, chat_id: str, path: Path, item: dict, duration: int,
                 thumb: bytes | None) -> dict:
    ensure_upload_size(path)
    caption = clean(f"#crewler {item.get('provider', 'music')}:{item.get('id', '')}\n"
                    f"{item.get('artist', '')} — {item.get('title', '')}")[:1024]
    data = {
        "chat_id": str(chat_id),
        "caption": caption,
        "title": clean(item.get("title"))[:64],
        "performer": clean(item.get("artist"))[:64],
        "duration": str(max(0, int(duration or item.get("duration") or 0))),
    }
    if not data["title"]:
        data.pop("title")
    if not data["performer"]:
        data.pop("performer")

    for attempt in range(3):
        files = {"audio": (path.name, path.open("rb"), "audio/mpeg")}
        if thumb:
            files["thumbnail"] = ("cover.jpg", BytesIO(thumb), "image/jpeg")
        try:
            response = _SESSION.post(
                BOT_API.format(token=token, method="sendAudio"),
                data=data,
                files=files,
                timeout=180,
            )
        finally:
            files["audio"][1].close()
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.status_code == 200 and payload.get("ok"):
            return payload.get("result") or {}
        if response.status_code == 429:
            wait = int((payload.get("parameters") or {}).get("retry_after") or 5)
            print(f"    [warn] محدودیت تلگرام؛ {wait} ثانیه صبر…")
            time.sleep(min(wait, 60))
            continue
        detail = (payload.get("description") if isinstance(payload, dict) else "") or response.text[:200]
        raise RuntimeError(f"ارسال به تلگرام ناموفق بود ({response.status_code}): {detail}")
    raise RuntimeError("ارسال به تلگرام پس از چند تلاش ناموفق بود.")


# ---------------------------------------------------------------- canvas
CANVAS_BAD_WORDS_RE = re.compile(
    r"\b(live|lyrics?|karaoke|instrumental|tutorial|reaction|interview|podcast|"
    r"behind\s+the\s+scenes|making\s+of|slowed|reverb|nightcore|sped\s*up)\b",
    re.IGNORECASE,
)


def _canvas_env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    value = _env_float(name, default, minimum)
    return max(minimum, min(maximum, value))


def _canvas_timestamp(seconds: int) -> str:
    seconds = max(0, int(seconds))
    return "%02d:%02d:%02d" % (seconds // 3600, (seconds % 3600) // 60, seconds % 60)


def _canvas_score_candidate(item: dict, candidate: dict) -> float:
    normalized = dict(item)
    normalized["duration"] = parse_duration(item.get("duration"))
    score = score_candidate(normalized, candidate)
    title_blob = clean(candidate.get("title", ""))
    target_blob = clean(f"{item.get('title', '')} {item.get('artist', '')}")
    if title_blob and CANVAS_BAD_WORDS_RE.search(title_blob) and not CANVAS_BAD_WORDS_RE.search(target_blob):
        score -= 0.08
    if "official" in title_blob.lower() and not CANVAS_BAD_WORDS_RE.search(title_blob):
        score += 0.02
    return round(max(0.0, min(1.0, score)), 4)


def find_canvas_candidates(item: dict, limit: int = 8, proxy: str = "") -> list[dict]:
    """پیدا کردن ویدیوی رسمی/مناسب یوتیوب برای ساخت Canvas یک آهنگ."""
    query = clean(f"{item.get('artist', '')} {item.get('title', '')} official video") or clean(item.get("title"))
    candidates: list[dict] = []
    seen: set[str] = set()

    def add(row: dict, source: str) -> None:
        if not row or not row.get("video_id") or row["video_id"] in seen:
            return
        row = dict(row)
        row["source"] = source
        seen.add(row["video_id"])
        candidates.append(row)

    video_id = clean(item.get("video_id"))
    source_url = clean(item.get("source_url"))
    source_type = clean(item.get("source_type")).lower()
    # اگر خودِ آیتم از یوتیوب آمده، همان ویدیو را هم به‌عنوان یک کاندید بررسی کن.
    if video_id and ("youtube.com" in source_url or "youtu.be" in source_url or source_type in ("youtube", "ytmusic")):
        add({
            "video_id": video_id,
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "title": clean(item.get("title")),
            "artist": clean(item.get("artist")),
            "album": "",
            "duration": parse_duration(item.get("duration")),
            "thumbnail": clean(item.get("thumb", "")),
        }, "source")

    yt = None if clean(proxy) else _ytmusic()
    if yt is not None:
        queries = [f"{item.get('artist', '')} {item.get('title', '')} official video".strip(),
                   f"{item.get('artist', '')} {item.get('title', '')}".strip()]
        for text in [q for q in queries if q][:2]:
            rows = []
            for kwargs in ({"filter": "videos", "limit": limit}, {"limit": limit}):
                try:
                    rows = yt.search(text, **kwargs) or []
                except Exception:
                    rows = []
                if rows:
                    break
            for row in rows:
                candidate = _from_ytmusic(row)
                if candidate:
                    add(candidate, "ytmusic_video")

    if yt_dlp is not None and len(candidates) < limit:
        try:
            options = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "extract_flat": True,
                "noplaylist": True,
                "socket_timeout": 25,
            }
            if clean(proxy):
                options["proxy"] = clean(proxy)
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
            for row in (info or {}).get("entries") or []:
                candidate = _from_ydl(row)
                if candidate:
                    add(candidate, "youtube")
        except Exception as exc:
            print(f"    [warn] جستجوی ویدیوی Canvas ناموفق: {exc}")

    for candidate in candidates:
        candidate["score"] = _canvas_score_candidate(item, candidate)
    candidates.sort(key=lambda row: row.get("score", 0), reverse=True)
    return candidates[:limit]


def choose_canvas_candidate(item: dict, candidates: list[dict]) -> tuple[str, dict | None, float]:
    if not candidates:
        return "no_match", None, 0.0
    best = candidates[0]
    best_score = float(best.get("score") or 0)
    second = float(candidates[1].get("score") or 0) if len(candidates) > 1 else 0.0
    if best_score < 0.66:
        return "no_match", best, best_score
    if best_score < 0.78 and best_score - second < 0.07:
        return "ambiguous", best, best_score
    return "match", best, best_score


def download_canvas_segment(candidate: dict, workdir: Path, proxy: str = "", cookies: str = "",
                            duration: float = 6.0) -> tuple[Path, dict]:
    """دانلود فقط بخش کوتاه کم‌حجم ویدیو برای Canvas (نه کل موزیک‌ویدیو)."""
    if yt_dlp is None:
        raise RuntimeError("yt-dlp نصب نیست؛ ابتدا «pip install -U yt-dlp» را اجرا کنید.")
    video_id = clean(candidate.get("video_id"))
    urls = [candidate.get("url") or f"https://www.youtube.com/watch?v={video_id}"]
    if video_id:
        urls.append(f"https://www.youtube.com/watch?v={video_id}")
    cand_dur = parse_duration(candidate.get("duration"))
    if cand_dur >= 20:
        start = int(max(5, min(60, cand_dur * _canvas_env_float("CREWLER_CANVAS_OFFSET_RATIO", 0.25, 0.0, 0.8))))
    else:
        start = 0
    end = start + int(round(duration)) + 1
    section = f"*{_canvas_timestamp(start)}-{_canvas_timestamp(end)}"

    attempts = _download_pairs(urls)[: _env_int("CREWLER_YT_MAX_ATTEMPTS", 3, 1)]
    retry_delay = _env_float("CREWLER_YT_RETRY_DELAY", 1.0)
    errors: list[str] = []
    bot_checks = 0
    for index, (client, url) in enumerate(attempts, start=1):
        try:
            options = {
                "format": (
                    "bestvideo[height<=480][ext=mp4]/bestvideo[height<=480]/"
                    "best[height<=480][ext=mp4]/best[height<=480]/best"
                ),
                "outtmpl": str(workdir / "%(id)s_canvas.%(ext)s"),
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
                "retries": _env_int("CREWLER_YT_RETRIES", 2, 0),
                "fragment_retries": _env_int("CREWLER_YT_FRAGMENT_RETRIES", 2, 0),
                "extractor_retries": _env_int("CREWLER_YT_EXTRACTOR_RETRIES", 1, 0),
                "sleep_interval_requests": _env_float("CREWLER_YT_REQUEST_DELAY", 0.5),
                "socket_timeout": 30,
                "download_sections": [section],
            }
            if proxy:
                options["proxy"] = proxy
            if cookies:
                # Like _ydl_options: never let yt-dlp rewrite the shared cookie
                # file; work on a throwaway copy per attempt.
                cookies_path = cookies
                source = Path(cookies)
                try:
                    if source.is_file():
                        copy = workdir / f".cookies-canvas-{client or 'default'}.txt"
                        shutil.copyfile(source, copy)
                        cookies_path = str(copy)
                except OSError:
                    pass
                options["cookiefile"] = cookies_path
            if client and "youtu" in url:
                options["extractor_args"] = {"youtube": {"player_client": [client]}}
            js_runtimes = _js_runtime_options()
            if js_runtimes:
                options["js_runtimes"] = js_runtimes
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=True)
            path = Path(ydl.prepare_filename(info))
            if not path.exists():
                matches = [p for p in workdir.glob(f"{info.get('id', video_id)}_canvas.*") if p.is_file()]
                path = matches[0] if matches else path
            if path.exists():
                return path, info
            errors.append(f"فایل Canvas دانلودشده پیدا نشد ({url})")
        except Exception as exc:
            text = str(exc)
            kind = classify_download_error(text)
            errors.append(text[:240])
            if kind == "rate_limited":
                raise YtBlockedError("rate_limited", "یوتیوب دانلود Canvas را موقتاً محدود کرده است (rate-limit).", text[:240]) from exc
            if kind == "bot_check":
                # May be specific to this video/client; try remaining attempts
                # and let the caller try the next candidate.
                bot_checks += 1
        if index < len(attempts) and retry_delay:
            time.sleep(retry_delay)
    if bot_checks:
        raise YtBlockedError(
            "bot_check",
            "یوتیوب این ویدیو را برای Canvas نپذیرفت (Sign in to confirm you're not a bot)؛ "
            "کوکی یوتیوب کامل/معتبر نیست یا این ویدیو محدود شده است.",
            " | ".join(errors[:2])[:240],
        )
    raise RuntimeError("دانلود بخش Canvas ناموفق بود: " + " | ".join(errors[:3]))


def make_canvas_clip(source: Path, target: Path, duration: float = 6.0, size: int = 640) -> int:
    """ساخت کلیپ کوتاه بی‌صدا و بهینه (H.264/MP4 faststart) برای Canvas."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg پیدا نشد؛ برای ساخت Canvas لازم است.")
    duration = _canvas_env_float("CREWLER_CANVAS_SECONDS", duration, 3.0, 15.0)
    size = max(240, min(1080, int(size or 640)))
    if size % 2:
        size += 1
    command = [
        ffmpeg, "-y", "-ss", "0", "-t", f"{duration:.3f}", "-i", str(source),
        "-an", "-vf",
        f"scale={size}:{size}:force_original_aspect_ratio=increase,crop={size}:{size},fps=24,format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
        "-movflags", "+faststart", str(target),
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=180)
    if result.returncode != 0 or not target.exists():
        raise RuntimeError("ساخت کلیپ Canvas ناموفق بود: " + (result.stderr or "")[-400:])
    return target.stat().st_size


def streamflix_canvas_pending(base: str, key: str, limit: int = 20, offset: int = 0,
                              include_failed: bool = False) -> dict:
    base = clean(base).rstrip("/")
    if not base:
        raise RuntimeError("آدرس StreamFlix (STREAMFLIX_BASE_URL) تنظیم نشده است.")
    if not clean(key):
        raise RuntimeError("کلید Canvas (STREAMFLIX_CANVAS_API_KEY) تنظیم نشده است.")
    params = {"limit": max(1, min(100, int(limit or 20))), "offset": max(0, int(offset or 0))}
    if include_failed:
        params["include_failed"] = "1"
    response = _SESSION.get(
        f"{base}/api/admin/canvas/pending",
        params=params,
        headers={"X-API-Key": clean(key)},
        timeout=45,
    )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.status_code != 200 or not payload.get("ok"):
        detail = payload.get("error") if isinstance(payload, dict) else ""
        raise RuntimeError(f"دریافت فهرست Canvas ناموفق بود ({response.status_code}): {detail or response.text[:200]}")
    return payload


def streamflix_canvas_list(base: str, key: str, state: str = "ready", limit: int = 100,
                           offset: int = 0, q: str = "", include_failed: bool = True) -> dict:
    """فهرست آهنگ‌های دارای Canvas آماده یا بدون Canvas از StreamFlix."""
    base = clean(base).rstrip("/")
    if not base:
        raise RuntimeError("آدرس StreamFlix (STREAMFLIX_BASE_URL) تنظیم نشده است.")
    if not clean(key):
        raise RuntimeError("کلید Canvas (STREAMFLIX_CANVAS_API_KEY) تنظیم نشده است.")
    st = "not_ready" if str(state or "").strip().lower() in ("not_ready", "not-ready", "missing", "pending") else "ready"
    params = {
        "state": st,
        "limit": max(1, min(500, int(limit or 100))),
        "offset": max(0, int(offset or 0)),
    }
    query = clean(q)[:80]
    if query:
        params["q"] = query
    if st == "not_ready" and not include_failed:
        params["include_failed"] = "0"
    response = _SESSION.get(
        f"{base}/api/admin/canvas/items",
        params=params,
        headers={"X-API-Key": clean(key)},
        timeout=45,
    )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.status_code != 200 or not payload.get("ok"):
        detail = payload.get("error") if isinstance(payload, dict) else ""
        raise RuntimeError(f"دریافت فهرست آهنگ‌های Canvas ناموفق بود ({response.status_code}): {detail or response.text[:200]}")
    return payload


def streamflix_canvas_stats(base: str, key: str) -> dict:
    """آمار تعداد Canvasها بر اساس وضعیت در StreamFlix."""
    base = clean(base).rstrip("/")
    if not base:
        raise RuntimeError("آدرس StreamFlix (STREAMFLIX_BASE_URL) تنظیم نشده است.")
    if not clean(key):
        raise RuntimeError("کلید Canvas (STREAMFLIX_CANVAS_API_KEY) تنظیم نشده است.")
    response = _SESSION.get(
        f"{base}/api/admin/canvas/stats",
        headers={"X-API-Key": clean(key)},
        timeout=30,
    )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.status_code != 200 or not payload.get("ok"):
        detail = payload.get("error") if isinstance(payload, dict) else ""
        raise RuntimeError(f"دریافت آمار Canvas ناموفق بود ({response.status_code}): {detail or response.text[:200]}")
    return payload


def report_canvas_status(base: str, key: str, item_id, status: str, error: str = "",
                         candidate: dict | None = None, score: float = 0.0) -> dict:
    base = clean(base).rstrip("/")
    if not base or not clean(key) or not item_id:
        return {}
    body = {"status": status, "error": clean(error)[:500], "score": score}
    if isinstance(candidate, dict) and candidate:
        body.update({
            "source_url": clean(candidate.get("url"))[:500],
            "source_video_id": clean(candidate.get("video_id"))[:120],
            "source_title": clean(candidate.get("title"))[:300],
            "source_artist": clean(candidate.get("artist"))[:200],
        })
    try:
        response = _SESSION.post(
            f"{base}/api/admin/canvas/{int(item_id)}/status",
            json=body,
            headers={"X-API-Key": clean(key)},
            timeout=30,
        )
        try:
            return response.json()
        except ValueError:
            return {}
    except Exception:
        return {}


def upload_canvas_file(base: str, key: str, item_id, path: Path, candidate: dict | None,
                       score: float = 0.0, duration: float = 6.0, size: int = 640,
                       status: str = "") -> dict:
    base = clean(base).rstrip("/")
    if not base:
        raise RuntimeError("آدرس StreamFlix (STREAMFLIX_BASE_URL) تنظیم نشده است.")
    if not clean(key):
        raise RuntimeError("کلید Canvas (STREAMFLIX_CANVAS_API_KEY) تنظیم نشده است.")
    candidate = candidate if isinstance(candidate, dict) else {}
    data = {
        "source_url": clean(candidate.get("url"))[:500],
        "source_video_id": clean(candidate.get("video_id"))[:120],
        "source_title": clean(candidate.get("title"))[:300],
        "source_artist": clean(candidate.get("artist"))[:200],
        "score": str(score),
        "duration": f"{duration:.3f}",
        "width": str(size),
        "height": str(size),
    }
    if status:
        data["status"] = status
    with path.open("rb") as fh:
        files = {"file": (path.name, fh, "video/mp4")}
        response = _SESSION.post(
            f"{base}/api/admin/canvas/{int(item_id)}",
            data=data,
            files=files,
            headers={"X-API-Key": clean(key)},
            timeout=180,
        )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.status_code != 200 or not payload.get("ok"):
        detail = payload.get("error") if isinstance(payload, dict) else ""
        raise RuntimeError(f"آپلود Canvas ناموفق بود ({response.status_code}): {detail or response.text[:200]}")
    return payload


def process_canvas_item(item: dict, options) -> dict:
    """پیدا کردن ویدیو، برش Canvas و آپلود مستقیم آن به StreamFlix."""
    item_id = item.get("id")
    result = {
        "key": f"canvas:{item_id}",
        "item_id": item_id,
        "title": clean(item.get("title")),
        "artist": clean(item.get("artist")),
        "status": "skipped",
        "score": 0.0,
        "match": None,
        "candidates": [],
        "error": "",
        "error_kind": "",
        "canvas_url": "",
        "size_bytes": 0,
    }
    if not item_id or not clean(item.get("title")):
        result["error"] = "شناسه یا عنوان آهنگ خالی است."
        return result
    workdir = Path(tempfile.mkdtemp(prefix="crewler_canvas_"))
    base = clean(getattr(options, "streamflix_base", ""))
    key = clean(getattr(options, "streamflix_key", ""))
    dry_run = bool(getattr(options, "dry_run", False))
    try:
        candidates = find_canvas_candidates(item, proxy=getattr(options, "proxy", ""))
        status, best, score = choose_canvas_candidate(item, candidates)
        result["score"] = score
        result["candidates"] = [
            {
                "video_id": row.get("video_id"),
                "title": row.get("title"),
                "artist": row.get("artist"),
                "duration": row.get("duration"),
                "score": row.get("score"),
                "url": row.get("url"),
            }
            for row in candidates[:3]
        ]
        if status != "match" or not best:
            result["status"] = "no_match" if status == "no_match" else "ambiguous"
            result["error"] = (
                "نسخهٔ مطمئنی برای Canvas پیدا نشد."
                if status == "no_match"
                else "چند ویدیوی نزدیک پیدا شد؛ برای جلوگیری از Canvas اشتباه رد شد."
            )
            if not dry_run:
                report_canvas_status(base, key, item_id, "rejected", result["error"], best, score)
            return result

        downloaded = None
        download_errors: list[str] = []
        blocked: YtBlockedError | None = None
        for attempt in [row for row in candidates if float(row.get("score") or 0) >= 0.6][:3]:
            try:
                downloaded = download_canvas_segment(
                    attempt,
                    workdir,
                    getattr(options, "proxy", ""),
                    getattr(options, "cookies", ""),
                    getattr(options, "canvas_duration", 6.0),
                )
                best = attempt
                break
            except YtBlockedError as exc:
                blocked = exc
                download_errors.append(clean(str(exc))[:200])
                # rate-limit is global; bot-check may be specific to this video,
                # so try the next candidate.
                if exc.kind == "rate_limited":
                    break
            except Exception as exc:
                download_errors.append(clean(str(exc))[:200])
        if not downloaded:
            if blocked is not None:
                result["status"] = "error"
                result["error_kind"] = blocked.kind
                result["error"] = clean(str(blocked))[:800]
                return result
            raise RuntimeError("دانلود Canvas ناموفق بود: " + " | ".join(download_errors[:2]))
        source, info = downloaded
        target = workdir / f"canvas_{int(item_id)}.mp4"
        size_bytes = make_canvas_clip(
            source, target,
            getattr(options, "canvas_duration", 6.0),
            getattr(options, "canvas_size", 640),
        )
        result["match"] = {
            "video_id": best.get("video_id"),
            "title": best.get("title"),
            "artist": best.get("artist"),
            "duration": best.get("duration"),
            "score": best.get("score"),
            "url": best.get("url"),
        }
        result["size_bytes"] = size_bytes
        if dry_run:
            result["status"] = "dry_run"
            result["error"] = "برش Canvas انجام شد؛ آپلود به StreamFlix انجام نشد."
            return result
        payload = upload_canvas_file(
            base, key, item_id, target, best, score,
            getattr(options, "canvas_duration", 6.0),
            getattr(options, "canvas_size", 640),
            getattr(options, "canvas_status", ""),
        )
        result["status"] = "uploaded"
        result["canvas_url"] = str(payload.get("url") or "")
        return result
    except YtBlockedError as exc:
        result["status"] = "error"
        result["error_kind"] = exc.kind
        result["error"] = clean(str(exc))[:800]
        return result
    except Exception as exc:
        result["status"] = "error"
        result["error"] = clean(str(exc))[:800]
        if not dry_run:
            try:
                report_canvas_status(base, key, item_id, "failed", result["error"], best if "best" in locals() else None,
                                     result.get("score", 0.0))
            except Exception:
                pass
        return result
    finally:
        keep = getattr(options, "keep_files", "")
        if keep:
            try:
                dest = Path(keep)
                dest.mkdir(parents=True, exist_ok=True)
                for path in workdir.iterdir():
                    try:
                        shutil.copy2(path, dest / path.name)
                    except OSError:
                        pass
            except Exception:
                pass
        shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------- processing
def process_item(item: dict, token: str, chat_id: str, options) -> dict:
    result = {
        "key": item.get("key"),
        "title": item.get("title"),
        "artist": item.get("artist"),
        "provider": item.get("provider"),
        "status": "skipped",
        "score": 0.0,
        "match": None,
        "candidates": [],
        "error": "",
        "error_kind": "",
    }
    if (item.get("kind") or "track") != "track":
        result["error"] = "فقط آهنگ قابل پردازش است."
        return result
    if not clean(item.get("title")):
        result["error"] = "نام آهنگ خالی است."
        return result

    workdir = Path(tempfile.mkdtemp(prefix="crewler_"))
    try:
        print(f"  جستجو: {item.get('artist', '')} — {item.get('title', '')}")
        candidates = find_candidates(item)
        status, best, score = choose_candidate(item, candidates)
        result["score"] = score
        result["candidates"] = [
            {
                "video_id": row.get("video_id"),
                "title": row.get("title"),
                "artist": row.get("artist"),
                "duration": row.get("duration"),
                "score": row.get("score"),
                "url": row.get("url"),
            }
            for row in candidates[:3]
        ]
        if status == "no_match" or not best:
            result["status"] = "no_match"
            result["error"] = "نسخهٔ مطمئنی در YouTube Music پیدا نشد."
            return result
        if status == "ambiguous":
            result["match"] = result["candidates"][0] if result["candidates"] else None
            result["status"] = "ambiguous"
            result["error"] = "چند نسخهٔ نزدیک پیدا شد؛ برای جلوگیری از ارسال نسخهٔ اشتباه رد شد."
            return result

        # اگر بهترین منبع (مثلاً SoundCloud) دانلود نشد، گزینه‌های بعدی امتحان می‌شوند.
        # rate-limit سراسری است و تلاش را متوقف می‌کند؛ bot-check ممکن است
        # مخصوص همین ویدیو باشد، پس کاندید بعدی امتحان می‌شود.
        downloaded = None
        download_errors: list[str] = []
        blocked: YtBlockedError | None = None
        for attempt in [row for row in candidates if float(row.get("score") or 0) >= 0.6][:3]:
            try:
                downloaded = download_audio(attempt, workdir, options.proxy, options.cookies)
                best = attempt
                break
            except YtBlockedError as exc:
                blocked = exc
                download_errors.append(clean(str(exc))[:200])
                if exc.kind == "rate_limited":
                    break
            except Exception as exc:
                download_errors.append(clean(str(exc))[:200])
        if not downloaded:
            if blocked is not None:
                result["status"] = "error"
                result["error_kind"] = blocked.kind
                result["error"] = clean(str(blocked))[:800]
                return result
            raise RuntimeError("دانلود ناموفق بود: " + " | ".join(download_errors[:2]))
        source, info = downloaded
        result["match"] = {
            "video_id": best.get("video_id"),
            "title": best.get("title"),
            "artist": best.get("artist"),
            "duration": best.get("duration"),
            "score": best.get("score"),
            "url": best.get("url"),
        }
        cover = fetch_cover(item, best)
        cover_bytes = cover[0] if cover else None
        thumb_bytes = cover[1] if cover else None
        target = workdir / f"{best.get('video_id') or 'track'}.mp3"
        duration = convert_mp3(source, target, item, cover_bytes)
        result["duration"] = duration
        result["size_mb"] = round(target.stat().st_size / (1024 * 1024), 2)
        if options.dry_run:
            result["status"] = "dry_run"
            result["error"] = "دانلود و تبدیل انجام شد؛ ارسال به تلگرام انجام نشد."
            return result
        print(f"  ارسال: {item.get('artist', '')} — {item.get('title', '')}")
        message = upload_audio(token, chat_id, target, item, duration, thumb_bytes)
        if isinstance(message, dict) and message.get("message_id"):
            result["message_id"] = message["message_id"]
        result["status"] = "uploaded"
        return result
    except Exception as exc:
        result["status"] = "error"
        result["error"] = clean(str(exc))[:800]
        return result
    finally:
        if options.keep_files:
            keep = Path(options.keep_files)
            keep.mkdir(parents=True, exist_ok=True)
            for path in workdir.iterdir():
                try:
                    shutil.copy2(path, keep / path.name)
                except OSError:
                    pass
        shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------------- main
def _load_token(arg_value: str) -> str:
    token = clean(arg_value or os.environ.get("CREWLER_BOT_TOKEN") or os.environ.get("BOT_TOKEN"))
    if token:
        return token
    for name in ("worker_bot_token.txt", "bot_token.txt"):
        for folder in (Path.cwd(), Path(__file__).resolve().parent):
            path = folder / name
            if path.exists():
                value = clean(path.read_text(encoding="utf-8"))
                if value:
                    return value
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Crewler music worker (YouTube Music + Bot API)")
    parser.add_argument("--selection", default="selection.json", help="مسیر فایل selection.json")
    parser.add_argument("--token", default="", help="توکن ربات (یا متغیر محیطی CREWLER_BOT_TOKEN)")
    parser.add_argument("--chat", default="", help="شناسهٔ کانال مقصد؛ پیش‌فرض از selection.json")
    parser.add_argument("--out", default="worker_report.json", help="مسیر گزارش خروجی")
    parser.add_argument("--limit", type=int, default=0, help="حداکثر تعداد آهنگ (۰ = همه)")
    parser.add_argument("--dry-run", action="store_true", help="دانلود و تبدیل بدون ارسال")
    parser.add_argument("--proxy", default="", help="پروکسی yt-dlp مثلاً http://127.0.0.1:8080")
    parser.add_argument("--cookies", default="", help="فایل cookies.txt برای یوتیوب (در صورت بلاک شدن)")
    parser.add_argument("--keep-files", default="", help="پوشهٔ نگه‌داشتن MP3های ساخته‌شده")
    args = parser.parse_args(argv)

    selection_path = Path(args.selection)
    if not selection_path.exists():
        print(f"فایل ورودی پیدا نشد: {selection_path}", file=sys.stderr)
        return 2
    try:
        payload = json.loads(selection_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"خواندن selection.json ناموفق بود: {exc}", file=sys.stderr)
        return 2

    items = [item for item in (payload.get("items") or []) if isinstance(item, dict)]
    if args.limit and args.limit > 0:
        items = items[: args.limit]
    if not items:
        print("هیچ آهنگی در selection.json نیست.", file=sys.stderr)
        return 2

    destination = payload.get("destination") or {}
    chat_id = clean(args.chat or destination.get("chat"))
    token = _load_token(args.token)
    if not args.dry_run and not token:
        print(
            "توکن ربات پیدا نشد. آن را با --token بدهید یا در متغیر محیطی "
            "CREWLER_BOT_TOKEN قرار دهید.",
            file=sys.stderr,
        )
        return 2
    if not args.dry_run and not chat_id:
        print("شناسهٔ کانال مقصد در selection.json نیست؛ با --chat بدهید.", file=sys.stderr)
        return 2

    print("Crewler music worker")
    print(f"  ورودی: {selection_path} ({len(items)} آهنگ)")
    print(f"  مقصد: {chat_id or '—'} ({destination.get('title') or 'بدون نام'})")
    print(f"  حالت: {'آزمایشی بدون ارسال' if args.dry_run else 'دانلود و ارسال واقعی'}")
    print("")

    started = time.time()
    results = []
    stopped_by = ""
    block_streak = 0
    block_limit = _env_int("CREWLER_YT_BLOCK_LIMIT", 3, 1)
    for index, item in enumerate(items, start=1):
        print(f"[{index}/{len(items)}] {item.get('artist', '')} — {item.get('title', '')}")
        result = process_item(item, token, chat_id, args)
        results.append(result)
        print(f"  نتیجه: {result['status']}  score={result.get('score', 0)}"
              f"{'  ' + result['error'] if result.get('error') else ''}")
        kind = str(result.get("error_kind") or "")
        if kind == "rate_limited":
            stopped_by = kind
            print(f"  توقف کار به‌دلیل محدودیت یوتیوب ({kind})؛ بقیهٔ آهنگ‌ها در این اجرا پردازش نشدند.")
            print("")
            break
        if kind == "bot_check":
            block_streak += 1
            if block_streak >= block_limit:
                stopped_by = kind
                print(f"  توقف کار: {block_streak} آهنگ پشت‌سرهم توسط یوتیوب رد شدند ({kind})؛ کوکی یوتیوب معتبر/کامل نیست.")
                print("")
                break
            print(f"  این آهنگ رد شد و رد می‌شود؛ آهنگ بعدی امتحان می‌شود ({block_streak}/{block_limit}).")
        else:
            block_streak = 0
        if result["status"] == "uploaded":
            time.sleep(1.2)
        item_delay = _env_float("CREWLER_ITEM_DELAY", 2.0)
        if index < len(items) and item_delay:
            time.sleep(item_delay)
        print("")

    summary = {}
    for result in results:
        summary[result["status"]] = summary.get(result["status"], 0) + 1
    elapsed = int(time.time() - started)
    report = {
        "version": 1,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "selection": str(selection_path),
        "destination": {"chat": chat_id, "title": destination.get("title", "")},
        "elapsed_seconds": elapsed,
        "summary": summary,
        "stopped_by": stopped_by,
        "results": results,
    }
    out_path = Path(args.out)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("خلاصه:")
    for status, count in sorted(summary.items()):
        print(f"  {status}: {count}")
    print(f"گزارش: {out_path.resolve()}")
    if summary.get("ambiguous") or summary.get("no_match"):
        print("موارد نامطمئن ارسال نشدند؛ فهرست کاندیدها در گزارش آمده است.")
    if summary.get("uploaded"):
        print("ارسال‌شده‌ها با نشان #crewler در کانال قابل جستجو هستند.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
