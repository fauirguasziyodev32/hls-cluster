"""/admin/stt-dataset/ — STT dataset'ga yuborish va natijalarni ko'rish (faqat staff)."""
import json

from django.contrib import admin
from django.core.paginator import Paginator
from django.db.models import Exists, OuterRef, Q, Sum
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.urls import path
from django.views.decorators.http import require_GET, require_POST

from . import r2, stt_dataset
from .models import SttSubmission, Track, Video

PER_PAGE = 50
STATUS_UI = {
    # holat: (matn, ikon, rang klassi) — faqat rangga tayanmaslik uchun ikon va matn ham bor.
    "not_sent": ("Yuborilmagan", "○", "muted"),
    "sending": ("Yuborilmoqda", "↑", "info"),
    "queued": ("Navbatda", "⏳", "info"),
    "processing": ("Ishlanmoqda", "⚙", "info"),
    "pending": ("Tekshiruvda", "👁", "warn"),
    "reviewed": ("Tekshirildi", "✓", "ok"),
    "rejected": ("Rad etildi", "✕", "bad"),
    "failed": ("Xato", "⚠", "bad"),
    "deleted": ("O'chirilgan", "🗑", "muted"),
}
SENT_STATUSES = ("sending", "queued", "processing", "pending", "reviewed", "rejected", "failed")


def _presign(key, hours=6):
    if not key or not r2.enabled():
        return ""
    try:
        return r2.presign_get(key, expires=hours * 3600)
    except Exception:  # noqa: BLE001
        return ""


def _status(code):
    text, icon, tone = STATUS_UI.get(code, (code, "•", "muted"))
    return {"code": code, "text": text, "icon": icon, "tone": tone}


def _stats():
    qs = SttSubmission.objects.all()
    sums = qs.aggregate(a=Sum("approved_count"), r=Sum("rejected_count"), s=Sum("approved_seconds"))
    return {
        "sent": qs.filter(status__in=SENT_STATUSES).count(),
        "active": qs.filter(status__in=SttSubmission.ACTIVE).count(),
        "approved": sums["a"] or 0,
        "approved_minutes": round((sums["s"] or 0) / 60, 1),
        "rejected": sums["r"] or 0,
        "errors": qs.filter(status__in=("failed", "rejected")).count(),
    }


# ---------------------------------------------------------------------------
# Yuborish tabi: video va treklar
# ---------------------------------------------------------------------------


def _sent_exists(model_field):
    return Exists(
        SttSubmission.objects.filter(**{model_field: OuterRef("pk")}, part=1, status__in=SENT_STATUSES)
    )


def _source_rows(params):
    q = params.get("q", "").strip()
    kind = params.get("kind", "")
    text = params.get("text", "")
    sent = params.get("sent", "")

    videos = Video.objects.filter(Q(status="ready") | ~Q(source_key="")).select_related("owner")
    tracks = Track.objects.filter(status="ready").exclude(audio_key="").select_related("owner")
    videos = videos.annotate(stt_sent=_sent_exists("video"))
    tracks = tracks.annotate(stt_sent=_sent_exists("track"))
    if q:
        videos = videos.filter(Q(title__icontains=q) | Q(owner__first_name__icontains=q))
        tracks = tracks.filter(Q(title__icontains=q) | Q(artist__icontains=q))
    if sent in ("yes", "no"):
        videos = videos.filter(stt_sent=sent == "yes")
        tracks = tracks.filter(stt_sent=sent == "yes")
    lrc = r"\[[0-9]{1,3}:[0-9]{2}"
    if text == "yes":
        videos = videos.none()  # videoda subtitr maydoni yo'q
        tracks = tracks.filter(lyrics__regex=lrc)
    elif text == "no":
        tracks = tracks.exclude(lyrics__regex=lrc)
    if kind == "video":
        tracks = tracks.none()
    elif kind == "track":
        videos = videos.none()
    # Oddiy videolar birinchi: qo'shiq (fon musiqasi bilan) sifati pastroq.
    return videos.order_by("-id"), tracks.order_by("-created_at")


class _Concat:
    """Paginator uchun ikki querysetni ketma-ket bitta ro'yxat qilib ko'rsatadi."""

    def __init__(self, first, second):
        self.first, self.second = first, second
        self._n1 = first.count()
        self._n = self._n1 + second.count()

    def count(self):
        return self._n

    def __len__(self):
        return self._n

    def __getitem__(self, s):
        start, stop = s.start or 0, s.stop
        out = list(self.first[start:min(stop, self._n1)]) if start < self._n1 else []
        if stop > self._n1:
            out += list(self.second[max(start - self._n1, 0):stop - self._n1])
        return out


def _row(obj, subs):
    is_track = isinstance(obj, Track)
    ext = stt_dataset.external_id(obj)
    sub = subs.get(ext)
    has_text = stt_dataset.has_synced_text(obj)
    if is_track:
        thumb = _presign(obj.cover_key)
        owner = obj.artist
    else:
        thumb = _presign(obj.thumbnail_key) or (obj.thumbnail.url if obj.thumbnail else "")
        owner = str(obj.owner) if obj.owner_id else "Tomosha"
    status = sub.status if sub else "not_sent"
    return {
        "key": ext,
        "kind": "track" if is_track else "video",
        "kind_label": "Trek" if is_track else "Video",
        "api_kind": stt_dataset.kind_for(obj),
        "title": obj.title,
        "owner": owner,
        "duration": obj.duration_seconds or 0,
        "thumb": thumb,
        "text_label": "LRC" if has_text else "",
        "status": _status(status),
        "can_send": status not in SttSubmission.ACTIVE + ("reviewed",),
    }


def _send_tab(request):
    videos, tracks = _source_rows(request.GET)
    page = Paginator(_Concat(videos, tracks), PER_PAGE).get_page(request.GET.get("page"))
    objects = list(page.object_list)
    keys = [stt_dataset.external_id(o) for o in objects]
    subs = {s.external_id: s for s in SttSubmission.objects.filter(external_id__in=keys)}
    return page, [_row(o, subs) for o in objects]


# ---------------------------------------------------------------------------
# Natijalar tabi
# ---------------------------------------------------------------------------


def _result_row(sub):
    total = sub.segment_total or 1
    return {
        "id": sub.pk,
        "title": sub.title or sub.external_id,
        "external_id": sub.external_id,
        "kind": sub.kind,
        "part": sub.part,
        "status": _status(sub.status),
        "approved": sub.approved_count,
        "rejected": sub.rejected_count,
        "pending": sub.pending_count,
        "approved_pct": round(100 * sub.approved_count / total, 1),
        "rejected_pct": round(100 * sub.rejected_count / total, 1),
        "pending_pct": round(100 * sub.pending_count / total, 1),
        "has_segments": sub.segment_total > 0,
        "match": None if sub.match_avg is None else round(sub.match_avg * 100),
        "error": sub.error,
        "can_resend": sub.status in ("failed", "rejected", "deleted") and bool(sub.video_id or sub.track_id),
        "can_delete": bool(sub.remote_id),
        "submitted_at": sub.submitted_at,
    }


def _results_tab(request):
    qs = SttSubmission.objects.exclude(status="not_sent")
    status = request.GET.get("status", "")
    if status:
        qs = qs.filter(status=status)
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(external_id__icontains=q))
    page = Paginator(qs, PER_PAGE).get_page(request.GET.get("page"))
    return page, [_result_row(s) for s in page.object_list]


# ---------------------------------------------------------------------------
# Ko'rinishlar
# ---------------------------------------------------------------------------


@require_GET
def page(request):
    tab = "results" if request.GET.get("tab") == "results" else "send"
    if tab == "send":
        pager, rows = _send_tab(request)
    else:
        pager, rows = _results_tab(request)
    query = request.GET.copy()
    query.pop("page", None)
    context = {
        **admin.site.each_context(request),
        "title": "STT dataset",
        "tab": tab,
        "rows": rows,
        "pager": pager,
        "query": query.urlencode(),
        "params": request.GET,
        "stats": _stats(),
        "configured": stt_dataset.configured(),
        "api_url": stt_dataset.settings.STT_DATASET_URL,
        "last_refresh": stt_dataset.last_refresh_at(),
        "status_choices": [(code, STATUS_UI[code][0]) for code, _ in SttSubmission.STATUS if code != "not_sent"],
    }
    return render(request, "admin/stt_dataset.html", context)


def _json_body(request):
    try:
        return json.loads(request.body or b"{}")
    except ValueError:
        return {}


def _objects_from_keys(keys):
    video_uids = [k.split(":", 1)[1] for k in keys if k.startswith("video:")]
    track_uids = [k.split(":", 1)[1] for k in keys if k.startswith("track:")]
    objects = list(Video.objects.filter(uid__in=video_uids)) + list(Track.objects.filter(uid__in=track_uids))
    return objects


def _error(exc, status=400):
    return JsonResponse({"ok": False, "message": str(exc)}, status=status)


@require_POST
def send(request):
    keys = [str(k) for k in (_json_body(request).get("items") or [])][:500]
    objects = _objects_from_keys(keys)
    if not objects:
        return _error("Hech narsa tanlanmagan.")
    try:
        count = stt_dataset.queue_submissions(objects, user=request.user)
    except stt_dataset.SttError as exc:
        return _error(exc)
    skipped = len(objects) - count
    message = f"{count} ta navbatga qo'yildi."
    if skipped:
        message += f" {skipped} tasi allaqachon yuborilgan."
    return JsonResponse({"ok": True, "queued": count, "message": message})


@require_POST
def refresh(request):
    try:
        updated = stt_dataset.refresh()
    except stt_dataset.SttError as exc:
        return _error(exc, 401 if exc.status == 401 else 502)
    return JsonResponse({"ok": True, "updated": updated, "message": f"Yangilandi: {updated} ta o'zgarish."})


def _get_sub(pk):
    sub = SttSubmission.objects.filter(pk=pk).select_related("track").first()
    if sub is None:
        raise Http404
    return sub


def item_data(sub):
    """Segmentlar va pleer havolasi (admin sahifasi va ilova API'si uchun umumiy)."""
    audio = _presign(sub.audio_key)
    if not audio and sub.track_id and sub.part == 1:
        audio = _presign(sub.track.audio_key)
    segments = [
        {
            "id": s.get("id"),
            "status": s.get("status"),
            "start": s.get("start") or 0,
            "end": s.get("end") or 0,
            "submitted_text": s.get("submitted_text") or "",
            "stt_text": s.get("stt_text") or "",
            "text": s.get("text") or "",
            "match": s.get("match"),
            "edited": bool(s.get("edited")),
        }
        for s in sub.segments
    ]
    return {"audio_url": audio, "segments": segments, "error": sub.error}


@require_GET
def item(request, pk):
    return JsonResponse({"ok": True, **item_data(_get_sub(pk))})


@require_POST
def delete(request, pk):
    sub = _get_sub(pk)
    try:
        stt_dataset.delete(sub)
    except stt_dataset.SttError as exc:
        return _error(exc, 502)
    return JsonResponse({"ok": True, "message": "API'dan o'chirildi."})


@require_POST
def resend(request, pk):
    sub = _get_sub(pk)
    obj = sub.video or sub.track
    if obj is None:
        return _error("Video yoki trek o'chirilgan.")
    try:
        stt_dataset.queue_submissions([obj], user=request.user, force=True)
    except stt_dataset.SttError as exc:
        return _error(exc)
    return JsonResponse({"ok": True, "message": "Qayta yuborish navbatga qo'yildi."})


def _staff(view):
    return admin.site.admin_view(view)


urlpatterns = [
    path("", _staff(page), name="stt-dataset"),
    path("send/", _staff(send), name="stt-dataset-send"),
    path("refresh/", _staff(refresh), name="stt-dataset-refresh"),
    path("item/<int:pk>/", _staff(item), name="stt-dataset-item"),
    path("item/<int:pk>/delete/", _staff(delete), name="stt-dataset-delete"),
    path("item/<int:pk>/resend/", _staff(resend), name="stt-dataset-resend"),
]
