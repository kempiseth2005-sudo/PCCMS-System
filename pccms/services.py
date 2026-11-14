"""Business logic: claim state machine (Pending -> Outstanding -> Paid), notifications, analytics."""
from .core import audit, get_db, now, q, today

# Allowed transitions. A claim can only move forward, and only through a transmittal batch.
TRANSITIONS = {"document_submission": ("Pending", "Outstanding"), "payment_settlement": ("Outstanding", "Paid")}
NOTIF_FOR_BATCH = {"document_submission": "document_submitted", "payment_settlement": "payment_received"}


def notify(ntype, clinic_id, message, ref_type=None, ref_id=None):
    get_db().execute(
        "INSERT INTO notifications(clinic_id,type,message,ref_type,ref_id,created_at) VALUES (?,?,?,?,?,?)",
        (clinic_id, ntype, message, ref_type, ref_id, now()))


def add_tracking(claim_id, status, user_id, batch_id=None, note=None):
    get_db().execute(
        "INSERT INTO claim_trackings(claim_id,status,action_date,action_by_user_id,transmittal_batch_id,note) VALUES (?,?,?,?,?,?)",
        (claim_id, status, now(), user_id, batch_id, note))


def create_claim(clinic_id, user, d):
    db = get_db()
    ts = now()
    cur = db.execute(
        """INSERT INTO claims(claim_no,clinic_id,insured_name,patient_name,gender,age,diagnosis,claim_type,
           contact_number,admit_date,discharge_date,amount_cents,status,remark,created_by,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'Pending', ?,?,?,?)""",
        ("tmp-" + ts + str(clinic_id), clinic_id, d["insured_name"], d["patient_name"], d["gender"], d["age"],
         d["diagnosis"], d["claim_type"], d["contact_number"], d["admit_date"], d["discharge_date"] or None,
         d["amount_cents"], d["remark"], user["id"], ts, ts))
    cid = cur.lastrowid
    db.execute("UPDATE claims SET claim_no=? WHERE id=?", ("NTC-%s-%06d" % (ts[:4], cid), cid))
    add_tracking(cid, "Pending", user["id"], note="created")
    clinic = q("SELECT clinic_name FROM clinics WHERE id=?", (clinic_id,), one=True)
    notify("record_created", clinic_id, "%s: new record for %s" % (clinic["clinic_name"], d["patient_name"]), "claim", cid)
    audit("claim.create", "claim", cid, d["patient_name"])
    return cid


def update_claim(claim_id, d):
    get_db().execute(
        """UPDATE claims SET insured_name=?,patient_name=?,gender=?,age=?,diagnosis=?,claim_type=?,contact_number=?,
           admit_date=?,discharge_date=?,amount_cents=?,remark=?,updated_at=? WHERE id=? AND status='Pending'""",
        (d["insured_name"], d["patient_name"], d["gender"], d["age"], d["diagnosis"], d["claim_type"],
         d["contact_number"], d["admit_date"], d["discharge_date"] or None, d["amount_cents"], d["remark"], now(), claim_id))
    add_tracking(claim_id, "Pending", None, note="edited")
    audit("claim.update", "claim", claim_id)


def make_batch(clinic_id, user, batch_type, claim_ids, signed_by):
    """Atomically move the selected claims to the next status and create a transmittal batch.

    Returns the batch id, or None when any claim is not in the required source status or does not
    belong to the clinic (concurrent change / tampering); in that case nothing is written.
    """
    src, dst = TRANSITIONS[batch_type]
    db = get_db()
    ids = sorted({int(i) for i in claim_ids})
    if not ids:
        return None
    try:
        marks = ",".join("?" * len(ids))
        rows = db.execute(
            f"SELECT id, amount_cents FROM claims WHERE id IN ({marks}) AND clinic_id=? AND status=?",
            (*ids, clinic_id, src)).fetchall()
        if len(rows) != len(ids):
            db.rollback()
            return None
        ts = now()
        prefix = "DOC" if batch_type == "document_submission" else "PAY"
        clinic = db.execute("SELECT clinic_code FROM clinics WHERE id=?", (clinic_id,)).fetchone()
        seq = db.execute("SELECT COUNT(*) FROM transmittal_batches WHERE clinic_id=? AND batch_type=? AND substr(created_at,1,10)=?",
                         (clinic_id, batch_type, ts[:10])).fetchone()[0] + 1
        batch_no = "%s-%s-%s-%02d" % (prefix, clinic["clinic_code"], ts[:10].replace("-", ""), seq)
        total = sum(r["amount_cents"] for r in rows)
        cur = db.execute(
            "INSERT INTO transmittal_batches(batch_no,clinic_id,batch_type,claim_count,total_cents,signed_by,created_by,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (batch_no, clinic_id, batch_type, len(rows), total, signed_by, user["id"], ts))
        bid = cur.lastrowid
        for r in rows:
            res = db.execute("UPDATE claims SET status=?, updated_at=? WHERE id=? AND status=?", (dst, ts, r["id"], src))
            if res.rowcount != 1:
                db.rollback()
                return None
            db.execute("INSERT INTO batch_claims(batch_id,claim_id,amount_cents) VALUES (?,?,?)", (bid, r["id"], r["amount_cents"]))
            add_tracking(r["id"], dst, user["id"], bid, batch_no)
        cname = db.execute("SELECT clinic_name FROM clinics WHERE id=?", (clinic_id,)).fetchone()["clinic_name"]
        verb = "submitted documents for" if batch_type == "document_submission" else "received payment for"
        notify(NOTIF_FOR_BATCH[batch_type], clinic_id,
               "%s %s %d record(s), total $%.2f (%s)" % (cname, verb, len(rows), total / 100, batch_no), "batch", bid)
        audit("batch." + batch_type, "batch", bid, "%s %s->%s n=%d" % (batch_no, src, dst, len(rows)))
        db.commit()
        return bid
    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------------- analytics
def _where(clinic_id=None, year=None):
    cond, args = ["1=1"], []
    if clinic_id:
        cond.append("c.clinic_id=?"); args.append(clinic_id)
    if year:
        cond.append("substr(c.admit_date,1,4)=?"); args.append(str(year))
    return " AND ".join(cond), args


def analytics(clinic_id=None, year=None):
    w, a = _where(clinic_id, year)
    out = {}
    tot = {r["status"]: (r["n"], r["s"]) for r in q(
        f"SELECT status, COUNT(*) n, COALESCE(SUM(amount_cents),0) s FROM claims c WHERE {w} GROUP BY status", a)}
    out["status"] = {s: {"count": tot.get(s, (0, 0))[0], "cents": tot.get(s, (0, 0))[1]} for s in ("Pending", "Outstanding", "Paid")}
    out["total_cents"] = sum(v["cents"] for v in out["status"].values())
    out["total_count"] = sum(v["count"] for v in out["status"].values())
    out["reserve_cents"] = out["status"]["Pending"]["cents"] + out["status"]["Outstanding"]["cents"]
    out["avg_cents"] = out["total_cents"] // out["total_count"] if out["total_count"] else 0

    months = {}
    for r in q(f"SELECT substr(admit_date,1,7) m, status, SUM(amount_cents) s FROM claims c WHERE {w} GROUP BY m, status ORDER BY m", a):
        months.setdefault(r["m"], {"Pending": 0, "Outstanding": 0, "Paid": 0})[r["status"]] = r["s"]
    keys = sorted(months)[-12:]
    out["monthly"] = {"labels": keys, "series": [
        {"name": s, "values": [round(months[k][s] / 100, 2) for k in keys]} for s in ("Pending", "Outstanding", "Paid")]}

    def group(col, limit=8, join=""):
        return [{"label": r["k"], "value": round(r["s"] / 100, 2), "count": r["n"]} for r in q(
            f"SELECT {col} k, COUNT(*) n, SUM(c.amount_cents) s FROM claims c {join} WHERE {w} GROUP BY k ORDER BY s DESC LIMIT {limit}", a)]
    out["by_type"] = group("c.claim_type")
    out["by_insured"] = group("c.insured_name")
    out["by_diagnosis"] = group("c.diagnosis", 6)
    out["by_gender"] = group("c.gender", 3)
    out["by_location"] = group("cl.city_province", 8, "JOIN clinics cl ON cl.id=c.clinic_id")

    out["clinic_stats"] = [dict(r) for r in q(
        f"""SELECT cl.id, cl.clinic_code, cl.clinic_name, cl.city_province, COUNT(c.id) n,
            COALESCE(SUM(CASE WHEN c.status='Pending' THEN c.amount_cents END),0) pending,
            COALESCE(SUM(CASE WHEN c.status='Outstanding' THEN c.amount_cents END),0) outstanding,
            COALESCE(SUM(CASE WHEN c.status='Paid' THEN c.amount_cents END),0) paid
            FROM clinics cl LEFT JOIN claims c ON c.clinic_id=cl.id
            {'AND substr(c.admit_date,1,4)=?' if year else ''}
            {'WHERE cl.id=?' if clinic_id else ''}
            GROUP BY cl.id ORDER BY (pending+outstanding) DESC""",
        ([str(year)] if year else []) + ([clinic_id] if clinic_id else []))]

    out["aging"] = q(f"SELECT COUNT(*) n FROM claims c WHERE {w} AND c.status='Pending' AND c.created_at < datetime('now','+7 hours','-30 days')", a, one=True)["n"]
    r = q(f"""SELECT AVG(julianday(p.action_date)-julianday(o.action_date)) d FROM claims c
              JOIN claim_trackings o ON o.claim_id=c.id AND o.status='Outstanding'
              JOIN claim_trackings p ON p.claim_id=c.id AND p.status='Paid' WHERE {w}""", a, one=True)
    out["avg_settle_days"] = round(r["d"], 1) if r["d"] is not None else None
    out["years"] = [r["y"] for r in q("SELECT DISTINCT substr(admit_date,1,4) y FROM claims ORDER BY y DESC")]
    return out
