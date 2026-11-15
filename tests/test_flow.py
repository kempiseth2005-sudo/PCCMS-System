"""End-to-end tests: auth, RBAC, clinic isolation, officer review workflow, payments, password-reset approval, uploads, CSRF."""
import io
import re
import sqlite3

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


def db(app):
    con = sqlite3.connect(app.config["DATABASE"])
    con.row_factory = sqlite3.Row
    return con


def create_claim_with_file(client, patient="Flow Test"):
    data = claim_data(patient_name=patient)
    data["files"] = [(io.BytesIO(b"%PDF-1.4 ok"), "invoice.pdf")]
    data["doc_type"] = "Invoice/Receipt"
    data["csrf_token"] = token(client, "/clinic/patients/new")
    r = client.post("/clinic/patients/new", data=data, content_type="multipart/form-data")
    assert r.status_code == 302
    return r


def officer_submit_and_review(app, claim_id, action="approve", reason=""):
    o = app.test_client()
    login(o, *DEMO_OFFICER)
    r = post(o, "/officer/claims/%d/decision" % claim_id, {"action": action, "reason": reason}, "/officer/review")
    assert r.status_code == 302
    return o


def test_login_and_roles(app):
    c = app.test_client()
    assert c.get("/officer/dashboard").status_code == 302          # anonymous -> login
    assert login(c, "officer", "wrong").status_code == 200
    r = login(c, *DEMO_OFFICER)
    assert r.status_code == 302 and "/officer/dashboard" in r.location
    assert c.get("/officer/dashboard").status_code == 200
    assert c.get("/clinic/home").status_code == 403                 # RBAC
    for url in ("/officer/review", "/officer/payments", "/officer/claims/1/review"):
        assert c.get(url).status_code in (200, 404)

    c2 = app.test_client()
    login(c2, "sunrise", DEMO_CLINIC_PASSWORD)
    assert c2.get("/clinic/home").status_code == 200
    assert c2.get("/officer/dashboard").status_code == 403
    assert c2.get("/officer/review").status_code == 403
    assert c2.get("/officer/payments").status_code == 403
    assert c2.get("/officer/claims/1/review").status_code == 403


def test_csrf_required(app):
    c = app.test_client()
    assert c.post("/login", data={"username": "officer", "password": DEMO_OFFICER[1]}).status_code == 400


def test_lockout(app):
    c = app.test_client()
    for _ in range(5):
        login(c, "sunrise", "bad")
    assert login(c, "sunrise", DEMO_CLINIC_PASSWORD).status_code == 200   # still locked out


def test_full_review_workflow(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    create_claim_with_file(c)
    d = db(app)
    cl = d.execute("SELECT * FROM claims WHERE patient_name='Flow Test'").fetchone()
    assert cl["status"] == "Draft" and cl["amount_cents"] == 4550 and cl["claim_no"].startswith("NTC-")

    # a record without documents cannot be submitted
    post(c, "/clinic/patients/new", claim_data(patient_name="No File"), "/clinic/patients/new")
    nf = d.execute("SELECT id FROM claims WHERE patient_name='No File'").fetchone()["id"]
    r = post(c, "/clinic/documents", {"claim_id": nf}, "/clinic/documents")
    assert r.status_code == 200 and d.execute("SELECT status FROM claims WHERE id=?", (nf,)).fetchone()[0] == "Draft"

    # the clinic cannot decide or pay: officer endpoints are role-guarded
    assert post(c, "/officer/claims/%d/decision" % cl["id"], {"action": "approve"}, "/clinic/patients").status_code == 403
    assert post(c, "/officer/claims/%d/payment" % cl["id"], {"amount": "1.00"}, "/clinic/patients").status_code == 403

    # clinic submits the documents -> Submitted + slip + officer notification
    r = post(c, "/clinic/documents", {"claim_id": cl["id"], "signed_by": "Dr X"}, "/clinic/documents")
    assert r.status_code == 302 and "/slip" in r.location
    assert c.get(r.location).status_code == 200
    assert d.execute("SELECT status FROM claims WHERE id=?", (cl["id"],)).fetchone()[0] == "Submitted"
    # double submission is rejected (concurrency / replay)
    assert post(c, "/clinic/documents", {"claim_id": cl["id"]}, "/clinic/documents").status_code == 200
    # draft-only edit rule
    assert c.get("/clinic/patients/%d/edit" % cl["id"]).status_code == 302
    assert d.execute("SELECT type, audience FROM notifications WHERE type='document_submitted'").fetchone()["audience"] == "officer"

    # officer asks for more information -> Info Required + clinic notification
    o = officer_submit_and_review(app, cl["id"], action="request_info", reason="Need the original invoice")
    assert d.execute("SELECT status FROM claims WHERE id=?", (cl["id"],)).fetchone()[0] == "Info Required"
    assert d.execute("SELECT 1 FROM notifications WHERE type='info_requested' AND audience='clinic'").fetchone()

    # clinic answers the request (resubmit) -> back Under Review, old file replaced
    assert c.get("/clinic/claims/%d/resubmit" % cl["id"]).status_code == 200
    data = {"note": "Attached the original invoice", "files_0": [(io.BytesIO(b"%PDF-1.4 new"), "invoice2.pdf")],
            "csrf_token": token(c, "/clinic/claims/%d/resubmit" % cl["id"])}
    r = c.post("/clinic/claims/%d/resubmit" % cl["id"], data=data, content_type="multipart/form-data")
    assert r.status_code == 302
    assert d.execute("SELECT status FROM claims WHERE id=?", (cl["id"],)).fetchone()[0] == "Under Review"
    assert d.execute("SELECT superseded_at FROM claim_files WHERE claim_id=? AND original_name='invoice.pdf'", (cl["id"],)).fetchone()[0]
    assert d.execute("SELECT COUNT(*) FROM claim_files WHERE claim_id=? AND superseded_at IS NULL", (cl["id"],)).fetchone()[0] == 1

    # officer approves
    post(o, "/officer/claims/%d/decision" % cl["id"], {"action": "approve"}, "/officer/review")
    assert d.execute("SELECT status FROM claims WHERE id=?", (cl["id"],)).fetchone()[0] == "Approved"
    assert d.execute("SELECT 1 FROM notifications WHERE type='claim_approved' AND audience='clinic'").fetchone()

    # partial payment recorded by the officer only
    r = post(o, "/officer/claims/%d/payment" % cl["id"], {"amount": "10.00", "payment_date": "2026-11-10", "reference": "TRF1"}, "/officer/payments")
    assert r.status_code == 302
    row = d.execute("SELECT status, paid_cents FROM claims WHERE id=?", (cl["id"],)).fetchone()
    assert row["status"] == "Approved" and row["paid_cents"] == 1000
    # overpayment is rejected
    post(o, "/officer/claims/%d/payment" % cl["id"], {"amount": "999.00", "payment_date": "2026-11-10"}, "/officer/payments")
    assert d.execute("SELECT paid_cents FROM claims WHERE id=?", (cl["id"],)).fetchone()[0] == 1000
    # settle the remainder -> Paid
    post(o, "/officer/claims/%d/payment" % cl["id"], {"amount": "35.50", "payment_date": "2026-11-12", "reference": "TRF2"}, "/officer/payments")
    assert d.execute("SELECT status FROM claims WHERE id=?", (cl["id"],)).fetchone()[0] == "Paid"
    assert d.execute("SELECT 1 FROM notifications WHERE type='payment_recorded' AND audience='clinic'").fetchone()
    assert d.execute("SELECT COUNT(*) FROM payments WHERE claim_id=?", (cl["id"],)).fetchone()[0] == 2

    st = [x[0] for x in d.execute("SELECT status FROM claim_trackings WHERE claim_id=? ORDER BY id", (cl["id"],))]
    assert st[0] == "Draft" and st[-1] == "Paid" and "Info Required" in st
    j = c.get("/claims/%d/tracking" % cl["id"]).get_json()
    assert j["status"] == "Paid" and len(j["events"]) >= 5
    # clinic payments page lists the received payments
    assert c.get("/clinic/payments").status_code == 200


def test_reject_flow(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    create_claim_with_file(c, patient="Reject Me")
    d = db(app)
    cl = d.execute("SELECT id FROM claims WHERE patient_name='Reject Me'").fetchone()["id"]
    post(c, "/clinic/documents", {"claim_id": cl}, "/clinic/documents")

    o = officer_submit_and_review(app, cl, action="reject", reason="Not covered")
    assert d.execute("SELECT status FROM claims WHERE id=?", (cl,)).fetchone()[0] == "Rejected"
    assert d.execute("SELECT reason FROM claim_decisions WHERE claim_id=? AND action='reject'", (cl,)).fetchone()[0] == "Not covered"

    # rejected claims are terminal: no resubmit, no payment
    assert post(c, "/clinic/claims/%d/resubmit" % cl, {"note": "x"}, "/clinic/patients").status_code == 302
    r = post(o, "/officer/claims/%d/payment" % cl, {"amount": "1.00", "payment_date": "2026-11-10"}, "/officer/payments")
    assert r.status_code == 302
    assert d.execute("SELECT status FROM claims WHERE id=?", (cl,)).fetchone()[0] == "Rejected"
    assert d.execute("SELECT COUNT(*) FROM payments WHERE claim_id=?", (cl,)).fetchone()[0] == 0

    # a reason is required to reject / request info
    create_claim_with_file(c, patient="Reason Test")
    cl2 = d.execute("SELECT id FROM claims WHERE patient_name='Reason Test'").fetchone()["id"]
    post(c, "/clinic/documents", {"claim_id": cl2}, "/clinic/documents")
    assert post(o, "/officer/claims/%d/decision" % cl2, {"action": "reject"}, "/officer/review").status_code == 302
    assert d.execute("SELECT status FROM claims WHERE id=?", (cl2,)).fetchone()[0] == "Submitted"


def test_officer_batch_payment(app):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    create_claim_with_file(c, patient="Batch Pay")
    d = db(app)
    cl = d.execute("SELECT id FROM claims WHERE patient_name='Batch Pay'").fetchone()["id"]
    post(c, "/clinic/documents", {"claim_id": cl}, "/clinic/documents")
    o = officer_submit_and_review(app, cl, action="approve")

    r = post(o, "/officer/payments", {"claim_id": [cl], "payment_date": "2026-11-12", "reference": "TRF-B1"}, "/officer/payments")
    assert r.status_code == 302
    row = d.execute("SELECT status, paid_cents FROM claims WHERE id=?", (cl,)).fetchone()
    assert row["status"] == "Paid" and row["paid_cents"] == 4550
    bid = d.execute("SELECT id FROM transmittal_batches WHERE batch_type='payment_settlement'").fetchone()["id"]
    assert o.get("/officer/batches/%d/slip" % bid).status_code == 200
    assert d.execute("SELECT 1 FROM notifications WHERE type='payment_recorded' AND audience='clinic'").fetchone()


def test_queues_and_clinic_notifications(app):
    o = app.test_client()
    login(o, *DEMO_OFFICER)
    assert o.get("/officer/review").status_code == 200
    assert o.get("/officer/payments").status_code == 200
    assert o.get("/officer/review?status=Submitted").status_code == 200
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    assert c.get("/clinic/notifications").status_code == 200
    assert c.get("/clinic/notifications?unread=1").status_code == 200


def test_clinic_isolation(app):
    d = db(app)
    other = d.execute("SELECT c.id FROM claims c JOIN clinics cl ON cl.id=c.clinic_id WHERE cl.clinic_code='PC-0002' LIMIT 1").fetchone()[0]
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    assert c.get("/claims/%d" % other).status_code == 404
    assert c.get("/claims/%d/tracking" % other).status_code == 404
    assert c.get("/clinic/patients/%d/edit" % other).status_code == 404
    assert c.get("/clinic/claims/%d/resubmit" % other).status_code == 404
    before = d.execute("SELECT status FROM claims WHERE id=?", (other,)).fetchone()[0]
    r = post(c, "/clinic/documents", {"claim_id": other}, "/clinic/documents")
    assert r.status_code == 200                                      # rejected, stays on page
    assert d.execute("SELECT status FROM claims WHERE id=?", (other,)).fetchone()[0] == before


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
    data["doc_type"] = "Lab Result"
    data["csrf_token"] = token(c, "/clinic/patients/new")
    r = c.post("/clinic/patients/new", data=data, content_type="multipart/form-data")
    assert r.status_code == 302
    cid_ = db(app).execute("SELECT id FROM claims WHERE patient_name='Upload Test'").fetchone()[0]
    names = [x[0] for x in db(app).execute("SELECT original_name FROM claim_files WHERE claim_id=?", (cid_,))]
    assert names == ["report.pdf"]                                  # exe + fake pdf rejected
    assert db(app).execute("SELECT doc_type FROM claim_files WHERE claim_id=?", (cid_,)).fetchone()[0] == "Lab Result"


def test_password_reset_requires_approval(app):
    c = app.test_client()
    r = post(c, "/forgot", {"email": "riverside@example.com"}, "/forgot")
    assert r.status_code == 302
    url = r.location
    assert c.post(url, data={"new": "NewPass123", "confirm": "NewPass123", "csrf_token": token(c, "/login")}).status_code == 403  # not approved yet
    o = app.test_client(); login(o, *DEMO_OFFICER)
    assert "riverside" in o.get("/officer/notifications?type=password_request").get_data(as_text=True).lower()
    rid = db(app).execute("SELECT id FROM password_requests").fetchone()[0]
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
    assert sqlite3.connect(app.config["DATABASE"]).execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1


def test_officer_views(app):
    o = app.test_client(); login(o, *DEMO_OFFICER)
    for url in ("/officer/dashboard", "/officer/dashboard?year=2026", "/officer/review", "/officer/review?status=Info Required",
                "/officer/payments", "/officer/clinics?s=Sun&status=active", "/officer/patients?status=Submitted",
                "/officer/patients/print?status=Paid", "/officer/notifications", "/officer/settings", "/officer/audit", "/lang/km?next=/officer/dashboard"):
        assert o.get(url, follow_redirects=True).status_code == 200, url
    csv = o.get("/officer/patients/export.csv").get_data(as_text=True)
    assert csv.startswith("﻿Notice No") and csv.count("\n") > 10
    km = o.get("/officer/dashboard").get_data(as_text=True)
    assert "ផ្ទាំងទិន្នន័យ" in km


def test_clinic_views(app):
    c = app.test_client(); login(c, "angkor", DEMO_CLINIC_PASSWORD)
    for url in ("/clinic/home", "/clinic/patients", "/clinic/patients?status=Paid&s=a", "/clinic/documents", "/clinic/payments",
                "/clinic/notifications", "/clinic/batches", "/clinic/patients/new", "/clinic/home?year=2026"):
        assert c.get(url).status_code == 200, url
    assert c.get("/clinic/analysis").status_code == 302          # merged into the dashboard


def _submitted_claim(app, name):
    c = app.test_client()
    login(c, "sunrise", DEMO_CLINIC_PASSWORD)
    create_claim_with_file(c, patient=name)
    d = db(app)
    cid = d.execute("SELECT id FROM claims WHERE patient_name=?", (name,)).fetchone()["id"]
    post(c, "/clinic/documents", {"claim_id": cid, "signed_by": "Dr X"}, "/clinic/documents")
    o = app.test_client()
    login(o, *DEMO_OFFICER)
    return d, o, cid


def test_partial_approval_caps_payment(app):
    d, o, cid = _submitted_claim(app, "Partial Approve")      # claimed $45.50
    # approving less than claimed requires a reason
    post(o, "/officer/claims/%d/decision" % cid, {"action": "approve", "approved_amount": "30.00"}, "/officer/review")
    assert d.execute("SELECT status FROM claims WHERE id=?", (cid,)).fetchone()[0] == "Submitted"
    post(o, "/officer/claims/%d/decision" % cid, {"action": "approve", "approved_amount": "30.00", "reason": "Cosmetic item excluded"}, "/officer/review")
    row = d.execute("SELECT status, approved_cents, amount_cents FROM claims WHERE id=?", (cid,)).fetchone()
    assert (row["status"], row["approved_cents"], row["amount_cents"]) == ("Approved", 3000, 4550)
    assert d.execute("SELECT 1 FROM notifications WHERE type='claim_approved' AND audience='clinic' AND message LIKE '%30.00%'").fetchone()
    # cannot pay more than the approved amount, even though less than claimed
    post(o, "/officer/claims/%d/payment" % cid, {"amount": "40.00", "payment_date": "2026-11-10"}, "/officer/payments")
    assert d.execute("SELECT paid_cents FROM claims WHERE id=?", (cid,)).fetchone()[0] == 0
    # paying exactly the approved amount settles the claim
    post(o, "/officer/claims/%d/payment" % cid, {"amount": "30.00", "payment_date": "2026-11-10", "reference": "T1"}, "/officer/payments")
    row = d.execute("SELECT status, paid_cents FROM claims WHERE id=?", (cid,)).fetchone()
    assert (row["status"], row["paid_cents"]) == ("Paid", 3000)


def test_approved_amount_validation_and_default(app):
    d, o, cid = _submitted_claim(app, "Approve Default")
    for bad in ("0", "-5", "abc", "45.51"):                    # zero, negative, junk, more than claimed
        post(o, "/officer/claims/%d/decision" % cid, {"action": "approve", "approved_amount": bad, "reason": "x"}, "/officer/review")
        assert d.execute("SELECT status FROM claims WHERE id=?", (cid,)).fetchone()[0] == "Submitted", bad
    post(o, "/officer/claims/%d/decision" % cid, {"action": "approve"}, "/officer/review")      # blank = full amount
    row = d.execute("SELECT status, approved_cents FROM claims WHERE id=?", (cid,)).fetchone()
    assert (row["status"], row["approved_cents"]) == ("Approved", 4550)


def test_migration_upgrades_old_database_idempotently(tmp_path):
    from pccms.migrations import LATEST, migrate
    con = sqlite3.connect(tmp_path / "old.sqlite3")
    con.executescript("""CREATE TABLE claims (id INTEGER PRIMARY KEY, amount_cents INTEGER NOT NULL, paid_cents INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL);
        INSERT INTO claims(amount_cents,paid_cents,status) VALUES (1000,0,'Approved'),(2000,2000,'Paid'),(3000,0,'Draft'),(4000,0,'Rejected');""")
    assert migrate(con) == [1]
    got = dict(con.execute("SELECT status, approved_cents FROM claims").fetchall())
    assert got == {"Approved": 1000, "Paid": 2000, "Draft": None, "Rejected": None}
    assert con.execute("PRAGMA user_version").fetchone()[0] == LATEST
    con.execute("UPDATE claims SET approved_cents=700 WHERE status='Approved'")                  # officer-set value must survive a re-run
    assert migrate(con) == []
    assert con.execute("SELECT approved_cents FROM claims WHERE status='Approved'").fetchone()[0] == 700
