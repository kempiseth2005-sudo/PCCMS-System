"""Clinic Admin area. Every query is scoped by g.user['clinic_id'] (row-level isolation)."""
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from .core import (CLAIM_TYPES, DOC_TYPES, STATUSES, audit, flash_t, get_db, get_setting, login_required, now, page_arg,
                   paginate, parse_amount, PHONE_RE, q, valid_date)
from .services import analytics, create_claim, make_batch, resubmit, update_claim
from .views_common import save_uploads

bp = Blueprint("clinic", __name__, url_prefix="/clinic")

CLINIC_NOTIF_TYPES = ("info_requested", "claim_approved", "claim_rejected", "payment_recorded")


@bp.before_request
@login_required("clinic_admin")
def _guard():
    pass


def cid():
    return g.user["clinic_id"]


@bp.route("/home")
def home():
    info = {k: get_setting(k) for k in ("history", "hotline", "address", "services", "policy")}
    partners = q("SELECT clinic_name, clinic_code, city_province FROM clinics WHERE status='active' ORDER BY clinic_name")
    year = request.args.get("year") or None
    return render_template("clinic/home.html", info=info, partners=partners, d=analytics(cid(), year), year=year)


# ------------------------------------------------------------ patient list
@bp.route("/patients")
def patients():
    a = request.args
    where, args = ["clinic_id=?"], [cid()]
    if a.get("status") in STATUSES:
        where.append("status=?"); args.append(a["status"])
    s = a.get("s", "").strip()
    if s:
        where.append("(patient_name LIKE ? OR claim_no LIKE ? OR CAST(id AS TEXT)=?)")
        args += ["%" + s + "%", "%" + s + "%", s]
    w = " AND ".join(where)
    pg = paginate(q(f"SELECT COUNT(*) n FROM claims WHERE {w}", args, one=True)["n"], page_arg())
    rows = q(f"SELECT * FROM claims WHERE {w} ORDER BY id DESC LIMIT ? OFFSET ?", (*args, pg["per_page"], pg["offset"]))
    return render_template("clinic/patients.html", rows=rows, pg=pg, args=a)


# ------------------------------------------------------------ create / edit (Draft only)
def _read_claim_form():
    f = {k: request.form.get(k, "").strip() for k in (
        "insured_name", "patient_name", "gender", "age", "diagnosis", "claim_type", "contact_number", "admit_date",
        "discharge_date", "amount", "remark")}
    errs = {}
    for k in ("insured_name", "patient_name", "diagnosis"):
        if not f[k] or len(f[k]) > 200:
            errs[k] = True
    if f["gender"] not in ("Female", "Male"):
        errs["gender"] = True
    if f["claim_type"] not in CLAIM_TYPES:
        errs["claim_type"] = True
    try:
        age = int(f["age"])
        if not 0 <= age <= 130:
            raise ValueError
        f["age"] = age
    except ValueError:
        errs["age"] = True
    try:
        f["amount_cents"] = parse_amount(f["amount"])
    except ValueError:
        errs["amount"] = True
    if not PHONE_RE.match(f["contact_number"]):
        errs["contact_number"] = True
    if not valid_date(f["admit_date"]):
        errs["admit_date"] = True
    if f["discharge_date"] and (not valid_date(f["discharge_date"]) or f["discharge_date"] < f["admit_date"]):
        errs["discharge_date"] = True
    f["remark"] = f["remark"][:1000] or None
    return f, errs


def _doc_type():
    dt = request.form.get("doc_type", "").strip()
    return dt if dt in DOC_TYPES else "Other"


@bp.route("/patients/new", methods=["GET", "POST"])
def claim_new():
    f, errs = {}, {}
    if request.method == "POST":
        f, errs = _read_claim_form()
        if errs:
            flash_t("invalid_field", "err")
        else:
            claim_id = create_claim(cid(), g.user, f)
            bad = save_uploads(claim_id, g.user["id"], request.files.getlist("files"), _doc_type())
            get_db().commit()
            flash_t("record_saved")
            if bad:
                flash_t("file_rejected", "err"); flash(("err", ", ".join(bad)))
            return redirect(url_for("clinic.patients"))
    return render_template("clinic/claim_form.html", f=f, errs=errs, edit=False, files=[], doc_types=DOC_TYPES)


@bp.route("/patients/<int:claim_id>/edit", methods=["GET", "POST"])
def claim_edit(claim_id):
    c = q("SELECT * FROM claims WHERE id=? AND clinic_id=?", (claim_id, cid()), one=True)
    if c is None:
        abort(404)
    if c["status"] != "Draft":
        flash_t("only_draft_edit", "err")
        return redirect(url_for("common.claim_detail", claim_id=claim_id))
    f, errs = dict(c), {}
    f["amount"] = "%.2f" % (c["amount_cents"] / 100)
    if request.method == "POST":
        f, errs = _read_claim_form()
        if errs:
            flash_t("invalid_field", "err")
        else:
            update_claim(claim_id, f)
            bad = save_uploads(claim_id, g.user["id"], request.files.getlist("files"), _doc_type(), supersede=True)
            get_db().commit()
            flash_t("record_saved")
            if bad:
                flash_t("file_rejected", "err"); flash(("err", ", ".join(bad)))
            return redirect(url_for("clinic.patients"))
    files = q("SELECT * FROM claim_files WHERE claim_id=? AND superseded_at IS NULL ORDER BY id", (claim_id,))
    return render_template("clinic/claim_form.html", f=f, errs=errs, edit=True, files=files, claim=c, doc_types=DOC_TYPES)


# ------------------------------------------------------------ submit documents (Draft -> Submitted)
@bp.route("/documents", methods=["GET", "POST"])
def documents():
    if request.method == "POST":
        ids = request.form.getlist("claim_id")
        signed = request.form.get("signed_by", "").strip()[:100] or g.user["username"]
        if not ids or not all(i.isdigit() for i in ids):
            flash_t("nothing_selected", "err")
        else:
            bid, err = make_batch(cid(), g.user, "document_submission", ids, signed)
            if err:
                flash_t(err, "err")
            else:
                flash_t("batch_created")
                return redirect(url_for("clinic.slip", batch_id=bid))
    s = request.args.get("s", "").strip()
    where, args = ["clinic_id=?", "status='Draft'"], [cid()]
    if s:
        where.append("(patient_name LIKE ? OR claim_no LIKE ?)")
        args += ["%" + s + "%"] * 2
    rows = q(f"""SELECT c.*, (SELECT COUNT(*) FROM claim_files f WHERE f.claim_id=c.id AND f.superseded_at IS NULL) n_files
                 FROM claims c WHERE {' AND '.join(where)} ORDER BY admit_date, id""", args)
    return render_template("clinic/batch_select.html", rows=rows, s=s, kind="document_submission")


@bp.route("/batches")
def batches():
    pg = paginate(q("SELECT COUNT(*) n FROM transmittal_batches WHERE clinic_id=?", (cid(),), one=True)["n"], page_arg())
    rows = q("SELECT * FROM transmittal_batches WHERE clinic_id=? ORDER BY id DESC LIMIT ? OFFSET ?", (cid(), pg["per_page"], pg["offset"]))
    return render_template("clinic/batches.html", rows=rows, pg=pg)


@bp.route("/batches/<int:batch_id>/slip")
def slip(batch_id):
    b = q("SELECT * FROM transmittal_batches WHERE id=? AND clinic_id=?", (batch_id, cid()), one=True)
    if b is None:
        abort(404)
    items = q("""SELECT c.*, bc.amount_cents AS slip_cents FROM batch_claims bc JOIN claims c ON c.id=bc.claim_id
                 WHERE bc.batch_id=? ORDER BY c.patient_name""", (batch_id,))
    clinic = q("SELECT * FROM clinics WHERE id=?", (cid(),), one=True)
    return render_template("clinic/slip.html", b=b, items=items, clinic=clinic)


# ------------------------------------------------------------ answer an information request
@bp.route("/claims/<int:claim_id>/resubmit", methods=["GET", "POST"])
def claim_resubmit(claim_id):
    c = q("SELECT * FROM claims WHERE id=? AND clinic_id=?", (claim_id, cid()), one=True)
    if c is None:
        abort(404)
    if c["status"] != "Info Required":
        flash_t("only_info_resubmit", "err")
        return redirect(url_for("common.claim_detail", claim_id=claim_id))
    info = q("""SELECT d.*, u.username FROM claim_decisions d LEFT JOIN users u ON u.id=d.decided_by
                WHERE d.claim_id=? AND d.action='request_info' ORDER BY d.id DESC LIMIT 1""", (claim_id,), one=True)
    files = q("SELECT * FROM claim_files WHERE claim_id=? ORDER BY superseded_at IS NOT NULL, doc_type, id", (claim_id,))
    if request.method == "POST":
        note = request.form.get("note", "").strip()[:1000]
        groups = []
        for i, dt in enumerate(DOC_TYPES):
            fl = [f for f in request.files.getlist("files_%d" % i) if f and f.filename]
            if fl:
                groups.append((dt, fl))
        if not groups and not note:
            flash_t("resubmit_need", "err")
        else:
            bad = []
            for dt, fl in groups:
                bad += save_uploads(claim_id, g.user["id"], fl, doc_type=dt, supersede=True)
            err = resubmit(claim_id, g.user, note)
            if err:
                flash_t(err, "err")
            else:
                get_db().commit()
                flash_t("resubmit_done")
                if bad:
                    flash_t("file_rejected", "err"); flash(("err", ", ".join(bad)))
                return redirect(url_for("common.claim_detail", claim_id=claim_id))
    return render_template("clinic/resubmit.html", c=c, files=files, info=info, doc_types=DOC_TYPES)


# ------------------------------------------------------------ payments received (read-only; recorded by the insurer)
@bp.route("/payments")
def payments():
    rows = q("""SELECT p.*, c.claim_no, c.patient_name, c.amount_cents, u.username AS recorder
                FROM payments p JOIN claims c ON c.id=p.claim_id LEFT JOIN users u ON u.id=p.recorded_by
                WHERE c.clinic_id=? ORDER BY p.id DESC LIMIT 200""", (cid(),))
    total = q("""SELECT COALESCE(SUM(p.amount_cents),0) s FROM payments p JOIN claims c ON c.id=p.claim_id
                WHERE c.clinic_id=?""", (cid(),), one=True)["s"]
    return render_template("clinic/payments.html", rows=rows, total_cents=total)


# ------------------------------------------------------------ clinic notifications
@bp.route("/notifications")
def notifications():
    a = request.args
    where, args = ["clinic_id=?", "audience='clinic'"], [cid()]
    if a.get("type") in CLINIC_NOTIF_TYPES:
        where.append("type=?"); args.append(a["type"])
    if a.get("unread"):
        where.append("is_read=0")
    w = " AND ".join(where)
    pg = paginate(q(f"SELECT COUNT(*) n FROM notifications WHERE {w}", args, one=True)["n"], page_arg())
    rows = q(f"SELECT * FROM notifications WHERE {w} ORDER BY id DESC LIMIT ? OFFSET ?", (*args, pg["per_page"], pg["offset"]))
    return render_template("clinic/notifications.html", rows=rows, pg=pg, args=a, types=CLINIC_NOTIF_TYPES)


@bp.route("/notifications/read", methods=["POST"])
def notifications_read():
    get_db().execute("UPDATE notifications SET is_read=1 WHERE is_read=0 AND audience='clinic' AND clinic_id=?", (cid(),))
    get_db().commit()
    return redirect(url_for("clinic.notifications"))


# ------------------------------------------------------------ analysis
@bp.route("/analysis")
def analysis():
    """Data Analysis now lives on the dashboard; keep the old URL working."""
    return redirect(url_for("clinic.home", year=request.args.get("year") or None))
