"""Crewler remote worker — دانلود از YouTube Music و ارسال با Bot API.

این سرویس روی یک سرور همیشه‌روشن (Render/VPS) اجرا می‌شود. برنامهٔ ویندوز
فقط انتخاب آهنگ‌ها را به این API می‌فرستد؛ توکن ربات و دانلود فایل‌ها
هرگز روی کامپیوتر کاربر قرار نمی‌گیرند.

متغیرهای محیطی:
    CREWLER_BOTS        فهرست چند ربات: JSON یا خط‌های ``id|label|token`` (اختیاری)
    CREWLER_DEFAULT_BOT شناسهٔ ربات پیش‌فرض وقتی چند ربات تنظیم شده‌اند (اختیاری)
    CREWLER_BOT_TOKEN   توکن یک ربات (حالت تک‌ربات/سازگاری با نسخهٔ قبل)
    CREWLER_BOT_LABEL   نام نمایشی ربات تک‌نفره (اختیاری)
    CREWLER_ALLOW_CLIENT_TOKENS  اجازهٔ دریافت توکن از برنامه برای هر کار (پیش‌فرض خاموش)
    CREWLER_API_KEY     کلید دسترسی به این API (الزامی)
    CREWLER_COOKIES_B64 کوکی‌های یوتیوب به‌صورت Base64 (اختیاری)
    CREWLER_PROXY       پروکسی yt-dlp مثلاً http://127.0.0.1:8080 (اختیاری)
    CREWLER_MAX_ITEMS   حداکثر تعداد آهنگ در هر کار (پیش‌فرض ۳۰۰)
    CREWLER_ITEM_DELAY  مکث بین آهنگ‌ها برای کاهش خطر محدودیت یوتیوب/تلگرام (ثانیه، پیش‌فرض ۲)
    STREAMFLIX_BASE_URL آدرس StreamFlix برای Canvas (مثلاً https://app.zalzalac.com)
    STREAMFLIX_CANVAS_API_KEY کلید API ادمین/Canvas در StreamFlix
    CREWLER_CANVAS_SECONDS طول کلیپ Canvas (پیش‌فرض ۶ ثانیه)
    CREWLER_CANVAS_SIZE اندازهٔ مربعی خروجی Canvas (پیش‌فرض ۶۴۰)
    PORT                پورت سرویس (پیش‌فرض ۷۸۶۰)
"""

from __future__ import annotations

import base64
import hmac
import importlib.util
import json
import logging
import os
import queue
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import requests
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

VERSION = "1.6.7"


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(os.environ.get(name, "") or default))
    except (TypeError, ValueError):
        return default


MAX_ITEMS = max(1, int(os.environ.get("CREWLER_MAX_ITEMS", "300") or 300))
ITEM_DELAY = _env_float("CREWLER_ITEM_DELAY", 2.0)
YT_BLOCK_LIMIT = max(1, int(os.environ.get("CREWLER_YT_BLOCK_LIMIT", "3") or 3))
API_KEY = os.environ.get("CREWLER_API_KEY", "").strip()
PROXY = os.environ.get("CREWLER_PROXY", "").strip()
STREAMFLIX_BASE_URL = os.environ.get("STREAMFLIX_BASE_URL", "").strip().rstrip("/")
STREAMFLIX_CANVAS_API_KEY = os.environ.get("STREAMFLIX_CANVAS_API_KEY", "").strip()
CANVAS_SECONDS = max(3.0, min(15.0, _env_float("CREWLER_CANVAS_SECONDS", 6.0)))
CANVAS_SIZE = max(240, min(1080, int(os.environ.get("CREWLER_CANVAS_SIZE", "640") or 640)))
BOT_API = "https://api.telegram.org/bot{token}/{method}"
INSTANCE = uuid.uuid4().hex[:8]
STARTED_AT = time.time()
ALLOW_CLIENT_TOKENS = os.environ.get(
    "CREWLER_ALLOW_CLIENT_TOKENS", ""
).strip().lower() in ("1", "true", "yes", "on")
TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{20,}$")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
LOG = logging.getLogger("crewler.worker")


def _parse_bots() -> list[dict]:
    """فهرست ربات‌ها را از CREWLER_BOTS می‌خواند.

    دو قالب پشتیبانی می‌شود: JSON مثل
    ``[{"id":"main","label":"MSL","token":"123:ABC"}]`` یا خط‌های ساده
    ``main|MSL|123:ABC``. اگر CREWLER_BOTS خالی/نامعتبر باشد، توکن قدیمی
    ``CREWLER_BOT_TOKEN`` به‌عنوان تنها ربات (main) استفاده می‌شود.
    """
    rows: list = []
    raw = os.environ.get("CREWLER_BOTS", "").strip()
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            data = data.get("bots")
        if isinstance(data, list):
            rows = data
        else:
            for line in raw.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = [part.strip() for part in line.split("|")]
                if len(parts) >= 2:
                    rows.append(
                        {
                            "id": parts[0],
                            "label": parts[1],
                            "token": "|".join(parts[2:]),
                        }
                    )
    bots: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(rows):
        if not isinstance(item, dict):
            continue
        token = str(item.get("token") or "").strip()
        if not token:
            continue
        bot_id = re.sub(r"[^A-Za-z0-9_-]+", "", str(item.get("id") or "")) or f"bot{index + 1}"
        if bot_id in seen:
            LOG.warning("bot id تکراری %s نادیده گرفته شد", bot_id)
            continue
        seen.add(bot_id)
        label = str(item.get("label") or "").strip() or bot_id
        bots.append({"id": bot_id, "label": label[:48], "token": token})
    if not bots:
        legacy = os.environ.get("CREWLER_BOT_TOKEN", "").strip()
        if legacy:
            label = os.environ.get("CREWLER_BOT_LABEL", "").strip() or "بات اصلی"
            bots.append({"id": "main", "label": label, "token": legacy})
    return bots


BOTS = _parse_bots()
DEFAULT_BOT_ID = os.environ.get("CREWLER_DEFAULT_BOT", "").strip()
if DEFAULT_BOT_ID not in {bot["id"] for bot in BOTS}:
    DEFAULT_BOT_ID = BOTS[0]["id"] if BOTS else ""

_BOT_CACHE: dict[str, tuple[float, dict]] = {}
_BOT_LOCK = threading.Lock()


def _get_bot(bot_id: str = "") -> dict | None:
    """ربات انتخاب‌شده یا ربات پیش‌فرض سرور را برمی‌گرداند."""
    wanted = str(bot_id or "").strip() or DEFAULT_BOT_ID
    for bot in BOTS:
        if bot["id"] == wanted:
            return bot
    return None


def _clean_token(value) -> str:
    return str(value or "").strip()[:200]


def _client_token_allowed() -> bool:
    return bool(ALLOW_CLIENT_TOKENS)


def _check_client_token(token: str) -> str:
    """اعتبارسنجی توکن ارسالی برنامه؛ بدون هیچ لاگ یا ذخیره‌سازی."""
    value = _clean_token(token)
    if not value:
        return ""
    if not _client_token_allowed():
        raise HTTPException(
            status_code=403,
            detail="ارسال توکن از برنامه روی این سرور فعال نیست (CREWLER_ALLOW_CLIENT_TOKENS).",
        )
    if not TOKEN_RE.match(value):
        raise HTTPException(status_code=400, detail="قالب توکن ربات نامعتبر است.")
    return value


def _bot_me(bot: dict, ttl: float = 600.0, cache: bool = True) -> dict:
    """getMe با کش کوتاه؛ توکن هرگز در پاسخ قرار نمی‌گیرد."""
    now = time.time()
    if cache:
        with _BOT_LOCK:
            cached = _BOT_CACHE.get(bot["id"])
        if cached and now - cached[0] < ttl:
            return cached[1]
    try:
        payload = requests.get(
            BOT_API.format(token=bot["token"], method="getMe"),
            timeout=15,
        ).json()
    except (requests.RequestException, ValueError):
        payload = {}
    if payload.get("ok"):
        result = payload.get("result") or {}
        info = {
            "username": result.get("username") or "",
            "name": result.get("first_name") or "",
            "telegram_id": result.get("id"),
        }
    else:
        info = {"error": str(payload.get("description") or "ارتباط با Telegram برقرار نشد یا توکن ربات معتبر نیست.")[:200]}
    if cache:
        with _BOT_LOCK:
            _BOT_CACHE[bot["id"]] = (now, info)
    return info


def _resolve_bot(bot_id: str = "") -> dict | None:
    return _get_bot(bot_id)


def _load_worker():
    candidates = [
        Path(__file__).with_name("worker.py"),
        Path(__file__).resolve().parent.parent / "worker" / "worker.py",
    ]
    for path in candidates:
        if not path.exists():
            continue
        spec = importlib.util.spec_from_file_location("crewler_worker_core", path)
        if not spec or not spec.loader:
            continue
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    return None


WORKER = _load_worker()
PROCESSOR = WORKER.process_item if WORKER else None
CANVAS_PROCESSOR = getattr(WORKER, "process_canvas_item", None) if WORKER else None


def _load_music():
    path = Path(__file__).with_name("musiclib.py")
    if not path.exists():
        return None
    try:
        spec = importlib.util.spec_from_file_location("crewler_music_lib", path)
        if not spec or not spec.loader:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:  # noqa: BLE001
        LOG.exception("بارگذاری کتابخانهٔ موسیقی ناموفق بود")
        return None


MUSIC = _load_music()


def _cookies_file() -> str:
    raw = os.environ.get("CREWLER_COOKIES", "")
    encoded = os.environ.get("CREWLER_COOKIES_B64", "")
    if encoded and not raw:
        try:
            raw = base64.b64decode(encoded).decode("utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            LOG.warning("CREWLER_COOKIES_B64 قابل خواندن نیست: %s", type(exc).__name__)
            return ""
    if not raw.strip():
        return ""
    path = Path(tempfile.gettempdir()) / "crewler_cookies.txt"
    try:
        path.write_text(raw, encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError as exc:
        LOG.warning("نوشتن فایل کوکی ناموفق بود: %s", exc)
        return ""
    return str(path)


COOKIES_PATH = _cookies_file()


def _parse_youtube_cookies(raw: str) -> list[dict]:
    """اعتبارسنجی سبک فایل Netscape برای کوکی یوتیوب."""
    cookies: list[dict] = []
    for line in str(raw or "").splitlines():
        line = line.rstrip("\r")
        if not line.strip():
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, name, value = parts[0], parts[5], parts[6]
        if not domain.lower().lstrip(".").endswith("youtube.com"):
            continue
        if not name:
            continue
        cookies.append({"domain": domain, "name": name, "value": value})
    return cookies


def _verify_youtube_cookies(cookies: list[dict], attempts: int = 2) -> bool | None:
    """بررسی آنلاین نشست ورود یوتیوب از IP همین سرور (بدون افشای مقدار کوکی)."""
    jar = "; ".join(
        f"{cookie['name']}={cookie['value']}"
        for cookie in cookies
        if cookie.get("name") and cookie.get("value")
    )
    if not jar:
        return False
    headers = {
        "Cookie": jar,
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    attempts = max(1, int(attempts or 1))
    for attempt in range(1, attempts + 1):
        try:
            response = requests.get(
                "https://www.youtube.com/feed/you",
                headers=headers,
                timeout=20,
            )
            return '"LOGGED_IN":true' in (response.text or "").replace(" ", "")
        except requests.RequestException:
            if attempt < attempts:
                time.sleep(1.5)
    return None


def _store_cookies(raw: str) -> int:
    """نوشتن اتمیک کوکی روی دیسک و فعال کردن آن برای کارهای بعدی."""
    global COOKIES_PATH
    cookies = _parse_youtube_cookies(raw)
    names = {cookie["name"] for cookie in cookies}
    if not cookies or not (names & {"SID", "__Secure-1PSID", "__Secure-3PSID", "LOGIN_INFO"}):
        raise HTTPException(status_code=400, detail="فایل کوکی، نشست ورود یوتیوب معتبر نداشت.")
    online = _verify_youtube_cookies(cookies)
    if online is False:
        raise HTTPException(
            status_code=400,
            detail=(
                "یوتیوب این کوکی را از IP سرور نپذیرفت (نشست ورود معتبر نیست یا کوکی منقضی/ناقص است). "
                "در مرورگر با حساب گوگل وارد youtube.com شوید و خروجی کامل (شامل کوکی‌های HttpOnly) بگیرید."
            ),
        )
    if online is None:
        raise HTTPException(
            status_code=502,
            detail="بررسی آنلاین کوکی از سرور ممکن نشد؛ چند لحظه بعد دوباره تلاش کنید.",
        )
    path = Path(tempfile.gettempdir()) / "crewler_cookies.txt"
    tmp = path.with_name(f"crewler_cookies_{INSTANCE}.tmp")
    try:
        text = raw if raw.endswith(("\n", "\r")) else raw + "\n"
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        LOG.warning("نوشتن فایل کوکی آپلودشده ناموفق بود: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="ذخیرهٔ کوکی روی سرور ناموفق بود.") from exc
    with LOCK:
        COOKIES_PATH = str(path)
    LOG.info("youtube cookies updated via API: %s cookies", len(cookies))
    return len(cookies)


def _auth(x_api_key: str) -> None:
    if not API_KEY:
        raise HTTPException(status_code=503, detail="CREWLER_API_KEY روی سرور تنظیم نشده است.")
    try:
        valid = bool(x_api_key) and hmac.compare_digest(str(x_api_key), API_KEY)
    except TypeError:
        valid = False
    if not valid:
        raise HTTPException(status_code=401, detail="کلید API نامعتبر است.")


def _redact(value, extra=()) -> str:
    """حذف توکن ربات‌ها (سروری و موقتِ کار) از متن خطاها."""
    text = str(value or "")
    secrets = [bot.get("token") or "" for bot in BOTS]
    if STREAMFLIX_CANVAS_API_KEY:
        secrets.append(STREAMFLIX_CANVAS_API_KEY)
    if isinstance(extra, str):
        secrets.append(extra)
    else:
        secrets.extend(str(item or "") for item in extra)
    for token in secrets:
        if token and token in text:
            text = text.replace(token, "<bot-token>")
    return text[:800]


class CookieUploadRequest(BaseModel):
    cookies_b64: str = Field(default="", max_length=2_000_000)


class SelectionRequest(BaseModel):
    selection: dict | None = None
    items: list[dict] | None = None
    destination: dict | None = None
    bot_id: str = ""
    bot_token: str = ""
    job_key: str = ""
    limit: int = Field(default=0, ge=0, le=MAX_ITEMS)
    dry_run: bool = False


class CanvasJobRequest(BaseModel):
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    dry_run: bool = False
    job_key: str = ""
    include_failed: bool = False
    items: list[dict] | None = None


app = FastAPI(title="Crewler Worker", version=VERSION)
JOBS: dict[str, dict] = {}
# کلید idempotency هر تکه از سمت برنامه؛ ارسال دوبارهٔ همان تکه کار تکراری نمی‌سازد.
RECENT_KEYS: dict[str, str] = {}
LOCK = threading.RLock()
JOB_QUEUE: queue.Queue[str] = queue.Queue()


def _prepare(req: SelectionRequest) -> tuple[list[dict], dict, bool]:
    selection = req.selection if isinstance(req.selection, dict) else {}
    items = selection.get("items")
    if items is None:
        items = req.items or []
    items = [item for item in items if isinstance(item, dict)]
    if req.limit:
        items = items[: req.limit]
    if not items:
        raise HTTPException(status_code=400, detail="هیچ آهنگی در انتخاب وجود ندارد.")
    if len(items) > MAX_ITEMS:
        raise HTTPException(
            status_code=400,
            detail=f"حداکثر {MAX_ITEMS} آهنگ در هر کار مجاز است.",
        )

    destination = selection.get("destination")
    if not isinstance(destination, dict):
        destination = {}
    if isinstance(req.destination, dict):
        destination = {**destination, **req.destination}
    chat = str(destination.get("chat") or "").strip()
    if not chat:
        raise HTTPException(status_code=400, detail="کانال مقصد در انتخاب مشخص نیست.")
    destination = {
        "chat": chat,
        "title": str(destination.get("title") or chat),
        "bot_id": str(destination.get("bot_id") or "").strip(),
    }
    return items, destination, bool(req.dry_run)


def _compact_result(result: dict) -> dict:
    """فقط فیلدهایی که برنامه برای پیشرفت/ثبت تکراری لازم دارد."""
    if not isinstance(result, dict):
        result = {}
    match = result.get("match") if isinstance(result.get("match"), dict) else {}
    compact = {
        "key": str(result.get("key") or ""),
        "status": str(result.get("status") or ""),
        "title": str(result.get("title") or ""),
        "artist": str(result.get("artist") or ""),
        "duration": int(result.get("duration") or 0),
        "error": str(result.get("error") or "")[:300],
        "match": {"video_id": str(match.get("video_id") or "")} if match else {},
    }
    if result.get("message_id"):
        compact["message_id"] = result["message_id"]
    if result.get("item_id") is not None:
        compact["item_id"] = result.get("item_id")
    if result.get("canvas_url"):
        compact["canvas_url"] = str(result.get("canvas_url"))[:300]
    if result.get("size_bytes"):
        compact["size_bytes"] = int(result.get("size_bytes") or 0)
    if result.get("score"):
        compact["score"] = float(result.get("score") or 0)
    if result.get("error_kind"):
        compact["error_kind"] = str(result.get("error_kind"))
    return compact


def _public(job: dict) -> dict:
    public = {
        key: value
        for key, value in job.items()
        if not key.startswith("_") and key not in ("items", "results")
    }
    public["results"] = [_compact_result(row) for row in job.get("results") or []]
    return public


def _summary(results: list[dict]) -> dict:
    summary: dict[str, int] = {}
    for result in results:
        status = str(result.get("status") or "unknown")
        summary[status] = summary.get(status, 0) + 1
    return summary


def _set(job: dict, **values) -> None:
    with LOCK:
        job.update(values)


def _run_canvas_job(job: dict) -> None:
    """پردازش Canvas: خواندن صف از StreamFlix، برش کلیپ و آپلود مستقیم."""
    if CANVAS_PROCESSOR is None or not WORKER:
        _set(job, state="error", error="worker.py از Canvas پشتیبانی نمی‌کند.", finished=time.time())
        return
    if not STREAMFLIX_BASE_URL or not STREAMFLIX_CANVAS_API_KEY:
        _set(job, state="error", error="STREAMFLIX_BASE_URL یا STREAMFLIX_CANVAS_API_KEY تنظیم نشده است.", finished=time.time())
        return
    options = SimpleNamespace(
        proxy=PROXY,
        cookies=COOKIES_PATH,
        dry_run=bool(job.get("dry_run")),
        keep_files="",
        streamflix_base=STREAMFLIX_BASE_URL,
        streamflix_key=STREAMFLIX_CANVAS_API_KEY,
        canvas_duration=CANVAS_SECONDS,
        canvas_size=CANVAS_SIZE,
        canvas_status=str(job.get("canvas_status") or ""),
    )
    _set(job, state="running", started=time.time(), current=None)
    LOG.info("canvas job %s started: limit=%s offset=%s", job["id"], job.get("limit"), job.get("offset"))
    block_streak = 0
    try:
        items = [item for item in (job.get("items") or []) if isinstance(item, dict)]
        if not items:
            payload = WORKER.streamflix_canvas_pending(
                STREAMFLIX_BASE_URL, STREAMFLIX_CANVAS_API_KEY,
                job.get("limit", 20), job.get("offset", 0), bool(job.get("include_failed")),
            )
            items = [item for item in (payload.get("items") or []) if isinstance(item, dict)]
            with LOCK:
                job["items"] = items
                job["total"] = len(items)
        if not items:
            _set(job, state="done", finished=time.time(), current=None, summary={})
            LOG.info("canvas job %s done: nothing pending", job["id"])
            return
        for index, item in enumerate(items, start=1):
            if job["_cancel"].is_set():
                _set(job, state="cancelled", finished=time.time(), current=None)
                return
            _set(job, current={
                "index": index,
                "item_id": item.get("id"),
                "title": str(item.get("title") or ""),
                "artist": str(item.get("artist") or ""),
            })
            result = CANVAS_PROCESSOR(item, options)
            if not isinstance(result, dict):
                result = {"status": "error", "error": "پاسخ Canvas worker معتبر نبود."}
            elif result.get("error"):
                result["error"] = _redact(result["error"])
            with LOCK:
                job["results"].append(result)
                job["done"] = index
                job["summary"] = _summary(job["results"])
            LOG.info(
                "canvas job %s [%s/%s] %s: %s",
                job["id"], index, len(items),
                f"{item.get('artist', '')} - {item.get('title', '')}",
                result.get("status"),
            )
            fatal_kind = str(result.get("error_kind") or "")
            if fatal_kind == "rate_limited":
                _set(
                    job,
                    state="error",
                    error=str(result.get("error") or "دانلود Canvas به‌دلیل محدودیت یوتیوب متوقف شد."),
                    error_kind=fatal_kind,
                    finished=time.time(),
                    current=None,
                )
                return
            if fatal_kind == "bot_check":
                # A bot-check may be specific to one video; continue with the
                # next song and only stop after several consecutive blocks.
                block_streak += 1
                if block_streak >= YT_BLOCK_LIMIT:
                    _set(
                        job,
                        state="error",
                        error=(
                            f"یوتیوب {block_streak} ویدیوی Canvas پشت‌سرهم را نپذیرفت "
                            "(Sign in to confirm you're not a bot)؛ کوکی یوتیوب معتبر/کامل نیست. "
                            "از «سرور و ربات‌ها → کوکی یوتیوب سرور» کوکی تازه را آپلود کنید؛ "
                            "سپس کار Canvas جدید ثبت کنید."
                        ),
                        error_kind=fatal_kind,
                        finished=time.time(),
                        current=None,
                    )
                    LOG.warning("canvas job %s stopped: youtube %s x%s", job["id"], fatal_kind, block_streak)
                    return
                LOG.warning(
                    "canvas job %s item %s rejected by youtube (%s), trying next song (%s/%s)",
                    job["id"], index, fatal_kind, block_streak, YT_BLOCK_LIMIT,
                )
            else:
                block_streak = 0
            if ITEM_DELAY and index < len(items):
                deadline = time.time() + ITEM_DELAY
                while time.time() < deadline:
                    if job["_cancel"].is_set():
                        break
                    time.sleep(min(0.5, max(0.0, deadline - time.time())))
        _set(job, state="done", finished=time.time(), current=None)
        LOG.info("canvas job %s done: %s", job["id"], job["summary"])
    except Exception as exc:  # noqa: BLE001
        LOG.error("canvas job %s failed: %s: %s", job["id"], type(exc).__name__, _redact(exc))
        _set(job, state="error", error=_redact(exc), finished=time.time(), current=None)


def _run_job(job: dict) -> None:
    if job.get("kind") == "canvas":
        _run_canvas_job(job)
        return
    items = job["items"]
    chat_id = job["destination"]["chat"]
    dry_run = job["dry_run"]
    token = str(job.get("_token") or "")
    if not token:
        bot = _resolve_bot(job.get("bot_id") or "")
        token = str((bot or {}).get("token") or "")
    if PROCESSOR is None:
        _set(job, state="error", error="worker.py روی سرور پیدا نشد.", finished=time.time())
        return
    if not token and not dry_run:
        _set(
            job,
            state="error",
            error="ربات انتخاب‌شده روی سرور تنظیم نشده یا توکن آن خالی است.",
            finished=time.time(),
        )
        return

    options = SimpleNamespace(
        proxy=PROXY,
        cookies=COOKIES_PATH,
        dry_run=dry_run,
        keep_files="",
    )
    _set(job, state="running", started=time.time(), current=None)
    LOG.info(
        "job %s started: %s items, chat=%s, bot=%s (%s)",
        job["id"], len(items), chat_id,
        job.get("bot_id") or "-", job.get("bot_source") or "server",
    )
    block_streak = 0
    try:
        for index, item in enumerate(items, start=1):
            if job["_cancel"].is_set():
                _set(job, state="cancelled", finished=time.time(), current=None)
                LOG.info("job %s cancelled", job["id"])
                return
            _set(job, current={
                "index": index,
                "title": str(item.get("title") or ""),
                "artist": str(item.get("artist") or ""),
            })
            result = PROCESSOR(item, token, chat_id, options)
            if not isinstance(result, dict):
                result = {"status": "error", "error": "پاسخ worker معتبر نبود."}
            elif result.get("error"):
                result["error"] = _redact(result["error"], token)
            with LOCK:
                job["results"].append(result)
                job["done"] = index
                job["summary"] = _summary(job["results"])
            LOG.info(
                "job %s [%s/%s] %s: %s",
                job["id"], index, len(items),
                f"{item.get('artist', '')} - {item.get('title', '')}",
                result.get("status"),
            )
            fatal_kind = str(result.get("error_kind") or "")
            if fatal_kind == "rate_limited":
                message = str(
                    result.get("error")
                    or "دانلود روی سرور به‌دلیل محدودیت یوتیوب متوقف شد."
                )
                _set(
                    job,
                    state="error",
                    error=message,
                    error_kind=fatal_kind,
                    finished=time.time(),
                    current=None,
                )
                LOG.warning("job %s stopped: youtube %s", job["id"], fatal_kind)
                return
            if fatal_kind == "bot_check":
                # A bot-check can be specific to one video; keep going with the
                # next songs and only stop after several consecutive blocks.
                block_streak += 1
                if block_streak >= YT_BLOCK_LIMIT:
                    message = (
                        f"یوتیوب {block_streak} آهنگ پشت‌سرهم را نپذیرفت (Sign in to confirm you're not a bot)؛ "
                        "کوکی یوتیوب معتبر/کامل نیست یا منقضی شده است. از «سرور و ربات‌ها → کوکی یوتیوب سرور» "
                        "فایل کوکی تازه و کامل (شامل کوکی‌های HttpOnly) را آپلود کنید؛ سپس «ادامهٔ صف» را بزنید."
                    )
                    _set(
                        job,
                        state="error",
                        error=message,
                        error_kind=fatal_kind,
                        finished=time.time(),
                        current=None,
                    )
                    LOG.warning("job %s stopped: youtube %s x%s", job["id"], fatal_kind, block_streak)
                    return
                LOG.warning(
                    "job %s item %s rejected by youtube (%s), trying next song (%s/%s)",
                    job["id"], index, fatal_kind, block_streak, YT_BLOCK_LIMIT,
                )
            else:
                block_streak = 0
            if result.get("status") == "uploaded":
                time.sleep(1.2)
            if ITEM_DELAY and index < len(items):
                deadline = time.time() + ITEM_DELAY
                while time.time() < deadline:
                    if job["_cancel"].is_set():
                        break
                    time.sleep(min(0.5, max(0.0, deadline - time.time())))
        _set(job, state="done", finished=time.time(), current=None)
        LOG.info("job %s done: %s", job["id"], job["summary"])
    except Exception as exc:  # noqa: BLE001
        LOG.error("job %s failed: %s: %s", job["id"], type(exc).__name__, _redact(exc, token))
        _set(job, state="error", error=_redact(exc, token), finished=time.time(), current=None)


def _queue_loop() -> None:
    while True:
        job_id = JOB_QUEUE.get()
        try:
            with LOCK:
                job = JOBS.get(job_id)
            if not job:
                continue
            if job["state"] == "cancelled" or job["_cancel"].is_set():
                _set(job, state="cancelled", finished=time.time())
                continue
            _run_job(job)
        except Exception as exc:  # noqa: BLE001
            LOG.error("queue failed on job %s: %s: %s", job_id, type(exc).__name__, _redact(exc))
            with LOCK:
                failed = JOBS.get(job_id)
            if failed:
                _set(
                    failed,
                    state="error",
                    error=_redact(exc),
                    finished=time.time(),
                    current=None,
                )
        finally:
            with LOCK:
                finished_job = JOBS.get(job_id)
                if finished_job:
                    # توکن موقت کار بعد از پایان از حافظه پاک می‌شود.
                    finished_job.pop("_token", None)
            JOB_QUEUE.task_done()


threading.Thread(target=_queue_loop, name="crewler-worker-queue", daemon=True).start()


@app.get("/")
def root():
    return {"ok": True, "service": "crewler-worker", "version": VERSION, "docs": "/docs"}


@app.get("/health")
def health():
    with LOCK:
        running = next(
            (job["id"] for job in JOBS.values() if job.get("state") == "running"),
            None,
        )
        total_jobs = len(JOBS)
    return {
        "ok": True,
        "service": "crewler-worker",
        "version": VERSION,
        "instance": INSTANCE,
        "uptime": round(time.time() - STARTED_AT, 1),
        "ready": bool(API_KEY and (BOTS or ALLOW_CLIENT_TOKENS) and PROCESSOR is not None),
        "bot_configured": bool(BOTS),
        "bots": len(BOTS),
        "default_bot": DEFAULT_BOT_ID,
        "client_tokens": ALLOW_CLIENT_TOKENS,
        "api_key_configured": bool(API_KEY),
        "cookies": bool(COOKIES_PATH),
        "music": bool(MUSIC),
        "canvas": bool(CANVAS_PROCESSOR and STREAMFLIX_BASE_URL and STREAMFLIX_CANVAS_API_KEY),
        "queue": JOB_QUEUE.qsize(),
        "running": running,
        "jobs": total_jobs,
    }


@app.post("/cookies")
def upload_cookies(
    payload: CookieUploadRequest,
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    """دریافت کوکی یوتیوب جدید از برنامه (فقط با کلید API سرور)."""
    _auth(x_api_key)
    encoded = str(payload.cookies_b64 or "").strip()
    if not encoded:
        raise HTTPException(status_code=400, detail="کوکی ارسال نشد.")
    try:
        raw = base64.b64decode(encoded.encode("ascii"), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="کوکی Base64 معتبر نبود.") from None
    if len(raw) > 1_500_000:
        raise HTTPException(status_code=400, detail="حجم فایل کوکی بیش از حد مجاز است.")
    count = _store_cookies(raw)
    return {
        "ok": True,
        "cookies": count,
        "logged_in": True,
        "version": VERSION,
        "instance": INSTANCE,
    }


@app.get("/diag/youtube")
def diag_youtube(
    x_api_key: str = Header(default="", alias="X-API-Key"),
    video_id: str = "dQw4w9WgXcQ",
    clients: str = "",
    download: int = 0,
):
    """آزمایش دانلود از یوتیوب با هر کلاینت yt-dlp برای تشخیص بلاک‌شدن IP سرور.

    فقط نتیجهٔ کوتاه هر کلاینت برمی‌گردد؛ مقدار کوکی هرگز در پاسخ نیست.
    """
    _auth(x_api_key)
    if PROCESSOR is None or WORKER is None:
        raise HTTPException(status_code=503, detail="worker.py روی سرور پیدا نشد.")
    try:
        import yt_dlp
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="yt-dlp روی سرور نصب نیست.") from None
    vid = re.sub(r"[^A-Za-z0-9_-]", "", str(video_id or ""))[:20] or "dQw4w9WgXcQ"
    if clients.strip():
        names = [part.strip() for part in clients.split(",") if part.strip()]
    else:
        names = list(getattr(WORKER, "DEFAULT_CLIENTS", ()))
    classify = getattr(WORKER, "classify_download_error", lambda text: "")
    url = f"https://music.youtube.com/watch?v={vid}"
    rows: list[dict] = []
    for client in names:
        options = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": 20,
            "retries": 0,
            "extractor_retries": 0,
        }
        if PROXY:
            options["proxy"] = PROXY
        if COOKIES_PATH:
            options["cookiefile"] = COOKIES_PATH
        if client and client != "default":
            options["extractor_args"] = {"youtube": {"player_client": [client]}}
        started = time.time()
        row: dict = {"client": client, "ok": False, "seconds": 0.0}
        try:
            if download:
                with tempfile.TemporaryDirectory(prefix="crewler_diag_") as tmp:
                    options.pop("skip_download", None)
                    options.update(
                        format="bestaudio/best",
                        outtmpl=str(Path(tmp) / "%(id)s.%(ext)s"),
                        download=True,
                        noplaylist=True,
                        prefer_ffmpeg=True,
                    )
                    with yt_dlp.YoutubeDL(options) as ydl:
                        info = ydl.extract_info(url, download=True)
                    files = [p for p in Path(tmp).iterdir() if p.is_file()]
                    size = sum(p.stat().st_size for p in files)
                    row.update(
                        ok=bool(files) and size > 0,
                        files=len(files),
                        bytes=size,
                        title=str((info or {}).get("title") or "")[:80],
                    )
            else:
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(url, download=False)
                formats = info.get("formats") if isinstance(info, dict) else None
                row.update(
                    ok=bool(formats),
                    formats=len(formats or []),
                    title=str((info or {}).get("title") or "")[:80],
                )
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            row.update(
                ok=False,
                error_kind=classify(text),
                error=_redact(text.replace("\n", " ")[:200]),
            )
        row["seconds"] = round(time.time() - started, 1)
        rows.append(row)
    return {
        "ok": True,
        "version": VERSION,
        "instance": INSTANCE,
        "video_id": vid,
        "cookies": bool(COOKIES_PATH),
        "proxy": bool(PROXY),
        "yt_dlp": str(getattr(yt_dlp, "version", None).__version__ if getattr(yt_dlp, "version", None) else ""),
        "any_ok": any(row.get("ok") for row in rows),
        "results": rows,
    }


@app.get("/music/status")
def music_status(x_api_key: str = Header(default="", alias="X-API-Key")):
    """وضعیت سرویس‌های موسیقی روی سرور (برای پروکسی متادیتا)."""
    _auth(x_api_key)
    if not MUSIC:
        raise HTTPException(status_code=503, detail="کتابخانهٔ موسیقی روی سرور نصب نیست.")
    return MUSIC.status({})


@app.get("/music/feed")
def music_feed(
    name: str = "",
    country: str = "us",
    limit: int = 25,
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    _auth(x_api_key)
    if not MUSIC:
        raise HTTPException(status_code=503, detail="کتابخانهٔ موسیقی روی سرور نصب نیست.")
    return MUSIC.list_feed(name, country or "us", max(1, min(int(limit or 25), 50)))


@app.get("/music/search")
def music_search(
    provider: str = "",
    q: str = "",
    country: str = "us",
    limit: int = 0,
    mode: str = "all",
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    _auth(x_api_key)
    if not MUSIC:
        raise HTTPException(status_code=503, detail="کتابخانهٔ موسیقی روی سرور نصب نیست.")
    # صفر یعنی همهٔ نتایج موجود؛ سقف در خود کتابخانهٔ موسیقی اعمال می‌شود.
    normalized = 0 if int(limit or 0) <= 0 else min(int(limit), 1000)
    return MUSIC.search(provider, q, country or "us", normalized, None, mode or "all")


@app.get("/music/expand")
def music_expand(
    provider: str = "",
    kind: str = "",
    id: str = "",
    country: str = "us",
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    _auth(x_api_key)
    if not MUSIC:
        raise HTTPException(status_code=503, detail="کتابخانهٔ موسیقی روی سرور نصب نیست.")
    return MUSIC.expand(provider, kind, id, country or "us")


@app.get("/music/cover")
def music_cover(
    url: str = "",
    size: int = 320,
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    _auth(x_api_key)
    if not MUSIC:
        raise HTTPException(status_code=503, detail="کتابخانهٔ موسیقی روی سرور نصب نیست.")
    try:
        data_url = MUSIC.cover_data_url(url, max(64, min(int(size or 320), 640)))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)[:200]) from exc
    if not data_url:
        raise HTTPException(status_code=404, detail="کاور در دسترس نیست.")
    return {"ok": True, "data_url": data_url}


@app.get("/bots")
def list_bots(x_api_key: str = Header(default="", alias="X-API-Key")):
    """فهرست ربات‌های تنظیم‌شده روی سرور؛ بدون توکن."""
    _auth(x_api_key)
    rows = []
    for bot in BOTS:
        info = _bot_me(bot)
        row = {"id": bot["id"], "label": bot["label"]}
        row.update({key: value for key, value in info.items() if value})
        rows.append(row)
    return {"ok": True, "bots": rows, "default": DEFAULT_BOT_ID}


@app.get("/bot")
def bot_info(
    x_api_key: str = Header(default="", alias="X-API-Key"),
    x_bot_token: str = Header(default="", alias="X-Bot-Token"),
    chat_id: str = "",
    bot_id: str = "",
):
    _auth(x_api_key)
    client_token = _check_client_token(x_bot_token)
    if client_token:
        # توکن فقط برای همین درخواست استفاده می‌شود؛ نه کش می‌شود نه ذخیره.
        bot = {
            "id": str(bot_id or "")[:48],
            "label": "",
            "token": client_token,
        }
    else:
        bot = _resolve_bot(bot_id)
        if not bot:
            raise HTTPException(
                status_code=503,
                detail="ربات انتخاب‌شده روی سرور تنظیم نشده است.",
            )
    token = bot["token"]
    info = _bot_me(bot, cache=not client_token)
    if info.get("error"):
        raise HTTPException(status_code=502, detail=_redact(info["error"], token))
    result = {
        "id": info.get("telegram_id"),
        "username": info.get("username") or "",
        "name": info.get("name") or "",
    }
    response = {
        "ok": True,
        "bot_id": bot["id"],
        "bot_label": bot["label"],
        "bot_source": "app" if client_token else "server",
        "id": result.get("id"),
        "username": result.get("username"),
        "name": result.get("name"),
    }
    chat_id = str(chat_id or "").strip()
    if chat_id:
        try:
            member = requests.get(
                BOT_API.format(token=token, method="getChatMember"),
                params={"chat_id": chat_id, "user_id": result.get("id")},
                timeout=20,
            ).json()
        except (requests.RequestException, ValueError) as exc:
            response["chat_error"] = f"بررسی دسترسی کانال ناموفق بود: {_redact(exc, token)}"
            return response
        if member.get("ok"):
            status = (member.get("result") or {}).get("status")
            response["chat_status"] = status
            response["chat_admin"] = status in ("administrator", "creator")
        else:
            response["chat_error"] = str(member.get("description") or "کانال پیدا نشد.")
    return response


@app.post("/jobs", status_code=202)
def create_job(
    req: SelectionRequest,
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    _auth(x_api_key)
    if PROCESSOR is None:
        raise HTTPException(status_code=503, detail="worker.py روی سرور پیدا نشد.")
    job_key = str(req.job_key or "").strip()[:120]
    if job_key:
        with LOCK:
            existing = None
            existing_id = RECENT_KEYS.get(job_key)
            if existing_id:
                existing = JOBS.get(existing_id)
            if existing is None:
                existing = next(
                    (job for job in JOBS.values() if job.get("job_key") == job_key),
                    None,
                )
        if existing:
            return {
                "ok": True,
                "job_id": existing["id"],
                "state": existing["state"],
                "total": existing["total"],
                "resumed": True,
            }
    items, destination, dry_run = _prepare(req)
    requested_bot = str(req.bot_id or destination.get("bot_id") or "").strip()
    client_token = _check_client_token(req.bot_token)
    if client_token:
        # توکن برنامه فقط در حافظهٔ همان کار می‌ماند و در پاسخ/لاگ دیده نمی‌شود.
        bot = {
            "id": requested_bot or "app-bot",
            "label": "ربات برنامه",
            "token": client_token,
        }
    else:
        bot = _resolve_bot(requested_bot)
        if bot is None:
            if requested_bot:
                raise HTTPException(
                    status_code=400,
                    detail=f"ربات «{requested_bot}» روی سرور تنظیم نشده است.",
                )
            if not dry_run:
                raise HTTPException(
                    status_code=503,
                    detail="هیچ رباتی روی سرور تنظیم نشده است (CREWLER_BOTS یا CREWLER_BOT_TOKEN).",
                )
            bot = {"id": "", "label": "", "token": ""}
    destination["bot_id"] = bot["id"]
    if not dry_run and not bot.get("token"):
        raise HTTPException(status_code=503, detail="توکن ربات انتخاب‌شده خالی است.")

    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "state": "queued",
        "created": time.time(),
        "started": None,
        "finished": None,
        "total": len(items),
        "done": 0,
        "destination": destination,
        "bot_id": bot["id"],
        "bot_label": bot["label"],
        "bot_source": "app" if client_token else "server",
        "job_key": job_key,
        "dry_run": dry_run,
        "current": None,
        "results": [],
        "summary": {},
        "error": "",
        "error_kind": "",
        "items": items,
        "_cancel": threading.Event(),
        "_token": client_token,
    }
    with LOCK:
        JOBS[job_id] = job
        if job_key:
            RECENT_KEYS[job_key] = job_id
            while len(RECENT_KEYS) > 300:
                RECENT_KEYS.pop(next(iter(RECENT_KEYS)))
        finished = [
            key for key, value in JOBS.items()
            if value.get("state") not in ("queued", "running")
        ]
        for key in sorted(finished, key=lambda item: JOBS[item]["created"])[:-30]:
            JOBS.pop(key, None)
            for recent_key, recent_id in list(RECENT_KEYS.items()):
                if recent_id == key:
                    RECENT_KEYS.pop(recent_key, None)
    JOB_QUEUE.put(job_id)
    LOG.info("job %s queued: %s items", job_id, len(items))
    return {"ok": True, "job_id": job_id, "state": "queued", "total": len(items)}


@app.post("/canvas/jobs", status_code=202)
def create_canvas_job(
    req: CanvasJobRequest,
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    """ثبت کار Canvas: صف آهنگ‌های بدون Canvas را از StreamFlix می‌خواند و کلیپ می‌سازد."""
    _auth(x_api_key)
    if CANVAS_PROCESSOR is None:
        raise HTTPException(status_code=503, detail="worker.py روی سرور از Canvas پشتیبانی نمی‌کند.")
    if not STREAMFLIX_BASE_URL or not STREAMFLIX_CANVAS_API_KEY:
        raise HTTPException(status_code=503, detail="STREAMFLIX_BASE_URL یا STREAMFLIX_CANVAS_API_KEY تنظیم نشده است.")
    job_key = str(req.job_key or "").strip()[:120]
    if job_key:
        with LOCK:
            existing_id = RECENT_KEYS.get(job_key)
            existing = JOBS.get(existing_id) if existing_id else None
            if existing is None:
                existing = next((job for job in JOBS.values() if job.get("job_key") == job_key), None)
        if existing:
            return {"ok": True, "job_id": existing["id"], "state": existing["state"],
                    "total": existing.get("total", 0), "resumed": True}
    job_id = uuid.uuid4().hex[:12]
    items = [item for item in (req.items or []) if isinstance(item, dict)]
    job = {
        "id": job_id,
        "kind": "canvas",
        "state": "queued",
        "created": time.time(),
        "started": None,
        "finished": None,
        "total": len(items),
        "done": 0,
        "destination": {},
        "bot_id": "",
        "bot_label": "",
        "bot_source": "",
        "job_key": job_key,
        "dry_run": bool(req.dry_run),
        "limit": int(req.limit),
        "offset": int(req.offset),
        "include_failed": bool(req.include_failed),
        "canvas_status": "",
        "current": None,
        "results": [],
        "summary": {},
        "error": "",
        "error_kind": "",
        "items": items,
        "_cancel": threading.Event(),
        "_token": "",
    }
    with LOCK:
        JOBS[job_id] = job
        if job_key:
            RECENT_KEYS[job_key] = job_id
            while len(RECENT_KEYS) > 300:
                RECENT_KEYS.pop(next(iter(RECENT_KEYS)))
    JOB_QUEUE.put(job_id)
    LOG.info("canvas job %s queued: limit=%s offset=%s", job_id, req.limit, req.offset)
    return {"ok": True, "job_id": job_id, "state": "queued", "total": len(items)}


@app.get("/canvas/status")
def canvas_status(
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    """وضعیت Canvas برای برنامه: تنظیمات سرور، آمار StreamFlix و صف فعلی."""
    _auth(x_api_key)
    configured = bool(STREAMFLIX_BASE_URL and STREAMFLIX_CANVAS_API_KEY and WORKER and CANVAS_PROCESSOR)
    result: dict = {
        "ok": True,
        "version": VERSION,
        "instance": INSTANCE,
        "configured": configured,
        "base": STREAMFLIX_BASE_URL if STREAMFLIX_BASE_URL else "",
        "seconds": CANVAS_SECONDS,
        "size": CANVAS_SIZE,
        "pending": None,
        "pending_preview": [],
        "stats": {},
        "pending_error": "",
        "stats_error": "",
    }
    if not configured:
        missing = []
        if not STREAMFLIX_BASE_URL:
            missing.append("STREAMFLIX_BASE_URL")
        if not STREAMFLIX_CANVAS_API_KEY:
            missing.append("STREAMFLIX_CANVAS_API_KEY")
        if not missing:
            missing.append("worker.py/ffmpeg")
        result["missing"] = missing
        return result
    get_pending = getattr(WORKER, "streamflix_canvas_pending", None)
    get_stats = getattr(WORKER, "streamflix_canvas_stats", None)
    if callable(get_pending):
        try:
            payload = get_pending(STREAMFLIX_BASE_URL, STREAMFLIX_CANVAS_API_KEY, 100, 0, False)
            items = [item for item in (payload.get("items") or []) if isinstance(item, dict)]
            result["pending"] = len(items)
            result["pending_preview"] = [
                {
                    "id": item.get("id"),
                    "title": str(item.get("title") or "")[:120],
                    "artist": str(item.get("artist") or "")[:120],
                }
                for item in items[:5]
            ]
        except Exception as exc:  # noqa: BLE001
            result["pending_error"] = _redact(exc)
    if callable(get_stats):
        try:
            stats = get_stats(STREAMFLIX_BASE_URL, STREAMFLIX_CANVAS_API_KEY)
            counts = stats.get("counts") if isinstance(stats, dict) else {}
            result["stats"] = counts if isinstance(counts, dict) else {}
        except Exception as exc:  # noqa: BLE001
            result["stats_error"] = _redact(exc)
    with LOCK:
        canvas_jobs = [
            job for job in JOBS.values() if job.get("kind") == "canvas"
        ]
        latest = max(canvas_jobs, key=lambda item: item.get("created") or 0, default=None)
        if latest:
            result["last_job"] = {
                "id": latest.get("id"),
                "state": latest.get("state"),
                "done": latest.get("done"),
                "total": latest.get("total"),
                "created": latest.get("created"),
                "summary": latest.get("summary") or {},
                "error": str(latest.get("error") or "")[:300],
            }
    return result


@app.get("/canvas/library")
def canvas_library(
    x_api_key: str = Header(default="", alias="X-API-Key"),
    q: str = "",
    ready_limit: int = 100,
    ready_offset: int = 0,
    not_ready_limit: int = 50,
    not_ready_offset: int = 0,
):
    """فهرست آهنگ‌های دارای Canvas آماده و آهنگ‌های بدون Canvas برای کلاینت."""
    _auth(x_api_key)
    if not (STREAMFLIX_BASE_URL and STREAMFLIX_CANVAS_API_KEY and WORKER):
        raise HTTPException(status_code=503, detail="Canvas روی سرور تنظیم نشده است.")
    get_list = getattr(WORKER, "streamflix_canvas_list", None)
    if not callable(get_list):
        raise HTTPException(status_code=503, detail="worker.py از فهرست Canvas پشتیبانی نمی‌کند.")
    query = str(q or "").strip()[:80]
    ready_limit = max(1, min(500, int(ready_limit or 100)))
    ready_offset = max(0, int(ready_offset or 0))
    not_ready_limit = max(1, min(200, int(not_ready_limit or 50)))
    not_ready_offset = max(0, int(not_ready_offset or 0))
    try:
        ready = get_list(
            STREAMFLIX_BASE_URL, STREAMFLIX_CANVAS_API_KEY,
            "ready", ready_limit, ready_offset, query, True,
        )
        not_ready = get_list(
            STREAMFLIX_BASE_URL, STREAMFLIX_CANVAS_API_KEY,
            "not_ready", not_ready_limit, not_ready_offset, query, True,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=_redact(exc)) from None

    def _block(payload: dict) -> dict:
        items = [item for item in (payload.get("items") or []) if isinstance(item, dict)]
        return {
            "items": items,
            "count": len(items),
            "total": int(payload.get("total") or len(items)),
            "limit": int(payload.get("limit") or len(items) or 0),
            "offset": int(payload.get("offset") or 0),
            "next_offset": int(payload.get("next_offset") or 0),
        }

    ready_block = _block(ready)
    not_ready_block = _block(not_ready)
    return {
        "ok": True,
        "version": VERSION,
        "instance": INSTANCE,
        "base": STREAMFLIX_BASE_URL,
        "q": query,
        "ready": ready_block,
        "not_ready": not_ready_block,
    }


@app.get("/jobs")
def list_jobs(x_api_key: str = Header(default="", alias="X-API-Key")):
    _auth(x_api_key)
    with LOCK:
        rows = sorted(JOBS.values(), key=lambda item: item["created"], reverse=True)
        return {
            "ok": True,
            "jobs": [
                {
                    "id": job["id"],
                    "kind": job.get("kind") or "music",
                    "state": job["state"],
                    "created": job["created"],
                    "total": job["total"],
                    "done": job["done"],
                    "summary": job["summary"],
                    "destination": job.get("destination") or {},
                    "job_key": job.get("job_key") or "",
                }
                for job in rows[:30]
            ],
        }


@app.get("/jobs/{job_id}")
def job_status(
    job_id: str,
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    _auth(x_api_key)
    with LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="کار پیدا نشد.")
        return {"ok": True, "job": _public(job)}


@app.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: str,
    x_api_key: str = Header(default="", alias="X-API-Key"),
):
    _auth(x_api_key)
    with LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="کار پیدا نشد.")
        job["_cancel"].set()
        if job["state"] == "queued":
            job["state"] = "cancelled"
            job["finished"] = time.time()
        return {"ok": True, "job": _public(job)}
