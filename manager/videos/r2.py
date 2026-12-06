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


def sign_url(method, host, path, access_key, secret_key, expires, region=REGION, now=None, extra=None):
    """SigV4 bilan imzolangan (presigned) HTTPS havola qaytaradi. [extra] — qo'shimcha query
    parametrlar (masalan, multipart uchun uploadId/partNumber)."""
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
        **(extra or {}),
    }
    query = "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in sorted(params.items()))
    canonical_request = "\n".join([method, canonical_uri, query, f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"])
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_request.encode()).hexdigest()]
    )
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode(), day), region), "s3"), "aws4_request")
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return f"https://{host}{canonical_uri}?{query}&X-Amz-Signature={signature}"


def _presign(method, key, expires, extra=None):
    host = urlsplit(settings.R2_ENDPOINT_URL).netloc
    return sign_url(
        method,
        host,
        f"/{settings.R2_BUCKET}/{key}",
        settings.R2_ACCESS_KEY_ID,
        settings.R2_SECRET_ACCESS_KEY,
        expires,
        extra=extra,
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


# ---------------------------------------------------------------------------
# Multipart: katta faylni bo'laklab yuklash (diskka yozmasdan, oqimdan)
# ---------------------------------------------------------------------------

MULTIPART_PART_SIZE = 16 * 1024 * 1024  # S3/R2: oxirgisidan boshqa bo'lak kamida 5 MB


def create_multipart(key, content_type="application/octet-stream"):
    resp = requests.post(
        _presign("POST", key, 600, {"uploads": ""}), headers={"Content-Type": content_type}, timeout=60
    )
    if resp.status_code != 200:
        raise R2Error(f"R2 multipart boshlanmadi: {resp.status_code}")
    match = re.search(r"<UploadId>([^<]+)</UploadId>", resp.text)
    if not match:
        raise R2Error("R2 UploadId qaytarmadi")
    return match.group(1)


def upload_part(key, upload_id, number, data, attempts=3):
    """Bitta bo'lakni yuklaydi; ETag qaytaradi. Tarmoq uzilsa qayta urinadi."""
    last = None
    for _ in range(attempts):
        try:
            resp = requests.put(
                _presign("PUT", key, 3600, {"partNumber": str(number), "uploadId": upload_id}),
                data=data,
                timeout=300,
            )
            if resp.status_code == 200 and resp.headers.get("ETag"):
                return resp.headers["ETag"]
            last = f"HTTP {resp.status_code}"
        except requests.RequestException as exc:
            last = str(exc)
    raise R2Error(f"R2'ga {number}-bo'lak yuklanmadi: {last}")


def complete_multipart(key, upload_id, etags):
    body = "<CompleteMultipartUpload>" + "".join(
        f"<Part><PartNumber>{i}</PartNumber><ETag>{etag}</ETag></Part>" for i, etag in enumerate(etags, start=1)
    ) + "</CompleteMultipartUpload>"
    resp = requests.post(
        _presign("POST", key, 600, {"uploadId": upload_id}),
        data=body.encode(),
        headers={"Content-Type": "application/xml"},
        timeout=120,
    )
    if resp.status_code != 200 or "<Error>" in resp.text:
        raise R2Error(f"R2 multipart yakunlanmadi: {resp.status_code}")


def abort_multipart(key, upload_id):
    try:
        requests.delete(_presign("DELETE", key, 300, {"uploadId": upload_id}), timeout=30)
    except requests.RequestException:
        pass


class MultipartWriter:
    """Oqimdan kelgan baytlarni 16 MB bo'laklarga yig'ib R2'ga yuklaydi.

    with MultipartWriter(key) as w:
        for chunk in source: w.write(chunk)
    Xato bo'lsa yuklash bekor qilinadi (R2'da yarim fayl qolmaydi)."""

    def __init__(self, key, content_type="video/mp4", part_size=MULTIPART_PART_SIZE):
        self.key = key
        self.part_size = part_size
        self.upload_id = create_multipart(key, content_type)
        self.etags = []
        # Bo'laklar ro'yxati: bytearray'ni boshidan kesish (del buf[:n]) xotirani bo'shatmaydi
        # va 900 MB lik faylda server xotirasi tugardi (Render free: 512 MB).
        self.chunks = []
        self.buffered = 0
        self.size = 0

    def write(self, chunk):
        if not chunk:
            return
        self.chunks.append(bytes(chunk))
        self.buffered += len(chunk)
        self.size += len(chunk)
        while self.buffered >= self.part_size:
            data = b"".join(self.chunks)
            part, rest = data[: self.part_size], data[self.part_size:]
            self.chunks = [rest] if rest else []
            self.buffered = len(rest)
            del data
            self._upload(part)

    def _upload(self, part):
        self.etags.append(upload_part(self.key, self.upload_id, len(self.etags) + 1, part))

    def close(self):
        if self.chunks or not self.etags:
            data = b"".join(self.chunks)
            self.chunks, self.buffered = [], 0
            self._upload(data)
        complete_multipart(self.key, self.upload_id, self.etags)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.close()
        else:
            abort_multipart(self.key, self.upload_id)
        return False
