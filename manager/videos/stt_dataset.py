"""STT dataset API'siga video va trek audiosini yuborish, natijani kuzatish.

API (https://stt.ziyodev.uz/dataset) audioni bo'laklarga bo'lib, har birini o'z STT'si bilan
eshitadi va Telegram kanalida odam tekshiruviga qo'yadi. Tasdiqlangan bo'laklar o'zbek STT
modelini o'qitishga ketadi.

* submit — audio ffmpeg bilan 16 kHz mono Opus'ga chiqariladi va multipart bilan yuboriladi.
  Trekda vaqt belgili matn (LRC) bo'lsa, har satr bitta segment bo'lib ketadi. 25 MB dan katta
  audio ≤ 20 daqiqalik qismlarga bo'linadi.
* refresh — `updated_after` bilan o'zgargan yozuvlarni olib, SttSubmission'larni yangilaydi.
* delete — API'dan (audio, matn, tekshiruv posti) va R2'dagi nusxadan o'chiradi.

Og'ir ishlar (ffmpeg, yuklash) so'rov ichida emas, bitta fon oqimida navbat bilan bajariladi.
API kaliti faqat serverda: so'rov sarlavhasida yuboriladi, URL'ga yoki logga yozilmaydi.
"""
import json
import logging
import math
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from pathlib import Path

import requests
from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import Max
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone

from . import r2
from .models import SttSubmission, Track, Video

log = logging.getLogger(__name__)

SOURCE = "hls-videos"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
PART_SECONDS = 20 * 60
SEGMENT_MIN, SEGMENT_MAX = 0.5, 30.0
MAX_SEGMENTS = 300
REFRESH_EVERY = 180  # soniya: faqat faol yozuvlar bo'lsa
LOOP_EVERY = 30
RETRIES = 3

KEY_MISSING = "STT_DATASET_API_KEY sozlanmagan."
KEY_INVALID = "STT API kaliti noto'g'ri yoki eskirgan (401). Render'da STT_DATASET_API_KEY ni tekshiring."


class SttError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def configured():
    return bool(settings.STT_DATASET_API_KEY)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _request(method, path, *, params=None, data=None, json_body=None, files=None, timeout=60):
    """API so'rovi: tarmoq va 5xx xatolarida 3 marta, orqaga chekinib qayta uradi.

    [files] — har urinishda yangi ochiladigan fayllar uchun funksiya (oqim qayta o'qilishi uchun).
    """
    if not configured():
        raise SttError(KEY_MISSING)
    url = settings.STT_DATASET_URL.rstrip("/") + path
    headers = {"Authorization": f"Bearer {settings.STT_DATASET_API_KEY}"}
    last = None
    for attempt in range(RETRIES):
        if attempt:
            time.sleep(2 ** attempt)
        opened = files() if files else None
        try:
            resp = requests.request(
                method, url, headers=headers, params=params, data=data, json=json_body,
                files=opened, timeout=(10, timeout),
            )
        except (requests.ConnectionError, requests.Timeout) as exc:
            last = SttError(f"STT serveriga ulanib bo'lmadi: {exc.__class__.__name__}")
            continue
        finally:
            for value in (opened or {}).values():
                try:
                    value[1].close()
                except Exception:  # noqa: BLE001
                    pass
        if resp.status_code >= 500:
            last = SttError(f"STT serveri xato qaytardi ({resp.status_code}).", resp.status_code)
            continue
        if resp.status_code == 401:
            raise SttError(KEY_INVALID, 401)
        if resp.status_code >= 400:
            raise SttError(_error_message(resp), resp.status_code)
        return resp
    raise last


def _error_message(resp):
    try:
        body = resp.json()
    except ValueError:
        return f"STT API xatosi ({resp.status_code})."
    return body.get("message") or body.get("error") or f"STT API xatosi ({resp.status_code})."


def health():
    try:
        resp = requests.get(settings.STT_DATASET_URL.rstrip("/") + "/v1/health", timeout=10)
        return resp.status_code == 200
    except requests.RequestException:
        return False


# ---------------------------------------------------------------------------
# Matn: LRC → segments
# ---------------------------------------------------------------------------

_LRC_STAMP = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")


def lrc_lines(text):
    """LRC matnidan [(soniya, satr, satr_raqami), ...] — vaqt bo'yicha tartiblangan.
    Bir satrda bir nechta vaqt bo'lsa, har biri alohida. Vaqtsiz satrlar tashlanadi."""
    out = []
    for number, line in enumerate((text or "").replace("\r", "").split("\n"), start=1):
        stamps = list(_LRC_STAMP.finditer(line))
        if not stamps:
            continue
        body = line[stamps[-1].end():].strip()
        for m in stamps:
            frac = (m.group(3) or "0").ljust(3, "0")[:3]
            out.append((int(m.group(1)) * 60 + int(m.group(2)) + int(frac) / 1000, body, number))
    out.sort(key=lambda item: item[0])
    return out


def lrc_segments(text, duration):
    """Har satr: start = o'z vaqti, end = keyingi satr vaqti (oxirgisi — audio oxiri).
    Bo'sh, 0.5 s dan qisqa yoki 30 s dan uzun satrlar tashlanadi."""
    lines = lrc_lines(text)
    segments = []
    for i, (start, body, number) in enumerate(lines):
        end = next((t for t, _, _ in lines[i + 1:] if t > start), duration)
        if not body or end is None:
            continue
        length = end - start
        if not SEGMENT_MIN <= length <= SEGMENT_MAX:
            continue
        segments.append({"start": round(start, 2), "end": round(end, 2), "text": body, "id": f"line-{number}"})
    return segments


def has_synced_text(obj):
    return isinstance(obj, Track) and bool(lrc_lines(obj.lyrics))


def _segments_for(obj, duration):
    # Video modelida subtitr maydoni yo'q: videolar matnsiz yuboriladi (API o'zi bo'ladi).
    if isinstance(obj, Track) and obj.lyrics:
        return lrc_segments(obj.lyrics, duration)
    return []


def _part_segments(segments, offset, length):
    """Qismga tushadigan segmentlar, vaqtlari qism boshiga nisbatan."""
    out = []
    for seg in segments:
        # 0.05 s — yaxlitlash farqi (oxirgi satr audio oxirigacha boradi).
        if seg["start"] >= offset and seg["end"] <= offset + length + 0.05:
            end = min(seg["end"] - offset, length)
            out.append(seg | {"start": round(seg["start"] - offset, 2), "end": round(end, 2)})
    return out[:MAX_SEGMENTS]


# ---------------------------------------------------------------------------
# Obyekt ma'lumotlari
# ---------------------------------------------------------------------------


def external_id(obj, part=1):
    base = f"{'video' if isinstance(obj, Video) else 'track'}:{obj.uid}"
    return base if part == 1 else f"{base}:p{part}"


def kind_for(obj):
    return "song" if isinstance(obj, Track) else "speech"


def _speaker(obj):
    """Barqaror ID: videoda egasining ichki ID si, trekda ijrochi nomi. Email/telefon yuborilmaydi."""
    if isinstance(obj, Track):
        name = obj.artist.strip() or "Noma'lum ijrochi"
        return f"artist:{name.lower()}", name
    if obj.owner_id:
        return f"user:{obj.owner_id}", str(obj.owner)
    return "user:admin", "Tomosha"


def _title(obj):
    return str(obj)[:255]


def audio_source(obj, workdir):
    """ffmpeg o'qiydigan manba: R2'dagi asl fayl yoki tayyor videoning HLS playlisti."""
    if isinstance(obj, Track):
        if not obj.audio_key or not r2.enabled():
            raise SttError("Trek audiosi R2'da topilmadi.")
        return r2.presign_get(obj.audio_key, expires=6 * 3600)
    if obj.source_key and r2.enabled():
        return r2.presign_get(obj.source_key, expires=6 * 3600)
    if obj.source_path and Path(obj.source_path).is_file():
        return obj.source_path
    if obj.status == "ready" and obj.playlist:
        # Asl fayl ishlangandan keyin o'chiriladi: audio nodelardagi HLS bo'laklardan olinadi.
        path = Path(workdir) / "index.m3u8"
        path.write_text(obj.playlist)
        return str(path)
    raise SttError("Videoning audiosini olib bo'lmadi: asl fayl ham, tayyor HLS ham yo'q.")


# ---------------------------------------------------------------------------
# ffmpeg
# ---------------------------------------------------------------------------


def _tools():
    ffmpeg, ffprobe = settings.FFMPEG_BIN, settings.FFPROBE_BIN
    for tool in (ffmpeg, ffprobe):
        if not shutil.which(tool):
            raise SttError(f"{tool} bu serverda topilmadi.")
    return ffmpeg, ffprobe


def _run(cmd, timeout=3 * 3600):
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise SttError(f"ffmpeg xatosi: {result.stderr.strip()[-500:]}")


def extract_audio(src, out, ffmpeg):
    cmd = [ffmpeg, "-y", "-loglevel", "error"]
    if str(src).endswith(".m3u8"):
        cmd += ["-protocol_whitelist", "file,http,https,tcp,tls,crypto"]
    cmd += ["-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", "32k", str(out)]
    _run(cmd)


def probe_duration(path, ffprobe):
    result = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    try:
        return float(json.loads(result.stdout)["format"]["duration"])
    except (ValueError, KeyError, TypeError):
        raise SttError("Audio davomiyligini aniqlab bo'lmadi (audio yo'lagi yo'qmi?).") from None


def split_audio(path, duration, ffmpeg):
    """25 MB dan katta audio → [(fayl, boshlanish, uzunlik), ...] ≤ 20 daqiqalik qismlar."""
    path = Path(path)
    if path.stat().st_size <= MAX_UPLOAD_BYTES:
        return [(path, 0.0, duration)]
    parts = []
    for i in range(math.ceil(duration / PART_SECONDS)):
        start = i * PART_SECONDS
        out = path.with_name(f"part{i + 1}.ogg")
        _run([ffmpeg, "-y", "-loglevel", "error", "-ss", str(start), "-t", str(PART_SECONDS),
              "-i", str(path), "-c", "copy", str(out)])
        parts.append((out, float(start), min(PART_SECONDS, duration - start)))
    return parts


# ---------------------------------------------------------------------------
# Natijani qo'llash
# ---------------------------------------------------------------------------


def apply_item(sub, item):
    """API qaytargan yozuvni SttSubmission'ga yozadi (saqlamaydi)."""
    segments = item.get("segments") or []
    sub.remote_id = str(item.get("id") or sub.remote_id)
    sub.status = item.get("status") or sub.status
    sub.error = item.get("error") or ""
    sub.segments = segments
    sub.approved_count = sum(1 for s in segments if s.get("status") == "approved")
    sub.rejected_count = sum(1 for s in segments if s.get("status") == "rejected")
    sub.pending_count = sum(1 for s in segments if s.get("status") == "pending")
    sub.approved_seconds = round(
        sum(float(s.get("sec") or 0) for s in segments if s.get("status") == "approved"), 1
    )
    matches = [float(s["match"]) for s in segments if s.get("match") is not None]
    sub.match_avg = round(sum(matches) / len(matches), 3) if matches else None
    sub.remote_updated_at = item.get("updated_at") or sub.remote_updated_at
    return sub


# ---------------------------------------------------------------------------
# Yuborish
# ---------------------------------------------------------------------------


def queue_submissions(objects, user=None, force=False):
    """Tanlangan video/treklar uchun "yuborilmoqda" yozuvlarini yaratadi va fon oqimini uyg'otadi.
    Allaqachon yuborilganlar o'tkazib yuboriladi ([force] — qayta yuborish, faol bo'lmasa).
    Qaytaradi: navbatga qo'yilganlar soni."""
    if not configured():
        raise SttError(KEY_MISSING)
    queued = 0
    for obj in objects:
        ext = external_id(obj)
        sub = SttSubmission.objects.filter(external_id=ext).first()
        busy = SttSubmission.ACTIVE if force else SttSubmission.ACTIVE + ("reviewed",)
        if sub and sub.status in busy:
            continue
        sub = sub or SttSubmission(external_id=ext)
        sub.video = obj if isinstance(obj, Video) else None
        sub.track = obj if isinstance(obj, Track) else None
        sub.kind = kind_for(obj)
        sub.title = _title(obj)
        sub.status = "sending"
        sub.error = ""
        sub.submitted_by = user
        sub.submitted_at = timezone.now()
        sub.save()
        queued += 1
    if queued:
        ensure_started()
        _wake.set()
    return queued


def submit(sub):
    """Bitta obyekt audiosini chiqarib, (kerak bo'lsa qismlab) API'ga yuboradi. Fon oqimida ishlaydi."""
    obj = sub.video or sub.track
    if obj is None:
        raise SttError("Video yoki trek o'chirilgan.")
    ffmpeg, ffprobe = _tools()
    speaker, speaker_name = _speaker(obj)
    with tempfile.TemporaryDirectory(prefix="stt-") as tmp:
        src = audio_source(obj, tmp)
        full = Path(tmp) / "audio.ogg"
        extract_audio(src, full, ffmpeg)
        duration = probe_duration(full, ffprobe)
        segments = _segments_for(obj, duration)
        parts = split_audio(full, duration, ffmpeg)
        for number, (path, offset, length) in enumerate(parts, start=1):
            part_sub = sub if number == 1 else _part_record(sub, obj, number)
            if part_sub.remote_id:
                # Qayta yuborish: API bir xil external_id uchun eskisini qaytaradi — avval o'chiramiz.
                _remote_delete(part_sub)
                part_sub.remote_id = ""
            part_sub.part = number
            part_sub.offset_seconds = offset
            part_sub.duration_seconds = round(length, 2)
            part_segments = _part_segments(segments, offset, length)
            part_sub.sent_text_segments = len(part_segments)
            title = _title(obj) if len(parts) == 1 else f"{_title(obj)} ({number}/{len(parts)}-qism)"
            fields = {
                "external_id": part_sub.external_id,
                "source": SOURCE,
                "speaker": speaker,
                "speaker_name": speaker_name,
                "title": title[:255],
                "kind": kind_for(obj),
            }
            if part_segments:
                fields["segments"] = json.dumps(part_segments, ensure_ascii=False)
            part_sub.audio_key = _store_audio(path, part_sub, ffmpeg)
            resp = _request(
                "POST", "/v1/items", data=fields,
                files=lambda p=path: {"audio": (p.name, open(p, "rb"), "audio/ogg")},
                timeout=300,
            )
            apply_item(part_sub, resp.json())
            part_sub.save()


def _part_record(root, obj, number):
    ext = external_id(obj, number)
    sub, _ = SttSubmission.objects.get_or_create(external_id=ext)
    sub.video, sub.track = root.video, root.track
    sub.kind, sub.title = root.kind, root.title
    sub.status, sub.error = "sending", ""
    sub.submitted_by, sub.submitted_at = root.submitted_by, root.submitted_at
    return sub


def _audio_key(sub):
    return f"stt-audio/{sub.external_id.replace(':', '_')}.m4a"


def _store_audio(path, sub, ffmpeg):
    """Tekshirish pleeri uchun audio nusxasi R2'ga qo'yiladi (asl fayl o'chib ketadi).
    AAC (m4a): iOS ilovasi ogg/opus'ni ijro eta olmaydi, brauzerlar esa m4a'ni ham o'ynaydi."""
    if not r2.enabled():
        return ""
    key = _audio_key(sub)
    player = Path(path).with_suffix(".m4a")
    try:
        _run([ffmpeg, "-y", "-loglevel", "error", "-i", str(path), "-c:a", "aac", "-b:a", "48k",
              "-movflags", "+faststart", str(player)], timeout=1800)
        with open(player, "rb") as fh:
            resp = requests.put(
                r2._presign("PUT", key, 900), data=fh, headers={"Content-Type": "audio/mp4"}, timeout=300
            )
        resp.raise_for_status()
        return key
    except Exception:  # noqa: BLE001 — pleersiz ham dataset ishlayveradi
        log.warning("STT audio R2'ga yuklanmadi: %s", sub.external_id)
        return ""


# ---------------------------------------------------------------------------
# Kuzatish
# ---------------------------------------------------------------------------

_last_refresh = {"at": None}


def last_refresh_at():
    return _last_refresh["at"]


def refresh(max_pages=20):
    """O'zgargan yozuvlarni (eskisidan boshlab) olib, SttSubmission'larni yangilaydi.
    Qaytaradi: yangilangan yozuvlar soni."""
    cursor = SttSubmission.objects.aggregate(m=Max("remote_updated_at"))["m"] or 0
    updated = 0
    for _ in range(max_pages):
        resp = _request(
            "GET", "/v1/items", params={"source": SOURCE, "updated_after": max(cursor - 1, 0), "limit": 100}
        )
        body = resp.json()
        items = body if isinstance(body, list) else (body.get("items") or body.get("results") or [])
        if not items:
            break
        by_ext = {s.external_id: s for s in SttSubmission.objects.filter(
            external_id__in=[i.get("external_id") for i in items]
        )}
        newest = cursor
        for item in items:
            newest = max(newest, int(item.get("updated_at") or 0))
            sub = by_ext.get(item.get("external_id"))
            if sub is None or sub.status in ("deleted", "sending"):
                continue
            if sub.remote_updated_at == item.get("updated_at") and sub.remote_id:
                continue
            apply_item(sub, item)
            sub.save()
            updated += 1
        if newest <= cursor or len(items) < 100:
            break
        cursor = newest
    _last_refresh["at"] = timezone.now()
    return updated


# ---------------------------------------------------------------------------
# O'chirish
# ---------------------------------------------------------------------------


def _remote_delete(sub):
    if sub.remote_id:
        try:
            _request("DELETE", f"/v1/items/{sub.remote_id}")
        except SttError as exc:
            if exc.status != 404:
                raise
    if sub.audio_key and r2.enabled():
        try:
            r2.delete(sub.audio_key)
        except r2.R2Error:
            log.warning("STT audio R2'dan o'chirilmadi: %s", sub.external_id)


def delete(sub):
    """API'dan (audio, matn, tekshiruv posti) va R2'dagi nusxadan o'chiradi; yozuv "o'chirilgan" bo'ladi."""
    _remote_delete(sub)
    sub.remote_id = ""
    sub.audio_key = ""
    sub.status = "deleted"
    sub.error = ""
    sub.segments = []
    sub.approved_count = sub.rejected_count = sub.pending_count = 0
    sub.approved_seconds = 0
    sub.match_avg = None
    sub.save()


@receiver(pre_delete, sender=Video)
@receiver(pre_delete, sender=Track)
def _forget_on_delete(sender, instance, **kwargs):
    """Video/trek o'chirilsa, uning audiosi datasetda qolmasin: API'dan ham o'chiriladi.
    FK SET_NULL bo'lgani uchun yozuv qoladi va fon oqimi uni o'chiradi (xato bo'lsa qayta uradi)."""
    field = "video" if sender is Video else "track"
    ids = list(SttSubmission.objects.filter(**{field: instance}).values_list("pk", flat=True))
    if ids:
        SttSubmission.objects.filter(pk__in=ids).update(error="Manba o'chirildi — API'dan o'chirilmoqda.")
        transaction.on_commit(lambda: _wake.set())


def purge_orphans():
    """Manbasi o'chgan yozuvlarni API'dan va bazadan o'chiradi."""
    for sub in SttSubmission.objects.filter(video__isnull=True, track__isnull=True):
        try:
            _remote_delete(sub)
        except SttError as exc:
            SttSubmission.objects.filter(pk=sub.pk).update(error=f"API'dan o'chirib bo'lmadi: {exc}")
            continue
        sub.delete()


# ---------------------------------------------------------------------------
# Fon oqimi
# ---------------------------------------------------------------------------

_started = False
_start_lock = threading.Lock()
_wake = threading.Event()


def run_pending():
    """"Yuborilmoqda" holatidagi yozuvlarni navbat bilan yuboradi (server qayta ishga tushsa ham)."""
    while True:
        sub = SttSubmission.objects.filter(status="sending", part=1).order_by("submitted_at", "id").first()
        if sub is None:
            return
        try:
            submit(sub)
        except Exception as exc:  # noqa: BLE001 — xato yozuvga yoziladi, navbat to'xtamaydi
            if not isinstance(exc, SttError):
                traceback.print_exc()
            SttSubmission.objects.filter(pk=sub.pk).update(
                status="failed", error=str(exc)[:2000] or exc.__class__.__name__
            )


def tick(now=None):
    """Fon oqimining bir aylanishi: o'chirilganlar, navbat, kerak bo'lsa yangilash."""
    if not configured():
        return
    purge_orphans()
    run_pending()
    now = now or time.monotonic()
    active = SttSubmission.objects.filter(status__in=("queued", "processing", "pending")).exists()
    if active and now - _state["last_refresh"] >= REFRESH_EVERY:
        _state["last_refresh"] = now
        refresh()


_state = {"last_refresh": 0.0}


def _loop():
    while True:
        try:
            tick()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        finally:
            close_old_connections()
        _wake.wait(LOOP_EVERY)
        _wake.clear()


def ensure_started():
    global _started
    if _started or not settings.STT_DATASET_WORKER:
        return
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, name="stt-dataset", daemon=True).start()
