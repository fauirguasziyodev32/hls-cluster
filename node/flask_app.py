"""HLS node: har bir PythonAnywhere akkauntida ishlaydigan kichik Flask ilova.

Fayllar ~/hls_storage/<video_uid>/ ichida yotadi:
    index.m3u8      - to'liq playlist (segmentlar barcha nodelarga absolyut URL bilan)
    seg_00001.ts    - shu nodega tushgan segmentlar
"""
import hmac
import os
import subprocess

from flask import Flask, abort, jsonify, render_template_string, request, send_from_directory

STORAGE = os.environ.get("HLS_STORAGE", os.path.expanduser("~/hls_storage"))
REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET = os.environ.get("NODE_SECRET", "")  # manager WSGI faylga yozib qo'yadi
MIME = {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t"}

app = Flask(__name__)


def git(*args):
    return subprocess.run(["git", "-C", REPO_DIR, *args], capture_output=True, text=True, timeout=120)


try:
    VERSION = git("rev-parse", "--short", "HEAD").stdout.strip() or "unknown"
except Exception:
    VERSION = "unknown"


@app.after_request
def cors(resp):
    # Player boshqa domendan (boshqa node yoki manager) so'rov yuboradi.
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Range"
    resp.headers["Access-Control-Expose-Headers"] = "Content-Length, Content-Range"
    return resp


@app.get("/health")
def health():
    used, videos = 0, 0
    if os.path.isdir(STORAGE):
        for name in os.listdir(STORAGE):
            path = os.path.join(STORAGE, name)
            if os.path.isdir(path):
                videos += 1
                used += sum(e.stat().st_size for e in os.scandir(path) if e.is_file())
    return jsonify(ok=True, videos=videos, used_bytes=used, version=VERSION)


@app.post("/admin/update")
def update():
    """git pull qiladi. Yangi kod kuchga kirishi uchun manager keyin web app'ni reload qiladi."""
    given = request.headers.get("X-Node-Secret", "")
    if not SECRET or not hmac.compare_digest(given.encode(), SECRET.encode()):
        abort(403)
    result = git("pull", "--ff-only")
    ok = result.returncode == 0
    return jsonify(ok=ok, output=(result.stdout + result.stderr)[-1000:]), 200 if ok else 500


@app.get("/hls/<uid>/<name>")
def hls_file(uid, name):
    ext = os.path.splitext(name)[1].lower()
    if ext not in MIME or not uid.isalnum():
        abort(404)
    # send_from_directory path traversal'dan himoyalaydi va Range so'rovlarni qo'llaydi.
    resp = send_from_directory(
        os.path.join(STORAGE, uid), name, mimetype=MIME[ext], conditional=True
    )
    if ext == ".ts":
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    else:
        resp.headers["Cache-Control"] = "no-cache"
    return resp


PLAYER = """<!doctype html>
<html lang="uz">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Video</title>
<style>
  html, body { margin: 0; height: 100%; background: #000; }
  video { width: 100%; height: 100%; }
</style>
</head>
<body>
<video id="v" controls playsinline></video>
<script src="https://cdn.jsdelivr.net/npm/hls.js@1"></script>
<script>
  const src = {{ src|tojson }};
  const video = document.getElementById("v");
  if (window.Hls && Hls.isSupported()) {
    const hls = new Hls();
    hls.loadSource(src);
    hls.attachMedia(video);
  } else {
    video.src = src;  // Safari HLS'ni o'zi o'ynatadi
  }
</script>
</body>
</html>"""


@app.get("/watch/<uid>")
def watch(uid):
    if not uid.isalnum() or not os.path.isfile(os.path.join(STORAGE, uid, "index.m3u8")):
        abort(404)
    return render_template_string(PLAYER, src=f"/hls/{uid}/index.m3u8")


if __name__ == "__main__":
    app.run(port=5001, debug=True)
