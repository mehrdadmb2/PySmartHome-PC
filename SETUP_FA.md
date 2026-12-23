# راهنمای نصب و اصلاح PySmartHome-PC

## رفع خطای MarketState
در هر دو پوشه Firmware فایل `MarketState.h` اضافه شده است. فایل `.ino` همان پوشه را Include می‌کند. هنگام کپی دستی، فایل Header را کنار فایل `.ino` نگه دار؛ فقط کپی‌کردن فایل `.ino` کافی نیست.

## اصلاح مسیرهای واقعی قیمت و Timeout در Python

فایل کم‌حجم آماده در مخزن PySmartHome-PC موجود است:

- فایل مستقیم JSON: `https://raw.githubusercontent.com/mehrdadmb2/PySmartHome-PC/main/market/esp32.json`
- API رسمی GitHub (مسیر اصلی جدید): `https://api.github.com/repos/mehrdadmb2/PySmartHome-PC/contents/market/esp32.json?ref=main`
- فایل منبع ArzPulse: `https://raw.githubusercontent.com/mehrdadmb2/ArzPulse/main/docs/data/latest.json`
- مسیر Pages مخزن ArzPulse: `https://mehrdadmb2.github.io/ArzPulse/data/latest.json`

لینک `https://github.com/mehrdadmb2/PySmartHome-PC/tree/main/market` فقط صفحه HTML پوشه است و فایل JSON نیست. برنامه به‌جای آن، مستقیماً `market/esp32.json` را می‌خواند. اگر فایل کوچک PySmartHome در دسترس نباشد، فقط کامپیوتر می‌تواند به‌عنوان مسیر اضطراری دو نرخ را از ArzPulse استخراج کند؛ بردها هیچ‌وقت فایل ۴۴ کیلوبایتی ArzPulse را دانلود نمی‌کنند.

فایل محلی `config.txt` و `.env` را خارج از Git نگه دار؛ بستهٔ جدید `config.txt` شخصی را توزیع نمی‌کند. اگر این فایل را از قبل داری، هنگام استخراج نسخهٔ جدید آن را حفظ کن و مقدار Token معتبر را فقط در تنظیمات محلی نگه دار.

در شروع برنامه، `market/esp32.json` همراه پروژه به‌عنوان Cache اولیه بارگذاری می‌شود؛ بنابراین حتی پیش از موفقیت اولین درخواست اینترنتی، آخرین Snapshot موجود قابل ارائه است. سپس API رسمی GitHub، Raw GitHub، jsDelivr و مسیر ArzPulse به‌ترتیب امتحان می‌شوند. آخرین Snapshot معتبر در `data/market_snapshot_cache.json` نیز پایدار ذخیره می‌شود.

## ترتیب GitHub Actions
1. `Project CI and firmware verification`: ابتدا تست‌های Python و بررسی JavaScript را اجرا می‌کند.
2. فقط پس از موفقیت مرحله اول، هر دو Firmware را کامپایل می‌کند.
3. پس از موفقیت کامل CI روی شاخه main، رویداد `workflow_run`، Market Snapshot را اجرا می‌کند.
4. Market Snapshot علاوه بر این، طبق زمان‌بندی هر پنج دقیقه اجرا می‌شود و از اجرای هم‌زمان جلوگیری می‌کند.

اگر CI یا کامپایل Firmware شکست بخورد، اجرای زنجیره‌ای Market پس از آن اجرا نمی‌شود؛ اجرای زمان‌بندی مستقل بازار همچنان طبق برنامه فعال است.

## تنظیمات شبکه و قیمت

در نسخه 4.2.1، دسترسی LAN برای بردها به‌صورت پیش‌فرض فعال است. کد حتی اگر فایل `.env` قدیمی هنوز `PYSMART_HOME_HOST=127.0.0.1` داشته باشد، آن را در حالت LAN به `0.0.0.0` تبدیل می‌کند. برای اجرای کاملاً محلی، مقدار `PYSMART_HOME_LAN_ACCESS=0` را قرار بده.

```ini
PYSMART_HOME_LAN_ACCESS=1
PYSMART_HOME_HOST=0.0.0.0
PYSMART_HOME_PORT=5000
PYSMART_MARKET_SOURCE_URL=https://api.github.com/repos/mehrdadmb2/PySmartHome-PC/contents/market/esp32.json?ref=main
PYSMART_MARKET_REFRESH_SECONDS=300
PYSMART_MARKET_HTTP_TIMEOUT=5
PYSMART_MARKET_CONNECT_TIMEOUT=2
PYSMART_MARKET_MAX_AGE_SECONDS=900
```

در Firmware هر دو برد، مقدار `MARKET_SNAPSHOT_URL` باید IP واقعی کامپیوتر را داشته باشد؛ نمونه:

```cpp
static const char* MARKET_SNAPSHOT_URL =
    "http://192.168.1.100:5000/api/market";
```

به‌جای `192.168.1.100`، IPv4 کامپیوتر را از `ipconfig` بردار. آدرس `127.0.0.1` را در Firmware وارد نکن؛ این آدرس خود برد را هدف می‌گیرد، نه کامپیوتر.

## فایروال ویندوز

PowerShell را با دسترسی Administrator باز کن و فقط برای شبکه Private این قانون را اضافه کن:

```powershell
New-NetFirewallRule -DisplayName "PySmartHome-PC LAN" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 5000 -Profile Private -RemoteAddress LocalSubnet
```

پورت 5000 را روی اینترنت عمومی Port Forward نکن. پس از تغییر `.env`، برنامه Python را کامل ببند و دوباره اجرا کن.

## تست پس از اجرا
- `http://127.0.0.1:5000/api/health` وضعیت Proxy و Cache را نشان می‌دهد.
- `http://127.0.0.1:5000/api/market` باید JSON کم‌حجم قیمت‌ها را برگرداند.
- همان مسیر را با IP LAN کامپیوتر نیز باز کن؛ مثلاً `http://192.168.1.100:5000/api/market`. اگر از IP LAN باز نشد، مقدار HOST یا Windows Firewall هنوز درست نیست.
- در `http://127.0.0.1:5000/api/diagnostics` خطای آخر، عمر Cache و وضعیت سرویس را بررسی کن.

**نکته:** برای هر برد، فایل `.ino` و `MarketState.h` را با هم در Arduino IDE نگه دار.


## رفع خطای GitHub 401 و 403 در نسخه 4.2.1

- خطای `401 Bad credentials` یعنی GitHub توکن فعلی را قبول نکرده است؛ ممکن است منقضی، لغو یا اشتباه شده باشد. توکن جدید بساز و در فایل محلی `.env` در متغیر `PYSMART_GITHUB_TOKEN` قرار بده.
- اگر در ترمینال ویندوز متغیر محیطی `PYSMART_GITHUB_TOKEN` از قبل تعریف شده باشد، همان مقدار بر `.env` اولویت دارد. در PowerShell مقدار را بدون نمایش عمومی بررسی کن: `Test-Path Env:PYSMART_GITHUB_TOKEN`. برای حذف override فقط از پنجره فعلی: `Remove-Item Env:PYSMART_GITHUB_TOKEN` و سپس سرور را از همان پنجره اجرا کن.
- برای Fine-grained token، مخزن `mehrdadmb2/PySmartHome-PC` را در Repository access انتخاب و مجوز `Contents: Read and write` را فعال کن. خطای 403 معمولاً به مجوز یا دسترسی مخزن مربوط است.
- بعد از تغییر توکن، سرور را کاملاً ببند و دوباره اجرا کن؛ مقدار اعتبارنامه در زمان شروع برنامه خوانده می‌شود.
- برای آزمایش بدون ایجاد Commit یا تغییر فایل مخزن اجرا کن: `python tools/check_github_access.py`. این ابزار فقط `/user` و اطلاعات مخزن را می‌خواند و توکن را چاپ نمی‌کند.
- هنگام خطای احراز هویت، همگام‌سازی ابری تا اصلاح توکن و Restart متوقف می‌شود تا درخواست 401 تکراری ایجاد نشود؛ جمع‌آوری سنسورها و ذخیره محلی ادامه دارد. پس از رفع خطا، کل تاریخچه محلی دوباره برای Sync بررسی می‌شود.

## همگام‌سازی دوسویه و ترمیم خودکار داده‌ها (نسخه 4.2.1)

این نسخه به‌جای ارسال فقط فایل CSV همان روز، تمام فایل‌های معتبر تاریخچه را در هر نوبت بررسی می‌کند. در صورت قطع اینترنت، ذخیره‌سازی محلی و نمونه‌برداری ESP32 متوقف نمی‌شود؛ پس از برگشت ارتباط، فایل‌های روزهای قبلی هم دوباره بررسی و در صورت نیاز منتشر می‌شوند.

**قواعد ترمیم:**
- اگر فایلی در GitHub موجود باشد ولی روی کامپیوتر حذف شده باشد، نسخه معتبر از مخزن دریافت می‌شود.
- اگر نسخه محلی یا مخزن خراب/ناقص باشد، نسخه سالم تأییدشده از تاریخچه Git بازیابی می‌شود.
- اگر هر دو سمت CSV معتبر ولی متفاوت باشند، ردیف‌های هر دو سمت ادغام و موارد تکراری حذف می‌شوند؛ هیچ ردیف سالم صرفاً به‌خاطر تفاوت زمان فایل حذف نمی‌شود.
- فایل‌های تغییرکرده به همراه `data/sync_manifest.json` در یک Commit منتشر می‌شوند تا وسط ارسال، مخزن نیمه‌به‌روزشده باقی نماند.
- در خطای شبکه یا تغییر هم‌زمان شاخه `main`، عملیات با تأخیر افزایشی دوباره انجام می‌شود و Poll سنسورها مستقل ادامه می‌یابد.

**راه‌اندازی:**
1. مقدار `PYSMART_GITHUB_TOKEN` را با یک Fine-grained Personal Access Token دارای دسترسی **Contents: Read and write** برای همین مخزن تنظیم کن؛ یا فایل `config.example.txt` را به `config.txt` کپی کن و Token را فقط در فایل محلی قرار بده.
2. مطمئن شو `config.txt` و `.env` در Git commit نشده‌اند. این فایل‌ها باید فقط روی کامپیوتر بمانند.
3. سرور را مجدداً اجرا کن و آدرس `http://127.0.0.1:5000/api/sync/status` را باز کن. بعد از اولین اجرای موفق، `last_success_at`، تعداد فایل‌ها و وضعیت Manifest نمایش داده می‌شود.
4. در داشبورد محلی از دکمه **Reconcile now** برای اجرای دستی استفاده کن. اجرای خودکار نیز مطابق `PYSMART_HOME_PUBLISH_SECONDS` انجام می‌شود.
5. در GitHub وارد **Actions → Weekly data integrity and recovery** شو. این Workflow هر یکشنبه ساعت 00:17 UTC (حدود 03:47 به وقت ایران) اجرا می‌شود؛ برای آزمایش می‌توانی `Run workflow` را بزنی.
6. در **Settings → Actions → General → Workflow permissions** گزینه **Read and write permissions** را فعال و ذخیره کن تا Action اجازه Commit و Push فایل‌های ترمیم‌شده را داشته باشد. این Action از `GITHUB_TOKEN` داخلی GitHub استفاده می‌کند و به PAT کامپیوتر نیاز ندارد.

**مرز شبکه را در نظر بگیر:** GitHub Actions روی سرور GitHub اجرا می‌شود و نمی‌تواند مستقیم به کامپیوتر شخصی پشت مودم/NAT وصل شود. بنابراین Action هفتگی نسخه مخزن را از تاریخچه Git ترمیم می‌کند؛ سرویس روی کامپیوتر هنگام آنلاین‌بودن نسخه محلی را با GitHub تطبیق می‌دهد و داده‌های معوق را می‌فرستد/دریافت می‌کند. این دو وظیفه مکمل یکدیگرند. فایلی که هیچ‌وقت بکاپ نشده و از تمام نسخه‌ها حذف شده باشد قابل بازسازی نیست.

**هشدار امنیتی مربوط به تاریخچه مخزن:** در راهنماهای نسخه‌های قبلی گزارش شده بود که `config.txt` با قالب یک GitHub Personal Access Token در مخزن عمومی Track شده است. مقدار فعلی شاخه `main` هنگام آماده‌سازی نسخهٔ 5.0.0 فقط یک placeholder است و توکن قابل‌استفاده‌ای در آن دیده نشد؛ با این حال اگر Token قبلی واقعاً معتبر بوده و هنوز لغو نشده، فوراً آن را Revoke و Token جدید بساز. حذف فایل از آخرین Commit، نسخه‌های قبلی Git را پاک نمی‌کند. فایل `config.txt` را در نسخه‌های بعدی Track نکن. بستهٔ 4.3.0 عمداً `config.txt` را ندارد.

**نکته امنیتی مهم:** مخزن عمومی است؛ تمام فایل‌های `data/*.csv` و JSONهای Commitشده برای عموم قابل دانلود هستند. داخل داده‌ها اطلاعات شخصی یا حساس قرار نده. اگر Token واقعی قبلاً در فایل Trackشده یا Commit عمومی قرار گرفته، آن را فوراً از GitHub لغو (Revoke) و Token جدید بساز؛ حذف فایل از آخرین Commit، نسخه‌های قبلی Git را پاک نمی‌کند.


## به‌روزرسانی 4.3.0: راه‌اندازی هوشمند و پایش بازار

- برای اجرای روزمره فقط `PySmartHome-Launcher.bat` را اجرا کن. این فایل ابتدا بررسی می‌کند سرور سالمی روی پورت 5000 در حال اجرا نباشد، سپس Python 3.11+، محیط مجازی و وابستگی‌ها را بررسی می‌کند و فقط در صورت نیاز نصب/به‌روزرسانی انجام می‌دهد.
- برای اجرای خودکار پس از ورود به ویندوز، یک‌بار `install_startup.bat` را اجرا کن. این فایل Shortcut راه‌انداز اصلی را در پوشه Startup قرار می‌دهد. برای حذف آن `remove_startup.bat` را اجرا کن.
- دیگر Shortcut پوشه Startup را مستقیماً به `server.py` یا `start_server.bat` قدیمی متصل نکن؛ فایل اصلی `PySmartHome-Launcher.bat` است.
- `setup_windows.bat` فقط پیش‌نیازها را آماده/به‌روزرسانی می‌کند و سرور را اجرا نمی‌کند.
- دریافت داده بازار اکنون با فاصله ثابت 300 ثانیه انجام می‌شود؛ حتی در صورت خطای منبع، تلاش مجدد زودتر از پنج دقیقه انجام نمی‌شود. این زمان‌بندی مستقل از Poll سنسورها و Sync گیت‌هاب است.
- Poll دو برد به‌صورت هم‌زمان انجام می‌شود؛ قطع یا کندی یک برد نباید دریافت داده برد دیگر را پشت صف نگه دارد.
- سرور CLI و Desktop از یک تابع اجرای مشترک استفاده می‌کنند و در نصب کامل، Waitress به‌عنوان WSGI Server اجرا می‌شود.
- وضعیت بازار، سن آخرین کش و شمارش معکوس دریافت بعدی در کارت Market Proxy Monitor نمایش داده می‌شود.

**نکته امنیتی:** فایل `config.txt` حاوی Token محلی در بسته خروجی قرار نگرفته است. فایل فعلی خودت را در پوشه پروژه نگه دار و آن را در GitHub آپلود نکن. اگر Token قبلاً در مخزن عمومی Commit شده، آن را در GitHub باطل و Token جدید ایجاد کن.
