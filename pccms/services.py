"""Business logic: claim state machine, officer decisions, payments, notifications, analytics.

Lifecycle: Draft -> Submitted -> Under Review -> (Info Required -> Under Review)* -> Approved/Rejected -> Paid.
- The clinic moves Draft -> Submitted through a signed transmittal batch (documents to the insurer).
- Only claims officers make decisions (approve / reject / request more information).
- Only claims officers record payments; a claim becomes Paid when the recorded payments cover the amount.
"""
from .core import STATUSES, audit, get_db, now, q

# Clinic submission: allowed transitions, moved only through a signed transmittal batch.
TRANSITIONS = {"document_submission": ("Draft", "Submitted")}
NOTIF_FOR_BATCH = {"document_submission": "document_submitted"}

# Officer decisions: action -> (allowed source statuses, resulting status, reason required)
DECISIONS = {
    "start_review": (("Submitted",), "Under Review", False),
    "request_info": (("Submitted", "Under Review"), "Info Required", True),
    "approve": (("Submitted", "Under Review"), "Approved", False),
    "reject": (("Submitted", "Under Review"), "Rejected", True),
}
CLINIC_NOTIF_FOR_DECISION = {"request_info": "info_requested", "approve": "claim_approved", "reject": "claim_rejected"}


def notify(ntype, clinic_id, message, ref_type=None, ref_id=None, audience="officer"):
    get_db().execute(
        "INSERT INTO notifications(clinic_id,audience,type,message,ref_type,ref_id,created_at) VALUES (?,?,?,?,?,?,?)",
        (clinic_id, audience, ntype, message, ref_type, ref_id, now()))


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
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'Draft', ?,?,?,?)""",
        ("tmp-" + ts + str(clinic_id), clinic_id, d["insured_name"], d["patient_name"], d["gender"], d["age"],
         d["diagnosis"], d["claim_type"], d["contact_number"], d["admit_date"], d["discharge_date"] or None,
         d["amount_cents"], d["remark"], user["id"], ts, ts))
    cid = cur.lastrowid
    db.execute("UPDATE claims SET claim_no=? WHERE id=?", ("NTC-%s-%06d" % (ts[:4], cid), cid))
    add_tracking(cid, "Draft", user["id"], note="created")
    clinic = q("SELECT clinic_name FROM clinics WHERE id=?", (clinic_id,), one=True)
    notify("record_created", clinic_id, "%s: new record for %s" % (clinic["clinic_name"], d["patient_name"]), "claim", cid)
    audit("claim.create", "claim", cid, d["patient_name"])
    return cid


def update_claim(claim_id, d):
    get_db().execute(
        """UPDATE claims SET insured_name=?,patient_name=?,gender=?,age=?,diagnosis=?,claim_type=?,contact_number=?,
           admit_date=?,discharge_date=?,amount_cents=?,remark=?,updated_at=? WHERE id=? AND status='Draft'""",
        (d["insured_name"], d["patient_name"], d["gender"], d["age"], d["diagnosis"], d["claim_type"],
         d["contact_number"], d["admit_date"], d["discharge_date"] or None, d["amount_cents"], d["remark"], now(), claim_id))
    add_tracking(claim_id, "Draft", None, note="edited")
    audit("claim.update", "claim", claim_id)


def make_batch(clinic_id, user, batch_type, claim_ids, signed_by):
    """Atomically submit the selected Draft claims (documents to the insurer) and create a transmittal batch.

    Returns (batch_id, None) on success or (None, error_key) when any claim is not Draft, does not belong
    to the clinic, or has no supporting documents; in that case nothing is written.
    """
    src, dst = TRANSITIONS[batch_type]
    db = get_db()
    ids = sorted({int(i) for i in claim_ids})
    if not ids:
        return None, "nothing_selected"
    try:
        marks = ",".join("?" * len(ids))
        rows = db.execute(
            f"SELECT id, amount_cents FROM claims WHERE id IN ({marks}) AND clinic_id=? AND status=?",
            (*ids, clinic_id, src)).fetchall()
        if len(rows) != len(ids):
            db.rollback()
            return None, "batch_conflict"
        # document requirement: every submitted claim must carry at least one current file
        counts = {r["claim_id"]: r["n"] for r in db.execute(
            f"SELECT claim_id, COUNT(*) n FROM claim_files WHERE claim_id IN ({marks}) AND superseded_at IS NULL GROUP BY claim_id", ids)}
        if any(counts.get(i, 0) == 0 for i in ids):
            db.rollback()
            return None, "submit_needs_files"
        ts = now()
        clinic = db.execute("SELECT clinic_code, clinic_name FROM clinics WHERE id=?", (clinic_id,)).fetchone()
        seq = db.execute("SELECT COUNT(*) FROM transmittal_batches WHERE clinic_id=? AND batch_type=? AND substr(created_at,1,10)=?",
                         (clinic_id, batch_type, ts[:10])).fetchone()[0] + 1
        batch_no = "%s-%s-%s-%02d" % ("DOC", clinic["clinic_code"], ts[:10].replace("-", ""), seq)
        total = sum(r["amount_cents"] for r in rows)
        cur = db.execute(
            "INSERT INTO transmittal_batches(batch_no,clinic_id,batch_type,claim_count,total_cents,signed_by,created_by,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (batch_no, clinic_id, batch_type, len(rows), total, signed_by, user["id"], ts))
        bid = cur.lastrowid
        for r in rows:
            res = db.execute("UPDATE claims SET status=?, submitted_at=?, updated_at=? WHERE id=? AND status=?",
                             (dst, ts, ts, r["id"], src))
            if res.rowcount != 1:
                db.rollback()
                return None, "batch_conflict"
            db.execute("INSERT INTO batch_claims(batch_id,claim_id,amount_cents) VALUES (?,?,?)", (bid, r["id"], r["amount_cents"]))
            add_tracking(r["id"], dst, user["id"], bid, batch_no)
        notify(NOTIF_FOR_BATCH[batch_type], clinic_id,
               "%s submitted documents for %d record(s), total $%.2f (%s)" % (clinic["clinic_name"], len(rows), total / 100, batch_no), "batch", bid)
        audit("batch." + batch_type, "batch", bid, "%s %s->%s n=%d" % (batch_no, src, dst, len(rows)))
        db.commit()
        return bid, None
    except Exception:
        db.rollback()
        raise


def payable_cents(c):
    """Amount the insurer owes on a claim: the approved amount (falls back to the claimed amount for legacy rows)."""
    return c["approved_cents"] if c["approved_cents"] is not None else c["amount_cents"]


def decide(claim_id, user, action, reason, approved_cents=None):
    """Claims-officer decision on a claim. Returns an error key or None.

    On approve, approved_cents (default: the full claimed amount) must be within 1..claimed; approving less
    than claimed requires a reason.
    """
    spec = DECISIONS.get(action)
    if spec is None:
        return "invalid_action"
    srcs, dst, need_reason = spec
    db = get_db()
    c = db.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
    if c is None or c["status"] not in srcs:
        return "bad_state"
    if need_reason and not reason:
        return "reason_required"
    approved = None
    if action == "approve":
        approved = c["amount_cents"] if approved_cents is None else approved_cents
        if approved <= 0 or approved > c["amount_cents"]:
            return "invalid_approved_amount"
        if approved < c["amount_cents"] and not reason:
            return "reason_required"
    ts = now()
    db.execute("INSERT INTO claim_decisions(claim_id,action,reason,decided_by,decided_at) VALUES (?,?,?,?,?)",
               (claim_id, action, reason or None, user["id"], ts))
    if approved is not None:
        db.execute("UPDATE claims SET status=?, approved_cents=?, decided_at=?, updated_at=? WHERE id=?", (dst, approved, ts, ts, claim_id))
    else:
        db.execute("UPDATE claims SET status=?, decided_at=?, updated_at=? WHERE id=?", (dst, ts, ts, claim_id))
    add_tracking(claim_id, dst, user["id"], note=reason or None)
    ntype = CLINIC_NOTIF_FOR_DECISION.get(action)
    if ntype:
        what = {"info_requested": "more information requested: %s" % reason,
                "claim_approved": "approved" if approved == c["amount_cents"] else
                                  "approved $%.2f of $%.2f claimed: %s" % ((approved or 0) / 100, c["amount_cents"] / 100, reason),
                "claim_rejected": "rejected: %s" % reason}[ntype]
        notify(ntype, c["clinic_id"], "Claim %s (%s): %s" % (c["claim_no"], c["patient_name"], what),
               "claim", claim_id, audience="clinic")
    audit("claim." + action, "claim", claim_id, reason[:200] if reason else None)
    db.commit()
    return None


def resubmit(claim_id, user, note):
    """Clinic answers an information request; the claim goes back to Under Review."""
    db = get_db()
    c = db.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
    if c is None or c["status"] != "Info Required":
        return "bad_state"
    ts = now()
    db.execute("INSERT INTO claim_decisions(claim_id,action,reason,decided_by,decided_at) VALUES (?,?,?,?,?)",
               (claim_id, "resubmit", note or None, user["id"], ts))
    db.execute("UPDATE claims SET status='Under Review', decided_at=NULL, updated_at=? WHERE id=?", (ts, claim_id))
    add_tracking(claim_id, "Under Review", user["id"], note=note or None)
    clinic_name = db.execute("SELECT clinic_name FROM clinics WHERE id=?", (c["clinic_id"],)).fetchone()["clinic_name"]
    notify("resubmitted", c["clinic_id"], "%s resubmitted documents for claim %s (%s)" % (clinic_name, c["claim_no"], c["patient_name"]),
           "claim", claim_id)
    audit("claim.resubmit", "claim", claim_id)
    db.commit()
    return None


def record_payment(claim_id, user, amount_cents, payment_date, reference, note=None):
    """Claims officer records a (possibly partial) payment. Fully paid claims become Paid."""
    db = get_db()
    c = db.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
    if c is None or c["status"] != "Approved":
        return "payment_not_allowed"
    due = payable_cents(c)
    remaining = due - c["paid_cents"]
    if amount_cents <= 0 or amount_cents > remaining:
        return "payment_too_much"
    ts = now()
    db.execute("INSERT INTO payments(claim_id,amount_cents,payment_date,reference,note,recorded_by,created_at) VALUES (?,?,?,?,?,?,?)",
               (claim_id, amount_cents, payment_date, reference or None, note, user["id"], ts))
    paid = c["paid_cents"] + amount_cents
    if paid >= due:
        db.execute("UPDATE claims SET status='Paid', paid_cents=?, updated_at=? WHERE id=?", (paid, ts, claim_id))
        add_tracking(claim_id, "Paid", user["id"], note="payment $%.2f%s" % (amount_cents / 100, " (%s)" % reference if reference else ""))
    else:
        db.execute("UPDATE claims SET paid_cents=?, updated_at=? WHERE id=?", (paid, ts, claim_id))
        add_tracking(claim_id, "Approved", user["id"], note="partial payment $%.2f%s" % (amount_cents / 100, " (%s)" % reference if reference else ""))
    notify("payment_recorded", c["clinic_id"], "Claim %s (%s): payment $%.2f recorded%s"
           % (c["claim_no"], c["patient_name"], amount_cents / 100, " ref %s" % reference if reference else ""),
           "claim", claim_id, audience="clinic")
    audit("payment.record", "claim", claim_id, "$%.2f ref=%s" % (amount_cents / 100, reference))
    db.commit()
    return None


def pay_batch(user, claim_ids, payment_date, reference):
    """Claims officer settles several approved claims at once: one PAY batch per clinic, full remaining each.

    Returns (list of batch ids, None) or (None, error_key); nothing is written on error.
    """
    db = get_db()
    ids = sorted({int(i) for i in claim_ids})
    if not ids:
        return None, "nothing_selected"
    try:
        marks = ",".join("?" * len(ids))
        rows = db.execute(
            f"""SELECT c.*, cl.clinic_code, cl.clinic_name FROM claims c JOIN clinics cl ON cl.id=c.clinic_id
                WHERE c.id IN ({marks}) AND c.status='Approved'""", ids).fetchall()
        if len(rows) != len(ids):
            db.rollback()
            return None, "batch_conflict"
        ts = now()
        by_clinic = {}
        for r in rows:
            by_clinic.setdefault(r["clinic_id"], []).append(r)
        batch_ids = []
        for clinic_id, cl in by_clinic.items():
            seq = db.execute("SELECT COUNT(*) FROM transmittal_batches WHERE clinic_id=? AND batch_type='payment_settlement' AND substr(created_at,1,10)=?",
                             (clinic_id, ts[:10])).fetchone()[0] + 1
            batch_no = "PAY-%s-%s-%02d" % (cl[0]["clinic_code"], ts[:10].replace("-", ""), seq)
            total = sum(payable_cents(r) - r["paid_cents"] for r in cl)
            cur = db.execute(
                "INSERT INTO transmittal_batches(batch_no,clinic_id,batch_type,claim_count,total_cents,signed_by,created_by,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (batch_no, clinic_id, "payment_settlement", len(cl), total, user["username"], user["id"], ts))
            bid = cur.lastrowid
            for r in cl:
                remaining = payable_cents(r) - r["paid_cents"]
                db.execute("INSERT INTO payments(claim_id,amount_cents,payment_date,reference,recorded_by,created_at) VALUES (?,?,?,?,?,?)",
                           (r["id"], remaining, payment_date, reference or batch_no, user["id"], ts))
                db.execute("UPDATE claims SET status='Paid', paid_cents=?, updated_at=? WHERE id=? AND status='Approved'", (payable_cents(r), ts, r["id"]))
                db.execute("INSERT INTO batch_claims(batch_id,claim_id,amount_cents) VALUES (?,?,?)", (bid, r["id"], remaining))
                add_tracking(r["id"], "Paid", user["id"], bid, batch_no)
            notify("payment_recorded", clinic_id,
                   "%s: payment recorded for %d claim(s), total $%.2f (%s)" % (cl[0]["clinic_name"], len(cl), total / 100, batch_no),
                   "batch", bid, audience="clinic")
            audit("batch.payment_settlement", "batch", bid, "%s n=%d $%.2f" % (batch_no, len(cl), total / 100))
            batch_ids.append(bid)
        db.commit()
        return batch_ids, None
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
    out["status"] = {s: {"count": tot.get(s, (0, 0))[0], "cents": tot.get(s, (0, 0))[1]} for s in STATUSES}

    def grp(*sts):
        return {"count": sum(tot.get(s, (0, 0))[0] for s in sts), "cents": sum(tot.get(s, (0, 0))[1] for s in sts)}
    out["groups"] = {
        "draft": grp("Draft"),
        "awaiting_review": grp("Submitted", "Under Review"),
        "info_required": grp("Info Required"),
        "in_review": grp("Submitted", "Under Review", "Info Required"),
        "approved": grp("Approved"),
        "paid": grp("Paid"),
        "rejected": grp("Rejected"),
    }
    out["total_cents"] = sum(v["cents"] for v in out["status"].values())
    out["total_count"] = sum(v["count"] for v in out["status"].values())
    out["reserve_cents"] = out["total_cents"] - out["groups"]["paid"]["cents"] - out["groups"]["rejected"]["cents"]
    out["avg_cents"] = out["total_cents"] // out["total_count"] if out["total_count"] else 0

    months = {}
    for r in q(f"SELECT substr(admit_date,1,7) m, status, SUM(amount_cents) s FROM claims c WHERE {w} GROUP BY m, status ORDER BY m", a):
        months.setdefault(r["m"], {})[r["status"]] = r["s"]
    keys = sorted(months)[-12:]

    def series(name, sts):
        return {"name": name, "values": [round(sum(months[k].get(s, 0) for s in sts) / 100, 2) for k in keys]}
    out["monthly"] = {"labels": keys, "series": [
        series("Unpaid", ("Draft", "Submitted", "Under Review", "Info Required", "Approved")),
        series("Paid", ("Paid",)), series("Rejected", ("Rejected",))]}

    def group(col, limit=8, join=""):
        return [{"label": r["k"], "value": round(r["s"] / 100, 2), "count": r["n"]} for r in q(
            f"SELECT {col} k, COUNT(*) n, SUM(c.amount_cents) s FROM claims c {join} WHERE {w} GROUP BY k ORDER BY s DESC LIMIT {limit}", a)]
    out["by_type"] = group("c.claim_type")
    out["by_insured"] = group("c.insured_name")
    out["by_diagnosis"] = group("c.diagnosis", 6)
    out["by_gender"] = group("c.gender", 3)
    out["by_location"] = group("cl.city_province", 8, "JOIN clinics cl ON cl.id=c.clinic_id")

    on_extra = "AND substr(c.admit_date,1,4)=?" if year else ""
    where_cl = ("WHERE cl.id=?" if clinic_id else "")
    out["clinic_stats"] = [dict(r) for r in q(
        f"""SELECT cl.id, cl.clinic_code, cl.clinic_name, cl.city_province, COUNT(c.id) n,
            COALESCE(SUM(CASE WHEN c.status NOT IN ('Paid','Rejected') THEN c.amount_cents END),0) unpaid,
            COALESCE(SUM(CASE WHEN c.status='Paid' THEN c.amount_cents END),0) paid,
            COALESCE(SUM(CASE WHEN c.status='Rejected' THEN c.amount_cents END),0) rejected
            FROM clinics cl LEFT JOIN claims c ON c.clinic_id=cl.id {on_extra}
            {where_cl}
            GROUP BY cl.id ORDER BY (unpaid) DESC""",
        ([str(year)] if year else []) + ([clinic_id] if clinic_id else []))]

    out["aging"] = q(f"SELECT COUNT(*) n FROM claims c WHERE {w} AND c.status='Draft' AND c.created_at < datetime('now','+7 hours','-30 days')", a, one=True)["n"]
    r = q(f"""SELECT AVG(julianday(p.action_date)-julianday(s.action_date)) d FROM claims c
              JOIN claim_trackings s ON s.claim_id=c.id AND s.status='Submitted'
              JOIN claim_trackings p ON p.claim_id=c.id AND p.status='Paid' WHERE {w}""", a, one=True)
    out["avg_settle_days"] = round(r["d"], 1) if r["d"] is not None else None
    out["years"] = [r["y"] for r in q("SELECT DISTINCT substr(admit_date,1,4) y FROM claims ORDER BY y DESC")]
    return out
