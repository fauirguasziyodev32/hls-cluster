from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render

from .models import Video


def playlist(request, uid):
    video = get_object_or_404(Video, uid=uid, status="ready")
    resp = HttpResponse(video.playlist, content_type="application/vnd.apple.mpegurl")
    resp["Access-Control-Allow-Origin"] = "*"
    resp["Cache-Control"] = "no-cache"
    return resp


def watch(request, uid):
    video = get_object_or_404(Video, uid=uid, status="ready")
    nodes = sorted({s.account.base_url for s in video.segments.select_related("account")})
    return render(request, "videos/watch.html", {"video": video, "nodes": nodes})
