"""Videoni HLS segmentlarga bo'lish, akkauntlarga taqsimlash va yuklash."""
import math
import shutil
import subprocess
import threading
import traceback
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections, transaction

from . import pa
from .models import Account, Segment, Video


class ProcessError(Exception):
    pass


def workdir(video):
    return Path(settings.HLS_WORK_DIR) / video.uid


def split(video):
    """ffmpeg bilan .ts segmentlarga bo'ladi va Segment yozuvlarini yaratadi."""
    src = video.input_path()
    if not src or not Path(src).is_file():
        raise ProcessError(f"Manba fayl topilmadi: {src!r}")

    out = workdir(video)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    seconds = settings.HLS_SEGMENT_SECONDS

    if video.transcode:
        codec = [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-force_key_frames", f"expr:gte(t,n_forced*{seconds})",
            "-c:a", "aac", "-b:a", "128k", "-ac", "2",
        ]
    else:
        codec = ["-c", "copy"]  # qayta kodlamaydi: tez, lekin manba H.264/AAC bo'lishi kerak

    cmd = [
        settings.FFMPEG_BIN, "-y", "-loglevel", "error", "-i", src,
        "-map", "0:v:0", "-map", "0:a:0?", *codec,
        "-f", "hls", "-hls_time", str(seconds), "-hls_playlist_type", "vod",
        "-hls_segment_filename", str(out / "seg_%05d.ts"), str(out / "local.m3u8"),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise ProcessError(f"ffmpeg xatosi:\n{result.stderr[-2000:]}")

    segments, duration = [], None
    for line in (out / "local.m3u8").read_text().splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            duration = float(line[8:].split(",")[0])
        elif line and not line.startswith("#") and duration is not None:
            segments.append(
                Segment(
                    video=video, index=len(segments), filename=line,
                    duration=duration, size=(out / line).stat().st_size,
                )
            )
            duration = None
    if not segments:
        raise ProcessError("ffmpeg hech qanday segment chiqarmadi")

    with transaction.atomic():
        video.segments.all().delete()
        Segment.objects.bulk_create(segments)


def allocate(video):
    """Segmentlarni ketma-ket akkauntlarga joylaydi: birinchisi to'lsa, keyingisiga o'tadi."""
    accounts = list(Account.objects.filter(enabled=True))
    free = {a.id: a.quota_bytes - a.used_bytes() for a in accounts}
    pending = list(video.segments.filter(account__isnull=True))
    i = 0
    for seg in pending:
        while i < len(accounts) and free[accounts[i].id] < seg.size:
            i += 1
        if i >= len(accounts):
            need = sum(s.size for s in pending) / 1024 / 1024
            raise ProcessError(
                f"Joy yetmadi: video uchun {need:.0f} MB kerak. Akkaunt qo'shing yoki quota_mb ni oshiring."
            )
        seg.account = accounts[i]
        free[accounts[i].id] -= seg.size
    Segment.objects.bulk_update(pending, ["account"])


def build_playlist(video):
    segs = list(video.segments.select_related("account"))
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{math.ceil(max(s.duration for s in segs))}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
    ]
    for s in segs:
        lines += [f"#EXTINF:{s.duration:.6f},", s.url()]
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def upload(video):
    out = workdir(video)
    for seg in video.segments.filter(uploaded=False).select_related("account"):
        with open(out / seg.filename, "rb") as f:
            pa.upload_file(seg.account, f"{seg.account.storage_dir(video.uid)}/{seg.filename}", f)
        Segment.objects.filter(pk=seg.pk).update(uploaded=True)

    # Playlist har bir ishtirok etgan nodega qo'yiladi: istalgan node /watch/<uid> ni ko'rsata oladi.
    video.playlist = build_playlist(video)
    video.save(update_fields=["playlist"])
    for account in Account.objects.filter(segments__video=video).distinct():
        pa.upload_file(account, f"{account.storage_dir(video.uid)}/index.m3u8", video.playlist.encode())


def process_video(video_id):
    """To'liq jarayon. Xatodan keyin qayta ishga tushirilsa, qolgan joyidan davom etadi."""
    video = Video.objects.get(pk=video_id)
    video.status, video.log = "processing", ""
    video.save(update_fields=["status", "log"])
    try:
        resumable = video.segments.exists() and all(
            (workdir(video) / name).is_file()
            for name in video.segments.filter(uploaded=False).values_list("filename", flat=True)
        )
        if not resumable:
            remove_from_nodes(video)
            split(video)
        allocate(video)
        upload(video)
        shutil.rmtree(workdir(video), ignore_errors=True)
        video.status = "ready"
    except (ProcessError, pa.PAError) as exc:
        video.status, video.log = "error", str(exc)
    except Exception:
        video.status, video.log = "error", traceback.format_exc()
    video.save(update_fields=["status", "log"])
    return video


def process_in_background(video_id):
    def run():
        try:
            process_video(video_id)
        finally:
            close_old_connections()

    threading.Thread(target=run, daemon=True).start()


def remove_from_nodes(video):
    """Video fayllarini barcha nodelardan o'chiradi va joyni bo'shatadi."""
    accounts = list(Account.objects.filter(segments__video=video).distinct())
    for seg in video.segments.filter(uploaded=True).select_related("account"):
        pa.delete_file(seg.account, f"{seg.account.storage_dir(video.uid)}/{seg.filename}")
    for account in accounts:
        pa.delete_file(account, f"{account.storage_dir(video.uid)}/index.m3u8")
    video.segments.all().delete()
    video.playlist, video.status = "", "new"
    video.save(update_fields=["playlist", "status"])
