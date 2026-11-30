"""Mic Flag image manager.

Serves two things on 127.0.0.1 only:
  /        the manager (upload, preview, reorder, delete, go live, slideshow)
  /screen  the kiosk page Chromium shows; it polls /api/state and swaps images
           in place, so changing the image never restarts Chromium.

Exposed to the tailnet with `tailscale serve`, never on the LAN.
"""
import io
import json
import os
import shutil
import threading
import time
from datetime import datetime

from flask import Flask, abort, jsonify, render_template, request, send_file
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.utils import secure_filename

HOME = os.path.expanduser("~")
IMAGE_DIR = os.environ.get("MICFLAG_IMAGES", os.path.join(HOME, "Public/flag/images"))
DATA_DIR = os.environ.get("MICFLAG_DATA", os.path.join(HOME, ".local/share/micflag"))
TRASH_DIR = os.path.join(DATA_DIR, "trash")
RENDER_DIR = os.path.join(DATA_DIR, "renders")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
SCREEN_W = int(os.environ.get("MICFLAG_SCREEN_W", "1280"))
SCREEN_H = int(os.environ.get("MICFLAG_SCREEN_H", "720"))
THUMB_W = 480
ALLOWED_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MIN_SLIDE_SECONDS = 5
MAX_SLIDE_SECONDS = 3600
MAX_PIXELS = int(os.environ.get("MICFLAG_MAX_PIXELS", "30000000"))  # 30 MP keeps decode memory sane on a Pi 3
Image.MAX_IMAGE_PIXELS = MAX_PIXELS * 2

for d in (IMAGE_DIR, DATA_DIR, TRASH_DIR, RENDER_DIR):
    os.makedirs(d, exist_ok=True)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 40 * 1024 * 1024
_lock = threading.RLock()


# ---------- image library ----------

def library_names():
    """Image files actually present in IMAGE_DIR. Every name the API accepts
    must be in this set, which rules out path traversal."""
    out = []
    for f in os.listdir(IMAGE_DIR):
        p = os.path.join(IMAGE_DIR, f)
        if os.path.isfile(p) and not f.startswith(".") and os.path.splitext(f)[1].lower() in ALLOWED_EXT:
            out.append(f)
    return out


def require_name(name):
    if not isinstance(name, str) or name not in library_names():
        abort(404, description="No such image")
    return name


# ---------- state ----------

def _default_state():
    return {"order": [], "live": None, "rotation": [], "slideshow": {"enabled": False, "seconds": 30}, "version": 0}


def load_state():
    with _lock:
        try:
            with open(STATE_FILE) as fh:
                st = json.load(fh)
        except (FileNotFoundError, ValueError):
            st = _default_state()
        for k, v in _default_state().items():
            st.setdefault(k, v)
        names = set(library_names())
        # keep saved order, drop vanished files, append new files (newest last)
        order = [n for n in st["order"] if n in names]
        extra = sorted(names - set(order), key=lambda n: os.path.getmtime(os.path.join(IMAGE_DIR, n)))
        order += extra
        st["order"] = order
        st["rotation"] = [n for n in st["rotation"] if n in names]
        # new files join the slideshow by default
        st["rotation"] += [n for n in extra if n not in st["rotation"]]
        if st["live"] not in names:
            st["live"] = order[0] if order else None
        return st


def save_state(st):
    with _lock:
        st["version"] = int(st.get("version", 0)) + 1
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(st, fh, indent=2)
        os.replace(tmp, STATE_FILE)


def on_air(st, now=None):
    """What the screen should show right now. Slideshow is computed from the
    clock, so the manager and the screen always agree without a timer thread."""
    ss = st["slideshow"]
    playlist = [n for n in st["order"] if n in st["rotation"]]
    if ss.get("enabled") and len(playlist) > 1:
        secs = max(MIN_SLIDE_SECONDS, int(ss.get("seconds", 30)))
        now = time.time() if now is None else now
        slot = int(now // secs)
        return playlist[slot % len(playlist)], secs - (now % secs)
    return st["live"], None


def public_state(st):
    live, remaining = on_air(st)
    items = []
    for n in st["order"]:
        p = os.path.join(IMAGE_DIR, n)
        stt = os.stat(p)
        items.append({
            "name": n,
            "bytes": stt.st_size,
            "mtime": int(stt.st_mtime),
            "in_rotation": n in st["rotation"],
            "rev": int(stt.st_mtime),
        })
    return {
        "items": items,
        "live": st["live"],
        "on_air": live,
        "on_air_rev": int(os.path.getmtime(os.path.join(IMAGE_DIR, live))) if live else None,
        "slideshow": st["slideshow"],
        "next_change_in": round(remaining, 1) if remaining is not None else None,
        "screen": {"w": SCREEN_W, "h": SCREEN_H},
        "version": st["version"],
    }


# ---------- renders (originals are never modified) ----------

_render_lock = threading.Lock()  # one decode at a time: the Pi 3 has 1 GB shared with Chromium


def _flatten(im):
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (0, 0, 0))
        bg.paste(im, mask=im.split()[-1])
        return bg
    return im.convert("RGB")


MIN_FREE_MB = int(os.environ.get("MICFLAG_MIN_FREE_MB", "150"))


class LowMemory(Exception):
    pass


def _mem_available_mb():
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def _check_memory(im):
    """The Pi's kernel has the memory cgroup off, so systemd can't cap us.
    Refuse a decode that would push MemAvailable under MIN_FREE_MB."""
    avail = _mem_available_mb()
    if avail is None:
        return
    need = im.size[0] * im.size[1] * 4 * 2 // (1024 * 1024) + 20
    if avail - need < MIN_FREE_MB:
        raise LowMemory("need ~%d MB, only %d MB available" % (need, avail))


def _render(name, kind):
    src = os.path.join(IMAGE_DIR, name)
    rev = int(os.path.getmtime(src))
    out = os.path.join(RENDER_DIR, "%s.%s.%d.jpg" % (name, kind, rev))
    if os.path.exists(out):
        return out
    if kind == "thumb":
        # thumbs come from the small screen render, never from the full original
        base = _render(name, "screen")
        with _render_lock, Image.open(base) as im:
            im.thumbnail((THUMB_W, int(THUMB_W * SCREEN_H / SCREEN_W)), Image.LANCZOS)
            tmp = out + ".tmp"
            im.save(tmp, "JPEG", quality=82, optimize=True)
            os.replace(tmp, out)
    else:
        with _render_lock, Image.open(src) as im:
            if im.format == "JPEG":
                im.draft("RGB", (SCREEN_W, SCREEN_H))  # decode JPEGs at reduced size
            _check_memory(im)
            orientation = im.getexif().get(0x0112, 1) if hasattr(im, "getexif") else 1
            # shrink first (reduce() is cheap), then flatten the small image
            im.thumbnail((SCREEN_W, SCREEN_H), Image.LANCZOS, reducing_gap=2.0)
            if orientation and orientation != 1:
                im = ImageOps.exif_transpose(im)
                im.thumbnail((SCREEN_W, SCREEN_H), Image.LANCZOS)
            im = _flatten(im)
            tmp = out + ".tmp"
            im.save(tmp, "JPEG", quality=90, optimize=True)
            os.replace(tmp, out)
    # drop stale renders of this file
    for f in os.listdir(RENDER_DIR):
        if f.startswith(name + "." + kind + ".") and os.path.join(RENDER_DIR, f) != out:
            try:
                os.remove(os.path.join(RENDER_DIR, f))
            except OSError:
                pass
    return out


def _unique_name(name):
    base, ext = os.path.splitext(name)
    taken = set(os.listdir(IMAGE_DIR)) | set(os.listdir(TRASH_DIR))
    cand, i = name, 2
    while cand in taken:
        cand = "%s-%d%s" % (base, i, ext)
        i += 1
    return cand


# ---------- CSRF-ish guard ----------

@app.before_request
def guard_writes():
    if request.method in ("POST", "PUT", "DELETE"):
        # Browsers can't send this header cross-site without CORS preflight,
        # which we never grant.
        if request.headers.get("X-MicFlag") != "1":
            abort(403)


def who():
    return request.headers.get("Tailscale-User-Login", "local")


def log(msg):
    app.logger.warning("%s %s", who(), msg)


# ---------- pages ----------

@app.route("/", methods=["GET"])
def manager():
    return render_template("manager.html", screen_w=SCREEN_W, screen_h=SCREEN_H, user=who())


@app.route("/screen", methods=["GET"])
def screen():
    return render_template("screen.html")


@app.route("/healthz", methods=["GET"])
def healthz():
    return "ok"


# ---------- images ----------

@app.route("/img/<kind>/<path:name>", methods=["GET"])
def image(kind, name):
    require_name(name)
    if kind == "original":
        return send_file(os.path.join(IMAGE_DIR, name), cache_timeout=0)
    if kind not in ("screen", "thumb"):
        abort(404)
    try:
        path = _render(name, kind)
    except LowMemory as e:
        app.logger.warning("render skipped for %s: %s", name, e)
        abort(503, description="Pi is low on memory; try again shortly")
    except (UnidentifiedImageError, OSError):
        abort(415)
    resp = send_file(path, mimetype="image/jpeg", cache_timeout=31536000)
    return resp


@app.route("/current-image", methods=["GET"])
def current_image():
    """Kept from the old app for scripts and curl."""
    name, _ = on_air(load_state())
    if not name:
        abort(404)
    return send_file(_render(name, "screen"), mimetype="image/jpeg", cache_timeout=0)


# ---------- API ----------

@app.route("/api/state", methods=["GET"])
def api_state():
    resp = jsonify(public_state(load_state()))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/upload", methods=["POST"])
def api_upload():
    files = request.files.getlist("files")
    if not files:
        return jsonify(error="No files received"), 400
    added, rejected = [], []
    with _lock:
        for f in files:
            raw_name = f.filename or ""
            name = secure_filename(raw_name)
            ext = os.path.splitext(name)[1].lower()
            if not name or ext not in ALLOWED_EXT:
                rejected.append({"name": raw_name, "why": "Only PNG, JPG, WebP or GIF"})
                continue
            data = f.read()
            try:
                with Image.open(io.BytesIO(data)) as probe:
                    probe.verify()
                with Image.open(io.BytesIO(data)) as probe:
                    w, h = probe.size
                if w * h > MAX_PIXELS:
                    raise ValueError("too large")
            except Exception:
                rejected.append({"name": raw_name, "why": "Not a readable image, or larger than %d MP" % (MAX_PIXELS // 1_000_000)})
                continue
            name = _unique_name(name)
            tmp = os.path.join(IMAGE_DIR, "." + name + ".part")
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, os.path.join(IMAGE_DIR, name))
            added.append(name)
        st = load_state()
        if request.form.get("go_live") == "1" and added:
            st["live"] = added[-1]
        save_state(st)
    for n in added:
        try:
            _render(n, "thumb")  # also builds the screen render
        except Exception as e:
            app.logger.warning("pre-render failed for %s: %s", n, e)
        log("uploaded %s" % n)
    return jsonify(added=added, rejected=rejected, state=public_state(load_state()))


@app.route("/api/live", methods=["POST"])
def api_live():
    name = require_name((request.get_json(silent=True) or {}).get("name"))
    with _lock:
        st = load_state()
        st["live"] = name
        st["slideshow"]["enabled"] = False
        save_state(st)
    log("live %s" % name)
    return jsonify(public_state(load_state()))


@app.route("/api/order", methods=["POST"])
def api_order():
    order = (request.get_json(silent=True) or {}).get("order")
    names = set(library_names())
    if not isinstance(order, list) or set(order) != names or len(order) != len(names):
        return jsonify(error="Order must list every image exactly once"), 400
    with _lock:
        st = load_state()
        st["order"] = order
        save_state(st)
    return jsonify(public_state(load_state()))


@app.route("/api/rotation", methods=["POST"])
def api_rotation():
    body = request.get_json(silent=True) or {}
    name = require_name(body.get("name"))
    with _lock:
        st = load_state()
        rot = [n for n in st["rotation"] if n != name]
        if body.get("include"):
            rot.append(name)
        st["rotation"] = rot
        save_state(st)
    return jsonify(public_state(load_state()))


@app.route("/api/slideshow", methods=["POST"])
def api_slideshow():
    body = request.get_json(silent=True) or {}
    try:
        secs = int(body.get("seconds", 30))
    except (TypeError, ValueError):
        return jsonify(error="Seconds must be a number"), 400
    secs = max(MIN_SLIDE_SECONDS, min(MAX_SLIDE_SECONDS, secs))
    with _lock:
        st = load_state()
        st["slideshow"] = {"enabled": bool(body.get("enabled")), "seconds": secs}
        save_state(st)
    log("slideshow %s" % st["slideshow"])
    return jsonify(public_state(load_state()))


@app.route("/api/delete", methods=["POST"])
def api_delete():
    """Moves the file to the trash folder; nothing is unlinked."""
    name = require_name((request.get_json(silent=True) or {}).get("name"))
    with _lock:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.move(os.path.join(IMAGE_DIR, name), os.path.join(TRASH_DIR, "%s__%s" % (stamp, name)))
        st = load_state()
        save_state(st)
    log("trashed %s" % name)
    return jsonify(public_state(load_state()))


@app.errorhandler(413)
def too_big(_e):
    return jsonify(error="Upload is over 40 MB"), 413


if __name__ == "__main__":
    from waitress import serve

    host = os.environ.get("MICFLAG_HOST", "127.0.0.1")
    port = int(os.environ.get("MICFLAG_PORT", "8090"))
    serve(app, host=host, port=port, threads=4)
