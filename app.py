import hashlib
import mimetypes
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from flask import Flask, request, jsonify, render_template, send_file, send_from_directory

app = Flask(__name__)
UPLOAD_FOLDER = os.path.abspath("uploads")
THUMB_FOLDER = os.path.abspath("thumbs")  # outside uploads/ so it never shows in the tree
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
# Folder uploads can contain thousands of parts; lift Werkzeug's default limits
app.config["MAX_FORM_PARTS"] = 100_000
app.config["MAX_FORM_MEMORY_SIZE"] = None

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(THUMB_FOLDER, exist_ok=True)


def clean_path(raw):
    """Turn a client-supplied relative path into a safe path inside UPLOAD_FOLDER."""
    raw = re.sub(r"[\x00-\x1f]", "", raw or "").replace("\\", "/")
    parts = [p.strip() for p in raw.split("/") if p.strip() not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    full = os.path.abspath(os.path.join(UPLOAD_FOLDER, *parts))
    if not full.startswith(UPLOAD_FOLDER + os.sep):
        return None
    return full


def build_tree(base):
    nodes = []
    with os.scandir(base) as it:
        entries = sorted(it, key=lambda e: (not e.is_dir(), e.name.lower()))
    for e in entries:
        if e.is_dir():
            nodes.append({"name": e.name, "type": "dir", "mtime": int(e.stat().st_mtime), "children": build_tree(e.path)})
        else:
            st = e.stat()
            nodes.append({"name": e.name, "type": "file", "size": st.st_size, "mtime": int(st.st_mtime)})
    return nodes


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/tree")
def tree():
    return jsonify(build_tree(UPLOAD_FOLDER))


def unique_path(full):
    """report.pdf -> report (1).pdf, report (2).pdf, ..."""
    base, ext = os.path.splitext(full)
    n = 1
    while os.path.exists(f"{base} ({n}){ext}"):
        n += 1
    return f"{base} ({n}){ext}"


@app.route("/api/upload", methods=["POST"])
def upload():
    files = request.files.getlist("files")
    paths = request.form.getlist("paths")
    dest_dir = request.form.get("dest", "")  # folder to save into, relative to root
    mode = request.form.get("conflict", "replace")  # replace | rename | skip
    if not files:
        return jsonify(error="No files received."), 400

    results = []
    for i, f in enumerate(files):
        rel = paths[i] if i < len(paths) else f.filename
        dest = clean_path(f"{dest_dir}/{rel}")
        if not dest:
            results.append({"path": rel, "status": "invalid", "error": "Invalid file path."})
            continue
        if os.path.isdir(dest):
            results.append({"path": rel, "status": "invalid", "error": "A folder with this name already exists."})
            continue
        if os.path.exists(dest):
            if mode == "skip":
                results.append({"path": rel, "status": "skipped"})
                continue
            if mode == "rename":
                dest = unique_path(dest)
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            f.save(dest)
        except OSError:
            results.append({"path": rel, "status": "error", "error": "Could not save this file."})
            continue
        results.append({"path": rel, "status": "saved", "as": os.path.basename(dest)})
    return jsonify(results=results)


@app.route("/api/zip", methods=["POST"])
def zip_download():
    """Zip one or more files/folders. Written to a temp file on disk, so memory stays low."""
    items = [p for p in (clean_path(x) for x in request.form.getlist("p")) if p and os.path.lexists(p)]
    items = [p for p in items if not any(o != p and p.startswith(o + os.sep) for o in items)]
    if not items:
        return jsonify(error="Nothing to download."), 404
    tmp = tempfile.TemporaryFile()
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for item in items:
            parent = os.path.dirname(item)
            if os.path.isdir(item):
                for root, dirs, fs in os.walk(item):
                    rel_root = os.path.relpath(root, parent)
                    if not dirs and not fs:
                        z.writestr(rel_root.replace(os.sep, "/") + "/", "")  # keep empty folders
                    for name in fs:
                        z.write(os.path.join(root, name), os.path.join(rel_root, name))
            else:
                z.write(item, os.path.basename(item))
    tmp.seek(0)
    name = (os.path.basename(items[0]) if len(items) == 1 else "download") + ".zip"
    return send_file(tmp, mimetype="application/zip", as_attachment=True, download_name=name)


@app.route("/api/mkdir", methods=["POST"])
def mkdir():
    path = clean_path((request.get_json(silent=True) or {}).get("path", ""))
    if not path:
        return jsonify(error="Enter a valid folder name."), 400
    os.makedirs(path, exist_ok=True)
    return jsonify(ok=True)


@app.route("/api/delete", methods=["POST"])
def delete():
    data = request.get_json(silent=True) or {}
    deleted = 0
    for raw in data.get("paths") or [data.get("path", "")]:
        path = clean_path(raw)  # the root folder is rejected here
        if not path or not os.path.lexists(path):
            continue
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
        deleted += 1
    if not deleted:
        return jsonify(error="That item no longer exists."), 404
    return jsonify(ok=True, deleted=deleted)


@app.route("/view/<path:filepath>")
def view(filepath):
    """Serve a file inline for the preview dialog."""
    mt = mimetypes.guess_type(filepath)[0] or "application/octet-stream"
    # Never let uploaded markup run as a page on this origin
    if mt in ("text/html", "application/xhtml+xml", "text/xml", "application/xml", "text/javascript"):
        mt = "text/plain"
    resp = send_from_directory(UPLOAD_FOLDER, filepath, mimetype=mt, as_attachment=False)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if mt != "application/pdf":
        resp.headers["Content-Security-Policy"] = "sandbox"
    return resp


VIDEO_EXT = {"mp4", "webm", "mov", "m4v", "ogv"}


def _ext(path):
    name = os.path.basename(path)
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _image_thumb(src, dst):
    try:
        from PIL import Image, ImageOps  # pip install pillow
    except ImportError:
        return False
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        im.thumbnail((360, 360))
        im.convert("RGB").save(dst, "JPEG", quality=80)
    return True


def _pdf_thumb(src, dst):
    try:
        import fitz  # pip install pymupdf
    except ImportError:
        return False
    with fitz.open(src) as doc:
        if doc.needs_pass or doc.page_count == 0:
            return False
        page = doc[0]
        zoom = 360 / max(page.rect.width, page.rect.height, 1)
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        with open(dst, "wb") as f:
            f.write(pix.tobytes("jpeg"))
    return True


def _video_thumb(src, dst):
    ff = shutil.which("ffmpeg")  # needs ffmpeg installed on the server
    if not ff:
        return False
    for seek in ("1", "0"):  # very short clips have no frame at 1 s
        subprocess.run(
            [ff, "-y", "-loglevel", "error", "-ss", seek, "-i", src, "-frames:v", "1",
             "-vf", "scale=360:360:force_original_aspect_ratio=decrease", dst],
            capture_output=True, timeout=20, check=False,
        )
        if os.path.exists(dst) and os.path.getsize(dst) > 0:
            return True
    return False


@app.route("/thumb/<path:filepath>")
def thumb(filepath):
    """Small cached JPEG for the grid view: images, the first page of a PDF, a frame from a video.
    If a thumbnail can't be made, images fall back to the original and everything else returns 404
    (the page then shows a file-type icon instead)."""
    full = clean_path(filepath)
    if not full or not os.path.isfile(full):
        return jsonify(error="Not found."), 404
    ext = _ext(full)
    st = os.stat(full)
    key = hashlib.sha1(f"{full}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()
    out = os.path.join(THUMB_FOLDER, key + ".jpg")
    if not os.path.exists(out):
        tmp = os.path.join(THUMB_FOLDER, key + ".tmp.jpg")  # written aside so a half-made file is never served
        try:
            if ext == "pdf":
                ok = _pdf_thumb(full, tmp)
            elif ext in VIDEO_EXT:
                ok = _video_thumb(full, tmp)
            else:
                ok = _image_thumb(full, tmp)
        except Exception:
            ok = False
        if ok and os.path.exists(tmp):
            os.replace(tmp, out)
        else:
            if os.path.exists(tmp):
                os.remove(tmp)
            if ext == "pdf" or ext in VIDEO_EXT:
                return jsonify(error="No preview."), 404
            return view(filepath)  # images Pillow can't decode (e.g. SVG): serve the original
    return send_file(out, mimetype="image/jpeg", max_age=86400)


@app.route("/api/archive/<path:filepath>")
def archive(filepath):
    """List what is inside a .zip / .tar / .tar.gz / .tar.bz2 / .tar.xz (names and sizes only, nothing is extracted)."""
    full = clean_path(filepath)
    if not full or not os.path.isfile(full):
        return jsonify(error="Not found."), 404
    LIST_MAX, COUNT_MAX = 2000, 50000
    entries, total, truncated = [], 0, False
    try:
        if zipfile.is_zipfile(full):
            with zipfile.ZipFile(full) as z:
                infos = z.infolist()
                total = len(infos)
                entries = [{"name": i.filename, "size": i.file_size, "dir": i.is_dir()} for i in infos[:LIST_MAX]]
        elif tarfile.is_tarfile(full):
            with tarfile.open(full, "r:*") as t:
                for m in t:
                    total += 1
                    if total <= LIST_MAX:
                        entries.append({"name": m.name, "size": m.size, "dir": m.isdir()})
                    if total >= COUNT_MAX:
                        truncated = True
                        break
        else:
            return jsonify(error="This is not a readable archive."), 400
    except Exception:
        return jsonify(error="Could not read this archive."), 400
    return jsonify(entries=entries, total=total, truncated=truncated)


@app.route("/download/<path:filepath>")
def download(filepath):
    return send_from_directory(UPLOAD_FOLDER, filepath, as_attachment=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)  # debug=True starts a 2nd reloader process (double memory)