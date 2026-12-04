"""API key bilan himoyalangan video REST API."""
import hmac
import json
from pathlib import Path

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt

from . import pa, r2, services
from .models import Video


def _authorize(request):
    expected = settings.VIDEO_API_KEY
    if not expected:
        return JsonResponse({"error": "Video API sozlanmagan"}, status=503)
    given = request.headers.get("X-API-Key", "")
    if not hmac.compare_digest(given.encode(), expected.encode()):
        return JsonResponse({"error": "API key noto'g'ri"}, status=401)
    return None


def _method_not_allowed(allowed):
    response = JsonResponse({"error": "Method not allowed"}, status=405)
    response["Allow"] = ", ".join(allowed)
    return response


def _parse_json(request):
    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _annotated_videos():
    return Video.objects.annotate(
        api_segment_total=Count("segments", distinct=True),
        api_segment_uploaded=Count(
            "segments",
            filter=Q(segments__uploaded=True),
            distinct=True,
        ),
    ).order_by("-created_at", "-pk")


def _video_data(request, video):
    total = getattr(video, "api_segment_total", None)
    uploaded = getattr(video, "api_segment_uploaded", None)
    if total is None:
        total = video.segments.count()
    if uploaded is None:
        uploaded = video.segments.filter(uploaded=True).count()

    thumbnail_url = None
    if video.thumbnail or video.thumbnail_key:
        thumbnail_url = request.build_absolute_uri(
            reverse("api-video-thumbnail", kwargs={"uid": video.uid})
        )

    watch_url = playlist_url = None
    if video.status == "ready":
        watch_url = request.build_absolute_uri(reverse("watch", args=[video.uid]))
        playlist_url = request.build_absolute_uri(reverse("playlist", args=[video.uid]))

    return {
        "uid": video.uid,
        "title": video.title,
        "status": video.status,
        "progress": {"uploaded_segments": uploaded, "total_segments": total},
        "transcode": video.transcode,
        "log": video.log,
        "thumbnail_url": thumbnail_url,
        "watch_url": watch_url,
        "playlist_url": playlist_url,
        "created_at": video.created_at.isoformat(),
        "detail_url": request.build_absolute_uri(
            reverse("api-video-detail", kwargs={"uid": video.uid})
        ),
    }


def _parse_transcode(value):
    if isinstance(value, bool):
        return value
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off", "", None):
        return False
    return None


def _start_processing(request, video):
    if not settings.PROCESSING_ENABLED:
        return JsonResponse({"error": "Video processing bu serverda o'chirilgan"}, status=503)
    if not video.has_input():
        return JsonResponse({"error": "Videoda source fayl yo'q"}, status=409)
    if video.source_key:
        if not r2.enabled():
            return JsonResponse({"error": "R2 sozlanmagan"}, status=503)
        if not r2.exists(video.source_key):
            return JsonResponse({"error": "R2'ga video hali yuklanmagan"}, status=409)
    if services.is_running(video.pk):
        return JsonResponse({"video": _video_data(request, video), "processing_started": False}, status=202)
    previous_status = video.status
    video.status = "processing"
    video.save(update_fields=["status"])
    if not services.process_in_background(video.pk):
        video.status = previous_status
        video.save(update_fields=["status"])
        return JsonResponse({"error": "Video allaqachon ishlanmoqda"}, status=409)
    return JsonResponse(
        {
            "video": _video_data(request, video),
            "processing_started": True,
        },
        status=202,
    )


@csrf_exempt
def api_videos(request):
    denied = _authorize(request)
    if denied:
        return denied
    if request.method == "GET":
        status = request.GET.get("status")
        videos = _annotated_videos()
        if status:
            if status not in dict(Video.STATUS):
                return JsonResponse({"error": "status yaroqsiz"}, status=400)
            videos = videos.filter(status=status)
        try:
            page_number = int(request.GET.get("page", "1"))
            page_size = int(request.GET.get("page_size", "20"))
        except ValueError:
            return JsonResponse({"error": "page va page_size butun son bo'lishi kerak"}, status=400)
        if page_number < 1 or page_size < 1 or page_size > 100:
            return JsonResponse({"error": "page >= 1 va page_size 1..100 oralig'ida bo'lishi kerak"}, status=400)

        page = Paginator(videos, page_size).get_page(page_number)
        return JsonResponse(
            {
                "count": page.paginator.count,
                "page": page.number,
                "page_size": page_size,
                "results": [_video_data(request, video) for video in page.object_list],
            }
        )
    if request.method == "POST":
        if not settings.PROCESSING_ENABLED:
            return JsonResponse({"error": "Video processing bu serverda o'chirilgan"}, status=503)
        upload = request.FILES.get("file")
        if upload is None:
            return JsonResponse({"error": "multipart form'da file maydoni kerak"}, status=400)
        max_bytes = settings.VIDEO_API_MAX_UPLOAD_MB * 1024 * 1024
        if upload.size <= 0:
            return JsonResponse({"error": "Fayl bo'sh"}, status=400)
        if upload.size > max_bytes:
            return JsonResponse(
                {"error": f"Fayl limiti {settings.VIDEO_API_MAX_UPLOAD_MB} MB"},
                status=413,
            )
        title = request.POST.get("title", "").strip() or Path(upload.name).stem
        if not title or len(title) > 200:
            return JsonResponse({"error": "title 1..200 belgi bo'lishi kerak"}, status=400)
        transcode = _parse_transcode(request.POST.get("transcode", "false"))
        if transcode is None:
            return JsonResponse({"error": "transcode boolean bo'lishi kerak"}, status=400)

        video = Video.objects.create(title=title, transcode=transcode)
        video.source.save(upload.name, upload, save=True)
        result = _start_processing(request, video)
        if result.status_code >= 400:
            video.delete()
            return result
        result.status_code = 202
        return result
    return _method_not_allowed(["GET", "POST"])


@csrf_exempt
def api_video_presign(request):
    denied = _authorize(request)
    if denied:
        return denied
    if request.method != "POST":
        return _method_not_allowed(["POST"])
    if not settings.PROCESSING_ENABLED:
        return JsonResponse({"error": "Video processing bu serverda o'chirilgan"}, status=503)
    if not r2.enabled():
        return JsonResponse({"error": "Presigned upload uchun R2 sozlanmagan"}, status=503)

    data = _parse_json(request)
    if data is None:
        return JsonResponse({"error": "JSON object yuboring"}, status=400)
    filename = data.get("filename")
    if not isinstance(filename, str) or not filename.strip():
        return JsonResponse({"error": "filename kerak"}, status=400)
    title = data.get("title")
    title = title.strip() if isinstance(title, str) else Path(filename).stem
    if not title or len(title) > 200:
        return JsonResponse({"error": "title 1..200 belgi bo'lishi kerak"}, status=400)
    transcode = _parse_transcode(data.get("transcode", False))
    if transcode is None:
        return JsonResponse({"error": "transcode boolean bo'lishi kerak"}, status=400)

    key = r2.new_key(filename)
    video = Video.objects.create(title=title, source_key=key, transcode=transcode)
    return JsonResponse(
        {
            "video": _video_data(request, video),
            "upload": {
                "method": "PUT",
                "url": r2.presign_put(key),
                "headers": {"Content-Type": "application/octet-stream"},
            },
            "process_url": request.build_absolute_uri(
                reverse("api-video-process", kwargs={"uid": video.uid})
            ),
        },
        status=201,
    )


@csrf_exempt
def api_video_detail(request, uid):
    denied = _authorize(request)
    if denied:
        return denied
    video = get_object_or_404(_annotated_videos(), uid=uid)
    if request.method == "GET":
        return JsonResponse({"video": _video_data(request, video)})
    if request.method == "DELETE":
        if services.is_running(video.pk):
            return JsonResponse({"error": "Ishlayotgan videoni hozir o'chirib bo'lmaydi"}, status=409)
        try:
            services.remove_from_nodes(video)
        except pa.PAError as exc:
            return JsonResponse({"error": str(exc)}, status=502)
        video.delete()
        return HttpResponse(status=204)
    return _method_not_allowed(["GET", "DELETE"])


@csrf_exempt
def api_video_process(request, uid):
    denied = _authorize(request)
    if denied:
        return denied
    if request.method != "POST":
        return _method_not_allowed(["POST"])
    video = get_object_or_404(Video, uid=uid)
    return _start_processing(request, video)


@csrf_exempt
def api_video_thumbnail(request, uid):
    denied = _authorize(request)
    if denied:
        return denied
    if request.method != "GET":
        return _method_not_allowed(["GET"])
    video = get_object_or_404(Video, uid=uid)
    if video.thumbnail_key:
        if not r2.enabled():
            return JsonResponse({"error": "R2 sozlanmagan"}, status=503)
        return redirect(r2.presign_get(video.thumbnail_key, expires=300))
    if video.thumbnail:
        return FileResponse(video.thumbnail.open("rb"), content_type="image/jpeg")
    return JsonResponse({"error": "Thumbnail hali tayyor emas"}, status=404)
