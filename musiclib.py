"""کشف موسیقی (نسخهٔ سرور) — Apple/iTunes، Spotify، Deezer، SoundCloud و YouTube Music.

این ماژول همان منطق برنامهٔ ویندوز است و فقط برای پروکسی متادیتا روی سرور
اجرا می‌شود؛ دانلود و آپلود همچنان در worker انجام می‌شود. مسیرهای state
فقط برای سازگاری import لازم‌اند و در سرور استفاده نمی‌شوند.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse

import requests
from PIL import Image



def data_dir() -> Path:
    path = Path(os.environ.get("CREWLER_DATA_DIR") or os.path.join(tempfile.gettempdir(), "crewler"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def states_dir() -> Path:
    path = data_dir() / "states"
    path.mkdir(parents=True, exist_ok=True)
    return path


APPLE_RSS = "https://rss.applemarketingtools.com/api/v2/{country}/music/{feed}/{limit}/{kind}.json"
APPLE_WEB_SEARCH = "https://music.apple.com/{country}/search"
ITUNES_SEARCH = "https://itunes.apple.com/search"
ITUNES_LOOKUP = "https://itunes.apple.com/lookup"
SPOTIFY_API = "https://api.spotify.com/v1"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
DEEZER_API = "https://api.deezer.com"
SOUNDCLOUD_WEB = "https://soundcloud.com"
SOUNDCLOUD_API = "https://api-v2.soundcloud.com"
YTMUSIC_API = "https://music.youtube.com/youtubei/v1/search"
YTMUSIC_BROWSE = "https://music.youtube.com/youtubei/v1/browse"
YTMUSIC_KEY = "AIzaSyC9XL3ZjWddXya6X74dJoCTLtOdUxauQ"
YTMUSIC_CLIENT_VERSION = "1.20241104.01.00"
YTMUSIC_SONGS_PARAMS = "EgWKAQIIAWoKEAkQBRAKEAMQBA=="
YTMUSIC_ALBUMS_PARAMS = "EgWKAQIYAWoMEA4QChADEAQQCRAF"

APPLE_LIMITS = (10, 25, 50, 100)
# جستجو دیگر به سقف ۲۵/۵۰ محدود نیست؛ این سقف فقط برای جلوگیری از مصرف
# بی‌رویهٔ حافظه و درخواست‌های بی‌پایان است. هر سرویس خودش ممکن است تعداد
# کمتری برگرداند (مثلاً iTunes حداکثر ۲۰۰ مورد در هر نوع می‌دهد).
SEARCH_MAX = 1000
SEARCH_PAGE = 50
APPLE_SEARCH_MAX = 200
YTMUSIC_MAX_PAGES = 20
SPOTIFY_MARKETS = {
    "us", "gb", "de", "fr", "tr", "ae", "ca", "au", "br", "jp", "kr",
    "in", "it", "es", "nl", "se", "no", "dk", "fi", "pl", "mx", "ar",
    "sa", "eg", "za", "id", "my", "th", "ph", "hk", "tw", "sg",
}

COUNTRIES = {
    "us": "آمریکا",
    "gb": "بریتانیا",
    "de": "آلمان",
    "fr": "فرانسه",
    "tr": "ترکیه",
    "ae": "امارات",
    "ca": "کانادا",
    "au": "استرالیا",
    "br": "برزیل",
    "jp": "ژاپن",
    "kr": "کره جنوبی",
    "in": "هند",
    "it": "ایتالیا",
    "es": "اسپانیا",
    "nl": "هلند",
    "se": "سوئد",
}

FEED_LABELS = {
    "apple_top_songs": "چارت آهنگ‌های Apple Music",
    "apple_top_albums": "آلبوم‌های محبوب Apple Music",
    "apple_playlists": "پلی‌لیست‌های محبوب Apple Music",
    "spotify_new_releases": "آلبوم‌های جدید Spotify",
    "spotify_featured_playlists": "پلی‌لیست‌های ویژهٔ Spotify",
    "deezer_top_tracks": "چارت آهنگ‌های Deezer",
    "deezer_top_albums": "آلبوم‌های محبوب Deezer",
    "soundcloud_top_tracks": "پرطرفدارترین آهنگ‌های SoundCloud",
}

PROVIDERS = (
    ("apple", "Apple Music / iTunes"),
    ("spotify", "Spotify"),
    ("deezer", "Deezer"),
    ("soundcloud", "SoundCloud"),
    ("youtube", "YouTube Music"),
)

COVER_HOSTS = (
    "mzstatic.com",
    "scdn.co",
    "spotifycdn.com",
    "ytimg.com",
    "googleusercontent.com",
    "dzcdn.net",
    "sndcdn.com",
)

_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
_LOCK = threading.Lock()
_TOKEN = {"value": "", "expires": 0.0}
_SOUNDCLOUD_CLIENT = {"value": "", "expires": 0.0}
_CACHE: dict[tuple, tuple[float, dict]] = {}
_CACHE_TTL = 120.0
_APPLE_CACHE_TTL = 300.0
# اپل روی iTunes Search API تقریباً ۲۰ درخواست در دقیقه اجازه می‌دهد و بعد از آن
# ۴۰۳ با بدنهٔ خالی برمی‌گرداند؛ درخواست‌ها را کمی فاصله می‌دهیم و نتیجه را کش می‌کنیم.
_APPLE_PACE_LOCK = threading.Lock()
_APPLE_NEXT_AT = 0.0
_APPLE_MIN_INTERVAL = 1.0
# وقتی iTunes جستجو را با ۴۰۳ رد کرد، مدتی مستقیم به مسیر وب Apple Music می‌رویم
# تا هم پاسخ سریع باشد و هم سهمیهٔ اپل فرصت بازیابی داشته باشد.
_APPLE_BLOCKED_UNTIL = 0.0
_APPLE_BLOCK_COOLDOWN = 120.0
_BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}


class MusicError(RuntimeError):
    """خطای قابل نمایش برای منابع موسیقی."""


class AppleSearchBlocked(MusicError):
    """جستجوی متنی iTunes با ۴۰۳ رد شد (محدودیت نرخ یا مسدود بودن مسیر)؛ مسیر وب Apple Music جایگزین می‌شود."""


def _clean(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _apple_limit(limit: int) -> int:
    wanted = max(1, int(limit or 25))
    return next((value for value in APPLE_LIMITS if value >= wanted), APPLE_LIMITS[-1])


def _spotify_market(country: str) -> str:
    value = (country or "us").lower()
    return value.upper() if value in SPOTIFY_MARKETS else "US"


def _search_limit(limit: int) -> int:
    """۰ یا مقدار منفی یعنی «همهٔ نتایج موجود» (تا سقف ایمنی)."""
    try:
        value = int(limit or 0)
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        return SEARCH_MAX
    return max(1, min(value, SEARCH_MAX))


def _match_text(value: str) -> str:
    value = _clean(value).casefold()
    value = re.sub(r"[\u200e\u200f\u202a-\u202e\ufeff]", "", value)
    return re.sub(r"\s+", " ", value).strip()


def _rank_items(rows: list[dict], query: str) -> list[dict]:
    wanted = _match_text(query)
    if not wanted:
        return rows

    def score(row: dict) -> tuple:
        title = _match_text(row.get("title"))
        artist = _match_text(row.get("artist"))
        album = _match_text(row.get("album"))
        title_score = 4 if title == wanted else 3 if title.startswith(wanted) else 1 if wanted in title else 0
        artist_score = 3 if artist == wanted else 2 if wanted in artist else 0
        album_score = 2 if album == wanted else 1 if wanted in album else 0
        return (max(title_score, artist_score, album_score), title_score, artist_score)

    return sorted(rows, key=score, reverse=True)


def _search_bundle(title: str, albums: list[dict], tracks: list[dict],
                   warning: str = "", query: str = "", rank: bool = True) -> dict:
    """نتیجهٔ جستجو را به آلبوم‌ها و آهنگ‌ها جدا می‌کند.

    ``items`` برای سازگاری با نسخه‌های قدیمی همچنان ترکیب هر دو است؛ رابط
    کاربری جدید از ``albums`` و ``tracks`` برای نمایش تفکیک‌شده استفاده می‌کند.
    """
    albums = [row for row in albums if isinstance(row, dict)]
    tracks = [row for row in tracks if isinstance(row, dict)]
    if query and rank:
        albums = _rank_items(albums, query)
        tracks = _rank_items(tracks, query)
    return {
        "ok": True,
        "title": title,
        "items": albums + tracks,
        "albums": albums,
        "tracks": tracks,
        "warning": warning,
    }


def _dedupe_items(rows: list[dict], *, kind: str = "") -> list[dict]:
    result: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        if kind and row.get("kind") != kind:
            continue
        key = str(row.get("key") or f"{row.get('provider')}:{row.get('kind')}:{row.get('id')}")
        if key in seen:
            continue
        seen.add(key)
        result.append(row)
    return result


def _response_host(response: requests.Response) -> str:
    try:
        return (urlparse(str(getattr(response, "url", "") or "")).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _is_apple_rate_limit(response: requests.Response) -> bool:
    """اپل هنگام زیاد شدن نرخ درخواست‌ها ۴۰۳ با بدنهٔ خالی برمی‌گرداند."""
    if getattr(response, "status_code", 0) != 403:
        return False
    if not _response_host(response).endswith("apple.com"):
        return False
    try:
        return not (response.text or "").strip()
    except Exception:  # noqa: BLE001
        return True


def _pace_apple(url: str) -> None:
    """فاصلهٔ زمانی بین تماس‌های مستقیم با iTunes تا محدودیت نرخ اپل فعال نشود."""
    try:
        host = (urlparse(str(url or "")).hostname or "").lower()
    except Exception:  # noqa: BLE001
        host = ""
    if not host.endswith("itunes.apple.com"):
        return
    global _APPLE_NEXT_AT
    with _APPLE_PACE_LOCK:
        wait = _APPLE_NEXT_AT - time.time()
        if wait > 0:
            time.sleep(min(wait, _APPLE_MIN_INTERVAL))
        _APPLE_NEXT_AT = time.time() + _APPLE_MIN_INTERVAL


def _apple_blocked() -> bool:
    return time.time() < _APPLE_BLOCKED_UNTIL


def _note_apple_blocked() -> None:
    global _APPLE_BLOCKED_UNTIL
    _APPLE_BLOCKED_UNTIL = time.time() + _APPLE_BLOCK_COOLDOWN


def _http_error(response: requests.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    detail = ""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            detail = str(error.get("message") or error.get("status") or "")
        elif error:
            detail = str(error)
        detail = detail or str(payload.get("message") or "")
    if response.status_code == 401:
        return "دسترسی رد شد؛ Client ID/Secret اسپاتیفای را بررسی کنید."
    if response.status_code == 403:
        if _is_apple_rate_limit(response):
            return "Apple موقتاً درخواست‌ها را محدود کرده است؛ چند لحظه بعد دوباره تلاش کنید."
        return "دسترسی به این سرویس از شبکهٔ فعلی مسدود شده است."
    if response.status_code == 404:
        return "موردی پیدا نشد."
    if response.status_code == 429:
        return "محدودیت درخواست؛ کمی بعد دوباره تلاش کنید."
    suffix = f" — {detail[:160]}" if detail else ""
    return f"خطای سرویس ({response.status_code}){suffix}"


def _get_json(url: str, params: dict | None = None, *, timeout: float = 25, retries: int = 3,
              headers: dict | None = None) -> dict:
    last: Exception | None = None
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            _pace_apple(url)
            response = _SESSION.get(url, params=params, timeout=timeout, headers=headers)
            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError as exc:
                    raise MusicError("پاسخ سرویس قابل خواندن نبود.") from exc
            rate_limited = _is_apple_rate_limit(response)
            if rate_limited:
                # ۴۰۳ خالی اپل یعنی محدودیت نرخ/دسترسی؛ تلاش دوباره فقط سهمیه را بدتر
                # می‌کند و مسیر جایگزین (صفحهٔ وب Apple Music) سریع‌تر جواب می‌دهد.
                _note_apple_blocked()
                raise AppleSearchBlocked(_http_error(response))
            if response.status_code in (429, 500, 502, 503, 504):
                last = MusicError(_http_error(response))
                if attempt + 1 < attempts:
                    time.sleep(min(1.5 * (attempt + 1), 5))
                continue
            host = _response_host(response)
            if response.status_code == 403 and host.endswith("apple.com"):
                raise AppleSearchBlocked(_http_error(response))
            raise MusicError(_http_error(response))
        except requests.RequestException as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(min(1.5 * (attempt + 1), 4))
    if isinstance(last, MusicError):
        raise last
    raise MusicError(f"اتصال به سرویس برقرار نشد: {last}")


def _cover_url(url: str, size: int = 600) -> str:
    value = _clean(url)
    if not value:
        return ""
    if "mzstatic.com" in value:
        value = re.sub(
            r"/\d+x\d+(?:bb|SC[^/]*)?\.(?:jpg|jpeg|png)",
            f"/{size}x{size}bb.jpg",
            value,
            flags=re.IGNORECASE,
        )
    return value


def _base_item(*, provider: str, provider_label: str, kind: str, item_id: str,
               title: str, artist: str = "", album: str = "", duration: int = 0,
               cover: str = "", url: str = "", preview: str = "", release: str = "",
               genre: str = "", isrc: str = "", expandable: bool = False,
               total: int = 0) -> dict:
    return {
        "key": f"{provider}:{kind}:{item_id}",
        "provider": provider,
        "provider_label": provider_label,
        "kind": kind,
        "id": str(item_id),
        "title": _clean(title),
        "artist": _clean(artist),
        "album": _clean(album),
        "duration": max(0, int(duration or 0)),
        "cover": cover or "",
        "url": url or "",
        "preview": preview or "",
        "release": release or "",
        "genre": _clean(genre),
        "isrc": isrc or "",
        "expandable": bool(expandable),
        "total": max(0, int(total or 0)),
    }


# ------------------------------------------------------------------ Apple
def _apple_item(raw: dict, kind: str) -> dict:
    if kind == "track":
        return _base_item(
            provider="apple",
            provider_label="Apple Music",
            kind="track",
            item_id=str(raw.get("trackId") or raw.get("id") or ""),
            title=raw.get("trackName") or raw.get("name") or "",
            artist=raw.get("artistName") or "",
            album=raw.get("collectionName") or "",
            duration=round(int(raw.get("trackTimeMillis") or 0) / 1000),
            cover=_cover_url(raw.get("artworkUrl100") or raw.get("artworkUrl60") or ""),
            url=raw.get("trackViewUrl") or raw.get("url") or "",
            preview=raw.get("previewUrl") or "",
            release=(raw.get("releaseDate") or "")[:10],
            genre=raw.get("primaryGenreName") or "",
        )
    if kind == "album":
        return _base_item(
            provider="apple",
            provider_label="Apple Music",
            kind="album",
            item_id=str(raw.get("id") or raw.get("collectionId") or ""),
            title=raw.get("name") or raw.get("collectionName") or "",
            artist=raw.get("artistName") or "",
            cover=_cover_url(raw.get("artworkUrl100") or raw.get("artworkUrl60") or ""),
            url=raw.get("url") or raw.get("collectionViewUrl") or "",
            release=(raw.get("releaseDate") or "")[:10],
            genre=((raw.get("genres") or [{}])[0] or {}).get("name", ""),
            expandable=True,
            total=int(raw.get("trackCount") or 0),
        )
    return _base_item(
        provider="apple",
        provider_label="Apple Music",
        kind="playlist",
        item_id=str(raw.get("id") or ""),
        title=raw.get("name") or "",
        cover=_cover_url(raw.get("artworkUrl100") or ""),
        url=raw.get("url") or "",
        release=(raw.get("releaseDate") or "")[:10],
        expandable=False,
        total=0,
    )


def _apple_enrich(items: list[dict], country: str) -> list[dict]:
    ids = [item["id"] for item in items if item.get("kind") == "track" and item.get("id")]
    if not ids:
        return items
    try:
        data = _get_json(
            ITUNES_LOOKUP,
            {
                "id": ",".join(ids[:100]),
                "entity": "song",
                "country": (country or "us").lower(),
                "limit": 200,
            },
        )
    except MusicError:
        return items
    rows = {
        str(row.get("trackId")): row
        for row in (data.get("results") or [])
        if row.get("wrapperType") == "track" and row.get("trackId")
    }
    for item in items:
        row = rows.get(item.get("id"))
        if not row:
            continue
        item["duration"] = round(int(row.get("trackTimeMillis") or 0) / 1000) or item.get("duration", 0)
        item["preview"] = row.get("previewUrl") or item.get("preview", "")
        item["genre"] = _clean(row.get("primaryGenreName") or item.get("genre", ""))
        item["release"] = (row.get("releaseDate") or item.get("release", ""))[:10]
        if not item.get("cover"):
            item["cover"] = _cover_url(row.get("artworkUrl100") or "")
        if not item.get("album"):
            item["album"] = _clean(row.get("collectionName") or "")
        if not item.get("artist"):
            item["artist"] = _clean(row.get("artistName") or "")
    return items


def _apple_feed(name: str, country: str, limit: int) -> dict:
    config = {
        "apple_top_songs": ("most-played", "songs", "track"),
        "apple_top_albums": ("most-played", "albums", "album"),
        "apple_playlists": ("most-played", "playlists", "playlist"),
    }
    feed, kind, item_kind = config[name]
    country = (country or "us").lower()
    limit = _apple_limit(limit)
    url = APPLE_RSS.format(country=country, feed=feed, limit=limit, kind=kind)
    try:
        data = _get_json(url, timeout=25, retries=3)
    except MusicError as exc:
        return {"ok": True, "items": [], "warning": f"چارت Apple در دسترس نبود: {exc}"}
    results = (data.get("feed") or {}).get("results") or []
    items = [_apple_item(row, item_kind) for row in results]
    items = [item for item in items if item.get("id") and item.get("title")]
    if item_kind == "track":
        items = _apple_enrich(items, country)
    return {"ok": True, "items": items[:limit], "warning": ""}


def _apple_lookup(entity: str, term: str, country: str, limit: int,
                  *, by_id: bool = False) -> list[dict]:
    if not by_id and _apple_blocked():
        raise AppleSearchBlocked("Apple موقتاً درخواست‌ها را محدود کرده است؛ چند لحظه بعد دوباره تلاش کنید.")
    size = max(1, min(int(limit or APPLE_SEARCH_MAX), APPLE_SEARCH_MAX))
    params = {
        "entity": entity,
        "country": (country or "us").lower(),
        "limit": size,
    }
    if by_id:
        params["id"] = str(term)
        url = ITUNES_LOOKUP
    else:
        params["term"] = term
        params["media"] = "music"
        url = ITUNES_SEARCH
    data = _get_json(url, params, timeout=20, retries=2)
    if entity == "album":
        rows = [
            row for row in (data.get("results") or [])
            if row.get("wrapperType") == "collection"
            and (row.get("collectionType") or "").lower() in ("album", "compilation")
        ]
        return [item for item in (_apple_item(row, "album") for row in rows) if item.get("id")]
    if entity == "song":
        rows = [
            row for row in (data.get("results") or [])
            if row.get("wrapperType") == "track" and row.get("kind") == "song"
        ]
        return [item for item in (_apple_item(row, "track") for row in rows) if item.get("id")]
    rows = (data.get("results") or [])
    return [row for row in rows if row.get("artistId") or row.get("artistName")]


def _apple_web_artwork(raw: dict) -> str:
    art = raw.get("artwork") if isinstance(raw.get("artwork"), dict) else {}
    dictionary = art.get("dictionary") if isinstance(art.get("dictionary"), dict) else {}
    url = str(dictionary.get("url") or "").strip()
    if not url:
        return ""
    url = (url.replace("{w}", "600").replace("{h}", "600")
              .replace("{f}", "jpg").replace("{c}", "bb"))
    return _cover_url(url)


def _apple_web_title(raw: dict) -> str:
    title = raw.get("title")
    if title:
        return str(title)
    for link in raw.get("titleLinks") or []:
        if isinstance(link, dict) and link.get("title"):
            return str(link["title"])
    return ""


def _apple_web_subtitle(raw: dict) -> str:
    for link in raw.get("subtitleLinks") or []:
        if isinstance(link, dict) and link.get("title"):
            return str(link["title"])
    return str(raw.get("subtitle") or "")


def _apple_web_item(raw: dict) -> dict:
    """یک آیتم صفحهٔ جستجوی وب Apple Music را به قالب داخلی تبدیل می‌کند."""
    descriptor = raw.get("contentDescriptor")
    descriptor = descriptor if isinstance(descriptor, dict) else {}
    kind = str(descriptor.get("kind") or "").lower()
    identifiers = descriptor.get("identifiers")
    identifiers = identifiers if isinstance(identifiers, dict) else {}
    item_id = str(identifiers.get("storeAdamID") or "").strip()
    if not item_id:
        match = re.search(r"(\d+)\s*$", str(raw.get("id") or ""))
        item_id = match.group(1) if match else ""
    if not item_id:
        return {}
    title = _clean(_apple_web_title(raw))
    artist = _clean(_apple_web_subtitle(raw))
    cover = _apple_web_artwork(raw)
    url = str(descriptor.get("url") or "")
    if kind == "song":
        try:
            duration = int(raw.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0
        if duration > 10000:  # احتمالاً میلی‌ثانیه است
            duration //= 1000
        return _base_item(
            provider="apple", provider_label="Apple Music", kind="track",
            item_id=item_id, title=title, artist=artist, duration=duration,
            cover=cover, url=url,
        )
    if kind == "album":
        try:
            total = int(raw.get("trackCount") or 0)
        except (TypeError, ValueError):
            total = 0
        return _base_item(
            provider="apple", provider_label="Apple Music", kind="album",
            item_id=item_id, title=title, artist=artist, cover=cover, url=url,
            expandable=True, total=total,
        )
    return {}


def apple_web_search(query: str, country: str = "us") -> dict:
    """جستجوی وب Apple Music (صفحهٔ music.apple.com/…/search) به‌عنوان مسیر جایگزین.

    وقتی iTunes Search API با ۴۰۳ پاسخ می‌دهد (محدودیت نرخ یا مسدود بودن IP)،
    نتایج از دادهٔ سریال‌شدهٔ همین صفحهٔ عمومی گرفته می‌شود: آلبوم‌ها، آهنگ‌ها
    و خواننده‌ها (حدود ۲۱ مورد از هرکدام). خروجی: ``albums``/``tracks``/``artists``.
    """
    country = (country or "us").lower()
    url = APPLE_WEB_SEARCH.format(country=country)
    try:
        response = _SESSION.get(
            url,
            params={"term": query},
            headers=_BROWSER_HEADERS,
            timeout=25,
        )
    except requests.RequestException as exc:
        raise MusicError(f"اتصال به Apple Music برقرار نشد: {exc}") from exc
    if response.status_code != 200:
        raise MusicError(_http_error(response))
    html = (response.content or b"").decode("utf-8", errors="replace")
    match = re.search(
        r'<script[^>]*id="serialized-server-data"[^>]*>(.*?)</script>', html, re.S
    )
    if not match:
        raise MusicError("نتیجهٔ جستجوی Apple Music در صفحه پیدا نشد.")
    try:
        payload = json.loads(match.group(1))
    except ValueError as exc:
        raise MusicError("پاسخ Apple Music قابل خواندن نبود.") from exc
    sections: list[dict] = []
    pages = payload.get("data") if isinstance(payload, dict) else None
    for page in pages or []:
        data = page.get("data") if isinstance(page, dict) else None
        if isinstance(data, dict):
            sections.extend(data.get("sections") or [])
    albums: list[dict] = []
    tracks: list[dict] = []
    artists: list[dict] = []
    seen: set[str] = set()
    for section in sections:
        if not isinstance(section, dict):
            continue
        section_kind = str(section.get("itemKind") or "")
        if section_kind == "bubbleLockup":
            for raw in section.get("items") or []:
                if not isinstance(raw, dict):
                    continue
                descriptor = raw.get("contentDescriptor")
                descriptor = descriptor if isinstance(descriptor, dict) else {}
                if str(descriptor.get("kind") or "").lower() != "artist":
                    continue
                name = _clean(raw.get("title") or "")
                identifiers = descriptor.get("identifiers")
                identifiers = identifiers if isinstance(identifiers, dict) else {}
                artist_id = str(identifiers.get("storeAdamID") or "")
                if not name or not artist_id or ("artist", artist_id) in seen:
                    continue
                seen.add(("artist", artist_id))
                artists.append({
                    "id": artist_id,
                    "name": name,
                    "url": str(descriptor.get("url") or ""),
                })
            continue
        if section_kind not in ("trackLockup", "squareLockup"):
            continue
        for raw in section.get("items") or []:
            if not isinstance(raw, dict):
                continue
            item = _apple_web_item(raw)
            if not item:
                continue
            key = (item["kind"], item["id"])
            if key in seen:
                continue
            seen.add(key)
            if item["kind"] == "album":
                albums.append(item)
            elif item["kind"] == "track":
                tracks.append(item)
    return {"albums": albums, "tracks": tracks, "artists": artists}


def _apple_artist_id(query: str, country: str) -> str:
    """اگر عبارت جستجو نام یک خواننده باشد شناسهٔ او را برمی‌گرداند."""
    if _apple_blocked():
        return ""
    try:
        rows = _apple_lookup("musicArtist", query, country, 10)
    except MusicError:
        return ""
    wanted = _match_text(query)
    if not wanted:
        return ""
    exact = ""
    partial = ""
    for row in rows:
        name = _match_text(row.get("artistName"))
        artist_id = str(row.get("artistId") or "")
        if not artist_id or not name:
            continue
        if name == wanted:
            return artist_id
        if not exact and (wanted in name or name in wanted):
            exact = artist_id
        if not partial and all(part in name for part in wanted.split()):
            partial = artist_id
    return exact or partial


def _apple_search_all(query: str, country: str, limit: int, mode: str) -> dict:
    cap = _search_limit(limit)
    want_albums = mode in ("all", "album")
    want_tracks = mode in ("all", "track")
    warning_parts: list[str] = []
    # ترتیب تماس‌ها: اول شناسهٔ خواننده (۱ تماس)؛ اگر پیدا شد آلبوم‌ها/آهنگ‌های
    # خودش با lookup گرفته می‌شوند و جستجوی متنی تکراری انجام نمی‌شود تا سهمیهٔ
    # محدود iTunes (حدود ۲۰ تماس در دقیقه) هدر نرود.
    artist_id = _apple_artist_id(query, country)
    lookup_albums: list[dict] = []
    lookup_tracks: list[dict] = []
    if artist_id and want_albums:
        try:
            lookup_albums = _apple_lookup(
                "album", artist_id, country, APPLE_SEARCH_MAX, by_id=True
            )
        except MusicError as exc:
            warning_parts.append(f"آلبوم‌های Apple در دسترس نبودند: {exc}")
    if artist_id and want_tracks:
        try:
            lookup_tracks = _apple_lookup(
                "song", artist_id, country, APPLE_SEARCH_MAX, by_id=True
            )
        except MusicError as exc:
            warning_parts.append(f"آهنگ‌های Apple در دسترس نبودند: {exc}")
    # اگر نام دقیقاً یک خوانندهٔ شناخته‌شده باشد، lookup او (آلبوم/آهنگ‌های
    # واقعی) را اول می‌آوریم. برای جستجوی نام آهنگ، نتایج متنی اولویت دارند.
    strong_artist = len(lookup_albums) >= 2 or len(lookup_tracks) >= 5
    term_albums: list[dict] = []
    term_tracks: list[dict] = []
    blocked: AppleSearchBlocked | None = None
    if want_albums and not (strong_artist and lookup_albums):
        try:
            term_albums = _apple_lookup("album", query, country, cap)
        except AppleSearchBlocked as exc:
            blocked = exc
        except MusicError as exc:
            warning_parts.append(f"آلبوم‌های Apple در دسترس نبودند: {exc}")
    if blocked is None and want_tracks and not (strong_artist and lookup_tracks):
        try:
            term_tracks = _apple_lookup("song", query, country, cap)
        except AppleSearchBlocked as exc:
            blocked = exc
        except MusicError as exc:
            warning_parts.append(f"آهنگ‌های Apple در دسترس نبودند: {exc}")
    if blocked is not None:
        # iTunes Search API جواب ۴۰۳ داد؛ صفحهٔ عمومی جستجوی وب Apple Music را امتحان کن.
        try:
            web = apple_web_search(query, country)
        except MusicError as exc:
            if want_albums:
                warning_parts.append(f"آلبوم‌های Apple در دسترس نبودند: {blocked} ({exc})")
            if want_tracks:
                warning_parts.append(f"آهنگ‌های Apple در دسترس نبودند: {blocked} ({exc})")
        else:
            if want_albums and not term_albums:
                term_albums = web.get("albums") or []
            if want_tracks and not term_tracks:
                term_tracks = web.get("tracks") or []
    albums = (lookup_albums + term_albums) if strong_artist else (term_albums + lookup_albums)
    tracks = (lookup_tracks + term_tracks) if strong_artist else (term_tracks + lookup_tracks)
    albums = _dedupe_items(albums, kind="album")[:cap if want_albums else 0]
    tracks = _dedupe_items(tracks, kind="track")[:cap if want_tracks else 0]
    return _search_bundle(
        f"جستجوی Apple Music: {query}", albums, tracks, " ".join(warning_parts), query,
        rank=not strong_artist,
    )


def _apple_expand(kind: str, item_id: str, country: str) -> dict:
    if kind != "album":
        raise MusicError("آهنگ‌های پلی‌لیست Apple Music از طریق API عمومی قابل دریافت نیست؛ لینک را باز کنید.")
    data = _get_json(
        ITUNES_LOOKUP,
        {
            "id": str(item_id),
            "entity": "song",
            "country": (country or "us").lower(),
            "limit": 200,
        },
        timeout=20,
        retries=2,
    )
    rows = [
        row for row in (data.get("results") or [])
        if row.get("wrapperType") == "track" and row.get("kind") == "song"
    ]
    items = [_apple_item(row, "track") for row in rows]
    items = [item for item in items if item.get("id")]
    if not items:
        raise MusicError("آهنگی برای این آلبوم پیدا نشد.")
    return {"ok": True, "items": items, "warning": ""}


# ---------------------------------------------------------------- Spotify
def spotify_ready(config: dict) -> bool:
    music = config.get("music") or {}
    return bool((music.get("spotify_client_id") or "").strip() and (music.get("spotify_client_secret") or "").strip())


def _spotify_token(config: dict) -> str:
    music = config.get("music") or {}
    client_id = (music.get("spotify_client_id") or "").strip()
    client_secret = (music.get("spotify_client_secret") or "").strip()
    if not client_id or not client_secret:
        raise MusicError("برای استفاده از Spotify، Client ID و Client Secret را در تنظیمات وارد کنید.")
    with _LOCK:
        if _TOKEN["value"] and _TOKEN["expires"] > time.time() + 30:
            return _TOKEN["value"]
        try:
            response = _SESSION.post(
                SPOTIFY_TOKEN_URL,
                data={"grant_type": "client_credentials"},
                auth=(client_id, client_secret),
                timeout=20,
            )
        except requests.RequestException as exc:
            raise MusicError(f"اتصال به Spotify برقرار نشد: {exc}") from exc
        if response.status_code != 200:
            raise MusicError(_http_error(response))
        payload = response.json()
        token = payload.get("access_token")
        if not token:
            raise MusicError("توکن Spotify دریافت نشد.")
        _TOKEN["value"] = token
        _TOKEN["expires"] = time.time() + int(payload.get("expires_in") or 3600)
        return token


def _spotify_get(path: str, params: dict, config: dict) -> dict:
    token = _spotify_token(config)
    for attempt in range(2):
        try:
            response = _SESSION.get(
                SPOTIFY_API + path,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
                timeout=20,
            )
        except requests.RequestException as exc:
            raise MusicError(f"اتصال به Spotify برقرار نشد: {exc}") from exc
        if response.status_code == 401 and attempt == 0:
            with _LOCK:
                _TOKEN["value"] = ""
            token = _spotify_token(config)
            continue
        if response.status_code == 429 and attempt == 0:
            time.sleep(2)
            continue
        if response.status_code != 200:
            raise MusicError(_http_error(response))
        return response.json()
    raise MusicError("Spotify پاسخ معتبری نداد.")


def _spotify_track(raw: dict, album: dict | None = None) -> dict | None:
    if not raw or not raw.get("id"):
        return None
    album = album or raw.get("album") or {}
    artists = ", ".join(
        _clean(artist.get("name")) for artist in (raw.get("artists") or []) if artist.get("name")
    )
    images = album.get("images") or []
    cover = images[0].get("url") if images else ""
    return _base_item(
        provider="spotify",
        provider_label="Spotify",
        kind="track",
        item_id=raw["id"],
        title=raw.get("name") or "",
        artist=artists,
        album=album.get("name") or "",
        duration=round(int(raw.get("duration_ms") or 0) / 1000),
        cover=cover or "",
        url=(raw.get("external_urls") or {}).get("spotify") or "",
        preview=raw.get("preview_url") or "",
        release=(album.get("release_date") or "")[:10],
        isrc=(raw.get("external_ids") or {}).get("isrc") or "",
    )


def _spotify_album(raw: dict) -> dict:
    artists = ", ".join(
        _clean(artist.get("name")) for artist in (raw.get("artists") or []) if artist.get("name")
    )
    images = raw.get("images") or []
    return _base_item(
        provider="spotify",
        provider_label="Spotify",
        kind="album",
        item_id=raw["id"],
        title=raw.get("name") or "",
        artist=artists,
        cover=images[0].get("url") if images else "",
        url=(raw.get("external_urls") or {}).get("spotify") or "",
        release=(raw.get("release_date") or "")[:10],
        expandable=True,
        total=int(raw.get("total_tracks") or 0),
    )


def _spotify_playlist(raw: dict) -> dict:
    images = raw.get("images") or []
    return _base_item(
        provider="spotify",
        provider_label="Spotify",
        kind="playlist",
        item_id=raw["id"],
        title=raw.get("name") or "",
        artist=(raw.get("owner") or {}).get("display_name") or "",
        cover=images[0].get("url") if images else "",
        url=(raw.get("external_urls") or {}).get("spotify") or "",
        expandable=True,
        total=int((raw.get("tracks") or {}).get("total") or 0),
    )


def _spotify_feed(name: str, country: str, limit: int, config: dict) -> dict:
    market = _spotify_market(country)
    limit = max(1, min(int(limit or 25), 50))
    if name == "spotify_new_releases":
        data = _spotify_get("/browse/new-releases", {"country": market, "limit": limit}, config)
        rows = (data.get("albums") or {}).get("items") or []
        items = [_spotify_album(row) for row in rows if row.get("id")]
        return {"ok": True, "items": items, "warning": ""}
    data = _spotify_get("/browse/featured-playlists", {"country": market, "limit": limit}, config)
    rows = (data.get("playlists") or {}).get("items") or []
    items = [_spotify_playlist(row) for row in rows if row.get("id")]
    return {"ok": True, "items": items, "warning": ""}


def _spotify_search_all(query: str, country: str, limit: int, config: dict,
                        mode: str) -> dict:
    cap = _search_limit(limit)
    want_albums = mode in ("all", "album")
    want_tracks = mode in ("all", "track")
    types = ",".join([kind for kind, wanted in (("album", want_albums), ("track", want_tracks)) if wanted])
    albums: list[dict] = []
    tracks: list[dict] = []
    offset = 0
    total_albums = 0
    total_tracks = 0
    while offset < cap and len(albums) < cap and len(tracks) < cap:
        data = _spotify_get(
            "/search",
            {
                "q": query,
                "type": types,
                "market": _spotify_market(country),
                "limit": SEARCH_PAGE,
                "offset": offset,
            },
            config,
        )
        album_block = data.get("albums") or {}
        track_block = data.get("tracks") or {}
        total_albums = int(album_block.get("total") or 0)
        total_tracks = int(track_block.get("total") or 0)
        album_rows = album_block.get("items") or []
        track_rows = track_block.get("items") or []
        albums.extend(
            item for item in (_spotify_album(row) for row in album_rows if row and row.get("id")) if item
        )
        tracks.extend(
            item for item in (_spotify_track(row) for row in track_rows if row and row.get("id")) if item
        )
        if not album_rows and not track_rows:
            break
        offset += SEARCH_PAGE
        if (want_albums and not want_tracks and offset >= min(total_albums or 0, cap)) or (
            want_tracks and not want_albums and offset >= min(total_tracks or 0, cap)
        ):
            break
    albums = _dedupe_items(albums, kind="album")[:cap if want_albums else 0]
    tracks = _dedupe_items(tracks, kind="track")[:cap if want_tracks else 0]
    return _search_bundle(f"جستجوی Spotify: {query}", albums, tracks, "", query)


def _spotify_expand(kind: str, item_id: str, country: str, config: dict) -> dict:
    market = _spotify_market(country)
    if kind == "album":
        data = _spotify_get(
            f"/albums/{item_id}",
            {"market": market},
            config,
        )
        album = {
            "name": data.get("name") or "",
            "images": data.get("images") or [],
            "release_date": data.get("release_date") or "",
        }
        rows = (data.get("tracks") or {}).get("items") or []
        items = [
            item for item in (_spotify_track(row, album) for row in rows if row and row.get("id"))
        ]
        return {"ok": True, "items": items, "warning": ""}
    if kind == "playlist":
        data = _spotify_get(
            f"/playlists/{item_id}/tracks",
            {"market": market, "limit": 100},
            config,
        )
        rows = data.get("items") or []
        items = [
            item for item in (
                _spotify_track(row.get("track") or {}, (row.get("track") or {}).get("album"))
                for row in rows
            ) if item
        ]
        return {"ok": True, "items": items, "warning": ""}
    raise MusicError("نوع محتوا برای بازکردن پشتیبانی نمی‌شود.")


# ----------------------------------------------------------------- Deezer
def _deezer_track(raw: dict, album: dict | None = None) -> dict | None:
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    album = album or raw.get("album") or {}
    return _base_item(
        provider="deezer",
        provider_label="Deezer",
        kind="track",
        item_id=str(raw["id"]),
        title=raw.get("title") or raw.get("title_short") or "",
        artist=(raw.get("artist") or {}).get("name") or "",
        album=album.get("title") or "",
        duration=int(raw.get("duration") or 0),
        cover=album.get("cover_xl") or album.get("cover_big") or album.get("cover") or "",
        url=raw.get("link") or "",
        preview=raw.get("preview") or "",
        release=(album.get("release_date") or "")[:10],
    )


def _deezer_album(raw: dict) -> dict | None:
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    return _base_item(
        provider="deezer",
        provider_label="Deezer",
        kind="album",
        item_id=str(raw["id"]),
        title=raw.get("title") or "",
        artist=(raw.get("artist") or {}).get("name") or "",
        cover=raw.get("cover_xl") or raw.get("cover_big") or raw.get("cover") or "",
        url=raw.get("link") or "",
        release=(raw.get("release_date") or "")[:10],
        expandable=True,
        total=int(raw.get("nb_tracks") or 0),
    )


def _deezer_feed(name: str, limit: int) -> dict:
    limit = max(1, min(int(limit or 25), 50))
    if name == "deezer_top_tracks":
        data = _get_json(f"{DEEZER_API}/chart/0/tracks", {"limit": limit}, timeout=20, retries=2)
        rows = data.get("data") or []
        items = [item for item in (_deezer_track(row) for row in rows) if item]
        return {"ok": True, "items": items, "warning": ""}
    data = _get_json(f"{DEEZER_API}/chart/0/albums", {"limit": limit}, timeout=20, retries=2)
    rows = data.get("data") or []
    items = [item for item in (_deezer_album(row) for row in rows) if item]
    return {"ok": True, "items": items, "warning": ""}


def _deezer_search_all(query: str, limit: int, mode: str) -> dict:
    cap = _search_limit(limit)
    albums: list[dict] = []
    tracks: list[dict] = []
    warning = ""
    page_size = 100
    wanted = [kind for kind in ("album", "track") if mode in ("all", kind)]
    for kind in wanted:
        endpoint = "album" if kind == "album" else "track"
        mapper = _deezer_album if kind == "album" else _deezer_track
        index = 0
        target = albums if kind == "album" else tracks
        while index < cap and len(target) < cap:
            try:
                data = _get_json(
                    f"{DEEZER_API}/search/{endpoint}",
                    {"q": query, "limit": page_size, "index": index},
                    timeout=20,
                    retries=2,
                )
            except MusicError as exc:
                warning = (warning + " " if warning else "") + f"جستجوی {kind} Deezer ناموفق بود: {exc}"
                break
            rows = data.get("data") or []
            total = int(data.get("total") or 0)
            target.extend(item for item in (mapper(row) for row in rows) if item)
            if not rows or (total and index + len(rows) >= total):
                break
            index += page_size
    albums = _dedupe_items(albums, kind="album")[:cap if mode in ("all", "album") else 0]
    tracks = _dedupe_items(tracks, kind="track")[:cap if mode in ("all", "track") else 0]
    return _search_bundle(f"جستجوی Deezer: {query}", albums, tracks, warning, query)


def _deezer_expand(kind: str, item_id: str) -> dict:
    if kind != "album":
        raise MusicError("فقط آلبوم‌های Deezer قابل بازکردن هستند.")
    data = _get_json(f"{DEEZER_API}/album/{item_id}", timeout=20, retries=2)
    album = {
        "title": data.get("title") or "",
        "cover_xl": data.get("cover_xl") or data.get("cover_big") or data.get("cover") or "",
        "release_date": data.get("release_date") or "",
    }
    rows = (data.get("tracks") or {}).get("data") or []
    items = [item for item in (_deezer_track(row, album) for row in rows) if item]
    return {"ok": True, "items": items, "warning": ""}


# -------------------------------------------------------------- SoundCloud
_SOUNDCLOUD_PATTERNS = (
    r'client_id\s*[:=]\s*["\']([A-Za-z0-9]{20,})',
    r'clientId\s*[:=]\s*["\']([A-Za-z0-9]{20,})',
    r'"client_id"\s*:\s*"([A-Za-z0-9]{20,})"',
    r'client_id=([A-Za-z0-9]{20,})',
)
_SOUNDCLOUD_ASSET = re.compile(r'<script[^>]+src="([^"]+)"')


def _soundcloud_scan(text: str) -> str:
    for pattern in _SOUNDCLOUD_PATTERNS:
        found = re.findall(pattern, text or "")
        if found:
            return found[0]
    return ""


def _soundcloud_client_id() -> str:
    with _LOCK:
        if _SOUNDCLOUD_CLIENT["value"] and _SOUNDCLOUD_CLIENT["expires"] > time.time() + 60:
            return _SOUNDCLOUD_CLIENT["value"]
    try:
        response = _SESSION.get(SOUNDCLOUD_WEB + "/", timeout=25, headers=_BROWSER_HEADERS)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise MusicError(f"اتصال به SoundCloud برقرار نشد: {exc}") from exc
    html = response.text or ""
    client_id = _soundcloud_scan(html)
    if not client_id:
        assets = []
        for asset in _SOUNDCLOUD_ASSET.findall(html):
            if asset.startswith("//"):
                asset = "https:" + asset
            elif asset.startswith("/"):
                asset = SOUNDCLOUD_WEB + asset
            if asset.startswith("https://") and asset not in assets:
                assets.append(asset)
        for asset in assets[:24]:
            try:
                sub = _SESSION.get(asset, timeout=15, headers=_BROWSER_HEADERS)
                if sub.status_code != 200:
                    continue
                client_id = _soundcloud_scan(sub.text or "")
                if client_id:
                    break
            except requests.RequestException:
                continue
    if not client_id:
        raise MusicError("شناسهٔ عمومی SoundCloud پیدا نشد؛ کمی بعد دوباره تلاش کنید.")
    with _LOCK:
        _SOUNDCLOUD_CLIENT["value"] = client_id
        _SOUNDCLOUD_CLIENT["expires"] = time.time() + 3600
    return client_id


def _soundcloud_get(path: str, params: dict) -> dict:
    query = dict(params or {})
    query["client_id"] = _soundcloud_client_id()
    return _get_json(
        SOUNDCLOUD_API + path,
        query,
        timeout=20,
        retries=2,
        headers={"Accept": "application/json"},
    )


def _soundcloud_track(raw: dict) -> dict | None:
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    if raw.get("streamable") is False:
        return None
    user = raw.get("user") or {}
    artwork = raw.get("artwork_url") or user.get("avatar_url") or ""
    if artwork:
        artwork = artwork.replace("-large.", "-t500x500.")
    return _base_item(
        provider="soundcloud",
        provider_label="SoundCloud",
        kind="track",
        item_id=str(raw["id"]),
        title=raw.get("title") or "",
        artist=user.get("username") or "",
        duration=round(int(raw.get("duration") or 0) / 1000),
        cover=artwork,
        url=raw.get("permalink_url") or "",
        preview=raw.get("stream_url") or "",
        release=(raw.get("created_at") or "")[:10],
        genre=raw.get("genre") or "",
    )


def _soundcloud_playlist(raw: dict) -> dict | None:
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    user = raw.get("user") or {}
    artwork = raw.get("artwork_url") or user.get("avatar_url") or ""
    if artwork:
        artwork = artwork.replace("-large.", "-t500x500.")
    return _base_item(
        provider="soundcloud",
        provider_label="SoundCloud",
        kind="playlist",
        item_id=str(raw["id"]),
        title=raw.get("title") or "",
        artist=user.get("username") or "",
        cover=artwork,
        url=raw.get("permalink_url") or "",
        release=(raw.get("created_at") or "")[:10],
        expandable=True,
        total=int(raw.get("track_count") or 0),
    )


def _soundcloud_pages(endpoint: str, query: str, cap: int) -> list[dict]:
    """صفحه‌های SoundCloud را تا سقف یا پایان نتایج دنبال می‌کند."""
    rows: list[dict] = []
    first = _soundcloud_get(
        endpoint,
        {"q": query, "limit": 200, "linked_partitioning": 1},
    )
    collection = first.get("collection") or []
    rows.extend(collection)
    next_href = first.get("next_href") or ""
    pages = 1
    while next_href and len(rows) < cap and pages < 20:
        params = None if "client_id=" in next_href else {"client_id": _soundcloud_client_id()}
        data = _get_json(next_href, params, timeout=20, retries=2)
        collection = data.get("collection") or []
        if not collection:
            break
        rows.extend(collection)
        next_href = data.get("next_href") or ""
        pages += 1
    return rows


def _soundcloud_search_all(query: str, limit: int, mode: str) -> dict:
    cap = _search_limit(limit)
    albums: list[dict] = []
    tracks: list[dict] = []
    warning = ""
    if mode in ("all", "track"):
        try:
            rows = _soundcloud_pages("/search/tracks", query, cap)
            tracks = [item for item in (_soundcloud_track(row) for row in rows) if item]
        except MusicError as exc:
            warning = f"جستجوی SoundCloud ناموفق بود: {exc}"
    if mode in ("all", "album"):
        try:
            rows = _soundcloud_pages("/search/playlists", query, cap)
            albums = [item for item in (_soundcloud_playlist(row) for row in rows) if item]
        except MusicError as exc:
            warning = (warning + " " if warning else "") + f"آلبوم‌های SoundCloud در دسترس نبودند: {exc}"
    albums = _dedupe_items(albums, kind="playlist")[:cap if mode in ("all", "album") else 0]
    tracks = _dedupe_items(tracks, kind="track")[:cap if mode in ("all", "track") else 0]
    return _search_bundle(f"جستجوی SoundCloud: {query}", albums, tracks, warning, query)


def _soundcloud_expand(item_id: str) -> dict:
    data = _soundcloud_get(f"/playlists/{item_id}", {})
    rows = data.get("tracks") or []
    items = [item for item in (_soundcloud_track(row) for row in rows if isinstance(row, dict)) if item]
    if not items:
        raise MusicError("آهنگی برای این پلی‌لیست SoundCloud پیدا نشد.")
    return {"ok": True, "items": items, "warning": ""}


def _soundcloud_feed(name: str, limit: int) -> dict:
    if name != "soundcloud_top_tracks":
        raise MusicError("این چارت SoundCloud پشتیبانی نمی‌شود.")
    size = max(1, min(int(limit or 25), 50))
    variants = (
        {"kind": "trending", "genre": "soundcloud:genres:all-music", "limit": size},
        {"kind": "trending", "limit": size},
        {"kind": "top", "genre": "soundcloud:genres:all-music", "limit": size},
        {"kind": "top", "limit": size},
        {"kind": "new", "genre": "soundcloud:genres:all-music", "limit": size},
    )
    rows: list = []
    for params in variants:
        try:
            data = _soundcloud_get("/charts", params)
        except MusicError:
            continue
        rows = data.get("collection") or []
        if rows:
            break
    items = []
    for row in rows:
        track = row.get("track") if isinstance(row, dict) else None
        item = _soundcloud_track(track if isinstance(track, dict) else (row or {}))
        if item:
            items.append(item)
        if len(items) >= size:
            break
    warning = "" if items else "چارت SoundCloud از این سرور در دسترس نیست؛ از جستجوی SoundCloud استفاده کنید."
    return {"ok": True, "items": items, "warning": warning}


# ------------------------------------------------------------- YouTube Music
def _ytmusic_runs_text(value) -> str:
    if not isinstance(value, dict):
        return ""
    if isinstance(value.get("runs"), list):
        return "".join(str(run.get("text") or "") for run in value["runs"] if isinstance(run, dict))
    if isinstance(value.get("simpleText"), str):
        return value["simpleText"]
    return ""


def _ytmusic_flex_text(renderer: dict, index: int) -> str:
    columns = renderer.get("flexColumns") or []
    if index >= len(columns):
        return ""
    column = columns[index] or {}
    text = (column.get("musicResponsiveListItemFlexColumnRenderer") or {}).get("text") or {}
    return _ytmusic_runs_text(text)


def _ytmusic_thumbnail(renderer: dict) -> str:
    thumb = renderer.get("thumbnail") or {}
    if isinstance(thumb.get("musicThumbnailRenderer"), dict):
        thumb = thumb["musicThumbnailRenderer"].get("thumbnail") or {}
    thumbs = thumb.get("thumbnails") or []
    if thumbs and isinstance(thumbs[-1], dict):
        return thumbs[-1].get("url") or ""
    return ""


def _ytmusic_video_id(renderer: dict) -> str:
    playlist_item = renderer.get("playlistItemData") or {}
    if isinstance(playlist_item, dict) and playlist_item.get("videoId"):
        return str(playlist_item["videoId"])
    # ساختار پاسخ‌های YouTube Music چند لایه است؛ watchEndpoint.videoId را
    # در overlay و navigationEndpoint به‌صورت بازگشتی پیدا می‌کنیم.
    stack = [renderer.get("overlay") or {}, renderer.get("navigationEndpoint") or {}]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if node.get("videoId"):
                return str(node["videoId"])
            watch = node.get("watchEndpoint") or {}
            if isinstance(watch, dict) and watch.get("videoId"):
                return str(watch["videoId"])
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return ""


def _ytmusic_renderers(data: dict) -> list[dict]:
    found: list[dict] = []
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "musicResponsiveListItemRenderer" in node:
                renderer = node["musicResponsiveListItemRenderer"]
                if isinstance(renderer, dict):
                    found.append(renderer)
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return found


def _ytmusic_fixed_text(renderer: dict) -> str:
    columns = renderer.get("fixedColumns") or []
    for column in columns:
        if not isinstance(column, dict):
            continue
        node = column.get("musicResponsiveListItemFixedColumnRenderer") or {}
        text = node.get("text") or {}
        value = _ytmusic_runs_text(text)
        if value:
            return value
    return ""


def _ytmusic_item(renderer: dict) -> dict | None:
    video_id = _ytmusic_video_id(renderer)
    if not video_id:
        return None
    title = _ytmusic_flex_text(renderer, 0)
    sub = _ytmusic_flex_text(renderer, 1)
    parts = [part.strip() for part in re.split(r"\s*[•·]\s*", sub) if part.strip()]
    artist = ""
    album = ""
    duration = 0
    for part in parts:
        if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", part):
            duration = parse_duration_text(part)
        elif not artist and part.lower() not in ("song", "video", "single", "album"):
            artist = part
        elif artist and not album and part.lower() not in ("song", "video", "single"):
            album = part
    if not duration:
        # در صفحهٔ آلبوم، مدت آهنگ در ستون ثابت آخر می‌آید نه در ستون دوم.
        fixed = _ytmusic_fixed_text(renderer)
        if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", fixed):
            duration = parse_duration_text(fixed)
    if not title:
        return None
    item = _base_item(
        provider="youtube",
        provider_label="YouTube Music",
        kind="track",
        item_id=video_id,
        title=title,
        artist=artist,
        album=album,
        duration=duration,
        cover=_ytmusic_thumbnail(renderer),
        url=f"https://music.youtube.com/watch?v={video_id}",
        release="",
    )
    item["video_id"] = video_id
    return item


def _ytmusic_browse_id(renderer: dict) -> str:
    # شناسهٔ اصلی در navigationEndpoint است؛ جستجوی بازگشتی می‌تواند به
    # browseEndpoint هنرمند/کاور برسد و شناسهٔ اشتباه بدهد.
    direct = renderer.get("navigationEndpoint") or {}
    browse = direct.get("browseEndpoint") or {}
    if isinstance(browse, dict) and browse.get("browseId"):
        return str(browse["browseId"])
    stack = [renderer]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if node is renderer or node is direct:
                stack.extend(node.values())
                continue
            browse = node.get("browseEndpoint")
            if isinstance(browse, dict) and browse.get("browseId"):
                return str(browse["browseId"])
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return ""


def _ytmusic_album_item(renderer: dict) -> dict | None:
    browse_id = _ytmusic_browse_id(renderer)
    if not browse_id:
        return None
    title = _ytmusic_flex_text(renderer, 0)
    sub = _ytmusic_flex_text(renderer, 1)
    parts = [part.strip() for part in re.split(r"\s*[•·]\s*", sub) if part.strip()]
    artist = ""
    release = ""
    for part in parts:
        if not artist and part.lower() not in ("album", "single", "ep", "playlist"):
            artist = part
        elif artist and not release and re.search(r"\b(19|20)\d{2}\b", part):
            release = part
    if not title:
        return None
    return _base_item(
        provider="youtube",
        provider_label="YouTube Music",
        kind="album",
        item_id=browse_id,
        title=title,
        artist=artist,
        release=release,
        cover=_ytmusic_thumbnail(renderer),
        url=f"https://music.youtube.com/browse/{browse_id}",
        expandable=True,
    )


def parse_duration_text(value: str) -> int:
    total = 0
    try:
        for part in str(value or "").split(":"):
            total = total * 60 + int(part)
    except (TypeError, ValueError):
        return 0
    return total


def _ytmusic_context() -> dict:
    return {
        "client": {
            "clientName": "WEB_REMIX",
            "clientVersion": YTMUSIC_CLIENT_VERSION,
            "hl": "en",
            "gl": "US",
        }
    }


def _ytmusic_post(endpoint: str, payload: dict) -> dict:
    try:
        headers = dict(_BROWSER_HEADERS)
        headers.update(
            {
                "Origin": "https://music.youtube.com",
                "Referer": "https://music.youtube.com/",
                "Content-Type": "application/json",
            }
        )
        response = _SESSION.post(
            endpoint,
            params={"key": YTMUSIC_KEY},
            json=payload,
            timeout=25,
            headers=headers,
        )
    except requests.RequestException as exc:
        raise MusicError(f"اتصال به YouTube Music برقرار نشد: {exc}") from exc
    if response.status_code != 200:
        raise MusicError(_http_error(response))
    try:
        return response.json()
    except ValueError as exc:
        raise MusicError("پاسخ YouTube Music قابل خواندن نبود.") from exc


def _ytmusic_continuation(data: dict) -> str:
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            command = node.get("continuationCommand")
            if isinstance(command, dict) and command.get("token"):
                return str(command["token"])
            next_data = node.get("nextContinuationData")
            if isinstance(next_data, dict) and next_data.get("continuation"):
                return str(next_data["continuation"])
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return ""


def _ytmusic_collect(params: str, query: str, limit: int, *, albums: bool) -> list[dict]:
    cap = _search_limit(limit)
    payload = {
        "context": _ytmusic_context(),
        "query": query,
        "params": params,
    }
    items: list[dict] = []
    seen: set[str] = set()
    for page in range(YTMUSIC_MAX_PAGES):
        data = _ytmusic_post(YTMUSIC_API, payload)
        for renderer in _ytmusic_renderers(data):
            item = _ytmusic_album_item(renderer) if albums else _ytmusic_item(renderer)
            if not item or item["id"] in seen:
                continue
            seen.add(item["id"])
            items.append(item)
            if len(items) >= cap:
                break
        if len(items) >= cap:
            break
        token = _ytmusic_continuation(data)
        if not token:
            break
        payload = {"context": _ytmusic_context(), "continuation": token}
    return items


def _ytmusic_search_all(query: str, limit: int, mode: str) -> dict:
    albums: list[dict] = []
    tracks: list[dict] = []
    warning = ""
    if mode in ("all", "album"):
        try:
            albums = _ytmusic_collect(YTMUSIC_ALBUMS_PARAMS, query, limit, albums=True)
        except MusicError as exc:
            warning = f"آلبوم‌های YouTube Music در دسترس نبودند: {exc}"
    if mode in ("all", "track"):
        try:
            tracks = _ytmusic_collect(YTMUSIC_SONGS_PARAMS, query, limit, albums=False)
        except MusicError as exc:
            warning = (warning + " " if warning else "") + f"آهنگ‌های YouTube Music در دسترس نبودند: {exc}"
    cap = _search_limit(limit)
    albums = _dedupe_items(albums, kind="album")[:cap if mode in ("all", "album") else 0]
    tracks = _dedupe_items(tracks, kind="track")[:cap if mode in ("all", "track") else 0]
    return _search_bundle(f"جستجوی YouTube Music: {query}", albums, tracks, warning, query)


def _ytmusic_expand(item_id: str) -> dict:
    data = _ytmusic_post(
        YTMUSIC_BROWSE,
        {"context": _ytmusic_context(), "browseId": item_id},
    )
    items: list[dict] = []
    seen: set[str] = set()
    pages = 0
    while pages < YTMUSIC_MAX_PAGES:
        for renderer in _ytmusic_renderers(data):
            item = _ytmusic_item(renderer)
            if not item or item["id"] in seen:
                continue
            seen.add(item["id"])
            items.append(item)
        token = _ytmusic_continuation(data)
        if not token or len(items) >= SEARCH_MAX:
            break
        data = _ytmusic_post(
            YTMUSIC_BROWSE,
            {"context": _ytmusic_context(), "continuation": token},
        )
        pages += 1
    if not items:
        raise MusicError("آهنگی برای این آلبوم YouTube Music پیدا نشد.")
    return {"ok": True, "items": items, "warning": ""}


# ------------------------------------------------------------------ public
def list_feed(name: str, country: str = "us", limit: int = 25, config: dict | None = None) -> dict:
    config = config or {}
    name = str(name or "").strip()
    if name not in FEED_LABELS:
        return {"ok": False, "error": "منبع انتخاب‌شده معتبر نیست.", "items": [], "warning": ""}
    cache_key = ("feed", name, (country or "us").lower(), int(limit or 25))
    cached = _CACHE.get(cache_key)
    if cached and time.time() - cached[0] < _CACHE_TTL:
        result = dict(cached[1])
        result["cached"] = True
        return result
    try:
        if name.startswith("apple_"):
            result = _apple_feed(name, country, limit)
        elif name.startswith("deezer_"):
            result = _deezer_feed(name, limit)
        elif name.startswith("soundcloud_"):
            result = _soundcloud_feed(name, limit)
        else:
            if not spotify_ready(config):
                return {
                    "ok": False,
                    "error": "برای Spotify ابتدا Client ID و Client Secret را در تنظیمات وارد کنید.",
                    "items": [],
                    "warning": "",
                }
            result = _spotify_feed(name, country, limit, config)
    except MusicError as exc:
        return {"ok": False, "error": str(exc), "items": [], "warning": ""}
    result["title"] = FEED_LABELS[name]
    result["cached"] = False
    if result.get("ok"):
        _CACHE[cache_key] = (time.time(), dict(result))
    return result


def search(provider: str, query: str, country: str = "us", limit: int = 25,
           config: dict | None = None, mode: str = "all") -> dict:
    """جستجوی آهنگ و آلبوم.

    ``mode`` یکی از ``all``، ``track`` یا ``album`` است. مقدار ``limit`` صفر
    یا منفی یعنی همهٔ نتایج موجود (تا سقف ایمنی)؛ برای سازگاری با فراخوانی‌های
    قدیمی، مقدار پیش‌فرض ۲۵ باقی مانده است.
    """
    config = config or {}
    query = _clean(query)
    mode = str(mode or "all").strip().lower()
    if mode not in ("all", "track", "album"):
        mode = "all"
    if len(query) < 2:
        return {"ok": False, "error": "عبارت جستجو کوتاه است.", "items": []}
    cache_key = ("search", provider, _match_text(query), (country or "us").lower(), int(limit or 0), mode)
    cached = _CACHE.get(cache_key)
    ttl = _APPLE_CACHE_TTL if provider == "apple" else _CACHE_TTL
    if cached and time.time() - cached[0] < ttl:
        result = dict(cached[1])
        result["cached"] = True
        return result
    try:
        if provider == "spotify":
            if not spotify_ready(config):
                return {
                    "ok": False,
                    "error": "برای Spotify ابتدا Client ID و Client Secret را در تنظیمات وارد کنید.",
                    "items": [],
                }
            result = _spotify_search_all(query, country, limit, config, mode)
        elif provider == "deezer":
            result = _deezer_search_all(query, limit, mode)
        elif provider == "soundcloud":
            result = _soundcloud_search_all(query, limit, mode)
        elif provider in ("youtube", "ytmusic", "youtube_music"):
            result = _ytmusic_search_all(query, limit, mode)
        else:
            result = _apple_search_all(query, country, limit, mode)
    except MusicError as exc:
        return {"ok": False, "error": str(exc), "items": []}
    # فقط نتیجهٔ کامل کش می‌شود؛ نتیجهٔ ناقص/دارای هشدار (مثلاً محدودیت موقت
    # اپل) کش نمی‌شود تا جستجوی بعدی بتواند دوباره تلاش کند.
    if result.get("ok") and not result.get("warning"):
        result["cached"] = False
        _CACHE[cache_key] = (time.time(), dict(result))
    return result


def expand(provider: str, kind: str, item_id: str, country: str = "us",
           config: dict | None = None) -> dict:
    config = config or {}
    item_id = str(item_id or "").strip()
    if not item_id:
        return {"ok": False, "error": "شناسهٔ محتوا خالی است.", "items": []}
    cache_key = ("expand", provider, str(kind or ""), item_id, (country or "us").lower())
    cached = _CACHE.get(cache_key)
    ttl = _APPLE_CACHE_TTL if provider == "apple" else _CACHE_TTL
    if cached and time.time() - cached[0] < ttl:
        result = dict(cached[1])
        result["cached"] = True
        return result
    try:
        if provider == "spotify":
            if not spotify_ready(config):
                return {
                    "ok": False,
                    "error": "برای Spotify ابتدا Client ID و Client Secret را در تنظیمات وارد کنید.",
                    "items": [],
                }
            result = _spotify_expand(kind, item_id, country, config)
            result["title"] = "آهنگ‌های محتوا"
        elif provider == "deezer":
            result = _deezer_expand(kind, item_id)
            result["title"] = "آهنگ‌های آلبوم"
        elif provider == "soundcloud":
            if kind != "playlist":
                raise MusicError("فقط پلی‌لیست‌های SoundCloud قابل بازکردن هستند.")
            result = _soundcloud_expand(item_id)
            result["title"] = "آهنگ‌های پلی‌لیست"
        elif provider in ("youtube", "ytmusic", "youtube_music"):
            if kind != "album":
                raise MusicError("فقط آلبوم‌های YouTube Music قابل بازکردن هستند.")
            result = _ytmusic_expand(item_id)
            result["title"] = "آهنگ‌های آلبوم"
        else:
            result = _apple_expand(kind, item_id, country)
            result["title"] = "آهنگ‌های آلبوم"
    except MusicError as exc:
        return {"ok": False, "error": str(exc), "items": []}
    if result.get("ok"):
        _CACHE[cache_key] = (time.time(), dict(result))
    return result


def status(config: dict | None = None) -> dict:
    providers = []
    for provider, label in PROVIDERS:
        ready = provider != "spotify" or spotify_ready(config or {})
        note = ""
        if provider == "spotify" and not ready:
            note = "Client ID/Secret لازم است"
        providers.append({"id": provider, "label": label, "ready": ready, "note": note})
    return {
        "ok": True,
        "spotify": spotify_ready(config or {}),
        "apple": True,
        "providers": providers,
        "countries": [{"id": key, "title": value} for key, value in COUNTRIES.items()],
        "feeds": [{"id": key, "title": value} for key, value in FEED_LABELS.items()],
    }


def cover_data_url(url: str, size: int = 320) -> str:
    value = _clean(url)
    parsed = urlparse(value)
    if parsed.scheme != "https" or not any(host in parsed.netloc for host in COVER_HOSTS):
        raise MusicError("آدرس کاور مجاز نیست.")
    size = max(64, min(int(size or 320), 800))
    digest = hashlib.sha1(f"{value}|{size}".encode("utf-8")).hexdigest()
    folder = data_dir() / "cache" / "covers"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{digest}.jpg"
    if not target.exists():
        try:
            response = _SESSION.get(value, timeout=20)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise MusicError(f"دریافت کاور ناموفق بود: {exc}") from exc
        if len(response.content) > 8 * 1024 * 1024:
            raise MusicError("حجم کاور بیش از حد است.")
        try:
            image = Image.open(BytesIO(response.content)).convert("RGB")
        except Exception as exc:
            raise MusicError("فایل کاور معتبر نیست.") from exc
        image.thumbnail((size, size), Image.LANCZOS)
        image.save(target, "JPEG", quality=88)
    payload = base64.b64encode(target.read_bytes()).decode("ascii")
    return f"data:image/jpeg;base64,{payload}"


def _export_item(item: dict) -> dict | None:
    if str(item.get("kind") or "track") != "track":
        return None
    title = _clean(item.get("title"))
    if not title:
        return None
    artist = _clean(item.get("artist"))
    key = _clean(item.get("key"))
    if not key:
        key = f"{item.get('provider') or 'music'}:track:{item.get('id') or title}"
    return {
        "key": key,
        "provider": _clean(item.get("provider")),
        "provider_label": _clean(item.get("provider_label")),
        "kind": "track",
        "id": str(item.get("id") or ""),
        "title": title,
        "artist": artist,
        "album": _clean(item.get("album")),
        "duration": max(0, int(item.get("duration") or 0)),
        "cover": _clean(item.get("cover")),
        "url": _clean(item.get("url")),
        "preview": _clean(item.get("preview")),
        "isrc": _clean(item.get("isrc")),
        "release": _clean(item.get("release")),
        "genre": _clean(item.get("genre")),
        "video_id": _clean(item.get("video_id")),
        "query": f"{artist} {title}".strip(),
    }


def build_selection(items: list, destination: dict | None = None) -> dict:
    """ساخت payload انتخاب موسیقی بدون نوشتن فایل (برای ارسال به سرور)."""
    rows = []
    skipped = 0
    seen = set()
    for item in items or []:
        if not isinstance(item, dict):
            skipped += 1
            continue
        row = _export_item(item)
        if not row or row["key"] in seen:
            skipped += 1
            continue
        seen.add(row["key"])
        rows.append(row)
        if len(rows) >= 300:
            break
    if not rows:
        raise MusicError("هیچ آهنگ قابل خروجی انتخاب نشده است.")
    return {
        "version": 1,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "destination": destination or {},
        "count": len(rows),
        "items": rows,
        "skipped": skipped,
    }


def export_selection(items: list, destination: dict | None = None) -> dict:
    payload = build_selection(items, destination)
    rows = payload["items"]
    folder = data_dir() / "exports"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    target = folder / f"selection_{stamp}.json"
    counter = 1
    while target.exists():
        counter += 1
        target = folder / f"selection_{stamp}_{counter}.json"
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {
        "ok": True,
        "path": str(target),
        "folder": str(folder),
        "filename": target.name,
        "count": len(rows),
        "skipped": payload.get("skipped", 0),
    }


# ---------------------------------------------------------------- duplicates
# هر آهنگ آپلودشده با کلید provider:id و همچنین «امضای» خواننده/نام و مدت آن
# ذخیره می‌شود تا آهنگ یکسان از منبع دیگر (مثلاً Spotify در برابر Apple) هم
# تکراری شناخته شود و دوباره به کانال نرود.
SENT_FILE = "music_sent.json"
_SENT_LIMIT = 20000
_SENT_LOCK = threading.Lock()

# عبارت‌های تزئینی که در نام آهنگ تفاوتی ایجاد نمی‌کنند.
_NOISE_RE = re.compile(
    r"[\(\[\{]\s*(?:official|audio|video|lyrics?|remaster(?:ed)?|explicit|hd|hq|"
    r"mv|m/v|visuali[sz]er|radio\s*edit|single|album\s*version)[^\)\]\}]*[\)\]\}]",
    re.IGNORECASE,
)
_TAIL_RE = re.compile(
    r"\s*[-–—]\s*(?:official\s*(?:audio|video|music\s*video)?|audio|video|lyrics?|hd|hq)\s*$",
    re.IGNORECASE,
)
_PUNCT_RE = re.compile(r"[^\w\u0600-\u06FF]+", re.UNICODE)


class DuplicateError(RuntimeError):
    """همهٔ آهنگ‌های انتخاب‌شده قبلاً ارسال شده‌اند."""


def _norm_track(value) -> str:
    text = str(value or "").strip().casefold()
    for src, dst in (
        ("ي", "ی"), ("ك", "ک"), ("ۀ", "ه"), ("ة", "ه"), ("أ", "ا"), ("إ", "ا"),
    ):
        text = text.replace(src, dst)
    text = _NOISE_RE.sub(" ", text)
    text = _TAIL_RE.sub("", text)
    text = _PUNCT_RE.sub(" ", text)
    return " ".join(text.split())


def track_signature(artist, title) -> str:
    artist_norm = _norm_track(artist)
    title_norm = _norm_track(title)
    if not artist_norm or not title_norm:
        return ""
    return f"{artist_norm}|{title_norm}"


def _sent_path():
    return states_dir() / SENT_FILE


def _load_sent() -> dict:
    path = _sent_path()
    if not path.exists():
        return {"version": 1, "chats": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "chats": {}}
    if not isinstance(data, dict):
        return {"version": 1, "chats": {}}
    data.setdefault("version", 1)
    if not isinstance(data.get("chats"), dict):
        data["chats"] = {}
    return data


def _save_sent(data: dict) -> None:
    path = _sent_path()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _chat_entry(data: dict, chat: str) -> dict:
    entry = data["chats"].setdefault(str(chat), {})
    for key in ("keys", "sigs", "videos"):
        if not isinstance(entry.get(key), list):
            entry[key] = []
    entry.setdefault("scanned", 0)
    entry.setdefault("total", 0)
    return entry


def _signature_hit(sigs: list, sig: str, duration) -> bool:
    if not sig:
        return False
    try:
        duration = int(duration or 0)
    except (TypeError, ValueError):
        duration = 0
    for row in sigs:
        if not isinstance(row, (list, tuple)) or len(row) < 2 or row[0] != sig:
            continue
        try:
            other = int(row[1] or 0)
        except (TypeError, ValueError):
            other = 0
        if not duration or not other or abs(duration - other) <= 4:
            return True
    return False


def _remember(entry: dict, key: str, artist, title, duration, video: str) -> bool:
    changed = False
    if key and key not in entry["keys"]:
        entry["keys"].append(key)
        changed = True
    sig = track_signature(artist, title)
    if sig and not _signature_hit(entry["sigs"], sig, duration):
        entry["sigs"].append([sig, int(duration or 0)])
        changed = True
    if video and video not in entry["videos"]:
        entry["videos"].append(video)
        changed = True
    if changed:
        entry["total"] = int(entry.get("total") or 0) + 1
    return changed


def _item_key(item: dict) -> str:
    key = _clean(item.get("key"))
    if key:
        return key
    provider = _clean(item.get("provider")) or "music"
    item_id = _clean(item.get("id"))
    if not item_id:
        return ""
    kind = _clean(item.get("kind")) or "track"
    return f"{provider}:{kind}:{item_id}"


def filter_new(items: list, chat_id: str) -> tuple[list, int]:
    """آهنگ‌هایی که قبلاً به این کانال نرفته‌اند را برمی‌گرداند.

    خروجی: (فهرست تازه، تعداد ردشده). تکراری‌های داخل همان انتخاب هم حذف می‌شوند.
    """
    rows = [item for item in (items or []) if isinstance(item, dict)]
    chat = str(chat_id or "").strip()
    if not chat:
        return rows, 0
    with _SENT_LOCK:
        entry = _chat_entry(_load_sent(), chat)
        keys = set(entry["keys"])
        sigs = list(entry["sigs"])
        videos = set(entry["videos"])
    fresh: list = []
    skipped = 0
    batch_sigs: list = []
    for item in rows:
        key = _item_key(item)
        sig = track_signature(item.get("artist"), item.get("title"))
        duration = item.get("duration")
        video = _clean(item.get("video_id"))
        if key and key in keys:
            skipped += 1
            continue
        if _signature_hit(sigs, sig, duration) or _signature_hit(batch_sigs, sig, duration):
            skipped += 1
            continue
        if video and video in videos:
            skipped += 1
            continue
        if sig:
            batch_sigs.append([sig, int(duration or 0)])
        fresh.append(item)
    return fresh, skipped


def sent_index(chat_id: str) -> dict:
    """فهرست فشردهٔ آهنگ‌های ارسال‌شده برای بررسی سریع تکراری."""
    chat = str(chat_id or "").strip()
    if not chat:
        return {"keys": set(), "sigs": [], "videos": set()}
    with _SENT_LOCK:
        entry = _chat_entry(_load_sent(), chat)
        return {
            "keys": set(entry["keys"]),
            "sigs": list(entry["sigs"]),
            "videos": set(entry["videos"]),
        }


def is_duplicate(item: dict, chat_id: str, index: dict | None = None,
                 batch_sigs: list | None = None) -> bool:
    """آیا این آهنگ قبلاً به همین کانال ارسال شده است؟"""
    chat = str(chat_id or "").strip()
    if not chat or not isinstance(item, dict):
        return False
    index = index or sent_index(chat)
    key = _item_key(item)
    if key and key in index.get("keys", set()):
        return True
    video = _clean(item.get("video_id"))
    if video and video in index.get("videos", set()):
        return True
    sig = track_signature(item.get("artist"), item.get("title"))
    if not sig:
        return False
    duration = item.get("duration")
    if _signature_hit(index.get("sigs") or [], sig, duration):
        return True
    if batch_sigs is not None and _signature_hit(batch_sigs, sig, duration):
        return True
    return False


def remember_tracks(chat_id: str, entries: list) -> int:
    """ثبت آهنگ‌هایی که از کانال منبع فوروارد شده‌اند (برای حذف تکراری)."""
    return remember_markers(chat_id, entries)


def record_results(chat_id: str, results: list) -> int:
    """نتایج کار سرور را ذخیره می‌کند؛ فقط آپلودهای موفق ثبت می‌شوند."""
    chat = str(chat_id or "").strip()
    if not chat:
        return 0
    added = 0
    changed = False
    with _SENT_LOCK:
        data = _load_sent()
        entry = _chat_entry(data, chat)
        for result in results or []:
            if not isinstance(result, dict) or result.get("status") != "uploaded":
                continue
            match = result.get("match") or {}
            duration = result.get("duration") or match.get("duration")
            if _remember(
                entry,
                _clean(result.get("key")),
                result.get("artist"),
                result.get("title"),
                duration,
                _clean(match.get("video_id")),
            ):
                added += 1
                changed = True
        if changed:
            entry["keys"] = entry["keys"][-_SENT_LIMIT:]
            entry["sigs"] = entry["sigs"][-_SENT_LIMIT:]
            entry["videos"] = entry["videos"][-_SENT_LIMIT:]
            _save_sent(data)
    return added


def remember_markers(chat_id: str, entries: list) -> int:
    """ثبت آهنگ‌هایی که از قبل در کانال هستند (همگام‌سازی تاریخچه)."""
    chat = str(chat_id or "").strip()
    if not chat:
        return 0
    added = 0
    with _SENT_LOCK:
        data = _load_sent()
        entry = _chat_entry(data, chat)
        for row in entries or []:
            if not isinstance(row, dict):
                continue
            if _remember(
                entry,
                _clean(row.get("key")),
                row.get("artist"),
                row.get("title"),
                row.get("duration"),
                _clean(row.get("video")),
            ):
                added += 1
        entry["keys"] = entry["keys"][-_SENT_LIMIT:]
        entry["sigs"] = entry["sigs"][-_SENT_LIMIT:]
        entry["videos"] = entry["videos"][-_SENT_LIMIT:]
        entry["scanned"] = time.time()
        _save_sent(data)
    return added


def mark_scanned(chat_id: str) -> None:
    with _SENT_LOCK:
        data = _load_sent()
        _chat_entry(data, str(chat_id)).setdefault("scanned", 0)
        _chat_entry(data, str(chat_id))["scanned"] = time.time()
        _save_sent(data)


def needs_scan(chat_id: str, max_age: float = 86400) -> bool:
    if not chat_id:
        return False
    with _SENT_LOCK:
        scanned = float(_chat_entry(_load_sent(), str(chat_id)).get("scanned") or 0)
    return (time.time() - scanned) > max_age


def sent_stats(chat_id: str) -> dict:
    with _SENT_LOCK:
        entry = _chat_entry(_load_sent(), str(chat_id))
        return {
            "keys": len(entry["keys"]),
            "signatures": len(entry["sigs"]),
            "scanned": float(entry.get("scanned") or 0),
        }


def item_key(item: dict) -> str:
    """کلید پایدار یک آیتم؛ همان قالب کلید انتخاب و نتایج سرور."""
    return _item_key(item) if isinstance(item, dict) else ""


# ------------------------------------------------------------------ queue
# صف ارسال تکه‌ای روی دیسک می‌ماند تا با ری‌استارت سرور یا بستن برنامه،
# بدانیم کدام آهنگ‌ها رفتند و کدام‌ها مانده‌اند.
QUEUE_FILE = "music_queue.json"


def _queue_path():
    return states_dir() / QUEUE_FILE


def load_queue() -> dict | None:
    path = _queue_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("chunks"), list):
        return None
    return data


def save_queue(data: dict) -> dict:
    if not isinstance(data, dict):
        raise MusicError("ساختار صف ارسال معتبر نیست.")
    payload = dict(data)
    payload["version"] = 1
    payload["updated"] = time.time()
    path = _queue_path()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return payload


def clear_queue() -> None:
    path = _queue_path()
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise MusicError(f"پاک کردن صف ارسال ناموفق بود: {exc}") from exc


def skip_duplicates_enabled(config: dict | None) -> bool:
    return bool(((config or {}).get("music") or {}).get("skip_duplicates", True))
