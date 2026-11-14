"""Clinic Admin area. Every query is scoped by g.user['clinic_id'] (row-level isolation)."""
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from .core import (CLAIM_TYPES, STATUSES, audit, flash_t, get_db, get_setting, login_required, now, page_arg, paginate, parse_amount,
                   PHONE_RE, q, valid_date)
from .services import analytics, create_claim, make_batch, update_claim
from .views_common import save_uploads

bp = Blueprint("clinic", __name__, url_prefix="/clinic")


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
    summary = analytics(cid())
    return render_template("clinic/home.html", info=info, partners=partners, s=summary)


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


# ------------------------------------------------------------ create / edit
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


@bp.route("/patients/new", methods=["GET", "POST"])
def claim_new():
    f, errs = {}, {}
    if request.method == "POST":
        f, errs = _read_claim_form()
        if errs:
            flash_t("invalid_field", "err")
        else:
            claim_id = create_claim(cid(), g.user, f)
            bad = save_uploads(claim_id, g.user["id"], request.files.getlist("files"))
            get_db().commit()
            flash_t("record_saved")
            if bad:
                flash_t("file_rejected", "err"); flash(("err", ", ".join(bad)))
            return redirect(url_for("clinic.patients"))
    return render_template("clinic/claim_form.html", f=f, errs=errs, edit=False, files=[])


@bp.route("/patients/<int:claim_id>/edit", methods=["GET", "POST"])
def claim_edit(claim_id):
    c = q("SELECT * FROM claims WHERE id=? AND clinic_id=?", (claim_id, cid()), one=True)
    if c is None:
        abort(404)
    if c["status"] != "Pending":
        flash_t("only_pending_edit", "err")
        return redirect(url_for("common.claim_detail", claim_id=claim_id))
    f, errs = dict(c), {}
    f["amount"] = "%.2f" % (c["amount_cents"] / 100)
    if request.method == "POST":
        f, errs = _read_claim_form()
        if errs:
            flash_t("invalid_field", "err")
        else:
            update_claim(claim_id, f)
            bad = save_uploads(claim_id, g.user["id"], request.files.getlist("files"))
            get_db().commit()
            flash_t("record_saved")
            if bad:
                flash_t("file_rejected", "err"); flash(("err", ", ".join(bad)))
            return redirect(url_for("clinic.patients"))
    files = q("SELECT * FROM claim_files WHERE claim_id=?", (claim_id,))
    return render_template("clinic/claim_form.html", f=f, errs=errs, edit=True, files=files, claim=c)


# ------------------------------------------------------------ batches
def _batch_page(kind):
    status = "Pending" if kind == "document_submission" else "Outstanding"
    s = request.args.get("s", "").strip()
    where, args = ["clinic_id=?", "status=?"], [cid(), status]
    if s:
        where.append("(patient_name LIKE ? OR claim_no LIKE ?)")
        args += ["%" + s + "%"] * 2
    rows = q(f"SELECT * FROM claims WHERE {' AND '.join(where)} ORDER BY admit_date, id", args)
    return rows, s


def _batch_post(kind):
    ids = request.form.getlist("claim_id")
    signed = request.form.get("signed_by", "").strip()[:100] or g.user["username"]
    if not ids or not all(i.isdigit() for i in ids):
        flash_t("nothing_selected", "err")
        return None
    bid = make_batch(cid(), g.user, kind, ids, signed)
    if bid is None:
        flash_t("batch_conflict", "err")
        return None
    flash_t("batch_created")
    return redirect(url_for("clinic.slip", batch_id=bid))


@bp.route("/documents", methods=["GET", "POST"])
def documents():
    if request.method == "POST":
        r = _batch_post("document_submission")
        if r:
            return r
    rows, s = _batch_page("document_submission")
    return render_template("clinic/batch_select.html", rows=rows, s=s, kind="document_submission")


@bp.route("/payments", methods=["GET", "POST"])
def payments():
    if request.method == "POST":
        r = _batch_post("payment_settlement")
        if r:
            return r
    rows, s = _batch_page("payment_settlement")
    return render_template("clinic/batch_select.html", rows=rows, s=s, kind="payment_settlement")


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


# ------------------------------------------------------------ analysis
@bp.route("/analysis")
def analysis():
    year = request.args.get("year") or None
    d = analytics(cid(), year)
    return render_template("clinic/analysis.html", d=d, year=year)
