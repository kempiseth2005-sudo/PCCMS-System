"""Versioned, idempotent schema migrations for existing databases.

schema.sql always describes the *latest* schema for fresh databases. Databases created earlier are upgraded here,
tracked with SQLite's PRAGMA user_version. Every step checks before it changes anything, so re-running is safe.
Add new migrations to MIGRATIONS with the next version number; never edit or reorder old ones.
"""


def _columns(con, table):
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _m1_approved_cents(con):
    """Approved amount, separate from the claimed amount (insurers may approve less than billed)."""
    if "approved_cents" not in _columns(con, "claims"):
        con.execute("ALTER TABLE claims ADD COLUMN approved_cents INTEGER "
                    "CHECK (approved_cents IS NULL OR (approved_cents > 0 AND approved_cents <= amount_cents))")
    # Claims already approved/paid were approved in full; only fill rows that were never set.
    con.execute("UPDATE claims SET approved_cents = amount_cents "
                "WHERE approved_cents IS NULL AND status IN ('Approved','Paid')")


MIGRATIONS = [(1, _m1_approved_cents)]
LATEST = MIGRATIONS[-1][0]


def migrate(con):
    """Apply pending migrations in order. Returns the list of versions applied."""
    applied = []
    current = con.execute("PRAGMA user_version").fetchone()[0]
    for version, fn in MIGRATIONS:
        if version > current:
            fn(con)
            con.execute(f"PRAGMA user_version = {int(version)}")   # PRAGMA cannot be parameterised
            applied.append(version)
    con.commit()
    return applied
