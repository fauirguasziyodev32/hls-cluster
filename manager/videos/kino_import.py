"""Admin botga yuborgan kinoni qabul qilish (2 GB gacha).

Oqim: video + caption → caption tahlili (nom, qism, sifat, "Kod") → kino katalogidan ma'lumot →
navbat (TelegramImport) → fayl Telegram'dan oqim bilan R2'ga (multipart, diskka yozmasdan) →
Video yaratiladi va odatdagidek worker'larda HLS'ga ishlanadi.

Bot API faqat 20 MB gacha faylni beradi. Kattasi MTProto (Telethon) orqali bot nomidan yuklanadi:
buning uchun Render'da TG_API_ID va TG_API_HASH (my.telegram.org) kerak.
"""
import asyncio
import os
import re
import threading
import time
import traceback
from pathlib import PurePosixPath

import requests
from django.conf import settings
from django.db import close_old_connections
from django.db.models import Q

from . import r2
from .models import AppUser, CatalogTitle, Category, NotificationSettings, TelegramImport, Video

BOT_API_LIMIT = 20 * 1024 * 1024
MAX_FILE_SIZE = 2000 * 1024 * 1024  # Telegram bot fayl chegarasi
PROGRESS_EVERY = 8  # soniya: holat xabari shu oraliqda yangilanadi
KEEPALIVE_EVERY = 240  # Render free uxlab qolmasligi uchun

_lock = threading.Lock()
_worker = None


class ImportError_(Exception):
    pass


# ---------------------------------------------------------------------------
# Caption
# ---------------------------------------------------------------------------

_EMOJI = re.compile(r"^[\W_]+", re.UNICODE)  # satr boshidagi emoji/belgilar
_SUFFIX = re.compile(
    r"\s*(?:\(|\[)?\b(?:yuqori|o'?rta|past)\s+sifat(?:da|li)?\b(?:\)|\])?\s*$|\s*\b(?:full\s*)?hd\b\s*$",
    re.IGNORECASE,
)
_CODE = re.compile(r"\bkod\s*[:№#-]?\s*(\d{1,7})\b", re.IGNORECASE)
_QUALITY = re.compile(r"\b(2160p|1440p|1080p|720p|480p|360p|240p|4k)\b", re.IGNORECASE)
_EPISODE = re.compile(r"\b(\d{1,4})\s*-?\s*(?:qism|seriya|qismi)\b", re.IGNORECASE)
_SITE = re.compile(r"^\s*(?:https?://)?(?:www\.)?[\w-]+\.(?:net|com|uz|tv|org|ru)\S*\s*$", re.IGNORECASE)


def parse_caption(text):
    """Captiondan nom, qism, sifat va katalog kodini ajratadi.

    🎬 Kingsman 2 Oltin halqa yuqori sifatda
    📺 720p            (serialda: "📺 serial", alohida satrda "12-qism")
    🔢 Kod: 549
    🌐 uzmovi.net
    """
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    info = {"title": "", "episode": None, "quality": "", "code": None, "serial": False}
    for line in lines:
        plain = _EMOJI.sub("", line).strip()
        if m := _CODE.search(plain):
            info["code"] = int(m.group(1))
            continue
        if _SITE.match(plain):
            continue
        if m := _QUALITY.search(plain):
            info["quality"] = m.group(1).lower().replace("4k", "2160p")
            if len(plain) <= 12:
                continue
        if plain.lower() in {"serial", "film", "kino", "multfilm"}:
            info["serial"] = plain.lower() == "serial"
            continue
        if (m := _EPISODE.search(plain)) and info["episode"] is None:
            info["episode"] = int(m.group(1))
            info["serial"] = True
            rest = _EPISODE.sub("", plain).strip(" -—·,")
            if not rest or info["title"]:
                continue
            plain = rest
        if not info["title"]:
            info["title"] = _SUFFIX.sub("", plain).strip(" -—·,")[:200]
    return info


def video_title(info, catalog):
    name = catalog.title if catalog else info["title"]
    name = name or "Kino"
    if catalog and catalog.year and catalog.kind == "film":
        name = f"{name} ({catalog.year})"
    if info["episode"]:
        name = f"{name} — {info['episode']}-qism"
    return name[:200]


def video_description(info, catalog):
    if not catalog:
        return ""
    facts = []
    if catalog.imdb:
        facts.append(f"⭐ IMDb {catalog.imdb:g}")
    if catalog.year:
        facts.append(f"📅 {catalog.year}")
    if catalog.genres:
        facts.append("🎭 " + ", ".join(catalog.genres))
    if catalog.countries:
        facts.append("🌍 " + ", ".join(catalog.countries))
    if catalog.language:
        facts.append(f"🗣 {catalog.language}")
    if info.get("quality"):
        facts.append(f"🎞 {info['quality']}")
    parts = [p for p in [catalog.alt_title and f"Asl nomi: {catalog.alt_title}", catalog.description] if p]
    parts.append(" · ".join(facts))
    return "\n\n".join(p for p in parts if p)


def _category_for(catalog, info):
    wanted = ["Serial", "Seriallar", "Film"] if (info["serial"] or (catalog and catalog.kind == "serial")) else ["Film"]
    for name in wanted:
        match = Category.objects.filter(kind="video", name__iexact=name).first()
        if match:
            return match.name
    return "Film" if not Category.objects.filter(kind="video").exists() else ""


def import_owner():
    cfg = NotificationSettings.load()
    if cfg.import_owner_id:
        return cfg.import_owner
    owner = AppUser.objects.create(first_name="Tomosha Kino")
    cfg.import_owner = owner
    cfg.save(update_fields=["import_owner", "updated_at"])
    return owner


# ---------------------------------------------------------------------------
# Navbatga qo'shish (webhook ichida, tez)
# ---------------------------------------------------------------------------


def attachment(message):
    video = message.get("video")
    if video:
        return video
    document = message.get("document")
    if document and (document.get("mime_type") or "").startswith("video/"):
        return document
    return None


def duplicate_of(imp):
    """Shu kino (kod + qism + sifat) avval yuklanganmi."""
    if not imp.code:
        return None
    return (
        TelegramImport.objects.filter(code=imp.code, episode=imp.episode, quality=imp.quality)
        .filter(status__in=["queued", "downloading", "done"])
        .exclude(pk=imp.pk)
        .first()
    )


def create_import(message):
    """Xabardan TelegramImport yaratadi (yoki takror bo'lsa qaytaradi)."""
    att = attachment(message)
    if not att:
        raise ImportError_("Video fayl topilmadi.")
    caption = message.get("caption") or ""
    info = parse_caption(caption)
    catalog = CatalogTitle.objects.filter(pk=info["code"]).first() if info["code"] else None
    chat_id = message["chat"]["id"]
    existing = TelegramImport.objects.filter(chat_id=chat_id, message_id=message["message_id"]).first()
    if existing:
        return existing, False
    file_name = att.get("file_name") or ""
    imp = TelegramImport(
        chat_id=chat_id,
        message_id=message["message_id"],
        caption=caption[:4000],
        file_id=att["file_id"],
        file_name=file_name[:255],
        mime_type=(att.get("mime_type") or "video/mp4")[:100],
        file_size=att.get("file_size") or 0,
        duration=att.get("duration"),
        width=att.get("width"),
        height=att.get("height"),
        code=info["code"],
        title=video_title(info, catalog) if (catalog or info["title"]) else (PurePosixPath(file_name).stem or "Kino")[:200],
        episode=info["episode"],
        quality=info["quality"] or _quality_from_height(att.get("height")),
        catalog=catalog,
    )
    imp.save()
    if duplicate_of(imp):
        imp.status = "duplicate"
        imp.save(update_fields=["status", "updated_at"])
    return imp, True


def _quality_from_height(height):
    if not height:
        return ""
    for q in (2160, 1440, 1080, 720, 480, 360):
        if height >= q * 0.9:
            return f"{q}p"
    return f"{height}p"


def mtproto_ready():
    return bool(settings.TG_API_ID and settings.TG_API_HASH and settings.TELEGRAM_BOT_TOKEN)


def can_download(imp):
    """Qaytaradi: xato matni yoki None."""
    if imp.file_size and imp.file_size > MAX_FILE_SIZE:
        return "Fayl 2 GB dan katta — Telegram bot uni yuklab ololmaydi."
    if (not imp.file_size or imp.file_size > BOT_API_LIMIT) and not mtproto_ready():
        return (
            "20 MB dan katta video uchun serverda TG_API_ID va TG_API_HASH sozlanmagan "
            "(my.telegram.org → API development tools)."
        )
    if not r2.enabled():
        return "R2 sozlanmagan — kino saqlanadigan joy yo'q."
    return None


# ---------------------------------------------------------------------------
# Holat xabari
# ---------------------------------------------------------------------------


def _mb(n):
    return f"{n / 1024 / 1024:,.0f} MB".replace(",", " ")


def status_text(imp):
    c = imp.catalog
    head = [f"🎬 {imp.title}"]
    meta = []
    if imp.quality:
        meta.append(f"📺 {imp.quality}")
    if imp.code:
        meta.append(f"🔢 Kod {imp.code}")
    if imp.file_size:
        meta.append(f"💾 {_mb(imp.file_size)}")
    if meta:
        head.append(" · ".join(meta))
    if c:
        facts = [x for x in [c.year and str(c.year), c.imdb and f"IMDb {c.imdb:g}", ", ".join(c.genres[:3])] if x]
        head.append("📚 Katalogda topildi" + (f": {' · '.join(facts)}" if facts else ""))
    elif imp.code:
        head.append(f"⚠️ Katalogda {imp.code}-kod yo'q — nom captiondan olindi")
    else:
        head.append("ℹ️ Captionda «Kod» yo'q — nom captiondan olindi")

    if imp.status == "queued":
        ahead = TelegramImport.objects.filter(status__in=["queued", "downloading"], pk__lt=imp.pk).count()
        state = "⏳ Navbatda" + (f" ({ahead} ta oldinda)" if ahead else " — hozir boshlanadi")
    elif imp.status == "downloading":
        if imp.file_size:
            pct = min(100, int(imp.downloaded * 100 / imp.file_size))
            bar = "▓" * (pct // 10) + "░" * (10 - pct // 10)
            state = f"⬇️ Yuklanmoqda {bar} {pct}%  ({_mb(imp.downloaded)} / {_mb(imp.file_size)})"
        else:
            state = f"⬇️ Yuklanmoqda… {_mb(imp.downloaded)}"
    elif imp.status == "done":
        state = "✅ Saqlandi. Video HLS'ga ishlanmoqda — tayyor bo'lgach lentada chiqadi."
    elif imp.status == "duplicate":
        state = "♻️ Bu kino (shu kod, qism va sifat) avval yuklangan."
    else:
        state = f"❌ Xato: {imp.error[:300]}"
    return "\n".join(head + ["", state])


def status_markup(imp):
    from .telegram_bot import _btn

    rows = []
    if imp.status == "duplicate":
        rows.append([_btn("♻️ Baribir yuklash", f"kino:force:{imp.pk}"), _btn("✖️ Kerak emas", "msg:del")])
    elif imp.status == "failed":
        rows.append([_btn("🔁 Qayta urinish", f"kino:retry:{imp.pk}")])
    elif imp.status in {"queued", "downloading"}:
        rows.append([_btn("✖️ Bekor qilish", f"kino:cancel:{imp.pk}")])
    elif imp.status == "done" and imp.video_id:
        rows.append([_btn("👁 Videoni ko'rish", f"vid:card:{imp.video.uid}")])
    return {"inline_keyboard": rows} if rows else None


def show_status(imp):
    """Holat xabarini yuboradi yoki tahrirlaydi (xato bo'lsa jim o'tadi)."""
    from .telegram_bot import TelegramBotError, _api_request, send_message

    text = status_text(imp)
    markup = status_markup(imp)
    try:
        if imp.status_message_id:
            payload = {"chat_id": imp.chat_id, "message_id": imp.status_message_id, "text": text}
            payload["reply_markup"] = markup or {"inline_keyboard": []}
            _api_request("editMessageText", payload)
        else:
            sent = send_message(imp.chat_id, text, markup)
            imp.status_message_id = sent.get("message_id")
            TelegramImport.objects.filter(pk=imp.pk).update(status_message_id=imp.status_message_id)
    except TelegramBotError as exc:
        if "not modified" not in str(exc):
            print(f"Kino holati yangilanmadi: {exc}")


# ---------------------------------------------------------------------------
# Fon ishchi: navbatdagi importlarni ketma-ket bajaradi
# ---------------------------------------------------------------------------


def ensure_worker():
    """Navbat bo'sh bo'lmasa fon ishchini ishga tushiradi (bir jarayonda bittadan)."""
    global _worker
    with _lock:
        if _worker and _worker.is_alive():
            return False
        # Oldingi jarayon (deploy/restart) yarim qoldirgan yuklashlar qaytadan boshlanadi.
        TelegramImport.objects.filter(status="downloading").update(status="queued", downloaded=0)
        if not TelegramImport.objects.filter(status="queued").exists():
            return False
        _worker = threading.Thread(target=_run_queue, name="kino-import", daemon=True)
        _worker.start()
        return True


_resumed = False


def resume_once():
    """Server ishga tushgach birinchi so'rovda: qolib ketgan navbatni davom ettiradi (bir marta)."""
    global _resumed
    if _resumed:
        return
    _resumed = True
    try:
        ensure_worker()
    except Exception:  # noqa: BLE001 — sayt ishlashiga xalaqit bermasin
        traceback.print_exc()


def _run_queue():
    last_ping = 0.0
    try:
        while True:
            close_old_connections()
            imp = TelegramImport.objects.filter(status="queued").order_by("pk").first()
            if imp is None:
                return
            if time.monotonic() - last_ping > KEEPALIVE_EVERY:
                _keepalive()
                last_ping = time.monotonic()
            run_import(imp)
    except Exception:
        traceback.print_exc()
    finally:
        close_old_connections()


def _keepalive():
    """Render free 15 daqiqa so'rovsiz qolsa uxlaydi — uzoq yuklash paytida o'zimizni uyg'oq tutamiz."""
    host = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
    if not host:
        return
    try:
        requests.get(f"https://{host}/healthz", timeout=10)
    except requests.RequestException:
        pass


def run_import(imp):
    error = can_download(imp)
    if error:
        _fail(imp, error)
        return
    imp.status = "downloading"
    imp.downloaded = 0
    imp.error = ""
    imp.save(update_fields=["status", "downloaded", "error", "updated_at"])
    show_status(imp)

    name = imp.file_name or f"kino-{imp.code or imp.pk}.mp4"
    if "." not in name:
        name += ".mp4"
    key = r2.new_key(name)
    state = {"last_edit": time.monotonic(), "last_ping": time.monotonic()}

    def progress(done):
        imp.downloaded = done
        now = time.monotonic()
        if now - state["last_edit"] >= PROGRESS_EVERY:
            state["last_edit"] = now
            TelegramImport.objects.filter(pk=imp.pk).update(downloaded=done)
            if TelegramImport.objects.filter(pk=imp.pk, status="failed").exists():
                raise ImportError_("Admin bekor qildi.")
            show_status(imp)
        if now - state["last_ping"] >= KEEPALIVE_EVERY:
            state["last_ping"] = now
            _keepalive()

    try:
        with r2.MultipartWriter(key, content_type=imp.mime_type or "video/mp4") as writer:
            if imp.file_size and imp.file_size <= BOT_API_LIMIT:
                size = _download_bot_api(imp, writer, progress)
            else:
                size = _download_mtproto(imp, writer, progress)
        if not size:
            raise ImportError_("Telegram'dan bo'sh fayl keldi.")
    except Exception as exc:  # noqa: BLE001 — xato admin'ga ko'rsatiladi
        traceback.print_exc()
        imp.refresh_from_db(fields=["status"])
        if imp.status == "failed":  # bekor qilingan
            show_status(imp)
            return
        _fail(imp, str(exc) or exc.__class__.__name__)
        return

    imp.refresh_from_db(fields=["status"])
    if imp.status == "failed":
        r2.delete(key)
        show_status(imp)
        return
    video = _create_video(imp, key)
    imp.status = "done"
    imp.downloaded = size
    imp.file_size = imp.file_size or size
    imp.video = video
    imp.save(update_fields=["status", "downloaded", "file_size", "video", "updated_at"])
    show_status(imp)
    from .services import process_in_background

    process_in_background(video.pk)


def _fail(imp, message):
    imp.status = "failed"
    imp.error = message[:2000]
    imp.save(update_fields=["status", "error", "updated_at"])
    show_status(imp)


def _create_video(imp, key):
    info = parse_caption(imp.caption)
    catalog = imp.catalog
    tags = list(catalog.genres[:8]) if catalog else []
    return Video.objects.create(
        title=imp.title[:200],
        description=video_description(info | {"quality": imp.quality}, catalog),
        category=_category_for(catalog, info),
        language="uz",
        tags=tags,
        owner=import_owner(),
        source_key=key,
        moderation="approved",  # admin o'zi yuklagan
        catalog=catalog,
        episode=imp.episode,
        quality=imp.quality,
        duration_seconds=imp.duration,
    )


# ---------------------------------------------------------------------------
# Yuklab olish
# ---------------------------------------------------------------------------


def _download_bot_api(imp, writer, progress):
    from .telegram_bot import TELEGRAM_API, _api_request, bot_token

    info = _api_request("getFile", {"file_id": imp.file_id})
    path = info.get("file_path")
    if not path:
        raise ImportError_("Telegram fayl manzilini bermadi.")
    done = 0
    with requests.get(f"{TELEGRAM_API}/file/bot{bot_token()}/{path}", stream=True, timeout=(10, 120)) as resp:
        resp.raise_for_status()
        for chunk in resp.iter_content(chunk_size=1024 * 1024):
            if chunk:
                writer.write(chunk)
                done += len(chunk)
                progress(done)
    return done


MTPROTO_SEGMENT = 100 * 1024 * 1024  # bitta yordamchi jarayon yuklaydigan hajm (512 KB ga karrali)
READ_SIZE = 512 * 1024


def _download_mtproto(imp, writer, progress):
    """Katta faylni ~100 MB lik bo'laklarda, har birini alohida qisqa jarayonda yuklaydi.

    Telethon bitta jarayonda uzoq yuklaganda xotirani qaytarmaydi (Render'da ~550 MB da
    server o'ldirilardi). Yordamchi jarayon (videos.mtproto_fetch) baytlarni stdout'ga
    yozadi, bu yerda ular to'g'ridan-to'g'ri R2'ga oqadi."""
    session = _mtproto_session()
    done = 0
    while True:
        got = _fetch_segment(imp, session, done, writer, lambda n: progress(done + n))
        done += got
        if got < MTPROTO_SEGMENT or (imp.file_size and done >= imp.file_size):
            return done


def _fetch_segment(imp, session, offset, writer, on_progress):
    import subprocess
    import sys
    import tempfile

    env = {
        **os.environ,
        "TG_API_ID": str(settings.TG_API_ID),
        "TG_API_HASH": settings.TG_API_HASH,
        "TG_SESSION": session,
        "TG_MESSAGE_ID": str(imp.message_id),
        "TG_OFFSET": str(offset),
        "TG_LIMIT": str(MTPROTO_SEGMENT),
    }
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(
            [sys.executable, "-m", "videos.mtproto_fetch"],
            cwd=str(settings.BASE_DIR), env=env, stdout=subprocess.PIPE, stderr=err,
        )
        got = 0
        try:
            while True:
                chunk = proc.stdout.read(READ_SIZE)
                if not chunk:
                    break
                writer.write(chunk)
                got += len(chunk)
                on_progress(got)
            code = proc.wait(timeout=60)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        if code == 3:
            raise ImportError_("Xabar topilmadi yoki o'chirilgan — videoni botga qayta yuboring.")
        if code != 0:
            err.seek(0)
            tail = err.read()[-600:].decode("utf-8", "replace").strip()
            raise ImportError_(f"Telegram'dan yuklab bo'lmadi: {tail or f'kod {code}'}")
        return got


def _mtproto_session():
    """Avtorizatsiya qilingan bot sessiyasi (bazada saqlanadi: har safar login cheklovga olib keladi)."""
    cfg = NotificationSettings.load()
    session = asyncio.run(_mtproto_login(cfg.mtproto_session))
    if session and session != cfg.mtproto_session:
        NotificationSettings.objects.filter(pk=cfg.pk).update(mtproto_session=session)
    return session


async def _mtproto_login(session):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    client = TelegramClient(
        StringSession(session or None),
        int(settings.TG_API_ID),
        settings.TG_API_HASH,
        connection_retries=5,
        request_retries=5,
    )
    await client.start(bot_token=settings.TELEGRAM_BOT_TOKEN)
    try:
        return client.session.save()
    finally:
        await client.disconnect()


# ---------------------------------------------------------------------------
# Bot tugmalari
# ---------------------------------------------------------------------------


def handle_callback(action, arg):
    """kino:<action>:<id> — javob matnini qaytaradi."""
    imp = TelegramImport.objects.filter(pk=int(arg) if arg.isdigit() else 0).first()
    if imp is None:
        return "Topilmadi"
    if action == "force" and imp.status == "duplicate":
        imp.status = "queued"
    elif action == "retry" and imp.status == "failed":
        imp.status = "queued"
        imp.error = ""
    elif action == "cancel" and imp.status in {"queued", "downloading"}:
        imp.status = "failed"
        imp.error = "Admin bekor qildi."
    else:
        return "Holat o'zgargan"
    imp.save(update_fields=["status", "error", "updated_at"])
    show_status(imp)
    ensure_worker()
    return {"force": "Navbatga qo'shildi", "retry": "Qayta navbatda", "cancel": "Bekor qilindi"}[action]


def queue_summary():
    active = TelegramImport.objects.filter(Q(status="queued") | Q(status="downloading")).count()
    done = TelegramImport.objects.filter(status="done").count()
    return active, done
