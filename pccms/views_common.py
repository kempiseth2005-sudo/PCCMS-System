"""Routes shared by both roles: language, claim detail, tracking JSON, file download. Clinic isolation enforced here."""
import io
import os
import secrets
import zipfile
from pathlib import Path

from flask import Blueprint, abort, current_app, g, jsonify, redirect, request, render_template, send_file, session, url_for
from werkzeug.utils import secure_filename

from .core import ALLOWED_EXT, audit, fdatetime, get_db, login_required, now, q

bp = Blueprint("common", __name__)


@bp.route("/lang/<code>")
def set_lang(code):
    if code in ("en", "km"):
        session["lang"] = code
    nxt = request.args.get("next", "/")
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")


def get_claim_or_404(claim_id):
    """Fetch a claim the current user may see (officer: any; clinic: own clinic only)."""
    c = q("""SELECT c.*, cl.clinic_name, cl.clinic_code FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE c.id=?""", (claim_id,), one=True)
    if c is None or (g.user["role"] == "clinic_admin" and c["clinic_id"] != g.user["clinic_id"]):
        abort(404)
    return c


@bp.route("/claims/<int:claim_id>")
@login_required()
def claim_detail(claim_id):
    c = get_claim_or_404(claim_id)
    files = q("SELECT * FROM claim_files WHERE claim_id=? ORDER BY id", (claim_id,))
    track = q("""SELECT ct.*, u.username, b.batch_no FROM claim_trackings ct LEFT JOIN users u ON u.id=ct.action_by_user_id
                 LEFT JOIN transmittal_batches b ON b.id=ct.transmittal_batch_id WHERE ct.claim_id=? ORDER BY ct.id""", (claim_id,))
    return render_template("claim_detail.html", c=c, files=files, track=track)


@bp.route("/claims/<int:claim_id>/tracking")
@login_required()
def tracking_json(claim_id):
    c = get_claim_or_404(claim_id)
    rows = q("SELECT status, action_date, note FROM claim_trackings WHERE claim_id=? ORDER BY id", (claim_id,))
    created = next((r["action_date"] for r in rows if r["note"] == "created"), c["created_at"])
    edited = [r["action_date"] for r in rows if r["note"] == "edited"]
    sent = next((r["action_date"] for r in rows if r["status"] == "Outstanding"), None)
    paid = next((r["action_date"] for r in rows if r["status"] == "Paid"), None)
    return jsonify(status=c["status"], claim_no=c["claim_no"], patient=c["patient_name"],
                   created=fdatetime(created), last_edited=fdatetime(edited[-1]) if edited else fdatetime(created),
                   sent=fdatetime(sent) if sent else None, paid=fdatetime(paid) if paid else None)


@bp.route("/files/<int:file_id>")
@login_required()
def download_file(file_id):
    f = q("SELECT * FROM claim_files WHERE id=?", (file_id,), one=True)
    if f is None:
        abort(404)
    get_claim_or_404(f["claim_id"])
    path = Path(current_app.config["UPLOAD_DIR"]) / f["stored_name"]
    if not path.is_file():
        abort(404)
    audit("file.download", "claim", f["claim_id"], f["original_name"])
    get_db().commit()
    return send_file(path, as_attachment=True, download_name=f["original_name"])


@bp.route("/claims/<int:claim_id>/files.zip")
@login_required()
def download_zip(claim_id):
    c = get_claim_or_404(claim_id)
    files = q("SELECT * FROM claim_files WHERE claim_id=?", (claim_id,))
    if not files:
        abort(404)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for i, f in enumerate(files, 1):
            p = Path(current_app.config["UPLOAD_DIR"]) / f["stored_name"]
            if p.is_file():
                z.write(p, "%02d_%s" % (i, secure_filename(f["original_name"]) or "file"))
    buf.seek(0)
    audit("file.zip", "claim", claim_id)
    get_db().commit()
    return send_file(buf, as_attachment=True, download_name="%s_files.zip" % c["claim_no"], mimetype="application/zip")


def save_uploads(claim_id, user_id, files):
    """Store uploaded files with random names. Returns list of rejected original names."""
    rejected = []
    for f in files:
        if not f or not f.filename:
            continue
        name = f.filename
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        data = f.read()
        head = data[:8]
        ok_magic = {"pdf": head.startswith(b"%PDF"), "png": head.startswith(b"\x89PNG"), "jpg": head[:3] == b"\xff\xd8\xff",
                    "jpeg": head[:3] == b"\xff\xd8\xff", "docx": head[:2] == b"PK", "xlsx": head[:2] == b"PK"}.get(ext, False)
        if ext not in ALLOWED_EXT or not ok_magic or not data or len(data) > current_app.config["MAX_FILE_BYTES"]:
            rejected.append(name)
            continue
        stored = secrets.token_hex(16) + "." + ext
        Path(current_app.config["UPLOAD_DIR"], stored).write_bytes(data)
        get_db().execute("INSERT INTO claim_files(claim_id,original_name,stored_name,size_bytes,uploaded_by,uploaded_at) VALUES (?,?,?,?,?,?)",
                         (claim_id, secure_filename(name) or "file." + ext, stored, len(data), user_id, now()))
    return rejected
