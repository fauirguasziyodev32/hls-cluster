"""Telegram admin bot (webhook).

Imkoniyatlar (faqat admin uchun — ID'lar admin paneldagi Telegram sozlamalarida):
- ilovadan yuklangan videolarni preview bilan tasdiqlash / rad etish / o'chirish;
- serverlar soni va bo'sh joy, yangi server ochish, avto-jadvalni sozlash;
- cron-job.org akkaunt (API key) qo'shish;
- botga video yuborib yuklash.
"""
import json
import logging
import tempfile
import threading
from datetime import timedelta
from pathlib import PurePosixPath
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.core import signing
from django.core.files import File
from django.db import close_old_connections
from django.db.models import Count, Q, Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.text import get_valid_filename

from .models import (
    Account,
    AutoProvisionSettings,
    CronJobAccount,
    NotificationSettings,
    ProvisionJob,
    Segment,
    Video,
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


def send_message(chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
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
BTN_SERVERS = "🖥 Serverlar"
BTN_PENDING = "⏳ Tasdiq kutayotganlar"
BTN_VIDEOS = "🎬 Videolar"
BTN_NEW_SERVER = "➕ Yangi server"
BTN_SCHEDULE = "⏰ Jadval"
BTN_CRON = "🔑 Cronjob akkauntlar"

MAIN_KEYBOARD = {
    "keyboard": [
        [{"text": BTN_STATUS}, {"text": BTN_SERVERS}],
        [{"text": BTN_PENDING}, {"text": BTN_VIDEOS}],
        [{"text": BTN_NEW_SERVER}, {"text": BTN_SCHEDULE}],
        [{"text": BTN_CRON}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

BOT_COMMANDS = [
    ("status", "Serverlar, joy va videolar holati"),
    ("servers", "Serverlar ro'yxati"),
    ("pending", "Tasdiq kutayotgan videolar"),
    ("videos", "So'nggi videolar (o'chirish)"),
    ("newserver", "Yangi server ochish"),
    ("schedule", "Avto server yaratish jadvali"),
    ("cron", "Cronjob akkauntlar"),
    ("addcron", "Cronjob API key qo'shish: /addcron KEY [nom]"),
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


# ---------------------------------------------------------------------------
# Video tasdiqlash (moderatsiya)
# ---------------------------------------------------------------------------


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
    lines.append(f"🆔 {video.uid}")
    return "\n".join(lines)


def _moderation_keyboard(video, decided=False):
    rows = []
    url = preview_url(video)
    if url:
        rows.append([{"text": "▶️ Ko'rish (preview)", "url": url}])
    if not decided:
        rows.append(
            [
                {"text": "✅ Tasdiqlash", "callback_data": f"mod:ok:{video.uid}"},
                {"text": "❌ Rad etish", "callback_data": f"mod:no:{video.uid}"},
            ]
        )
    rows.append([{"text": "🗑 O'chirish", "callback_data": f"vid:ask:{video.uid}"}])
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
    markup = _moderation_keyboard(video, decided=video.moderation != "pending")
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
    for chat_id in admin_ids():
        try:
            send_message(
                chat_id,
                f"⚠️ Video ishlanmadi: {_short(video.title, 120)} ({video.uid})\n{_short(video.log, 500)}",
            )
        except TelegramBotError:
            pass


def _edit_decision(callback, note):
    """Tasdiq kartasiga natijani yozadi va tugmalarni yangilaydi."""
    message = callback.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    if not chat_id or not message_id:
        return
    markup = (message.get("reply_markup") or {"inline_keyboard": []})
    rows = [
        row
        for row in markup.get("inline_keyboard", [])
        if not any((b.get("callback_data") or "").startswith("mod:") for b in row)
    ]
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
    if approve:
        _edit_decision(callback, f"✅ Tasdiqlandi — {who}, {when}")
        return "Tasdiqlandi. Video lentada chiqadi."
    _edit_decision(callback, f"❌ Rad etildi — {who}, {when}")
    return "Rad etildi. Video lentada ko'rinmaydi."


# ---------------------------------------------------------------------------
# Videolarni o'chirish
# ---------------------------------------------------------------------------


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


def videos_text(request=None):
    videos = list(Video.objects.select_related("owner").order_by("-created_at")[:10])
    if not videos:
        return "Hali video yuklanmagan.", None
    lines = ["🎬 So'nggi videolar:"]
    rows = []
    for i, video in enumerate(videos, 1):
        state = video.get_status_display()
        if video.status == "ready" and video.moderation != "approved":
            state = video.get_moderation_display()
        elif video.status == "processing":
            state += f" {video.progress()}"
        lines.append(f"{i}. {_short(video.title, 60)} — {state}")
        rows.append([
            {"text": f"{i}. 👁 Ko'rish", "callback_data": f"vid:card:{video.uid}"},
            {"text": f"{i}. 🗑 O'chirish", "callback_data": f"vid:ask:{video.uid}"},
        ])
    lines.append("\nO'chirish uchun tugmani bosing yoki /delete UID yuboring.")
    return "\n".join(lines), {"inline_keyboard": rows}


# ---------------------------------------------------------------------------
# Serverlar, joy, jadval, cronjob
# ---------------------------------------------------------------------------


def _space():
    accounts = Account.objects.filter(enabled=True)
    quota_mb = accounts.aggregate(s=Sum("quota_mb"))["s"] or 0
    used_mb = _mb(Segment.objects.filter(account__enabled=True).aggregate(s=Sum("size"))["s"] or 0)
    return accounts.count(), quota_mb, used_mb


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
        "",
        f"⏰ Avto server: {_schedule_line(sched)}",
        f"🔑 Cronjob: {cron_accounts.count()} akkaunt, {cron_used}/{cron_cap} job band",
    ]
    if running:
        lines.append(f"🔄 Hozir {running} ta server yaratilmoqda")
    return "\n".join(lines)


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
        lines.insert(2, f"(oxirgi 40 tasi ko'rsatildi)")
    _, quota_mb, used_mb = _space()
    lines += ["", f"Jami bo'sh joy: {_fmt_size(max(quota_mb - used_mb, 0))}"]
    return "\n".join(lines)


def _schedule_line(sched):
    if not sched.enabled:
        return "o'chirilgan"
    if sched.last_run_at:
        nxt = timezone.localtime(sched.last_run_at + timedelta(hours=sched.interval_hours))
        return f"har {sched.interval_hours} soatda (keyingisi {nxt:%d.%m %H:%M})"
    return f"har {sched.interval_hours} soatda (1 daqiqa ichida boshlanadi)"


def schedule_message():
    sched = AutoProvisionSettings.load()
    limit = sched.max_accounts or "cheklanmagan"
    text = (
        "⏰ Avto server yaratish jadvali\n\n"
        f"Holat: {_schedule_line(sched)}\n"
        f"Yangi server hajmi: {sched.quota_mb} MB\n"
        f"Limit: {limit}\n"
        f"Oxirgi natija: {sched.last_result or '—'}\n\n"
        "Oraliqni tanlang yoki /interval SOAT yuboring (masalan /interval 5)."
    )
    toggle = (
        {"text": "⏸ O'chirish", "callback_data": "sch:off"}
        if sched.enabled
        else {"text": "▶️ Yoqish", "callback_data": "sch:on"}
    )
    hours = [1, 2, 3, 6, 12, 24]
    rows = [
        [toggle],
        [
            {"text": f"{'• ' if sched.interval_hours == h else ''}{h} soat", "callback_data": f"sch:int:{h}"}
            for h in hours[:3]
        ],
        [
            {"text": f"{'• ' if sched.interval_hours == h else ''}{h} soat", "callback_data": f"sch:int:{h}"}
            for h in hours[3:]
        ],
    ]
    return text, {"inline_keyboard": rows}


def _set_schedule(enabled=None, hours=None):
    sched = AutoProvisionSettings.load()
    fields = []
    if enabled is not None:
        sched.enabled = enabled
        fields.append("enabled")
    if hours is not None:
        sched.interval_hours = hours
        fields.append("interval_hours")
    sched.save(update_fields=fields)


def new_server_message():
    _, quota_mb, used_mb = _space()
    text = (
        "➕ Yangi server (PythonAnywhere akkaunt) ochish\n\n"
        f"Hozirgi bo'sh joy: {_fmt_size(max(quota_mb - used_mb, 0))}\n"
        f"Har bir yangi server: {settings.PA_AUTO_QUOTA_MB} MB\n\n"
        "Nechta ochilsin?"
    )
    rows = [[{"text": f"{n} ta", "callback_data": f"srv:new:{n}"} for n in (1, 2, 3)]]
    return text, {"inline_keyboard": rows}


def start_new_servers(count, who):
    from . import pa_provisioner

    job = pa_provisioner.provision_accounts_in_background(
        title="Telegram bot",
        count=count,
        reason=f"Telegram bot: {who}",
    )
    return job


def cron_text():
    accounts = list(CronJobAccount.objects.order_by("id"))
    lines = ["🔑 Cronjob (cron-job.org) akkauntlar:", ""]
    if not accounts:
        lines.append("Hali qo'shilmagan.")
    for acc in accounts:
        mark = "✅" if acc.is_active else "⛔"
        lines.append(f"{mark} {acc.name} — {acc.active_jobs_count()}/{acc.max_jobs} job")
    lines += [
        "",
        "Yangi akkaunt qo'shish:",
        "/addcron API_KEY [nom]",
        "API key: cron-job.org → Settings → API keys.",
        "(Xavfsizlik uchun kalitli xabaringiz o'chirib yuboriladi.)",
    ]
    return "\n".join(lines)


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
    f"{BTN_STATUS} — serverlar soni, bo'sh joy, videolar\n"
    f"{BTN_SERVERS} — har bir server bandligi\n"
    f"{BTN_PENDING} — yangi videolarni preview bilan tasdiqlash\n"
    f"{BTN_VIDEOS} — so'nggi videolar, o'chirish\n"
    f"{BTN_NEW_SERVER} — yangi server ochish\n"
    f"{BTN_SCHEDULE} — har N soatda avto server yaratish\n"
    f"{BTN_CRON} — cron-job.org akkauntlar, /addcron\n\n"
    "Menga video yuborsangiz (20 MB gacha) — saytga yuklayman."
)

BUTTON_COMMANDS = {
    BTN_STATUS: "/status",
    BTN_SERVERS: "/servers",
    BTN_PENDING: "/pending",
    BTN_VIDEOS: "/videos",
    BTN_NEW_SERVER: "/newserver",
    BTN_SCHEDULE: "/schedule",
    BTN_CRON: "/cron",
}


def handle_update(request, update):
    message = update.get("message")
    if isinstance(message, dict):
        handle_message(request, message)
        return
    callback = update.get("callback_query")
    if isinstance(callback, dict):
        handle_callback(callback)


def _send_pending(chat_id):
    pending = list(
        Video.objects.select_related("owner")
        .filter(moderation="pending", status="ready")
        .order_by("created_at")[:10]
    )
    waiting = Video.objects.filter(moderation="pending").exclude(status__in=["ready", "error"]).count()
    if not pending:
        note = f"\n⚙️ {waiting} ta video hali testlardan o'tmoqda." if waiting else ""
        send_message(chat_id, "✅ Tasdiq kutayotgan video yo'q." + note)
        return
    for video in pending:
        send_video_card(chat_id, video, "⏳ Tasdiq kutmoqda")
    if waiting:
        send_message(chat_id, f"⚙️ Yana {waiting} ta video testlardan o'tmoqda.")


def handle_message(request, message):
    sender = message.get("from") or {}
    chat = message.get("chat") or {}
    if chat.get("type") != "private":
        return
    text = (message.get("text") or "").strip()
    command = ""
    args = []
    if text:
        text = BUTTON_COMMANDS.get(text, text)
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
    if command in {"/start", "/help", "/menu"}:
        send_message(chat_id, HELP_TEXT, MAIN_KEYBOARD)
        return
    if command == "/status":
        send_message(chat_id, status_text(), MAIN_KEYBOARD)
        return
    if command == "/servers":
        send_message(chat_id, servers_text())
        return
    if command == "/pending":
        _send_pending(chat_id)
        return
    if command in {"/videos", "/list"}:
        text, markup = videos_text(request)
        send_message(chat_id, text, markup)
        return
    if command == "/delete":
        if not args:
            send_message(chat_id, "Foydalanish: /delete VIDEO_UID")
            return
        video = Video.objects.filter(uid=args[0]).first()
        if not video:
            send_message(chat_id, "Bunday video topilmadi.")
            return
        _ask_delete(chat_id, video)
        return
    if command == "/newserver":
        if args and args[0].isdigit() and 1 <= int(args[0]) <= 10:
            job = start_new_servers(int(args[0]), sender.get("first_name") or "admin")
            send_message(chat_id, f"🔄 {args[0]} ta server ochilmoqda (job #{job.pk}). Tayyor bo'lganda xabar beraman.")
            return
        text, markup = new_server_message()
        send_message(chat_id, text, markup)
        return
    if command == "/schedule":
        text, markup = schedule_message()
        send_message(chat_id, text, markup)
        return
    if command == "/interval":
        if not args or not args[0].isdigit() or not 1 <= int(args[0]) <= 720:
            send_message(chat_id, "Foydalanish: /interval SOAT (1..720), masalan /interval 5")
            return
        _set_schedule(hours=int(args[0]))
        text, markup = schedule_message()
        send_message(chat_id, "✅ Saqlandi.\n\n" + text, markup)
        return
    if command == "/cron":
        send_message(chat_id, cron_text())
        return
    if command == "/addcron":
        # Kalit chatda qolmasin.
        try:
            _api_request("deleteMessage", {"chat_id": chat_id, "message_id": message.get("message_id")})
        except TelegramBotError:
            pass
        if not args:
            send_message(chat_id, "Foydalanish: /addcron API_KEY [nom]")
            return
        try:
            acc, jobs = add_cron_account(args[0], " ".join(args[1:])[:100])
        except TelegramBotError as exc:
            send_message(chat_id, f"⚠️ {exc}")
            return
        send_message(chat_id, f"✅ Qo'shildi: {acc.name} (hozir {jobs} ta job bor).\n\n" + cron_text())
        return

    attachment = _attachment(message)
    if attachment:
        if not settings.PROCESSING_ENABLED:
            send_message(chat_id, "Bu serverda video qayta ishlash o'chirilgan.")
            return
        try:
            video = save_telegram_video(message)
        except TelegramBotError as exc:
            send_message(chat_id, f"Video qabul qilinmadi: {exc}")
            return
        from .services import process_in_background

        process_in_background(video.pk)
        send_message(
            chat_id,
            f"Video qabul qilindi: {video.title} ({video.uid}). "
            "Qayta ishlash fonda boshlandi. Holati uchun /videos yuboring.",
        )
        return

    send_message(chat_id, "Buyruqni tanlang 👇", MAIN_KEYBOARD)


def _ask_delete(chat_id, video):
    send_message(
        chat_id,
        f"🗑 «{_short(video.title, 100)}» videosini butunlay o'chiraymi?\n"
        "Serverlardagi fayllar ham o'chadi, qaytarib bo'lmaydi.",
        {
            "inline_keyboard": [
                [
                    {"text": "Ha, o'chirish", "callback_data": f"vid:del:{video.uid}"},
                    {"text": "Bekor qilish", "callback_data": "vid:keep"},
                ]
            ]
        },
    )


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


def handle_callback(callback):
    sender = callback.get("from") or {}
    if not is_admin(sender.get("id")):
        _answer(callback, "Faqat admin uchun.", alert=True)
        return
    data = callback.get("data") or ""
    chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id") or sender.get("id")
    parts = data.split(":")
    kind, action = (parts + ["", ""])[:2]
    arg = parts[2] if len(parts) > 2 else ""

    if kind == "mod" and action in {"ok", "no"}:
        _answer(callback, _moderate(callback, arg, approve=action == "ok"))
        return
    if kind == "vid":
        if action == "keep":
            _answer(callback, "Bekor qilindi")
            _close_prompt(callback, "Bekor qilindi.")
            return
        video = Video.objects.select_related("owner").filter(uid=arg).first()
        if not video:
            _answer(callback, "Video topilmadi.", alert=True)
            return
        if action == "ask":
            _answer(callback)
            _ask_delete(chat_id, video)
            return
        if action == "card":
            _answer(callback)
            send_video_card(chat_id, video, f"🎬 {video.get_status_display()} · {video.get_moderation_display()}")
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
        elif action == "int" and arg.isdigit() and 1 <= int(arg) <= 720:
            _set_schedule(hours=int(arg))
        text, markup = schedule_message()
        _answer(callback, "Saqlandi")
        message = callback.get("message") or {}
        try:
            _api_request(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": message.get("message_id"),
                    "text": text,
                    "reply_markup": markup,
                },
            )
        except TelegramBotError:
            pass
        return
    _answer(callback, "Noma'lum buyruq")
