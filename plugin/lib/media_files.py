"""Что плагин знает о файле на диске: список папки, тип, хеш, параметры ffprobe и отпечаток кадров.

Отпечаток и параметры считаются так же, как в CLI `assets` (mag-dam, apps/cli/src/{fingerprint,transfer}.ts):
иначе копии одного ролика, загруженные разными путями, не находили бы друг друга."""
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import shutil
import stat
import subprocess

from hub import Refused

MATCH_MAX_MS = 5 * 60_000
FINGERPRINT_MAX_MS = 4 * 3600 * 1000
BLOCK = 1 << 20  # части передачи всегда кратны мебибайту
TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/x-m4v", ".mov": "video/quicktime", ".webm": "video/webm", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav", ".aac": "audio/aac", ".ogg": "audio/ogg", ".flac": "audio/flac",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif", ".heic": "image/heic", ".avif": "image/avif",
    ".svg": "image/svg+xml", ".pdf": "application/pdf", ".vtt": "text/vtt", ".srt": "application/x-subrip", ".txt": "text/plain", ".md": "text/markdown",
    ".json": "application/json", ".csv": "text/csv",
}


def mime_of(path):
    return TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def kind_of(mime):
    head = mime.split("/")[0]
    return head if head in ("video", "audio", "image") else "document"


def absolute(raw):
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise Refused(f"{raw}: нужен полный путь.")
    return path


def hidden(path):
    """Скрытое: имя с точки. В Windows ещё отметка «скрытый» (Thumbs.db) и junction — ссылка на папку, которую os.walk до 3.12 обходит."""
    if path.name.startswith(".") or os.name != "nt":
        return path.name.startswith(".")
    try:
        s = path.lstat()
        return bool(s.st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN) or s.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    except OSError:
        return False


def walk(raw, missed=None):
    """Обычные файлы папки без скрытых и без ссылок наружу; имя для показа — путь внутри выбранной папки.
    В missed попадают подпапки, которые не удалось прочитать."""
    root = absolute(raw)
    if root.is_file():
        return [(root, root.name)]
    if not root.is_dir():
        raise Refused(f"{raw}: нет такого файла или папки.")
    out = []
    for folder, folders, names in os.walk(root, followlinks=False, onerror=lambda e: missed is not None and missed.append(str(e.filename))):
        folders[:] = sorted(d for d in folders if not hidden(Path(folder) / d))
        for name in sorted(names):
            path = Path(folder) / name
            if not hidden(path) and path.is_file() and not path.is_symlink():
                out.append((path, path.relative_to(root.parent).as_posix()))
    return out


def sha256(path, tick=None, blocks=None):
    """blocks получает суммы кусков по BLOCK: по ним передача сверяет каждую часть с тем, на что согласился человек."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(BLOCK):
            digest.update(chunk)
            if blocks is not None:
                blocks.append(block_sum(chunk))
            if tick:
                tick(len(chunk))
    return digest.hexdigest()


def block_sum(chunk):
    return hashlib.sha256(chunk).hexdigest()[:32]


def run(args, timeout=None):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # без окна консоли на каждый файл в Windows


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def probe(path):
    if not shutil.which("ffprobe"):
        return None
    out = run(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", "-i", f"file:{path}"])
    if out.returncode:
        return None
    data = json.loads(out.stdout)
    fmt, streams = data.get("format") or {}, data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic") != 1), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    width, height, fps = (video or {}).get("width"), (video or {}).get("height"), None
    if video:
        turn = next((d["rotation"] for d in video.get("side_data_list") or [] if "rotation" in d), (video.get("tags") or {}).get("rotate", 0))
        if width and height and abs(number(turn)) % 180 == 90:
            width, height = height, width
        num, _, den = str(video.get("avg_frame_rate", "0/1")).partition("/")
        fps = round(number(num) / number(den), 2) if number(num) and number(den) else None
    seconds = number(fmt.get("duration"))
    if not seconds and str(fmt.get("format_name", "")).startswith("matroska") and shutil.which("ffmpeg"):
        # Запись экрана в браузере не хранит длительность в заголовке: считаем её проходом без декодирования.
        done = run(["ffmpeg", "-v", "quiet", "-nostats", "-i", f"file:{path}", "-map", "0", "-c", "copy", "-f", "null", "-progress", "pipe:1", "-"])
        times = [line[12:] for line in done.stdout.decode().splitlines() if line.startswith("out_time_us=")]
        seconds = number(times[-1]) / 1e6 if times and not done.returncode else 0
    return {
        "duration_ms": round(seconds * 1000) or None, "width": width, "height": height,
        "orientation": None if not (width and height) else "landscape" if width > height else "portrait" if width < height else "square",
        "fps": fps, "video_codec": (video or {}).get("codec_name"), "audio_codec": (audio or {}).get("codec_name"),
        "has_audio": bool(audio), "container": fmt.get("format_name"),
    }


def fingerprint(path, duration_ms):
    """64 бита на секунду: кадр 9×8 в сером, бит на пару соседних точек."""
    if not shutil.which("ffmpeg") or not duration_ms or duration_ms > FINGERPRINT_MAX_MS:
        return None
    out = run(["ffmpeg", "-v", "error", "-nostdin", "-i", f"file:{path}", "-an", "-vf", "fps=1,scale=9:8:flags=area,format=gray", "-f", "rawvideo", "-"])
    if out.returncode:
        return None
    raw, hashes = out.stdout, []
    for frame in range(0, len(raw) - 71, 72):
        bits = 0
        for y in range(0, 72, 9):
            for x in range(8):
                bits = bits << 1 | (raw[frame + y + x] < raw[frame + y + x + 1])
        hashes.append(f"{bits:016x}")
    return {"duration_ms": duration_ms, "hashes": "".join(hashes)} if hashes else None
