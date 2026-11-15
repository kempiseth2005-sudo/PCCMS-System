# PCCMS — Partner Clinic Claim Management System

Flask + SQLite web app for the Medical Claims Department of an insurer and its panel clinics.
Claim lifecycle: **Draft → Submitted → Under Review → (Info Required → Under Review)\* → Approved / Rejected → Paid**.
The clinic submits documents on a signed transmittal slip; only claims officers review, decide and record payments.

## Run
    pip install -r requirements.txt
    export FLASK_APP=run.py
    flask init-db --seed        # creates instance/pccms.sqlite3 with DEMO data (omit --seed for an empty DB; then create an officer, see below)
    python run.py               # http://127.0.0.1:5000
    pytest                      # 17 end-to-end tests

Demo logins (DEMO ONLY — change before any real use): `officer / Officer@2026`; clinics `sunrise, riverside, angkor, mekong / Clinic@2026`.

Create the first officer on an empty DB:
    python - <<'PY'
    from pccms import create_app; from pccms.core import now; from pccms.db import init_db
    from werkzeug.security import generate_password_hash as h
    app = create_app(); con = init_db(app.config["DATABASE"])
    con.execute("INSERT INTO users(username,email,password_hash,role,created_at) VALUES (?,?,?,?,?)", ("admin","you@company.com",h("ChangeMe123"),"claims_officer",now())); con.commit()
    PY

## Features (mapped to the requirements document)
Officer: panel clinic list/search/filter/add/edit/activate (auto Clinic ID, credential generation, forced change, welcome e-mail outbox) · patient list from all clinics (filters, print, CSV, file download/ZIP) · notifications (new record, document submitted, payment received, password-reset approve/reject; filter per clinic) · dashboard (status amounts, Estimated Reserve Required, monthly, claim code, insured, location, clinic stats) · company info · audit trail.
Clinic: login + approval-based forgot password · home (company info, partner logos, profile menu) · patient list with ⋯ menu (Edit/Tracking) · New Record with uploads · Document to Insurance and Payment from Insurance (select → printable transmittal slip → status change) · transmittal history · data analysis.
Both: English/Khmer switch, Light/Dark mode.

## Security notes
CSRF tokens, hashed passwords (PBKDF2), login lockout, row-level clinic isolation, parameterised SQL, upload allow-list + magic-byte check + random stored names, CSP/headers, CSV formula-injection guard, atomic status changes. For production: set `PCCMS_HTTPS=1`, run behind HTTPS with a WSGI server (waitress/gunicorn), replace the e-mail outbox with SMTP, back up `instance/`.

## Design decisions beyond the document
Edit allowed only while Draft (amounts are frozen once documents are sent); `claim_files` table instead of one `attachment_url`; `batch_claims` snapshot table for reprinting slips; money stored as integer cents.

## Recommended next milestone
Insurer review, decisions, payments, queues and clinic notifications are implemented. Next:
1. Approved amount separate from claimed amount (`approved_cents`), and pay against it.
2. A path after **Rejected** (officer reopen or clinic appeal).
3. Policy number / coverage-period validation and required documents per claim type.
4. Officer sub-roles (reviewer / approver / finance) with approval limits.
5. Migrations, PostgreSQL, SMTP e-mail, and overdue/SLA alerts.

Confirm final statuses, roles and approval rules with the insurer's claims team first.
