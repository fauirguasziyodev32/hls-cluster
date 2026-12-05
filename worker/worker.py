"""Tomosha ffmpeg worker — videoni HLS segmentlarga bo'ladigan tashqi server.

Bosh serverdan (MANAGER_URL) navbatdagi videoni oladi, uni R2'dagi manbadan o'qib
ffmpeg bilan bo'ladi (kerak bo'lsa qayta kodlaydi), segmentlarni bosh server bergan
bir martalik havolalar orqali R2'ga yuklaydi va natijani xabar qiladi.

Worker'ga faqat ikkita sozlama kerak:
    MANAGER_URL   — masalan, https://videos.ziyodev.uz
    WORKER_TOKEN  — admin panel (Workers) yoki `manage.py create_worker` bergan token
Baza, R2 yoki PythonAnywhere kalitlari bu yerda yo'q va kerak emas.

Render'da bepul "Web Service" sifatida ishlaydi: PORT'da /healthz javob beradi,
cron-job.org uni har 10 daqiqada chaqirib, uxlab qolishiga yo'l qo'ymaydi.
"""
import json
import os
import shutil
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

# ffmpeg qoidalari bosh server bilan bir xil bo'lishi uchun o'sha moduldan olinadi.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "manager"))
from videos import media  # noqa: E402

MANAGER_URL = os.environ.get("MANAGER_URL", "").rstrip("/")
WORKER_TOKEN = os.environ.get("WORKER_TOKEN", "").strip()
FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN", "ffprobe")
WORK_DIR = Path(os.environ.get("WORK_DIR", "/tmp/tomosha-worker"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "20"))
HEARTBEAT_SECONDS = int(os.environ.get("HEARTBEAT_SECONDS", "60"))
URL_BATCH = 200

state = {
    "started_at": time.time(),
    "status": "ishga tushmoqda",
    "job": None,
    "progress": "",
    "jobs_done": 0,
    "jobs_failed": 0,
    "last_error": "",
}


def log(msg):
    print(f"[worker] {msg}", flush=True)


class Cancelled(Exception):
    """Bosh server bu ishni boshqa worker'ga bergan yoki video o'chirilgan."""


class Api:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Worker {WORKER_TOKEN}"

    def post(self, path, payload=None, timeout=60):
        resp = self.session.post(f"{MANAGER_URL}/api/worker/{path}", json=payload or {}, timeout=timeout)
        if resp.status_code == 409:
            raise Cancelled(resp.json().get("error", "ish bekor qilindi"))
        if resp.status_code >= 400:
            raise RuntimeError(f"{path}: {resp.status_code} {resp.text[:300]}")
        return resp.json()


class Heartbeat(threading.Thread):
    """Ish davomida bosh serverga "tirikman" deb turadi (lease uzayadi)."""

    def __init__(self, api, uid):
        super().__init__(daemon=True)
        self.api, self.uid = api, uid
        self.stop = threading.Event()
        self.cancelled = False

    def run(self):
        while not self.stop.wait(HEARTBEAT_SECONDS):
            try:
                self.api.post(f"jobs/{self.uid}/heartbeat/", {"progress": state["progress"]})
            except Cancelled:
                self.cancelled = True
                return
            except Exception as exc:  # tarmoq uzilishi — keyingi safar urinadi
                log(f"heartbeat xatosi: {exc}")


def set_progress(text, heartbeat=None):
    state["progress"] = text
    log(text)
    if heartbeat is not None and heartbeat.cancelled:
        raise Cancelled("bosh server ishni bekor qildi")


def put_file(url, path, content_type):
    for attempt in range(3):
        try:
            with open(path, "rb") as f:
                resp = requests.put(url, data=f, headers={"Content-Type": content_type}, timeout=300)
            if resp.status_code in (200, 201, 204):
                return
            error = f"{resp.status_code} {resp.text[:200]}"
        except requests.RequestException as exc:
            error = str(exc)
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{path.name} yuklanmadi: {error}")


def run_job(api, job):
    uid = job["uid"]
    out = WORK_DIR / uid
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    src, seconds = job["source_url"], int(job["segment_seconds"])
    hb = Heartbeat(api, uid)
    hb.start()
    try:
        set_progress("video tekshirilmoqda", hb)
        duration, portrait = media.media_details(src, FFPROBE)
        codec, note = media.codec_args(src, seconds, force=bool(job.get("transcode")), ffprobe=FFPROBE)
        set_progress("qayta kodlanmoqda va bo'linmoqda" if note else "bo'linmoqda", hb)
        segments = media.run_segments(src, out, seconds, codec, ffmpeg=FFMPEG)

        thumbnail = False
        if job.get("need_thumbnail"):
            try:
                media.make_thumbnail(src, out / "thumbnail.jpg", seek=1.0 if duration > 2 else None, ffmpeg=FFMPEG)
                thumbnail = True
            except media.ProcessError as exc:
                log(f"muqova chiqmadi: {exc}")

        names = [name for name, _, _ in segments] + (["thumbnail.jpg"] if thumbnail else [])
        total = len(names)
        for start in range(0, total, URL_BATCH):
            batch = names[start : start + URL_BATCH]
            urls = api.post(f"jobs/{uid}/urls/", {"files": batch})["urls"]
            for i, name in enumerate(batch, start=start + 1):
                set_progress(f"R2'ga yuklanmoqda {i}/{total}", hb)
                content_type = "image/jpeg" if name.endswith(".jpg") else "video/mp2t"
                put_file(urls[name], out / name, content_type)

        api.post(
            f"jobs/{uid}/done/",
            {
                "duration": duration,
                "portrait": portrait,
                "note": note,
                "thumbnail": thumbnail,
                "segments": [{"filename": n, "duration": d, "size": s} for n, d, s in segments],
            },
        )
        state["jobs_done"] += 1
        log(f"{uid}: tayyor ({len(segments)} segment)")
    finally:
        hb.stop.set()
        shutil.rmtree(out, ignore_errors=True)


def loop():
    api = Api()
    while True:
        try:
            state["status"] = "ish kutmoqda"
            job = api.post("claim/", {"status": "ish kutmoqda"})["job"]
            state["last_error"] = ""  # ulanish tiklandi — eski xato endi dolzarb emas
        except Exception as exc:
            state["status"] = "bosh serverga ulanib bo'lmadi"
            state["last_error"] = str(exc)[:500]
            log(f"claim xatosi: {exc}")
            time.sleep(POLL_SECONDS)
            continue
        if not job:
            time.sleep(POLL_SECONDS)
            continue

        state.update(status="ishlamoqda", job=job["uid"], progress="")
        log(f"ish olindi: {job['uid']} — {job.get('title', '')}")
        try:
            run_job(api, job)
        except Cancelled as exc:
            log(f"{job['uid']}: bekor qilindi ({exc})")
        except Exception as exc:
            state["jobs_failed"] += 1
            state["last_error"] = str(exc)[:500]
            traceback.print_exc()
            try:
                api.post(f"jobs/{job['uid']}/fail/", {"error": str(exc)[:3000]})
            except Exception as report_exc:
                log(f"xatoni xabar qilib bo'lmadi: {report_exc}")
        finally:
            state.update(job=None, progress="")


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path in ("/", "/healthz")
        body = json.dumps(
            {**state, "uptime_seconds": int(time.time() - state["started_at"])} if ok else {"error": "not found"},
            ensure_ascii=False,
        ).encode()
        self.send_response(200 if ok else 404)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

    do_HEAD = do_GET

    def log_message(self, *args):  # har bir cron so'rovini logga yozmaymiz
        pass


def main():
    missing = [name for name, value in (("MANAGER_URL", MANAGER_URL), ("WORKER_TOKEN", WORKER_TOKEN)) if not value]
    missing += [tool for tool in (FFMPEG, FFPROBE) if not shutil.which(tool)]
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Health)
    if missing:
        # Ish olmaymiz (aks holda videoni olib, xato bilan qaytarardik), lekin /healthz sababini ko'rsatadi.
        state["status"] = f"sozlanmagan: {', '.join(missing)} yo'q"
        log(state["status"])
    else:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        threading.Thread(target=loop, name="worker-loop", daemon=True).start()
    log(f"/healthz {port}-portda")
    server.serve_forever()


if __name__ == "__main__":
    main()
