"""PythonAnywhere'da avtomatik bepul akkaunt ochish, API token olish va node'ni deploy qilish."""
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup
from django.conf import settings
from django.db import IntegrityError, close_old_connections
from django.utils import timezone

from . import cronjob_service, notify, pa
from .models import Account, CronJobAccount, ProvisionJob
from .temp_mail import create_temp_mail


class ProvisionError(Exception):
    pass


class UsernameTakenError(ProvisionError):
    pass


def _extract_api_token(html):
    """PythonAnywhere javobidagi tokenni turli HTML elementlardan ajratadi."""
    soup = BeautifulSoup(html, "html.parser")

    selectors = (
        "div.well code",
        "code",
        "pre",
        'input[name="api_token"]',
        'input[name="token"]',
    )
    for selector in selectors:
        element = soup.select_one(selector)
        if not element:
            continue
        value = element.get("value") if element.name == "input" else element.get_text(strip=True)
        candidate = "".join(
            ch for ch in (value or "").strip()
            if ch.isascii() and not ch.isspace()
        )
        if 20 <= len(candidate) <= 128 and re.fullmatch(r"[A-Za-z0-9_-]+", candidate):
            return candidate

    for match in re.findall(r"[A-Za-z0-9_-]{20,128}", soup.get_text(" ", strip=True)):
        candidate = match
        if re.fullmatch(r"[A-Za-z0-9_-]+", candidate):
            return candidate

    return None


def build_pa_username(prefix=None):
    """UUID asosida takrorlanishi amalda mumkin bo'lmagan username yaratadi."""
    prefix = re.sub(r"[^a-z0-9]", "", (prefix or settings.PA_USERNAME_PREFIX).lower()) or "ziyodev"
    prefix = prefix[:10]
    suffix = uuid.uuid4().hex[: 28 - len(prefix)]
    return f"{prefix}{suffix}"


class PythonAnywhereRegistrar:
    """PythonAnywhere beginner akkauntini ro'yxatdan o'tkazadi va API token oladi."""

    def __init__(self, region="us", password=None, mail_provider="mail.tm"):
        self.region = region
        self.host = "eu.pythonanywhere.com" if region == "eu" else "www.pythonanywhere.com"
        self.password = password or settings.PA_DEFAULT_PASSWORD
        self.mail_provider = mail_provider
        self.session = self._new_session()

    @staticmethod
    def _new_session():
        s = requests.Session()
        s.trust_env = False
        s.proxies = {"http": None, "https": None}
        s.headers.update({"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"})
        return s

    def register(self, username, email=None, timeout_seconds=90):
        providers = [self.mail_provider, "guerrillamail" if self.mail_provider == "mail.tm" else "mail.tm"]
        last_err = None

        for provider in providers:
            try:
                self.session = self._new_session()
                mail_client = create_temp_mail(provider=provider, fallback=False)
                chosen_email = email or mail_client.email
                return self._register_with_client(username, chosen_email, mail_client, timeout_seconds)
            except Exception as exc:
                if isinstance(exc, UsernameTakenError):
                    raise
                last_err = exc
                if email:
                    break
        raise ProvisionError(f"Akkaunt ochishda xatolik: {last_err}")

    def _register_with_client(self, username, email, mail_client, timeout_seconds):
        reg_url = f"https://{self.host}/registration/register/beginner/"

        resp = self.session.get(reg_url, timeout=20)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        token_input = soup.find("input", {"name": "csrfmiddlewaretoken"})
        if not token_input:
            raise ProvisionError("Ro'yxatdan o'tish sahifasida CSRF token topilmadi")

        payload = {
            "csrfmiddlewaretoken": token_input["value"],
            "username": username,
            "email": email,
            "password1": self.password,
            "password2": self.password,
            "tos": "on",
        }
        post_res = self.session.post(reg_url, data=payload, headers={"Referer": reg_url}, timeout=20)
        post_res.raise_for_status()

        post_soup = BeautifulSoup(post_res.content, "html.parser")
        h2 = post_soup.find("h2")
        if not h2 or "Almost there" not in h2.get_text():
            errors = [e.get_text(strip=True) for e in post_soup.select(".errorlist li, .help-block")]
            error_message = "; ".join(errors) or str(post_res.status_code)
            if "username is already taken" in error_message.lower():
                raise UsernameTakenError(f"PythonAnywhere username band: {username}")
            raise ProvisionError(f"Ro'yxatdan o'tish rad etildi ({username}): {error_message}")

        confirm_url = mail_client.wait_for_confirmation_url(timeout=timeout_seconds, poll_interval=2)
        confirm_res = self.session.get(confirm_url, timeout=20)
        confirm_res.raise_for_status()

        api_token = self._generate_api_token(username)
        return {
            "username": username,
            "email": email,
            "password": self.password,
            "api_token": api_token,
        }

    def _generate_api_token(self, username):
        account_url = f"https://{self.host}/user/{username}/account/"
        res = self.session.get(account_url, timeout=20)
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")

        new_token_url = f"https://{self.host}/user/{username}/api/new_token"
        form = soup.find("form", action=re.compile(r"new_token"))
        csrf_input = form.find("input", {"name": "csrfmiddlewaretoken"}) if form else None
        if not csrf_input:
            inputs = soup.find_all("input", {"name": "csrfmiddlewaretoken"})
            csrf_input = inputs[-1] if inputs else None
        if not csrf_input:
            raise ProvisionError("API token yaratish uchun CSRF token topilmadi")

        token_res = self.session.post(
            new_token_url,
            data={"csrfmiddlewaretoken": csrf_input["value"]},
            headers={"Referer": account_url},
            timeout=20,
        )
        token_res.raise_for_status()
        api_token = _extract_api_token(token_res.text)
        if not api_token:
            raise ProvisionError("API token javobdan ajratib olinmadi")
        return api_token


def provision_account(
    quota_mb=None,
    password=None,
    region="us",
    deploy=True,
    reload_interval_days=7,
    reason="",
):
    """Yangi PythonAnywhere akkaunt ochadi, bazaga yozadi va Flask node'ni deploy qiladi.

    Natija (yaratildi yoki xato) admin sozlagan Telegram chatga xabar qilinadi.
    """
    try:
        account = _create_account(quota_mb, password, region, deploy, reload_interval_days)
    except Exception as exc:
        notify.server_failed(exc, reason)
        raise
    notify.server_created(account, reason)
    return account


def _create_account(quota_mb, password, region, deploy, reload_interval_days):
    quota_mb = quota_mb or settings.PA_AUTO_QUOTA_MB
    password = password or settings.PA_DEFAULT_PASSWORD

    registrar = PythonAnywhereRegistrar(region=region, password=password)
    last_username_error = None
    for _ in range(5):
        username = build_pa_username()
        if Account.objects.filter(username=username).exists():
            continue
        try:
            creds = registrar.register(username=username)
        except UsernameTakenError as exc:
            last_username_error = exc
            continue
        break
    else:
        if last_username_error:
            raise ProvisionError(
                "PythonAnywhere'da 5 urinishda bo'sh username topilmadi."
            ) from last_username_error
        raise ProvisionError("5 urinishda bazada ishlatilmagan username topilmadi.")

    api_token = "".join(
        ch for ch in (creds.get("api_token") or "").strip()
        if ch.isascii() and not ch.isspace()
    )
    if not api_token:
        raise ProvisionError("API token bo‘sh; akkaunt bazaga saqlanmadi")
    if len(api_token) > 128:
        raise ProvisionError("API token 128 belgidan uzun; akkaunt bazaga saqlanmadi")

    try:
        account = Account.objects.create(
            username=creds["username"],
            email=creds["email"],
            password=creds["password"],
            api_token=api_token,
            region=region,
            quota_mb=quota_mb,
            auto_created=True,
            reload_interval_days=reload_interval_days,
            last_status="Akkaunt yaratildi",
        )
    except IntegrityError as exc:
        raise ProvisionError(f"Akkauntni bazaga saqlashda xato: {exc}") from exc

    if deploy:
        pa.deploy_node(account)
        account.last_reload_at = timezone.now()
        account.last_status = "Avto-akkaunt + deploy OK"
        account.save(update_fields=["last_reload_at", "last_status"])

    return account


def _provision_single(title, quota_mb, password, interval_days, setup_cron, reason=None):
    try:
        acc = provision_account(
            quota_mb=quota_mb,
            password=password,
            deploy=True,
            reload_interval_days=interval_days,
            reason=reason or (f"Admin panel: {title}" if title else "Admin panel"),
        )
        if setup_cron and CronJobAccount.objects.filter(is_active=True).exists():
            try:
                cronjob_service.setup_autoreload_for_account(acc, interval_days=interval_days)
            except Exception as exc:
                acc.last_status = f"Deploy OK, cronjob xato: {exc}"[:255]
                acc.save(update_fields=["last_status"])
        return acc.username
    finally:
        close_old_connections()


def provision_accounts_in_background(
    title,
    count=1,
    quota_mb=None,
    password=None,
    interval_days=7,
    setup_cron=True,
    reason=None,
):
    """Bir yoki bir nechta akkauntni fonda parallel (max 3 ta oqim) yaratadi."""
    quota_mb = quota_mb or settings.PA_AUTO_QUOTA_MB
    password = password or settings.PA_DEFAULT_PASSWORD
    job = ProvisionJob.objects.create(title=title, total=count, status="running")

    def run():
        created, errors = [], []
        try:
            workers = min(max(count, 1), 3)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(
                        _provision_single, title, quota_mb, password, interval_days, setup_cron, reason
                    )
                    for _ in range(count)
                ]
                for fut in as_completed(futures):
                    try:
                        created.append(fut.result())
                        job.done += 1
                        job.save(update_fields=["done"])
                    except Exception as exc:
                        errors.append(str(exc))

            if errors and not created:
                job.status = "error"
            else:
                job.status = "done"
            lines = []
            if created:
                lines.append(f"Yaratildi: {', '.join(created)}")
            if errors:
                lines.append(f"Xatolar: {'; '.join(errors)}")
            job.log = "\n".join(lines)[:4000]
            job.save(update_fields=["status", "log"])
        finally:
            close_old_connections()

    threading.Thread(target=run, daemon=True).start()
    return job
