"""Telegram xabarnomalari (yangi server yaratildi va h.k.).

Sozlamalar admin paneldagi NotificationSettings'da. Xabar yuborish hech qachon asosiy
jarayonni (video ishlash, akkaunt yaratish) to'xtatmaydi: xatolar faqat logga yoziladi.
"""
import logging
import threading

import requests
from django.conf import settings

from .models import NotificationSettings

log = logging.getLogger(__name__)
TELEGRAM_API = "https://api.telegram.org"


class NotifyError(Exception):
    pass


def _target(config):
    token = (config.bot_token or settings.TELEGRAM_BOT_TOKEN or "").strip()
    chat_id = (config.chat_id or "").strip() or (
        str(settings.TELEGRAM_ADMIN_ID) if settings.TELEGRAM_ADMIN_ID else ""
    )
    return token, chat_id


def send_now(text, config=None):
    """Xabarni darhol yuboradi; muvaffaqiyatsiz bo'lsa NotifyError ko'taradi (admin test uchun)."""
    config = config or NotificationSettings.load()
    token, chat_id = _target(config)
    if not token or not chat_id:
        raise NotifyError("Bot token yoki chat ID kiritilmagan.")
    try:
        resp = requests.post(
            f"{TELEGRAM_API}/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=15,
        )
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise NotifyError(f"Telegram'ga ulanib bo'lmadi: {exc.__class__.__name__}") from None
    if not data.get("ok"):
        raise NotifyError(f"Telegram rad etdi: {data.get('description', resp.status_code)}")


def _send_async(text, config):
    """Fonda yuboradi. Sozlama shu yerda o'qilgan — oqim ichida bazaga murojaat yo'q."""
    token, chat_id = _target(config)
    if not token or not chat_id:
        return

    def run():
        try:
            send_now(text, config)
        except Exception as exc:  # noqa: BLE001 — xabarnoma asosiy ishni buzmasin
            log.warning("Telegram xabarnoma yuborilmadi: %s", exc)

    threading.Thread(target=run, daemon=True).start()


def _config():
    try:
        return NotificationSettings.load()
    except Exception as exc:  # noqa: BLE001 — masalan, migratsiya hali qo'llanmagan
        log.warning("Xabarnoma sozlamasini o'qib bo'lmadi: %s", exc)
        return None


def server_created(account, reason=""):
    config = _config()
    if not config or not config.enabled or not config.notify_new_server:
        return
    lines = [
        "🖥 Yangi server yaratildi",
        f"Akkaunt: {account.username}",
        f"Node: {account.base_url}",
        f"Hajm: {account.quota_mb} MB",
    ]
    if reason:
        lines.append(f"Sabab: {reason}")
    lines.append(f"Holat: {account.last_status or '—'}")
    _send_async("\n".join(lines), config)


def server_failed(error, reason=""):
    config = _config()
    if not config or not config.enabled or not config.notify_server_error:
        return
    lines = ["⚠️ Yangi server yaratib bo'lmadi", f"Xato: {str(error)[:500]}"]
    if reason:
        lines.append(f"Sabab: {reason}")
    _send_async("\n".join(lines), config)
