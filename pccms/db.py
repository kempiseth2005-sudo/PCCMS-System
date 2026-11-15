"""Database initialisation and demo seed data."""
import random
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import click
from flask import current_app
from flask.cli import with_appcontext
from werkzeug.security import generate_password_hash

from .core import CLAIM_TYPES, INSURED_COMPANIES, TZ
from .migrations import migrate

SCHEMA = Path(__file__).with_name("schema.sql")

DEMO_OFFICER = ("officer", "Officer@2026")
DEMO_CLINIC_PASSWORD = "Clinic@2026"

CLINICS = [
    ("Sunrise Polyclinic", "Phnom Penh", "sunrise"),
    ("Riverside International Clinic", "Phnom Penh", "riverside"),
    ("Angkor Family Hospital", "Siem Reap", "angkor"),
    ("Mekong Care Medical Center", "Kampong Cham", "mekong"),
]
FIRST = ["Sokha", "Dara", "Vanna", "Srey", "Rithy", "Chantha", "Bopha", "Sophea", "Pich", "Kosal", "Maly", "Vibol", "Sreymom", "Narith", "Channary"]
LAST = ["Chea", "Sok", "Kim", "Heng", "Lim", "Ly", "Mao", "Ouk", "Pov", "Seng", "Tan", "Yim"]
DIAG = ["Acute gastroenteritis", "Upper respiratory infection", "Dengue fever", "Hypertension", "Type 2 diabetes follow-up",
        "Lower back pain", "Acute bronchitis", "Urinary tract infection", "Fractured wrist", "Annual health check", "Influenza vaccination"]


def connect(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def init_db(path):
    con = connect(path)
    con.executescript(SCHEMA.read_text())
    migrate(con)
    defaults = {
        "company_name": "People & Partners Insurance PLC",
        "history": "Founded to protect individuals and organisations in Cambodia against unexpected medical and accident costs. "
                   "Our Medical Claims Department works with panel clinics so insured members receive treatment with little or no upfront payment.",
        "hotline": "+855 23 000 000",
        "address": "Head Office, Phnom Penh, Kingdom of Cambodia",
        "services": "Group health insurance • Personal accident • Medical check-up programmes • Vaccination cover",
        "policy": "Coverage follows each member's policy schedule. Panel clinics must confirm coverage, deductible and diagnosis with Medical Claims before treatment, "
                  "and send original hard documents for verification to prevent fraud.",
    }
    for k, v in defaults.items():
        con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)", (k, v))
    con.commit()
    return con


def seed_demo(con, claims_per_clinic=45, seed=2026, uploads_dir=None):
    """Create demo clinics, users and consistent claim histories. Passwords are DEMO ONLY.

    Claims are spread over the full lifecycle: Draft, Submitted, Under Review, Info Required,
    Approved (some partially paid), Paid and Rejected, with decisions, payments and transmittal batches.
    When uploads_dir is given, small placeholder PDFs are written so files are downloadable.
    """
    rnd = random.Random(seed)
    ts0 = datetime.now(TZ)
    fmt = lambda d: d.strftime("%Y-%m-%d %H:%M:%S")
    con.execute("INSERT OR IGNORE INTO users(username,email,password_hash,role,created_at) VALUES (?,?,?,?,?)",
                (DEMO_OFFICER[0], "claims@example.com", generate_password_hash(DEMO_OFFICER[1]), "claims_officer", fmt(ts0)))
    officer_id = con.execute("SELECT id FROM users WHERE username=?", (DEMO_OFFICER[0],)).fetchone()["id"]
    INFO_REASONS = ["Please provide the original invoice for verification.",
                    "The lab result scan is unreadable; please resend a clear copy.",
                    "The discharge summary is missing from the submission."]
    REJECT_REASONS = ["Treatment is not covered by the member's policy schedule.",
                      "Duplicate of an earlier claim.",
                      "The policy was not active on the admission date."]
    DOC_TYPES_SEED = ("Invoice/Receipt", "Lab Result", "Prescription", "Discharge Summary", "Medical Report")
    for idx, (name, city, uname) in enumerate(CLINICS, 1):
        code = "PC-%04d" % idx
        con.execute("""INSERT OR IGNORE INTO clinics(clinic_code,clinic_name,license_no,tin,address,city_province,contact_name,contact_position,
                       contact_phone,bank_name,bank_account_name,bank_account_number,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'active', ?)""",
                    (code, name, "MOH-%05d" % (1000 + idx), "K00%07d" % (3000 + idx), "No. %d, Street %d" % (10 * idx, 100 + idx), city,
                     rnd.choice(FIRST) + " " + rnd.choice(LAST), "Claims Coordinator", "012 345 %03d" % (100 + idx), "Demo Bank",
                     name, "000100%06d" % (200 + idx), fmt(ts0 - timedelta(days=200))))
        cid = con.execute("SELECT id FROM clinics WHERE clinic_code=?", (code,)).fetchone()["id"]
        con.execute("INSERT OR IGNORE INTO users(clinic_id,username,email,password_hash,role,created_at) VALUES (?,?,?,?,?,?)",
                    (cid, uname, "%s@example.com" % uname, generate_password_hash(DEMO_CLINIC_PASSWORD), "clinic_admin", fmt(ts0)))
        uid = con.execute("SELECT id FROM users WHERE username=?", (uname,)).fetchone()["id"]
        if con.execute("SELECT COUNT(*) FROM claims WHERE clinic_id=?", (cid,)).fetchone()[0]:
            continue
        batches = {}
        for _ in range(claims_per_clinic):
            created = ts0 - timedelta(days=rnd.randint(1, 170), hours=rnd.randint(0, 20))
            admit = created - timedelta(days=rnd.randint(0, 3))
            disch = admit + timedelta(days=rnd.choice([0, 0, 1, 2, 4]))
            ctype = rnd.choices(CLAIM_TYPES, weights=[40, 15, 12, 8, 15, 10])[0]
            amount = int(rnd.uniform(15, 150 if ctype == "Outpatient" else 1800) * 100)
            age_days = (ts0 - created).days
            if age_days < 20 and rnd.random() < .8:
                status = "Draft"
            else:
                status = rnd.choices(["Draft", "Submitted", "Under Review", "Info Required", "Approved", "Paid", "Rejected"],
                                     [10, 15, 12, 8, 15, 30, 10])[0]
            submitted_at = decided_at = None
            paid_cents = 0
            cur = con.execute("""INSERT INTO claims(claim_no,clinic_id,insured_name,patient_name,gender,age,diagnosis,claim_type,contact_number,
                admit_date,discharge_date,amount_cents,paid_cents,status,remark,submitted_at,decided_at,created_by,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("tmp%d" % rnd.getrandbits(40), cid, rnd.choice(INSURED_COMPANIES), rnd.choice(FIRST) + " " + rnd.choice(LAST),
                 rnd.choice(["Female", "Male"]), rnd.randint(1, 70), rnd.choice(DIAG), ctype, "01%d %03d %03d" % (rnd.randint(0, 9), rnd.randint(0, 999), rnd.randint(0, 999)),
                 admit.strftime("%Y-%m-%d"), disch.strftime("%Y-%m-%d"), amount, paid_cents, status, None,
                 submitted_at, decided_at, uid, fmt(created), fmt(created)))
            clid = cur.lastrowid
            con.execute("UPDATE claims SET claim_no=? WHERE id=?", ("NTC-%s-%06d" % (created.year, clid), clid))
            con.execute("INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id,note) VALUES (?,?,?,?,?)", (clid, "Draft", fmt(created), uid, "created"))

            # supporting documents (placeholder PDFs)
            if status != "Draft" or rnd.random() < .5:
                for _ in range(rnd.randint(1, 3)):
                    dt = rnd.choice(DOC_TYPES_SEED)
                    stored = "seed-%09d.pdf" % rnd.getrandbits(36)
                    if uploads_dir:
                        Path(uploads_dir, stored).write_bytes(b"%PDF-1.4\n%% PCCMS demo document\n")
                    con.execute("INSERT INTO claim_files(claim_id,original_name,stored_name,size_bytes,doc_type,uploaded_by,uploaded_at) VALUES (?,?,?,?,?,?,?)",
                                (clid, dt.replace("/", " ").lower() + ".pdf", stored, 2048, dt, uid, fmt(created + timedelta(hours=1))))

            steps = []
            if status != "Draft":
                when = min(created + timedelta(days=rnd.randint(2, 12)), ts0 - timedelta(hours=1))
                submitted_at = fmt(when)
                key = ("document_submission", when.strftime("%Y-%m-%d"))
                if key not in batches:
                    n = sum(1 for k in batches if k[0] == "document_submission" and k[1][:10] == key[1]) + 1
                    bno = "DOC-%s-%s-%02d" % (code, key[1].replace("-", ""), n)
                    bc = con.execute("INSERT INTO transmittal_batches(batch_no,clinic_id,batch_type,claim_count,total_cents,signed_by,created_by,created_at) VALUES (?,?,?,0,0,?,?,?)",
                                     (bno, cid, "document_submission", "Demo Clinic Staff", uid, fmt(when)))
                    batches[key] = bc.lastrowid
                bid = batches[key]
                con.execute("INSERT INTO batch_claims(batch_id,claim_id,amount_cents) VALUES (?,?,?)", (bid, clid, amount))
                con.execute("UPDATE transmittal_batches SET claim_count=claim_count+1,total_cents=total_cents+? WHERE id=?", (amount, bid))
                con.execute("INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id,transmittal_batch_id,note) VALUES (?,?,?,?,?,?)",
                            (clid, "Submitted", submitted_at, uid, bid, ""))
                con.execute("UPDATE claims SET submitted_at=? WHERE id=?", (submitted_at, clid))
            if status in ("Under Review", "Info Required", "Approved", "Paid", "Rejected"):
                when = min(datetime.strptime(submitted_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ) + timedelta(days=rnd.randint(1, 5)), ts0 - timedelta(hours=1))
                con.execute("INSERT INTO claim_decisions(claim_id,action,reason,decided_by,decided_at) VALUES (?,?,?,?,?)",
                            (clid, "start_review", None, officer_id, fmt(when)))
                con.execute("INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id,note) VALUES (?,?,?,?,'')",
                            (clid, "Under Review", fmt(when), officer_id))
            if status == "Info Required":
                when = min(ts0 - timedelta(days=rnd.randint(1, 10)), ts0 - timedelta(hours=1))
                reason = rnd.choice(INFO_REASONS)
                con.execute("INSERT INTO claim_decisions(claim_id,action,reason,decided_by,decided_at) VALUES (?,?,?,?,?)",
                            (clid, "request_info", reason, officer_id, fmt(when)))
                con.execute("INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id,note) VALUES (?,?,?,?,?)",
                            (clid, "Info Required", fmt(when), officer_id, reason))
                con.execute("UPDATE claims SET decided_at=? WHERE id=?", (fmt(when), clid))
            if status in ("Approved", "Paid", "Rejected"):
                when = min(ts0 - timedelta(days=rnd.randint(0, 30)), ts0 - timedelta(hours=1))
                action, reason = ("approve", None) if status != "Rejected" else ("reject", rnd.choice(REJECT_REASONS))
                con.execute("INSERT INTO claim_decisions(claim_id,action,reason,decided_by,decided_at) VALUES (?,?,?,?,?)",
                            (clid, action, reason, officer_id, fmt(when)))
                con.execute("INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id,note) VALUES (?,?,?,?,?)",
                            (clid, status, fmt(when), officer_id, reason))
                con.execute("UPDATE claims SET decided_at=? WHERE id=?", (fmt(when), clid))
            if status == "Paid":
                parts = [amount] if rnd.random() < .6 else [amount // 2, amount - amount // 2]
                for j, part in enumerate(parts):
                    when = min(ts0 - timedelta(days=rnd.randint(1, 25) - j * 3, hours=rnd.randint(0, 8)), ts0 - timedelta(hours=1))
                    con.execute("INSERT INTO payments(claim_id,amount_cents,payment_date,reference,recorded_by,created_at) VALUES (?,?,?,?,?,?)",
                                (clid, part, when.strftime("%Y-%m-%d"), "TRF%06d" % rnd.randint(1, 999999), officer_id, fmt(when)))
                con.execute("UPDATE claims SET paid_cents=? WHERE id=?", (amount, clid))
                key = ("payment_settlement", ts0.strftime("%Y-%m-%d"))
                if key not in batches:
                    n = sum(1 for k in batches if k[0] == "payment_settlement" and k[1][:10] == key[1]) + 1
                    bno = "PAY-%s-%s-%02d" % (code, key[1].replace("-", ""), n)
                    bc = con.execute("INSERT INTO transmittal_batches(batch_no,clinic_id,batch_type,claim_count,total_cents,signed_by,created_by,created_at) VALUES (?,?,?,0,0,?,?,?)",
                                     (bno, cid, "payment_settlement", "Demo Officer", officer_id, fmt(ts0 - timedelta(hours=1))))
                    batches[key] = bc.lastrowid
                bid = batches[key]
                con.execute("INSERT INTO batch_claims(batch_id,claim_id,amount_cents) VALUES (?,?,?)", (bid, clid, amount))
                con.execute("UPDATE transmittal_batches SET claim_count=claim_count+1,total_cents=total_cents+? WHERE id=?", (amount, bid))
                con.execute("INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id,transmittal_batch_id,note) VALUES (?,?,?,?,?,'')",
                            (clid, "Paid", fmt(ts0 - timedelta(hours=1)), officer_id, bid))
            if status == "Approved" and rnd.random() < .3:
                part = amount // 3
                when = min(ts0 - timedelta(days=rnd.randint(0, 6)), ts0 - timedelta(hours=1))
                con.execute("INSERT INTO payments(claim_id,amount_cents,payment_date,reference,recorded_by,created_at) VALUES (?,?,?,?,?,?)",
                            (clid, part, when.strftime("%Y-%m-%d"), "TRF%06d" % rnd.randint(1, 999999), officer_id, fmt(when)))
                con.execute("INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id,note) VALUES (?,?,?,?,?)",
                            (clid, "Approved", fmt(when), officer_id, "partial payment $%.2f" % (part / 100)))
                con.execute("UPDATE claims SET paid_cents=? WHERE id=?", (part, clid))
    con.execute("UPDATE claims SET approved_cents=amount_cents WHERE approved_cents IS NULL AND status IN ('Approved','Paid')")
    con.commit()


@click.command("init-db")
@click.option("--seed", is_flag=True, help="Also create demo clinics, users and claims (demo passwords!).")
@with_appcontext
def init_db_command(seed):
    con = init_db(current_app.config["DATABASE"])
    if seed:
        seed_demo(con, uploads_dir=current_app.config["UPLOAD_DIR"])
        click.echo("Demo data created. Officer: %s / %s ; clinics (sunrise, riverside, angkor, mekong): %s"
                   % (*DEMO_OFFICER, DEMO_CLINIC_PASSWORD))
    con.close()
    click.echo("Database ready.")
