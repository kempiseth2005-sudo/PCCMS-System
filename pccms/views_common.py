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
    files = q("SELECT * FROM claim_files WHERE claim_id=? ORDER BY superseded_at IS NOT NULL, doc_type, id", (claim_id,))
    track = q("""SELECT ct.*, u.username, b.batch_no FROM claim_trackings ct LEFT JOIN users u ON u.id=ct.action_by_user_id
                 LEFT JOIN transmittal_batches b ON b.id=ct.transmittal_batch_id WHERE ct.claim_id=? ORDER BY ct.id""", (claim_id,))
    decisions = q("""SELECT d.*, u.username FROM claim_decisions d LEFT JOIN users u ON u.id=d.decided_by WHERE d.claim_id=? ORDER BY d.id""", (claim_id,))
    payments = q("SELECT * FROM payments WHERE claim_id=? ORDER BY id", (claim_id,))
    return render_template("claim_detail.html", c=c, files=files, track=track, decisions=decisions, payments=payments)


@bp.route("/claims/<int:claim_id>/tracking")
@login_required()
def tracking_json(claim_id):
    c = get_claim_or_404(claim_id)
    rows = q("""SELECT ct.status s, ct.action_date w, ct.note n, u.username u FROM claim_trackings ct
                LEFT JOIN users u ON u.id=ct.action_by_user_id WHERE ct.claim_id=? ORDER BY ct.id""", (claim_id,))
    return jsonify(status=c["status"], claim_no=c["claim_no"], patient=c["patient_name"],
                   events=[dict(r, w=fdatetime(r["w"])) for r in rows])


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


def save_uploads(claim_id, user_id, files, doc_type="Other", supersede=False):
    """Store uploaded files with random names. Returns list of rejected original names.

    When supersede is set, uploading a file of a type marks previous current files of the
    same type as superseded (replacement is traceable in the claim history).
    """
    rejected = []
    new_ids = []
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
        cur = get_db().execute("INSERT INTO claim_files(claim_id,original_name,stored_name,size_bytes,doc_type,uploaded_by,uploaded_at) VALUES (?,?,?,?,?,?,?)",
                               (claim_id, secure_filename(name) or "file." + ext, stored, len(data), doc_type, user_id, now()))
        new_ids.append(cur.lastrowid)
    if supersede and new_ids:
        marks = ",".join("?" * len(new_ids))
        get_db().execute(f"UPDATE claim_files SET superseded_at=? WHERE claim_id=? AND doc_type=? AND superseded_at IS NULL AND id NOT IN ({marks})",
                         (now(), claim_id, doc_type, *new_ids))
    return rejected
