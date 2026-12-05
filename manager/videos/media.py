"""ffmpeg/ffprobe bilan ishlash — Django'siz, shuning uchun alohida worker ham ishlatadi.

Bosh server (videos.services) va tashqi worker (worker/worker.py) bir xil qoidalar bilan
videoni tekshiradi, kerak bo'lsa qayta kodlaydi va HLS segmentlarga bo'ladi.
"""
import json
import subprocess
from pathlib import Path


class ProcessError(Exception):
    pass


# Brauzerlar (hls.js) MPEG-TS ichida shularni o'ynata oladi; qolgani qayta kodlanadi.
VIDEO_OK = {"h264"}
PIX_OK = {"yuv420p", "yuvj420p"}
AUDIO_OK = {"aac", "mp3"}


def probe(src, ffprobe="ffprobe"):
    """ffprobe bilan birinchi video va audio oqim ma'lumotini qaytaradi."""
    cmd = [ffprobe, "-v", "error", "-show_streams", "-of", "json", src]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise ProcessError(f"ffprobe faylni o'qiy olmadi:\n{result.stderr[-1000:]}")
    streams = json.loads(result.stdout or "{}").get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video:
        raise ProcessError("Faylda video oqim topilmadi")
    return video, audio


def media_details(src, ffprobe="ffprobe"):
    """Video davomiyligi va Shorts tasnifi uchun o'lchamlarini tekshiradi."""
    command = [
        ffprobe,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        # Telefon videolari ko'pincha 1920x1080 + "90° burish" belgisi bilan saqlanadi:
        # belgini ham so'ramasak, tik video gorizontal bo'lib ko'rinadi.
        "stream=width,height,duration:stream_side_data=rotation:stream_tags=rotate:format=duration",
        "-of",
        "json",
        src,
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise ProcessError(f"ffprobe video ma'lumotlarini o'qiy olmadi:\n{result.stderr[-1000:]}")
    try:
        data = json.loads(result.stdout or "{}")
        stream = data["streams"][0]
        duration_value = data.get("format", {}).get("duration") or stream.get("duration")
        duration = float(duration_value)
        width, height = int(stream["width"]), int(stream["height"])
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise ProcessError("Video davomiyligi yoki o'lchamlarini aniqlab bo'lmadi") from exc
    if duration <= 0 or width <= 0 or height <= 0:
        raise ProcessError("Video davomiyligi yoki o'lchamlari yaroqsiz")
    rotation = _rotation(stream)
    if rotation in {90, 270}:
        width, height = height, width
    return duration, height > width


def _rotation(stream):
    """Telefon videolaridagi burilish belgisi (gradus). Nusxalashda u yo'qoladi."""
    for side in stream.get("side_data_list", []):
        if "rotation" in side:
            return int(float(side["rotation"])) % 360
    return int(float(stream.get("tags", {}).get("rotate", 0) or 0)) % 360


def codec_args(src, seconds, force=False, ffprobe="ffprobe"):
    """Har bir oqim uchun alohida qaror: mos bo'lsa nusxalaydi, bo'lmasa qayta kodlaydi.

    (ffmpeg argumentlari, tushuntirish matni) qaytaradi.
    """
    video, audio = probe(src, ffprobe)
    reasons = []

    why_video = None
    if force:
        why_video = "transcode belgilangan"
    elif video.get("codec_name") not in VIDEO_OK:
        why_video = f"video kodek {video.get('codec_name')}"
    elif video.get("pix_fmt") not in PIX_OK:
        why_video = f"piksel formati {video.get('pix_fmt')}"
    elif _rotation(video):
        why_video = f"video {_rotation(video)} gradusga burilgan"

    if why_video:
        reasons.append(why_video)
        args = [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-force_key_frames", f"expr:gte(t,n_forced*{seconds})",
        ]
    else:
        args = ["-c:v", "copy"]

    if audio:
        why_audio = None
        if force:
            why_audio = "" if why_video else "transcode belgilangan"
        elif audio.get("codec_name") not in AUDIO_OK:
            why_audio = f"audio kodek {audio.get('codec_name')}"
        if why_audio is not None:
            if why_audio:
                reasons.append(why_audio)
            args += ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
        else:
            args += ["-c:a", "copy"]

    note = f"Qayta kodlandi: {', '.join(reasons)}" if reasons else ""
    return args, note


def run_segments(src, out, seconds, codec, ffmpeg="ffmpeg"):
    """ffmpeg bilan [out] ga .ts segmentlar yozadi. [(fayl nomi, davomiylik, hajm), ...] qaytaradi."""
    out = Path(out)
    cmd = [
        ffmpeg, "-y", "-loglevel", "error", "-i", src,
        "-map", "0:v:0", "-map", "0:a:0?", *codec,
        "-f", "hls", "-hls_time", str(seconds), "-hls_playlist_type", "vod",
        "-hls_segment_filename", str(out / "seg_%05d.ts"), str(out / "local.m3u8"),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise ProcessError(f"ffmpeg xatosi:\n{result.stderr[-2000:]}")

    segments, duration = [], None
    for line in (out / "local.m3u8").read_text().splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            duration = float(line[8:].split(",")[0])
        elif line and not line.startswith("#") and duration is not None:
            segments.append((line, duration, (out / line).stat().st_size))
            duration = None
    if not segments:
        raise ProcessError("ffmpeg hech qanday segment chiqarmadi")
    return segments


def make_thumbnail(source, path, seek=None, ffmpeg="ffmpeg"):
    """Manbadan bitta kadr olib, [path] ga JPEG yozadi va uning baytlarini qaytaradi."""
    path = Path(path)
    result = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-i",
            source,
            # -ss kirishdan keyin: oldin qo'yilsa ffmpeg 8 mjpeg rang diapazoni xatosini beradi.
            *(["-ss", f"{seek:.2f}"] if seek else []),
            "-frames:v",
            "1",
            "-vf",
            "scale=640:640:force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-q:v",
            "3",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not path.is_file():
        raise ProcessError(f"Thumbnail yaratilmadi:\n{result.stderr[-1000:]}")
    content = path.read_bytes()
    if not content:
        raise ProcessError("Thumbnail fayli bo'sh chiqdi")
    return content
