"""Medical Claims Officer area: clinics, claim review & decisions, payments, patient list, notifications, dashboard, settings, audit."""
import csv
import io
import secrets
import string

from flask import Blueprint, Response, abort, g, redirect, render_template, request, url_for
from werkzeug.security import generate_password_hash

from .core import (CLAIM_TYPES, EMAIL_RE, NEEDS_DECISION, PHONE_RE, STATUSES, USERNAME_RE, audit, fdate, flash_t, get_db,
                   login_required, money, now, page_arg, paginate, parse_amount, password_problem, q, today, valid_date)
from .services import analytics, decide, notify, pay_batch, record_payment
from .views_common import get_claim_or_404

bp = Blueprint("officer", __name__, url_prefix="/officer")

REVIEW_STATUSES = ("Submitted", "Under Review", "Info Required")
WAIT_SQL = "CAST(julianday('now','+7 hours') - julianday(CASE WHEN c.status='Info Required' THEN c.decided_at ELSE c.submitted_at END) AS INTEGER)"
OFFICER_NOTIF_TYPES = ("record_created", "document_submitted", "resubmitted", "password_request")


@bp.before_request
@login_required("claims_officer")
def _guard():
    pass


# ------------------------------------------------------------ dashboard
@bp.route("/dashboard")
def dashboard():
    year = request.args.get("year") or None
    clinic_id = request.args.get("clinic", type=int)
    data = analytics(clinic_id, year)
    oldest = q("""SELECT c.*, cl.clinic_name, """ + WAIT_SQL + """ waiting_days
                  FROM claims c JOIN clinics cl ON cl.id=c.clinic_id
                  WHERE c.status IN ('Submitted','Under Review','Info Required') AND (? IS NULL OR c.clinic_id=?)
                  ORDER BY CASE WHEN c.status='Info Required' THEN c.decided_at ELSE c.submitted_at END ASC LIMIT 8""", (clinic_id, clinic_id))
    attention = q("""SELECT
        COALESCE(SUM(status IN ('Submitted','Under Review') AND julianday('now','+7 hours') - julianday(submitted_at) > 14),0) overdue_review,
        COALESCE(SUM(status='Info Required'),0) info_required,
        COALESCE(SUM(status='Approved' AND julianday('now','+7 hours') - julianday(decided_at) > 30),0) overdue_pay,
        COALESCE(SUM(status='Approved'),0) to_pay
        FROM claims WHERE (? IS NULL OR clinic_id=?)""", (clinic_id, clinic_id), one=True)
    clinics = q("SELECT id, clinic_name FROM clinics ORDER BY clinic_name")
    return render_template("officer/dashboard.html", d=data, oldest=oldest, attention=attention, clinics=clinics, year=year, clinic_id=clinic_id,
                           n_clinics=q("SELECT COUNT(*) n FROM clinics WHERE status='active'", one=True)["n"])


@bp.route("/claims/<int:claim_id>/preview")
def claim_preview(claim_id):
    """HTML fragment for the queue side panel."""
    c = q("""SELECT c.*, cl.clinic_name, cl.clinic_code, """ + WAIT_SQL + """ waiting_days,
             (SELECT COUNT(*) FROM claim_files f WHERE f.claim_id=c.id AND f.superseded_at IS NULL) n_files
             FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE c.id=?""", (claim_id,), one=True)
    if c is None:
        abort(404)
    return render_template("officer/_preview.html", c=c, payable=c["approved_cents"] if c["approved_cents"] is not None else c["amount_cents"])


# ------------------------------------------------------------ clinics
def _clinic_form():
    f = {k: request.form.get(k, "").strip() for k in (
        "clinic_name", "license_no", "tin", "address", "city_province", "contact_name", "contact_position", "contact_phone",
        "bank_name", "bank_account_name", "bank_account_number", "username", "email", "pw_mode", "password")}
    errs = {}
    for k in ("clinic_name", "license_no", "tin", "address", "city_province", "contact_name", "contact_position",
              "bank_name", "bank_account_name", "bank_account_number"):
        if not f[k] or len(f[k]) > 200:
            errs[k] = True
    if not PHONE_RE.match(f["contact_phone"]):
        errs["contact_phone"] = True
    return f, errs


@bp.route("/clinics")
def clinics():
    s = request.args.get("s", "").strip()
    st = request.args.get("status", "")
    where, args = ["1=1"], []
    if s:
        where.append("(c.clinic_name LIKE ? OR c.clinic_code LIKE ?)")
        args += ["%" + s + "%"] * 2
    if st in ("active", "inactive"):
        where.append("c.status=?"); args.append(st)
    w = " AND ".join(where)
    total = q(f"SELECT COUNT(*) n FROM clinics c WHERE {w}", args, one=True)["n"]
    pg = paginate(total, page_arg())
    rows = q(f"""SELECT c.*, (SELECT COUNT(*) FROM claims WHERE clinic_id=c.id) n_claims,
                 (SELECT COALESCE(SUM(amount_cents),0) FROM claims WHERE clinic_id=c.id AND status IN ('Draft','Submitted','Under Review','Info Required','Approved')) open_cents
                 FROM clinics c WHERE {w} ORDER BY c.clinic_code LIMIT ? OFFSET ?""", (*args, pg["per_page"], pg["offset"]))
    return render_template("officer/clinics.html", rows=rows, pg=pg, s=s, st=st)


@bp.route("/clinics/new", methods=["GET", "POST"])
def clinic_new():
    f, errs = {"city_province": "Phnom Penh", "pw_mode": "manual"}, {}
    if request.method == "POST":
        f, errs = _clinic_form()
        if not USERNAME_RE.match(f["username"]):
            errs["username"] = True
        if not EMAIL_RE.match(f["email"]):
            errs["email"] = True
        password = f["password"]
        if f["pw_mode"] == "auto":
            alphabet = string.ascii_letters + string.digits + "!@#$%"
            while True:
                password = "".join(secrets.choice(alphabet) for _ in range(14))
                if not password_problem(password):
                    break
        elif password_problem(password):
            errs["password"] = True
        if not errs and q("SELECT 1 FROM users WHERE username=?", (f["username"],), one=True):
            errs["username"] = True
            flash_t("dup_username", "err")
        if errs:
            flash_t("invalid_field", "err")
        else:
            db = get_db()
            try:
                cur = db.execute("""INSERT INTO clinics(clinic_code,clinic_name,license_no,tin,address,city_province,contact_name,contact_position,
                    contact_phone,bank_name,bank_account_name,bank_account_number,status,created_at) VALUES ('tmp'||?,?,?,?,?,?,?,?,?,?,?,?, 'active', ?)""",
                                 (secrets.token_hex(4), f["clinic_name"], f["license_no"], f["tin"], f["address"], f["city_province"], f["contact_name"],
                                  f["contact_position"], f["contact_phone"], f["bank_name"], f["bank_account_name"], f["bank_account_number"], now()))
                cid = cur.lastrowid
                code = "PC-%04d" % cid
                db.execute("UPDATE clinics SET clinic_code=? WHERE id=?", (code, cid))
                force = 1 if request.form.get("force_change") else 0
                db.execute("INSERT INTO users(clinic_id,username,email,password_hash,role,force_password_change,created_at) VALUES (?,?,?,?, 'clinic_admin', ?, ?)",
                           (cid, f["username"], f["email"], generate_password_hash(password), force, now()))
                if request.form.get("welcome"):
                    body = ("Welcome to PCCMS.\nClinic ID: %s\nUsername: %s\nInitial password: %s\n%s\nPlease keep these credentials confidential."
                            % (code, f["username"], password, "You must change the password at first login." if force else ""))
                    db.execute("INSERT INTO outbox(to_email,subject,body,created_at) VALUES (?,?,?,?)",
                               (f["email"], "Your PCCMS panel access", body, now()))
                audit("clinic.create", "clinic", cid, code)
                db.commit()
            except Exception:
                db.rollback()
                raise
            return render_template("officer/clinic_created.html", code=code, name=f["clinic_name"], username=f["username"],
                                   password=password, email=f["email"], force=force, mailed=bool(request.form.get("welcome")))
    return render_template("officer/clinic_form.html", f=f, errs=errs, edit=False)


@bp.route("/clinics/<int:cid>/edit", methods=["GET", "POST"])
def clinic_edit(cid):
    c = q("SELECT * FROM clinics WHERE id=?", (cid,), one=True)
    if c is None:
        abort(404)
    f, errs = dict(c), {}
    if request.method == "POST":
        f, errs = _clinic_form()
        f["clinic_code"], f["id"], f["status"] = c["clinic_code"], cid, c["status"]
        if errs:
            flash_t("invalid_field", "err")
        else:
            get_db().execute("""UPDATE clinics SET clinic_name=?,license_no=?,tin=?,address=?,city_province=?,contact_name=?,contact_position=?,
                contact_phone=?,bank_name=?,bank_account_name=?,bank_account_number=? WHERE id=?""",
                             (f["clinic_name"], f["license_no"], f["tin"], f["address"], f["city_province"], f["contact_name"], f["contact_position"],
                              f["contact_phone"], f["bank_name"], f["bank_account_name"], f["bank_account_number"], cid))
            audit("clinic.update", "clinic", cid)
            get_db().commit()
            flash_t("clinic_updated")
            return redirect(url_for("officer.clinics"))
    return render_template("officer/clinic_form.html", f=f, errs=errs, edit=True)


@bp.route("/clinics/<int:cid>/toggle", methods=["POST"])
def clinic_toggle(cid):
    c = q("SELECT status FROM clinics WHERE id=?", (cid,), one=True)
    if c is None:
        abort(404)
    new = "inactive" if c["status"] == "active" else "active"
    get_db().execute("UPDATE clinics SET status=? WHERE id=?", (new, cid))
    audit("clinic." + new, "clinic", cid)
    get_db().commit()
    return redirect(request.referrer or url_for("officer.clinics"))


# ------------------------------------------------------------ patient information (all clinics)
def _claim_filters():
    a = request.args
    where, args = ["1=1"], []
    if a.get("clinic", type=int):
        where.append("c.clinic_id=?"); args.append(a.get("clinic", type=int))
    if a.get("status") in STATUSES:
        where.append("c.status=?"); args.append(a["status"])
    if a.get("type") in CLAIM_TYPES:
        where.append("c.claim_type=?"); args.append(a["type"])
    if a.get("from"):
        where.append("c.admit_date>=?"); args.append(a["from"])
    if a.get("to"):
        where.append("c.admit_date<=?"); args.append(a["to"])
    s = a.get("s", "").strip()
    if s:
        where.append("(c.patient_name LIKE ? OR c.claim_no LIKE ? OR c.insured_name LIKE ? OR CAST(c.id AS TEXT)=?)")
        args += ["%" + s + "%"] * 3 + [s]
    return " AND ".join(where), args


@bp.route("/patients")
def patients():
    w, a = _claim_filters()
    total_row = q(f"SELECT COUNT(*) n, COALESCE(SUM(amount_cents),0) s FROM claims c WHERE {w}", a, one=True)
    pg = paginate(total_row["n"], page_arg())
    rows = q(f"""SELECT c.*, cl.clinic_name, (SELECT COUNT(*) FROM claim_files f WHERE f.claim_id=c.id AND f.superseded_at IS NULL) n_files
                 FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE {w} ORDER BY c.id DESC LIMIT ? OFFSET ?""", (*a, pg["per_page"], pg["offset"]))
    return render_template("officer/patients.html", rows=rows, pg=pg, total_cents=total_row["s"], clinics=q("SELECT id, clinic_name FROM clinics ORDER BY clinic_name"),
                           args=request.args)


# ------------------------------------------------------------ claim review & decisions
@bp.route("/review")
def review_queue():
    a = request.args
    where, args = [], []
    st = a.get("status")
    if st in REVIEW_STATUSES:
        where.append("c.status=?"); args.append(st)
    else:
        where.append("c.status IN ('Submitted','Under Review','Info Required')")
    if a.get("clinic", type=int):
        where.append("c.clinic_id=?"); args.append(a.get("clinic", type=int))
    s = a.get("s", "").strip()
    if s:
        where.append("(c.patient_name LIKE ? OR c.claim_no LIKE ? OR c.insured_name LIKE ?)")
        args += ["%" + s + "%"] * 3
    w = " AND ".join(where)
    pg = paginate(q(f"SELECT COUNT(*) n FROM claims c WHERE {w}", args, one=True)["n"], page_arg())
    rows = q(f"""SELECT c.*, cl.clinic_name, cl.clinic_code,
                 (SELECT COUNT(*) FROM claim_files f WHERE f.claim_id=c.id AND f.superseded_at IS NULL) n_files,
                 CAST(julianday('now','+7 hours') - julianday(CASE WHEN c.status='Info Required' THEN c.decided_at ELSE c.submitted_at END) AS INTEGER) waiting_days
                 FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE {w}
                 ORDER BY CASE WHEN c.status='Info Required' THEN c.decided_at ELSE c.submitted_at END ASC LIMIT ? OFFSET ?""",
               (*args, pg["per_page"], pg["offset"]))
    return render_template("officer/review_queue.html", rows=rows, pg=pg, args=a,
                           clinics=q("SELECT id, clinic_name FROM clinics ORDER BY clinic_name"), review_statuses=REVIEW_STATUSES)


@bp.route("/claims/<int:claim_id>/review")
def claim_review(claim_id):
    c = get_claim_or_404(claim_id)
    files = q("SELECT * FROM claim_files WHERE claim_id=? ORDER BY superseded_at IS NOT NULL, doc_type, id", (claim_id,))
    decisions = q("""SELECT d.*, u.username FROM claim_decisions d LEFT JOIN users u ON u.id=d.decided_by
                     WHERE d.claim_id=? ORDER BY d.id""", (claim_id,))
    payments = q("""SELECT p.*, u.username FROM payments p LEFT JOIN users u ON u.id=p.recorded_by
                    WHERE p.claim_id=? ORDER BY p.id""", (claim_id,))
    info = q("""SELECT d.*, u.username FROM claim_decisions d LEFT JOIN users u ON u.id=d.decided_by
                 WHERE d.claim_id=? AND d.action='request_info' ORDER BY d.id DESC LIMIT 1""", (claim_id,), one=True)
    return render_template("officer/review.html", c=c, files=files, decisions=decisions, payments=payments, info=info, today=today())


@bp.route("/claims/<int:claim_id>/decision", methods=["POST"])
def claim_decision(claim_id):
    get_claim_or_404(claim_id)
    action = request.form.get("action", "")
    reason = request.form.get("reason", "").strip()[:1000]
    approved = None
    raw = request.form.get("approved_amount", "").strip()
    if action == "approve" and raw:
        try:
            approved = parse_amount(raw)
        except ValueError:
            flash_t("invalid_approved_amount", "err")
            return redirect(url_for("officer.claim_review", claim_id=claim_id))
    err = decide(claim_id, g.user, action, reason, approved)
    if err:
        flash_t(err, "err")
    else:
        flash_t("decided")
    return redirect(url_for("officer.claim_review", claim_id=claim_id))


@bp.route("/claims/<int:claim_id>/payment", methods=["POST"])
def claim_payment(claim_id):
    get_claim_or_404(claim_id)
    date = request.form.get("payment_date", "").strip() or today()
    reference = request.form.get("reference", "").strip()[:100]
    err = None
    try:
        amount = parse_amount(request.form.get("amount", ""))
    except ValueError:
        err = "invalid_field"
    if not err and not valid_date(date):
        err = "invalid_field"
    if not err:
        err = record_payment(claim_id, g.user, amount, date, reference)
    if err:
        flash_t(err, "err")
    else:
        flash_t("payment_recorded_ok")
    return redirect(url_for("officer.claim_review", claim_id=claim_id))


# ------------------------------------------------------------ payments to clinics
@bp.route("/payments", methods=["GET", "POST"])
def payment_queue():
    if request.method == "POST":
        ids = request.form.getlist("claim_id")
        date = request.form.get("payment_date", "").strip() or today()
        reference = request.form.get("reference", "").strip()[:100]
        if not valid_date(date):
            flash_t("invalid_field", "err")
        else:
            bids, err = pay_batch(g.user, ids, date, reference)
            if err:
                flash_t(err, "err")
            else:
                flash_t("payments_recorded")
                return redirect(url_for("officer.slip", batch_id=bids[0]) if len(bids) == 1 else url_for("officer.payment_queue"))
    a = request.args
    where, args = ["c.status='Approved'"], []
    if a.get("clinic", type=int):
        where.append("c.clinic_id=?"); args.append(a.get("clinic", type=int))
    s = a.get("s", "").strip()
    if s:
        where.append("(c.patient_name LIKE ? OR c.claim_no LIKE ? OR c.insured_name LIKE ?)")
        args += ["%" + s + "%"] * 3
    w = " AND ".join(where)
    pg = paginate(q(f"SELECT COUNT(*) n FROM claims c WHERE {w}", args, one=True)["n"], page_arg())
    rows = q(f"""SELECT c.*, cl.clinic_name, cl.clinic_code, COALESCE(c.approved_cents, c.amount_cents) AS payable_cents,
                 COALESCE(c.approved_cents, c.amount_cents) - c.paid_cents AS remaining_cents,
                 CAST(julianday('now','+7 hours') - julianday(c.decided_at) AS INTEGER) waiting_days
                 FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE {w}
                 ORDER BY c.decided_at ASC LIMIT ? OFFSET ?""", (*args, pg["per_page"], pg["offset"]))
    batches = q("""SELECT b.*, cl.clinic_name FROM transmittal_batches b JOIN clinics cl ON cl.id=b.clinic_id
                   WHERE b.batch_type='payment_settlement' ORDER BY b.id DESC LIMIT 15""")
    return render_template("officer/payments.html", rows=rows, pg=pg, args=a, batches=batches,
                           clinics=q("SELECT id, clinic_name FROM clinics ORDER BY clinic_name"), today=today())


@bp.route("/batches/<int:batch_id>/slip")
def slip(batch_id):
    b = q("SELECT * FROM transmittal_batches WHERE id=?", (batch_id,), one=True)
    if b is None:
        abort(404)
    items = q("""SELECT c.*, bc.amount_cents AS slip_cents FROM batch_claims bc JOIN claims c ON c.id=bc.claim_id
                 WHERE bc.batch_id=? ORDER BY c.patient_name""", (batch_id,))
    clinic = q("SELECT * FROM clinics WHERE id=?", (b["clinic_id"],), one=True)
    return render_template("clinic/slip.html", b=b, items=items, clinic=clinic)


@bp.route("/patients/print")
def patients_print():
    w, a = _claim_filters()
    rows = q(f"""SELECT c.*, cl.clinic_name FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE {w} ORDER BY cl.clinic_name, c.id LIMIT 2000""", a)
    audit("claims.print", detail=request.query_string.decode()[:200])
    get_db().commit()
    return render_template("officer/patients_print.html", rows=rows, total=sum(r["amount_cents"] for r in rows), args=request.args, printed=now())


@bp.route("/patients/export.csv")
def patients_csv():
    w, a = _claim_filters()
    rows = q(f"""SELECT c.*, cl.clinic_name, cl.clinic_code FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE {w} ORDER BY c.id""", a)
    buf = io.StringIO()
    wr = csv.writer(buf)
    wr.writerow(["Notice No", "Clinic ID", "Clinic", "Insured", "Patient", "Sex", "Age", "Diagnosis", "Claim code", "Admit", "Discharge", "Amount USD", "Status"])
    for r in rows:
        # prefix risky leading characters to neutralise spreadsheet formula injection
        safe = lambda v: ("'" + v) if isinstance(v, str) and v[:1] in "=+-@" else v
        wr.writerow([r["claim_no"], r["clinic_code"], safe(r["clinic_name"]), safe(r["insured_name"]), safe(r["patient_name"]), r["gender"], r["age"],
                     safe(r["diagnosis"]), r["claim_type"], r["admit_date"], r["discharge_date"] or "", "%.2f" % (r["amount_cents"] / 100), r["status"]])
    audit("claims.export", detail=request.query_string.decode()[:200])
    get_db().commit()
    return Response("﻿" + buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=pccms_claims.csv"})


# ------------------------------------------------------------ notifications
@bp.route("/notifications")
def notifications():
    a = request.args
    where, args = ["audience='officer'"], []
    if a.get("type") in OFFICER_NOTIF_TYPES:
        where.append("n.type=?"); args.append(a["type"])
    if a.get("clinic", type=int):
        where.append("n.clinic_id=?"); args.append(a.get("clinic", type=int))
    if a.get("unread"):
        where.append("n.is_read=0")
    w = " AND ".join(where)
    pg = paginate(q(f"SELECT COUNT(*) n FROM notifications n WHERE {w}", args, one=True)["n"], page_arg(), 25)
    rows = q(f"""SELECT n.*, cl.clinic_name, pr.status AS pr_status FROM notifications n LEFT JOIN clinics cl ON cl.id=n.clinic_id
                 LEFT JOIN password_requests pr ON n.type='password_request' AND pr.id=n.ref_id
                 WHERE {w} ORDER BY n.id DESC LIMIT ? OFFSET ?""", (*args, pg["per_page"], pg["offset"]))
    return render_template("officer/notifications.html", rows=rows, pg=pg, args=a, clinics=q("SELECT id, clinic_name FROM clinics ORDER BY clinic_name"),
                           types=OFFICER_NOTIF_TYPES)


@bp.route("/notifications/read", methods=["POST"])
def notifications_read():
    get_db().execute("UPDATE notifications SET is_read=1 WHERE is_read=0 AND audience='officer'")
    get_db().commit()
    return redirect(url_for("officer.notifications"))


@bp.route("/password-requests/<int:rid>/<decision>", methods=["POST"])
def password_decision(rid, decision):
    if decision not in ("approve", "reject"):
        abort(404)
    req = q("SELECT * FROM password_requests WHERE id=?", (rid,), one=True)
    if req is None:
        abort(404)
    if req["status"] == "pending":
        db = get_db()
        db.execute("UPDATE password_requests SET status=?, decided_at=?, decided_by=? WHERE id=?",
                   ("approved" if decision == "approve" else "rejected", now(), g.user["id"], rid))
        db.execute("UPDATE notifications SET is_read=1 WHERE type='password_request' AND ref_id=?", (rid,))
        audit("password_request." + decision, "user", req["user_id"])
        db.commit()
    flash_t("decided")
    return redirect(request.referrer or url_for("officer.notifications"))


# ------------------------------------------------------------ settings & audit
@bp.route("/settings", methods=["GET", "POST"])
def settings():
    keys = ("company_name", "history", "hotline", "address", "services", "policy")
    if request.method == "POST":
        db = get_db()
        for k in keys:
            db.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, request.form.get(k, "").strip()[:2000]))
        audit("settings.update")
        db.commit()
        flash_t("settings_saved")
        return redirect(url_for("officer.settings"))
    vals = {r["key"]: r["value"] for r in q("SELECT * FROM settings")}
    return render_template("officer/settings.html", v=vals, keys=keys)


@bp.route("/audit")
def audit_trail():
    pg = paginate(q("SELECT COUNT(*) n FROM audit_log", one=True)["n"], page_arg(), 30)
    rows = q("""SELECT a.*, u.username FROM audit_log a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id DESC LIMIT ? OFFSET ?""", (pg["per_page"], pg["offset"]))
    return render_template("officer/audit.html", rows=rows, pg=pg)
