"""Email yuborish yordamchisi.

Render bepul tarifi tashqi SMTP portlarini (25/465/587) bloklaydi, shuning uchun
Brevo API kaliti berilgan bo'lsa email HTTP API (443-port) orqali yuboriladi.
Aks holda Django'ning standart SMTP backend'iga qaytiladi (lokal/boshqa hosting).
"""
import logging
import re

import requests
from django.conf import settings
from django.core.mail import send_mail

logger = logging.getLogger(__name__)

BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"


def _parse_sender(raw):
    """"Nom <email>" yoki "email" ko'rinishidan (nom, email) ajratadi."""
    raw = (raw or "").strip()
    match = re.match(r"^(.*)<\s*([^>]+)\s*>$", raw)
    if match:
        name = match.group(1).strip().strip('"')
        return name or None, match.group(2).strip()
    return None, raw


def send_email(subject, text_body, to_email):
    """Bitta manzilga oddiy matnli email yuboradi. Muvaffaqiyatda True qaytaradi."""
    api_key = getattr(settings, "BREVO_API_KEY", "").strip()
    from_email = settings.DEFAULT_FROM_EMAIL

    if api_key:
        name, email = _parse_sender(from_email)
        sender = {"email": email}
        if name:
            sender["name"] = name
        payload = {
            "sender": sender,
            "to": [{"email": to_email}],
            "subject": subject,
            "textContent": text_body,
        }
        resp = requests.post(
            BREVO_API_URL,
            json=payload,
            headers={
                "api-key": api_key,
                "accept": "application/json",
                "content-type": "application/json",
            },
            timeout=getattr(settings, "EMAIL_TIMEOUT", 20) or 20,
        )
        if resp.status_code in (200, 201, 202):
            return True
        logger.error(
            "Brevo API email yubormadi (status=%s from=%s to=%s): %s",
            resp.status_code, from_email, to_email, resp.text[:500],
        )
        return False

    # Zaxira: Django SMTP backend (lokal yoki SMTP ruxsat etilgan hosting)
    sent = send_mail(subject, text_body, from_email, [to_email], fail_silently=False)
    return sent == 1
