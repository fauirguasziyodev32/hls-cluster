"""/api/v2/stt/... — "Ovoz bilan yordam bering": tekshirish (1-usul) va o'qib berish (2-usul).

Hamma narsa dataset serverida (stt.ziyodev.uz, oila_bot) saqlanadi; bu modul faqat ko'prik:
- API kaliti shu yerda qoladi, ilovaga berilmaydi;
- `user` va `trusted` ni ilova emas, backend qo'yadi (`tomosha:<AppUser uuid>`, trusted — faqat ilova admini);
- email/telefon serverga yuborilmaydi, `user_name` — faqat ism yoki "Foydalanuvchi";
- har bir javob/yozuv SttCrowdAction jurnalida saqlanadi.
Har bir tizimga kirgan foydalanuvchi uchun ochiq. O'qib berish uchun rozilik (SttConsent) shart.
"""
import io
import logging
import threading
from datetime import timedelta

from django.db import transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from . import stt_dataset
from .mobile_api import _json_body, _method_not_allowed, _require_user
from .models import AppUser, SttConsent, SttCrowdAction

log = logging.getLogger(__name__)

RATE_PER_MINUTE = 30
MAX_AUDIO_BYTES = 5 * 1024 * 1024
DOWN = "Server vaqtincha javob bermayapti. Birozdan keyin qayta urinib ko'ring."


def remote_user(user):
    return f"tomosha:{user.pk}"


def _auth(request, methods):
    if request.method not in methods:
        return None, _method_not_allowed(methods)
    user, denied = _require_user(request)
    if denied:
        return None, denied
    if user.stt_blocked:
        return None, JsonResponse({"error": "blocked", "message": "Bu bo'lim siz uchun yopilgan."}, status=403)
    return user, None


def _limited(user):
    since = timezone.now() - timedelta(minutes=1)
    if SttCrowdAction.objects.filter(user=user, created_at__gte=since).count() >= RATE_PER_MINUTE:
        return JsonResponse(
            {"error": "rate_limited", "message": "Juda tez yuboryapsiz — bir daqiqadan keyin davom eting."},
            status=429,
        )
    return None


def _call(method, path, **kwargs):
    """Dataset serveriga so'rov. → (javob dict, None) yoki (None, ilovaga qaytariladigan JsonResponse)."""
    try:
        resp = stt_dataset._request(method, path, **kwargs)
    except stt_dataset.SttError as exc:
        if exc.status and 400 <= exc.status < 500 and exc.status != 401:
            code = {403: "forbidden", 404: "not_found", 409: "conflict", 422: "unprocessable"}.get(exc.status, "bad_request")
            return None, JsonResponse({"error": code, "message": str(exc)}, status=exc.status)
        log.warning("STT dataset serveri: %s", exc)
        return None, JsonResponse({"error": "unavailable", "message": DOWN}, status=502)
    try:
        return resp.json(), None
    except ValueError:
        return None, JsonResponse({"error": "unavailable", "message": DOWN}, status=502)


def _consent(user):
    c = SttConsent.objects.filter(user=user).first()
    return c if c and c.active else None


def _consent_required():
    return JsonResponse(
        {"error": "consent_required", "message": "O'qib berish uchun avval roziligingizni bering."}, status=403
    )


# ---------------------------------------------------------------------------
# Umumiy
# ---------------------------------------------------------------------------


@csrf_exempt
def api_me(request):
    """GET — foydalanuvchi hissasi va umumiy holat, rozilik."""
    user, denied = _auth(request, ["GET"])
    if denied:
        return denied
    data, err = _call("GET", "/v1/stats", params={"user": remote_user(user)})
    if err:
        return err
    c = SttConsent.objects.filter(user=user).first()
    data["consent"] = {
        "agreed": bool(c and c.active),
        "agreed_at": c.agreed_at.isoformat() if c and c.active else None,
    }
    data["is_admin"] = user.is_admin
    return JsonResponse(data)


def _forget_remote(user_id):
    """Serverdagi yozuv va javoblarni o'chiradi (rozilik qaytarildi yoki akkaunt o'chirildi)."""
    try:
        stt_dataset._request("DELETE", f"/v1/users/tomosha:{user_id}", timeout=30)
        return True
    except stt_dataset.SttError as exc:
        log.warning("STT: tomosha:%s yozuvlari o'chirilmadi: %s", user_id, exc)
        return False


@csrf_exempt
def api_consent(request):
    """POST {agree: true} — rozilik; {agree: false} — qaytarib olish (serverdagi yozuvlari o'chiriladi)."""
    user, denied = _auth(request, ["POST"])
    if denied:
        return denied
    data = _json_body(request)
    if data is None or not isinstance(data.get("agree"), bool):
        return JsonResponse({"error": "bad_request", "message": "agree: true yoki false"}, status=400)
    now = timezone.now()
    if data["agree"]:
        SttConsent.objects.update_or_create(user=user, defaults={"agreed_at": now, "revoked_at": None})
        SttCrowdAction.objects.create(user=user, kind="consent", action="agree")
        return JsonResponse({"agreed": True, "agreed_at": now.isoformat()})
    deleted = None
    if stt_dataset.configured():
        resp, err = _call("DELETE", f"/v1/users/{remote_user(user)}")
        if err:
            return err  # o'chmagan bo'lsa rozilikni ham qaytarmaymiz — foydalanuvchi qayta urinadi
        deleted = resp.get("deleted_recordings")
    SttConsent.objects.filter(user=user).update(revoked_at=now)
    SttCrowdAction.objects.create(user=user, kind="consent", action="revoke", result=str(deleted or 0))
    return JsonResponse({"agreed": False, "deleted_recordings": deleted})


@receiver(pre_delete, sender=AppUser)
def _forget_deleted_user(sender, instance, **kwargs):
    """Akkaunt o'chirilsa — STT serveridagi yozuvlari ham. Faqat STT bilan ishlagan bo'lsa (ortiqcha so'rov yo'q)."""
    if not stt_dataset.configured() or not instance.stt_actions.exists():
        return
    user_id = instance.pk
    transaction.on_commit(lambda: threading.Thread(target=_forget_remote, args=(user_id,), daemon=True).start())


# ---------------------------------------------------------------------------
# 1-usul: tekshirish
# ---------------------------------------------------------------------------


@csrf_exempt
def api_review_next(request):
    user, denied = _auth(request, ["GET"])
    if denied:
        return denied
    data, err = _call("GET", "/v1/review/next", params={"user": remote_user(user)})
    return err or JsonResponse(data)


@csrf_exempt
def api_review_answer(request, sid):
    """POST {action: correct|fix|bad|skip, text?}."""
    user, denied = _auth(request, ["POST"])
    if denied:
        return denied
    limited = _limited(user)
    if limited:
        return limited
    data = _json_body(request)
    action = (data or {}).get("action")
    if action not in ("correct", "fix", "bad", "skip"):
        return JsonResponse({"error": "bad_action", "message": "action: correct, fix, bad yoki skip"}, status=400)
    text = str(data.get("text") or "").strip()
    if action == "fix" and not text:
        return JsonResponse({"error": "bad_text", "message": "Tuzatilgan matnni yozing."}, status=400)
    body = {"user": remote_user(user), "action": action}
    if action == "fix":
        body["text"] = text[:600]
    if user.is_admin:
        body["trusted"] = True
    resp, err = _call("POST", f"/v1/review/{sid}", json_body=body)
    SttCrowdAction.objects.create(
        user=user, kind="review", ref=str(sid)[:32], action=action, text=body.get("text", ""),
        result=(resp or {}).get("result", "") if not err else f"error:{err.status_code}",
    )
    return err or JsonResponse(resp)


# ---------------------------------------------------------------------------
# 2-usul: o'qib berish
# ---------------------------------------------------------------------------


@csrf_exempt
def api_read_next(request):
    user, denied = _auth(request, ["GET"])
    if denied:
        return denied
    if not _consent(user):
        return _consent_required()
    params = {"user": remote_user(user)}
    if request.GET.get("tag"):
        params["tag"] = request.GET["tag"][:30]
    data, err = _call("GET", "/v1/read/next", params=params)
    return err or JsonResponse(data)


@csrf_exempt
def api_read_upload(request, pid):
    """POST multipart `audio` (m4a/ogg/wav…, ≤5 MB, 0.7–30 s)."""
    user, denied = _auth(request, ["POST"])
    if denied:
        return denied
    if not _consent(user):
        return _consent_required()
    limited = _limited(user)
    if limited:
        return limited
    upload = request.FILES.get("audio")
    if upload is None or upload.size == 0:
        return JsonResponse({"error": "audio_required", "message": "Yozuv kelmadi."}, status=400)
    if upload.size > MAX_AUDIO_BYTES:
        return JsonResponse({"error": "too_large", "message": "Yozuv 5 MB dan katta."}, status=413)
    raw = upload.read()
    name = (user.first_name or "").strip()[:60] or "Foydalanuvchi"
    fields = {"user": remote_user(user), "user_name": name, "source": "tomosha"}
    content_type = upload.content_type or "application/octet-stream"
    resp, err = _call(
        "POST", f"/v1/read/{pid}", data=fields,
        files=lambda: {"audio": (upload.name or "audio.m4a", io.BytesIO(raw), content_type)},
        timeout=120,
    )
    SttCrowdAction.objects.create(
        user=user, kind="read", ref=str(pid)[:32], action="upload",
        result=(resp or {}).get("id", "") if not err else f"error:{err.status_code}",
        seconds=(resp or {}).get("sec"),
    )
    if err:
        return err
    return JsonResponse(resp, status=201)


@csrf_exempt
def api_read_skip(request, pid):
    user, denied = _auth(request, ["POST"])
    if denied:
        return denied
    resp, err = _call("POST", f"/v1/read/{pid}/skip", json_body={"user": remote_user(user)})
    SttCrowdAction.objects.create(user=user, kind="read_skip", ref=str(pid)[:32], action="skip")
    return err or JsonResponse(resp)


@csrf_exempt
def api_prompts(request):
    """POST {texts: [..] yoki "ko'p qatorli matn", tag?} — o'qish uchun gaplar qo'shish.
    Ilova admini yoki STT_APP_ALL_USERS=1 bo'lsa har kim (STT panel bilan bir xil qoida)."""
    from django.conf import settings

    user, denied = _auth(request, ["POST"])
    if denied:
        return denied
    if not (user.is_admin or settings.STT_APP_ALL_USERS):
        return JsonResponse({"error": "forbidden", "message": "Faqat admin uchun"}, status=403)
    data = _json_body(request) or {}
    texts = data.get("texts")
    if isinstance(texts, str):
        texts = texts.splitlines()
    if not isinstance(texts, list):
        return JsonResponse({"error": "bad_texts", "message": "texts — gaplar ro'yxati"}, status=400)
    texts = [" ".join(str(t).split()) for t in texts]
    texts = [t for t in texts if t][:5000]
    if not texts:
        return JsonResponse({"error": "bad_texts", "message": "Hech bo'lmasa bitta gap yozing."}, status=400)
    tag = str(data.get("tag") or "umumiy").strip()[:30] or "umumiy"
    resp, err = _call("POST", "/v1/prompts", json_body={"texts": texts, "tag": tag})
    SttCrowdAction.objects.create(
        user=user, kind="prompts", action=tag, text="\n".join(texts)[:20000],
        result=str((resp or {}).get("added", "")) if not err else f"error:{err.status_code}",
    )
    return err or JsonResponse(resp)
