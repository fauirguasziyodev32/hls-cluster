"""Mobil API: musiqa (treklar).

Audio va muqova to'g'ridan-to'g'ri R2'ga yuklanadi (presigned PUT), server faylni
qayta ishlamaydi — tinglash ham R2'dan muddatli havola orqali. Trekka klip sifatida
egasining videosi biriktirilishi mumkin.
"""
import logging
import re
import uuid
from pathlib import Path

from django.conf import settings
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt

from . import r2, telegram_bot
from .catalog_api import resolve_category
from .mobile_api import _avatar_url, _json_body, _method_not_allowed, _require_user, _video_data
from .models import NotificationSettings, Track, TrackLike, Video

log = logging.getLogger(__name__)

AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus"}
COVER_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
MAX_COVER_BYTES = 5 * 1024 * 1024
STREAM_EXPIRES = 12 * 3600


def _max_audio_bytes():
    return settings.MUSIC_MAX_UPLOAD_MB * 1024 * 1024


def _visible(track, user):
    if track.owner_id == user.pk:
        return True
    return track.status == "ready" and track.moderation == "approved"


def _clip_data(request, track, user):
    clip = track.clip
    if clip is None or clip.status != "ready":
        return None
    if clip.owner_id != user.pk and not (clip.moderation == "approved" and clip.visibility == "public"):
        return None
    data = _video_data(request, clip, user)
    return {k: data[k] for k in ("uid", "title", "thumbnail_url", "duration_seconds", "playlist_url")}


MAX_LYRICS_CHARS = 20000
_SRT_TIME = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->")
_LRC_LINE = re.compile(r"^\s*\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]", re.M)


def normalize_lyrics(text):
    """Qo'shiq matnini saqlashga tayyorlaydi.
    SRT subtitr kelsa — LRC ko'rinishiga o'tkaziladi ("[mm:ss.xx] satr"), shunda ilova
    bitta formatni sinxron ko'rsatadi. Oddiy matn va LRC o'zgarishsiz qoladi."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not _SRT_TIME.search(text):
        return text
    lines = []
    for block in re.split(r"\n\s*\n", text):
        match = _SRT_TIME.search(block)
        if not match:
            continue
        h, m, sec, ms = match.groups()
        start = int(h) * 3600 + int(m) * 60 + int(sec) + int(ms.ljust(3, "0")) / 1000
        body_lines = block[match.end():].split("\n")[1:]
        body = " ".join(line.strip() for line in body_lines if line.strip())
        body = re.sub(r"<[^>]+>", "", body)  # <i>...</i> kabi teglar
        minutes, seconds = divmod(start, 60)
        lines.append(f"[{int(minutes):02d}:{seconds:05.2f}] {body}")
    return "\n".join(lines)


def lyrics_synced(text):
    return bool(_LRC_LINE.search(text or ""))


def track_data(request, track, user, full=False):
    liked = getattr(track, "liked_by_user", None)
    if liked is None:
        liked = track.likes.filter(user=user).exists()
    playable = track.status == "ready" and r2.enabled()
    return {
        "uid": track.uid,
        "title": track.title,
        "artist": track.artist,
        "album": track.album,
        "genre": track.genre,
        "duration_seconds": track.duration_seconds,
        "status": track.status,
        "moderation": track.moderation,
        "play_count": track.play_count,
        "like_count": track.like_count,
        "liked": liked,
        "stream_url": r2.presign_get(track.audio_key, expires=STREAM_EXPIRES) if playable else None,
        "cover_url": request.build_absolute_uri(reverse("mobile-track-cover", kwargs={"uid": track.uid}))
        if track.cover_key
        else None,
        "clip": _clip_data(request, track, user),
        "has_lyrics": bool(track.lyrics),
        "lyrics_synced": lyrics_synced(track.lyrics),
        "owner": {
            "user_id": str(track.owner_id),
            "name": str(track.owner),
            "avatar_url": _avatar_url(request, track.owner_id, track.owner.avatar_key, track.owner.avatar_updated_at),
        },
        "created_at": track.created_at.isoformat(),
        # Matn katta bo'lishi mumkin — faqat bitta trek so'ralganda yuboriladi.
        **({"lyrics": track.lyrics} if full else {}),
    }


def _with_likes(queryset, user):
    return queryset.select_related("owner", "clip").annotate(
        liked_by_user=Exists(TrackLike.objects.filter(user=user, track_id=OuterRef("pk")))
    )


def _text(data, name, limit, required=False):
    value = data.get(name, "")
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError(f"{name} matn bo'lishi kerak")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{name} kerak")
    if len(value) > limit:
        raise ValueError(f"{name} {limit} belgidan oshmasin")
    return value


def _own_clip(user, uid):
    if not uid:
        return None
    clip = Video.objects.filter(uid=str(uid), owner=user).first()
    if clip is None:
        raise ValueError("Klip uchun faqat o'zingiz yuklagan videoni tanlash mumkin")
    return clip


def _duration(value):
    if value in (None, ""):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ValueError("duration_seconds son bo'lishi kerak") from None
    if not 0 < value <= 4 * 3600:
        raise ValueError("duration_seconds 0..14400 oralig'ida bo'lsin")
    return value


@csrf_exempt
def api_tracks(request):
    """GET ?q=&genre=&owner=UUID&mine=1&liked=1&sort=new|popular&page=&page_size="""
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "GET":
        return _method_not_allowed(["GET"])
    tracks = Track.objects.all()
    if request.GET.get("mine") in {"1", "true"}:
        tracks = tracks.filter(owner=user).exclude(status="new")
    else:
        tracks = tracks.filter(status="ready", moderation="approved")
    if request.GET.get("liked") in {"1", "true"}:
        tracks = tracks.filter(likes__user=user)
    owner = request.GET.get("owner", "").strip()
    if owner:
        try:
            tracks = tracks.filter(owner_id=uuid.UUID(owner))
        except ValueError:
            return JsonResponse({"error": "owner noto'g'ri"}, status=400)
    query = request.GET.get("q", "").strip()
    if query:
        tracks = tracks.filter(Q(title__icontains=query) | Q(artist__icontains=query) | Q(album__icontains=query))
    genre = request.GET.get("genre", "").strip()
    if genre:
        tracks = tracks.filter(genre__iexact=genre)
    order = ["-play_count", "-created_at"] if request.GET.get("sort") == "popular" else ["-created_at"]
    tracks = _with_likes(tracks, user).order_by(*order, "-pk")
    try:
        number = int(request.GET.get("page", "1"))
        size = int(request.GET.get("page_size", "30"))
    except ValueError:
        return JsonResponse({"error": "page va page_size butun son bo'lishi kerak"}, status=400)
    if number < 1 or not 1 <= size <= 100:
        return JsonResponse({"error": "page >= 1 va page_size 1..100 bo'lishi kerak"}, status=400)
    page = Paginator(tracks, size).get_page(number)
    return JsonResponse(
        {
            "count": page.paginator.count,
            "page": page.number,
            "results": [track_data(request, t, user) for t in page.object_list],
        }
    )


@csrf_exempt
def api_track_upload(request):
    """POST {filename, size_bytes, title, artist, album?, genre?, duration_seconds?,
    cover?: {filename, size_bytes}, clip_uid?} → R2'ga PUT havolalari."""
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "POST":
        return _method_not_allowed(["POST"])
    if settings.REQUIRE_EMAIL_VERIFICATION and not user.email_verified:
        return JsonResponse({"error": "Musiqa yuklash uchun emailni tasdiqlang"}, status=403)
    if not r2.enabled():
        return JsonResponse({"error": "Musiqa yuklash uchun R2 sozlanmagan"}, status=503)
    data = _json_body(request)
    if data is None:
        return JsonResponse({"error": "JSON object yuboring"}, status=400)
    filename = data.get("filename")
    size = data.get("size_bytes")
    if not isinstance(filename, str) or Path(filename).suffix.lower() not in AUDIO_EXTENSIONS:
        return JsonResponse({"error": "MP3, M4A, AAC, WAV, FLAC, OGG yoki OPUS fayl yuboring"}, status=400)
    if not isinstance(size, int) or isinstance(size, bool) or size < 1:
        return JsonResponse({"error": "size_bytes musbat butun son bo'lishi kerak"}, status=400)
    if size > _max_audio_bytes():
        return JsonResponse({"error": f"Fayl limiti {settings.MUSIC_MAX_UPLOAD_MB} MB"}, status=413)
    try:
        title = _text(data, "title", 200, required=True)
        artist = _text(data, "artist", 120, required=True)
        album = _text(data, "album", 120)
        genre, error = resolve_category(_text(data, "genre", 100), kind="music")
        if error:
            raise ValueError(error)
        duration = _duration(data.get("duration_seconds"))
        clip = _own_clip(user, data.get("clip_uid"))
        lyrics = normalize_lyrics(_text(data, "lyrics", MAX_LYRICS_CHARS * 2))
        if len(lyrics) > MAX_LYRICS_CHARS:
            raise ValueError(f"Qo'shiq matni {MAX_LYRICS_CHARS} belgidan oshmasin")
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    cover = data.get("cover")
    cover_ext = None
    if cover is not None:
        if not isinstance(cover, dict):
            return JsonResponse({"error": "cover {filename, size_bytes} bo'lishi kerak"}, status=400)
        cover_ext = Path(str(cover.get("filename") or "")).suffix.lower()
        cover_size = cover.get("size_bytes")
        if cover_ext not in COVER_TYPES:
            return JsonResponse({"error": "Muqova JPG, PNG yoki WebP bo'lsin"}, status=400)
        if not isinstance(cover_size, int) or not 0 < cover_size <= MAX_COVER_BYTES:
            return JsonResponse({"error": "Muqova 5 MB dan oshmasin"}, status=400)

    track = Track(
        owner=user,
        title=title,
        artist=artist,
        album=album,
        genre=genre,
        duration_seconds=duration,
        lyrics=lyrics,
        clip=clip,
        audio_size=size,
        audio_key="music/" + r2.new_key(filename).split("/", 1)[1],
    )
    if cover_ext:
        track.cover_key = f"covers/tracks/{track.uid}{cover_ext}"
    track.save()
    response = {
        "track": track_data(request, track, user),
        "upload": {
            "method": "PUT",
            "url": r2.presign_put(track.audio_key),
            "headers": {"Content-Type": "application/octet-stream"},
        },
        "complete_url": request.build_absolute_uri(reverse("mobile-track-complete", kwargs={"uid": track.uid})),
    }
    if cover_ext:
        response["cover_upload"] = {
            "method": "PUT",
            "url": r2.presign_put(track.cover_key),
            "headers": {"Content-Type": COVER_TYPES[cover_ext]},
        }
    return JsonResponse(response, status=201)


def _delete_objects(track):
    for key in (track.audio_key, track.cover_key):
        if key:
            try:
                r2.delete(key)
            except r2.R2Error as exc:
                log.warning("R2'dan o'chirilmadi (%s): %s", key, exc)


@csrf_exempt
def api_track_complete(request, uid):
    """Fayl R2'ga yuklangach chaqiriladi: tekshiradi va trekni tasdiqqa yuboradi."""
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "POST":
        return _method_not_allowed(["POST"])
    track = get_object_or_404(Track.objects.select_related("owner", "clip"), uid=uid, owner=user)
    if track.status == "ready":
        return JsonResponse({"track": track_data(request, track, user)})
    try:
        size = r2.object_size(track.audio_key)
    except r2.R2Error as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    if not size:
        return JsonResponse({"error": "Audio fayl R2'ga hali yuklanmagan"}, status=409)
    if size > _max_audio_bytes():
        _delete_objects(track)
        track.delete()
        return JsonResponse({"error": f"Fayl limiti {settings.MUSIC_MAX_UPLOAD_MB} MB"}, status=413)
    if track.cover_key:
        try:
            if not r2.object_size(track.cover_key):
                track.cover_key = ""  # muqova yuklanmagan bo'lsa ham trek chiqaveradi
        except r2.R2Error:
            track.cover_key = ""
    track.audio_size = size
    track.status = "ready"
    track.moderation = "pending" if NotificationSettings.load().moderation_enabled else "approved"
    track.save(update_fields=["audio_size", "status", "moderation", "cover_key"])
    if track.moderation == "pending":
        try:
            telegram_bot.send_track_moderation_request(track)
        except Exception as exc:  # noqa: BLE001 — xabar ketmasa ham trek saqlanadi
            log.warning("Trek tasdiq so'rovi yuborilmadi: %s", exc)
    return JsonResponse({"track": track_data(request, track, user)})


@csrf_exempt
def api_track_detail(request, uid):
    """GET — trek (matni bilan); PATCH (egasi) — title/artist/album/genre/clip_uid/lyrics; DELETE (egasi)."""
    user, denied = _require_user(request)
    if denied:
        return denied
    track = Track.objects.select_related("owner", "clip").filter(uid=uid).first()
    if track is None or not _visible(track, user):
        return JsonResponse({"error": "Trek topilmadi"}, status=404)
    if request.method in {"PATCH", "DELETE"} and track.owner_id != user.pk:
        return JsonResponse({"error": "Faqat egasi o'zgartira oladi"}, status=403)
    if request.method == "DELETE":
        _delete_objects(track)
        track.delete()
        return JsonResponse({"deleted": True})
    if request.method == "PATCH":
        data = _json_body(request)
        if data is None:
            return JsonResponse({"error": "JSON object yuboring"}, status=400)
        try:
            for name, limit, required in (("title", 200, True), ("artist", 120, True), ("album", 120, False)):
                if name in data:
                    setattr(track, name, _text(data, name, limit, required))
            if "genre" in data:
                genre, error = resolve_category(_text(data, "genre", 100), kind="music")
                if error:
                    raise ValueError(error)
                track.genre = genre
            if "clip_uid" in data:
                track.clip = _own_clip(user, data.get("clip_uid"))
            if "lyrics" in data:
                lyrics = normalize_lyrics(_text(data, "lyrics", MAX_LYRICS_CHARS * 2))
                if len(lyrics) > MAX_LYRICS_CHARS:
                    raise ValueError(f"Qo'shiq matni {MAX_LYRICS_CHARS} belgidan oshmasin")
                track.lyrics = lyrics
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        track.save()
        return JsonResponse({"track": track_data(request, track, user, full=True)})
    if request.method != "GET":
        return _method_not_allowed(["GET", "PATCH", "DELETE"])
    return JsonResponse({"track": track_data(request, track, user, full=True)})


def api_track_cover(request, uid):
    user, denied = _require_user(request)
    if denied:
        return denied
    track = Track.objects.filter(uid=uid).exclude(cover_key="").first()
    if track is None or not _visible(track, user):
        return JsonResponse({"error": "Muqova topilmadi"}, status=404)
    if not r2.enabled():
        return JsonResponse({"error": "R2 sozlanmagan"}, status=503)
    response = redirect(r2.presign_get(track.cover_key, expires=3600))
    response["Cache-Control"] = "private, max-age=3000"
    return response


@csrf_exempt
def api_track_like(request, uid):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method not in {"POST", "DELETE"}:
        return _method_not_allowed(["POST", "DELETE"])
    track = get_object_or_404(Track, uid=uid, status="ready")
    if not _visible(track, user):
        return JsonResponse({"error": "Trek topilmadi"}, status=404)
    with transaction.atomic():
        if request.method == "POST":
            _, created = TrackLike.objects.get_or_create(user=user, track=track)
            if created:
                Track.objects.filter(pk=track.pk).update(like_count=F("like_count") + 1)
        else:
            deleted, _ = TrackLike.objects.filter(user=user, track=track).delete()
            if deleted:
                Track.objects.filter(pk=track.pk, like_count__gt=0).update(like_count=F("like_count") - 1)
    track.refresh_from_db(fields=["like_count"])
    return JsonResponse({"liked": request.method == "POST", "like_count": track.like_count})


@csrf_exempt
def api_track_play(request, uid):
    """Tinglash boshlandi — hisoblagich (ilova har trekka bir marta yuboradi)."""
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "POST":
        return _method_not_allowed(["POST"])
    track = get_object_or_404(Track, uid=uid, status="ready")
    if not _visible(track, user):
        return JsonResponse({"error": "Trek topilmadi"}, status=404)
    Track.objects.filter(pk=track.pk).update(play_count=F("play_count") + 1)
    return JsonResponse({"ok": True})
