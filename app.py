import mimetypes
import os
import re
import shutil
from flask import Flask, request, jsonify, render_template, send_from_directory

app = Flask(__name__)
UPLOAD_FOLDER = os.path.abspath("uploads")
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
# Folder uploads can contain thousands of parts; lift Werkzeug's default limits
app.config["MAX_FORM_PARTS"] = 100_000
app.config["MAX_FORM_MEMORY_SIZE"] = None

os.makedirs(UPLOAD_FOLDER, exist_ok=True)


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
            nodes.append({"name": e.name, "type": "dir", "children": build_tree(e.path)})
        else:
            nodes.append({"name": e.name, "type": "file", "size": e.stat().st_size})
    return nodes


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/tree")
def tree():
    return jsonify(build_tree(UPLOAD_FOLDER))


@app.route("/api/upload", methods=["POST"])
def upload():
    files = request.files.getlist("files")
    paths = request.form.getlist("paths")
    if not files:
        return jsonify(error="No files received."), 400

    dest_dir = request.form.get("dest", "")  # folder to save into, relative to root
    saved, skipped = 0, []
    for i, f in enumerate(files):
        rel = paths[i] if i < len(paths) else f.filename
        dest = clean_path(f"{dest_dir}/{rel}")
        if not dest:
            skipped.append(rel)
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        f.save(dest)
        saved += 1
    return jsonify(saved=saved, skipped=skipped)


@app.route("/api/mkdir", methods=["POST"])
def mkdir():
    path = clean_path((request.get_json(silent=True) or {}).get("path", ""))
    if not path:
        return jsonify(error="Enter a valid folder name."), 400
    os.makedirs(path, exist_ok=True)
    return jsonify(ok=True)


@app.route("/api/delete", methods=["POST"])
def delete():
    path = clean_path((request.get_json(silent=True) or {}).get("path", ""))  # root is rejected here
    if not path or not os.path.lexists(path):
        return jsonify(error="That item no longer exists."), 404
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.remove(path)
    return jsonify(ok=True)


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


@app.route("/download/<path:filepath>")
def download(filepath):
    return send_from_directory(UPLOAD_FOLDER, filepath, as_attachment=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)  # 0.0.0.0 makes it accessible over LAN