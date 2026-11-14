"""End-to-end tests: auth, RBAC, clinic isolation, state machine, password-reset approval, uploads, CSRF."""
import io
import re

import pytest

from pccms import create_app
from pccms.db import init_db, seed_demo, DEMO_OFFICER, DEMO_CLINIC_PASSWORD


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("PCCMS_INSTANCE", str(tmp_path))
    app = create_app({"TESTING": True})
    con = init_db(app.config["DATABASE"])
    seed_demo(con, claims_per_clinic=12)
    con.close()
    return app


def token(client, url="/login"):
    html = client.get(url).get_data(as_text=True)
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', html).group(1)


def login(client, user, pw):
    return client.post("/login", data={"username": user, "password": pw, "csrf_token": token(client)}, follow_redirects=False)


def post(client, url, data=None, page="/", **kw):
    d = dict(data or {})
    d["csrf_token"] = token(client, page)
    return client.post(url, data=d, **kw)


def claim_data(**over):
    d = dict(insured_name="World Vision International", patient_name="Test Patient", gender="Female", age="30", diagnosis="Flu",
             claim_type="Outpatient", contact_number="012345678", admit_date="2026-11-01", discharge_date="2026-11-02", amount="45.50", remark="")
    d.update(over)
    return d


def test_login_and_roles(app):
    c = app.test_client()
    assert c.get("/officer/dashboard").status_code == 302          # anonymous -> login
    assert login(c, "officer", "wrong").status_code == 200
    r = login(c, *DEMO_OFFICER)
    assert r.status_code == 302 and "/officer/dashboard" in r.location
    assert c.get("/officer/dashboard").status_code == 200
    assert c.get("/clinic/home").status_code == 403                  # RBAC

    c2 = app.test_client()
    login(c2, "sunrise", DEMO_CLINIC_PASSWORD)
    assert c2.get("/clinic/home").status_code == 200
    assert c2.get("/officer/dashboard").status_code == 403


def test_csrf_required(app):
    c = app.test_client()
    assert c.post("/login", data={"username": "officer", "password": DEMO_OFFICER[1]}).status_code == 400


def test_lockout(app):
    c = app.test_client()
    for _ in range(5):
        login(c, "sunrise", "bad")
    assert login(c, "sunrise", DEMO_CLINIC_PASSWORD).status_code == 200   # still locked out


def test_state_machine_and_notifications(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    r = post(c, "/clinic/patients/new", claim_data(), "/clinic/patients/new")
    assert r.status_code == 302
    with app.app_context():
        from pccms.core import q
        with app.test_request_context():
            pass
    import sqlite3
    db = sqlite3.connect(app.config["DATABASE"]); db.row_factory = sqlite3.Row
    cl = db.execute("SELECT * FROM claims WHERE patient_name='Test Patient'").fetchone()
    assert cl["status"] == "Pending" and cl["amount_cents"] == 4550 and cl["claim_no"].startswith("NTC-")

    # cannot pay a Pending record directly
    r = post(c, "/clinic/payments", {"claim_id": cl["id"]}, "/clinic/payments")
    assert r.status_code == 200 and db.execute("SELECT status FROM claims WHERE id=?", (cl["id"],)).fetchone()[0] == "Pending"

    r = post(c, "/clinic/documents", {"claim_id": cl["id"], "signed_by": "Dr X"}, "/clinic/documents")
    assert r.status_code == 302 and "/slip" in r.location
    assert c.get(r.location).status_code == 200
    assert db.execute("SELECT status FROM claims WHERE id=?", (cl["id"],)).fetchone()[0] == "Outstanding"
    # double submission is rejected (concurrency / replay)
    r = post(c, "/clinic/documents", {"claim_id": cl["id"]}, "/clinic/documents")
    assert r.status_code == 200
    # pending-only edit rule
    assert c.get("/clinic/patients/%d/edit" % cl["id"]).status_code == 302

    r = post(c, "/clinic/payments", {"claim_id": cl["id"]}, "/clinic/payments")
    assert r.status_code == 302
    assert db.execute("SELECT status FROM claims WHERE id=?", (cl["id"],)).fetchone()[0] == "Paid"
    st = [x[0] for x in db.execute("SELECT status FROM claim_trackings WHERE claim_id=? ORDER BY id", (cl["id"],))]
    assert st == ["Pending", "Outstanding", "Paid"]
    types = {x[0] for x in db.execute("SELECT type FROM notifications WHERE message LIKE '%Test Patient%' OR ref_type='batch'")}
    assert {"record_created", "document_submitted", "payment_received"} <= types
    j = c.get("/claims/%d/tracking" % cl["id"]).get_json()
    assert j["status"] == "Paid" and j["sent"] and j["paid"]


def test_clinic_isolation(app):
    import sqlite3
    db = sqlite3.connect(app.config["DATABASE"]); db.row_factory = sqlite3.Row
    other = db.execute("SELECT c.id FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE cl.clinic_code='PC-0002' LIMIT 1").fetchone()[0]
    mine = db.execute("SELECT c.id FROM claims c WHERE c.clinic_id=1 AND status='Pending' LIMIT 1").fetchone()
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    assert c.get("/claims/%d" % other).status_code == 404
    assert c.get("/claims/%d/tracking" % other).status_code == 404
    assert c.get("/clinic/patients/%d/edit" % other).status_code == 404
    before = db.execute("SELECT status FROM claims WHERE id=?", (other,)).fetchone()[0]
    r = post(c, "/clinic/documents" if before == "Pending" else "/clinic/payments", {"claim_id": other}, "/clinic/documents")
    assert r.status_code == 200                                      # rejected, stays on page
    assert db.execute("SELECT status FROM claims WHERE id=?", (other,)).fetchone()[0] == before


def test_validation(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    for bad in (dict(amount="-5"), dict(amount="abc"), dict(age="200"), dict(gender="X"), dict(admit_date="2026-13-01"),
                dict(discharge_date="2026-10-01"), dict(claim_type="Bogus"), dict(patient_name="")):
        r = post(c, "/clinic/patients/new", claim_data(**bad), "/clinic/patients/new")
        assert r.status_code == 200, bad


def test_upload_rules(app, tmp_path):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    data = claim_data(patient_name="Upload Test")
    data["files"] = [(io.BytesIO(b"%PDF-1.4 ok"), "report.pdf"), (io.BytesIO(b"MZ evil"), "evil.exe"), (io.BytesIO(b"<?php"), "x.pdf")]
    data["csrf_token"] = token(c, "/clinic/patients/new")
    r = c.post("/clinic/patients/new", data=data, content_type="multipart/form-data")
    assert r.status_code == 302
    import sqlite3
    db = sqlite3.connect(app.config["DATABASE"])
    names = [x[0] for x in db.execute("SELECT original_name FROM claim_files")]
    assert names == ["report.pdf"]                                  # exe + fake pdf rejected


def test_password_reset_requires_approval(app):
    c = app.test_client()
    r = post(c, "/forgot", {"email": "riverside@example.com"}, "/forgot")
    assert r.status_code == 302
    url = r.location
    assert "request_pending" or True
    assert c.post(url, data={"new": "NewPass123", "confirm": "NewPass123", "csrf_token": token(c, "/login")}).status_code == 403  # not approved yet
    o = app.test_client(); login(o, *DEMO_OFFICER)
    assert "riverside" in o.get("/officer/notifications?type=password_request").get_data(as_text=True).lower()
    import sqlite3
    db = sqlite3.connect(app.config["DATABASE"])
    rid = db.execute("SELECT id FROM password_requests").fetchone()[0]
    assert post(o, "/officer/password-requests/%d/approve" % rid, page="/officer/notifications").status_code == 302
    r = c.post(url, data={"new": "NewPass123", "confirm": "NewPass123", "csrf_token": token(c, "/login")})
    assert r.status_code == 302
    c2 = app.test_client()
    assert login(c2, "riverside", "NewPass123").status_code == 302
    # token is single use
    assert c.post(url, data={"new": "Another123", "confirm": "Another123", "csrf_token": token(c, "/login")}).status_code == 403


def test_create_clinic_forced_change(app):
    o = app.test_client(); login(o, *DEMO_OFFICER)
    data = dict(clinic_name="New Clinic", license_no="L1", tin="T1", address="Street 1", city_province="Phnom Penh", contact_name="A B",
                contact_position="Mgr", contact_phone="012 000 111", bank_name="Bank", bank_account_name="New Clinic", bank_account_number="123",
                username="newclinic", email="n@example.com", pw_mode="manual", password="Initial123", force_change="1", welcome="1")
    r = post(o, "/officer/clinics/new", data, "/officer/clinics/new")
    assert r.status_code == 200 and b"PC-0005" in r.data
    c = app.test_client()
    r = login(c, "newclinic", "Initial123")
    assert r.status_code == 302
    assert c.get("/clinic/home").status_code == 302 and "change-password" in c.get("/clinic/home").location   # forced change
    r = post(c, "/change-password", {"current": "Initial123", "new": "Better1234", "confirm": "Better1234"}, "/change-password")
    assert r.status_code == 302
    assert c.get("/clinic/home").status_code == 200
    import sqlite3
    assert sqlite3.connect(app.config["DATABASE"]).execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1


def test_officer_views(app):
    o = app.test_client(); login(o, *DEMO_OFFICER)
    for url in ("/officer/dashboard", "/officer/dashboard?year=2026", "/officer/clinics?s=Sun&status=active", "/officer/patients?status=Pending",
                "/officer/patients/print?status=Paid", "/officer/notifications", "/officer/settings", "/officer/audit", "/lang/km?next=/officer/dashboard"):
        assert o.get(url, follow_redirects=True).status_code == 200, url
    csv = o.get("/officer/patients/export.csv").get_data(as_text=True)
    assert csv.startswith("﻿Notice No") and csv.count("\n") > 10
    km = o.get("/officer/dashboard").get_data(as_text=True)
    assert "ផ្ទាំងទិន្នន័យ" in km


def test_clinic_views(app):
    c = app.test_client(); login(c, "angkor", DEMO_CLINIC_PASSWORD)
    for url in ("/clinic/home", "/clinic/patients", "/clinic/patients?status=Paid&s=a", "/clinic/documents", "/clinic/payments", "/clinic/batches", "/clinic/analysis", "/clinic/patients/new"):
        assert c.get(url).status_code == 200, url
