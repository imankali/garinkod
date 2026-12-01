# استقرار بک‌اند روی Koyeb + Neon — راهنمای گام‌به‌گام

هدف: `https://garinkood.ir` (اسپای روی Cloudflare Pages) داده‌های واقعی بگیرد.
معماری: مرورگر ← `garinkood.ir` (Pages) ← پروکسی شفاف `/api/*` (Pages Function)
← **Koyeb** (Django + gunicorn) ← **Neon** (Postgres رایگان).

چرا Koyeb: کانتینر همیشه‌روشن، بدون cold start (Render رایگان بعد از بی‌کاری می‌خوابد).
چرا Neon: Postgres سرورلس با پلن رایگان دائمی و بدون کارت اعتباری.

---

## گام ۱ — دیتابیس (Neon)

1. ثبت‌نام: **https://index.trygravity.com/go/8420b320-0bdd-4f81-bd0e-916f4e6a6820**
2. یک Project بسازید (ناحیه: نزدیک‌ترین، مثلاً EU).
3. از پنل Connection Details این پنج مقدار را کپی کنید:

| مقدار | نکته |
|---|---|
| `DB_NAME` | نام دیتابیس (پیش‌فرض `neondb`) |
| `DB_USER` | نام کاربر |
| `DB_PASSWORD` | گذرواژه |
| `DB_HOST` | **هاست pooled** را بردارید (نامش با `-pooler` تمام می‌شود) |
| `DB_PORT` | معمولاً `5432` |

## گام ۲ — سرویس (Koyeb)

1. ثبت‌نام: **https://index.trygravity.com/go/a52a3601-cbc8-4ccc-b2d6-2c2804d949dc**
2. **Create App → Deploy from GitHub** → مخزن `imankali/garinkod`
3. تنظیمات build:
   - **Dockerfile** در ریشهٔ مخزن (خودکار پیدا می‌شود)
   - Build context: ریشه (`/`)
4. سرویس را بسازید و environment variables زیر را ست کنید:

| متغیر | مقدار | توضیح |
|---|---|---|
| `SECRET_KEY` | یک رشتهٔ تصادفی ۵۰ کاراکتری | `python -c "import secrets; print(secrets.token_urlsafe(50))"` |
| `DEBUG` | `False` | |
| `DB_ENGINE` | `postgresql` | |
| `DB_NAME` `DB_USER` `DB_PASSWORD` `DB_HOST` `DB_PORT` | از گام ۱ | |
| `ALLOWED_HOSTS` | `garinkood.ir,www.garinkood.ir,<app>.koyeb.app` | CSV — هاست Koyeb بعد از ساخت مشخص می‌شود |
| `CSRF_TRUSTED_ORIGINS` | `https://garinkood.ir,https://www.garinkood.ir,https://garinkood.pages.dev` | |
| `SITE_URL` | `https://garinkood.ir` | |
| `FRONTEND_URL` | `https://garinkood.ir` | |
| `SEED_ON_START` | `true` فقط در **اولین** استقرار، بعداً `false` | محتوای پایه (استان‌ها، نهاده‌ها، متن سایت، FAQ، قوانین) |
| `DJANGO_SUPERUSER_USERNAME` | مثلاً `admin` | ساخت خودکار ادمین در اولین اجرا |
| `DJANGO_SUPERUSER_PASSWORD` | گذرواژهٔ قوی | |
| `DJANGO_SUPERUSER_EMAIL` | ایمیل شما | |

متغیرهای `THROTTLE_*` و `MEDIA_STORAGE_BACKEND` فعلاً لازم نیستند (پیش‌فرض‌ها درست‌اند).

## گام ۳ — اولین استقرار

1. Deploy بزنید. لاگ باید این مراحل را نشان دهد:
   `collectstatic` ← `migrate` ← seed (اولین بار) ← `gunicorn` روی پورت 8888
2. تست API (هاست خود Koyeb):

```bash
curl https://<app>.koyeb.app/api/home/
```

باید JSON برگرداند (نه خطای 500). خطای 500 معمولاً یعنی یکی از `DB_*` ها غلط است.

## گام ۴ — وصل کردن به garinkood.ir

آدرس `https://<app>.koyeb.app` را به ما بدهید (یا خودتان):

```bash
npx wrangler pages secret put API_ORIGIN --project-name=garinkood
# مقدار: https://<app>.koyeb.app
```

بعد `https://garinkood.ir` را رفرش کنید — صفحهٔ اصلی باید به‌جای spinner،
محصولات واقعی را نشان دهد.

## گام ۵ (اختیاری) — داده‌های نمونه برای دیدن فروشگاه

روی دامنهٔ اصلی فقط با تصمیم خودتان:

```bash
python manage.py seed_demo_marketplace   # آگهی‌های نمونهٔ مارکت‌پلیس
python manage.py seed_test_catalog       # کاتالوگ آزمایشی
```

## نکات مهم

- **دوام داده‌ها:** دیتابیس Neon دائمی است؛ **فایل‌های آپلود (media)** روی کانتینر
  با هر استقرار مجدد پاک می‌شوند. راه‌حل دائمی: `MEDIA_STORAGE_BACKEND=s3` با
  Cloudflare R2 (کلیدهای S3 حساب شما آماده است) — `S3_BUCKET_NAME`,
  `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`,
  `S3_ENDPOINT_URL=https://223d7247cc072a4eb591e88c257489de.r2.cloudflarestorage.com`.
- **ایمیل (MX/TXT improvmx)** دست‌نخورده است؛ Django فعلاً ایمیل نمی‌فرستد (SMTP تنظیم نشده).
- اگر حمله/ترافیک مشکوک برگشت، به‌جای `under_attack` یک **Rate Limiting Rule**
  روی `/api/` بگذارید (Security → WAF).
