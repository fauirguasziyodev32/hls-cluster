import secrets
import uuid

from django.db import models
from django.db.models import Sum


def new_uid():
    return uuid.uuid4().hex[:12]


def new_secret():
    return secrets.token_hex(24)


class Account(models.Model):
    """Bitta PythonAnywhere akkaunti = bitta HLS node."""

    REGIONS = [("us", "www.pythonanywhere.com"), ("eu", "eu.pythonanywhere.com")]

    username = models.CharField(max_length=64, unique=True)
    api_token = models.CharField(max_length=128, help_text="Account -> API token sahifasidan")
    region = models.CharField(max_length=2, choices=REGIONS, default="us")
    quota_mb = models.PositiveIntegerField(default=100, help_text="Shu akkauntga video uchun ajratilgan joy")
    enabled = models.BooleanField(default=True)
    node_url = models.URLField(blank=True, help_text="Bo'sh qoldirsangiz https://<username>.pythonanywhere.com")
    node_secret = models.CharField(max_length=64, default=new_secret, editable=False)
    last_status = models.CharField(max_length=255, blank=True, editable=False)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.username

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
        return self.source_path or (self.source.path if self.source else "")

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
