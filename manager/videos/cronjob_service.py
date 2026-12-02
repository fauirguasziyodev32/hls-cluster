"""Ko'p API keyli cron-job.org auto-reload integratsiyasi."""
import requests
from django.conf import settings
from django.db.models import Count, Q
from django.utils import timezone

from .models import AutoReloadJob, CronJobAccount

CRONJOB_API_BASE = "https://api.cron-job.org"


class CronJobError(Exception):
    pass


def _headers(api_key):
    clean_key = "".join(ch for ch in (api_key or "").strip() if ch.isascii() and not ch.isspace())
    return {
        "Authorization": f"Bearer {clean_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def build_schedule(account, interval_days=7):
    """1 haftalik (7 kun) yoki 2 haftalik (14 kun) cron-job.org jadvalini tuzadi."""
    hour = (account.id % 6) + 1
    minute = (account.id * 7) % 60
    if interval_days <= 7:
        return {
            "timezone": "Asia/Tashkent",
            "expiresAt": 0,
            "hours": [hour],
            "minutes": [minute],
            "mdays": [-1],
            "months": [-1],
            "wdays": [account.id % 7],
        }
    day_first = (account.id % 14) + 1
    day_second = day_first + 14
    return {
        "timezone": "Asia/Tashkent",
        "expiresAt": 0,
        "hours": [hour],
        "minutes": [minute],
        "mdays": [day_first, day_second],
        "months": [-1],
        "wdays": [-1],
    }


def build_target(account):
    """Reload URL va HTTP metod/headerlarini qaytaradi."""
    if settings.MANAGER_PUBLIC_URL:
        url = (
            f"{settings.MANAGER_PUBLIC_URL}/api/accounts/{account.pk}/reload/"
            f"?key={settings.AUTORELOAD_SECRET}"
        )
        return url, 0, {}  # 0 = GET
    url = f"https://{account.api_host}/api/v0/user/{account.username}/webapps/{account.domain}/reload/"
    return url, 1, {"Authorization": f"Token {account.api_token}"}  # 1 = POST


def list_remote_jobs(cron_account):
    resp = requests.get(f"{CRONJOB_API_BASE}/jobs", headers=_headers(cron_account.api_key), timeout=20)
    if resp.status_code != 200:
        raise CronJobError(f"{cron_account.name}: GET /jobs -> {resp.status_code} {resp.text[:200]}")
    return resp.json().get("jobs", [])


def delete_remote_job(cron_account, job_id):
    if not cron_account or not job_id:
        return
    resp = requests.delete(
        f"{CRONJOB_API_BASE}/jobs/{job_id}",
        headers=_headers(cron_account.api_key),
        timeout=20,
    )
    if resp.status_code not in (200, 204, 404):
        raise CronJobError(f"{cron_account.name}: DELETE /jobs/{job_id} -> {resp.status_code} {resp.text[:200]}")


def _candidate_cron_accounts():
    """Bo'sh joyi bor faol API keylarni eng kam yuklanganidan boshlab qaytaradi."""
    accounts = (
        CronJobAccount.objects.filter(is_active=True)
        .annotate(active_count=Count("jobs", filter=Q(jobs__enabled=True)))
        .order_by("active_count", "id")
    )
    return [acc for acc in accounts if acc.active_count < acc.max_jobs]


def setup_autoreload_for_account(account, interval_days=None):
    """Akkaunt uchun cron-job.org da 1 yoki 2 haftalik reload vazifasini yaratadi/yangilaydi."""
    interval_days = interval_days or account.reload_interval_days or 7
    candidates = _candidate_cron_accounts()
    if not candidates:
        raise CronJobError("Bo'sh joyi bor faol CronJobAccount (API key) topilmadi.")

    existing = getattr(account, "reload_job", None)
    if existing and existing.job_id and existing.cron_account:
        try:
            delete_remote_job(existing.cron_account, existing.job_id)
        except Exception:
            pass

    target_url, request_method, extra_headers = build_target(account)
    schedule = build_schedule(account, interval_days=interval_days)
    payload = {
        "job": {
            "title": f"HLS AutoReload: {account.username} ({interval_days}d)",
            "url": target_url,
            "enabled": True,
            "saveResponses": False,
            "requestMethod": request_method,
            "schedule": schedule,
        }
    }
    if extra_headers:
        payload["job"]["extendedData"] = {"headers": extra_headers}

    errors = []
    for cron_acc in candidates:
        try:
            resp = requests.put(
                f"{CRONJOB_API_BASE}/jobs",
                json=payload,
                headers=_headers(cron_acc.api_key),
                timeout=20,
            )
            if resp.status_code in (200, 201):
                job_id = resp.json().get("jobId")
                reload_job, _ = AutoReloadJob.objects.update_or_create(
                    account=account,
                    defaults={
                        "cron_account": cron_acc,
                        "job_id": job_id,
                        "interval_days": interval_days,
                        "target_url": target_url,
                        "enabled": True,
                        "last_synced_at": timezone.now(),
                        "last_error": "",
                    },
                )
                if account.reload_interval_days != interval_days:
                    account.reload_interval_days = interval_days
                    account.save(update_fields=["reload_interval_days"])
                return reload_job
            errors.append(f"{cron_acc.name}: {resp.status_code} {resp.text[:150]}")
        except requests.RequestException as exc:
            errors.append(f"{cron_acc.name}: {exc}")

    err_msg = "; ".join(errors)
    AutoReloadJob.objects.update_or_create(
        account=account,
        defaults={
            "interval_days": interval_days,
            "target_url": target_url,
            "enabled": False,
            "last_error": err_msg[:1000],
        },
    )
    raise CronJobError(f"Hech bir CronJob API key bilan job yaratilmadi: {err_msg}")
