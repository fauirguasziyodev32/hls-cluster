"""Profil rasmlari (avatar): Cloudflare R2'da saqlanadi."""
import uuid

import requests
from django.utils import timezone

from . import r2

MAX_BYTES = 5 * 1024 * 1024

# Fayl turi kengaytmaga emas, birinchi baytlarga qarab aniqlanadi.
_SIGNATURES = (
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
)


class AvatarError(Exception):
    pass


def sniff(content):
    for magic, mime, ext in _SIGNATURES:
        if content.startswith(magic):
            return mime, ext
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp", "webp"
    raise AvatarError("Faqat JPEG, PNG yoki WEBP rasm yuklash mumkin")


def save(user, content):
    """Rasmni R2'ga yuklaydi va eskisini o'chiradi."""
    if not r2.enabled():
        raise AvatarError("Rasm saqlash (R2) serverda sozlanmagan")
    if not content:
        raise AvatarError("Rasm bo'sh")
    if len(content) > MAX_BYTES:
        raise AvatarError("Rasm 5 MB dan katta bo'lmasin")
    mime, ext = sniff(content)
    key = f"avatars/{user.pk}/{uuid.uuid4().hex}.{ext}"
    r2.put_bytes(key, content, mime)
    old = user.avatar_key
    user.avatar_key = key
    user.avatar_updated_at = timezone.now()
    user.save(update_fields=["avatar_key", "avatar_updated_at", "updated_at"])
    _delete_quietly(old)


def remove(user):
    old = user.avatar_key
    user.avatar_key = ""
    user.avatar_updated_at = timezone.now()
    user.save(update_fields=["avatar_key", "avatar_updated_at", "updated_at"])
    _delete_quietly(old)


def import_from_url(user, url):
    """Google profil rasmini (faqat avatar hali yo'q bo'lsa) R2'ga ko'chiradi. Xato — e'tiborsiz."""
    if user.avatar_key or not url or not url.startswith("https://"):
        return
    try:
        resp = requests.get(url, timeout=10, stream=True)
        resp.raise_for_status()
        content = resp.raw.read(MAX_BYTES + 1, decode_content=True)
        save(user, content)
    except (requests.RequestException, AvatarError, r2.R2Error, OSError):
        pass


def _delete_quietly(key):
    if key:
        try:
            r2.delete(key)
        except r2.R2Error:
            pass
