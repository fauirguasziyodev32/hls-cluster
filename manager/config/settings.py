import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

_ENV_FILE = BASE_DIR / ".env"
if _ENV_FILE.is_file():
    for _line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

from django.core.exceptions import ImproperlyConfigured

DEV_SECRET_KEY = "dev-only-change-me"
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", DEV_SECRET_KEY)
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"
if not DEBUG and SECRET_KEY == DEV_SECRET_KEY:
    raise ImproperlyConfigured("DJANGO_DEBUG=0 bo'lganda DJANGO_SECRET_KEY ni albatta bering.")

# Render o'z domenini RENDER_EXTERNAL_HOSTNAME orqali beradi; boshqa domenlar DJANGO_ALLOWED_HOSTS da (vergul bilan).
_hosts = [h.strip() for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "").split(",") if h.strip()]
if os.environ.get("RENDER_EXTERNAL_HOSTNAME"):
    _hosts.append(os.environ["RENDER_EXTERNAL_HOSTNAME"])
ALLOWED_HOSTS = _hosts or (["*"] if DEBUG else ["localhost", "127.0.0.1"])
CSRF_TRUSTED_ORIGINS = [f"https://{h}" for h in _hosts if h != "*"]

if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "videos",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # JSON javoblar siqiladi (mobil internetda lenta 5-10 barobar kichik).
    "django.middleware.gzip.GZipMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "videos.scheduler.SchedulerMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    }
]

# DATABASE_URL berilsa (masalan, Neon Postgres) shu ishlatiladi, aks holda lokal SQLite.
if os.environ.get("DATABASE_URL"):
    import dj_database_url

    DATABASES = {"default": dj_database_url.parse(os.environ["DATABASE_URL"], conn_max_age=60, conn_health_checks=True)}
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
            "OPTIONS": {"timeout": 30},
        }
    }

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Tashkent"
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        if DEBUG
        else "whitenoise.storage.CompressedManifestStaticFilesStorage"
    },
}
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- HLS cluster ---
# 0 bo'lsa, bu serverda video bo'lish/yuklash o'chiriladi (masalan, Render'da faqat ko'rish uchun).
PROCESSING_ENABLED = os.environ.get("PROCESSING_ENABLED", "1") == "1"
# local — ffmpeg shu serverda; workers — tashqi worker'lar (worker/worker.py) ishlaydi,
# bu server faqat navbatni boshqaradi va tayyor segmentlarni nodelarga tarqatadi.
PROCESSING_MODE = os.environ.get("PROCESSING_MODE", "local").strip().lower()
# Worker shu muddat ichida xabar bermasa (heartbeat), video boshqa worker'ga beriladi.
WORKER_LEASE_SECONDS = int(os.environ.get("WORKER_LEASE_SECONDS", "600"))
# 1 bo'lsa, admin orqali yuklangan asl fayl nodelarga muvaffaqiyatli yuklangach diskdan o'chiriladi.
DELETE_SOURCE_AFTER_UPLOAD = os.environ.get("DELETE_SOURCE_AFTER_UPLOAD", "1") == "1"
# Cloudflare R2: asl video shu yerga yuklanadi va qayta ishlash tugaguncha turadi (hammasi bo'sh bo'lsa o'chiq).
R2_ENDPOINT_URL = os.environ.get("R2_ENDPOINT_URL", "").rstrip("/")   # https://<account-id>.r2.cloudflarestorage.com
R2_BUCKET = os.environ.get("R2_BUCKET", "")
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
# 1 bo'lsa, admin'da videoga fayl yuklab saqlash bilan bo'lish/yuklash o'zi boshlanadi.
AUTO_PROCESS_ON_UPLOAD = os.environ.get("AUTO_PROCESS_ON_UPLOAD", "1") == "1"
HLS_WORK_DIR = MEDIA_ROOT / "hls"                      # ffmpeg natijalari (vaqtinchalik)
HLS_SEGMENT_SECONDS = 10                               # bitta segment uzunligi
# Nodelar kodni shu repodan oladi (git clone / git pull). Repo public bo'lishi kerak.
NODE_REPO_URL = os.environ.get("NODE_REPO_URL", "https://github.com/Ziyodullodev/hls-cluster-node.git")
NODE_PYTHON_VERSION = "python310"                      # PythonAnywhere web app versiyasi
FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE_BIN = os.environ.get("FFPROBE_BIN", "ffprobe")
# Admin paneldagi "Avto server yaratish (jadval)" sozlamasini bajaruvchi fon oqimi.
AUTO_PROVISION_SCHEDULER = (
    os.environ.get("AUTO_PROVISION_SCHEDULER", "1") == "1" and "test" not in sys.argv
)
# Yangi yuklash so'ralganda eski, tugallanmagan yuklashlarni R2 va bazadan fonda tozalash.
AUTO_CLEANUP_UPLOADS = os.environ.get("AUTO_CLEANUP_UPLOADS", "1") == "1" and "test" not in sys.argv
# Feed/detail so'rovida davomiyligi yoki muqovasi yo'q eski videolarni fonda to'ldirish.
AUTO_BACKFILL_MEDIA = os.environ.get("AUTO_BACKFILL_MEDIA", "1") == "1" and "test" not in sys.argv

# --- Avtomatik PythonAnywhere akkaunt yaratish ---
PA_USERNAME_PREFIX = os.environ.get("PA_USERNAME_PREFIX", "ziyodev")
PA_DEFAULT_PASSWORD = os.environ.get("PA_DEFAULT_PASSWORD", "@Foydali2001v")
PA_AUTO_CREATE_ACCOUNTS = os.environ.get("PA_AUTO_CREATE_ACCOUNTS", "1") == "1"
PA_AUTO_QUOTA_MB = int(os.environ.get("PA_AUTO_QUOTA_MB", "200"))
PA_MAX_AUTO_ACCOUNTS_PER_VIDEO = int(os.environ.get("PA_MAX_AUTO_ACCOUNTS_PER_VIDEO", "20"))
VIDEO_API_KEY = os.environ.get("VIDEO_API_KEY", "").strip()
VIDEO_API_MAX_UPLOAD_MB = int(os.environ.get("VIDEO_API_MAX_UPLOAD_MB", "500"))
MUSIC_MAX_UPLOAD_MB = int(os.environ.get("MUSIC_MAX_UPLOAD_MB", "100"))

# Ommaviy sahifalardagi (maxfiylik siyosati) aloqa manzili.
SUPPORT_EMAIL = os.environ.get("SUPPORT_EMAIL", "").strip()

# Google/Apple orqali kirish: ID token `aud` qiymatlari (vergul bilan). Google uchun iOS,
# Android va Web client ID'lar; Apple uchun ilovaning bundle ID'si.
GOOGLE_CLIENT_IDS = [x.strip() for x in os.environ.get("GOOGLE_CLIENT_IDS", "").split(",") if x.strip()]
APPLE_CLIENT_IDS = [
    x.strip() for x in os.environ.get("APPLE_CLIENT_IDS", "uz.tomosha.tomosha").split(",") if x.strip()
]

# --- Mobile app email verification ---
EMAIL_BACKEND = os.environ.get(
    "EMAIL_BACKEND",
    "django.core.mail.backends.console.EmailBackend"
    if DEBUG
    else "django.core.mail.backends.smtp.EmailBackend",
)
EMAIL_HOST = os.environ.get("EMAIL_HOST", "").strip()
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "").strip()
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "1").strip().lower() in ("1", "true", "yes", "on")
EMAIL_USE_SSL = os.environ.get("EMAIL_USE_SSL", "0").strip().lower() in ("1", "true", "yes", "on")
EMAIL_TIMEOUT = int(os.environ.get("EMAIL_TIMEOUT", "20"))
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "noreply@videos.ziyodev.uz").strip()
# Render bepul tarifi SMTP portlarini bloklaydi; kalit berilsa email Brevo HTTP
# API (443-port) orqali yuboriladi, aks holda yuqoridagi SMTP backend ishlatiladi.
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "").strip()
# Video yuklash uchun email tasdiqini talab qilish. Email yuborish to'liq
# ishlagach "1" qilib qayta yoqish mumkin (hozircha o'chiq).
REQUIRE_EMAIL_VERIFICATION = os.environ.get("REQUIRE_EMAIL_VERIFICATION", "0").strip().lower() in ("1", "true", "yes", "on")

# --- Cron-job.org va Auto-Reload ---
# Agar manager public serverda bo'lsa, URL ni yozing (masalan: https://manager.example.com).
# Bo'sh bo'lsa, cron-job.org to'g'ridan-to'g'ri PythonAnywhere API reload endpointiga ulanadi.
MANAGER_PUBLIC_URL = os.environ.get("MANAGER_PUBLIC_URL", "").rstrip("/")
AUTORELOAD_SECRET = os.environ.get("AUTORELOAD_SECRET", "change-me-autoreload-secret")
if not DEBUG and AUTORELOAD_SECRET == "change-me-autoreload-secret":
    AUTORELOAD_SECRET = ""  # production'da standart kalit qabul qilinmaydi: endpoint 403 qaytaradi
AUTO_SETUP_CRONJOB = os.environ.get("AUTO_SETUP_CRONJOB", "1") == "1"

# --- Telegram bot webhook ---
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
_telegram_admin_id = os.environ.get("TELEGRAM_ADMIN_ID", "").strip()
try:
    TELEGRAM_ADMIN_ID = int(_telegram_admin_id) if _telegram_admin_id else None
except ValueError as exc:
    raise ImproperlyConfigured("TELEGRAM_ADMIN_ID musbat son bo'lishi kerak.") from exc
TELEGRAM_WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
# 20 MB dan katta videoni botdan olish uchun (MTProto). my.telegram.org → API development tools.
TG_API_ID = os.environ.get("TG_API_ID", "").strip()
TG_API_HASH = os.environ.get("TG_API_HASH", "").strip()

# STT dataset API: video/trek audiosini o'zbek STT modelini o'qitish uchun yuborish.
# Kalit faqat serverda (Render panelida); bo'sh bo'lsa admin sahifasida yuborish o'chiq turadi.
STT_DATASET_URL = os.environ.get("STT_DATASET_URL", "").strip() or "https://stt.ziyodev.uz/dataset"
STT_DATASET_API_KEY = os.environ.get("STT_DATASET_API_KEY", "").strip()
STT_DATASET_WORKER = os.environ.get("STT_DATASET_WORKER", "1") == "1" and "test" not in sys.argv
# Ilovadagi STT paneli: 1 — har bir foydalanuvchiga ochiq (vaqtincha), 0 — faqat ilova adminlariga.
STT_APP_ALL_USERS = os.environ.get("STT_APP_ALL_USERS", "1") == "1"
TELEGRAM_WEBHOOK_URL = os.environ.get("TELEGRAM_WEBHOOK_URL", "").strip()
if TELEGRAM_BOT_TOKEN and not TELEGRAM_WEBHOOK_SECRET:
    # Alohida sir berilmagan bo'lsa SECRET_KEY'dan barqaror sir hosil qilamiz.
    import hashlib as _hashlib

    TELEGRAM_WEBHOOK_SECRET = _hashlib.sha256(f"tg-webhook:{SECRET_KEY}".encode()).hexdigest()
if len(TELEGRAM_WEBHOOK_SECRET) > 256:
    raise ImproperlyConfigured("TELEGRAM_WEBHOOK_SECRET 256 belgidan oshmasin.")
# Admin ID endi admin paneldan (Telegram sozlamalari -> Admin Telegram ID) kiritiladi;
# TELEGRAM_ADMIN_ID faqat zaxira sifatida qoladi.
# Bot webhook'i birinchi so'rovda avtomatik o'rnatiladi.
TELEGRAM_AUTO_WEBHOOK = TELEGRAM_BOT_TOKEN != "" and os.environ.get("TELEGRAM_AUTO_WEBHOOK", "1") == "1" and "test" not in sys.argv
