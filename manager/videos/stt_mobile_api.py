"""/api/v2/stt/... — STT dataset ilovada: ilova admini (AppUser.is_admin) yoki
STT_APP_ALL_USERS=1 bo'lsa har bir foydalanuvchi.

API kaliti faqat serverda qoladi: ilova bu endpointlar orqali ishlaydi, kalitni hech qachon ko'rmaydi.
Mantiq admin sahifasi (stt_admin) bilan umumiy.
"""
from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from . import stt_admin, stt_dataset
from .mobile_api import _json_body, _method_not_allowed, _require_user
from .models import SttSubmission

PER_PAGE = 30


def _admin(request, methods):
    if request.method not in methods:
        return _method_not_allowed(methods)
    user, denied = _require_user(request)
    if denied:
        return denied
    if not (user.is_admin or settings.STT_APP_ALL_USERS):
        return JsonResponse({"error": "Faqat admin uchun"}, status=403)
    return None


def _page_info(page):
    return {"page": page.number, "pages": page.paginator.num_pages, "count": page.paginator.count,
            "has_next": page.has_next()}


def _fail(exc, status=400):
    return JsonResponse({"error": str(exc)}, status=status)


@csrf_exempt
def api_overview(request):
    """GET — statistika, kalit sozlanganmi, oxirgi yangilanish."""
    denied = _admin(request, ["GET"])
    if denied:
        return denied
    last = stt_dataset.last_refresh_at()
    return JsonResponse({
        "configured": stt_dataset.configured(),
        "stats": stt_admin._stats(),
        "last_refresh": last.isoformat() if last else None,
        "statuses": [
            {"code": code, "text": stt_admin.STATUS_UI[code][0]}
            for code, _ in SttSubmission.STATUS if code != "not_sent"
        ],
    })


@csrf_exempt
def api_sources(request):
    """GET ?kind=video|track&text=yes|no&sent=yes|no&q=&page= — yuborish mumkin bo'lgan video/treklar."""
    denied = _admin(request, ["GET"])
    if denied:
        return denied
    videos, tracks = stt_admin._source_rows(request.GET)
    page = Paginator(stt_admin._Concat(videos, tracks), PER_PAGE).get_page(request.GET.get("page"))
    objects = list(page.object_list)
    keys = [stt_dataset.external_id(o) for o in objects]
    subs = {s.external_id: s for s in SttSubmission.objects.filter(external_id__in=keys)}
    rows = [stt_admin._row(o, subs) for o in objects]
    for row in rows:
        if row["thumb"].startswith("/"):
            row["thumb"] = request.build_absolute_uri(row["thumb"])
    return JsonResponse({"results": rows, **_page_info(page)})


@csrf_exempt
def api_send(request):
    """POST {items: ["video:<uid>", "track:<uid>", ...]} — navbatga qo'yadi."""
    denied = _admin(request, ["POST"])
    if denied:
        return denied
    data = _json_body(request) or {}
    keys = [str(k) for k in (data.get("items") or [])][:500]
    objects = stt_admin._objects_from_keys(keys)
    if not objects:
        return _fail("Hech narsa tanlanmagan.")
    try:
        count = stt_dataset.queue_submissions(objects)
    except stt_dataset.SttError as exc:
        return _fail(exc)
    message = f"{count} ta navbatga qo'yildi."
    if len(objects) - count:
        message += f" {len(objects) - count} tasi allaqachon yuborilgan."
    return JsonResponse({"queued": count, "message": message})


def _result(sub):
    row = stt_admin._result_row(sub)
    row["submitted_at"] = sub.submitted_at.isoformat() if sub.submitted_at else None
    row["duration"] = sub.duration_seconds
    row["offset"] = sub.offset_seconds
    return row


@csrf_exempt
def api_results(request):
    """GET ?status=&q=&page= — yuborilganlar va tekshiruv natijalari."""
    denied = _admin(request, ["GET"])
    if denied:
        return denied
    qs = SttSubmission.objects.exclude(status="not_sent")
    status = request.GET.get("status", "")
    if status:
        qs = qs.filter(status=status)
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(external_id__icontains=q))
    page = Paginator(qs, PER_PAGE).get_page(request.GET.get("page"))
    return JsonResponse({"results": [_result(s) for s in page.object_list], **_page_info(page)})


def _sub(pk):
    return SttSubmission.objects.filter(pk=pk).select_related("track").first()


@csrf_exempt
def api_result_detail(request, pk):
    """GET — segmentlar (yuborilgan/STT/tasdiqlangan matn) va pleer havolasi; DELETE — API'dan o'chirish."""
    denied = _admin(request, ["GET", "DELETE"])
    if denied:
        return denied
    sub = _sub(pk)
    if sub is None:
        return JsonResponse({"error": "Topilmadi"}, status=404)
    if request.method == "DELETE":
        try:
            stt_dataset.delete(sub)
        except stt_dataset.SttError as exc:
            return _fail(exc, 502)
        return JsonResponse({"result": _result(sub), "message": "API'dan o'chirildi."})
    return JsonResponse({"result": _result(sub), **stt_admin.item_data(sub)})


@csrf_exempt
def api_result_resend(request, pk):
    denied = _admin(request, ["POST"])
    if denied:
        return denied
    sub = _sub(pk)
    if sub is None:
        return JsonResponse({"error": "Topilmadi"}, status=404)
    obj = sub.video or sub.track
    if obj is None:
        return _fail("Video yoki trek o'chirilgan.")
    try:
        stt_dataset.queue_submissions([obj], force=True)
    except stt_dataset.SttError as exc:
        return _fail(exc)
    return JsonResponse({"message": "Qayta yuborish navbatga qo'yildi."})


@csrf_exempt
def api_refresh(request):
    """POST — natijalarni API'dan hozir yangilash."""
    denied = _admin(request, ["POST"])
    if denied:
        return denied
    try:
        updated = stt_dataset.refresh()
    except stt_dataset.SttError as exc:
        return _fail(exc, 502)
    return JsonResponse({"updated": updated, "message": f"Yangilandi: {updated} ta o'zgarish."})
