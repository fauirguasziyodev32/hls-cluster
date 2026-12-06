import hashlib
import re
import secrets
import shutil
import uuid
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q, Sum
from django.db.models.functions import Lower
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone


def new_uid():
    return uuid.uuid4().hex[:12]


def new_secret():
    return secrets.token_hex(24)


class AppUser(models.Model):
    """Public mobile-app identity; the bearer token is never stored in plaintext."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    auth_token_hash = models.CharField(max_length=64, blank=True, db_index=True)
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    email = models.EmailField(blank=True, default="")
    email_verified = models.BooleanField(default=False)
    phone = models.CharField(max_length=32, blank=True)
    email_verification_code_hash = models.CharField(max_length=128, blank=True)
    email_verification_expires_at = models.DateTimeField(null=True, blank=True)
    email_verification_sent_at = models.DateTimeField(null=True, blank=True)
    email_verification_attempts = models.PositiveSmallIntegerField(default=0)
    google_sub = models.CharField(max_length=255, null=True, blank=True, unique=True)
    apple_sub = models.CharField(max_length=255, null=True, blank=True, unique=True)
    # Profil rasmi Cloudflare R2'da: avatars/<user_id>/<uuid>.<ext>
    avatar_key = models.CharField(max_length=255, blank=True, default="")
    avatar_updated_at = models.DateTimeField(null=True, blank=True)
    # Ilovada kategoriyalarni qo'shish/o'zgartirish huquqi (Django admin'dan yoqiladi).
    is_admin = models.BooleanField("Ilova admini", default=False)
    # STT "ovoz bilan yordam" bo'limidan chetlatilgan (spam). Django admin'dan yoqiladi.
    stt_blocked = models.BooleanField("STT'dan chetlatilgan", default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower("email"),
                condition=Q(email_verified=True) & ~Q(email=""),
                name="unique_verified_app_user_email_ci",
            )
        ]

    @staticmethod
    def hash_token(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def __str__(self):
        return f"{self.first_name} {self.last_name}".strip() or f"Guest {str(self.pk)[:8]}"


class AppUserToken(models.Model):
    """Qo'shimcha kirish tokeni: bir akkauntga boshqa qurilmadan (Google/Apple orqali) kirilganda.

    Asosiy token AppUser.auth_token_hash'da qoladi — boshqa qurilmalar chiqib ketmaydi.
    """

    user = models.ForeignKey(AppUser, on_delete=models.CASCADE, related_name="tokens")
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Account(models.Model):
    """Bitta PythonAnywhere akkaunti = bitta HLS node."""

    REGIONS = [("us", "www.pythonanywhere.com"), ("eu", "eu.pythonanywhere.com")]
    RELOAD_INTERVALS = [(7, "Har 1 haftada"), (14, "Har 2 haftada")]

    username = models.CharField(max_length=64, unique=True)
    email = models.EmailField(blank=True, default="", help_text="Ro'yxatdan o'tishda ishlatilgan email")
    password = models.CharField(max_length=128, blank=True, default="", help_text="PythonAnywhere paroli")
    api_token = models.CharField(max_length=128, help_text="Account -> API token sahifasidan")
    region = models.CharField(max_length=2, choices=REGIONS, default="us")
    quota_mb = models.PositiveIntegerField(default=100, help_text="Shu akkauntga video uchun ajratilgan joy")
    enabled = models.BooleanField(default=True)
    auto_created = models.BooleanField(default=False, editable=False)
    reload_interval_days = models.PositiveIntegerField(
        default=7, choices=RELOAD_INTERVALS, help_text="Avtomatik reload davri (kun)"
    )
    last_reload_at = models.DateTimeField(null=True, blank=True)
    node_url = models.URLField(blank=True, help_text="Bo'sh qoldirsangiz https://<username>.pythonanywhere.com")
    node_secret = models.CharField(max_length=64, default=new_secret, editable=False)
    last_status = models.CharField(max_length=255, blank=True, editable=False)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.username

    def save(self, *args, **kwargs):
        self.username = "".join(ch for ch in (self.username or "").strip() if ch.isascii() and not ch.isspace())
        self.api_token = "".join(ch for ch in (self.api_token or "").strip() if ch.isascii() and not ch.isspace())
        super().save(*args, **kwargs)

    @property
    def api_host(self):
        return "eu.pythonanywhere.com" if self.region == "eu" else "www.pythonanywhere.com"

    @property
    def domain(self):
        suffix = "eu.pythonanywhere.com" if self.region == "eu" else "pythonanywhere.com"
        return f"{self.username.lower()}.{suffix}"

    @property
    def base_url(self):
        return (self.node_url or f"https://{self.domain}").rstrip("/")

    @property
    def quota_bytes(self):
        return self.quota_mb * 1024 * 1024

    def used_bytes(self):
        return self.segments.aggregate(s=Sum("size"))["s"] or 0

    @property
    def repo_dir(self):
        return f"/home/{self.username}/hls-cluster-node"

    def storage_dir(self, uid):
        return f"/home/{self.username}/hls_storage/{uid}"


class Video(models.Model):
    STATUS = [
        ("new", "Yangi"),
        ("processing", "Jarayonda"),
        ("ready", "Tayyor"),
        ("error", "Xato"),
    ]

    uid = models.CharField(max_length=12, unique=True, default=new_uid, editable=False)
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    category = models.CharField(max_length=100, blank=True)
    language = models.CharField(max_length=10, blank=True)
    tags = models.JSONField(default=list, blank=True)
    visibility = models.CharField(
        max_length=12,
        choices=[("public", "Ochiq"), ("unlisted", "Yashirin havola bilan")],
        default="public",
    )
    owner = models.ForeignKey(
        AppUser, null=True, blank=True, on_delete=models.SET_NULL, related_name="videos"
    )
    duration_seconds = models.FloatField(null=True, blank=True)
    is_short = models.BooleanField(default=False)
    short_preference = models.BooleanField(
        null=True,
        blank=True,
        help_text="Yuklovchi tanlovi: Ha — Shorts, Yo'q — oddiy video, bo'sh — avtomatik (tik va ≤60 s).",
    )
    view_count = models.PositiveBigIntegerField(default=0)
    like_count = models.PositiveBigIntegerField(default=0)
    source = models.FileField(upload_to="sources/", blank=True, help_text="Faylni shu yerdan yuklang ...")
    source_path = models.CharField(
        max_length=500, blank=True, help_text="... yoki shu kompyuterdagi to'liq yo'lini yozing (katta fayllar uchun qulay)"
    )
    source_key = models.CharField(
        max_length=300, blank=True, help_text="R2'dagi fayl kaliti. Yuqoridagi yuklash oynasi o'zi to'ldiradi."
    )
    thumbnail = models.FileField(upload_to="thumbnails/", blank=True)
    thumbnail_key = models.CharField(max_length=300, blank=True)
    transcode = models.BooleanField(
        default=False, help_text="Video H.264/AAC bo'lmasa belgilang (sekinroq, lekin hamma brauzerda o'ynaydi)"
    )
    status = models.CharField(max_length=12, choices=STATUS, default="new", editable=False)
    MODERATION = [
        ("pending", "Tasdiq kutilmoqda"),
        ("approved", "Tasdiqlangan"),
        ("rejected", "Rad etilgan"),
    ]
    moderation = models.CharField(
        "Moderatsiya",
        max_length=10,
        choices=MODERATION,
        default="approved",
        db_index=True,
        help_text="Ilovadan yuklangan video admin (Telegram bot yoki shu panel) tasdiqlagach lentada chiqadi.",
    )
    log = models.TextField(blank=True, editable=False)
    playlist = models.TextField(blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    # Kino katalogi (kinolar.db) bilan bog'lanish: bot orqali yuklangan film/serial qismi.
    catalog = models.ForeignKey(
        "CatalogTitle", null=True, blank=True, on_delete=models.SET_NULL, related_name="videos"
    )
    episode = models.PositiveIntegerField("Qism", null=True, blank=True)
    quality = models.CharField("Sifat", max_length=20, blank=True)

    # Tashqi worker'lar rejimi (PROCESSING_MODE=workers): navbatdagi holat.
    WORKER_STAGES = [
        ("", "—"),
        ("queued", "Worker kutilmoqda"),
        ("claimed", "Worker ishlamoqda"),
        ("distributing", "Nodelarga tarqatilmoqda"),
    ]
    worker_stage = models.CharField(
        max_length=12, choices=WORKER_STAGES, blank=True, default="", db_index=True, editable=False
    )
    worker = models.ForeignKey(
        "Worker", null=True, blank=True, on_delete=models.SET_NULL, related_name="videos", editable=False
    )
    lease_until = models.DateTimeField(null=True, blank=True, editable=False)
    worker_attempts = models.PositiveSmallIntegerField(default=0, editable=False)

    class Meta:
        ordering = ["-id"]

    def __str__(self):
        return self.title

    def input_path(self):
        """Lokal fayl yo'li (bo'lsa). R2'dagi fayl uchun services.resolve_source() ishlatiladi."""
        return self.source_path or (self.source.path if self.source else "")

    def has_input(self):
        return bool(self.source_path or self.source or self.source_key)

    def progress(self):
        total = self.segments.count()
        if not total:
            return "-"
        done = self.segments.filter(uploaded=True).count()
        return f"{done}/{total}"


class WatchHistory(models.Model):
    user = models.ForeignKey(AppUser, on_delete=models.CASCADE, related_name="watch_history")
    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="watch_history")
    progress_seconds = models.PositiveIntegerField(default=0)
    watched_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-watched_at"]
        constraints = [
            models.UniqueConstraint(fields=["user", "video"], name="unique_user_video_history")
        ]


class VideoLike(models.Model):
    user = models.ForeignKey(AppUser, on_delete=models.CASCADE, related_name="video_likes")
    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="likes")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "video"], name="unique_user_video_like")
        ]


class Worker(models.Model):
    """Videoni ffmpeg bilan ishlovchi tashqi server (masalan, do'stning bepul Render'i).

    Worker baza, R2 yoki PythonAnywhere kalitlarini bilmaydi: faqat o'z tokeni bilan
    bosh serverdan ish oladi va fayllarga bir martalik havolalar orqali kiradi.
    """

    name = models.CharField(max_length=80, unique=True)
    token_hash = models.CharField(max_length=64, unique=True, editable=False)
    enabled = models.BooleanField(default=True)
    last_seen_at = models.DateTimeField(null=True, blank=True, editable=False)
    last_status = models.CharField(max_length=255, blank=True, editable=False)
    jobs_done = models.PositiveIntegerField(default=0, editable=False)
    jobs_failed = models.PositiveIntegerField(default=0, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @staticmethod
    def hash_token(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @classmethod
    def create_with_token(cls, name):
        """Yangi worker va uning tokeni (token faqat shu yerda bir marta ko'rinadi)."""
        token = "wk_" + secrets.token_urlsafe(32)
        return cls.objects.create(name=name, token_hash=cls.hash_token(token)), token

    def is_online(self):
        return bool(self.last_seen_at) and timezone.now() - self.last_seen_at < timedelta(minutes=3)


class Follow(models.Model):
    """Obuna: follower kanal (boshqa AppUser) videolarini kuzatadi."""

    follower = models.ForeignKey(AppUser, on_delete=models.CASCADE, related_name="following")
    channel = models.ForeignKey(AppUser, on_delete=models.CASCADE, related_name="followers")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["follower", "channel"], name="unique_follow"),
            models.CheckConstraint(condition=~Q(follower=F("channel")), name="no_self_follow"),
        ]


class Segment(models.Model):
    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="segments")
    index = models.PositiveIntegerField()
    filename = models.CharField(max_length=64)
    duration = models.FloatField()
    size = models.PositiveBigIntegerField()
    account = models.ForeignKey(Account, null=True, blank=True, on_delete=models.PROTECT, related_name="segments")
    uploaded = models.BooleanField(default=False)

    class Meta:
        ordering = ["video", "index"]
        unique_together = [("video", "index")]

    def url(self):
        return f"{self.account.base_url}/hls/{self.video.uid}/{self.filename}"


class CronJobAccount(models.Model):
    """cron-job.org API key (limit tufayli 2-3 ta yoki undan ko'p qo'shish mumkin)."""

    name = models.CharField(max_length=100, help_text="Masalan: CronJob Key #1")
    api_key = models.CharField(max_length=255, help_text="cron-job.org -> Settings -> API key")
    max_jobs = models.PositiveIntegerField(default=50, help_text="Ushbu API key uchun maksimal joblar soni")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.name} ({self.active_jobs_count()}/{self.max_jobs})"

    def active_jobs_count(self):
        return self.jobs.filter(enabled=True).count()

    def has_capacity(self):
        return self.is_active and self.active_jobs_count() < self.max_jobs


class AutoReloadJob(models.Model):
    """Har bir PythonAnywhere akkauntiga biriktirilgan cron-job.org reload vazifasi."""

    RELOAD_INTERVALS = [(7, "Har 1 haftada"), (14, "Har 2 haftada")]

    account = models.OneToOneField(Account, on_delete=models.CASCADE, related_name="reload_job")
    cron_account = models.ForeignKey(
        CronJobAccount, on_delete=models.SET_NULL, null=True, blank=True, related_name="jobs"
    )
    job_id = models.PositiveBigIntegerField(null=True, blank=True)
    interval_days = models.PositiveIntegerField(default=7, choices=RELOAD_INTERVALS)
    target_url = models.URLField(max_length=500, blank=True)
    enabled = models.BooleanField(default=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"AutoReload: {self.account.username} ({self.interval_days} kun)"


class ProvisionJob(models.Model):
    """Admin paneldan fonda ochilayotgan PythonAnywhere akkauntlar jarayoni."""

    STATUS = [
        ("running", "Jarayonda"),
        ("done", "Tayyor"),
        ("error", "Xato"),
    ]

    title = models.CharField(max_length=100)
    total = models.PositiveIntegerField(default=1)
    done = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=12, choices=STATUS, default="running")
    log = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]

    def __str__(self):
        return f"{self.title} ({self.done}/{self.total})"


@receiver(post_delete, sender=Video)
def delete_video_files(sender, instance, **kwargs):
    """Video o'chirilganda yuklangan asl fayl va vaqtinchalik segmentlar ham diskdan o'chadi."""
    if instance.source:
        instance.source.delete(save=False)
    if instance.thumbnail:
        instance.thumbnail.delete(save=False)
    shutil.rmtree(Path(settings.HLS_WORK_DIR) / instance.uid, ignore_errors=True)
    if instance.source_key or instance.thumbnail_key:
        from . import r2

        if r2.enabled():
            for key in (instance.source_key, instance.thumbnail_key):
                if not key:
                    continue
                try:
                    r2.delete(key)
                except Exception:
                    pass  # R2'ga ulanib bo'lmasa ham video o'chirilaversin


class NotificationSettings(models.Model):
    """Admin paneldan sozlanadigan Telegram xabarnomalari (bitta yozuv)."""

    enabled = models.BooleanField("Yoqilgan", default=True)
    bot_token = models.CharField(
        "Bot token",
        max_length=128,
        blank=True,
        help_text="@BotFather bergan token. Bo'sh qoldirilsa TELEGRAM_BOT_TOKEN muhit o'zgaruvchisi ishlatiladi.",
    )
    chat_id = models.CharField(
        "Chat ID",
        max_length=64,
        blank=True,
        help_text="Xabar boradigan chat/kanal ID (masalan 123456789 yoki -100...). "
        "Bo'sh bo'lsa TELEGRAM_ADMIN_ID ishlatiladi. Botga avval /start yozing.",
    )
    admin_ids = models.CharField(
        "Admin Telegram ID(lar)",
        max_length=255,
        blank=True,
        help_text="Botni boshqaradigan va videolarni tasdiqlaydigan adminlar ID'si, vergul bilan "
        "(masalan 123456789, 987654321). ID'ni bilish uchun botga /id yozing. "
        "Bo'sh bo'lsa TELEGRAM_ADMIN_ID ishlatiladi.",
    )
    moderation_enabled = models.BooleanField(
        "Videolarni admin tasdiqlasin",
        default=True,
        help_text="Yoqilgan bo'lsa ilovadan yuklangan video bot orqali tasdiqlangandan keyin lentaga chiqadi.",
    )
    notify_new_server = models.BooleanField("Yangi server yaratilganda", default=True)
    notify_server_error = models.BooleanField("Server yaratishda xato bo'lganda", default=True)
    import_owner = models.ForeignKey(
        AppUser,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name="Bot orqali yuklangan kinolar kanali",
        help_text="Botga yuborilgan kinolar shu foydalanuvchi (kanal) nomidan chiqadi. "
        "Bo'sh bo'lsa «Tomosha Kino» avtomatik yaratiladi.",
    )
    # Katta fayllar MTProto orqali yuklanadi; bot sessiyasi qayta login qilmaslik uchun saqlanadi.
    mtproto_session = models.TextField(blank=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Telegram xabarnoma sozlamasi"
        verbose_name_plural = "Telegram xabarnoma sozlamalari"

    def __str__(self):
        return "Telegram xabarnomalari"

    def admin_id_list(self):
        ids = []
        for part in re.split(r"[\s,;]+", self.admin_ids or ""):
            if part.lstrip("-").isdigit():
                ids.append(int(part))
        if not ids and settings.TELEGRAM_ADMIN_ID:
            ids.append(settings.TELEGRAM_ADMIN_ID)
        return ids

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


def _default_auto_quota():
    return settings.PA_AUTO_QUOTA_MB


INTERVAL_MIN_MINUTES = 10
INTERVAL_MAX_MINUTES = 30 * 24 * 60


def format_interval(minutes):
    """50 → "50 daqiqa", 60 → "1 soat", 90 → "1 soat 30 daqiqa"."""
    hours, mins = divmod(int(minutes), 60)
    parts = ([f"{hours} soat"] if hours else []) + ([f"{mins} daqiqa"] if mins else [])
    return " ".join(parts) or "0 daqiqa"


class AutoProvisionSettings(models.Model):
    """Jadval bo'yicha avtomatik yangi server (PythonAnywhere akkaunt) yaratish (bitta yozuv)."""

    enabled = models.BooleanField("Yoqilgan", default=False)
    interval_minutes = models.PositiveIntegerField(
        "Har necha daqiqada",
        default=60,
        validators=[MinValueValidator(INTERVAL_MIN_MINUTES), MaxValueValidator(INTERVAL_MAX_MINUTES)],
        help_text="Daqiqada: 50 — har 50 daqiqada, 60 — har soatda, 1440 — kuniga bitta yangi server.",
    )
    quota_mb = models.PositiveIntegerField(
        "Hajm (MB)", default=_default_auto_quota, help_text="Yangi serverga ajratiladigan joy."
    )
    setup_cron = models.BooleanField(
        "Avto-reload cronjob ulansin", default=True, help_text="Server uxlab qolmasligi uchun."
    )
    max_accounts = models.PositiveIntegerField(
        "Ko'pi bilan nechta avto-server",
        default=0,
        help_text="Avtomatik yaratilgan serverlar soni shunga yetsa to'xtaydi. 0 — cheklanmagan.",
    )
    last_run_at = models.DateTimeField("Oxirgi ishga tushish", null=True, blank=True, editable=False)
    last_result = models.CharField("Oxirgi natija", max_length=255, blank=True, editable=False)

    class Meta:
        verbose_name = "Avto server yaratish (jadval)"
        verbose_name_plural = "Avto server yaratish (jadval)"

    def __str__(self):
        return f"Har {format_interval(self.interval_minutes)}da" if self.enabled else "O'chirilgan"

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class Category(models.Model):
    """Admin boshqaradigan kategoriya: bosh ekran chiplari, yuklash ro'yxati va musiqa janrlari.

    Video/trekda kategoriya `name` (o'zbekcha nom) matni sifatida saqlanadi, shuning uchun
    nomni o'zgartirsangiz eski videolar eski nom bilan qoladi.
    """

    KIND = [("video", "Video"), ("music", "Musiqa (janr)")]

    name = models.CharField("Nomi (o'zbekcha)", max_length=100)
    name_ru = models.CharField("Ruscha", max_length=100, blank=True)
    name_en = models.CharField("Inglizcha", max_length=100, blank=True)
    kind = models.CharField("Turi", max_length=10, choices=KIND, default="video")
    icon = models.CharField(
        "Belgi", max_length=40, blank=True, help_text="Ixtiyoriy emoji, masalan 🎬 yoki ⚽️."
    )
    order = models.PositiveIntegerField("Tartib", default=0, help_text="Kichigi oldinda turadi.")
    enabled = models.BooleanField("Faol", default=True, help_text="O'chirilsa ilovada umuman ko'rinmaydi.")
    show_on_home = models.BooleanField("Bosh ekranda", default=True)
    allow_upload = models.BooleanField("Yuklashda tanlash mumkin", default=True)

    class Meta:
        ordering = ["kind", "order", "name"]
        verbose_name = "Kategoriya"
        verbose_name_plural = "Kategoriyalar"
        constraints = [models.UniqueConstraint(fields=["kind", "name"], name="unique_category_name")]

    def __str__(self):
        return f"{self.icon} {self.name}".strip()


class Playlist(models.Model):
    VISIBILITY = [
        ("public", "Ochiq"),
        ("unlisted", "Havola orqali"),
        ("private", "Faqat men"),
    ]

    uid = models.CharField(max_length=12, unique=True, default=new_uid, editable=False)
    owner = models.ForeignKey(AppUser, on_delete=models.CASCADE, related_name="playlists")
    title = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    visibility = models.CharField(max_length=10, choices=VISIBILITY, default="public")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        verbose_name = "Playlist"
        verbose_name_plural = "Playlistlar"

    def __str__(self):
        return self.title


class PlaylistItem(models.Model):
    playlist = models.ForeignKey(Playlist, on_delete=models.CASCADE, related_name="items")
    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="playlist_items")
    position = models.PositiveIntegerField(default=0)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "added_at"]
        constraints = [models.UniqueConstraint(fields=["playlist", "video"], name="unique_playlist_video")]


class Track(models.Model):
    """Musiqa treki: audio fayl va muqova R2'da, ilova ularni muddatli havola bilan o'qiydi."""

    STATUS = [("new", "Yuklanmoqda"), ("ready", "Tayyor")]
    MODERATION = [
        ("pending", "Tasdiq kutilmoqda"),
        ("approved", "Tasdiqlangan"),
        ("rejected", "Rad etilgan"),
    ]

    uid = models.CharField(max_length=12, unique=True, default=new_uid, editable=False)
    owner = models.ForeignKey(AppUser, on_delete=models.CASCADE, related_name="tracks")
    title = models.CharField(max_length=200)
    artist = models.CharField(max_length=120)
    album = models.CharField(max_length=120, blank=True)
    genre = models.CharField(max_length=100, blank=True)
    duration_seconds = models.FloatField(null=True, blank=True)
    # Qo'shiq matni: oddiy matn yoki vaqt belgili subtitr (LRC "[01:23.45] ..." yoki SRT).
    lyrics = models.TextField("Qo'shiq matni", blank=True, default="")
    clip = models.ForeignKey(
        Video,
        verbose_name="Klip (video)",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="clip_tracks",
    )
    audio_key = models.CharField(max_length=500, editable=False)
    audio_size = models.PositiveBigIntegerField(default=0, editable=False)
    cover_key = models.CharField(max_length=500, blank=True, editable=False)
    status = models.CharField(max_length=10, choices=STATUS, default="new", editable=False)
    moderation = models.CharField("Moderatsiya", max_length=10, choices=MODERATION, default="pending")
    play_count = models.PositiveIntegerField(default=0, editable=False)
    like_count = models.PositiveIntegerField(default=0, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Trek"
        verbose_name_plural = "Musiqa (treklar)"

    def __str__(self):
        return f"{self.artist} — {self.title}"


class TrackLike(models.Model):
    user = models.ForeignKey(AppUser, on_delete=models.CASCADE, related_name="track_likes")
    track = models.ForeignKey(Track, on_delete=models.CASCADE, related_name="likes")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["user", "track"], name="unique_track_like")]


class CatalogTitle(models.Model):
    """Kino katalogi (uzmovi.net'dan yig'ilgan kinolar.db). `id` — captiondagi "Kod"."""

    KIND = [("film", "Film"), ("serial", "Serial")]
    id = models.PositiveIntegerField("Kod", primary_key=True)
    kind = models.CharField("Turi", max_length=6, choices=KIND, default="film", db_index=True)
    title = models.CharField("Nomi", max_length=200, db_index=True)
    alt_title = models.CharField("Asl nomi", max_length=200, blank=True)
    year = models.PositiveSmallIntegerField("Yili", null=True, blank=True)
    imdb = models.FloatField("IMDb", null=True, blank=True)
    poster_url = models.URLField("Poster", max_length=300, blank=True)
    description = models.TextField("Tavsif", blank=True)
    duration_text = models.CharField("Davomiyligi", max_length=40, blank=True)
    language = models.CharField("Til", max_length=80, blank=True)
    genres = models.JSONField("Janrlar", default=list, blank=True)
    countries = models.JSONField("Davlatlar", default=list, blank=True)
    source_url = models.URLField("Manba", max_length=300, blank=True)

    class Meta:
        verbose_name = "Katalogdagi kino"
        verbose_name_plural = "Kino katalogi"
        ordering = ["id"]

    def __str__(self):
        return f"{self.id} · {self.title}" + (f" ({self.year})" if self.year else "")


class TelegramImport(models.Model):
    """Admin botga yuborgan video: navbat → yuklab olish (R2) → qayta ishlash."""

    STATUS = [
        ("queued", "Navbatda"),
        ("downloading", "Yuklab olinmoqda"),
        ("done", "Saqlandi"),
        ("failed", "Xato"),
        ("duplicate", "Takror"),
    ]
    chat_id = models.BigIntegerField()
    message_id = models.BigIntegerField()
    status_message_id = models.BigIntegerField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=STATUS, default="queued", db_index=True)
    caption = models.TextField(blank=True)
    file_id = models.CharField(max_length=255)
    file_name = models.CharField(max_length=255, blank=True)
    mime_type = models.CharField(max_length=100, blank=True)
    file_size = models.PositiveBigIntegerField(default=0)
    duration = models.PositiveIntegerField(null=True, blank=True)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    # Captiondan aniqlangan ma'lumot
    code = models.PositiveIntegerField(null=True, blank=True)
    title = models.CharField(max_length=200, blank=True)
    episode = models.PositiveIntegerField(null=True, blank=True)
    quality = models.CharField(max_length=20, blank=True)
    catalog = models.ForeignKey(CatalogTitle, null=True, blank=True, on_delete=models.SET_NULL)
    downloaded = models.PositiveBigIntegerField(default=0)
    error = models.TextField(blank=True)
    video = models.ForeignKey(Video, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Botdan yuklangan video"
        verbose_name_plural = "Botdan yuklangan videolar"
        ordering = ["-id"]
        constraints = [models.UniqueConstraint(fields=["chat_id", "message_id"], name="unique_tg_import_message")]

    def __str__(self):
        return self.title or self.file_name or f"#{self.pk}"


class SttSubmission(models.Model):
    """Video yoki trek audiosining STT dataset API'siga yuborilgani (o'zbek STT modelini o'qitish uchun).

    Bitta audio 25 MB dan katta bo'lsa, ≤ 20 daqiqalik qismlarga bo'linadi: har qism alohida yozuv
    (part=2, 3, ...; external_id oxirida ":p2"). Natija (segments) API'dan muntazam olinadi.
    """

    STATUS = [
        ("not_sent", "Yuborilmagan"),
        ("sending", "Yuborilmoqda"),
        ("queued", "Navbatda"),
        ("processing", "Ishlanmoqda"),
        ("pending", "Tekshiruvda"),
        ("reviewed", "Tekshirildi"),
        ("rejected", "Rad etildi"),
        ("failed", "Xato"),
        ("deleted", "O'chirilgan"),
    ]
    ACTIVE = ("sending", "queued", "processing", "pending")

    video = models.ForeignKey(
        Video, null=True, blank=True, on_delete=models.SET_NULL, related_name="stt_submissions"
    )
    track = models.ForeignKey(
        "Track", null=True, blank=True, on_delete=models.SET_NULL, related_name="stt_submissions"
    )
    part = models.PositiveSmallIntegerField(default=1)
    offset_seconds = models.FloatField(default=0)  # qism asl audioning qayeridan boshlanadi
    duration_seconds = models.FloatField(null=True, blank=True)
    kind = models.CharField(max_length=20, default="speech")
    title = models.CharField(max_length=255, blank=True)  # obyekt o'chsa ham ro'yxatda ko'rinsin
    sent_text_segments = models.PositiveIntegerField(default=0)  # biz yuborgan matnli bo'laklar

    external_id = models.CharField(max_length=80, unique=True)
    remote_id = models.CharField(max_length=40, blank=True, db_index=True)
    audio_key = models.CharField(max_length=300, blank=True)  # R2: chiqarilgan opus (pleer uchun)

    status = models.CharField(max_length=12, choices=STATUS, default="not_sent", db_index=True)
    error = models.TextField(blank=True)

    segments = models.JSONField(default=list, blank=True)
    approved_count = models.PositiveIntegerField(default=0)
    rejected_count = models.PositiveIntegerField(default=0)
    pending_count = models.PositiveIntegerField(default=0)
    approved_seconds = models.FloatField(default=0)
    match_avg = models.FloatField(null=True, blank=True)

    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    remote_updated_at = models.BigIntegerField(null=True, blank=True)  # API'dagi unix vaqt

    class Meta:
        ordering = ["-submitted_at", "-id"]
        verbose_name = "STT dataset"
        verbose_name_plural = "STT dataset"

    def __str__(self):
        return self.external_id

    @property
    def is_active(self):
        return self.status in self.ACTIVE

    @property
    def segment_total(self):
        return self.approved_count + self.rejected_count + self.pending_count


class SttConsent(models.Model):
    """Ilova foydalanuvchisining ovozini STT dataset'iga berishga roziligi (o'qib berish uchun shart)."""

    user = models.OneToOneField(AppUser, on_delete=models.CASCADE, related_name="stt_consent")
    agreed_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    @property
    def active(self):
        return self.revoked_at is None

    def __str__(self):
        return f"{self.user} — {'rozi' if self.active else 'qaytarib olgan'}"


class SttCrowdAction(models.Model):
    """Ilovadagi har bir tekshirish javobi, o'qilgan gap va qo'shilgan gaplar jurnali."""

    KIND = (
        ("review", "Tekshirish"),
        ("read", "O'qib berish"),
        ("read_skip", "Gapni o'tkazish"),
        ("prompts", "Gap qo'shish"),
        ("consent", "Rozilik"),
    )

    user = models.ForeignKey(AppUser, on_delete=models.CASCADE, related_name="stt_actions")
    kind = models.CharField(max_length=16, choices=KIND)
    ref = models.CharField("Bo'lak / gap ID", max_length=32, blank=True)
    action = models.CharField(max_length=16, blank=True)
    text = models.TextField(blank=True)
    result = models.CharField(max_length=32, blank=True)
    seconds = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["user", "created_at"])]

    def __str__(self):
        return f"{self.get_kind_display()} {self.ref} {self.result}"
