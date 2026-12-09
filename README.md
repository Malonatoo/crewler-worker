# Crewler Worker

سرور دانلود آهنگ از YouTube Music و آپلود به تلگرام با Bot API.

این سرویس فقط انتخاب آهنگ‌ها را از برنامهٔ Crewler دریافت می‌کند. توکن ربات و
کلید API فقط در Environment Variables رندر ذخیره می‌شوند و در کد نیستند.

## Endpoints

- `GET /health` — وضعیت سرویس
- `GET /bots` — فهرست ربات‌های تنظیم‌شده (بدون توکن، نیازمند `X-API-Key`)
- `GET /bot` — بررسی ربات و دسترسی کانال (نیازمند `X-API-Key`)
- `POST /jobs` — ثبت کار دانلود (نیازمند `X-API-Key`)
- `GET /jobs/{id}` — وضعیت کار
- `POST /jobs/{id}/cancel` — لغو کار

## Deploy

Render → New → Blueprint → انتخاب همین مخزن. فایل `render.yaml` سرویس Free را
می‌سازد و این متغیرها را می‌پرسد:

- `CREWLER_BOT_TOKEN` (یا `CREWLER_BOTS` برای چند ربات)
- `CREWLER_API_KEY`
- `CREWLER_COOKIES_B64` (اختیاری)

برای چند ربات، `CREWLER_BOTS` را به‌صورت خط‌های `id|label|token` بگذارید و
`CREWLER_DEFAULT_BOT` را مشخص کنید. در برنامه برای هر مقصد صوتی، ربات ارسال را
انتخاب کنید.
