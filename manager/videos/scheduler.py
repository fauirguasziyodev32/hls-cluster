"""Jadval bo'yicha avtomatik server yaratish.

Sozlama admin paneldagi AutoProvisionSettings'da. Har bir veb-jarayonda bitta fon oqimi
har daqiqada tekshiradi; vaqti kelgan bo'lsa bitta yangi PythonAnywhere akkaunt yaratadi.
Bir nechta jarayon bir vaqtda ishga tushirib yubormasligi uchun "navbat" bazada atomik
olinadi (last_run_at shartli yangilanadi).

Eslatma: Render free tarifida xizmat so'rovsiz qolsa uxlaydi va jadval ham to'xtaydi —
cron-job.org /healthz'ni muntazam chaqirib turishi kerak (hozir shunday sozlangan).
"""
import logging
import sys
import threading
import time
import traceback
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from . import pa_provisioner
from .models import Account, AutoProvisionSettings, format_interval

log = logging.getLogger(__name__)
CHECK_EVERY_SECONDS = 60

_started = False
_start_lock = threading.Lock()


def tick(now=None):
    """Vaqti kelgan bo'lsa yangi server yaratishni boshlaydi. ProvisionJob yoki None qaytaradi."""
    now = now or timezone.now()
    config = AutoProvisionSettings.load()
    if not config.enabled:
        return None
    if config.last_run_at and now - config.last_run_at < timedelta(minutes=config.interval_minutes):
        return None

    # Navbatni atomik olamiz: boshqa jarayon allaqachon olgan bo'lsa — hech narsa qilmaymiz.
    claimed = AutoProvisionSettings.objects.filter(
        pk=config.pk, last_run_at=config.last_run_at
    ).update(last_run_at=now)
    if not claimed:
        return None

    if config.max_accounts:
        count = Account.objects.filter(auto_created=True).count()
        if count >= config.max_accounts:
            _result(config, f"Limitga yetildi: {count}/{config.max_accounts} ta avto-server")
            return None

    job = pa_provisioner.provision_accounts_in_background(
        title="Jadval bo'yicha",
        count=1,
        quota_mb=config.quota_mb,
        setup_cron=config.setup_cron,
        reason=f"Jadval: har {format_interval(config.interval_minutes)}da",
    )
    _result(config, f"Boshlandi: Provision job #{job.pk} ({timezone.localtime(now):%d.%m %H:%M})")
    return job


def _result(config, text):
    AutoProvisionSettings.objects.filter(pk=config.pk).update(last_result=text[:255])


def _loop():
    while True:
        time.sleep(CHECK_EVERY_SECONDS)
        try:
            tick()
        except Exception:
            traceback.print_exc()
        finally:
            close_old_connections()


def ensure_started():
    """Fon oqimini (jarayon boshiga bir marta) ishga tushiradi."""
    global _started
    if _started or not settings.AUTO_PROVISION_SCHEDULER:
        return
    with _start_lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, name="auto-provision", daemon=True).start()


class SchedulerMiddleware:
    """Birinchi so'rovda jadval oqimini ishga tushiradi (faqat veb-serverda, migrate'da emas)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        ensure_started()
        if "test" not in sys.argv:
            from . import kino_import, stt_dataset

            stt_dataset.ensure_started()
            kino_import.resume_once()
            from . import services

            services.resume_orphaned_in_background()
        try:
            from . import telegram_bot

            telegram_bot.remember_request(request)
        except Exception:  # noqa: BLE001 — bot sozlamasi saytni to'xtatmasin
            pass
        return self.get_response(request)
