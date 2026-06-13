import os
import re
import uuid
import json
import time
import shutil
import threading
from pathlib import Path
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse

from flask import Flask, render_template, request, jsonify, send_file, Response
import yt_dlp

app = Flask(__name__)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)
COOKIES_FILE = BASE_DIR / "cookies.txt"

# ---------------------------------------------------------------------------
# Thread-safe task store
# ---------------------------------------------------------------------------
tasks: dict = {}
tasks_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Bilibili quality labels (quality-id → human label)
# ---------------------------------------------------------------------------
BILIBILI_QUALITY_LABELS: dict[int, str] = {
    127: "8K Ultra HD (4320p)",
    126: "Dolby Vision (2160p)",
    125: "HDR Real (2160p)",
    120: "4K Ultra HD (2160p)",
    116: "1080P60 High Frame Rate",
    112: "1080P+ High Bandwidth",
    80:  "1080P High Definition",
    74:  "720P60 High Frame Rate",
    64:  "720P High Definition",
    32:  "480P Clear",
    16:  "360P Smooth",
}

# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------

_BILIBILI_HOSTS = frozenset([
    "bilibili.com",
    "www.bilibili.com",
    "m.bilibili.com",
    "b23.tv",
    "bili2233.cn",
])


def is_bilibili_url(url: str) -> bool:
    try:
        host = urlparse(url.strip()).netloc.lower()
        # Strip port if present
        host = host.split(":")[0]
        return host in _BILIBILI_HOSTS or host.endswith(".bilibili.com")
    except Exception:
        return False


def normalize_bilibili_url(url: str) -> str:
    """
    Normalise a Bilibili URL:
      - Ensure https scheme
      - Normalise hostname to www.bilibili.com (or keep b23.tv as-is)
      - Strip path trailing slash
      - Keep only the 'p' (part/episode) query parameter; discard tracking params
    """
    url = url.strip()

    # Short-link: keep as-is — yt-dlp follows the redirect itself
    parsed = urlparse(url)
    if "b23.tv" in parsed.netloc.lower():
        return url

    # Ensure scheme
    if not parsed.scheme:
        url = "https://" + url
        parsed = urlparse(url)

    # Normalise host to www.bilibili.com
    host = re.sub(r"^(www\.|m\.)", "", parsed.netloc.lower().split(":")[0])
    netloc = "www." + host

    # Keep only the 'p' query param (multi-part playlist index)
    params = parse_qs(parsed.query)
    clean: dict = {}
    if "p" in params:
        clean["p"] = params["p"][0]

    return urlunparse((
        "https",
        netloc,
        parsed.path.rstrip("/"),
        "",
        urlencode(clean),
        "",
    ))

# ---------------------------------------------------------------------------
# yt-dlp helpers
# ---------------------------------------------------------------------------

def _base_ydl_opts(extra: dict | None = None) -> dict:
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
    }
    if COOKIES_FILE.exists():
        opts["cookiefile"] = str(COOKIES_FILE)
    if extra:
        opts.update(extra)
    return opts


def _quality_num(format_id: str) -> int | None:
    """Extract the Bilibili quality number from a yt-dlp format_id."""
    try:
        return int(format_id.split("-")[0])
    except (ValueError, AttributeError):
        return None

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/info", methods=["POST"])
def api_info():
    """
    POST { "url": "..." }
    Returns video metadata + list of available formats.
    """
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()

    if not url:
        return jsonify({"error": "URL is required."}), 400
    if not is_bilibili_url(url):
        return jsonify({"error": "Only Bilibili URLs are supported (bilibili.com, b23.tv)."}), 400

    url = normalize_bilibili_url(url)

    try:
        opts = _base_ydl_opts({"skip_download": True})
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)

        # Build a deduplicated, sorted list of video formats
        formats = []
        seen_ids: set = set()

        for fmt in info.get("formats", []):
            fid = str(fmt.get("format_id", ""))
            vcodec = fmt.get("vcodec", "none")
            height = fmt.get("height")

            # Skip audio-only and unknown-height entries
            if vcodec == "none" or not height:
                continue
            if fid in seen_ids:
                continue
            seen_ids.add(fid)

            qnum = _quality_num(fid)
            label = BILIBILI_QUALITY_LABELS.get(qnum, f"{height}p")

            formats.append({
                "id": fid,
                "label": label,
                "height": height,
                "fps": fmt.get("fps"),
                "vcodec": vcodec,
                "acodec": fmt.get("acodec", "none"),
                "ext": fmt.get("ext", "mp4"),
                "filesize": fmt.get("filesize") or fmt.get("filesize_approx"),
            })

        # Sort highest quality first
        formats.sort(key=lambda x: (x["height"] or 0, x["fps"] or 0), reverse=True)

        return jsonify({
            "title": info.get("title") or "Unknown Title",
            "thumbnail": info.get("thumbnail") or "",
            "duration": info.get("duration"),
            "uploader": info.get("uploader") or "",
            "view_count": info.get("view_count"),
            "like_count": info.get("like_count"),
            "url": url,
            "formats": formats,
        })

    except yt_dlp.utils.DownloadError as exc:
        msg = re.sub(r"^ERROR:\s*", "", str(exc)).strip()
        return jsonify({"error": msg}), 400
    except Exception as exc:
        return jsonify({"error": f"Unexpected error: {exc}"}), 500


@app.route("/api/download", methods=["POST"])
def api_download():
    """
    POST { "url": "...", "format_id": "80" }
    Spawns a background download thread, returns { "task_id": "..." }.
    """
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    format_id = str(data.get("format_id") or "").strip()

    if not url or not format_id:
        return jsonify({"error": "url and format_id are required."}), 400

    task_id = str(uuid.uuid4())

    with tasks_lock:
        tasks[task_id] = {
            "status": "pending",
            "percent": 0.0,
            "speed": None,
            "eta": None,
            "downloaded": 0,
            "total": 0,
            "filepath": None,
            "filename": None,
            "error": None,
        }

    threading.Thread(
        target=_download_worker,
        args=(task_id, url, format_id),
        daemon=True,
    ).start()

    return jsonify({"task_id": task_id})


@app.route("/api/progress/<task_id>")
def api_progress(task_id: str):
    """
    Server-Sent Events stream reporting download progress.
    Closes automatically once status is 'done' or 'error'.
    """
    def generate():
        while True:
            with tasks_lock:
                task = tasks.get(task_id)

            if task is None:
                yield f"data: {json.dumps({'status': 'not_found'})}\n\n"
                return

            # Omit local filepath from client payload
            payload = {k: v for k, v in task.items() if k != "filepath"}
            yield f"data: {json.dumps(payload)}\n\n"

            if task["status"] in ("done", "error"):
                return

            time.sleep(0.4)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # Disable Nginx buffering
        },
    )


@app.route("/api/file/<task_id>")
def api_file(task_id: str):
    """Serve the downloaded file as an attachment."""
    with tasks_lock:
        task = tasks.get(task_id)

    if not task or task["status"] != "done":
        return jsonify({"error": "File not ready or task not found."}), 404

    filepath = task.get("filepath")
    if not filepath or not os.path.exists(filepath):
        return jsonify({"error": "File missing on disk."}), 404

    return send_file(
        filepath,
        as_attachment=True,
        download_name=task["filename"],
    )


@app.route("/api/cleanup/<task_id>", methods=["DELETE"])
def api_cleanup(task_id: str):
    """Delete the task and its downloaded files from disk."""
    with tasks_lock:
        task = tasks.pop(task_id, None)

    if task:
        task_dir = DOWNLOAD_DIR / task_id
        if task_dir.exists():
            shutil.rmtree(task_dir, ignore_errors=True)

    return jsonify({"ok": True})

# ---------------------------------------------------------------------------
# Background download worker
# ---------------------------------------------------------------------------

def _make_progress_hook(task_id: str):
    def hook(d: dict):
        with tasks_lock:
            if task_id not in tasks:
                return
            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes", 0)
                percent = (downloaded / total * 100.0) if total else 0.0
                tasks[task_id].update({
                    "status": "downloading",
                    "percent": round(percent, 1),
                    "speed": d.get("speed"),
                    "eta": d.get("eta"),
                    "downloaded": downloaded,
                    "total": total,
                })
            elif status == "finished":
                # yt-dlp fires "finished" for each stream before post-processing
                tasks[task_id]["status"] = "processing"
    return hook


def _download_worker(task_id: str, url: str, format_id: str):
    task_dir = DOWNLOAD_DIR / task_id
    task_dir.mkdir(parents=True, exist_ok=True)

    try:
        # Request the selected video quality + best available audio.
        # Fall-back chain ensures we always get *something*:
        #   1. exact format_id + best audio (DASH merge)
        #   2. best video at that format_id (combined stream)
        #   3. overall best available
        fmt_spec = (
            f"{format_id}+bestaudio"
            f"/bestvideo[format_id={format_id}]+bestaudio"
            f"/best"
        )

        opts = _base_ydl_opts({
            "format": fmt_spec,
            "outtmpl": str(task_dir / "%(title)s.%(ext)s"),
            "merge_output_format": "mp4",
            "progress_hooks": [_make_progress_hook(task_id)],
            "quiet": True,
            "no_warnings": True,
            # Embed thumbnail + metadata as bonus
            "writethumbnail": False,
            "postprocessors": [
                {
                    "key": "FFmpegVideoRemuxer",
                    "preferedformat": "mp4",
                }
            ],
        })

        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])

        # Find the output file (there should be exactly one)
        files = sorted(task_dir.iterdir())
        if not files:
            raise FileNotFoundError("Download produced no output file.")

        filepath = files[0]
        with tasks_lock:
            tasks[task_id].update({
                "status": "done",
                "percent": 100.0,
                "filepath": str(filepath),
                "filename": filepath.name,
            })

    except Exception as exc:
        error_msg = re.sub(r"^ERROR:\s*", "", str(exc)).strip()
        with tasks_lock:
            if task_id in tasks:
                tasks[task_id].update({
                    "status": "error",
                    "error": error_msg,
                })
        # Clean up partial files on failure
        shutil.rmtree(task_dir, ignore_errors=True)

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)
