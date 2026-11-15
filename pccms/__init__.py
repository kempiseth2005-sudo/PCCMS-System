import os
import secrets
from pathlib import Path

from flask import Flask, render_template, session

from . import core
from .db import init_db_command


def create_app(test_config=None):
    app = Flask(__name__)
    instance = Path(os.environ.get("PCCMS_INSTANCE", Path(__file__).resolve().parent.parent / "instance"))
    instance.mkdir(parents=True, exist_ok=True)
    (instance / "uploads").mkdir(exist_ok=True)

    key_file = instance / "secret.key"
    if not key_file.exists():
        key_file.write_text(secrets.token_hex(32))
        key_file.chmod(0o600)

    app.config.update(
        SECRET_KEY=os.environ.get("PCCMS_SECRET") or key_file.read_text().strip(),
        DATABASE=str(instance / "pccms.sqlite3"),
        UPLOAD_DIR=str(instance / "uploads"),
        MAX_CONTENT_LENGTH=40 * 1024 * 1024,
        MAX_FILE_BYTES=10 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=bool(os.environ.get("PCCMS_HTTPS")),
        PERMANENT_SESSION_LIFETIME=60 * 60 * 8,
    )
    if test_config:
        app.config.update(test_config)

    app.teardown_appcontext(core.close_db)
    app.before_request(core.load_user)
    app.before_request(core.check_csrf)
    app.before_request(core.enforce_password_change)

    from .views_auth import bp as auth_bp
    from .views_common import bp as common_bp
    from .views_officer import bp as officer_bp
    from .views_clinic import bp as clinic_bp
    for b in (auth_bp, common_bp, officer_bp, clinic_bp):
        app.register_blueprint(b)

    app.cli.add_command(init_db_command)

    @app.context_processor
    def inject():
        from flask import g
        unread = 0
        nav_counts = {}
        if g.get("user") and g.user["role"] == "claims_officer":
            unread = core.q("SELECT COUNT(*) n FROM notifications WHERE audience='officer' AND is_read=0", one=True)["n"]
            nav_counts = dict(core.q("""SELECT CASE WHEN status IN ('Submitted','Under Review') THEN 'review' ELSE 'pay' END k, COUNT(*) n
                                        FROM claims WHERE status IN ('Submitted','Under Review','Approved') GROUP BY k"""))
        elif g.get("user") and g.user["role"] == "clinic_admin":
            unread = core.q("SELECT COUNT(*) n FROM notifications WHERE audience='clinic' AND clinic_id=? AND is_read=0",
                            (g.user["clinic_id"],), one=True)["n"]
            nav_counts = {"action": core.q("SELECT COUNT(*) n FROM claims WHERE clinic_id=? AND status='Info Required'",
                                           (g.user["clinic_id"],), one=True)["n"]}
        return dict(t=core.t, lang=core.lang(), csrf_token=core.csrf_token, money=core.money, fdate=core.fdate,
                    fdatetime=core.fdatetime, unread_count=unread, nav_counts=nav_counts, STATUSES=core.STATUSES,
                    CLAIM_TYPES=core.CLAIM_TYPES, DOC_TYPES=core.DOC_TYPES, INSURED_COMPANIES=core.INSURED_COMPANIES,
                    company_name=core.get_setting("company_name", "Insurance Company"))

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; script-src 'self'")
        if "text/html" in resp.content_type:
            resp.headers["Cache-Control"] = "no-store"
        return resp

    for code in (403, 404, 400):
        app.register_error_handler(code, lambda e: (render_template("error.html", code=e.code, desc=e.description), e.code))

    return app
