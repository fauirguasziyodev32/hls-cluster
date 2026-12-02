import secrets
import shutil
import uuid
from pathlib import Path

from django.conf import settings
from django.db import models
from django.db.models import Sum
from django.db.models.signals import post_delete
from django.dispatch import receiver


def new_uid():
    return uuid.uuid4().hex[:12]


def new_secret():
    return secrets.token_hex(24)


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
    source = models.FileField(upload_to="sources/", blank=True, help_text="Faylni shu yerdan yuklang ...")
    source_path = models.CharField(
        max_length=500, blank=True, help_text="... yoki shu kompyuterdagi to'liq yo'lini yozing (katta fayllar uchun qulay)"
    )
    source_key = models.CharField(
        max_length=300, blank=True, help_text="R2'dagi fayl kaliti. Yuqoridagi yuklash oynasi o'zi to'ldiradi."
    )
    transcode = models.BooleanField(
        default=False, help_text="Video H.264/AAC bo'lmasa belgilang (sekinroq, lekin hamma brauzerda o'ynaydi)"
    )
    status = models.CharField(max_length=12, choices=STATUS, default="new", editable=False)
    log = models.TextField(blank=True, editable=False)
    playlist = models.TextField(blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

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
    shutil.rmtree(Path(settings.HLS_WORK_DIR) / instance.uid, ignore_errors=True)
    if instance.source_key:
        from . import r2

        try:
            if r2.enabled():
                r2.delete(instance.source_key)
        except Exception:
            pass  # R2'ga ulanib bo'lmasa ham video o'chirilaversin
