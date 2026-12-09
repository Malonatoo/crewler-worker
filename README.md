# Crewler Worker

سرور دانلود آهنگ از YouTube Music و آپلود به تلگرام با Bot API.

این سرویس فقط انتخاب آهنگ‌ها را از برنامهٔ Crewler دریافت می‌کند. توکن ربات و
کلید API فقط در Environment Variables رندر ذخیره می‌شوند و در کد نیستند.

## Endpoints

- `GET /health` — وضعیت سرویس
- `GET /bot` — بررسی توکن ربات و دسترسی کانال (نیازمند `X-API-Key`)
- `POST /jobs` — ثبت کار دانلود (نیازمند `X-API-Key`)
- `GET /jobs/{id}` — وضعیت کار
- `POST /jobs/{id}/cancel` — لغو کار

## Deploy

Render → New → Blueprint → انتخاب همین مخزن. فایل `render.yaml` سرویس Free را
می‌سازد و این متغیرها را می‌پرسد:

- `CREWLER_BOT_TOKEN`
- `CREWLER_API_KEY`
- `CREWLER_COOKIES_B64` (اختیاری)
