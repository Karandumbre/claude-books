#!/usr/bin/env python3
"""claude-books: payables and receivables in one SQLite file.

Claude uses this CLI; dashboard.py imports the same functions. No dependencies beyond Python 3.9+.

  books.py init
  books.py ingest invoice.json        (or - to read stdin)
  books.py update ID field=value ...  (sends the invoice back to review)
  books.py pay ID --amount 120.50 [--date YYYY-MM-DD] [--method] [--reference]
  books.py summary
  books.py query "SELECT ... FROM invoice_view"   (read-only)

Database path: --db, else $BOOKS_DB, else ./books/books.db
"""
import argparse
import datetime
import json
import os
import sqlite3
import sys
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

SCHEMA = Path(__file__).resolve().parent.parent / "schema.sql"
KINDS = ("payable", "receivable")
STATUSES = ("needs_review", "approved", "rejected")
EDITABLE = ("kind", "party", "number", "issue_date", "due_date", "currency",
            "subtotal", "tax", "total", "notes")


def db_path(arg=None):
    return Path(arg or os.environ.get("BOOKS_DB") or "books/books.db")


def files_dir(db):
    """Original invoice files live next to the database, in invoices/."""
    return Path(db).resolve().parent / "invoices"


def connect(db, readonly=False):
    db = Path(db)
    if readonly:
        if not db.exists():
            raise ValueError(f"no database at {db}; run: books.py init")
        conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    else:
        db.parent.mkdir(parents=True, exist_ok=True)
        files_dir(db).mkdir(exist_ok=True)
        conn = sqlite3.connect(db)
        conn.executescript(SCHEMA.read_text())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# ---------- validation helpers ----------

def to_cents(value, field):
    if value is None or value == "":
        return None
    try:
        d = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"{field}: not a plain number: {value!r} (use 1234.50, no symbols or separators)")
    if not d.is_finite():
        raise ValueError(f"{field}: not a number: {value!r}")
    return int((d * 100).quantize(Decimal(1), ROUND_HALF_UP))


def to_date(value, field):
    if value is None or value == "":
        return None
    try:
        return datetime.date.fromisoformat(str(value).strip()).isoformat()
    except ValueError:
        raise ValueError(f"{field}: not a YYYY-MM-DD date: {value!r}")


def to_currency(value):
    cur = str(value or "USD").strip().upper()
    if len(cur) != 3 or not cur.isalpha():
        raise ValueError(f"currency: use a 3-letter code like USD, EUR, INR: {value!r}")
    return cur


def to_actor(value):
    actor = str(value or "").strip()[:60]
    if not actor:
        raise ValueError("actor: say who is making this change")
    return actor


def log(conn, actor, invoice_id, action, detail=None):
    conn.execute("INSERT INTO audit_log(actor, invoice_id, action, detail) VALUES (?,?,?,?)",
                 (actor, invoice_id, action, json.dumps(detail) if detail is not None else None))


def party_id(conn, name):
    name = str(name or "").strip()
    if not name:
        raise ValueError("party: required")
    conn.execute("INSERT OR IGNORE INTO parties(name) VALUES (?)", (name,))
    return conn.execute("SELECT id FROM parties WHERE name = ?", (name,)).fetchone()[0]


# ---------- writes ----------

def ingest(conn, data, actor="claude"):
    """Validate one extracted invoice and store it as needs_review. Returns the invoice row."""
    actor = to_actor(actor)
    errors = []

    def check(fn):
        try:
            return fn()
        except ValueError as e:
            errors.append(str(e))

    kind = data.get("kind")
    if kind not in KINDS:
        errors.append("kind: must be 'payable' or 'receivable'")
    party = str(data.get("party") or "").strip()
    if not party:
        errors.append("party: required")
    number = str(data.get("number") or "").strip()
    if not number:
        errors.append("number: required")
    issue_date = check(lambda: to_date(data.get("issue_date"), "issue_date"))
    if issue_date is None and not any(e.startswith("issue_date") for e in errors):
        errors.append("issue_date: required")
    due_date = check(lambda: to_date(data.get("due_date"), "due_date"))
    currency = check(lambda: to_currency(data.get("currency")))
    total = check(lambda: to_cents(data.get("total"), "total"))
    if total is None and not any(e.startswith("total") for e in errors):
        errors.append("total: required")
    tax = check(lambda: to_cents(data.get("tax"), "tax")) or 0
    subtotal = check(lambda: to_cents(data.get("subtotal"), "subtotal"))

    lines = []
    for n, line in enumerate(data.get("lines") or [], 1):
        f = f"lines[{n}]"
        desc = str(line.get("description") or "").strip()
        if not desc:
            errors.append(f"{f}.description: required")
        qty = line.get("quantity")
        try:
            qty = float(Decimal(str(qty))) if qty not in (None, "") else None
        except InvalidOperation:
            errors.append(f"{f}.quantity: not a number: {qty!r}")
            qty = None
        unit = check(lambda: to_cents(line.get("unit_price"), f"{f}.unit_price"))
        amount = check(lambda: to_cents(line.get("amount"), f"{f}.amount"))
        if amount is None and qty is not None and unit is not None:
            amount = round(qty * unit)
        if amount is None:
            errors.append(f"{f}.amount: required (or give quantity and unit_price)")
        lines.append((desc, qty, unit, amount))

    if errors:
        raise ValueError("invoice not saved:\n  " + "\n  ".join(errors))

    if subtotal is None:
        subtotal = sum(l[3] for l in lines) if lines else total - tax
    source = Path(str(data["source_file"])).name if data.get("source_file") else None
    notes = str(data.get("notes") or "").strip() or None

    with conn:
        pid = party_id(conn, party)
        dup = conn.execute("SELECT id FROM invoices WHERE kind=? AND party_id=? AND number=?",
                           (kind, pid, number)).fetchone()
        if dup:
            raise ValueError(f"duplicate: {kind} {number} from {party} already exists as invoice id {dup[0]}")
        cur = conn.execute(
            """INSERT INTO invoices(kind, party_id, number, issue_date, due_date, currency,
                 subtotal_cents, tax_cents, total_cents, source_file, notes)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (kind, pid, number, issue_date, due_date, currency, subtotal, tax, total, source, notes))
        inv_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO line_items(invoice_id, description, quantity, unit_price_cents, amount_cents) VALUES (?,?,?,?,?)",
            [(inv_id, *l) for l in lines])
        log(conn, actor, inv_id, "created", {"source_file": source})
    return get_row(conn, inv_id)


def update_invoice(conn, inv_id, fields, actor):
    """Change header fields. Logs a before/after diff of what actually changed."""
    actor = to_actor(actor)
    unknown = set(fields) - set(EDITABLE)
    if unknown:
        raise ValueError(f"cannot edit: {', '.join(sorted(unknown))} (editable: {', '.join(EDITABLE)})")
    before = get_row(conn, inv_id)
    cols, diff = {}, {}
    for key, value in fields.items():
        if key == "kind":
            if value not in KINDS:
                raise ValueError("kind: must be 'payable' or 'receivable'")
            new, old, col = value, before["kind"], "kind"
        elif key == "party":
            new, old, col = str(value or "").strip(), before["party"], "party_id"
        elif key in ("subtotal", "tax", "total"):
            new, old, col = to_cents(value, key), before[f"{key}_cents"], f"{key}_cents"
            if new is None and key != "tax":
                raise ValueError(f"{key}: required")
            new = new or 0
        elif key in ("issue_date", "due_date"):
            new, old, col = to_date(value, key), before[key], key
            if new is None and key == "issue_date":
                raise ValueError("issue_date: required")
        elif key == "currency":
            new, old, col = to_currency(value), before["currency"], "currency"
        else:  # number, notes
            new, old, col = (str(value or "").strip() or None), before[key], key
            if key == "number" and not new:
                raise ValueError("number: required")
        if new != old:
            diff[key] = [old, new]
            cols[col] = new
    if not cols:
        return before
    with conn:
        if "party_id" in cols:
            cols["party_id"] = party_id(conn, cols["party_id"])
        sets = ", ".join(f"{c} = ?" for c in cols)
        try:
            conn.execute(f"UPDATE invoices SET {sets} WHERE id = ?", (*cols.values(), inv_id))
        except sqlite3.IntegrityError:
            raise ValueError("another invoice already has this kind, party and number")
        log(conn, actor, inv_id, "edited", diff)
    return get_row(conn, inv_id)


def set_status(conn, inv_id, status, actor):
    actor = to_actor(actor)
    if status not in STATUSES:
        raise ValueError(f"status: one of {', '.join(STATUSES)}")
    old = get_row(conn, inv_id)["status"]
    if old != status:
        with conn:
            conn.execute("UPDATE invoices SET status = ? WHERE id = ?", (status, inv_id))
            log(conn, actor, inv_id, status, {"from": old})
    return get_row(conn, inv_id)


def add_payment(conn, inv_id, amount, paid_on=None, method=None, reference=None, actor="claude"):
    actor = to_actor(actor)
    get_row(conn, inv_id)
    cents = to_cents(amount, "amount")
    if not cents or cents <= 0:
        raise ValueError("amount: must be more than zero")
    paid_on = to_date(paid_on, "date") or datetime.date.today().isoformat()
    with conn:
        cur = conn.execute(
            "INSERT INTO payments(invoice_id, paid_on, amount_cents, method, reference) VALUES (?,?,?,?,?)",
            (inv_id, paid_on, cents, method or None, reference or None))
        log(conn, actor, inv_id, "payment added",
            {"payment_id": cur.lastrowid, "amount_cents": cents, "paid_on": paid_on, "method": method, "reference": reference})
    return get_row(conn, inv_id)


def delete_payment(conn, payment_id, actor):
    actor = to_actor(actor)
    p = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if not p:
        raise LookupError(f"no payment {payment_id}")
    with conn:
        conn.execute("DELETE FROM payments WHERE id = ?", (payment_id,))
        log(conn, actor, p["invoice_id"], "payment removed", dict(p))  # full row kept in the log
    return get_row(conn, p["invoice_id"])


# ---------- reads ----------

def get_row(conn, inv_id):
    row = conn.execute("SELECT * FROM invoice_view WHERE id = ?", (inv_id,)).fetchone()
    if not row:
        raise LookupError(f"no invoice {inv_id}")
    return dict(row)


def get_invoice(conn, inv_id):
    q = lambda sql: [dict(r) for r in conn.execute(sql, (inv_id,))]
    return {
        "invoice": get_row(conn, inv_id),
        "lines": q("SELECT * FROM line_items WHERE invoice_id = ? ORDER BY id"),
        "payments": q("SELECT * FROM payments WHERE invoice_id = ? ORDER BY paid_on, id"),
        "history": q("SELECT * FROM audit_log WHERE invoice_id = ? ORDER BY id DESC"),
    }


def list_invoices(conn, status=None, kind=None, open_only=False):
    where, args = [], []
    if status:
        where.append("status = ?"); args.append(status)
    if kind:
        where.append("kind = ?"); args.append(kind)
    if open_only:
        where.append("balance_cents > 0")
    sql = "SELECT * FROM invoice_view"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY due_date IS NULL, due_date, id"
    return [dict(r) for r in conn.execute(sql, args)]


def summary(conn):
    rows = lambda sql: [dict(r) for r in conn.execute(sql)]
    return {
        "counts": rows("SELECT status, kind, COUNT(*) AS n FROM invoices GROUP BY status, kind"),
        "aging": rows("SELECT * FROM aging ORDER BY kind, currency"),
        "monthly_billed": rows("SELECT * FROM monthly_billed ORDER BY month DESC, kind LIMIT 48"),
        "monthly_cash": rows("SELECT * FROM monthly_cash ORDER BY month DESC, kind LIMIT 48"),
    }


def recent_activity(conn, limit=200):
    return [dict(r) for r in conn.execute(
        """SELECT a.*, i.number, i.kind FROM audit_log a LEFT JOIN invoices i ON i.id = a.invoice_id
           ORDER BY a.id DESC LIMIT ?""", (limit,))]


# ---------- CLI ----------

def main(argv=None):
    ap = argparse.ArgumentParser(description="claude-books CLI")
    ap.add_argument("--db", help="database file (default $BOOKS_DB or books/books.db)")
    ap.add_argument("--actor", default="claude", help="name recorded in the audit log")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    p = sub.add_parser("ingest"); p.add_argument("file", help="JSON file, or - for stdin")
    p = sub.add_parser("update"); p.add_argument("id", type=int); p.add_argument("changes", nargs="+", help="field=value")
    p = sub.add_parser("pay"); p.add_argument("id", type=int); p.add_argument("--amount", required=True)
    p.add_argument("--date"); p.add_argument("--method"); p.add_argument("--reference")
    sub.add_parser("summary")
    p = sub.add_parser("query"); p.add_argument("sql")
    # No approve/reject command on purpose: approval is the bookkeeper's job, in the dashboard.
    a = ap.parse_args(argv)
    db = db_path(a.db)

    try:
        if a.cmd == "query":
            conn = connect(db, readonly=True)
            out = [dict(r) for r in conn.execute(a.sql)]
        else:
            conn = connect(db)
            if a.cmd == "init":
                out = {"database": str(db.resolve()), "invoice_files": str(files_dir(db))}
            elif a.cmd == "ingest":
                text = sys.stdin.read() if a.file == "-" else Path(a.file).read_text()
                data = json.loads(text)
                if not isinstance(data, list):
                    out = ingest(conn, data, a.actor)
                else:  # each invoice saved or refused on its own, so one bad one does not hide the rest
                    out = []
                    for d in data:
                        try:
                            out.append({"saved": ingest(conn, d, a.actor)})
                        except ValueError as e:
                            out.append({"error": str(e), "number": d.get("number")})
                    if any("error" in o for o in out):
                        print(json.dumps(out, indent=2, default=str))
                        return 1
            elif a.cmd == "update":
                changes = dict(c.split("=", 1) for c in a.changes if "=" in c)
                if len(changes) != len(a.changes):
                    raise ValueError("changes must look like field=value")
                update_invoice(conn, a.id, changes, a.actor)
                out = set_status(conn, a.id, "needs_review", a.actor)  # any CLI edit needs a fresh human check
            elif a.cmd == "pay":
                out = add_payment(conn, a.id, a.amount, a.date, a.method, a.reference, a.actor)
            elif a.cmd == "summary":
                out = summary(conn)
    except (ValueError, LookupError, sqlite3.Error, json.JSONDecodeError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
