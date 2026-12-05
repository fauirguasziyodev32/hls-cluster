"""Tashqi worker'lar uchun API (PROCESSING_MODE=workers).

Worker faqat o'z tokenini biladi (``Authorization: Worker <token>``). Baza, R2 va
PythonAnywhere kalitlari unga berilmaydi: manbani o'qish va segmentlarni yozish uchun
bosh server muddatli (presigned) havolalar beradi.

Oqim: claim → urls (segment/muqova uchun PUT havolalar) → heartbeat … → done | fail.
"""
import json
import re

from django.conf import settings
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from . import r2, services
from .models import Video, Worker

SEGMENT_NAME = re.compile(r"^seg_\d{5}\.ts$")
THUMBNAIL_NAME = "thumbnail.jpg"
MAX_SEGMENTS = 5000
MAX_SEGMENT_BYTES = 200 * 1024 * 1024


def _auth(request):
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme != "Worker" or not token.strip():
        return None, JsonResponse({"error": "Worker token kerak"}, status=401)
    worker = Worker.objects.filter(token_hash=Worker.hash_token(token.strip()), enabled=True).first()
    if worker is None:
        return None, JsonResponse({"error": "Token yaroqsiz yoki worker o'chirilgan"}, status=401)
    return worker, None


def _body(request):
    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _touch(worker, status=None):
    worker.last_seen_at = timezone.now()
    fields = ["last_seen_at"]
    if status is not None:
        worker.last_status = status[:255]
        fields.append("last_status")
    worker.save(update_fields=fields)


def _endpoint(view):
    """POST + worker tokeni; video ishi uchun — shu worker'ga berilganini tekshiradi."""

    @csrf_exempt
    def wrapped(request, uid=None):
        if request.method != "POST":
            return JsonResponse({"error": "Method not allowed"}, status=405)
        if not services.workers_mode():
            return JsonResponse({"error": "Bu serverda worker rejimi o'chiq (PROCESSING_MODE)"}, status=503)
        worker, denied = _auth(request)
        if denied:
            return denied
        data = _body(request)
        if data is None:
            return JsonResponse({"error": "JSON body kerak"}, status=400)
        if uid is None:
            return view(request, worker, data)
        video = Video.objects.select_related("worker").filter(uid=uid).first()
        if video is None or video.worker_id != worker.pk or video.worker_stage != "claimed":
            # Video o'chirilgan yoki boshqa worker'ga berilgan — bu worker ishni to'xtatsin.
            return JsonResponse({"error": "Bu ish sizga tegishli emas", "cancel": True}, status=409)
        return view(request, worker, data, video)

    return wrapped


@_endpoint
def claim(request, worker, data):
    _touch(worker, data.get("status") or "Ish so'ramoqda")
    video = services.claim_job(worker)
    if video is None:
        return JsonResponse({"job": None})
    if not video.source_key:
        services.worker_failed(video, worker, "Manba fayl R2'da emas", permanent=True)
        return JsonResponse({"job": None})
    _touch(worker, f"Oldi: {video.uid}")
    return JsonResponse(
        {
            "job": {
                "uid": video.uid,
                "title": video.title,
                "source_url": r2.presign_get(video.source_key),
                "segment_seconds": settings.HLS_SEGMENT_SECONDS,
                "transcode": video.transcode,
                "need_thumbnail": not (video.thumbnail or video.thumbnail_key),
                "lease_seconds": settings.WORKER_LEASE_SECONDS,
            }
        }
    )


@_endpoint
def upload_urls(request, worker, data, video):
    files = data.get("files")
    if not isinstance(files, list) or not files or len(files) > MAX_SEGMENTS + 1:
        return JsonResponse({"error": "files ro'yxati kerak"}, status=400)
    urls = {}
    for name in files:
        if name == THUMBNAIL_NAME:
            urls[name] = r2.presign_put(f"thumbnails/{video.uid}.jpg")
        elif isinstance(name, str) and SEGMENT_NAME.match(name):
            urls[name] = r2.presign_put(services.work_key(video, name))
        else:
            return JsonResponse({"error": f"Noto'g'ri fayl nomi: {name!r}"}, status=400)
    services.extend_lease(video)
    _touch(worker)
    return JsonResponse({"urls": urls})


@_endpoint
def heartbeat(request, worker, data, video):
    progress = str(data.get("progress") or "")[:200]
    services.extend_lease(video, progress)
    _touch(worker, f"{video.uid}: {progress}" if progress else None)
    return JsonResponse({"ok": True})


def _parse_result(data):
    try:
        duration = float(data["duration"])
        portrait = bool(data["portrait"])
        raw = data["segments"]
        if not isinstance(raw, list) or not 0 < len(raw) <= MAX_SEGMENTS:
            raise ValueError("segments")
        segments = []
        for i, item in enumerate(raw):
            name, seg_duration, size = item["filename"], float(item["duration"]), int(item["size"])
            if name != f"seg_{i:05d}.ts":
                raise ValueError(f"segment nomi tartibda emas: {name}")
            if not 0 < seg_duration <= 120 or not 0 < size <= MAX_SEGMENT_BYTES:
                raise ValueError(f"segment qiymatlari yaroqsiz: {name}")
            segments.append((name, seg_duration, size))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Natija yaroqsiz: {exc}") from exc
    if not 0 < duration < 24 * 3600:
        raise ValueError("Natija yaroqsiz: duration")
    return {
        "duration": duration,
        "portrait": portrait,
        "note": str(data.get("note") or "")[:1000],
        "thumbnail": bool(data.get("thumbnail")),
        "segments": segments,
    }


@_endpoint
def done(request, worker, data, video):
    try:
        result = _parse_result(data)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    services.worker_finished(video, worker, result)
    _touch(worker, f"Tugatdi: {video.uid}")
    return JsonResponse({"ok": True})


@_endpoint
def fail(request, worker, data, video):
    error = str(data.get("error") or "Noma'lum xato")
    services.worker_failed(video, worker, error, permanent=bool(data.get("permanent")))
    _touch(worker, f"Xato: {video.uid}")
    return JsonResponse({"ok": True})
