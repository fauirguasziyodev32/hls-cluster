import hmac
import json
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from . import pa, telegram_bot
from .models import Account, Video


def playlist(request, uid):
    video = get_object_or_404(Video, uid=uid, status="ready")
    resp = HttpResponse(video.playlist, content_type="application/vnd.apple.mpegurl")
    resp["Access-Control-Allow-Origin"] = "*"
    resp["Cache-Control"] = "no-cache"
    return resp


def watch(request, uid):
    video = get_object_or_404(Video, uid=uid, status="ready")
    # Tasdiqlanmagan videoni faqat admin preview havolasi (imzolangan) bilan ko'rish mumkin.
    if video.moderation != "approved" and not telegram_bot.valid_preview(
        uid, request.GET.get("preview", "")
    ):
        raise Http404("Video topilmadi")
    nodes = sorted({s.account.base_url for s in video.segments.select_related("account")})
    return render(request, "videos/watch.html", {"video": video, "nodes": nodes})


def _check_reload_secret(request):
    given = request.GET.get("key") or request.headers.get("X-Reload-Secret", "")
    expected = settings.AUTORELOAD_SECRET or ""
    return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


@csrf_exempt
def reload_account_api(request, pk):
    if not _check_reload_secret(request):
        return JsonResponse({"ok": False, "error": "Forbidden"}, status=403)
    account = get_object_or_404(Account, pk=pk, enabled=True)
    try:
        pa.reload_node(account)
        account.last_status = "Auto-reload OK"
        account.save(update_fields=["last_status"])
        return JsonResponse({"ok": True, "username": account.username})
    except Exception as exc:
        account.last_status = f"Auto-reload xato: {exc}"[:255]
        account.save(update_fields=["last_status"])
        return JsonResponse({"ok": False, "error": str(exc)}, status=500)


@csrf_exempt
def reload_due_accounts_api(request):
    if not _check_reload_secret(request):
        return JsonResponse({"ok": False, "error": "Forbidden"}, status=403)
    now = timezone.now()
    reloaded, failed = [], []
    for account in Account.objects.filter(enabled=True):
        due = account.last_reload_at is None or account.last_reload_at <= now - timedelta(
            days=account.reload_interval_days
        )
        if not due:
            continue
        try:
            pa.reload_node(account)
            account.last_status = "Scheduled reload OK"
            account.save(update_fields=["last_status"])
            reloaded.append(account.username)
        except Exception as exc:
            account.last_status = f"Scheduled reload xato: {exc}"[:255]
            account.save(update_fields=["last_status"])
            failed.append({"username": account.username, "error": str(exc)})
    return JsonResponse({"ok": True, "reloaded": reloaded, "failed": failed})


@csrf_exempt
def telegram_webhook(request):
    if request.method != "POST":
        return HttpResponse(status=405)
    if not telegram_bot.bot_token() or not settings.TELEGRAM_WEBHOOK_SECRET:
        return JsonResponse({"ok": False, "error": "Telegram bot sozlanmagan"}, status=503)

    given = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(given.encode(), settings.TELEGRAM_WEBHOOK_SECRET.encode()):
        return JsonResponse({"ok": False, "error": "Forbidden"}, status=403)
    if request.META.get("CONTENT_LENGTH", "").isdigit() and int(request.META["CONTENT_LENGTH"]) > 64 * 1024:
        return JsonResponse({"ok": False, "error": "Update juda katta"}, status=413)
    if len(request.body) > 64 * 1024:
        return JsonResponse({"ok": False, "error": "Update juda katta"}, status=413)

    try:
        update = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "Noto'g'ri JSON"}, status=400)
    if not isinstance(update, dict):
        return JsonResponse({"ok": False, "error": "Noto'g'ri update"}, status=400)
    try:
        telegram_bot.handle_update(request, update)
    except telegram_bot.TelegramBotError as exc:
        # Telegram xatoda update'ni qayta-qayta yubormasin: 200 qaytaramiz.
        return JsonResponse({"ok": False, "error": str(exc)})
    return JsonResponse({"ok": True})
