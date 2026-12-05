"""Cloudflare R2 (S3 bilan mos): asl video uchun vaqtinchalik, lekin restartdan omon qoladigan saqlash joyi.

Brauzer faylni bir martalik havola orqali to'g'ridan-to'g'ri R2'ga yuklaydi; kalitlar faqat serverda turadi.
Havolalar AWS Signature V4 (query string) bilan shu yerda imzolanadi, shuning uchun og'ir boto3 kerak emas.
"""
import hashlib
import hmac
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

import requests
from django.conf import settings

REGION = "auto"  # R2 uchun doim shu


class R2Error(Exception):
    pass


def enabled():
    return all(
        [settings.R2_ENDPOINT_URL, settings.R2_BUCKET, settings.R2_ACCESS_KEY_ID, settings.R2_SECRET_ACCESS_KEY]
    )


def new_key(filename):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", filename or "")[-80:].lstrip(".") or "video"
    return f"sources/{uuid.uuid4().hex}/{safe}"


def _hmac(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sign_url(method, host, path, access_key, secret_key, expires, region=REGION, now=None):
    """SigV4 bilan imzolangan (presigned) HTTPS havola qaytaradi."""
    now = now or datetime.now(timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    scope = f"{day}/{region}/s3/aws4_request"
    canonical_uri = quote(path, safe="/-_.~")
    params = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{access_key}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(int(expires)),
        "X-Amz-SignedHeaders": "host",
    }
    query = "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(params.items()))
    canonical_request = "\n".join([method, canonical_uri, query, f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"])
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_request.encode()).hexdigest()]
    )
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode(), day), region), "s3"), "aws4_request")
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return f"https://{host}{canonical_uri}?{query}&X-Amz-Signature={signature}"


def _presign(method, key, expires):
    host = urlsplit(settings.R2_ENDPOINT_URL).netloc
    return sign_url(
        method, host, f"/{settings.R2_BUCKET}/{key}", settings.R2_ACCESS_KEY_ID, settings.R2_SECRET_ACCESS_KEY, expires
    )


def presign_put(key, expires=3600):
    """Brauzer shu havolaga PUT qilib faylni yuklaydi."""
    return _presign("PUT", key, expires)


def presign_get(key, expires=12 * 3600):
    """ffmpeg/ffprobe faylni shu havoladan oqim qilib o'qiydi."""
    return _presign("GET", key, expires)


def put_bytes(key, content, content_type):
    """Serverdan R2'ga kichik artefakt (masalan, thumbnail) yuklaydi."""
    resp = requests.put(
        _presign("PUT", key, 300),
        data=content,
        headers={"Content-Type": content_type},
        timeout=60,
    )
    if resp.status_code not in (200, 201, 204):
        raise R2Error(f"R2'ga yuklab bo'lmadi: {resp.status_code}")


def get_bytes(key, timeout=120):
    """R2'dagi (kichik/o'rtacha) faylni to'liq o'qiydi — masalan, worker yuklagan segment."""
    try:
        resp = requests.get(_presign("GET", key, 600), timeout=timeout)
    except requests.RequestException as exc:
        raise R2Error(f"R2'dan o'qib bo'lmadi ({key}): {exc}") from exc
    if resp.status_code != 200:
        raise R2Error(f"R2'dan o'qib bo'lmadi ({key}): {resp.status_code}")
    return resp.content


def exists(key):
    resp = requests.head(_presign("HEAD", key, 300), timeout=30)
    if resp.status_code == 200:
        return True
    if resp.status_code == 404:
        return False
    raise R2Error(f"R2 javobi {resp.status_code}: kalitlar yoki bucket nomini tekshiring")


def object_size(key):
    """Qaytaradi: R2 obyekt baytlari, yoki obyekt yo'q bo'lsa None."""
    try:
        resp = requests.head(_presign("HEAD", key, 300), timeout=30)
    except requests.RequestException as exc:
        raise R2Error(f"R2'dagi fayl hajmini tekshirib bo'lmadi: {exc}") from exc
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise R2Error(f"R2 javobi {resp.status_code}: fayl hajmini tekshirib bo'lmadi")
    try:
        return int(resp.headers["Content-Length"])
    except (KeyError, ValueError) as exc:
        raise R2Error("R2 fayl hajmini qaytarmadi") from exc


def delete(key):
    resp = requests.delete(_presign("DELETE", key, 300), timeout=30)
    if resp.status_code not in (200, 204, 404):
        raise R2Error(f"R2'dan o'chirib bo'lmadi: {resp.status_code}")
