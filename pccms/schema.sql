-- PCCMS database schema (SQLite). Money is stored as integer cents (USD).
-- Claim lifecycle: Draft -> Submitted -> Under Review -> (Info Required -> Under Review)* -> Approved/Rejected -> Paid.
-- Statuses are moved by: clinic submission (transmittal batch), officer decisions, officer payment recording.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS clinics (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    clinic_code         TEXT NOT NULL UNIQUE,            -- e.g. PC-0001 (Clinic ID)
    clinic_name         TEXT NOT NULL,
    license_no          TEXT NOT NULL,                   -- Ministry of Health licence
    tin                 TEXT NOT NULL,                   -- Tax Identification Number
    address             TEXT NOT NULL,
    city_province       TEXT NOT NULL DEFAULT 'Phnom Penh',
    contact_name        TEXT NOT NULL,
    contact_position    TEXT NOT NULL,
    contact_phone       TEXT NOT NULL,
    bank_name           TEXT NOT NULL,
    bank_account_name   TEXT NOT NULL,
    bank_account_number TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','inactive')),
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    clinic_id             INTEGER REFERENCES clinics(id),  -- NULL for internal claims officers
    username              TEXT NOT NULL UNIQUE COLLATE NOCASE,
    email                 TEXT NOT NULL COLLATE NOCASE,
    password_hash         TEXT NOT NULL,
    role                  TEXT NOT NULL CHECK (role IN ('claims_officer','clinic_admin')),
    force_password_change INTEGER NOT NULL DEFAULT 0,
    is_active             INTEGER NOT NULL DEFAULT 1,
    failed_attempts       INTEGER NOT NULL DEFAULT 0,
    locked_until          TEXT,
    created_at            TEXT NOT NULL,
    CHECK ((role = 'clinic_admin' AND clinic_id IS NOT NULL) OR (role = 'claims_officer' AND clinic_id IS NULL))
);

CREATE TABLE IF NOT EXISTS claims (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_no         TEXT NOT NULL UNIQUE,               -- NTC-2026-000001
    clinic_id        INTEGER NOT NULL REFERENCES clinics(id),
    insured_name     TEXT NOT NULL,                      -- policyholder / insured company
    patient_name     TEXT NOT NULL,
    gender           TEXT NOT NULL CHECK (gender IN ('Female','Male')),
    age              INTEGER NOT NULL CHECK (age BETWEEN 0 AND 130),
    diagnosis        TEXT NOT NULL,
    claim_type       TEXT NOT NULL,                      -- claim code type
    contact_number   TEXT NOT NULL,
    admit_date       TEXT NOT NULL,
    discharge_date   TEXT,
    amount_cents     INTEGER NOT NULL CHECK (amount_cents > 0),
    approved_cents   INTEGER CHECK (approved_cents IS NULL OR (approved_cents > 0 AND approved_cents <= amount_cents)),
                                                         -- set on approval; NULL = not approved yet. Payable = approved_cents
    paid_cents       INTEGER NOT NULL DEFAULT 0,         -- sum of recorded payments
    status           TEXT NOT NULL DEFAULT 'Draft' CHECK (status IN ('Draft','Submitted','Under Review','Info Required','Approved','Rejected','Paid')),
    remark           TEXT,
    submitted_at     TEXT,                               -- when the clinic sent the documents
    decided_at       TEXT,                               -- last officer decision / approval time
    created_by       INTEGER REFERENCES users(id),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_claims_clinic_status ON claims(clinic_id, status);
CREATE INDEX IF NOT EXISTS idx_claims_admit ON claims(admit_date);

CREATE TABLE IF NOT EXISTS claim_files (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id      INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    original_name TEXT NOT NULL,
    stored_name   TEXT NOT NULL UNIQUE,
    size_bytes    INTEGER NOT NULL,
    doc_type      TEXT NOT NULL DEFAULT 'Other',         -- Invoice/Receipt, Lab Result, ...
    superseded_at TEXT,                                  -- set when a replacement of the same type is uploaded
    uploaded_by   INTEGER REFERENCES users(id),
    uploaded_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_claim ON claim_files(claim_id);

CREATE TABLE IF NOT EXISTS transmittal_batches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no    TEXT NOT NULL UNIQUE,
    clinic_id   INTEGER NOT NULL REFERENCES clinics(id),
    batch_type  TEXT NOT NULL CHECK (batch_type IN ('document_submission','payment_settlement')),
    claim_count INTEGER NOT NULL,
    total_cents INTEGER NOT NULL,
    signed_by   TEXT,
    created_by  INTEGER REFERENCES users(id),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batch_claims (
    batch_id     INTEGER NOT NULL REFERENCES transmittal_batches(id) ON DELETE CASCADE,
    claim_id     INTEGER NOT NULL REFERENCES claims(id),
    amount_cents INTEGER NOT NULL,                      -- snapshot at the time of the batch
    PRIMARY KEY (batch_id, claim_id)
);

CREATE TABLE IF NOT EXISTS claim_trackings (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id           INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    status             TEXT NOT NULL CHECK (status IN ('Draft','Submitted','Under Review','Info Required','Approved','Rejected','Paid')),
    action_date        TEXT NOT NULL,
    action_by_user_id  INTEGER REFERENCES users(id),
    transmittal_batch_id INTEGER REFERENCES transmittal_batches(id),
    note               TEXT
);
CREATE INDEX IF NOT EXISTS idx_tracking_claim ON claim_trackings(claim_id);

CREATE TABLE IF NOT EXISTS claim_decisions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id   INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    action     TEXT NOT NULL CHECK (action IN ('start_review','approve','reject','request_info','resubmit')),
    reason     TEXT,
    decided_by INTEGER REFERENCES users(id),
    decided_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_claim ON claim_decisions(claim_id);

CREATE TABLE IF NOT EXISTS payments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id     INTEGER NOT NULL REFERENCES claims(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    payment_date TEXT NOT NULL,
    reference    TEXT,                                   -- transfer / cheque number
    note         TEXT,
    recorded_by  INTEGER REFERENCES users(id),           -- claims officer only
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payments_claim ON payments(claim_id);

CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    clinic_id  INTEGER REFERENCES clinics(id),
    audience   TEXT NOT NULL DEFAULT 'officer' CHECK (audience IN ('officer','clinic')),
    type       TEXT NOT NULL CHECK (type IN ('record_created','document_submitted','resubmitted','info_requested','claim_approved','claim_rejected','payment_recorded','password_request')),
    message    TEXT NOT NULL,
    ref_type   TEXT,
    ref_id     INTEGER,
    is_read    INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notif_read ON notifications(audience, is_read, created_at);

CREATE TABLE IF NOT EXISTS password_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    token       TEXT NOT NULL UNIQUE,
    status      TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','used')),
    created_at  TEXT NOT NULL,
    decided_at  TEXT,
    decided_by  INTEGER REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER REFERENCES users(id),
    action     TEXT NOT NULL,
    entity     TEXT,
    entity_id  INTEGER,
    detail     TEXT,
    ip         TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Simulated e-mail outbox (welcome credentials / guides). Replace with SMTP in production.
CREATE TABLE IF NOT EXISTS outbox (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    to_email   TEXT NOT NULL,
    subject    TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
