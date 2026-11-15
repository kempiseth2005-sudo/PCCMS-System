"""Shared infrastructure: DB access, CSRF, authentication decorators, formatting helpers."""
import functools
import hmac
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from flask import abort, current_app, flash, g, redirect, request, session, url_for

from .i18n import tr

TZ = timezone(timedelta(hours=7))  # Cambodia (ICT)
STATUSES = ("Draft", "Submitted", "Under Review", "Info Required", "Approved", "Rejected", "Paid")
NEEDS_DECISION = ("Submitted", "Under Review")   # officer must approve / reject / request info
OPEN_STATUSES = ("Draft", "Submitted", "Under Review", "Info Required", "Approved")  # unpaid, not rejected
CLAIM_TYPES = (
    "Outpatient", "Inpatient", "Medical Health Check Up", "Vaccination",
    "Accidental Medical Expense", "Supplemental Accident Expenses",
)
DOC_TYPES = (
    "Invoice/Receipt", "Lab Result", "Prescription", "Referral Letter",
    "Discharge Summary", "Medical Report", "Other",
)
INSURED_COMPANIES = (
    "World Vision International", "Marie Stopes International Cambodia",
    "Asia-Pacific Development Bank Plc.", "People and Partner Insurance PLC",
    "Mengly J. Quach Education PLC",
)
ALLOWED_EXT = {"pdf", "png", "jpg", "jpeg", "docx", "xlsx"}


# ---------------------------------------------------------------- database
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def q(sql, args=(), one=False):
    cur = get_db().execute(sql, args)
    rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


def now():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def today():
    return datetime.now(TZ).strftime("%Y-%m-%d")


def audit(action, entity=None, entity_id=None, detail=None):
    uid = g.user["id"] if getattr(g, "user", None) else None
    get_db().execute(
        "INSERT INTO audit_log(user_id,action,entity,entity_id,detail,ip,created_at) VALUES (?,?,?,?,?,?,?)",
        (uid, action, entity, entity_id, detail, request.remote_addr, now()),
    )


def get_setting(key, default=""):
    row = q("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return row["value"] if row else default


# ---------------------------------------------------------------- CSRF
def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    return session["_csrf"]


def check_csrf():
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        sent = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
        expected = session.get("_csrf", "")
        if not expected or not hmac.compare_digest(sent, expected):
            abort(400, "Invalid CSRF token")


# ---------------------------------------------------------------- auth
def load_user():
    g.user = None
    uid = session.get("uid")
    if uid:
        row = q(
            """SELECT u.*, c.clinic_name, c.clinic_code, c.status AS clinic_status
               FROM users u LEFT JOIN clinics c ON c.id = u.clinic_id WHERE u.id=?""",
            (uid,), one=True)
        if row and row["is_active"] and (row["clinic_id"] is None or row["clinic_status"] == "active"):
            g.user = row
        else:
            session.pop("uid", None)


def enforce_password_change():
    allowed = {"auth.change_password", "auth.logout", "static", "common.set_lang"}
    if g.user and g.user["force_password_change"] and request.endpoint not in allowed:
        return redirect(url_for("auth.change_password"))


def login_required(role=None):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            if g.user is None:
                return redirect(url_for("auth.login", next=request.path))
            if role and g.user["role"] != role:
                abort(403)
            return fn(*a, **kw)
        return wrapper
    return deco


def home_for(user):
    return url_for("officer.dashboard") if user["role"] == "claims_officer" else url_for("clinic.home")


# ---------------------------------------------------------------- i18n / formatting
def lang():
    return session.get("lang", "en")


def t(key, **kw):
    return tr(key, lang(), **kw)


def parse_amount(text):
    """'1,234.50' -> 123450 cents. Raises ValueError for invalid / non-positive values."""
    try:
        d = Decimal(str(text).replace(",", "").replace("$", "").strip())
    except (InvalidOperation, AttributeError):
        raise ValueError("amount")
    if d <= 0 or d > Decimal("10000000") or d.as_tuple().exponent < -2:
        raise ValueError("amount")
    return int((d * 100).to_integral_value())


def money(cents):
    return "${:,.2f}".format((cents or 0) / 100)


def fdate(value):
    if not value:
        return "—"
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").strftime("%d-%m-%Y")
    except ValueError:
        return value


def fdatetime(value):
    if not value:
        return "—"
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").strftime("%d-%m-%Y %H:%M")
    except ValueError:
        return value


def valid_date(text):
    try:
        datetime.strptime(text, "%Y-%m-%d")
        return True
    except (ValueError, TypeError):
        return False


PHONE_RE = re.compile(r"^[0-9+\-\s()]{6,20}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,32}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def password_problem(pw):
    """Return an i18n key describing why the password is weak, or None."""
    if len(pw) < 8:
        return "pw_short"
    if not (re.search(r"[a-z]", pw) and re.search(r"[A-Z]", pw) and re.search(r"\d", pw)):
        return "pw_weak"
    return None


def paginate(total, page, per_page=20):
    pages = max(1, -(-total // per_page))
    page = min(max(1, page), pages)
    return {"page": page, "pages": pages, "per_page": per_page, "offset": (page - 1) * per_page, "total": total}


def page_arg():
    try:
        return int(request.args.get("page", 1))
    except ValueError:
        return 1


def flash_t(key, cat="ok", **kw):
    flash((cat, t(key, **kw)))
