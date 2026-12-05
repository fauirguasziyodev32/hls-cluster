"""Mobil API: kategoriyalar (admin boshqaradi) va playlistlar."""
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Max, Q, Sum
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from .mobile_api import (
    _avatar_url,
    _json_body,
    _method_not_allowed,
    _require_user,
    _video_data,
    _visible_to,
)
from .models import Category, Playlist, PlaylistItem, Video, VideoLike

MAX_PLAYLISTS_PER_USER = 200
MAX_PLAYLIST_VIDEOS = 500


# ---------------------------------------------------------------------------
# Kategoriyalar
# ---------------------------------------------------------------------------


def category_data(category):
    return {
        "id": category.pk,
        "kind": category.kind,
        "name": category.name,
        "name_ru": category.name_ru,
        "name_en": category.name_en,
        "icon": category.icon,
        "show_on_home": category.show_on_home,
        "allow_upload": category.allow_upload,
    }


def resolve_category(value, kind="video"):
    """Yuklashda kelgan kategoriyani tekshiradi. Qaytaradi: (kanonik nom, xato matni)."""
    value = (value or "").strip()
    if not value:
        return "", None
    categories = Category.objects.filter(kind=kind)
    if not categories.exists():  # admin hali hech narsa kiritmagan — erkin matn
        return value, None
    # Ruscha/inglizcha nom kelsa ham taniymiz, lekin saqlashda doim o'zbekcha nom.
    match = (
        categories.filter(enabled=True, allow_upload=True)
        .filter(Q(name__iexact=value) | Q(name_ru__iexact=value) | Q(name_en__iexact=value))
        .first()
    )
    if match is None:
        return None, "Bunday kategoriya yo'q yoki yuklash uchun yopilgan"
    return match.name, None


def _category_fields(data, category):
    """Ilovadan kelgan maydonlarni tekshirib, [category] ga yozadi."""
    for name, limit in (("name", 60), ("name_ru", 60), ("name_en", 60), ("icon", 16)):
        if name not in data:
            continue
        value = data.get(name)
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValueError(f"{name} matn bo'lishi kerak")
        value = value.strip()
        if len(value) > limit:
            raise ValueError(f"{name} {limit} belgidan oshmasin")
        setattr(category, name, value)
    for name in ("enabled", "show_on_home", "allow_upload"):
        if name in data:
            if not isinstance(data[name], bool):
                raise ValueError(f"{name} true/false bo'lishi kerak")
            setattr(category, name, data[name])
    if not category.name:
        raise ValueError("Kategoriya nomi kerak")
    duplicate = Category.objects.filter(kind=category.kind, name__iexact=category.name).exclude(pk=category.pk)
    if duplicate.exists():
        raise ValueError("Bunday nomli kategoriya allaqachon bor")


@csrf_exempt
def api_categories(request):
    """GET ?kind=video|music — faol kategoriyalar admin belgilagan tartibda.
    POST (faqat ilova admini) — {kind, name, name_ru?, name_en?, icon?} yangi kategoriya."""
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method == "POST":
        if not user.is_admin:
            return JsonResponse({"error": "Kategoriya qo'shish faqat admin uchun"}, status=403)
        data = _json_body(request)
        if data is None:
            return JsonResponse({"error": "JSON object yuboring"}, status=400)
        kind = data.get("kind", "video")
        if kind not in {"video", "music"}:
            return JsonResponse({"error": "kind video yoki music bo'lishi kerak"}, status=400)
        last = Category.objects.filter(kind=kind).aggregate(m=Max("order"))["m"]
        category = Category(kind=kind, order=(last or 0) + 10)
        try:
            _category_fields(data, category)
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        category.save()
        return JsonResponse({"category": category_data(category)}, status=201)
    if request.method != "GET":
        return _method_not_allowed(["GET", "POST"])
    kind = request.GET.get("kind", "video")
    if kind not in {"video", "music"}:
        return JsonResponse({"error": "kind video yoki music bo'lishi kerak"}, status=400)
    categories = Category.objects.filter(kind=kind, enabled=True)
    return JsonResponse({"kind": kind, "results": [category_data(c) for c in categories]})


@csrf_exempt
def api_category_detail(request, category_id):
    """PATCH — nomi/emoji/bayroqlar; DELETE — o'chirish. Faqat ilova admini.
    O'chirilgan kategoriyadagi videolar joyida qoladi (faqat filtrda chiqmaydi)."""
    user, denied = _require_user(request)
    if denied:
        return denied
    if not user.is_admin:
        return JsonResponse({"error": "Faqat admin uchun"}, status=403)
    category = Category.objects.filter(pk=category_id).first()
    if category is None:
        return JsonResponse({"error": "Kategoriya topilmadi"}, status=404)
    if request.method == "DELETE":
        category.delete()
        return JsonResponse({"deleted": True})
    if request.method != "PATCH":
        return _method_not_allowed(["PATCH", "DELETE"])
    data = _json_body(request)
    if data is None:
        return JsonResponse({"error": "JSON object yuboring"}, status=400)
    try:
        _category_fields(data, category)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    category.save()
    return JsonResponse({"category": category_data(category)})


# ---------------------------------------------------------------------------
# Playlistlar
# ---------------------------------------------------------------------------


def _visible_items(user):
    """Playlist ichida shu foydalanuvchi ko'ra oladigan videolar sharti (items__video__...)."""
    return Q(items__video__status="ready") & (
        Q(items__video__owner=user)
        | Q(items__video__visibility="public", items__video__moderation="approved")
    )


def _playlists_for(user):
    visible = _visible_items(user)
    return Playlist.objects.select_related("owner").annotate(
        video_count=Count("items", filter=visible, distinct=True),
        total_seconds=Sum("items__video__duration_seconds", filter=visible),
        last_added_at=Max("items__added_at"),
    )


def _can_view(playlist, user):
    return playlist.owner_id == user.pk or playlist.visibility != "private"


def _cover_video(playlist, user):
    return (
        Video.objects.filter(playlist_items__playlist=playlist, status="ready")
        .filter(Q(owner=user) | Q(visibility="public", moderation="approved"))
        .filter(Q(thumbnail_key__gt="") | ~Q(thumbnail=""))
        .order_by("playlist_items__position", "playlist_items__added_at")
        .first()
    )


def playlist_data(request, playlist, user, contains=None):
    cover = _cover_video(playlist, user)
    data = {
        "uid": playlist.uid,
        "title": playlist.title,
        "description": playlist.description,
        "visibility": playlist.visibility,
        "video_count": getattr(playlist, "video_count", None) or 0,
        "total_seconds": round(getattr(playlist, "total_seconds", None) or 0),
        "thumbnail_url": _video_data(request, cover, user)["thumbnail_url"] if cover else None,
        "is_mine": playlist.owner_id == user.pk,
        "owner": {
            "user_id": str(playlist.owner_id),
            "name": str(playlist.owner),
            "avatar_url": _avatar_url(
                request, playlist.owner_id, playlist.owner.avatar_key, playlist.owner.avatar_updated_at
            ),
        },
        "updated_at": playlist.updated_at.isoformat(),
    }
    if contains is not None:
        data["contains"] = contains
    return data


def _page(request, queryset):
    try:
        number = int(request.GET.get("page", "1"))
        size = int(request.GET.get("page_size", "20"))
    except ValueError:
        return None, JsonResponse({"error": "page va page_size butun son bo'lishi kerak"}, status=400)
    if number < 1 or not 1 <= size <= 50:
        return None, JsonResponse({"error": "page >= 1 va page_size 1..50 bo'lishi kerak"}, status=400)
    return Paginator(queryset, size).get_page(number), None


def _clean_fields(data, partial=False):
    """Playlist maydonlarini tekshiradi; qaytaradi (maydonlar, xato)."""
    fields = {}
    if "title" in data or not partial:
        title = data.get("title")
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 120:
            return None, "Nomi 1..120 belgi bo'lishi kerak"
        fields["title"] = title.strip()
    if "description" in data:
        description = data.get("description") or ""
        if not isinstance(description, str) or len(description) > 1000:
            return None, "Tavsif 1000 belgidan oshmasin"
        fields["description"] = description.strip()
    if "visibility" in data:
        if data["visibility"] not in dict(Playlist.VISIBILITY):
            return None, "visibility public, unlisted yoki private bo'lishi kerak"
        fields["visibility"] = data["visibility"]
    return fields, None


def _add_video(playlist, video):
    """Oxiriga qo'shadi. True — yangi qo'shildi."""
    if playlist.items.filter(video=video).exists():
        return False
    if playlist.items.count() >= MAX_PLAYLIST_VIDEOS:
        raise ValueError(f"Playlistga ko'pi bilan {MAX_PLAYLIST_VIDEOS} ta video qo'shiladi")
    last = playlist.items.aggregate(m=Max("position"))["m"]
    PlaylistItem.objects.create(playlist=playlist, video=video, position=0 if last is None else last + 1)
    playlist.save(update_fields=["updated_at"])
    return True


def _video_for(user, uid):
    video = Video.objects.filter(uid=uid, status="ready").first()
    if video is None or not _visible_to(video, user):
        return None
    return video


@csrf_exempt
def api_playlists(request):
    """GET: ?mine=1 [&contains=VIDEO_UID] — o'zimniki; ?owner=UUID — kanalniki;
    hech biri bo'lmasa — bosh ekran uchun ochiq playlistlar (bo'shlari chiqmaydi).
    POST: {title, description?, visibility?, video_uid?} — yangi playlist."""
    user, denied = _require_user(request)
    if denied:
        return denied
    if request.method == "POST":
        data = _json_body(request)
        if data is None:
            return JsonResponse({"error": "JSON object yuboring"}, status=400)
        fields, error = _clean_fields(data)
        if error:
            return JsonResponse({"error": error}, status=400)
        if user.playlists.count() >= MAX_PLAYLISTS_PER_USER:
            return JsonResponse({"error": f"Ko'pi bilan {MAX_PLAYLISTS_PER_USER} ta playlist ochish mumkin"}, status=400)
        video = None
        if data.get("video_uid"):
            video = _video_for(user, str(data["video_uid"]))
            if video is None:
                return JsonResponse({"error": "Video topilmadi"}, status=404)
        with transaction.atomic():
            playlist = Playlist.objects.create(owner=user, **fields)
            if video is not None:
                _add_video(playlist, video)
        playlist = _playlists_for(user).get(pk=playlist.pk)
        return JsonResponse({"playlist": playlist_data(request, playlist, user)}, status=201)
    if request.method != "GET":
        return _method_not_allowed(["GET", "POST"])

    playlists = _playlists_for(user)
    contains = None
    if request.GET.get("mine") in {"1", "true"}:
        playlists = playlists.filter(owner=user).order_by("-updated_at")
        contains_uid = request.GET.get("contains", "").strip()
        if contains_uid:
            contains = set(
                PlaylistItem.objects.filter(playlist__owner=user, video__uid=contains_uid).values_list(
                    "playlist_id", flat=True
                )
            )
    elif request.GET.get("owner"):
        playlists = playlists.filter(owner_id=request.GET["owner"], visibility="public", video_count__gt=0)
    else:
        playlists = playlists.filter(visibility="public", video_count__gt=0).order_by(
            "-last_added_at", "-updated_at"
        )
    try:
        page, error = _page(request, playlists)
    except ValueError:  # noto'g'ri owner UUID
        return JsonResponse({"error": "owner noto'g'ri"}, status=400)
    if error:
        return error
    return JsonResponse(
        {
            "count": page.paginator.count,
            "page": page.number,
            "results": [
                playlist_data(request, p, user, None if contains is None else p.pk in contains)
                for p in page.object_list
            ],
        }
    )


@csrf_exempt
def api_playlist_detail(request, uid):
    """GET — playlist va videolari; PATCH — nomi/tavsif/ko'rinish; DELETE — o'chirish."""
    user, denied = _require_user(request)
    if denied:
        return denied
    playlist = _playlists_for(user).filter(uid=uid).first()
    if playlist is None or not _can_view(playlist, user):
        return JsonResponse({"error": "Playlist topilmadi"}, status=404)
    is_owner = playlist.owner_id == user.pk
    if request.method in {"PATCH", "DELETE"} and not is_owner:
        return JsonResponse({"error": "Faqat egasi o'zgartira oladi"}, status=403)
    if request.method == "DELETE":
        playlist.delete()
        return JsonResponse({"deleted": True})
    if request.method == "PATCH":
        data = _json_body(request)
        if data is None:
            return JsonResponse({"error": "JSON object yuboring"}, status=400)
        fields, error = _clean_fields(data, partial=True)
        if error:
            return JsonResponse({"error": error}, status=400)
        for name, value in fields.items():
            setattr(playlist, name, value)
        playlist.save()
        playlist = _playlists_for(user).get(pk=playlist.pk)
        return JsonResponse({"playlist": playlist_data(request, playlist, user)})
    if request.method != "GET":
        return _method_not_allowed(["GET", "PATCH", "DELETE"])

    videos = list(
        Video.objects.filter(playlist_items__playlist=playlist, status="ready")
        .filter(Q(owner=user) | Q(visibility="public", moderation="approved"))
        .select_related("owner")
        .order_by("playlist_items__position", "playlist_items__added_at")
    )
    liked = set(VideoLike.objects.filter(user=user, video__in=videos).values_list("video_id", flat=True))
    results = []
    for video in videos:
        video.liked_by_user = video.pk in liked
        results.append(_video_data(request, video, user))
    return JsonResponse({"playlist": playlist_data(request, playlist, user), "videos": results})


@csrf_exempt
def api_playlist_videos(request, uid, video_uid=None):
    """POST {video_uid} — qo'shish; DELETE .../videos/<video_uid>/ — olib tashlash;
    PUT {video_uids: [...]} — tartibni saqlash."""
    user, denied = _require_user(request)
    if denied:
        return denied
    playlist = Playlist.objects.filter(uid=uid, owner=user).first()
    if playlist is None:
        return JsonResponse({"error": "Playlist topilmadi"}, status=404)

    if request.method == "DELETE" and video_uid:
        deleted, _ = playlist.items.filter(video__uid=video_uid).delete()
        if deleted:
            playlist.save(update_fields=["updated_at"])
        return JsonResponse({"removed": bool(deleted)})
    if video_uid:
        return _method_not_allowed(["DELETE"])
    data = _json_body(request)
    if data is None:
        return JsonResponse({"error": "JSON object yuboring"}, status=400)
    if request.method == "POST":
        video = _video_for(user, str(data.get("video_uid") or ""))
        if video is None:
            return JsonResponse({"error": "Video topilmadi"}, status=404)
        try:
            added = _add_video(playlist, video)
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        return JsonResponse({"added": added}, status=201 if added else 200)
    if request.method == "PUT":
        order = data.get("video_uids")
        if not isinstance(order, list) or not all(isinstance(v, str) for v in order):
            return JsonResponse({"error": "video_uids ro'yxati kerak"}, status=400)
        items = {item.video.uid: item for item in playlist.items.select_related("video")}
        ordered = [uid for uid in dict.fromkeys(order) if uid in items]
        ordered += [uid for uid in items if uid not in set(ordered)]  # yuborilmaganlar oxirida
        with transaction.atomic():
            for position, video_uid_ in enumerate(ordered):
                item = items[video_uid_]
                if item.position != position:
                    item.position = position
                    item.save(update_fields=["position"])
            playlist.save(update_fields=["updated_at"])
        return JsonResponse({"video_uids": ordered})
    return _method_not_allowed(["POST", "PUT", "DELETE"])
