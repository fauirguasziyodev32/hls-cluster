"""Telegram admin bot (webhook).

Imkoniyatlar (faqat admin uchun — ID'lar admin paneldagi Telegram sozlamalarida):
- ilovadan yuklangan videolarni preview bilan tasdiqlash / rad etish / o'chirish;
- serverlar soni va bo'sh joy, yangi server ochish, avto-jadvalni sozlash;
- cron-job.org akkaunt (API key) qo'shish;
- workerlar (video ishlovchi tashqi serverlar): holat, token berish, to'xtatish;
- botga video yuborib yuklash.

Boshqaruv: pastki menyu tugmalari + har bo'limdagi inline tugmalar (xabar joyida
almashadi). Kalit, raqam yoki nom kerak bo'lsa bot o'zi so'raydi (/cancel — bekor).
"""
import html
import json
import logging
import re
import secrets
import tempfile
import threading
from datetime import timedelta
from pathlib import PurePosixPath
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.core.files import File
from django.db import close_old_connections
from django.db.models import Count, Q, Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.text import get_valid_filename

from .models import (
    INTERVAL_MAX_MINUTES,
    INTERVAL_MIN_MINUTES,
    format_interval,
    Account,
    AutoProvisionSettings,
    CronJobAccount,
    NotificationSettings,
    ProvisionJob,
    Segment,
    Track,
    Video,
    Worker,
)

log = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"
TELEGRAM_MAX_FILE_SIZE = 20 * 1024 * 1024


class TelegramBotError(Exception):
    pass


def bot_token():
    return settings.TELEGRAM_BOT_TOKEN


def _api_request(method, payload, files=None):
    url = f"{TELEGRAM_API}/bot{bot_token()}/{method}"
    try:
        if files:
            data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in payload.items()}
            response = requests.post(url, data=data, files=files, timeout=60)
        else:
            response = requests.post(url, json=payload, timeout=30)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError):
        raise TelegramBotError(f"Telegram {method} so'rovi muvaffaqiyatsiz.") from None
    if not data.get("ok"):
        raise TelegramBotError(f"Telegram {method} so'rovini rad etdi: {data.get('description', '')}")
    return data["result"]


def send_message(chat_id, text, reply_markup=None, parse_mode=None):
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return _api_request("sendMessage", payload)


def set_webhook(url):
    _api_request(
        "setWebhook",
        {
            "url": url,
            "secret_token": settings.TELEGRAM_WEBHOOK_SECRET,
            "allowed_updates": ["message", "callback_query"],
        },
    )


def _attachment(message):
    video = message.get("video")
    if video:
        return video
    document = message.get("document")
    if document and (document.get("mime_type") or "").startswith("video/"):
        return document
    return None


def save_telegram_video(message):
    attachment = _attachment(message)
    if not attachment:
        raise TelegramBotError("Video fayl topilmadi.")

    size = attachment.get("file_size")
    if size is not None and size > TELEGRAM_MAX_FILE_SIZE:
        raise TelegramBotError("Telegram orqali 20 MB gacha video yuborish mumkin.")

    file_info = _api_request("getFile", {"file_id": attachment["file_id"]})
    file_size = file_info.get("file_size")
    if file_size is not None and file_size > TELEGRAM_MAX_FILE_SIZE:
        raise TelegramBotError("Telegram orqali 20 MB gacha video yuborish mumkin.")
    file_path = file_info.get("file_path")
    if not file_path:
        raise TelegramBotError("Telegram video fayl manzilini qaytarmadi.")

    url = f"{TELEGRAM_API}/file/bot{bot_token()}/{file_path}"
    try:
        response = requests.get(url, stream=True, timeout=(10, 60))
        response.raise_for_status()
    except requests.RequestException:
        raise TelegramBotError("Telegram'dan video faylni yuklab bo'lmadi.") from None

    filename = get_valid_filename(PurePosixPath(file_path).name) or "telegram-video.mp4"
    title = (message.get("caption") or "").strip() or PurePosixPath(filename).stem
    title = title[:200] or "Telegram video"

    with tempfile.TemporaryFile() as temporary_file:
        downloaded = 0
        try:
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                downloaded += len(chunk)
                if downloaded > TELEGRAM_MAX_FILE_SIZE:
                    raise TelegramBotError("Telegram orqali 20 MB gacha video yuborish mumkin.")
                temporary_file.write(chunk)
        finally:
            response.close()

        if not downloaded:
            raise TelegramBotError("Telegram'dan bo'sh video fayl keldi.")
        temporary_file.seek(0)
        video = Video(title=title)
        video.source.save(filename, File(temporary_file, name=filename), save=True)
    return video


# ---------------------------------------------------------------------------
# Umumiy yordamchilar
# ---------------------------------------------------------------------------

BTN_STATUS = "📊 Holat"
BTN_PENDING = "✅ Tasdiqlash"
BTN_VIDEOS = "🎬 Videolar"
BTN_SERVERS = "🖥 Serverlar"
BTN_WORKERS = "⚙️ Workerlar"
BTN_SETTINGS = "🛠 Sozlamalar"
BTN_HELP = "❓ Yordam"

MAIN_KEYBOARD = {
    "keyboard": [
        [{"text": BTN_STATUS}, {"text": BTN_PENDING}],
        [{"text": BTN_VIDEOS}, {"text": BTN_SERVERS}],
        [{"text": BTN_WORKERS}, {"text": BTN_SETTINGS}],
        [{"text": BTN_HELP}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
    "input_field_placeholder": "Bo'limni tanlang yoki video yuboring",
}

# Pastki tugmalar → buyruqlar. Eski tugmalar ham ishlayversin (Telegram ularni eslab qoladi).
BUTTON_COMMANDS = {
    BTN_STATUS: "/status",
    BTN_PENDING: "/pending",
    BTN_VIDEOS: "/videos",
    BTN_SERVERS: "/servers",
    BTN_WORKERS: "/workers",
    BTN_SETTINGS: "/settings",
    BTN_HELP: "/help",
    "🖥 Serverlar": "/servers",
    "⏳ Tasdiq kutayotganlar": "/pending",
    "➕ Yangi server": "/newserver",
    "⏰ Jadval": "/schedule",
    "🔑 Cronjob akkauntlar": "/cron",
}

BOT_COMMANDS = [
    ("menu", "Bosh menyu va yordam"),
    ("status", "Umumiy holat"),
    ("pending", "Tasdiq kutayotgan videolar"),
    ("videos", "Videolar: saralash, qidirish, o'chirish"),
    ("servers", "Serverlar va bo'sh joy"),
    ("workers", "Video ishlovchi workerlar"),
    ("settings", "Jadval va cron-job.org kalitlari"),
    ("cancel", "Joriy amalni bekor qilish"),
    ("id", "Telegram ID'ingiz"),
]

PREVIEW_SALT = "tomosha.video.preview"
PREVIEW_MAX_AGE = 7 * 24 * 3600

# Birinchi so'rovdan olinadigan ochiq manzil (fon oqimlarida havola yasash uchun).
_public_base = None
_webhook_checked = False
_webhook_lock = threading.Lock()


def config():
    return NotificationSettings.load()


def admin_ids():
    return config().admin_id_list()


def is_admin(user_id):
    return bool(user_id) and user_id in admin_ids()


def enabled():
    return bool(bot_token())


def _mb(value_bytes):
    return value_bytes / (1024 * 1024)


def _fmt_size(mb):
    return f"{mb / 1024:.2f} GB" if mb >= 1024 else f"{mb:.0f} MB"


def _fmt_duration(seconds):
    if not seconds:
        return "—"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _short(text, limit):
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _btn(text, data):
    return {"text": text, "callback_data": data}


def _back(target="nav:status", text="⬅️ Orqaga"):
    return [_btn(text, target)]


def public_base():
    if settings.MANAGER_PUBLIC_URL:
        return settings.MANAGER_PUBLIC_URL
    return _public_base


def remember_request(request):
    """Ochiq manzilni eslab qoladi va (kerak bo'lsa) webhook'ni fonda o'rnatadi."""
    global _public_base
    host = request.get_host().split(":")[0]
    if host in {"localhost", "127.0.0.1", "testserver"} or host.endswith(".local"):
        return
    if _public_base is None:
        _public_base = f"https://{request.get_host()}"
    if settings.TELEGRAM_AUTO_WEBHOOK:
        ensure_webhook_async()


def webhook_url():
    if settings.TELEGRAM_WEBHOOK_URL:
        return settings.TELEGRAM_WEBHOOK_URL
    base = public_base()
    return f"{base}{reverse('telegram-webhook')}" if base else None


def setup_webhook():
    """Webhook va buyruqlar menyusini o'rnatadi. O'rnatilgan URL'ni qaytaradi."""
    url = webhook_url()
    if not url or urlparse(url).scheme != "https":
        raise TelegramBotError("Webhook uchun HTTPS manzil aniqlanmadi (MANAGER_PUBLIC_URL ni sozlang).")
    info = _api_request("getWebhookInfo", {})
    if info.get("url") != url:
        set_webhook(url)
    _api_request(
        "setMyCommands",
        {"commands": [{"command": c, "description": d} for c, d in BOT_COMMANDS]},
    )
    return url


def ensure_webhook_async():
    global _webhook_checked
    if _webhook_checked or not enabled():
        return
    with _webhook_lock:
        if _webhook_checked:
            return
        _webhook_checked = True

    def run():
        try:
            setup_webhook()
        except Exception as exc:  # noqa: BLE001 — bot sozlanmasa ham sayt ishlayversin
            log.warning("Telegram webhook o'rnatilmadi: %s", exc)

    threading.Thread(target=run, name="tg-webhook", daemon=True).start()


def preview_url(video):
    base = public_base()
    if not base:
        return None
    token = signing.dumps(video.uid, salt=PREVIEW_SALT)
    return f"{base}{reverse('watch', args=[video.uid])}?preview={token}"


def valid_preview(uid, token):
    try:
        return signing.loads(token, salt=PREVIEW_SALT, max_age=PREVIEW_MAX_AGE) == uid
    except signing.BadSignature:
        return False


def _run_async(fn, *args):
    def run():
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001
            log.warning("Telegram bot vazifasi xato: %s", exc)
        finally:
            close_old_connections()

    threading.Thread(target=run, daemon=True).start()


def _show(chat_id, view, callback=None, prefix=""):
    """Bo'limni ko'rsatadi: tugma bosilgan bo'lsa — o'sha xabarni almashtiradi (chat to'lib ketmaydi)."""
    text, markup = view
    text = prefix + text
    message = (callback or {}).get("message") or {}
    if callback and "text" in message and message.get("message_id"):
        payload = {"chat_id": chat_id, "message_id": message["message_id"], "text": text}
        payload["reply_markup"] = markup or {"inline_keyboard": []}
        try:
            _api_request("editMessageText", payload)
            return
        except TelegramBotError as exc:
            if "not modified" in str(exc):
                return
    send_message(chat_id, text, markup)


# ---------------------------------------------------------------------------
# Bot javob kutayotgan holat (masalan: "API kalitni yuboring")
# ---------------------------------------------------------------------------

AWAIT_TTL = 15 * 60
ASK_TEXT = {
    "interval": (
        "⏰ Qancha vaqtda bir yangi server ochilsin?\n"
        "Daqiqada yuboring (10 dan katta), masalan: 50\n"
        "Soatda ham bo'ladi: 2 soat"
    ),
    "cron": (
        "🔑 cron-job.org API kalitini yuboring.\n\n"
        "Qayerdan olinadi: cron-job.org → Settings → API keys → Create.\n"
        "Kalitdan keyin bo'sh joy qoldirib nom ham yozsangiz bo'ladi.\n"
        "Xavfsizlik uchun xabaringizni darhol o'chirib yuboraman."
    ),
    "worker": (
        "⚙️ Yangi worker nomini yuboring.\n"
        "Masalan: ali-render (lotin harflari, raqam, - yoki _)."
    ),
    "search": "🔎 Video nomidan so'z yoki video ID'sini yuboring.",
}
CANCEL_MARKUP = {"inline_keyboard": [[_btn("✖️ Bekor qilish", "ask:cancel")]]}


def _await_key(chat_id):
    return f"tgbot:await:{chat_id}"


def _ask(chat_id, kind, error=""):
    cache.set(_await_key(chat_id), kind, AWAIT_TTL)
    send_message(chat_id, (f"⚠️ {error}\n\n" if error else "") + ASK_TEXT[kind], CANCEL_MARKUP)


def _awaiting(chat_id):
    return cache.get(_await_key(chat_id))


def _stop_waiting(chat_id):
    cache.delete(_await_key(chat_id))


# ---------------------------------------------------------------------------
# Video tasdiqlash (moderatsiya)
# ---------------------------------------------------------------------------


def _video_state(video):
    state = video.get_status_display()
    if video.status == "ready" and video.moderation != "approved":
        state = video.get_moderation_display()
    elif video.status == "processing":
        state += f" {video.progress()}"
    return state


def _video_caption(video, header):
    owner = str(video.owner) if video.owner_id else "Admin"
    kind = "Shorts" if video.is_short else "Video"
    lines = [
        header,
        "",
        f"🎬 {_short(video.title, 200)}",
        f"👤 {owner}",
        f"⏱ {_fmt_duration(video.duration_seconds)} · {kind}",
    ]
    if video.category:
        lines.append(f"📂 {video.category}")
    if video.description:
        lines.append(f"📝 {_short(video.description, 300)}")
    lines.append(f"📌 Holat: {_video_state(video)}")
    if video.status == "error" and video.log:
        lines.append(f"⚠️ {_short(video.log.strip().splitlines()[-1], 200)}")
    lines.append(f"🆔 {video.uid}")
    return "\n".join(lines)


def _pending_ready():
    return Video.objects.filter(moderation="pending", status="ready")


def _moderation_keyboard(video, decided=False):
    rows = []
    url = preview_url(video)
    if url:
        rows.append([{"text": "▶️ Ko'rish (preview)", "url": url}])
    if not decided:
        rows.append([_btn("✅ Tasdiqlash", f"mod:ok:{video.uid}"), _btn("❌ Rad etish", f"mod:no:{video.uid}")])
    elif video.status == "ready" and video.moderation == "rejected":
        rows.append([_btn("↩️ Baribir tasdiqlash", f"mod:ok:{video.uid}")])
    elif video.status == "ready" and video.moderation == "approved":
        rows.append([_btn("🙈 Lentadan olib tashlash", f"mod:no:{video.uid}")])
    if video.status == "error":
        rows.append([_btn("🔁 Qayta ishlash", f"vid:retry:{video.uid}")])
    rows.append([_btn("🗑 O'chirish", f"vid:ask:{video.uid}")])
    return {"inline_keyboard": rows}


def _thumbnail_bytes(video):
    try:
        if video.thumbnail:
            with video.thumbnail.open("rb") as fh:
                return fh.read()
        if video.thumbnail_key:
            from . import r2

            if r2.enabled():
                resp = requests.get(r2.presign_get(video.thumbnail_key, expires=300), timeout=20)
                if resp.status_code == 200:
                    return resp.content
    except Exception as exc:  # noqa: BLE001 — rasmsiz ham yuboramiz
        log.warning("Thumbnail olinmadi: %s", exc)
    return None


def send_video_card(chat_id, video, header):
    caption = _video_caption(video, header)
    decided = not (video.status == "ready" and video.moderation == "pending")
    markup = _moderation_keyboard(video, decided=decided)
    photo = _thumbnail_bytes(video)
    if photo:
        _api_request(
            "sendPhoto",
            {"chat_id": chat_id, "caption": caption[:1024], "reply_markup": markup},
            files={"photo": ("thumb.jpg", photo, "image/jpeg")},
        )
    else:
        send_message(chat_id, caption, markup)


def send_moderation_request(video):
    """Video tayyor bo'ldi va tasdiq kutyapti: hamma adminlarga preview bilan yuboradi."""
    if not enabled():
        return
    for chat_id in admin_ids():
        try:
            send_video_card(chat_id, video, "🆕 Yangi video yuklandi. Tasdiqlaysizmi?")
        except TelegramBotError as exc:
            log.warning("Tasdiq so'rovi yuborilmadi (%s): %s", chat_id, exc)


def notify_upload_started(video):
    """Ilovadan yuklash boshlandi — adminni oldindan ogohlantiramiz."""
    if not enabled() or video.moderation != "pending":
        return
    owner = str(video.owner) if video.owner_id else "—"
    text = (
        "⏳ Yangi video yuklanmoqda\n"
        f"🎬 {_short(video.title, 200)}\n👤 {owner}\n\n"
        "Testlardan o'tgach preview bilan tasdiqlash uchun yuboraman."
    )
    ids = admin_ids()

    def run():
        for chat_id in ids:
            try:
                send_message(chat_id, text)
            except TelegramBotError as exc:
                log.warning("Xabar yuborilmadi: %s", exc)

    threading.Thread(target=run, daemon=True).start()


def notify_processing_failed(video):
    if not enabled() or not video.owner_id:
        return
    markup = {
        "inline_keyboard": [
            [_btn("🔁 Qayta ishlash", f"vid:retry:{video.uid}"), _btn("🗑 O'chirish", f"vid:ask:{video.uid}")]
        ]
    }
    for chat_id in admin_ids():
        try:
            send_message(
                chat_id,
                f"⚠️ Video ishlanmadi: {_short(video.title, 120)} ({video.uid})\n{_short(video.log, 500)}",
                markup,
            )
        except TelegramBotError:
            pass


def _edit_decision(callback, note, remaining=0, next_data="mod:next"):
    """Tasdiq kartasiga natijani yozadi; navbatda yana video bo'lsa — "Keyingisi" tugmasi."""
    message = callback.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    if not chat_id or not message_id:
        return
    markup = message.get("reply_markup") or {"inline_keyboard": []}
    rows = [
        row
        for row in markup.get("inline_keyboard", [])
        if not any((b.get("callback_data") or "").startswith(("mod:", "trk:ok", "trk:no")) for b in row)
    ]
    if remaining:
        rows.append([_btn(f"➡️ Keyingisi ({remaining} ta qoldi)", next_data)])
    if "photo" in message:
        caption = (message.get("caption") or "") + f"\n\n{note}"
        payload = {"chat_id": chat_id, "message_id": message_id, "caption": caption[:1024]}
        method = "editMessageCaption"
    else:
        payload = {"chat_id": chat_id, "message_id": message_id, "text": (message.get("text") or "") + f"\n\n{note}"}
        method = "editMessageText"
    payload["reply_markup"] = {"inline_keyboard": rows}
    try:
        _api_request(method, payload)
    except TelegramBotError as exc:
        log.warning("Xabar tahrirlanmadi: %s", exc)


def _moderate(callback, uid, approve):
    who = (callback.get("from") or {}).get("first_name") or "admin"
    video = Video.objects.filter(uid=uid).first()
    if not video:
        return "Video topilmadi (o'chirilgan bo'lishi mumkin)."
    if approve and video.status != "ready":
        return "Video hali tayyor emas — testlardan o'tib bo'lgach tasdiqlang."
    video.moderation = "approved" if approve else "rejected"
    video.save(update_fields=["moderation"])
    when = timezone.localtime().strftime("%d.%m %H:%M")
    remaining = _pending_ready().count()
    if approve:
        _edit_decision(callback, f"✅ Tasdiqlandi — {who}, {when}", remaining)
        return "Tasdiqlandi. Video lentada chiqadi."
    _edit_decision(callback, f"❌ Rad etildi — {who}, {when}", remaining)
    return "Rad etildi. Video lentada ko'rinmaydi."


def _send_next_pending(chat_id):
    video = _pending_ready().select_related("owner").order_by("created_at").first()
    if not video:
        return False
    left = _pending_ready().count()
    send_video_card(chat_id, video, f"⏳ Tasdiq kutmoqda ({left} ta)")
    return True


def _send_pending(chat_id):
    """Navbatdagi birinchi video va trekni ko'rsatadi; qolganlari "Keyingisi" tugmasi bilan."""
    waiting = Video.objects.filter(moderation="pending").exclude(status__in=["ready", "error"]).count()
    sent_video = _send_next_pending(chat_id)
    sent_track = _send_next_track(chat_id)
    if not sent_video and not sent_track:
        note = f"\n⚙️ {waiting} ta video hali testlardan o'tmoqda — tayyor bo'lgach o'zim yuboraman." if waiting else ""
        send_message(chat_id, "✅ Tasdiq kutayotgan video yoki musiqa yo'q." + note)
        return
    if waiting:
        send_message(chat_id, f"⚙️ Yana {waiting} ta video testlardan o'tmoqda.")


# ---------------------------------------------------------------------------
# Musiqa (treklar) tasdiqlash
# ---------------------------------------------------------------------------


def _pending_tracks():
    return Track.objects.filter(status="ready", moderation="pending")


def _track_caption(track, header):
    lines = [header, "", f"🎤 {_short(track.artist, 120)} — {_short(track.title, 200)}"]
    extra = " · ".join(
        part
        for part in (
            f"💿 {track.album}" if track.album else "",
            f"🎼 {track.genre}" if track.genre else "",
            f"⏱ {_fmt_duration(track.duration_seconds)}",
        )
        if part
    )
    lines.append(extra)
    lines.append(f"👤 {track.owner}")
    if track.clip_id:
        lines.append(f"🎬 Klip: {_short(track.clip.title, 100)} ({track.clip.get_status_display()})")
    lines.append(f"📌 Holat: {track.get_moderation_display()}")
    lines.append(f"🆔 {track.uid}")
    return "\n".join(lines)


def _track_keyboard(track):
    from . import r2

    rows = []
    if r2.enabled():
        rows.append([{"text": "🎧 Tinglash", "url": r2.presign_get(track.audio_key, expires=24 * 3600)}])
    clip_url = preview_url(track.clip) if track.clip_id and track.clip.status == "ready" else None
    if clip_url:
        rows.append([{"text": "🎬 Klipni ko'rish", "url": clip_url}])
    if track.moderation == "pending":
        rows.append([_btn("✅ Tasdiqlash", f"trk:ok:{track.uid}"), _btn("❌ Rad etish", f"trk:no:{track.uid}")])
    elif track.moderation == "approved":
        rows.append([_btn("🙈 Ro'yxatdan olib tashlash", f"trk:no:{track.uid}")])
    else:
        rows.append([_btn("↩️ Baribir tasdiqlash", f"trk:ok:{track.uid}")])
    rows.append([_btn("🗑 O'chirish", f"trk:ask:{track.uid}")])
    return {"inline_keyboard": rows}


def send_track_card(chat_id, track, header):
    send_message(chat_id, _track_caption(track, header), _track_keyboard(track))


def send_track_moderation_request(track):
    if not enabled():
        return
    for chat_id in admin_ids():
        try:
            send_track_card(chat_id, track, "🆕 Yangi musiqa yuklandi. Tasdiqlaysizmi?")
        except TelegramBotError as exc:
            log.warning("Trek tasdiq so'rovi yuborilmadi (%s): %s", chat_id, exc)


def _send_next_track(chat_id):
    track = _pending_tracks().select_related("owner", "clip").order_by("created_at").first()
    if not track:
        return False
    send_track_card(chat_id, track, f"🎵 Tasdiq kutmoqda ({_pending_tracks().count()} ta)")
    return True


def _moderate_track(callback, uid, approve):
    who = (callback.get("from") or {}).get("first_name") or "admin"
    track = Track.objects.filter(uid=uid).first()
    if not track:
        return "Trek topilmadi (o'chirilgan bo'lishi mumkin)."
    if track.status != "ready":
        return "Trek hali yuklanib bo'lmagan."
    track.moderation = "approved" if approve else "rejected"
    track.save(update_fields=["moderation"])
    when = timezone.localtime().strftime("%d.%m %H:%M")
    note = f"✅ Tasdiqlandi — {who}, {when}" if approve else f"❌ Rad etildi — {who}, {when}"
    _edit_decision(callback, note, _pending_tracks().count(), next_data="trk:next")
    return "Tasdiqlandi. Musiqa bo'limida chiqadi." if approve else "Rad etildi."


def _delete_track_and_report(chat_id, uid):
    from .music_api import _delete_objects

    track = Track.objects.filter(uid=uid).first()
    if not track:
        send_message(chat_id, "Trek allaqachon o'chirilgan.")
        return
    name = f"{track.artist} — {track.title}"
    _delete_objects(track)
    track.delete()
    send_message(chat_id, f"🗑 O'chirildi: {name}")


# ---------------------------------------------------------------------------
# Videolar: ro'yxat, qidiruv, o'chirish
# ---------------------------------------------------------------------------

PAGE_SIZE = 8
VIDEO_FILTERS = {
    "all": ("Hammasi", Q()),
    "wait": ("Tasdiq kutmoqda", Q(status="ready", moderation="pending")),
    "work": ("Ishlanmoqda", Q(status__in=["new", "processing"])),
    "err": ("Xato", Q(status="error")),
    "live": ("E'londa", Q(status="ready", moderation="approved")),
}


def delete_video(video):
    from . import services

    services.remove_from_nodes(video)
    video.delete()


def _delete_and_report(chat_id, uid):
    video = Video.objects.filter(uid=uid).first()
    if not video:
        send_message(chat_id, "Video allaqachon o'chirilgan.")
        return
    title = video.title
    try:
        delete_video(video)
    except Exception as exc:  # noqa: BLE001
        send_message(chat_id, f"⚠️ O'chirib bo'lmadi: {title}\n{exc}")
        return
    send_message(chat_id, f"🗑 O'chirildi: {title}")


def _video_rows(videos, start=1):
    lines, rows = [], []
    for i, video in enumerate(videos, start):
        lines.append(f"{i}. {_short(video.title, 50)} — {_video_state(video)}")
        rows.append([
            _btn(f"{i}. {_short(video.title, 26)}", f"vid:card:{video.uid}"),
            _btn("🗑", f"vid:ask:{video.uid}"),
        ])
    return lines, rows


def videos_view(flt="all", page=0):
    if flt not in VIDEO_FILTERS:
        flt = "all"
    label, query = VIDEO_FILTERS[flt]
    qs = Video.objects.select_related("owner").filter(query).order_by("-created_at")
    total = qs.count()
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    videos = list(qs[page * PAGE_SIZE : (page + 1) * PAGE_SIZE])

    chips = [
        _btn(("• " if key == flt else "") + name, f"nav:videos:{key}:0")
        for key, (name, _) in VIDEO_FILTERS.items()
    ]
    rows = [chips[:3], chips[3:]]
    lines = [f"🎬 Videolar — {label} ({total} ta)", ""]
    if videos:
        video_lines, video_rows = _video_rows(videos, page * PAGE_SIZE + 1)
        lines += video_lines
        rows += video_rows
        lines.append("\nVideoni bosing — karta ochiladi (tasdiqlash, preview, o'chirish).")
    else:
        lines.append("Bu bo'limda video yo'q.")
    if pages > 1:
        rows.append([
            _btn("◀️", f"nav:videos:{flt}:{page - 1}" if page else "nav:noop"),
            _btn(f"{page + 1}/{pages}", "nav:noop"),
            _btn("▶️", f"nav:videos:{flt}:{page + 1}" if page + 1 < pages else "nav:noop"),
        ])
    rows.append([_btn("🔎 Qidirish", "ask:search"), _btn("🔄 Yangilash", f"nav:videos:{flt}:{page}")])
    return "\n".join(lines), {"inline_keyboard": rows}


def videos_text(request=None):
    """Eski nom: so'nggi videolar (birinchi sahifa)."""
    return videos_view("all", 0)


def search_view(query):
    query = query.strip()[:100]
    videos = list(
        Video.objects.select_related("owner")
        .filter(Q(title__icontains=query) | Q(uid=query))
        .order_by("-created_at")[:10]
    )
    if not videos:
        return f"🔎 «{query}» bo'yicha hech narsa topilmadi.", {
            "inline_keyboard": [[_btn("🔎 Qayta qidirish", "ask:search")], _back("nav:videos:all:0")]
        }
    lines, rows = _video_rows(videos)
    rows.append([_btn("🔎 Qayta qidirish", "ask:search")])
    rows.append(_back("nav:videos:all:0", "⬅️ Videolar"))
    return "\n".join([f"🔎 «{query}» — {len(videos)} ta", ""] + lines), {"inline_keyboard": rows}


def _ask_delete(chat_id, video):
    send_message(
        chat_id,
        f"🗑 «{_short(video.title, 100)}» videosini butunlay o'chiraymi?\n"
        "Serverlardagi fayllar ham o'chadi, qaytarib bo'lmaydi.",
        {"inline_keyboard": [[_btn("Ha, o'chirish", f"vid:del:{video.uid}"), _btn("Bekor qilish", "vid:keep")]]},
    )


# ---------------------------------------------------------------------------
# Holat, serverlar, workerlar, sozlamalar
# ---------------------------------------------------------------------------


def _space():
    accounts = Account.objects.filter(enabled=True)
    quota_mb = accounts.aggregate(s=Sum("quota_mb"))["s"] or 0
    used_mb = _mb(Segment.objects.filter(account__enabled=True).aggregate(s=Sum("size"))["s"] or 0)
    return accounts.count(), quota_mb, used_mb


def _processing_line():
    from . import services

    if not services.workers_mode():
        return "bosh serverda"
    workers = list(Worker.objects.filter(enabled=True))
    online = sum(w.is_online() for w in workers)
    queued = Video.objects.filter(worker_stage="queued").count()
    line = f"workerlarda ({online}/{len(workers)} onlayn)"
    if queued:
        line += f", navbatda {queued}"
    if workers and not online:
        line += " ⚠️"
    return line


def status_text():
    total = Account.objects.count()
    active, quota_mb, used_mb = _space()
    free_mb = max(quota_mb - used_mb, 0)
    pct = (used_mb / quota_mb * 100) if quota_mb else 0
    counts = Video.objects.aggregate(
        ready=Count("pk", filter=Q(status="ready", moderation="approved")),
        processing=Count("pk", filter=Q(status__in=["new", "processing"], owner__isnull=False)),
        pending=Count("pk", filter=Q(status="ready", moderation="pending")),
        errors=Count("pk", filter=Q(status="error")),
    )
    sched = AutoProvisionSettings.load()
    cron_accounts = CronJobAccount.objects.filter(is_active=True)
    cron_cap = sum(a.max_jobs for a in cron_accounts)
    cron_used = sum(a.active_jobs_count() for a in cron_accounts)
    running = ProvisionJob.objects.filter(status="running").count()
    lines = [
        "📊 Holat",
        "",
        f"🖥 Serverlar: {active} faol / {total} jami",
        f"💾 Joy: {_fmt_size(used_mb)} band / {_fmt_size(quota_mb)} ({pct:.0f}%)",
        f"🟢 Bo'sh joy: {_fmt_size(free_mb)}",
        "",
        f"🎬 E'lon qilingan: {counts['ready']}",
        f"⏳ Tasdiq kutmoqda: {counts['pending']}",
        f"⚙️ Testlardan o'tmoqda: {counts['processing']}",
        f"⚠️ Xato: {counts['errors']}",
        f"🎵 Musiqa: {Track.objects.filter(status='ready', moderation='approved').count()} ta e'londa"
        + (f", {_pending_tracks().count()} ta tasdiq kutmoqda" if _pending_tracks().exists() else ""),
        "",
        f"🎞 Video ishlov: {_processing_line()}",
        f"⏰ Avto server: {_schedule_line(sched)}",
        f"🔑 Cronjob: {cron_accounts.count()} akkaunt, {cron_used}/{cron_cap} job band",
    ]
    if running:
        lines.append(f"🔄 Hozir {running} ta server yaratilmoqda")
    lines.append(f"\n🕒 {timezone.localtime():%d.%m %H:%M} holatiga")
    return "\n".join(lines)


def status_view():
    pending = _pending_ready().count() + _pending_tracks().count()
    errors = Video.objects.filter(status="error").count()
    rows = []
    if pending:
        rows.append([_btn(f"✅ Tasdiqlash ({pending})", "nav:pending")])
    if errors:
        rows.append([_btn(f"⚠️ Xatoli videolar ({errors})", "nav:videos:err:0")])
    rows.append([_btn("🖥 Serverlar", "nav:servers"), _btn("⚙️ Workerlar", "nav:workers")])
    rows.append([_btn("🔄 Yangilash", "nav:status")])
    return status_text(), {"inline_keyboard": rows}


def servers_text():
    accounts = list(Account.objects.order_by("id"))
    if not accounts:
        return "Hali server yo'q. ➕ Yangi server tugmasini bosing."
    used = dict(
        Segment.objects.filter(account__isnull=False)
        .values_list("account_id")
        .annotate(s=Sum("size"))
        .values_list("account_id", "s")
    )
    lines = [f"🖥 Serverlar ({len(accounts)} ta):", ""]
    for acc in accounts[-40:]:
        used_mb = _mb(used.get(acc.pk) or 0)
        pct = used_mb / acc.quota_mb * 100 if acc.quota_mb else 0
        mark = "✅" if acc.enabled else "⛔"
        lines.append(f"{mark} {acc.username} — {used_mb:.0f}/{acc.quota_mb} MB ({pct:.0f}%)")
    if len(accounts) > 40:
        lines.insert(2, "(oxirgi 40 tasi ko'rsatildi)")
    _, quota_mb, used_mb = _space()
    lines += ["", f"Jami bo'sh joy: {_fmt_size(max(quota_mb - used_mb, 0))}"]
    return "\n".join(lines)


def servers_view():
    rows = [
        [_btn("➕ Yangi server", "nav:newserver"), _btn("⏰ Avto jadval", "nav:schedule")],
        [_btn("🔄 Yangilash", "nav:servers")],
    ]
    return servers_text(), {"inline_keyboard": rows}


def _schedule_line(sched):
    if not sched.enabled:
        return "o'chirilgan"
    if sched.last_run_at:
        nxt = timezone.localtime(sched.last_run_at + timedelta(minutes=sched.interval_minutes))
        return f"har {format_interval(sched.interval_minutes)}da (keyingisi {nxt:%d.%m %H:%M})"
    return f"har {format_interval(sched.interval_minutes)}da (1 daqiqa ichida boshlanadi)"


def schedule_message():
    sched = AutoProvisionSettings.load()
    limit = sched.max_accounts or "cheklanmagan"
    text = (
        "⏰ Avto server yaratish jadvali\n\n"
        "Joy tugab qolmasligi uchun bot muntazam ravishda yangi PythonAnywhere server ochadi.\n\n"
        f"Holat: {_schedule_line(sched)}\n"
        f"Yangi server hajmi: {sched.quota_mb} MB\n"
        f"Limit: {limit}\n"
        f"Oxirgi natija: {sched.last_result or '—'}"
    )
    toggle = _btn("⏸ O'chirish", "sch:off") if sched.enabled else _btn("▶️ Yoqish", "sch:on")
    choices = [30, 50, 60, 120, 180, 360, 720, 1440]

    def chip(m):
        return _btn(f"{'• ' if sched.interval_minutes == m else ''}{format_interval(m)}", f"sch:int:{m}")

    rows = [
        [toggle],
        [chip(m) for m in choices[:4]],
        [chip(m) for m in choices[4:]],
        [_btn("✏️ Boshqa oraliq", "ask:interval")],
        _back("nav:settings"),
    ]
    return text, {"inline_keyboard": rows}


def parse_interval(text):
    """ "50" / "50 daqiqa" / "50m" → 50; "2 soat" / "2s" / "1.5h" → daqiqalar. Noto'g'ri bo'lsa None."""
    m = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*([a-z'‘’ʻ]*)\s*", (text or "").lower())
    if not m:
        return None
    value = float(m.group(1).replace(",", "."))
    unit = m.group(2)
    if unit in ("", "m", "min", "daq", "daqiqa"):
        minutes = value
    elif unit in ("s", "h", "soat", "hour", "hours"):
        minutes = value * 60
    else:
        return None
    minutes = round(minutes)
    return minutes if INTERVAL_MIN_MINUTES <= minutes <= INTERVAL_MAX_MINUTES else None


def _set_schedule(enabled=None, minutes=None):
    sched = AutoProvisionSettings.load()
    fields = []
    if enabled is not None:
        sched.enabled = enabled
        fields.append("enabled")
    if minutes is not None:
        sched.interval_minutes = minutes
        fields.append("interval_minutes")
    sched.save(update_fields=fields)


def new_server_message():
    _, quota_mb, used_mb = _space()
    text = (
        "➕ Yangi server (PythonAnywhere akkaunt) ochish\n\n"
        f"Hozirgi bo'sh joy: {_fmt_size(max(quota_mb - used_mb, 0))}\n"
        f"Har bir yangi server: {settings.PA_AUTO_QUOTA_MB} MB\n\n"
        "Nechta ochilsin?"
    )
    rows = [[_btn(f"{n} ta", f"srv:new:{n}") for n in (1, 2, 3, 5)], _back("nav:servers")]
    return text, {"inline_keyboard": rows}


def start_new_servers(count, who):
    from . import pa_provisioner

    job = pa_provisioner.provision_accounts_in_background(
        title="Telegram bot",
        count=count,
        reason=f"Telegram bot: {who}",
    )
    return job


def _seen(worker):
    if worker.is_online():
        return "hozir onlayn"
    if worker.last_seen_at:
        return f"oxirgi aloqa {timezone.localtime(worker.last_seen_at):%d.%m %H:%M}"
    return "hali ulanmagan"


def workers_view():
    from . import services

    workers = list(Worker.objects.all())
    stages = dict(
        Video.objects.exclude(worker_stage="").values_list("worker_stage").annotate(n=Count("pk")).values_list(
            "worker_stage", "n"
        )
    )
    mode_on = services.workers_mode()
    lines = [
        "⚙️ Workerlar — videoni bo'lib beruvchi tashqi serverlar",
        "",
        f"Rejim: {'workerlar ishlaydi' if mode_on else 'video bosh serverda ishlanadi'}",
        f"Navbatda: {stages.get('queued', 0)} · ishlanmoqda: {stages.get('claimed', 0)}"
        f" · tarqatilmoqda: {stages.get('distributing', 0)}",
        "",
    ]
    if not mode_on:
        lines += [
            "ℹ️ Workerlar ish olishi uchun bosh serverda PROCESSING_MODE=workers qo'yilishi kerak.",
            "",
        ]
    if not workers:
        lines.append("Hali worker yo'q. ➕ tugmasini bosing — token beraman.")
    for w in workers:
        mark = "⛔" if not w.enabled else ("🟢" if w.is_online() else "⚪️")
        lines.append(f"{mark} {w.name} — ✔️ {w.jobs_done} · ✖️ {w.jobs_failed}")
        detail = _seen(w)
        if w.enabled and w.last_status:
            detail += f" · {_short(w.last_status, 60)}"
        lines.append(f"     {detail}")
    if workers:
        lines += ["", "🟢 onlayn · ⚪️ javob bermayapti · ⛔ o'chirilgan"]

    rows = [
        [
            _btn(f"{'⏸' if w.enabled else '▶️'} {_short(w.name, 20)}", f"wk:tog:{w.pk}"),
            _btn("🔑 Yangi token", f"wk:rot:{w.pk}"),
        ]
        for w in workers[:20]
    ]
    rows.append([_btn("➕ Yangi worker", "ask:worker"), _btn("🔄 Yangilash", "nav:workers")])
    return "\n".join(lines), {"inline_keyboard": rows}


def _send_token(chat_id, worker, token, new=True):
    text = (
        f"{'✅ Worker qo' + chr(39) + 'shildi' if new else '🔑 Yangi token'}: <b>{html.escape(worker.name)}</b>\n\n"
        f"<code>{html.escape(token)}</code>\n\n"
        "Bu token faqat hozir ko'rinadi. Uni Render'dagi worker servisida "
        "<b>WORKER_TOKEN</b> ga qo'ying (Environment → Save), keyin bu xabarni o'chiring.\n"
        "Qo'llanma: worker/README.md"
    )
    send_message(
        chat_id,
        text,
        {"inline_keyboard": [[_btn("🗑 Bu xabarni o'chirish", "msg:del")]]},
        parse_mode="HTML",
    )


def create_worker(name):
    name = name.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{2,40}", name):
        raise TelegramBotError("Nom 2–40 belgi bo'lsin: lotin harflari, raqam, - _ yoki nuqta.")
    if Worker.objects.filter(name__iexact=name).exists():
        raise TelegramBotError("Bu nomli worker allaqachon bor — boshqa nom tanlang.")
    return Worker.create_with_token(name)


def rotate_worker_token(worker):
    token = "wk_" + secrets.token_urlsafe(32)
    Worker.objects.filter(pk=worker.pk).update(token_hash=Worker.hash_token(token))
    return token


def settings_view():
    sched = AutoProvisionSettings.load()
    cron_count = CronJobAccount.objects.filter(is_active=True).count()
    text = (
        "🛠 Sozlamalar\n\n"
        f"⏰ Avto server: {_schedule_line(sched)}\n"
        f"🔑 cron-job.org: {cron_count} ta faol akkaunt\n"
        f"👮 Bot adminlari: {len(admin_ids())} ta (admin panel → Telegram sozlamalari)"
    )
    rows = [
        [_btn("⏰ Avto server jadvali", "nav:schedule")],
        [_btn("🔑 cron-job.org kalitlari", "nav:cron")],
    ]
    return text, {"inline_keyboard": rows}


def cron_text():
    accounts = list(CronJobAccount.objects.order_by("id"))
    lines = [
        "🔑 cron-job.org akkauntlar",
        "Serverlarni uyg'oq tutish uchun ishlatiladi.",
        "",
    ]
    if not accounts:
        lines.append("Hali qo'shilmagan.")
    for acc in accounts:
        mark = "✅" if acc.is_active else "⛔"
        lines.append(f"{mark} {acc.name} — {acc.active_jobs_count()}/{acc.max_jobs} job")
    lines += ["", "Yangi kalit qo'shish uchun pastdagi tugmani bosing."]
    return "\n".join(lines)


def cron_view():
    rows = [[_btn("➕ API kalit qo'shish", "ask:cron")], _back("nav:settings")]
    return cron_text(), {"inline_keyboard": rows}


def add_cron_account(api_key, name=""):
    from . import cronjob_service

    api_key = "".join(ch for ch in api_key.strip() if ch.isascii() and not ch.isspace())
    if len(api_key) < 10:
        raise TelegramBotError("API key juda qisqa.")
    if CronJobAccount.objects.filter(api_key=api_key).exists():
        raise TelegramBotError("Bu API key allaqachon qo'shilgan.")
    probe = CronJobAccount(name=name or "Telegram", api_key=api_key)
    try:
        jobs = cronjob_service.list_remote_jobs(probe)
    except Exception as exc:  # noqa: BLE001
        raise TelegramBotError(f"cron-job.org kalitni qabul qilmadi: {exc}") from None
    probe.name = name or f"CronJob Key #{CronJobAccount.objects.count() + 1}"
    probe.save()
    return probe, len(jobs)


# ---------------------------------------------------------------------------
# Kiruvchi xabarlar
# ---------------------------------------------------------------------------

HELP_TEXT = (
    "👋 Tomosha admin boti\n\n"
    "Pastdagi tugmalar bilan boshqaring:\n\n"
    f"{BTN_STATUS} — umumiy ko'rinish: joy, videolar, workerlar\n"
    f"{BTN_PENDING} — yangi video va musiqalarni ko'rib, tasdiqlash yoki rad etish\n"
    f"{BTN_VIDEOS} — saralash, qidirish, qayta ishlash, o'chirish\n"
    f"{BTN_SERVERS} — PythonAnywhere joyi, yangi server ochish\n"
    f"{BTN_WORKERS} — video ishlovchi serverlar, token berish\n"
    f"{BTN_SETTINGS} — avto server jadvali, cron-job.org kalitlari\n\n"
    "📤 Menga video yuborsangiz (20 MB gacha) — saytga yuklayman.\n"
    "✖️ Biror amalni bekor qilish: /cancel"
)


def handle_update(request, update):
    message = update.get("message")
    if isinstance(message, dict):
        handle_message(request, message)
        return
    callback = update.get("callback_query")
    if isinstance(callback, dict):
        handle_callback(callback)


def _delete_message(chat_id, message_id):
    try:
        _api_request("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
    except TelegramBotError:
        pass


def _handle_input(chat_id, kind, text, message):
    """Bot so'ragan qiymat keldi: to'g'ri bo'lsa saqlaydi, bo'lmasa qayta so'raydi."""
    if kind == "interval":
        minutes = parse_interval(text)
        if minutes is None:
            _ask(chat_id, kind, "10 daqiqadan 30 kungacha bo'lsin, masalan: 50 yoki 2 soat.")
            return
        _stop_waiting(chat_id)
        _set_schedule(minutes=minutes)
        _show(chat_id, schedule_message(), prefix="✅ Saqlandi.\n\n")
        return
    if kind == "cron":
        _delete_message(chat_id, message.get("message_id"))
        key, _, name = text.partition(" ")
        try:
            acc, jobs = add_cron_account(key, name.strip()[:100])
        except TelegramBotError as exc:
            _ask(chat_id, kind, str(exc))
            return
        _stop_waiting(chat_id)
        _show(chat_id, cron_view(), prefix=f"✅ Qo'shildi: {acc.name} (hozir {jobs} ta job bor).\n\n")
        return
    if kind == "worker":
        try:
            worker, token = create_worker(text)
        except TelegramBotError as exc:
            _ask(chat_id, kind, str(exc))
            return
        _stop_waiting(chat_id)
        _send_token(chat_id, worker, token)
        _show(chat_id, workers_view())
        return
    if kind == "search":
        _stop_waiting(chat_id)
        _show(chat_id, search_view(text))
        return
    _stop_waiting(chat_id)


def _upload_from_telegram(chat_id, message):
    from . import kino_import, r2

    if r2.enabled():
        # Kino oqimi: caption tahlili + katalog + 2 GB gacha (R2'ga oqim bilan).
        try:
            imp, created = kino_import.create_import(message)
        except kino_import.ImportError_ as exc:
            send_message(chat_id, f"⚠️ Video qabul qilinmadi: {exc}")
            return
        if not created:
            return  # Telegram webhook'ni qayta yubordi
        kino_import.show_status(imp)
        if imp.status == "queued":
            kino_import.ensure_worker()
        return
    if not settings.PROCESSING_ENABLED:
        send_message(chat_id, "Bu serverda video qayta ishlash o'chirilgan.")
        return
    try:
        video = save_telegram_video(message)
    except TelegramBotError as exc:
        send_message(chat_id, f"⚠️ Video qabul qilinmadi: {exc}")
        return
    from .services import process_in_background

    process_in_background(video.pk)
    send_message(
        chat_id,
        f"📥 Qabul qilindi: {video.title}\n🆔 {video.uid}\n\n"
        "Qayta ishlash fonda boshlandi. Holatini 🎬 Videolar → Ishlanmoqda bo'limida ko'rasiz.",
        {"inline_keyboard": [[_btn("👁 Holatini ko'rish", f"vid:card:{video.uid}")]]},
    )


def handle_message(request, message):
    sender = message.get("from") or {}
    chat = message.get("chat") or {}
    if chat.get("type") != "private":
        return
    raw = (message.get("text") or "").strip()
    text = BUTTON_COMMANDS.get(raw, raw)
    command, args = "", []
    if text.startswith("/"):
        parts = text.split()
        command = parts[0].split("@", maxsplit=1)[0].lower()
        args = parts[1:]

    # /id hammaga javob beradi: admin o'z ID'sini bilib admin panelga yozishi uchun.
    if command == "/id":
        send_message(chat["id"], f"Sizning Telegram ID: {sender.get('id')}")
        return
    if not is_admin(sender.get("id")):
        if command == "/start":
            send_message(
                chat["id"],
                f"Bu bot faqat admin uchun.\nSizning ID: {sender.get('id')} — "
                "uni admin paneldagi Telegram sozlamalariga yozing.",
            )
        return

    chat_id = chat["id"]
    if command:
        _stop_waiting(chat_id)  # yangi buyruq — oldingi so'rov bekor
    elif raw and (kind := _awaiting(chat_id)):
        _handle_input(chat_id, kind, raw, message)
        return

    if command in {"/start", "/help", "/menu"}:
        send_message(chat_id, HELP_TEXT, MAIN_KEYBOARD)
        return
    if command == "/cancel":
        send_message(chat_id, "✖️ Bekor qilindi.", MAIN_KEYBOARD)
        return
    if command == "/status":
        _show(chat_id, status_view())
        return
    if command == "/pending":
        _send_pending(chat_id)
        return
    if command in {"/videos", "/list"}:
        _show(chat_id, videos_view())
        return
    if command == "/search":
        if args:
            _show(chat_id, search_view(" ".join(args)))
        else:
            _ask(chat_id, "search")
        return
    if command == "/delete":
        if not args:
            send_message(chat_id, "Foydalanish: /delete VIDEO_ID")
            return
        video = Video.objects.filter(uid=args[0]).first()
        if not video:
            send_message(chat_id, "Bunday video topilmadi.")
            return
        _ask_delete(chat_id, video)
        return
    if command == "/servers":
        _show(chat_id, servers_view())
        return
    if command == "/newserver":
        if args and args[0].isdigit() and 1 <= int(args[0]) <= 10:
            job = start_new_servers(int(args[0]), sender.get("first_name") or "admin")
            send_message(chat_id, f"🔄 {args[0]} ta server ochilmoqda (job #{job.pk}). Tayyor bo'lganda xabar beraman.")
            return
        _show(chat_id, new_server_message())
        return
    if command == "/workers":
        _show(chat_id, workers_view())
        return
    if command == "/settings":
        _show(chat_id, settings_view())
        return
    if command == "/schedule":
        _show(chat_id, schedule_message())
        return
    if command == "/interval":
        if args:
            _handle_input(chat_id, "interval", " ".join(args), message)
        else:
            _ask(chat_id, "interval")
        return
    if command == "/cron":
        _show(chat_id, cron_view())
        return
    if command == "/addcron":
        # Kalit chatda qolmasin.
        _delete_message(chat_id, message.get("message_id"))
        if not args:
            _ask(chat_id, "cron")
            return
        try:
            acc, jobs = add_cron_account(args[0], " ".join(args[1:])[:100])
        except TelegramBotError as exc:
            send_message(chat_id, f"⚠️ {exc}")
            return
        _show(chat_id, cron_view(), prefix=f"✅ Qo'shildi: {acc.name} (hozir {jobs} ta job bor).\n\n")
        return

    if _attachment(message):
        _stop_waiting(chat_id)
        _upload_from_telegram(chat_id, message)
        return

    send_message(chat_id, "Pastdagi tugmalardan birini tanlang 👇", MAIN_KEYBOARD)


def _answer(callback, text="", alert=False):
    try:
        _api_request(
            "answerCallbackQuery",
            {"callback_query_id": callback.get("id"), "text": text[:200], "show_alert": alert},
        )
    except TelegramBotError:
        pass


def _close_prompt(callback, note):
    message = callback.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    if chat_id and message.get("message_id") and "text" in message:
        try:
            _api_request(
                "editMessageText",
                {"chat_id": chat_id, "message_id": message["message_id"], "text": note},
            )
        except TelegramBotError:
            pass


NAV_VIEWS = {
    "status": status_view,
    "servers": servers_view,
    "newserver": new_server_message,
    "workers": workers_view,
    "settings": settings_view,
    "schedule": schedule_message,
    "cron": cron_view,
}


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def handle_callback(callback):
    sender = callback.get("from") or {}
    if not is_admin(sender.get("id")):
        _answer(callback, "Faqat admin uchun.", alert=True)
        return
    data = callback.get("data") or ""
    message = callback.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id") or sender.get("id")
    parts = data.split(":")
    kind, action = (parts + ["", ""])[:2]
    arg = parts[2] if len(parts) > 2 else ""
    extra = parts[3] if len(parts) > 3 else ""

    if kind == "nav":
        if action == "noop":
            _answer(callback)
            return
        _answer(callback)
        if action == "pending":
            _send_pending(chat_id)
        elif action == "videos":
            _show(chat_id, videos_view(arg or "all", _int(extra)), callback)
        elif action in NAV_VIEWS:
            _show(chat_id, NAV_VIEWS[action](), callback)
        return
    if kind == "ask":
        if action == "cancel":
            _stop_waiting(chat_id)
            _answer(callback, "Bekor qilindi")
            _close_prompt(callback, "✖️ Bekor qilindi.")
            return
        if action in ASK_TEXT:
            _answer(callback)
            _ask(chat_id, action)
            return
    if kind == "kino":
        from . import kino_import

        _answer(callback, kino_import.handle_callback(action, arg))
        return
    if kind == "msg" and action == "del":
        _answer(callback, "O'chirildi")
        _delete_message(chat_id, message.get("message_id"))
        return
    if kind == "mod":
        if action == "next":
            _answer(callback)
            if not _send_next_pending(chat_id):
                send_message(chat_id, "🎉 Hammasi ko'rib chiqildi — tasdiq kutayotgan video qolmadi.")
            return
        if action in {"ok", "no"}:
            _answer(callback, _moderate(callback, arg, approve=action == "ok"))
            return
    if kind == "trk":
        if action == "next":
            _answer(callback)
            if not _send_next_track(chat_id):
                send_message(chat_id, "🎉 Hammasi ko'rib chiqildi — tasdiq kutayotgan musiqa qolmadi.")
            return
        if action in {"ok", "no"}:
            _answer(callback, _moderate_track(callback, arg, approve=action == "ok"))
            return
        track = Track.objects.filter(uid=arg).first()
        if not track:
            _answer(callback, "Trek topilmadi.", alert=True)
            return
        if action == "ask":
            _answer(callback)
            send_message(
                chat_id,
                f"🗑 «{_short(track.artist, 60)} — {_short(track.title, 80)}» butunlay o'chirilsinmi?\n"
                "Audio fayl ham o'chadi, qaytarib bo'lmaydi.",
                {"inline_keyboard": [[_btn("Ha, o'chirish", f"trk:del:{track.uid}"), _btn("Bekor qilish", "vid:keep")]]},
            )
            return
        if action == "del":
            _answer(callback, "O'chirilmoqda…")
            _close_prompt(callback, "🗑 O'chirilmoqda…")
            _run_async(_delete_track_and_report, chat_id, track.uid)
            return
    if kind == "vid":
        if action == "keep":
            _answer(callback, "Bekor qilindi")
            _close_prompt(callback, "Bekor qilindi.")
            return
        video = Video.objects.select_related("owner").filter(uid=arg).first()
        if not video:
            _answer(callback, "Video topilmadi (o'chirilgan bo'lishi mumkin).", alert=True)
            return
        if action == "ask":
            _answer(callback)
            _ask_delete(chat_id, video)
            return
        if action == "card":
            _answer(callback)
            send_video_card(chat_id, video, f"🎬 {_video_state(video)}")
            return
        if action == "retry":
            from . import services

            if video.status != "error":
                _answer(callback, f"Video hozir: {_video_state(video)} — qayta ishlash shart emas.", alert=True)
                return
            services.process_in_background(video.pk)
            _answer(callback, "Qayta ishlash boshlandi. Tayyor bo'lgach xabar beraman.", alert=True)
            return
        if action == "del":
            _answer(callback, "O'chirilmoqda…")
            _close_prompt(callback, f"🗑 «{_short(video.title, 100)}» o'chirilmoqda…")
            _run_async(_delete_and_report, chat_id, video.uid)
            return
    if kind == "srv" and action == "new" and arg.isdigit() and 1 <= int(arg) <= 10:
        job = start_new_servers(int(arg), sender.get("first_name") or "admin")
        _answer(callback, "Boshlandi")
        _close_prompt(callback, f"🔄 {arg} ta yangi server ochilmoqda (job #{job.pk}). Tayyor bo'lganda xabar beraman.")
        return
    if kind == "sch":
        if action in {"on", "off"}:
            _set_schedule(enabled=action == "on")
        elif action == "int" and arg.isdigit() and parse_interval(arg):
            _set_schedule(minutes=int(arg))
        _answer(callback, "Saqlandi")
        _show(chat_id, schedule_message(), callback)
        return
    if kind == "wk":
        worker = Worker.objects.filter(pk=_int(arg, -1)).first()
        if not worker:
            _answer(callback, "Worker topilmadi.", alert=True)
            return
        if action == "tog":
            worker.enabled = not worker.enabled
            worker.save(update_fields=["enabled"])
            _answer(callback, "Yoqildi" if worker.enabled else "To'xtatildi — endi ish olmaydi")
            _show(chat_id, workers_view(), callback)
            return
        if action == "rot":
            _answer(callback)
            _show(
                chat_id,
                (
                    f"🔑 «{worker.name}» uchun yangi token berilsinmi?\n\n"
                    "Eski token darhol ishlamay qoladi — Render'dagi WORKER_TOKEN'ni ham "
                    "yangisiga almashtirish kerak bo'ladi.",
                    {"inline_keyboard": [[_btn("Ha, yangi token", f"wk:rotok:{worker.pk}"), _btn("Yo'q", "nav:workers")]]},
                ),
                callback,
            )
            return
        if action == "rotok":
            token = rotate_worker_token(worker)
            _answer(callback, "Yangi token tayyor")
            _send_token(chat_id, worker, token, new=False)
            _show(chat_id, workers_view(), callback)
            return
    _answer(callback, "Bu tugma eskirgan — menyudan qayta oching.")
