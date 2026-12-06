import json
import uuid
import logging
import secrets
import smtplib
from datetime import timedelta
from pathlib import Path

import requests

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Exists, F, Max, OuterRef, Q
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from . import avatars, mailer, r2, services, social_auth, telegram_bot
from .models import (
    AppUser,
    AppUserToken,
    Follow,
    NotificationSettings,
    Video,
    VideoLike,
    WatchHistory,
)

logger = logging.getLogger(__name__)

MAX_TAGS = 20
MAX_TAG_LENGTH = 32
ALLOWED_VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}


def _json_body(request):
    try:
        body = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return None
    return body if isinstance(body, dict) else None


def _method_not_allowed(allowed):
    response = JsonResponse({"error": "Method not allowed"}, status=405)
    response["Allow"] = ", ".join(allowed)
    return response


def _require_user(request):
    authorization = request.headers.get("Authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None, JsonResponse({"error": "Bearer token kerak"}, status=401)
    token_hash = AppUser.hash_token(token.strip())
    user = AppUser.objects.filter(auth_token_hash=token_hash).first()
    if user is None:
        extra = AppUserToken.objects.select_related("user").filter(token_hash=token_hash).first()
        user = extra.user if extra else None
    if user is None:
        return None, JsonResponse({"error": "Token yaroqsiz"}, status=401)
    return user, None


# Ilova rasmni to'g'ridan-to'g'ri R2'dan oladi (serverdan o'tmasdan) — Bosh ekran tezroq.
# Havola muddatli; ilova keshda barqaror `*_url` kaliti bilan saqlaydi.
DIRECT_MEDIA_EXPIRES = 6 * 3600


def _direct_url(key):
    if not key or not r2.enabled():
        return None
    try:
        return r2.presign_get(key, expires=DIRECT_MEDIA_EXPIRES)
    except Exception:  # noqa: BLE001 — bo'lmasa ilova eski yo'l bilan oladi
        return None


def _avatar_url(request, user_id, key, updated_at):
    if not key:
        return None
    url = request.build_absolute_uri(reverse("mobile-user-avatar", kwargs={"user_id": user_id}))
    # Rasm almashganda ilova keshidan eskisi chiqmasligi uchun.
    return f"{url}?v={int(updated_at.timestamp())}" if updated_at else url


def _profile_data(user, request=None):
    return {
        "user_id": str(user.pk),
        "avatar_url": _avatar_url(request, user.pk, user.avatar_key, user.avatar_updated_at)
        if request
        else None,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "email": user.email,
        "email_verified": user.email_verified,
        "phone": user.phone,
        "can_upload": (not settings.REQUIRE_EMAIL_VERIFICATION) or user.email_verified,
        "is_admin": user.is_admin,
        "stt_access": user.is_admin or settings.STT_APP_ALL_USERS,
    }


def _video_data(request, video, user):
    liked = getattr(video, "liked_by_user", None)
    if liked is None:
        liked = video.likes.filter(user=user).exists()
    return {
        "uid": video.uid,
        "title": video.title,
        "description": video.description,
        "category": video.category,
        "language": video.language,
        "tags": video.tags,
        "visibility": video.visibility,
        "duration_seconds": video.duration_seconds,
        "is_short": video.is_short,
        "view_count": video.view_count,
        "like_count": video.like_count,
        "liked": liked,
        "status": video.status,
        # pending — admin tasdig'ini kutmoqda, approved — lentada, rejected — rad etilgan.
        "moderation": video.moderation,
        "thumbnail_url": request.build_absolute_uri(
            reverse("mobile-video-thumbnail", kwargs={"uid": video.uid})
        )
        if video.thumbnail or video.thumbnail_key
        else None,
        "thumbnail_direct_url": _direct_url(video.thumbnail_key),
        "watch_url": request.build_absolute_uri(reverse("watch", args=[video.uid]))
        if video.status == "ready" and video.moderation == "approved"
        else None,
        "playlist_url": request.build_absolute_uri(reverse("playlist", args=[video.uid]))
        if video.status == "ready"
        else None,
        "owner": {
            "user_id": str(video.owner_id),
            "name": str(video.owner),
            "avatar_url": _avatar_url(
                request, video.owner_id, video.owner.avatar_key, video.owner.avatar_updated_at
            ),
            "avatar_direct_url": _direct_url(video.owner.avatar_key),
        }
        if video.owner_id
        else None,
        "created_at": video.created_at.isoformat(),
    }


def _visible_to(video, user):
    """Egasi hammasini ko'radi; boshqalar faqat ochiq va admin tasdiqlagan videoni."""
    if video.owner_id == user.pk:
        return True
    return video.visibility == "public" and video.moderation == "approved"


def _feed_queryset(user):
    liked_videos = VideoLike.objects.filter(user=user, video_id=OuterRef("pk"))
    return (
        Video.objects.filter(status="ready", moderation="approved")
        .filter(visibility="public")
        .select_related("owner")
        .annotate(liked_by_user=Exists(liked_videos))
        .order_by("-created_at", "-pk")
    )


@csrf_exempt
def api_session(request):
    if request.method != "POST":
        return _method_not_allowed(["POST"])
    token = secrets.token_urlsafe(32)
    user = AppUser.objects.create(auth_token_hash=AppUser.hash_token(token))
    return JsonResponse(
        {
            "user_id": str(user.pk),
            "access_token": token,
            "profile": _profile_data(user, request),
        },
        status=201,
    )


@csrf_exempt
def api_social_login(request):
    """Google yoki Apple ID token bilan kirish / ro'yxatdan o'tish.

    Shu Google/Apple akkaunti (yoki tasdiqlangan email) boshqa profilga tegishli bo'lsa —
    o'sha profilga yangi token beriladi (ilova tokenni almashtiradi). Aks holda joriy mehmon
    profil shu akkauntga bog'lanadi va email tasdiqlangan hisoblanadi.
    """
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "POST":
        return _method_not_allowed(["POST"])
    data = _json_body(request)
    if data is None:
        return JsonResponse({"error": "JSON object yuboring"}, status=400)
    provider = data.get("provider")
    try:
        info = social_auth.verify(provider, data.get("id_token"))
    except social_auth.SocialAuthError as exc:
        # 401 emas: ilova 401 ni "sessiya yaroqsiz" deb tushunib, yangi mehmon ochib yuboradi.
        return JsonResponse({"error": str(exc)}, status=400)

    sub_field = f"{provider}_sub"
    first = data.get("first_name") if isinstance(data.get("first_name"), str) else ""
    last = data.get("last_name") if isinstance(data.get("last_name"), str) else ""
    first = (info["first_name"] or first).strip()[:150]
    last = (info["last_name"] or last).strip()[:150]
    email = info["email"] if info["email_verified"] else ""

    with transaction.atomic():
        owner = AppUser.objects.select_for_update().filter(**{sub_field: info["sub"]}).first()
        if owner is None and email:
            owner = (
                AppUser.objects.select_for_update()
                .filter(email__iexact=email, email_verified=True)
                .first()
            )
        target = owner or user
        setattr(target, sub_field, info["sub"])
        if email and not target.email_verified:
            target.email, target.email_verified = email, True
            target.email_verification_code_hash = ""
            target.email_verification_expires_at = None
        if first and not target.first_name:
            target.first_name = first
        if last and not target.last_name:
            target.last_name = last
        target.save()
        token = None
        picture = info.get("picture")
        if target.pk != user.pk:
            token = secrets.token_urlsafe(32)
            AppUserToken.objects.create(user=target, token_hash=AppUser.hash_token(token))

    avatars.import_from_url(target, picture)
    body = {"profile": _profile_data(target, request), "switched": token is not None}
    if token:
        body["user_id"] = str(target.pk)
        body["access_token"] = token
    return JsonResponse(body)


@csrf_exempt
def api_profile(request):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method == "GET":
        return JsonResponse({"profile": _profile_data(user, request)})
    if request.method != "PATCH":
        return _method_not_allowed(["GET", "PATCH"])

    data = _json_body(request)
    if data is None:
        return JsonResponse({"error": "JSON object yuboring"}, status=400)
    allowed = {"first_name", "last_name", "email", "phone"}
    if set(data) - allowed:
        return JsonResponse({"error": "Noma'lum profile maydoni"}, status=400)
    for field in ("first_name", "last_name", "email", "phone"):
        if field not in data:
            continue
        value = data[field]
        if not isinstance(value, str):
            return JsonResponse({"error": f"{field} matn bo'lishi kerak"}, status=400)
        value = value.strip()
        limit = {"first_name": 150, "last_name": 150, "email": 254, "phone": 32}[field]
        if len(value) > limit:
            return JsonResponse({"error": f"{field} juda uzun"}, status=400)
        if field == "email" and value:
            try:
                validate_email(value)
            except ValidationError:
                return JsonResponse({"error": "Email manzil yaroqsiz"}, status=400)
        if field == "email" and value.lower() != user.email.lower():
            user.email = value.lower()
            user.email_verified = False
            user.email_verification_code_hash = ""
            user.email_verification_expires_at = None
            user.email_verification_sent_at = None
            user.email_verification_attempts = 0
        elif field != "email":
            setattr(user, field, value)
    try:
        user.save()
    except IntegrityError:
        return JsonResponse({"error": "Bu email boshqa profilga biriktirilgan"}, status=409)
    return JsonResponse({"profile": _profile_data(user, request)})


@csrf_exempt
def api_email_verification_send(request):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "POST":
        return _method_not_allowed(["POST"])
    if not user.email:
        return JsonResponse({"error": "Avval profilga email kiriting"}, status=409)
    if user.email_verified:
        return JsonResponse({"error": "Email allaqachon tasdiqlangan"}, status=409)
    now = timezone.now()
    if user.email_verification_sent_at and now - user.email_verification_sent_at < timedelta(seconds=60):
        return JsonResponse({"error": "Yangi kodni 60 soniyadan keyin so'rang"}, status=429)
    if AppUser.objects.filter(
        email__iexact=user.email,
        email_verification_sent_at__gt=now - timedelta(seconds=60),
    ).exclude(pk=user.pk).exists():
        return JsonResponse({"error": "Bu emailga yaqinda kod yuborilgan; birozdan keyin qayta urinib ko'ring"}, status=429)

    code = f"{secrets.randbelow(1_000_000):06d}"
    user.email_verification_code_hash = make_password(code)
    user.email_verification_expires_at = now + timedelta(minutes=10)
    user.email_verification_sent_at = now
    user.email_verification_attempts = 0
    user.save(
        update_fields=[
            "email_verification_code_hash",
            "email_verification_expires_at",
            "email_verification_sent_at",
            "email_verification_attempts",
            "updated_at",
        ]
    )
    try:
        sent = mailer.send_email(
            "HLS ilovasi email tasdiqlash kodi",
            f"Tasdiqlash kodingiz: {code}\nKod 10 daqiqa davomida amal qiladi.",
            user.email,
        )
    except (OSError, smtplib.SMTPException, ValueError, requests.RequestException) as exc:
        logger.error(
            "Email tasdiqlash kodini yuborib bo'lmadi (from=%s to=%s): %r",
            settings.DEFAULT_FROM_EMAIL, user.email, exc,
        )
        sent = False
    if not sent:
        user.email_verification_code_hash = ""
        user.email_verification_expires_at = None
        user.save(update_fields=["email_verification_code_hash", "email_verification_expires_at"])
        return JsonResponse({"error": "Email yuborilmadi; server email sozlamalarini tekshiring"}, status=503)
    return JsonResponse({"sent": True, "expires_in_seconds": 600})


@csrf_exempt
def api_email_verification_confirm(request):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "POST":
        return _method_not_allowed(["POST"])
    data = _json_body(request)
    code = data.get("code") if data else None
    if not isinstance(code, str) or len(code) != 6 or not code.isdigit():
        return JsonResponse({"error": "6 xonali kod yuboring"}, status=400)
    if not user.email_verification_code_hash or not user.email_verification_expires_at:
        return JsonResponse({"error": "Avval tasdiqlash kodini so'rang"}, status=409)
    if timezone.now() >= user.email_verification_expires_at:
        user.email_verification_code_hash = ""
        user.email_verification_expires_at = None
        user.save(update_fields=["email_verification_code_hash", "email_verification_expires_at"])
        return JsonResponse({"error": "Kod muddati tugagan"}, status=410)
    if user.email_verification_attempts >= 5:
        return JsonResponse({"error": "Urinishlar limiti tugadi; yangi kod so'rang"}, status=429)
    if not check_password(code, user.email_verification_code_hash):
        user.email_verification_attempts += 1
        user.save(update_fields=["email_verification_attempts"])
        return JsonResponse({"error": "Tasdiqlash kodi noto'g'ri"}, status=400)
    if AppUser.objects.filter(email__iexact=user.email, email_verified=True).exclude(pk=user.pk).exists():
        return JsonResponse({"error": "Bu email boshqa profilga biriktirilgan"}, status=409)
    user.email_verified = True
    user.email_verification_code_hash = ""
    user.email_verification_expires_at = None
    user.email_verification_attempts = 0
    try:
        with transaction.atomic():
            user.save(
                update_fields=[
                    "email_verified",
                    "email_verification_code_hash",
                    "email_verification_expires_at",
                    "email_verification_attempts",
                    "updated_at",
                ]
            )
    except IntegrityError:
        return JsonResponse({"error": "Bu email boshqa profilga biriktirilgan"}, status=409)
    return JsonResponse({"profile": _profile_data(user, request)})


@csrf_exempt
def api_feed(request):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "GET":
        return _method_not_allowed(["GET"])
    kind = request.GET.get("kind", "home")
    if kind not in {"home", "shorts", "all"}:
        return JsonResponse({"error": "kind home, shorts yoki all bo'lishi kerak"}, status=400)
    videos = _feed_queryset(user)
    if kind == "shorts":
        videos = videos.filter(is_short=True)
    elif kind == "home":
        videos = videos.filter(is_short=False)
    query = request.GET.get("q", "").strip()
    if query:
        videos = videos.filter(title__icontains=query)
    category = request.GET.get("category", "").strip()
    if category:
        videos = videos.filter(category__iexact=category)
    # Obunalar lentasi: faqat obuna bo'lingan kanallar videolari.
    if request.GET.get("following") in {"1", "true"}:
        videos = videos.filter(owner__followers__follower=user)
    # Bitta kanal videolari.
    owner = request.GET.get("owner", "").strip()
    if owner:
        try:
            videos = videos.filter(owner_id=uuid.UUID(owner))
        except ValueError:
            return JsonResponse({"error": "owner noto'g'ri"}, status=400)
    try:
        page_number = int(request.GET.get("page", "1"))
        page_size = int(request.GET.get("page_size", "20"))
    except ValueError:
        return JsonResponse({"error": "page va page_size butun son bo'lishi kerak"}, status=400)
    if page_number < 1 or page_size < 1 or page_size > 50:
        return JsonResponse({"error": "page >= 1 va page_size 1..50 bo'lishi kerak"}, status=400)
    page = Paginator(videos, page_size).get_page(page_number)
    videos = list(page.object_list)
    services.backfill_in_background(videos)
    return JsonResponse(
        {
            "kind": kind,
            "count": page.paginator.count,
            "page": page.number,
            "page_size": page_size,
            "results": [_video_data(request, video, user) for video in videos],
        }
    )


@csrf_exempt
def api_video_detail(request, uid):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method == "DELETE":
        return _cancel_upload(user, uid)
    if request.method != "GET":
        return _method_not_allowed(["GET", "DELETE"])
    video = get_object_or_404(Video.objects.select_related("owner"), uid=uid)
    is_owner = video.owner_id == user.pk
    # Tayyor yoki tasdiqlanmagan videoni faqat egasi ko'radi (jarayonni kuzatish uchun).
    if (video.status != "ready" or video.moderation != "approved") and not is_owner:
        return JsonResponse({"error": "Video topilmadi"}, status=404)
    if video.visibility != "public" and not is_owner:
        return JsonResponse({"error": "Video topilmadi"}, status=404)
    data = _video_data(request, video, user)
    if video.status == "ready":
        services.backfill_in_background([video])
    else:
        segments = video.segments.all()
        data["processing"] = {
            "done": segments.filter(uploaded=True).count(),
            "total": segments.count(),
        }
    return JsonResponse({"video": data})


def _cancel_upload(user, uid):
    """Egasi hali ishlanmagan yuklashni bekor qiladi: R2'dagi fayl va yozuv o'chiriladi."""
    video = get_object_or_404(Video, uid=uid, owner=user)
    if video.status != "new" or services.is_running(video.pk):
        return JsonResponse({"error": "Faqat ishlanmagan yuklashni bekor qilish mumkin"}, status=409)
    try:
        services.discard_upload(video)
    except r2.R2Error as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    return JsonResponse({"deleted": True})


@csrf_exempt
def api_video_watch(request, uid):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "POST":
        return _method_not_allowed(["POST"])
    data = _json_body(request)
    if data is None:
        return JsonResponse({"error": "JSON object yuboring"}, status=400)
    progress = data.get("progress_seconds", 0)
    if not isinstance(progress, int) or isinstance(progress, bool) or progress < 0:
        return JsonResponse({"error": "progress_seconds manfiy bo'lmagan butun son bo'lishi kerak"}, status=400)
    video = get_object_or_404(Video, uid=uid, status="ready")
    if not _visible_to(video, user):
        return JsonResponse({"error": "Video topilmadi"}, status=404)
    if video.duration_seconds is not None:
        progress = min(progress, int(video.duration_seconds))
    with transaction.atomic():
        history, created = WatchHistory.objects.get_or_create(
            user=user, video=video, defaults={"progress_seconds": progress}
        )
        if created:
            Video.objects.filter(pk=video.pk).update(view_count=F("view_count") + 1)
        else:
            history.progress_seconds = progress
            history.save(update_fields=["progress_seconds", "watched_at"])
    video.refresh_from_db(fields=["view_count"])
    return JsonResponse({"view_count": video.view_count, "progress_seconds": progress})


@csrf_exempt
def api_video_like(request, uid):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method not in {"POST", "DELETE"}:
        return _method_not_allowed(["POST", "DELETE"])
    video = get_object_or_404(Video, uid=uid, status="ready")
    if not _visible_to(video, user):
        return JsonResponse({"error": "Video topilmadi"}, status=404)
    with transaction.atomic():
        if request.method == "POST":
            _, created = VideoLike.objects.get_or_create(user=user, video=video)
            if created:
                Video.objects.filter(pk=video.pk).update(like_count=F("like_count") + 1)
            liked = True
        else:
            deleted, _ = VideoLike.objects.filter(user=user, video=video).delete()
            if deleted:
                Video.objects.filter(pk=video.pk, like_count__gt=0).update(like_count=F("like_count") - 1)
            liked = False
    video.refresh_from_db(fields=["like_count"])
    return JsonResponse({"liked": liked, "like_count": video.like_count})


@csrf_exempt
def api_watch_history(request):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "GET":
        return _method_not_allowed(["GET"])
    history = (
        WatchHistory.objects.filter(user=user, video__status="ready")
        .filter(Q(video__moderation="approved") | Q(video__owner=user))
        .select_related("video", "video__owner")
        .order_by("-watched_at")
    )
    page = Paginator(history, 30).get_page(request.GET.get("page", "1"))
    return JsonResponse(
        {
            "count": page.paginator.count,
            "page": page.number,
            "results": [
                {
                    "video": _video_data(request, item.video, user),
                    "progress_seconds": item.progress_seconds,
                    "watched_at": item.watched_at.isoformat(),
                }
                for item in page.object_list
            ],
        }
    )


@csrf_exempt
def api_video_upload(request):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "POST":
        return _method_not_allowed(["POST"])
    if settings.REQUIRE_EMAIL_VERIFICATION and not user.email_verified:
        return JsonResponse({"error": "Video yuklash uchun emailni tasdiqlang"}, status=403)
    if not settings.PROCESSING_ENABLED:
        return JsonResponse({"error": "Video processing bu serverda o'chirilgan"}, status=503)
    if not r2.enabled():
        return JsonResponse({"error": "Video upload uchun R2 sozlanmagan"}, status=503)
    data = _json_body(request)
    if data is None:
        return JsonResponse({"error": "JSON object yuboring"}, status=400)
    filename = data.get("filename")
    size_bytes = data.get("size_bytes")
    if not isinstance(filename, str) or not filename.strip():
        return JsonResponse({"error": "filename kerak"}, status=400)
    if not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes < 1:
        return JsonResponse({"error": "size_bytes musbat butun son bo'lishi kerak"}, status=400)
    max_bytes = settings.VIDEO_API_MAX_UPLOAD_MB * 1024 * 1024
    if size_bytes > max_bytes:
        return JsonResponse({"error": f"Fayl limiti {settings.VIDEO_API_MAX_UPLOAD_MB} MB"}, status=413)
    if Path(filename).suffix.lower() not in ALLOWED_VIDEO_EXTENSIONS:
        return JsonResponse({"error": "MP4, MOV, M4V, WebM yoki MKV fayl yuboring"}, status=400)
    title = data.get("title")
    title = title.strip() if isinstance(title, str) else Path(filename).stem
    if not title or len(title) > 200:
        return JsonResponse({"error": "title 1..200 belgi bo'lishi kerak"}, status=400)
    description = data.get("description", "")
    category = data.get("category", "")
    language = data.get("language", "")
    if not all(isinstance(value, str) for value in (description, category, language)):
        return JsonResponse({"error": "description, category va language matn bo'lishi kerak"}, status=400)
    if len(description) > 5000 or len(category) > 100 or len(language) > 10:
        return JsonResponse({"error": "Video metadata ruxsat etilgan hajmdan uzun"}, status=400)
    from .catalog_api import resolve_category

    category, category_error = resolve_category(category, kind="video")
    if category_error:
        return JsonResponse({"error": category_error}, status=400)
    tags = data.get("tags", [])
    if (
        not isinstance(tags, list)
        or len(tags) > MAX_TAGS
        or any(not isinstance(tag, str) or len(tag.strip()) > MAX_TAG_LENGTH for tag in tags)
    ):
        return JsonResponse({"error": f"Ko'pi bilan {MAX_TAGS} ta, har biri {MAX_TAG_LENGTH} belgili teg kiriting"}, status=400)
    tags = list(dict.fromkeys(tag.strip() for tag in tags if tag.strip()))
    visibility = data.get("visibility", "public")
    if visibility not in {"public", "unlisted"}:
        return JsonResponse({"error": "visibility public yoki unlisted bo'lishi kerak"}, status=400)
    # Ixtiyoriy: true — Shorts (≤3 daqiqa), false — oddiy video, yo'q/null — avtomatik.
    short_preference = data.get("is_short")
    if short_preference is not None and not isinstance(short_preference, bool):
        return JsonResponse({"error": "is_short true, false yoki null bo'lishi kerak"}, status=400)

    # Eski, tashlab ketilgan yuklashlarni fonda tozalab turamiz (30 daqiqada ko'pi bilan bir marta).
    if settings.AUTO_CLEANUP_UPLOADS:
        services.cleanup_in_background()

    key = r2.new_key(filename)
    video = Video.objects.create(
        owner=user,
        title=title,
        description=description.strip(),
        category=category.strip(),
        language=language.strip(),
        tags=tags,
        visibility=visibility,
        short_preference=short_preference,
        source_key=key,
        moderation="pending" if NotificationSettings.load().moderation_enabled else "approved",
    )
    return JsonResponse(
        {
            "video": _video_data(request, video, user),
            "upload": {
                "method": "PUT",
                "url": r2.presign_put(key),
                "headers": {"Content-Type": "application/octet-stream"},
                "expires_in_seconds": 3600,
            },
            "process_url": request.build_absolute_uri(
                reverse("mobile-video-process", kwargs={"uid": video.uid})
            ),
        },
        status=201,
    )


@csrf_exempt
def api_video_process(request, uid):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "POST":
        return _method_not_allowed(["POST"])
    video = get_object_or_404(Video, uid=uid, owner=user)
    if settings.REQUIRE_EMAIL_VERIFICATION and not user.email_verified:
        return JsonResponse({"error": "Video yuklash uchun emailni tasdiqlang"}, status=403)
    if not settings.PROCESSING_ENABLED:
        return JsonResponse({"error": "Video processing bu serverda o'chirilgan"}, status=503)
    if services.is_running(video.pk):
        return JsonResponse({"error": "Video allaqachon ishlanmoqda"}, status=409)
    if video.status == "ready":
        return JsonResponse({"error": "Video allaqachon tayyor"}, status=409)
    if not video.source_key:
        return JsonResponse({"error": "Video source R2'ga yuklanmagan"}, status=409)
    try:
        actual_size = r2.object_size(video.source_key)
    except r2.R2Error as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    if actual_size is None:
        return JsonResponse({"error": "Video R2'ga hali yuklanmagan"}, status=409)
    max_bytes = settings.VIDEO_API_MAX_UPLOAD_MB * 1024 * 1024
    if actual_size <= 0 or actual_size > max_bytes:
        try:
            r2.delete(video.source_key)
        except r2.R2Error as exc:
            return JsonResponse({"error": f"Fayl yaroqsiz yoki limitdan katta, R2'dan o'chirib bo'lmadi: {exc}"}, status=502)
        video.delete()
        if actual_size == 0:
            return JsonResponse({"error": "Fayl bo'sh"}, status=400)
        return JsonResponse({"error": f"Fayl limiti {settings.VIDEO_API_MAX_UPLOAD_MB} MB"}, status=413)
    previous_status = video.status
    video.status = "processing"
    video.save(update_fields=["status"])
    if not services.process_in_background(video.pk):
        video.status = previous_status
        video.save(update_fields=["status"])
        return JsonResponse({"error": "Video allaqachon ishlanmoqda"}, status=409)
    if previous_status == "new":
        telegram_bot.notify_upload_started(video)
    return JsonResponse(
        {"video": _video_data(request, video, user), "processing_started": True},
        status=202,
    )


@csrf_exempt
def api_video_thumbnail(request, uid):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "GET":
        return _method_not_allowed(["GET"])
    video = get_object_or_404(Video, uid=uid, status="ready")
    if not _visible_to(video, user):
        return JsonResponse({"error": "Video topilmadi"}, status=404)
    if video.thumbnail_key:
        if not r2.enabled():
            return JsonResponse({"error": "R2 sozlanmagan"}, status=503)
        return redirect(r2.presign_get(video.thumbnail_key, expires=300))
    if video.thumbnail:
        return FileResponse(video.thumbnail.open("rb"), content_type="image/jpeg")
    return JsonResponse({"error": "Thumbnail hali tayyor emas"}, status=404)


@csrf_exempt
def api_profile_avatar(request):
    """POST multipart `avatar` — profil rasmini yuklash; DELETE — o'chirish."""
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method == "DELETE":
        avatars.remove(user)
        return JsonResponse({"profile": _profile_data(user, request)})
    if request.method != "POST":
        return _method_not_allowed(["POST", "DELETE"])
    upload = request.FILES.get("avatar")
    if upload is None:
        return JsonResponse({"error": "avatar faylini yuboring"}, status=400)
    if upload.size > avatars.MAX_BYTES:
        return JsonResponse({"error": "Rasm 5 MB dan katta bo'lmasin"}, status=413)
    try:
        avatars.save(user, upload.read())
    except avatars.AvatarError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except r2.R2Error as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    return JsonResponse({"profile": _profile_data(user, request)})


def api_user_avatar(request, user_id):
    """Istalgan foydalanuvchi avatari: R2'dagi faylga qisqa muddatli havola bilan yo'naltiradi."""
    _, denied = _require_user(request)
    if denied:
        return denied
    owner = get_object_or_404(AppUser, pk=user_id)
    if not owner.avatar_key:
        return JsonResponse({"error": "Avatar yo'q"}, status=404)
    if not r2.enabled():
        return JsonResponse({"error": "R2 sozlanmagan"}, status=503)
    response = redirect(r2.presign_get(owner.avatar_key, expires=3600))
    response["Cache-Control"] = "private, max-age=3000"
    return response


def _public_videos():
    return Video.objects.filter(status="ready", moderation="approved", visibility="public")


def _channel_data(request, channel, user, **extra):
    data = {
        "user_id": str(channel.pk),
        "name": str(channel),
        "avatar_url": _avatar_url(request, channel.pk, channel.avatar_key, channel.avatar_updated_at),
        "is_me": channel.pk == user.pk,
    }
    data.update(extra)
    return data


@csrf_exempt
def api_channel(request, user_id):
    """Kanal sahifasi uchun: nomi, rasmi, obunachilar soni, obuna holati."""
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "GET":
        return _method_not_allowed(["GET"])
    channel = get_object_or_404(AppUser, pk=user_id)
    return JsonResponse(
        {
            "channel": _channel_data(
                request,
                channel,
                user,
                follower_count=channel.followers.count(),
                video_count=_public_videos().filter(owner=channel).count(),
                following=Follow.objects.filter(follower=user, channel=channel).exists(),
            )
        }
    )


@csrf_exempt
def api_channel_follow(request, user_id):
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method not in {"POST", "DELETE"}:
        return _method_not_allowed(["POST", "DELETE"])
    channel = get_object_or_404(AppUser, pk=user_id)
    if channel.pk == user.pk:
        return JsonResponse({"error": "O'zingizga obuna bo'lib bo'lmaydi"}, status=400)
    if request.method == "POST":
        Follow.objects.get_or_create(follower=user, channel=channel)
    else:
        Follow.objects.filter(follower=user, channel=channel).delete()
    return JsonResponse(
        {
            "following": request.method == "POST",
            "follower_count": channel.followers.count(),
        }
    )


@csrf_exempt
def api_following(request):
    """Obuna bo'lingan kanallar: eng so'nggi video yuklagani birinchi."""
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method != "GET":
        return _method_not_allowed(["GET"])
    channels = (
        AppUser.objects.filter(followers__follower=user)
        .annotate(
            latest_video_at=Max(
                "videos__created_at",
                filter=Q(
                    videos__status="ready",
                    videos__moderation="approved",
                    videos__visibility="public",
                ),
            ),
            followed_at=Max("followers__created_at", filter=Q(followers__follower=user)),
        )
        .order_by(F("latest_video_at").desc(nulls_last=True), "-followed_at")
    )
    return JsonResponse(
        {
            "results": [
                _channel_data(
                    request,
                    c,
                    user,
                    latest_video_at=c.latest_video_at.isoformat() if c.latest_video_at else None,
                )
                for c in channels
            ]
        }
    )
