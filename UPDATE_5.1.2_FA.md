# راهنمای اصلاح PySmartHome-PC نسخه 5.1.2

## مشکل

در GitHub Pages خطای `Assignment to constant variable` هنگام Refresh داشبورد رخ می‌داد. تابع `getPublicSnapshotFreshness` متغیر `message` را با `const` تعریف کرده بود، ولی سپس با `message += ...` آن را تغییر می‌داد. این exception در مسیر `renderDashboard` باعث می‌شد Refresh متوقف شود و داده‌های عمومی نمایش داده نشوند.

## اصلاحات

- تعریف `message` به‌صورت `let` اصلاح شد.
- wrapper امن `safeGetPublicSnapshotFreshness` اضافه شد تا خرابی تشخیص تازگی، نمایش آخرین مقادیر سنسورها را متوقف نکند؛ در این حالت وضعیت freshness به `UNVERIFIED` تغییر می‌کند.
- URL فایل `app.js` به نسخه 5.1.2 ارتقا یافت.
- نام Cache در Service Worker به `pysmarthome-shell-v5.1.2` ارتقا یافت تا نسخه خراب قبلی کنار گذاشته شود.
- تست رگرسیون Node.js اضافه شد و در GitHub Actions اجرا می‌شود.

## نصب

برای GitHub Pages، تغییرات `app.js`، `index.html`، `sw.js` و تست/CI را روی شاخه `main` منتشر کنید. پس از انتشار، یک بار صفحه را با `Ctrl+F5` باز کنید. Service Worker جدید نیز Cache قبلی را در زمان فعال‌شدن حذف می‌کند.

برای نسخه دسکتاپ، ZIP نسخه 5.1.2 را روی پوشه پروژه Extract کنید و `data/`، `.env`، `config.txt` و فایل‌های داده‌ی `market/` را حفظ کنید.

## نکته داده

این اصلاح فقط خطای Refresh سمت مرورگر را برطرف می‌کند. صحت و تازگی داده‌های GitHub همچنان به موفقیت انتشار `data/status.json` و CSVهای فعال از سمت کامپیوتر میزبان وابسته است.
