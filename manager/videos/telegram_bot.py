"""Telegram webhook bot: admin video yuklashi va videolar ro'yxati."""
import tempfile
from pathlib import PurePosixPath

import requests
from django.conf import settings
from django.core.files import File
from django.utils.text import get_valid_filename

from .models import Video

TELEGRAM_API = "https://api.telegram.org"
TELEGRAM_MAX_FILE_SIZE = 20 * 1024 * 1024


class TelegramBotError(Exception):
    pass


def _api_request(method, payload):
    url = f"{TELEGRAM_API}/bot{settings.TELEGRAM_BOT_TOKEN}/{method}"
    try:
        response = requests.post(url, json=payload, timeout=30)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError):
        raise TelegramBotError(f"Telegram {method} so'rovi muvaffaqiyatsiz.") from None
    if not data.get("ok"):
        raise TelegramBotError(f"Telegram {method} so'rovini rad etdi.")
    return data["result"]


def send_message(chat_id, text):
    _api_request("sendMessage", {"chat_id": chat_id, "text": text})


def set_webhook(url):
    _api_request(
        "setWebhook",
        {"url": url, "secret_token": settings.TELEGRAM_WEBHOOK_SECRET},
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

    url = f"{TELEGRAM_API}/file/bot{settings.TELEGRAM_BOT_TOKEN}/{file_path}"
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


def videos_text(request):
    videos = Video.objects.order_by("-created_at")[:10]
    if not videos:
        return "Hali video yuklanmagan."

    base_url = settings.MANAGER_PUBLIC_URL or request.build_absolute_uri("/").rstrip("/")
    lines = ["So'nggi videolar:"]
    for video in videos:
        line = f"• {video.title} — {video.get_status_display()} ({video.uid})"
        if video.status == "ready":
            line += f"\n  {base_url}/watch/{video.uid}/"
        elif video.status == "processing":
            line += f", segmentlar: {video.progress()}"
        lines.append(line)
    return "\n".join(lines)


def handle_message(request, message):
    sender = message.get("from") or {}
    chat = message.get("chat") or {}
    if sender.get("id") != settings.TELEGRAM_ADMIN_ID or chat.get("type") != "private":
        return

    text = (message.get("text") or "").strip()
    if text:
        command = text.split(maxsplit=1)[0].split("@", maxsplit=1)[0].lower()
        if command == "/start":
            send_message(
                chat["id"],
                "Salom! Menga video yuboring — HLS'ga bo'lib yuklayman.\n"
                "/videos — yuklangan videolar ro'yxati.",
            )
            return
        if command in {"/videos", "/list"}:
            send_message(chat["id"], videos_text(request))
            return

    attachment = _attachment(message)
    if attachment:
        if not settings.PROCESSING_ENABLED:
            send_message(chat["id"], "Bu serverda video qayta ishlash o'chirilgan.")
            return
        try:
            video = save_telegram_video(message)
        except TelegramBotError as exc:
            send_message(chat["id"], f"Video qabul qilinmadi: {exc}")
            return
        from .services import process_in_background

        process_in_background(video.pk)
        send_message(
            chat["id"],
            f"Video qabul qilindi: {video.title} ({video.uid}). "
            "Qayta ishlash fonda boshlandi. Holati uchun /videos yuboring.",
        )
        return

    send_message(chat["id"], "Video yuboring yoki /videos buyrug'idan foydalaning.")
