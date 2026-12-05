"""Videoni HLS segmentlarga bo'lish, akkauntlarga taqsimlash va yuklash."""
import json
import math
import shutil
import subprocess
import threading
import time
import traceback
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import close_old_connections, transaction
from django.db.models import F, Q
from django.utils import timezone

from . import cronjob_service, media, pa, pa_provisioner, r2
from .models import Account, CronJobAccount, Segment, Video


ProcessError = media.ProcessError


def workdir(video):
    return Path(settings.HLS_WORK_DIR) / video.uid


# ffmpeg qoidalari videos.media'da (worker ham ishlatadi); bu yerda — sozlamalar bilan o'ramlar.
VIDEO_OK, PIX_OK, AUDIO_OK = media.VIDEO_OK, media.PIX_OK, media.AUDIO_OK
_rotation = media._rotation


def probe(src):
    return media.probe(src, settings.FFPROBE_BIN)


def media_details(src):
    return media.media_details(src, settings.FFPROBE_BIN)


def codec_args(src, seconds, force=False):
    return media.codec_args(src, seconds, force=force, ffprobe=settings.FFPROBE_BIN)


# Avtomatik Shorts: tik va shu uzunlikkacha. Yuklovchi o'zi "Shorts" desa — kattaroq chegara.
SHORTS_AUTO_MAX_SECONDS = 60
SHORTS_MANUAL_MAX_SECONDS = 180


def classify_short(video, duration, portrait):
    """Yuklovchi tanlovi (short_preference) va video o'lchamiga qarab Shorts'mi?"""
    preference = getattr(video, "short_preference", None)
    if preference is False:
        return False
    if preference is True:
        return duration <= SHORTS_MANUAL_MAX_SECONDS
    return portrait and duration <= SHORTS_AUTO_MAX_SECONDS


def resolve_source(video):
    """ffmpeg o'qiydigan manba: lokal yo'l yoki R2'dagi fayl uchun vaqtinchalik havola."""
    if video.source_path:
        src = video.source_path
    elif video.source_key:
        if not r2.enabled():
            raise ProcessError("Video R2'da saqlangan, lekin bu serverda R2 sozlanmagan (R2_* o'zgaruvchilari).")
        if not r2.exists(video.source_key):
            raise ProcessError(f"R2'da fayl topilmadi: {video.source_key!r}. Faylni qaytadan yuklang.")
        return r2.presign_get(video.source_key)
    else:
        src = video.source.path if video.source else ""
    if not src or not Path(src).is_file():
        raise ProcessError(
            f"Manba fayl topilmadi: {src!r}. Server qayta ishga tushgan bo'lsa (masalan, Render'da), "
            "yuklangan fayl o'chib ketadi: videoga faylni qaytadan yuklang."
        )
    return src


def split(video):
    """ffmpeg bilan .ts segmentlarga bo'ladi va Segment yozuvlarini yaratadi."""
    src = resolve_source(video)
    for tool in (settings.FFMPEG_BIN, settings.FFPROBE_BIN):
        if not shutil.which(tool):
            raise ProcessError(f"{tool} bu serverda topilmadi. ffmpeg o'rnatilgan bo'lishi kerak.")

    out = workdir(video)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    seconds = settings.HLS_SEGMENT_SECONDS

    duration, portrait = media_details(src)
    video.duration_seconds = duration
    video.is_short = classify_short(video, duration, portrait)
    video.save(update_fields=["duration_seconds", "is_short"])
    codec, note = codec_args(src, seconds, force=video.transcode)
    video.log = note

    segments = _ffmpeg_segments(video, src, out, seconds, codec)
    with transaction.atomic():
        video.segments.all().delete()
        Segment.objects.bulk_create(segments)


def _ffmpeg_segments(video, src, out, seconds, codec):
    """ffmpeg'ni ishga tushirib, [out] ga .ts fayllar yozadi; saqlanmagan Segment'lar ro'yxatini qaytaradi."""
    return [
        Segment(video=video, index=i, filename=name, duration=duration, size=size)
        for i, (name, duration, size) in enumerate(
            media.run_segments(src, out, seconds, codec, ffmpeg=settings.FFMPEG_BIN)
        )
    ]


def resplit_keeping_progress(video):
    """Server qayta ishga tushib, lokal segment fayllari yo'qolganda: videoni xuddi shu
    sozlamalar bilan qayta bo'lib, yuklanmagan segment fayllarini tiklaydi.

    Yangi bo'linish bazadagi bilan bir xil bo'lsa (fayl nomlari va davomiyliklar), allaqachon
    yuklangan segmentlar qayta yuklanmaydi va True qaytadi. Mos kelmasa — False (boshidan).
    """
    src = resolve_source(video)
    out = workdir(video)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    seconds = settings.HLS_SEGMENT_SECONDS
    codec, _ = codec_args(src, seconds, force=video.transcode)
    fresh = _ffmpeg_segments(video, src, out, seconds, codec)
    existing = list(video.segments.order_by("index"))
    if len(fresh) != len(existing) or any(
        a.filename != b.filename or abs(a.duration - b.duration) > 0.01 for a, b in zip(fresh, existing)
    ):
        return False
    for new, old in zip(fresh, existing):
        if not old.uploaded and new.size != old.size:
            Segment.objects.filter(pk=old.pk).update(size=new.size)
    return True


def generate_thumbnail(video, source=None, seek=None):
    """Manbadan preview kadr olib, R2 yoki lokal media storage'ga saqlaydi.

    `source` berilmasa asl fayl ishlatiladi; `seek` — kadr olinadigan soniya.
    """
    out = workdir(video)
    out.mkdir(parents=True, exist_ok=True)
    content = media.make_thumbnail(
        source or resolve_source(video), out / "thumbnail.jpg", seek=seek, ffmpeg=settings.FFMPEG_BIN
    )
    if r2.enabled():
        key = f"thumbnails/{video.uid}.jpg"
        r2.put_bytes(key, content, "image/jpeg")
        if video.thumbnail:
            video.thumbnail.delete(save=False)
        video.thumbnail = ""
        video.thumbnail_key = key
        video.save(update_fields=["thumbnail", "thumbnail_key"])
    else:
        if video.thumbnail_key:
            r2.delete(video.thumbnail_key)
            video.thumbnail_key = ""
        video.thumbnail.save(f"{video.uid}.jpg", ContentFile(content), save=False)
        video.save(update_fields=["thumbnail", "thumbnail_key"])



def needs_backfill(video):
    return not video.duration_seconds or not (video.thumbnail or video.thumbnail_key)


def backfill_media(video, thumbnail=True):
    """Tayyor video uchun yo'q davomiylik, Shorts belgisi va muqovani segmentlardan tiklaydi.

    Asl fayl ishlovdan keyin o'chirilgan eski videolar uchun: davomiylik — segmentlar
    yig'indisi, o'lcham va muqova — node'dagi birinchi .ts segment. O'zgargan
    maydonlar ro'yxatini qaytaradi.
    """
    if video.status != "ready":
        raise ProcessError("Faqat tayyor (ready) videolarni to'ldirish mumkin")
    segments = list(video.segments.select_related("account").order_by("index"))
    if not segments:
        raise ProcessError("Videoning segmentlari topilmadi")
    first = segments[0]
    if first.account is None:
        raise ProcessError("Birinchi segment hech bir node'ga biriktirilmagan")

    changed = []
    if not video.duration_seconds:
        duration = sum(s.duration for s in segments)
        video.duration_seconds = duration
        fields = ["duration_seconds"]
        # ffprobe bo'lmasa ham davomiylik segmentlardan chiqadi; Shorts belgisi o'zgarmaydi.
        if _tool_available(settings.FFPROBE_BIN):
            stream, _ = probe(first.url())
            width, height = int(stream["width"]), int(stream["height"])
            if _rotation(stream) in {90, 270}:
                width, height = height, width
            video.is_short = classify_short(video, duration, height > width)
            fields.append("is_short")
        video.save(update_fields=fields)
        changed += fields

    if (
        thumbnail
        and not (video.thumbnail or video.thumbnail_key)
        and _tool_available(settings.FFMPEG_BIN)
    ):
        try:
            # Birinchi kadr ko'pincha qora bo'ladi — segment o'rtasidan (≤1 s) olamiz.
            generate_thumbnail(video, source=first.url(), seek=min(1.0, first.duration / 2))
        finally:
            shutil.rmtree(workdir(video), ignore_errors=True)
        changed.append("thumbnail")
    return changed

def _auto_provision_account(video):
    """Video hajmi uchun yangi PythonAnywhere akkaunt ochadi va cronjob ulaydi."""
    account = pa_provisioner.provision_account(
        quota_mb=settings.PA_AUTO_QUOTA_MB,
        deploy=True,
        reason=f"“{video.title}” ({video.uid}) videosi uchun joy yetmadi",
    )
    if settings.AUTO_SETUP_CRONJOB and CronJobAccount.objects.filter(is_active=True).exists():
        try:
            cronjob_service.setup_autoreload_for_account(account, interval_days=account.reload_interval_days)
        except Exception as exc:
            account.last_status = f"Deploy OK, cronjob xato: {exc}"[:255]
            account.save(update_fields=["last_status"])
    return account


def _save_allocation_status(video, message, note):
    video.log = f"{message}\n{note}" if note else message
    video.save(update_fields=["log"])


def allocate(video):
    """Avval kerakli akkauntlarni yaratadi, so'ng segmentlarni ularga biriktiradi."""
    accounts = list(Account.objects.filter(enabled=True))
    pending = list(video.segments.filter(account__isnull=True))
    if not pending:
        return

    capacities = [max(0, account.quota_bytes - account.used_bytes()) for account in accounts]
    existing_free_bytes = sum(capacities)
    quota_bytes = settings.PA_AUTO_QUOTA_MB * 1024 * 1024
    assignments = []
    new_account_count = 0

    for seg in pending:
        account_index = next(
            (index for index, capacity in enumerate(capacities) if capacity >= seg.size),
            None,
        )
        if account_index is None:
            if seg.size > quota_bytes:
                raise ProcessError(
                    f"Segment hajmi ({seg.size / 1024 / 1024:.1f} MB) "
                    f"yangi akkaunt limiti ({settings.PA_AUTO_QUOTA_MB} MB) dan katta."
                )
            account_index = len(capacities)
            capacities.append(quota_bytes)
            new_account_count += 1
        capacities[account_index] -= seg.size
        assignments.append(account_index)

    required_bytes = sum(seg.size for seg in pending)
    required_mb = required_bytes / 1024 / 1024
    available_mb = existing_free_bytes / 1024 / 1024
    if new_account_count and not settings.PA_AUTO_CREATE_ACCOUNTS:
        raise ProcessError(
            f"Video uchun {required_mb:.1f} MB kerak, mavjud akkauntlarda "
            f"{available_mb:.1f} MB bo'sh. Avtomatik akkaunt yaratish o'chirilgan."
        )
    if new_account_count > settings.PA_MAX_AUTO_ACCOUNTS_PER_VIDEO:
        raise ProcessError(
            f"Video uchun {new_account_count} ta yangi akkaunt kerak, lekin "
            f"limit {settings.PA_MAX_AUTO_ACCOUNTS_PER_VIDEO} ta."
        )

    note = video.log
    _save_allocation_status(
        video,
        f"Hisoblandi: video {required_mb:.1f} MB, mavjud bo'sh joy "
        f"{available_mb:.1f} MB, yangi akkauntlar {new_account_count} ta.",
        note,
    )

    planned_bytes = [0] * len(capacities)
    for segment, account_index in zip(pending, assignments):
        planned_bytes[account_index] += segment.size

    new_accounts = []
    for index in range(new_account_count):
        _save_allocation_status(
            video,
            f"Akkauntlar yaratilmoqda: {index + 1}/{new_account_count}.",
            note,
        )
        account = _auto_provision_account(video)
        planned_index = len(accounts) + index
        if planned_bytes[planned_index] > account.quota_bytes:
            raise ProcessError(
                f"Yangi akkaunt quota'si ({account.quota_mb} MB) rejalashtirilgan "
                "video segmentlari uchun yetarli emas."
            )
        new_accounts.append(account)
        _save_allocation_status(
            video,
            f"Akkauntlar yaratildi: {index + 1}/{new_account_count}.",
            note,
        )

    account_pool = accounts + new_accounts
    for segment, account_index in zip(pending, assignments):
        segment.account = account_pool[account_index]
    Segment.objects.bulk_update(pending, ["account"])
    used_account_count = len(set(assignments))
    _save_allocation_status(
        video,
        f"{used_account_count} ta akkaunt tayyor. Video segmentlarini yuklash boshlanmoqda.",
        note,
    )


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


def upload(video, read=None):
    """Yuklanmagan segmentlarni nodelarga yuboradi. [read] berilsa — segment baytlarini
    shu funksiya beradi (worker rejimida R2'dan), aks holda lokal ishchi papkadan o'qiladi."""
    out = workdir(video)
    for seg in video.segments.filter(uploaded=False).select_related("account"):
        remote = f"{seg.account.storage_dir(video.uid)}/{seg.filename}"
        if read is not None:
            pa.upload_file(seg.account, remote, read(seg))
        else:
            with open(out / seg.filename, "rb") as f:
                pa.upload_file(seg.account, remote, f)
        Segment.objects.filter(pk=seg.pk).update(uploaded=True)

    # Playlist har bir ishtirok etgan nodega qo'yiladi: istalgan node /watch/<uid> ni ko'rsata oladi.
    video.playlist = build_playlist(video)
    video.save(update_fields=["playlist"])
    for account in Account.objects.filter(segments__video=video).distinct():
        pa.upload_file(account, f"{account.storage_dir(video.uid)}/index.m3u8", video.playlist.encode())


def delete_uploaded_source(video):
    """Admin orqali yuklangan asl faylni o'chiradi. source_path bilan ko'rsatilgan fayllarga tegilmaydi."""
    if video.source:
        video.source.delete(save=False)
        Video.objects.filter(pk=video.pk).update(source="")
    if video.source_key and r2.enabled():
        r2.delete(video.source_key)
        video.source_key = ""
        Video.objects.filter(pk=video.pk).update(source_key="")


def process_video(video_id):
    """To'liq jarayon. Xatodan keyin qayta ishga tushirilsa, qolgan joyidan davom etadi."""
    video = Video.objects.get(pk=video_id)
    video.status, video.log = "processing", ""
    video.save(update_fields=["status", "log"])
    try:
        has_segments = video.segments.exists()
        resumable = has_segments and all(
            (workdir(video) / name).is_file()
            for name in video.segments.filter(uploaded=False).values_list("filename", flat=True)
        )
        # Lokal fayllar yo'qolgan (server qayta ishga tushgan): qayta bo'lib, yuklanganlarini saqlaymiz.
        if not resumable and has_segments and resplit_keeping_progress(video):
            resumable = True
        if not resumable:
            remove_from_nodes(video)
            # remove_from_nodes statusni "new" qiladi — ishlov davomida "processing" bo'lib tursin.
            video.status = "processing"
            video.save(update_fields=["status"])
            split(video)
        if not video.thumbnail and not video.thumbnail_key:
            generate_thumbnail(video)
        allocate(video)
        upload(video)
        shutil.rmtree(workdir(video), ignore_errors=True)
        if settings.DELETE_SOURCE_AFTER_UPLOAD:
            delete_uploaded_source(video)
        video.status = "ready"
    except (ProcessError, pa.PAError, r2.R2Error) as exc:
        video.status, video.log = "error", str(exc)
    except Exception:
        video.status, video.log = "error", traceback.format_exc()
    video.save(update_fields=["status", "log"])
    _notify_admins(video)
    return video


def _notify_admins(video):
    """Ilovadan yuklangan video tayyor bo'lsa — tasdiqlash uchun botga, xato bo'lsa — ogohlantirish."""
    try:
        from . import telegram_bot

        if video.status == "ready" and video.moderation == "pending":
            telegram_bot.send_moderation_request(video)
        elif video.status == "error":
            telegram_bot.notify_processing_failed(video)
    except Exception as exc:  # noqa: BLE001 — xabar yuborilmasa ham video tayyor
        print(f"Telegram xabar yuborilmadi: {exc}")


# Shu jarayon ichida hozir ishlanayotgan videolar. Server qayta ishga tushsa bo'shab qoladi,
# shuning uchun bazada "processing" bo'lib qotib qolgan videoni aniqlash va qayta boshlash mumkin.
_running = set()
_running_lock = threading.Lock()


def is_running(video_id):
    with _running_lock:
        if video_id in _running or f"dist:{video_id}" in _running:
            return True
    return workers_mode() and Video.objects.filter(
        pk=video_id, worker_stage__in=["queued", "claimed"]
    ).exists()


def process_in_background(video_id):
    """Videoni fonda ishlaydi. Shu jarayonda allaqachon ishlanayotgan bo'lsa, False qaytaradi.

    PROCESSING_MODE=workers bo'lsa va manba R2'da bo'lsa, video tashqi worker'lar navbatiga
    qo'yiladi (ffmpeg bu serverda ishlamaydi)."""
    if workers_mode() and Video.objects.filter(pk=video_id).exclude(source_key="").exists():
        return enqueue(video_id)
    with _running_lock:
        if video_id in _running:
            return False
        _running.add(video_id)

    def run():
        try:
            process_video(video_id)
        finally:
            with _running_lock:
                _running.discard(video_id)
            close_old_connections()

    threading.Thread(target=run, daemon=True).start()
    return True


_orphans_checked = False


def resume_orphaned():
    """Bazada "processing", lekin shu jarayonda ishlamayotgan videolarni qayta boshlaydi."""
    if workers_mode():
        return _resume_orphaned_workers()
    started = []
    # Eski xato tufayli ishlov paytida status "new" bo'lib qolgan, lekin segmentlari bor videolar ham.
    orphans = Video.objects.filter(Q(status="processing") | Q(status="new", segments__isnull=False)).distinct()
    for pk in orphans.values_list("pk", flat=True):
        if process_in_background(pk):
            print(f"Qolib ketgan video #{pk} qayta ishlanmoqda")
            started.append(pk)
    return started


def resume_orphaned_in_background(delay=20):
    """Jarayon boshida bir marta: "processing" holatida qolib ketgan videolarni davom ettiradi.

    Fon ishlov veb-jarayon ichida yuradi; deploy yoki qayta ishga tushish uni o'ldiradi va
    video abadiy "processing" bo'lib qoladi. Bitta worker (render.yaml) bo'lgani uchun shu
    paytda bazada "processing" turgan, lekin bu jarayonda ishlamayotgan video — yetim.
    """
    global _orphans_checked
    with _running_lock:
        if _orphans_checked:
            return
        _orphans_checked = True
    if not settings.PROCESSING_ENABLED:
        return

    def run():
        time.sleep(delay)
        try:
            resume_orphaned()
        except Exception:
            traceback.print_exc()
        finally:
            close_old_connections()

    threading.Thread(target=run, name="resume-orphans", daemon=True).start()


def _tool_available(binary):
    return bool(binary) and shutil.which(binary) is not None


# Avtomatik to'ldirish: feed/detail so'rovlarida ma'lumoti yo'q videolar fonda tiklanadi.
# Xato bo'lsa, shu video bir muddat qayta urinilmaydi (har so'rovda ffmpeg yurmasin).
BACKFILL_RETRY_SECONDS = 3600
_backfill_failed = {}


def backfill_in_background(videos):
    """Ma'lumoti yetishmayotgan videolarni bitta fon oqimida to'ldiradi.

    Boshlangan videolar soni qaytariladi. Allaqachon ishlanayotgan yoki yaqinda
    xato bergan videolar o'tkazib yuboriladi.
    """
    if not getattr(settings, "AUTO_BACKFILL_MEDIA", False):
        return 0
    now = time.monotonic()
    ids = []
    with _running_lock:
        for video in videos:
            key = f"backfill:{video.pk}"
            if key in _running or not needs_backfill(video):
                continue
            if now - _backfill_failed.get(video.pk, -BACKFILL_RETRY_SECONDS) < BACKFILL_RETRY_SECONDS:
                continue
            _running.add(key)
            ids.append(video.pk)
    if not ids:
        return 0

    def run():
        try:
            for pk in ids:
                try:
                    video = Video.objects.get(pk=pk)
                    if needs_backfill(video):
                        backfill_media(video)
                    if needs_backfill(video):
                        # Masalan, serverda ffmpeg yo'q — muqova chiqmadi; keyinroq qayta urinamiz.
                        _backfill_failed[pk] = time.monotonic()
                    else:
                        _backfill_failed.pop(pk, None)
                except Exception:
                    _backfill_failed[pk] = time.monotonic()
                    traceback.print_exc()
                finally:
                    with _running_lock:
                        _running.discard(f"backfill:{pk}")
        finally:
            close_old_connections()

    threading.Thread(target=run, daemon=True).start()
    return len(ids)


# --- Tashlab ketilgan yuklashlarni tozalash ---
# Ilova R2'ga fayl yuklashni boshlab, keyin internet uzilsa yoki ilova yopilsa, bazada
# "new" holatdagi video va (yuklash tugagan bo'lsa) R2'da egasiz fayl qoladi.
# Presigned URL 1 soatda eskiradi, shuning uchun 2 soatdan eski bunday yozuvlar o'chiriladi.
ABANDONED_UPLOAD_AGE = timedelta(hours=2)
CLEANUP_INTERVAL_SECONDS = 30 * 60
_last_cleanup = 0.0
_cleanup_lock = threading.Lock()


def discard_upload(video):
    """Ishlanmagan yuklashni R2'dan va bazadan o'chiradi (R2 xatosi bo'lsa — R2Error)."""
    # Avval R2'dan o'zimiz o'chiramiz: xato bo'lsa yozuv qoladi va keyingi safar yana urinamiz.
    # (post_delete signali R2 xatolarini yutib yuboradi.)
    if video.source_key and r2.enabled():
        r2.delete(video.source_key)
    video.source_key = ""  # signal qayta o'chirmasin
    video.delete()


def cleanup_abandoned_uploads(older_than=ABANDONED_UPLOAD_AGE):
    """Eski, hech qachon ishlanmagan mobil yuklashlarni o'chiradi. (o'chirildi, xato) qaytaradi."""
    cutoff = timezone.now() - older_than
    stale = Video.objects.filter(
        status="new",
        owner__isnull=False,
        created_at__lt=cutoff,
        segments__isnull=True,
    ).exclude(source_key="")
    removed = failed = 0
    for video in stale:
        if is_running(video.pk):
            continue
        try:
            discard_upload(video)
            removed += 1
        except Exception:
            failed += 1
            traceback.print_exc()
    return removed, failed


def cleanup_in_background():
    """Ko'pi bilan har 30 daqiqada bir marta fonda tozalash (so'rovlarni sekinlashtirmaydi)."""
    global _last_cleanup
    with _cleanup_lock:
        now = time.monotonic()
        if _last_cleanup and now - _last_cleanup < CLEANUP_INTERVAL_SECONDS:
            return False
        _last_cleanup = now

    def run():
        try:
            cleanup_abandoned_uploads()
        except Exception:
            traceback.print_exc()
        finally:
            close_old_connections()

    threading.Thread(target=run, daemon=True).start()
    return True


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


# --- Tashqi worker'lar (PROCESSING_MODE=workers) ---
# Bosh server ffmpeg ishlatmaydi: video navbatga qo'yiladi, worker uni oladi (claim), R2'dan
# o'qib segmentlarga bo'ladi, segmentlarni R2'dagi work/<uid>/ ga yuklaydi va natijani
# aytadi (done). So'ng bosh server segmentlarni R2'dan PythonAnywhere nodelariga tarqatadi.
# Worker o'lsa yoki uxlasa, lease muddati o'tgach video boshqa worker'ga beriladi.
WORKER_MAX_ATTEMPTS = 3


def workers_mode():
    return getattr(settings, "PROCESSING_MODE", "local") == "workers"


def work_key(video, filename):
    return f"work/{video.uid}/{filename}"


def enqueue(video_id):
    """Videoni worker navbatiga qo'yadi. Segmentlari allaqachon R2'da (tarqatish xato bergan)
    bo'lsa — qayta kodlamasdan tarqatishni davom ettiradi."""
    with transaction.atomic():
        video = Video.objects.select_for_update().get(pk=video_id)
        if video.worker_stage in ("queued", "claimed"):
            return False
        if video.worker_stage == "distributing" and video.segments.exists():
            video.status, video.log = "processing", "Nodelarga tarqatish davom ettirilmoqda"
            video.save(update_fields=["status", "log"])
            transaction.on_commit(lambda: distribute_in_background(video_id))
            return True
        video.status = "processing"
        video.worker_stage = "queued"
        video.worker = None
        video.lease_until = None
        video.worker_attempts = 0
        video.log = "Worker kutilmoqda"
        video.save(update_fields=["status", "worker_stage", "worker", "lease_until", "worker_attempts", "log"])
    return True


def claim_job(worker):
    """Navbatdagi (yoki lease muddati o'tib ketgan) videoni shu worker'ga beradi."""
    now = timezone.now()
    lease = timedelta(seconds=settings.WORKER_LEASE_SECONDS)
    with transaction.atomic():
        candidates = (
            Video.objects.select_for_update(skip_locked=True)
            .filter(status="processing")
            .filter(Q(worker_stage="queued") | Q(worker_stage="claimed", lease_until__lt=now))
            .order_by("id")
        )
        for video in candidates[:5]:
            if video.worker_stage == "claimed":
                # Oldingi worker javob bermay qoldi — bu ham bir urinish.
                video.worker_attempts += 1
                if video.worker_attempts >= WORKER_MAX_ATTEMPTS:
                    _worker_give_up(video, "Worker'lar videoni bir necha marta tugata olmadi (javob yo'q).")
                    continue
            video.worker_stage = "claimed"
            video.worker = worker
            video.lease_until = now + lease
            video.log = f"Worker «{worker.name}» ishlamoqda"
            video.save(update_fields=["worker_stage", "worker", "lease_until", "worker_attempts", "log"])
            return video
    return None


def extend_lease(video, progress=""):
    video.lease_until = timezone.now() + timedelta(seconds=settings.WORKER_LEASE_SECONDS)
    fields = ["lease_until"]
    if progress:
        video.log = f"Worker «{video.worker.name}»: {progress}"[:2000]
        fields.append("log")
    video.save(update_fields=fields)


def _worker_give_up(video, message):
    video.status, video.log = "error", message
    video.worker_stage, video.worker, video.lease_until = "", None, None
    video.save(update_fields=["status", "log", "worker_stage", "worker", "lease_until", "worker_attempts"])
    transaction.on_commit(lambda: _notify_admins(video))


def worker_failed(video, worker, error, permanent=False):
    """Worker xato berdi: vaqtinchalik bo'lsa — qayta navbat, aks holda video xato holatiga o'tadi."""
    Worker = type(worker)
    Worker.objects.filter(pk=worker.pk).update(jobs_failed=F("jobs_failed") + 1)
    with transaction.atomic():
        video.worker_attempts += 1
        if permanent or video.worker_attempts >= WORKER_MAX_ATTEMPTS:
            _worker_give_up(video, str(error)[:4000])
            return
        video.worker_stage, video.worker, video.lease_until = "queued", None, None
        video.log = f"Worker «{worker.name}» xatosi, qayta navbatda: {error}"[:2000]
        video.save(update_fields=["worker_stage", "worker", "lease_until", "worker_attempts", "log"])


def worker_finished(video, worker, result):
    """Worker segmentlarni R2'ga yukladi: Segment yozuvlari yaratiladi va tarqatish boshlanadi.

    result: {duration, portrait, note, thumbnail, segments: [(fayl, davomiylik, hajm), ...]}
    """
    fresh = result["segments"]
    existing = list(video.segments.order_by("index"))
    same = len(existing) == len(fresh) and all(
        old.filename == name and abs(old.duration - duration) <= 0.01
        for old, (name, duration, _size) in zip(existing, fresh)
    )
    if same:
        # Oldingi urinishda yuklanganlar qayta yuklanmaydi.
        for old, (_name, _duration, size) in zip(existing, fresh):
            if not old.uploaded and old.size != size:
                Segment.objects.filter(pk=old.pk).update(size=size)
    else:
        if existing:
            remove_from_nodes(video)
        Segment.objects.bulk_create(
            Segment(video=video, index=i, filename=name, duration=duration, size=size)
            for i, (name, duration, size) in enumerate(fresh)
        )

    video.duration_seconds = result["duration"]
    video.is_short = classify_short(video, result["duration"], result["portrait"])
    if result.get("thumbnail"):
        video.thumbnail_key = f"thumbnails/{video.uid}.jpg"
    video.status = "processing"
    video.worker_stage = "distributing"
    video.lease_until = None
    video.log = result.get("note") or ""
    video.save(
        update_fields=[
            "duration_seconds", "is_short", "thumbnail_key", "status", "worker_stage", "lease_until", "log",
        ]
    )
    type(worker).objects.filter(pk=worker.pk).update(jobs_done=F("jobs_done") + 1)
    transaction.on_commit(lambda: distribute_in_background(video.pk))


def _read_work_file(video):
    def read(seg):
        return r2.get_bytes(work_key(video, seg.filename))

    return read


def _delete_work_files(video):
    for name in video.segments.values_list("filename", flat=True):
        try:
            r2.delete(work_key(video, name))
        except r2.R2Error:
            traceback.print_exc()


def distribute(video_id):
    """Worker tayyorlagan segmentlarni R2'dan PythonAnywhere nodelariga yuklaydi."""
    video = Video.objects.get(pk=video_id)
    try:
        allocate(video)
        upload(video, read=_read_work_file(video))
        _delete_work_files(video)
        if settings.DELETE_SOURCE_AFTER_UPLOAD:
            delete_uploaded_source(video)
        video.status, video.worker_stage, video.worker = "ready", "", None
    except (ProcessError, pa.PAError, r2.R2Error) as exc:
        # worker_stage "distributing" qoladi: qayta urinishda qayta kodlanmaydi.
        video.status, video.log = "error", str(exc)
    except Exception:
        video.status, video.log = "error", traceback.format_exc()
    video.save(update_fields=["status", "log", "worker_stage", "worker"])
    _notify_admins(video)
    return video


def distribute_in_background(video_id):
    key = f"dist:{video_id}"
    with _running_lock:
        if key in _running:
            return False
        _running.add(key)

    def run():
        try:
            distribute(video_id)
        finally:
            with _running_lock:
                _running.discard(key)
            close_old_connections()

    threading.Thread(target=run, daemon=True).start()
    return True


def _resume_orphaned_workers():
    """Qayta ishga tushganda: tarqatish yarim qolganlarni davom ettiradi, eski (lokal) jarayonda
    qolib ketganlarni worker navbatiga qo'yadi. Navbatdagi/worker'dagi videolarga tegilmaydi."""
    started = []
    for pk in Video.objects.filter(status="processing", worker_stage="distributing").values_list("pk", flat=True):
        if distribute_in_background(pk):
            started.append(pk)
    legacy = (
        Video.objects.filter(Q(status="processing", worker_stage="") | Q(status="new", segments__isnull=False))
        .exclude(source_key="")
        .distinct()
    )
    for pk in legacy.values_list("pk", flat=True):
        if enqueue(pk):
            started.append(pk)
    return started
