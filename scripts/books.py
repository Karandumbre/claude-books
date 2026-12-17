#!/usr/bin/env python3
"""claude-books: payables and receivables in one SQLite file.

The AI assistant uses this CLI; dashboard.py imports the same functions. No dependencies beyond Python 3.10+.

  books.py init
  books.py ingest invoice.json        (or - to read stdin)
  books.py update ID field=value ...  (sends the invoice back to review)
  books.py pay ID --amount 120.50 [--date YYYY-MM-DD] [--method] [--reference]
  books.py summary
  books.py backup FOLDER              (the database and invoice files as one zip)
  books.py query "SELECT ... FROM invoice_view"   (read-only)
  books.py company [field=value ...]   (show, or set the business these books belong to)
  books.py contacts
  books.py contact new field=value ... | contact ID [field=value ...]
  books.py remember list | add "rule" [--contact ID] | forget RULE_ID   (the owner's standing answers)
  books.py bank list [company|CONTACT_ID]
  books.py bank add company|CONTACT_ID iban=... [bic=... bank_name=... account_holder=... upi_id=name@bank]
  books.py rules [COUNTRY] | rules COUNTRY rules.json   (show, or save the assistant's rules for a country)
  books.py taxcheck ID checks.json                      (replace an invoice's tax checks)
  books.py draft invoice.json | draftlines ID lines.json (draft an invoice to send; a person issues it)
  books.py render ID   (printable HTML of an invoice you send)    books.py sent ID --to EMAIL
  books.py show ID     (one invoice with lines, tax per rate, company and customer: for e-invoice exports)
  books.py peppol ID [--buyer-reference PO] [--delivery-date D]   (Peppol BIS 3.0 UBL XML of an issued invoice)
  books.py ublimport FILE   (a vendor's UBL e-invoice straight into Review, no reading needed)
  books.py einvoice ID irn=... ack_no=... ack_date=... signed_qr=... qr_image=qr.png [ewb_no=... ...]
  books.py recurring [list] | recurring add invoice.json | recurring run | recurring pause|resume ID
  books.py reminders   (overdue customer invoices, each with a reminder email)    books.py reminded ID --to EMAIL
  books.py order order.json | orders [--all] | ordershow ID | orderrender ID     (quotes and purchase orders)
  books.py orderstatus ID sent|accepted|declined|closed [--to EMAIL] | quoteinvoice ID   (draft from a quote)
  books.py statement ACCOUNT_ID statement.json   (import bank statement lines for one of your accounts)
  books.py txns [--all]                          (unmatched lines, each with suggested invoices)
  books.py match TXN_ID INVOICE_ID [--amount]    (record the line as payment of the invoice)
  books.py ignore TXN_ID --note "bank fee" [--account 6100] | ignore TXN_ID --undo
  books.py accounts | account CODE field=value ...   (chart of accounts: list, or add / rename one)
  books.py journal entry.json | journals [--all]     (draft a journal entry; a person approves it)
  books.py ledger [--from] [--to] [--account CODE]   (the double-entry ledger)
  books.py report trial|pl|bs [--from] [--to]        (trial balance, profit and loss, balance sheet)
  books.py taxreport --from --to                     (data for a tax return: GSTR-1/3B, VAT)
  books.py vatreturn --from --to                     (return box totals, from the boxes in the country rules)
  books.py taxmatch filing.json --from --to [--source GSTR-2B]  (match suppliers' filings with bills)

Database path: --db, else $BOOKS_DB, else ./books/books.db
"""
import argparse
import base64
import calendar
import xml.etree.ElementTree as ET
import datetime
import html
import json
import os
import re
import sqlite3
import sys
import tempfile
import urllib.parse
import unicodedata
import zipfile
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

import qr

SCHEMA = Path(__file__).resolve().parent.parent / "schema.sql"
KINDS = ("payable", "receivable")
DB_VERSION = 1  # PRAGMA user_version; 1: see add_third_decimal
MAX_CENTS = 10 ** 15  # ten trillion; beyond this is a misread number, and sums must fit SQLite's integers
STATUSES = ("needs_review", "approved", "rejected")
EDITABLE = ("kind", "party", "number", "issue_date", "due_date", "currency",
            "subtotal", "tax", "total", "notes", "place_of_supply", "tax_split", "account", "reverse_charge",
            "po_number")
ROLES = ("customer", "vendor", "both")
DOC_TYPES = ("invoice", "credit_note", "debit_note")
ORDER_KINDS = {"quote": {"role": "customer", "side": "receivable", "prefix": "Q-{year}-", "title": "Quote"},
               "purchase_order": {"role": "vendor", "side": "payable", "prefix": "PO-{year}-", "title": "Purchase order"}}
ORDER_STATUSES = ("open", "sent", "accepted", "declined", "closed")
PO_RULE = "purchase order"  # the check a bill gets from matching its purchase order; tax checks leave it alone
DUP_RULE = "possible duplicate"  # the check an invoice gets when it looks like one already in the books
EVERY_MONTHS = {"month": 1, "quarter": 3, "year": 12}  # recurring invoices; "week" is counted in days
MAILBOX_CHECKED = "mailbox checked"  # log entry; mailbox_last() reads the last one back
REMINDER_SENT = "reminder sent"  # log entry; reminder() reads the last one back
FILING_MATCHED = "supplier filing matched"  # log entry naming the filing; write_checks reads it back
DOC_TITLES = {"invoice": "Invoice", "credit_note": "Credit note", "debit_note": "Debit note"}
COMPANY_FIELDS = ("legal_name", "other_names", "tax_id", "registration_no", "address",
                  "country", "base_currency", "email", "tax_regime", "invoice_prefix", "next_invoice_no",
                  "peppol_id", "credit_note_prefix", "next_credit_note_no", "debit_note_prefix", "next_debit_note_no")
CHECK_RESULTS = ("pass", "warn", "fail")
CONTACT_FIELDS = ("name", "role", "tax_id", "email", "address", "country",
                  "payment_terms_days", "currency", "notes", "peppol_id", "phone", "language")
LANGUAGES = json.loads(Path(__file__).with_name("languages.json").read_text(encoding="utf-8"))
BANK_FIELDS = ("account_holder", "bank_name", "iban", "account_number", "bic", "bank_code", "currency")
ACCOUNT_TYPES = ("asset", "liability", "equity", "income", "expense")
CONTROL_ACCOUNTS = ("1100", "1200", "2000", "2100", "FX")  # the ledger view posts these itself
CREDIT_TYPES = ("liability", "equity", "income")     # balances shown as credit amounts
# What an e-invoice system returns for an issued invoice, printed on it. India: the IRP's Irn, AckNo, AckDt,
# SignedQRCode, and e-way bill EwbNo, EwbDt, EwbValidTill. qr_image is a PNG/JPEG/SVG file of the QR code.
E_INVOICE_FIELDS = ("irn", "ack_no", "ack_date", "signed_qr", "qr_image", "ewb_no", "ewb_date", "ewb_valid_until")
TXN_FIELDS = ("date", "amount", "currency", "counterparty", "counterparty_iban", "description", "reference", "bank_ref")

# Columns added after the first release. schema.sql creates new databases complete;
# migrate() adds these to older ones before the views (which use them) are rebuilt.
NEW_COLUMNS = {
    "parties": [("role", "TEXT NOT NULL DEFAULT 'vendor' CHECK (role IN ('customer', 'vendor', 'both'))"),
                ("address", "TEXT"), ("country", "TEXT"), ("payment_terms_days", "INTEGER"),
                ("currency", "TEXT"), ("notes", "TEXT"), ("peppol_id", "TEXT"), ("phone", "TEXT"), ("language", "TEXT")],
    "invoices": [("side_check", "TEXT"), ("pay_to_account_id", "INTEGER REFERENCES bank_accounts(id)"),
                 ("tax_scenario", "TEXT"), ("issue_state", "TEXT CHECK (issue_state IN ('draft', 'issued'))"),
                 ("sent_at", "TEXT"), ("sent_to", "TEXT"), ("place_of_supply", "TEXT"), ("tax_split", "TEXT"),
                 ("account_code", "TEXT"),
                 ("reverse_charge", "INTEGER NOT NULL DEFAULT 0 CHECK (reverse_charge IN (0, 1))"), ("e_invoice", "TEXT"),
                 ("doc_type", "TEXT NOT NULL DEFAULT 'invoice' CHECK (doc_type IN ('invoice', 'credit_note', 'debit_note'))"),
                 ("original_id", "INTEGER REFERENCES invoices(id)"), ("order_id", "INTEGER REFERENCES orders(id)"),
                 ("payment_url", "TEXT"), ("source_email", "TEXT")],
    "bank_accounts": [("upi_id", "TEXT")],
    "company": [("tax_regime", "TEXT"), ("invoice_prefix", "TEXT NOT NULL DEFAULT 'INV-{year}-'"),
                ("next_invoice_no", "INTEGER NOT NULL DEFAULT 1"), ("peppol_id", "TEXT"),
                ("credit_note_prefix", "TEXT NOT NULL DEFAULT 'CN-{year}-'"), ("next_credit_note_no", "INTEGER NOT NULL DEFAULT 1"),
                ("debit_note_prefix", "TEXT NOT NULL DEFAULT 'DN-{year}-'"), ("next_debit_note_no", "INTEGER NOT NULL DEFAULT 1"),
                ("locked_until", "TEXT")],
    "line_items": [("tax_rate", "REAL"), ("item_code", "TEXT"), ("unit", "TEXT")],
    "payments": [("bank_txn_id", "INTEGER REFERENCES bank_transactions(id)"), ("bank_cents", "INTEGER"),
                 ("invoice_rate", "REAL"), ("book_cents", "INTEGER")],
    "bank_transactions": [("account_code", "TEXT")],
}


# Amounts are integers in the currency's smallest unit here: thousandths for these, hundredths for every other one
# (also for yen, which has none). The columns are called _cents either way. dashboard.html has the same list.
THREE_DECIMALS = ("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND")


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
        # Each under a write lock: dashboard requests connect in parallel, and two rebuilding
        # the views at once fail with "view already exists".
        migrate(conn)
        conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA.read_text(encoding="utf-8") + "\nCOMMIT;")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def migrate(conn):
    conn.execute("BEGIN IMMEDIATE")  # re-read the columns under the lock, so two connections never add one twice
    for table, columns in NEW_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if not have:
            continue  # new database
        for name, decl in columns:
            if name in have:
                continue
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            if (table, name) == ("parties", "role"):  # derive roles from existing invoices
                conn.execute("""UPDATE parties SET role = CASE
                    WHEN (SELECT COUNT(DISTINCT kind) FROM invoices WHERE party_id = parties.id) = 2 THEN 'both'
                    WHEN EXISTS (SELECT 1 FROM invoices WHERE party_id = parties.id AND kind = 'receivable') THEN 'customer'
                    ELSE 'vendor' END""")
    if conn.execute("PRAGMA user_version").fetchone()[0] < DB_VERSION:
        add_third_decimal(conn)
        conn.execute(f"PRAGMA user_version = {DB_VERSION}")
    conn.commit()


def add_third_decimal(conn):
    """Up to 0.3.0 every currency was kept in hundredths. The same amounts in thousandths for those that have them."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    mine = "currency IN ({})".format(", ".join(f"'{c}'" for c in THREE_DECIMALS))
    changed = 0
    for table, columns, key, owner in (  # owner: the table that has the currency
            ("line_items", ("unit_price", "amount"), "invoice_id", "invoices"),
            ("payments", ("amount",), "invoice_id", "invoices"),
            ("payments", ("bank", "book"), "bank_txn_id", "bank_transactions"),
            ("invoices", ("subtotal", "tax", "total"), "id", "invoices"),
            ("order_lines", ("unit_price", "amount"), "order_id", "orders"),
            ("orders", ("subtotal", "tax", "total"), "id", "orders"),
            ("journal_lines", ("amount",), "id", "journal_lines"),
            ("bank_transactions", ("amount",), "id", "bank_transactions")):
        if {table, owner} <= tables:
            where = f"{key} IN (SELECT id FROM {owner} WHERE {mine})"
            sets = ", ".join(f"{c}_cents = {c}_cents * 10" for c in columns)
            changed += conn.execute(f"UPDATE {table} SET {sets} WHERE {where}").rowcount
    if "bank_transactions" in tables:  # import_statement looks for these too
        conn.execute(f"UPDATE bank_transactions SET fingerprint = '2dp:' || fingerprint WHERE bank_ref IS NULL AND {mine}")
    if changed:
        log(conn, "claude-books", None, "amounts now have three decimals", {"currencies": THREE_DECIMALS, "rows": changed})


# ---------- validation helpers ----------

def units(currency):
    """How many of our integer units make 1 of the currency."""
    return 1000 if currency in THREE_DECIMALS else 100


def fmt(cents, currency, sep=""):
    """An amount as text, with the decimals its currency has: 1234.50, or 1234.500 for KWD."""
    per = units(currency)
    return f"{Decimal(cents) / per:{sep}.{len(str(per)) - 1}f}"


def to_cents(value, field, currency):
    if value is None or value == "":
        return None
    try:
        d = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"{field}: not a plain number: {value!r} (use 1234.50, no symbols or separators)")
    if not d.is_finite():
        raise ValueError(f"{field}: not a number: {value!r}")
    return round_cents(d * units(currency), field)


def round_cents(cents, field):
    if abs(cents) >= MAX_CENTS:
        raise ValueError(f"{field}: too large")
    return int(cents.quantize(Decimal(1), ROUND_HALF_UP))


def to_date(value, field):
    if value is None or value == "":
        return None
    try:
        return datetime.date.fromisoformat(str(value).strip()).isoformat()
    except ValueError:
        raise ValueError(f"{field}: not a YYYY-MM-DD date: {value!r}")


def to_text(value, field):
    """Plain text, or None. A dict or list would be stored as its Python form, like "{'name': 'Acme'}"."""
    if isinstance(value, (dict, list)):
        raise ValueError(f"{field}: must be plain text: {value!r}")
    return str(value or "").strip() or None


def to_currency(value):
    cur = str(value or "USD").strip().upper()
    if len(cur) != 3 or not cur.isalpha():
        raise ValueError(f"currency: use a 3-letter code like USD, EUR, INR: {value!r}")
    return cur


def to_flag(value, field):
    if value in (None, "", False, 0, "0", "false", "no", "No", "False"):
        return 0
    if value in (True, 1, "1", "true", "yes", "Yes", "True"):
        return 1
    raise ValueError(f"{field}: true or false: {value!r}")


def to_actor(value):
    actor = str(value or "").strip()[:60]
    if not actor:
        raise ValueError("actor: say who is making this change")
    return actor


def log(conn, actor, invoice_id, action, detail=None):
    conn.execute("INSERT INTO audit_log(actor, invoice_id, action, detail) VALUES (?,?,?,?)",
                 (actor, invoice_id, action, json.dumps(detail) if detail is not None else None))


def norm_name(name):
    """'Acme B.V.' and 'ACME BV' compare equal. Keeps the letters, vowel signs and digits of every script."""
    text = unicodedata.normalize("NFKC", str(name or "")).lower()
    return "".join(c for c in text if unicodedata.category(c)[0] in "LMN")


def similar_names(a, b):
    """'Acme' and 'Acme B.V.': one name contains the other."""
    a, b = norm_name(a), norm_name(b)
    return min(len(a), len(b)) >= 4 and (a in b or b in a) or a != "" and a == b


def norm_tax_id(tax_id):
    """'NL 8521.43.567.B01' -> 'NL852143567B01'."""
    return re.sub(r"[^0-9A-Z]", "", str(tax_id or "").upper()) or None


def same_tax_id(a, b):
    a, b = norm_tax_id(a), norm_tax_id(b)
    if not a or not b:
        return False
    bare = lambda v: v[2:] if v[:2].isalpha() else v  # with or without the country prefix
    return a == b or bare(a) == bare(b)


def matches_company(company, party):
    """'tax_id' or 'name' if this invoice party is our own business, else None."""
    if not party:
        return None
    if company["tax_id"] and party.get("tax_id"):
        return "tax_id" if same_tax_id(company["tax_id"], party["tax_id"]) else None
    names = [company["legal_name"], *(company["other_names"] or "").splitlines()]
    name = norm_name(party.get("name"))
    return "name" if name and name in {norm_name(n) for n in names} else None


def detect_side(conn, data):
    """Payable or receivable, from which side of the invoice our company is on.
    Returns (kind, counterparty dict, side_check)."""
    kind = data.get("kind") or None
    if kind is not None and kind not in KINDS:
        raise ValueError("kind: must be 'payable' or 'receivable'")
    seller, buyer = data.get("seller") or {}, data.get("buyer") or {}
    company = get_company(conn)
    if data.get("receipt"):  # a till slip or receipt for something we bought; usually names no buyer
        if kind == "receivable" or (company and matches_company(company, seller)):
            raise ValueError("receipt: the seller is your company; a receipt is for something you bought")
        return "payable", dict(seller), "receipt"
    detected, how = None, "unconfirmed"
    if company and (seller or buyer):
        s, b = matches_company(company, seller), matches_company(company, buyer)
        if s and not b:
            detected, how = "receivable", s
        elif b and not s:
            detected, how = "payable", b
    if kind and detected and kind != detected:
        ours = "seller" if detected == "receivable" else "buyer"
        raise ValueError(f"kind: given as {kind}, but the {ours} is your company, so it is {detected}")
    kind = kind or detected
    if not kind:
        if not company:
            raise ValueError("kind: no company profile yet, so it cannot be detected. "
                             "Set one up (books.py company legal_name=...) or pass kind")
        raise ValueError(f"kind: cannot tell; neither or both of seller and buyer match your company "
                         f"({company['legal_name']}). Ask the user and pass kind")
    party = dict(buyer if kind == "receivable" else seller)
    if not party.get("name") and data.get("party"):
        party["name"] = data["party"]
    return kind, party, how


def upsert_party(conn, party, kind):
    """Find a contact by tax ID, then by name; create it if new. Fills only empty fields
    of an existing contact, so a person's corrections are never overwritten."""
    name, address = to_text(party.get("name"), "name"), to_text(party.get("address"), "address")
    tax_id = norm_tax_id(party.get("tax_id"))
    role = "vendor" if kind == "payable" else "customer"
    row = None
    if tax_id:  # shortcut: exact match on the stored form; prefix-less IDs match by name instead
        row = conn.execute("SELECT * FROM parties WHERE tax_id = ?", (tax_id,)).fetchone()
    if not row and name:
        row = conn.execute("SELECT * FROM parties WHERE name = ?", (name,)).fetchone()
    if not row:
        if not name:
            raise ValueError("party: required")
        country = clean_field("country", party.get("country"))
        return conn.execute(
            "INSERT INTO parties(name, tax_id, address, country, role, peppol_id) VALUES (?,?,?,?,?,?)",
            (name, tax_id, address, country, role,
             clean_field("peppol_id", party.get("peppol_id")))).lastrowid
    fill = {"tax_id": tax_id, "address": address,
            "country": clean_field("country", party.get("country")),
            "peppol_id": clean_field("peppol_id", party.get("peppol_id"))}
    sets = {k: v for k, v in fill.items() if v and not row[k]}
    if row["role"] not in (role, "both"):
        sets["role"] = "both"
    if sets:
        conn.execute(f"UPDATE parties SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?",
                     (*sets.values(), row["id"]))
    return row["id"]


# ---------- locked periods ----------

def check_lock(conn, *dates, inv_id=None):
    """Refuse a change to what counts on a locked date. With inv_id, the dates of its payments too: they count
    only while the invoice is approved. Call it before any write that moves the ledger or a tax return."""
    lock = (get_company(conn) or {}).get("locked_until")
    if not lock:
        return
    if inv_id:
        dates += tuple(r[0] for r in conn.execute("SELECT paid_on FROM payments WHERE invoice_id = ?", (inv_id,)))
    if hit := [d for d in dates if d and d <= lock]:
        raise ValueError(f"{min(hit)} is in a locked period (up to {lock}). A person can unlock it in Settings; "
                         "to correct an invoice you sent, use a credit note instead")


def set_lock(conn, until, actor, note=None):
    """Lock everything up to a date, or with an earlier or no date unlock it. Only a person can, and unlocking needs a reason."""
    actor = to_actor(actor)
    if actor.lower() == "claude":
        raise ValueError("only a person can lock or unlock a period")
    company = get_company(conn)
    if not company:
        raise ValueError("set up the company profile first")
    until, old, note = to_date(until, "date"), company["locked_until"], str(note or "").strip() or None
    if until and until >= str(datetime.date.today()):
        raise ValueError("date: lock a period that is over, so before today")
    if old and (not until or until < old) and not note:
        raise ValueError("note: say why you are unlocking it")
    if until != old:
        with conn:
            conn.execute("UPDATE company SET locked_until = ? WHERE id = 1", (until,))
            log(conn, actor, None, "period locked" if until and until > (old or "") else "period unlocked",
                {"from": old, "to": until, "note": note})
    count = lambda sql: conn.execute(sql, (until or "",)).fetchone()[0]
    return {"locked_until": until, "left_open": {  # these cannot be finished while it is locked
        "invoices to review": count("""SELECT COUNT(*) FROM invoices WHERE status = 'needs_review' AND issue_state IS NULL
                                       AND issue_date <= ?"""),
        "bank lines to match": count("SELECT COUNT(*) FROM bank_txn_view WHERE state IN ('unmatched', 'partial') AND booked_on <= ?"),
        "journal entries to approve": count("SELECT COUNT(*) FROM journals WHERE status = 'needs_review' AND entry_date <= ?")}}


# ---------- writes ----------

def ingest(conn, data, actor="claude"):
    """Validate one extracted invoice and store it as needs_review. Returns the invoice row."""
    actor = to_actor(actor)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object for each invoice")
    for key, kind_of, what in (("seller", dict, "an object"), ("buyer", dict, "an object"), ("lines", list, "a list")):
        if data.get(key) and not isinstance(data[key], kind_of):
            raise ValueError(f"{key}: must be {what}")
    errors = []

    def check(fn):
        try:
            return fn()
        except ValueError as e:
            errors.append(str(e))

    kind, counterparty, side_check = None, {}, None
    try:
        kind, counterparty, side_check = detect_side(conn, data)
    except ValueError as e:
        errors.append(str(e))
    party = str(counterparty.get("name") or "").strip()
    if kind and not party:
        errors.append(f"{'buyer' if kind == 'receivable' else 'seller'}.name: required")
    check(lambda: clean_field("country", counterparty.get("country")))
    seller_bank = (data.get("seller") or {}).get("bank")
    bank = check(lambda: clean_bank(seller_bank, "seller.bank.")) if seller_bank else None
    tax_checks = check(lambda: clean_checks(data.get("checks") or [])) or []
    scenario = str(data.get("tax_scenario") or "").strip() or None
    account = check(lambda: posting_account(conn, data.get("account")))
    number = str(data.get("number") or "").strip()
    if not number and not data.get("receipt"):
        errors.append("number: required (receipts without one get a number from date and total)")
    issue_date = check(lambda: to_date(data.get("issue_date"), "issue_date"))
    if issue_date is None and not any(e.startswith("issue_date") for e in errors):
        errors.append("issue_date: required")
    due_date = check(lambda: to_date(data.get("due_date"), "due_date"))
    currency = check(lambda: to_currency(data.get("currency") or (get_company(conn) or {}).get("base_currency")))
    total = check(lambda: to_cents(data.get("total"), "total", currency))
    if total is None and not any(e.startswith("total") for e in errors):
        errors.append("total: required")
    tax = check(lambda: to_cents(data.get("tax"), "tax", currency)) or 0
    subtotal = check(lambda: to_cents(data.get("subtotal"), "subtotal", currency))
    if not number and issue_date and total is not None:
        number = f"RECEIPT {issue_date} {fmt(total, currency)}"  # the same slip twice is then a duplicate
    place = str(data.get("place_of_supply") or "").strip() or None
    split = check(lambda: clean_split(data.get("tax_split")))
    reverse = check(lambda: to_flag(data.get("reverse_charge"), "reverse_charge")) or 0
    doc_type = data.get("doc_type") or "invoice"
    if doc_type not in DOC_TYPES:
        errors.append(f"doc_type: one of {', '.join(DOC_TYPES)}")
    original_number = str(data.get("original_number") or "").strip() or None
    po_number = str(data.get("po_number") or "").strip() or None
    if po_number and kind == "receivable":
        errors.append("po_number: only on bills (to match them against your purchase order)")
    if original_number and doc_type == "invoice":
        errors.append("original_number: only on a credit note or debit note")
    paid = data.get("paid")
    if paid is not None:  # the document shows it is already paid, e.g. a receipt paid in cash
        if not isinstance(paid, dict) or not str(paid.get("method") or "").strip():
            errors.append('paid: {"method": "cash", "date": "YYYY-MM-DD", "reference": ...}')
            paid = None
        elif kind == "receivable":
            errors.append("paid: only for bills and receipts; record customer payments with pay")
            paid = None
        else:
            paid = {"method": str(paid["method"]).strip(), "reference": str(paid.get("reference") or "").strip() or None,
                    "date": check(lambda: to_date(paid.get("date"), "paid.date")) or issue_date}

    lines = []
    for n, line in enumerate(data.get("lines") or [], 1):
        f = f"lines[{n}]"
        if not isinstance(line, dict):
            errors.append(f"{f}: must be an object")
            continue
        desc = str(line.get("description") or "").strip()
        if not desc:
            errors.append(f"{f}.description: required")
        qty = line.get("quantity")
        try:
            qty = Decimal(str(qty)) if qty not in (None, "") else None
            if qty is not None and not qty.is_finite():
                raise InvalidOperation
        except InvalidOperation:
            errors.append(f"{f}.quantity: not a number: {line['quantity']!r}")
            qty = None
        unit = check(lambda: to_cents(line.get("unit_price"), f"{f}.unit_price", currency))
        amount = check(lambda: to_cents(line.get("amount"), f"{f}.amount", currency))
        if amount is None and qty is not None and unit is not None:
            amount = check(lambda: round_cents(qty * unit, f"{f}.amount"))
        if amount is None:
            errors.append(f"{f}.amount: required (or give quantity and unit_price)")
        rate = line.get("tax_rate")
        try:
            rate = float(Decimal(str(rate))) if rate not in (None, "") else None
            if rate is not None and not 0 <= rate <= 100:
                raise InvalidOperation
        except InvalidOperation:
            errors.append(f"{f}.tax_rate: a percentage from 0 to 100: {rate!r}")
            rate = None
        lines.append((desc, None if qty is None else float(qty), unit, amount, rate,
                      str(line.get("code") or "").strip() or None, str(line.get("unit") or "").strip() or None))

    if errors:
        raise ValueError("invoice not saved:\n  " + "\n  ".join(errors))

    if subtotal is None:
        subtotal = sum(l[3] for l in lines) if lines else total - tax
    source = Path(str(data["source_file"])).name if data.get("source_file") else None
    email = str(data.get("source_email") or "").strip()[:300] or None
    notes = str(data.get("notes") or "").strip() or None

    with conn:
        pid = upsert_party(conn, counterparty, kind)
        dup = conn.execute("SELECT id FROM invoices WHERE kind=? AND party_id=? AND number=?",
                           (kind, pid, number)).fetchone()
        if dup:
            raise ValueError(f"duplicate: {kind} {number} from {party} already exists as invoice id {dup[0]}")
        original = conn.execute(
            """SELECT id FROM invoices WHERE kind = ? AND party_id = ? AND doc_type <> 'credit_note' AND number = ?""",
            (kind, pid, original_number)).fetchone() if original_number else None
        if original_number and not original:  # stored unlinked; the bookkeeper links or rejects it in review
            tax_checks.append(("original invoice", "warn", f"{original_number} is not in the books", None))
        if email and (seen := conn.execute("SELECT id, number FROM invoices WHERE source_email = ?", (email,)).fetchone()):
            raise ValueError(f"duplicate: this email was entered already as {seen['number']} (invoice id {seen['id']})")
        cur = conn.execute(
            """INSERT INTO invoices(kind, party_id, number, issue_date, due_date, currency,
                 subtotal_cents, tax_cents, total_cents, source_file, source_email, notes, side_check, account_code,
                 place_of_supply, tax_split, reverse_charge, doc_type, original_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (kind, pid, number, issue_date, due_date, currency, subtotal, tax, total, source, email, notes, side_check,
             account, place, json.dumps(split) if split else None, reverse, doc_type, original and original[0]))
        inv_id = cur.lastrowid
        conn.executemany(
            """INSERT INTO line_items(invoice_id, description, quantity, unit_price_cents, amount_cents, tax_rate, item_code,
                 unit) VALUES (?,?,?,?,?,?,?,?)""",
            [(inv_id, *l) for l in lines])
        log(conn, actor, inv_id, "created", {"source_file": source})
        if paid and total and total > 0:
            pay_id = conn.execute(
                "INSERT INTO payments(invoice_id, paid_on, amount_cents, method, reference) VALUES (?,?,?,?,?)",
                (inv_id, paid["date"], total, paid["method"], paid["reference"])).lastrowid
            log(conn, actor, inv_id, "payment added", {"payment_id": pay_id, "amount_cents": total,
                                                       "paid_on": paid["date"], "method": paid["method"]})
        write_checks(conn, inv_id, tax_checks, scenario)
        dup_check(conn, inv_id)
        if po_number:
            link_po(conn, inv_id, po_number)
        if bank:  # the seller's account: the vendor's on a bill, ours on an invoice we sent
            owner = pid if kind == "payable" else None
            acct = find_account(conn, owner, bank, include_retired=True)
            acct_id = acct["id"] if acct else insert_account(conn, owner, bank, "invoice", inv_id)
            conn.execute("UPDATE invoices SET pay_to_account_id = ? WHERE id = ?", (acct_id, inv_id))
            if not acct:
                log(conn, actor, inv_id, "bank account added",
                    {"bank_account_id": acct_id, "owner": owner or "company", **bank})
    return get_row(conn, inv_id)


def update_invoice(conn, inv_id, fields, actor):
    """Change header fields. Logs a before/after diff of what actually changed."""
    actor = to_actor(actor)
    unknown = set(fields) - set(EDITABLE)
    if unknown:
        raise ValueError(f"cannot edit: {', '.join(sorted(unknown))} (editable: {', '.join(EDITABLE)})")
    before = get_row(conn, inv_id)
    if before["issue_state"] == "issued":
        raise ValueError("issued invoices are locked; void it and draft a new one")
    if before["issue_state"] == "draft" and set(fields) & {"kind", "number", "subtotal", "tax", "total"}:
        raise ValueError("on a draft, totals come from the lines and the number is given when it is issued")
    cols, diff = {}, {}
    currency = to_currency(fields["currency"]) if "currency" in fields else before["currency"]
    was, now = units(before["currency"]), units(currency)
    if was != now:  # the same amounts in the new currency's unit; what is also edited below replaces them
        cols = {k: round_cents(Decimal(before[k]) * now / was, k) for k in ("subtotal_cents", "tax_cents", "total_cents")}
    for key, value in fields.items():
        if key == "kind":
            if value not in KINDS:
                raise ValueError("kind: must be 'payable' or 'receivable'")
            new, old, col = value, before["kind"], "kind"
        elif key == "party":
            new, old, col = to_text(value, "party"), before["party"], "party_id"
        elif key in ("subtotal", "tax", "total"):
            new, old, col = to_cents(value, key, currency), cols.get(f"{key}_cents", before[f"{key}_cents"]), f"{key}_cents"
            if new is None and key != "tax":
                raise ValueError(f"{key}: required")
            new = new or 0
        elif key in ("issue_date", "due_date"):
            new, old, col = to_date(value, key), before[key], key
            if new is None and key == "issue_date":
                raise ValueError("issue_date: required")
        elif key == "currency":
            new, old, col = currency, before["currency"], "currency"
        elif key == "account":
            new, old, col = posting_account(conn, value), before["account_code"], "account_code"
        elif key == "reverse_charge":
            new, old, col = to_flag(value, key), before["reverse_charge"], "reverse_charge"
        elif key == "po_number":
            if before["kind"] != "payable":
                raise ValueError("po_number: only on bills")
            new, old, col = str(value or "").strip() or None, None, "po_number"
        elif key == "tax_split":  # on a recorded invoice it only divides the tax it shows
            split = clean_split(value)
            new, old, col = json.dumps(split) if split else None, before["tax_split"], "tax_split"
        else:  # number, notes, place_of_supply
            new, old, col = (str(value or "").strip() or None), before[key], key
            if key == "number" and not new:
                raise ValueError("number: required")
        if new != old:
            diff[key] = [old, new]
            cols[col] = new
    po = cols.pop("po_number", None) if "po_number" in cols else False
    if not cols and po is False:
        return before
    if before["status"] == "approved":
        check_lock(conn, before["issue_date"], cols.get("issue_date"), inv_id=inv_id)
    if {"currency", "kind"} & set(cols) and conn.execute(
            "SELECT 1 FROM payments WHERE invoice_id = ? AND bank_txn_id IS NOT NULL", (inv_id,)).fetchone():
        raise ValueError("currency, kind: a bank line is matched to this invoice; unmatch it first")
    with conn:
        if po is not False:
            link_po(conn, inv_id, po)
        if not cols:
            log(conn, actor, inv_id, "edited", diff)
            return get_row(conn, inv_id)
        if "party_id" in cols:
            cols["party_id"] = upsert_party(conn, {"name": cols["party_id"]}, cols.get("kind", before["kind"]))
        sets = ", ".join(f"{c} = ?" for c in cols)
        try:
            conn.execute(f"UPDATE invoices SET {sets} WHERE id = ?", (*cols.values(), inv_id))
            if was != now:
                for table, columns in (("line_items", ("unit_price_cents", "amount_cents")), ("payments", ("amount_cents",))):
                    conn.execute(f"UPDATE {table} SET " + ", ".join(
                        f"{c} = CAST(ROUND({c} * {now}.0 / {was}) AS INTEGER)" for c in columns) + " WHERE invoice_id = ?", (inv_id,))
            if ("tax_split" in cols or was != now) and before["issue_state"] == "draft":  # tax per part changes a draft's totals
                store_lines(conn, inv_id, [tuple(r) for r in conn.execute(
                    """SELECT description, quantity, unit_price_cents, amount_cents, tax_rate, item_code, unit
                       FROM line_items WHERE invoice_id = ? ORDER BY id""", (inv_id,))])
        except sqlite3.IntegrityError:
            raise ValueError("another invoice already has this kind, party and number")
        if before["kind"] == "payable" and conn.execute("SELECT order_id FROM invoices WHERE id = ?", (inv_id,)).fetchone()[0]:
            po_check(conn, inv_id)
        if not before["issue_state"]:
            dup_check(conn, inv_id)
        log(conn, actor, inv_id, "edited", diff)
    return get_row(conn, inv_id)


def dup_check(conn, inv_id):
    """Warn when the same document seems to be in the books already under another spelling of the number or the
    contact (an exact repeat is refused). Call inside a transaction."""
    conn.execute("DELETE FROM invoice_checks WHERE invoice_id = ? AND rule = ?", (inv_id, DUP_RULE))
    inv = get_row(conn, inv_id)
    key = invoice_key(inv["number"])
    for o in conn.execute("""SELECT id, number, party, issue_date FROM invoice_view WHERE id <> ? AND status <> 'rejected'
                             AND kind = ? AND doc_type = ? AND currency = ? AND total_cents = ? ORDER BY id""",
                          (inv_id, inv["kind"], inv["doc_type"], inv["currency"], inv["total_cents"])):
        # Same number and total, plus the same date or contact. A receipt's number is made from its date and total,
        # so for receipts only the contact tells.
        if key and invoice_key(o["number"]) == key and (similar_names(o["party"], inv["party"]) or (
                o["issue_date"] == inv["issue_date"] and not inv["number"].startswith("RECEIPT "))):
            conn.execute("INSERT INTO invoice_checks(invoice_id, rule, result, detail) VALUES (?,?,'warn',?)",
                         (inv_id, DUP_RULE, f"looks like {o['number']} from {o['party']} of {o['issue_date']} (id {o['id']})"))
            return


def set_status(conn, inv_id, status, actor):
    actor = to_actor(actor)
    if status not in STATUSES:
        raise ValueError(f"status: one of {', '.join(STATUSES)}")
    if status == "approved" and actor.lower() == "claude":
        raise ValueError("only a person can approve an invoice")
    row = get_row(conn, inv_id)
    old = row["status"]
    if row["issue_state"] == "issued" and status not in (old, "rejected"):
        raise ValueError("an issued invoice can only be voided (rejected); its number stays used")
    if row["issue_state"] == "draft" and status == "approved":
        raise ValueError("drafts are approved by issuing them")
    # A credit note counts in the reports on its own, so it must not outlive the invoice it lowers.
    if status == "rejected" and old != status:
        note = conn.execute("""SELECT number FROM invoices WHERE original_id = ? AND doc_type = 'credit_note'
                               AND status = 'approved'""", (inv_id,)).fetchone()
        if note:
            raise ValueError(f"credit note {note['number']} still counts against it; reject or void that first")
    if status == "approved" and row["doc_type"] == "credit_note" and row["original_id"] \
            and get_row(conn, row["original_id"])["status"] == "rejected":
        raise ValueError(f"the invoice it corrects ({row['original_number']}) is rejected")
    if old != status:
        if "approved" in (old, status):
            check_lock(conn, row["issue_date"], inv_id=inv_id)
        with conn:
            conn.execute("UPDATE invoices SET status = ? WHERE id = ?", (status, inv_id))
            log(conn, actor, inv_id, status, {"from": old})
    return get_row(conn, inv_id)


def add_payment(conn, inv_id, amount, paid_on=None, method=None, reference=None, actor="claude", bank_txn_id=None, fx=None):
    """fx, from match_txn, is for a bank line in another currency: {"bank_cents", "invoice_rate", "book_cents"}."""
    actor = to_actor(actor)
    cents = to_cents(amount, "amount", get_row(conn, inv_id)["currency"])
    if not cents or cents <= 0:
        raise ValueError("amount: must be more than zero")
    paid_on = to_date(paid_on, "date") or datetime.date.today().isoformat()
    check_lock(conn, paid_on)
    with conn:
        cur = conn.execute(
            """INSERT INTO payments(invoice_id, paid_on, amount_cents, method, reference, bank_txn_id, bank_cents,
                                    invoice_rate, book_cents) VALUES (?,?,?,?,?,?,?,?,?)""",
            (inv_id, paid_on, cents, method or None, reference or None, bank_txn_id,
             *((fx or {}).get(k) for k in ("bank_cents", "invoice_rate", "book_cents"))))
        log(conn, actor, inv_id, "payment matched" if bank_txn_id else "payment added",
            {"payment_id": cur.lastrowid, "amount_cents": cents, "paid_on": paid_on, "method": method,
             "reference": reference, "bank_txn_id": bank_txn_id, **(fx or {})})
    return get_row(conn, inv_id)


def delete_payment(conn, payment_id, actor):
    actor = to_actor(actor)
    p = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if not p:
        raise LookupError(f"no payment {payment_id}")
    if get_row(conn, p["invoice_id"])["status"] == "approved":
        check_lock(conn, p["paid_on"])
    with conn:
        conn.execute("DELETE FROM payments WHERE id = ?", (payment_id,))
        log(conn, actor, p["invoice_id"], "payment removed", dict(p))  # full row kept in the log
    return get_row(conn, p["invoice_id"])


# ---------- company profile and contacts ----------

def clean_field(key, value):
    if key == "tax_id":
        return norm_tax_id(value)
    if key == "country":
        v = str(value or "").strip().upper()
        if v and (len(v) != 2 or not v.isalpha()):
            raise ValueError(f"country: use a 2-letter code like NL, NO, IN: {value!r}")
        return v or None
    if key in ("currency", "base_currency"):
        return to_currency(value) if value else None
    if key == "role":
        if value not in ROLES:
            raise ValueError("role: one of customer, vendor, both")
        return value
    if key in ("next_invoice_no", "next_credit_note_no", "next_debit_note_no"):
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key}: a whole number: {value!r}")
        if n < 1:
            raise ValueError(f"{key}: 1 or more")
        return n
    if key in ("invoice_prefix", "credit_note_prefix", "debit_note_prefix"):
        return str(value or "").strip() or {"invoice_prefix": "INV-{year}-", "credit_note_prefix": "CN-{year}-",
                                           "debit_note_prefix": "DN-{year}-"}[key]
    if key == "payment_terms_days":
        if value in (None, ""):
            return None
        try:
            days = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"payment_terms_days: a whole number of days: {value!r}")
        if not 0 <= days <= 365:
            raise ValueError("payment_terms_days: between 0 and 365")
        return days
    if key == "peppol_id":
        v = re.sub(r"\s+", "", str(value or ""))
        if v and not re.fullmatch(r"\d{4}:[^:]+", v):
            raise ValueError(f"peppol_id: scheme and id like 0106:12345678 or 0192:923609016: {value!r}")
        return v or None
    if key == "phone":
        v = re.sub(r"[\s().\-]", "", str(value or ""))
        if v and not re.fullmatch(r"\+[1-9]\d{6,14}", v):
            raise ValueError(f"phone: start with the country code, like +31 6 1234 5678: {value!r}")
        return v or None
    if key == "language":
        v = str(value or "").strip().lower()
        if v in ("", "en"):
            return None
        if v not in LANGUAGES:
            raise ValueError(f"language: one of en, {', '.join(LANGUAGES)}: {value!r}")
        return v
    if key == "other_names":
        return "\n".join(n.strip() for n in re.split(r"[\n;]", str(value or "")) if n.strip()) or None
    v = to_text(value, key)
    if key in ("name", "legal_name") and not v:
        raise ValueError(f"{key}: required")
    return v


def clean_fields(fields, allowed):
    unknown = set(fields) - set(allowed)
    if unknown:
        raise ValueError(f"cannot set: {', '.join(sorted(unknown))} (allowed: {', '.join(allowed)})")
    return {k: clean_field(k, v) for k, v in fields.items()}


def get_company(conn):
    row = conn.execute("SELECT * FROM company WHERE id = 1").fetchone()
    return dict(row) if row else None


def set_company(conn, fields, actor):
    actor = to_actor(actor)
    clean = clean_fields(fields, COMPANY_FIELDS)
    before = get_company(conn) or {}
    if not before and "legal_name" not in clean:
        raise ValueError("legal_name: required")
    if "base_currency" in clean and not clean["base_currency"]:
        raise ValueError("base_currency: required")
    diff = {k: [before.get(k), v] for k, v in clean.items() if before.get(k) != v}
    if diff:
        with conn:
            if before:
                conn.execute(f"UPDATE company SET {', '.join(f'{k} = ?' for k in diff)} WHERE id = 1",
                             [v[1] for v in diff.values()])
            else:
                conn.execute(f"INSERT INTO company(id, {', '.join(clean)}) VALUES (1, {', '.join('?' * len(clean))})",
                             list(clean.values()))
            log(conn, actor, None, "company updated", diff)
    return get_company(conn)


def list_contacts(conn):
    return [dict(r) for r in conn.execute(
        """SELECT p.*, COUNT(i.id) AS invoices FROM parties p LEFT JOIN invoices i ON i.party_id = p.id
           GROUP BY p.id ORDER BY p.name COLLATE NOCASE""")]


def get_contact(conn, contact_id):
    row = conn.execute("SELECT * FROM parties WHERE id = ?", (contact_id,)).fetchone()
    if not row:
        raise LookupError(f"no contact {contact_id}")
    return {"contact": dict(row), "invoices": list_invoices(conn, party_id=contact_id),
            "bank_accounts": list_bank_accounts(conn, contact_id), "owner_rules": list_owner_rules(conn, contact_id)}


# ---------- the owner's standing answers ----------

def list_owner_rules(conn, contact_id=None):
    """Saved owner rules: all of them, or those for one contact plus the ones for every contact."""
    sql = """SELECT r.id, r.party_id AS contact_id, p.name AS contact, r.rule, r.created_by, r.created_at
             FROM owner_rules r LEFT JOIN parties p ON p.id = r.party_id"""
    if contact_id is None:
        return [dict(x) for x in conn.execute(sql + " ORDER BY p.name IS NOT NULL, p.name COLLATE NOCASE, r.id")]
    return [dict(x) for x in conn.execute(sql + " WHERE r.party_id = ? OR r.party_id IS NULL ORDER BY r.party_id IS NULL, r.id",
                                          (contact_id,))]


def add_owner_rule(conn, rule, contact_id, actor):
    actor, rule = to_actor(actor), clean_field("rule", rule)
    if not rule:
        raise ValueError("rule: say what to do, for example \"always rent, account 6200\"")
    if contact_id is not None:
        get_contact(conn, contact_id)  # LookupError for a wrong id
    with conn:
        rid = conn.execute("INSERT INTO owner_rules(party_id, rule, created_by) VALUES (?,?,?)",
                           (contact_id, rule, actor)).lastrowid
        log(conn, actor, None, "rule saved", {"rule_id": rid, "contact_id": contact_id, "rule": rule})
    return next(r for r in list_owner_rules(conn) if r["id"] == rid)


def forget_owner_rule(conn, rule_id, actor):
    actor = to_actor(actor)
    row = conn.execute("SELECT * FROM owner_rules WHERE id = ?", (rule_id,)).fetchone()
    if not row:
        raise LookupError(f"no rule {rule_id}")
    with conn:
        conn.execute("DELETE FROM owner_rules WHERE id = ?", (rule_id,))
        log(conn, actor, None, "rule removed", {"rule_id": rule_id, "contact_id": row["party_id"], "rule": row["rule"]})
    return {"removed": rule_id}


def save_contact(conn, contact_id, fields, actor):
    """Create a contact (contact_id None) or change one. Logged like invoice edits."""
    actor = to_actor(actor)
    clean = clean_fields(fields, CONTACT_FIELDS)
    try:
        with conn:
            if contact_id is None:
                if "name" not in clean:
                    raise ValueError("name: required")
                clean.setdefault("role", "vendor")
                contact_id = conn.execute(
                    f"INSERT INTO parties({', '.join(clean)}) VALUES ({', '.join('?' * len(clean))})",
                    list(clean.values())).lastrowid
                log(conn, actor, None, "contact added", {"contact_id": contact_id, **clean})
            else:
                before = get_contact(conn, contact_id)["contact"]
                diff = {k: [before[k], v] for k, v in clean.items() if before[k] != v}
                if diff:
                    conn.execute(f"UPDATE parties SET {', '.join(f'{k} = ?' for k in diff)} WHERE id = ?",
                                 (*[v[1] for v in diff.values()], contact_id))
                    log(conn, actor, None, "contact edited", {"contact_id": contact_id, **diff})
    except sqlite3.IntegrityError:
        raise ValueError(f"a contact named {clean.get('name')!r} already exists")
    return get_contact(conn, contact_id)


# ---------- bank accounts ----------

def check_iban(value, prefix=""):
    iban = re.sub(r"[^0-9A-Z]", "", str(value or "").upper())
    if not iban:
        return None
    # shortcut: checks format and the mod-97 checksum, not each country's exact length;
    # add a per-country length table if wrong-length IBANs ever get through.
    ok = re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", iban) and \
        int("".join(str(int(c, 36)) for c in iban[4:] + iban[:4])) % 97 == 1
    if not ok:
        raise ValueError(f"{prefix}iban: not a valid IBAN (format or check digits): {value!r}")
    return iban


def clean_bank(fields, prefix=""):
    if not isinstance(fields, dict):
        raise ValueError(f"{prefix.rstrip('.')}: must be an object with iban, bic, ...")
    unknown = set(fields) - set(BANK_FIELDS)
    if unknown:
        raise ValueError(f"{prefix}cannot set: {', '.join(sorted(unknown))} (allowed: {', '.join(BANK_FIELDS)})")
    out = {}
    for key, value in fields.items():
        if key == "iban":
            out[key] = check_iban(value, prefix)
        elif key == "bic":
            bic = re.sub(r"\s", "", str(value or "").upper()) or None
            if bic and not re.fullmatch(r"[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?", bic):
                raise ValueError(f"{prefix}bic: not a valid BIC/SWIFT code: {value!r}")
            out[key] = bic
        elif key in ("account_number", "bank_code"):
            out[key] = re.sub(r"[\s.-]", "", str(value or "")).upper() or None
        elif key == "currency":
            out[key] = to_currency(value) if value else None
        else:
            out[key] = str(value or "").strip() or None
    if not out.get("iban") and not out.get("account_number"):
        raise ValueError(f"{prefix}iban or account_number: one is required")
    return out


def find_account(conn, party_id, acct, include_retired=False):
    """The same account already on file for this owner (party_id None = our company)."""
    if acct.get("iban"):
        sql, args = "iban = ?", [acct["iban"]]
    else:
        sql, args = "iban IS NULL AND account_number = ? AND bank_code IS ?", [acct["account_number"], acct.get("bank_code")]
    if not include_retired:
        sql += " AND status <> 'retired'"
    row = conn.execute(f"SELECT * FROM bank_accounts WHERE party_id IS ? AND {sql} "
                       "ORDER BY status = 'retired', id DESC", [party_id, *args]).fetchone()
    return dict(row) if row else None


def insert_account(conn, party_id, acct, source, invoice_id=None):
    cols = {**acct, "party_id": party_id, "source": source, "source_invoice_id": invoice_id}
    return conn.execute(f"INSERT INTO bank_accounts({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                        list(cols.values())).lastrowid


def get_bank_account(conn, account_id):
    row = conn.execute("SELECT * FROM bank_accounts WHERE id = ?", (account_id,)).fetchone()
    if not row:
        raise LookupError(f"no bank account {account_id}")
    return dict(row)


def list_bank_accounts(conn, party_id=None):
    """Accounts of one contact, or of our company when party_id is None. Retired ones last."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM bank_accounts WHERE party_id IS ? ORDER BY status = 'retired', id", (party_id,))]


def add_bank_account(conn, party_id, fields, actor):
    """A person (or Claude, on the user's word) adds an account. It starts unverified either way. Adding one of ours
    again with another UPI ID sets that, and it needs verifying again."""
    actor = to_actor(actor)
    upi = None
    if isinstance(fields, dict):
        upi = str(fields.get("upi_id") or "").strip() or None
        fields = {k: v for k, v in fields.items() if k != "upi_id"}
    acct = clean_bank(fields)
    if party_id is not None:
        get_contact(conn, party_id)
    if upi:
        if party_id is not None:
            raise ValueError("upi_id: only for your own accounts")
        if not re.fullmatch(r"[A-Za-z0-9._-]{2,256}@[A-Za-z][A-Za-z0-9]{1,63}", upi):
            raise ValueError(f"upi_id: looks like name@bank: {upi!r}")
        acct["upi_id"] = upi
    existing = find_account(conn, party_id, acct)
    if existing and upi and upi != existing["upi_id"]:
        with conn:
            conn.execute("""UPDATE bank_accounts SET upi_id = ?, status = 'unverified', verified_by = NULL,
                            verified_at = NULL, verify_note = NULL WHERE id = ?""", (upi, existing["id"]))
            log(conn, actor, None, "UPI ID set", {"bank_account_id": existing["id"], "upi_id": [existing["upi_id"], upi]})
        return get_bank_account(conn, existing["id"])
    if existing:
        raise ValueError(f"already on file as bank account {existing['id']} ({existing['status']})")
    with conn:
        acct_id = insert_account(conn, party_id, acct, "person")
        log(conn, actor, None, "bank account added", {"bank_account_id": acct_id, "owner": party_id or "company", **acct})
    return get_bank_account(conn, acct_id)


def set_bank_status(conn, account_id, status, actor, note=None):
    """Verify or retire. Verifying needs a person and a note saying how the details were confirmed."""
    actor = to_actor(actor)
    acct = get_bank_account(conn, account_id)
    note = str(note or "").strip() or None
    if status == "verified":
        if actor.lower() == "claude":
            raise ValueError("only a person can verify bank details")
        if not note:
            raise ValueError("note: say how you confirmed these details, e.g. "
                             "'called the vendor on the number in our contract'")
        if acct["status"] == "retired":
            raise ValueError("a retired account cannot be verified; add it again if it is back in use")
    elif status != "retired":
        raise ValueError("status: verified or retired")
    if acct["status"] == status:
        return acct
    with conn:
        if status == "verified":
            conn.execute("""UPDATE bank_accounts SET status = 'verified', verified_by = ?,
                            verified_at = CURRENT_TIMESTAMP, verify_note = ? WHERE id = ?""", (actor, note, account_id))
        else:
            conn.execute("UPDATE bank_accounts SET status = 'retired' WHERE id = ?", (account_id,))
        log(conn, actor, acct["source_invoice_id"], f"bank account {status}",
            {"bank_account_id": account_id, "owner": acct["party_id"] or "company", "note": note})
    return get_bank_account(conn, account_id)


# ---------- country rules and tax checks ----------

RULES_REQUIRED = ("tax_name", "rates", "invoice_must_show")


def set_rules(conn, country, rules, actor):
    """Save the rules Claude worked out for one country, replacing earlier ones."""
    actor = to_actor(actor)
    country = clean_field("country", country)
    if not country:
        raise ValueError("country: required")
    if not isinstance(rules, dict):
        raise ValueError("rules: must be a JSON object")
    missing = [k for k in RULES_REQUIRED if not rules.get(k)]
    if missing:
        raise ValueError(f"rules: missing {', '.join(missing)}")
    for key in ("rates", "invoice_must_show"):
        if not isinstance(rules[key], list):
            raise ValueError(f"rules.{key}: must be a list")
    sources = rules.get("sources") or []
    if not isinstance(sources, list) or not all(str(u).startswith(("https://", "http://")) for u in sources):
        raise ValueError("rules.sources: a list of http(s) links")
    if "return" in rules:
        clean_return(rules["return"])
    rules = {**rules, "country": country}
    before = get_rules(conn, country)
    with conn:
        conn.execute("""INSERT INTO country_rules(country, rules, checked_on, updated_by)
                        VALUES (?, ?, date('now'), ?)
                        ON CONFLICT(country) DO UPDATE SET rules = excluded.rules,
                          checked_on = excluded.checked_on, updated_by = excluded.updated_by""",
                     (country, json.dumps(rules, ensure_ascii=False), actor))
        log(conn, actor, None, "tax rules updated" if before else "tax rules added",
            {"country": country, "sources": sources})
    return get_rules(conn, country)


def get_rules(conn, country):
    row = conn.execute("SELECT * FROM country_rules WHERE country = ?",
                       (str(country or "").strip().upper(),)).fetchone()
    return {**dict(row), "rules": json.loads(row["rules"])} if row else None


def list_rules(conn):
    return [{"country": r["country"], "checked_on": r["checked_on"], "updated_by": r["updated_by"],
             "tax_name": json.loads(r["rules"]).get("tax_name")}
            for r in conn.execute("SELECT * FROM country_rules ORDER BY country")]


def clean_checks(checks):
    if not isinstance(checks, list):
        raise ValueError("checks: must be a list")
    rows = []
    for n, c in enumerate(checks, 1):
        f = f"checks[{n}]"
        if not isinstance(c, dict):
            raise ValueError(f"{f}: must be an object with rule, result, detail")
        rule = str(c.get("rule") or "").strip()
        if not rule:
            raise ValueError(f"{f}.rule: required")
        if c.get("result") not in CHECK_RESULTS:
            raise ValueError(f"{f}.result: one of pass, warn, fail")
        rows.append((rule, c["result"], str(c.get("detail") or "").strip() or None,
                     clean_field("country", c.get("country"))))
    return rows


def write_checks(conn, inv_id, rows, scenario):
    # Purchase order, duplicate and supplier filing checks (named after the filing, see match_filings) are not tax
    # checks: keep them.
    conn.execute("""DELETE FROM invoice_checks WHERE invoice_id = ? AND rule NOT IN (?, ?) AND rule NOT IN (
                      SELECT json_extract(detail, '$.source') FROM audit_log WHERE action = ?)""",
                 (inv_id, PO_RULE, DUP_RULE, FILING_MATCHED))
    conn.executemany("INSERT INTO invoice_checks(invoice_id, rule, result, detail, country) VALUES (?,?,?,?,?)",
                     [(inv_id, *r) for r in rows])
    if scenario is not None:
        conn.execute("UPDATE invoices SET tax_scenario = ? WHERE id = ?", (scenario, inv_id))


def set_checks(conn, inv_id, data, actor):
    """Replace an invoice's tax checks, e.g. after the rules were refreshed."""
    actor = to_actor(actor)
    get_row(conn, inv_id)
    if not isinstance(data, dict):
        raise ValueError('expected {"tax_scenario": "...", "checks": [...]}')
    rows = clean_checks(data.get("checks") or [])
    scenario = str(data.get("tax_scenario") or "").strip() or None
    with conn:
        write_checks(conn, inv_id, rows, scenario)
        log(conn, actor, inv_id, "tax checked",
            {"tax_scenario": scenario, "warn_or_fail": [r[0] for r in rows if r[1] != "pass"]})
    return get_invoice(conn, inv_id)


# ---------- invoices we create and send ----------

def price_lines(lines, currency):
    """Validate lines and work out each amount. Rows match line_items columns."""
    if not isinstance(lines, list) or not lines:
        raise ValueError("lines: at least one line is required")
    rows, errors = [], []
    for n, line in enumerate(lines, 1):
        f = f"lines[{n}]"
        if not isinstance(line, dict):
            errors.append(f"{f}: must be an object"); continue
        desc = str(line.get("description") or "").strip()
        if not desc:
            errors.append(f"{f}.description: required")
        try:
            qty = Decimal(str(line["quantity"])) if line.get("quantity") not in (None, "") else Decimal(1)
            rate = Decimal(str(line["tax_rate"])) if line.get("tax_rate") not in (None, "") else Decimal(0)
        except InvalidOperation:
            errors.append(f"{f}: quantity and tax_rate must be plain numbers"); continue
        if not qty.is_finite() or not rate.is_finite() or not 0 <= rate <= 100:
            errors.append(f"{f}.tax_rate: a percentage from 0 to 100"); continue
        try:
            unit = to_cents(line.get("unit_price"), f"{f}.unit_price", currency)
        except ValueError as e:
            errors.append(str(e)); continue
        if unit is None:
            errors.append(f"{f}.unit_price: required"); continue
        try:
            amount = round_cents(qty * unit, f"{f}.amount")
        except ValueError as e:
            errors.append(str(e)); continue
        rows.append((desc, float(qty), unit, amount, float(rate),
                     str(line.get("code") or "").strip() or None, str(line.get("unit") or "").strip() or None))
    if errors:
        raise ValueError("\n  ".join(errors))
    return rows


def clean_split(value):
    """How each rate's tax is divided, e.g. India: CGST 50 + SGST 50 within a state, IGST 100 between states.
    Accepts [{"name": "CGST", "share": 50}, ...] or the text "CGST 50, SGST 50". None means one undivided tax."""
    if value in (None, "", []):
        return None
    if isinstance(value, str):
        parts = []
        for chunk in value.split(","):
            m = re.fullmatch(r"\s*(.+?)\s+(\d+(?:\.\d+)?)\s*%?\s*", chunk)
            if not m:
                raise ValueError(f"tax_split: write it like 'CGST 50, SGST 50': {value!r}")
            parts.append({"name": m[1], "share": m[2]})
        value = parts
    if not isinstance(value, list) or not all(isinstance(p, dict) for p in value):
        raise ValueError('tax_split: a list like [{"name": "CGST", "share": 50}, {"name": "SGST", "share": 50}]')
    out = []
    for p in value:
        name = str(p.get("name") or "").strip()
        try:
            share = Decimal(str(p.get("share")))
        except InvalidOperation:
            share = Decimal(-1)
        if not name or not share.is_finite() or share <= 0:
            raise ValueError("tax_split: each part needs a name and a share above 0")
        out.append({"name": name, "share": float(share)})
    if sum(Decimal(str(p["share"])) for p in out) != 100:
        raise ValueError("tax_split: shares must add up to 100")
    return out


def tax_by_rate(rows, split=None, stored=None):
    """{rate: [base_cents, tax_cents, [(part name, part rate, part tax_cents)]]}.
    Tax is rounded once per rate, or once per part when split, as tax authorities require.
    stored is the tax already on a saved document, which wins: it can be rounded differently if it was made when all
    currencies had two decimals."""
    cents = lambda d: int(d.quantize(Decimal(1), ROUND_HALF_UP))
    groups = {}
    for row in rows:
        groups.setdefault(row[4] or 0, [0, 0, []])[0] += row[3]
    for rate, g in groups.items():
        if split and rate:
            g[2] = [(p["name"], float(Decimal(str(rate)) * Decimal(str(p["share"])) / 100),
                     cents(Decimal(g[0]) * Decimal(str(rate)) * Decimal(str(p["share"])) / 10000)) for p in split]
            g[1] = sum(part[2] for part in g[2])
        else:
            g[1] = cents(Decimal(g[0]) * Decimal(str(rate)) / 100)
    off = 0 if stored is None else stored - sum(g[1] for g in groups.values())
    if off and groups:
        g = max(groups.values(), key=lambda g: abs(g[1]))
        g[1] += off
        if g[2]:
            g[2][-1] = (*g[2][-1][:2], g[2][-1][2] + off)
    return groups


def store_lines(conn, inv_id, rows):
    conn.execute("DELETE FROM line_items WHERE invoice_id = ?", (inv_id,))
    conn.executemany("""INSERT INTO line_items(invoice_id, description, quantity, unit_price_cents, amount_cents,
                          tax_rate, item_code, unit) VALUES (?,?,?,?,?,?,?,?)""", [(inv_id, *r) for r in rows])
    split = conn.execute("SELECT tax_split FROM invoices WHERE id = ?", (inv_id,)).fetchone()[0]
    subtotal = sum(r[3] for r in rows)
    tax = sum(g[1] for g in tax_by_rate(rows, split and json.loads(split)).values())
    conn.execute("UPDATE invoices SET subtotal_cents = ?, tax_cents = ?, total_cents = ? WHERE id = ?",
                 (subtotal, tax, subtotal + tax, inv_id))
    return subtotal + tax


def clean_draft(conn, data):
    """Validate a draft invoice. Returns the values insert_draft saves."""
    company = get_company(conn)
    if not company:
        raise ValueError("set up the company profile first (books.py company legal_name=...)")
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    errors = []

    def check(fn):
        try:
            return fn()
        except (ValueError, LookupError) as e:
            errors.append(str(e).strip("'\""))

    doc_type = data.get("doc_type") or "invoice"
    original = None
    if doc_type not in DOC_TYPES:
        errors.append(f"doc_type: one of {', '.join(DOC_TYPES)}")
    elif doc_type != "invoice":  # a note copies the customer, currency and tax treatment of the invoice it corrects
        original = check(lambda: get_row(conn, int(data.get("original_id") or 0)))
        if original and (original["kind"] != "receivable" or original["issue_state"] != "issued"
                         or original["status"] != "approved" or original["doc_type"] != "invoice"):
            errors.append("original_id: an invoice issued here and not void")
            original = None
        if original:  # a credit note without lines credits the whole invoice
            data = {"customer": {"id": original["party_id"]}, "currency": original["currency"],
                    "place_of_supply": original["place_of_supply"], "reverse_charge": original["reverse_charge"],
                    "tax_split": json.loads(original["tax_split"]) if original["tax_split"] else None,
                    "lines": [{"description": l["description"], "quantity": l["quantity"],
                               "unit_price": fmt(l["unit_price_cents"], original["currency"]), "tax_rate": l["tax_rate"],
                               "code": l["item_code"], "unit": l["unit"]} for l in get_invoice(conn, original["id"])["lines"]]
                    if doc_type == "credit_note" else None} | {k: v for k, v in data.items() if v is not None}
        elif not any(e.startswith("original_id") for e in errors):
            errors.append("original_id: the id of the invoice this note corrects")
    customer = data.get("customer")
    if not isinstance(customer, dict) or not (customer.get("id") or str(customer.get("name") or "").strip()):
        errors.append('customer: {"id": contact id} or {"name": ..., "tax_id": ..., "address": ..., "country": ...}')
        customer = {}
    contact = check(lambda: get_contact(conn, int(customer["id"]))["contact"]) if customer.get("id") else None
    currency = check(lambda: to_currency(data.get("currency") or (contact or {}).get("currency")
                                         or company["base_currency"]))
    rows = check(lambda: price_lines(data.get("lines"), currency)) or []
    issue_date = check(lambda: to_date(data.get("issue_date"), "issue_date")) or datetime.date.today().isoformat()
    due_date = check(lambda: to_date(data.get("due_date"), "due_date"))
    tax_checks = check(lambda: clean_checks(data.get("checks") or [])) or []
    scenario = str(data.get("tax_scenario") or "").strip() or None
    notes = str(data.get("notes") or "").strip() or None
    place = str(data.get("place_of_supply") or "").strip() or None
    split = check(lambda: clean_split(data.get("tax_split")))
    reverse = check(lambda: to_flag(data.get("reverse_charge"), "reverse_charge")) or 0
    if errors:
        raise ValueError("draft not saved:\n  " + "\n  ".join(errors))
    return {"customer": {"name": contact["name"]} if contact else customer, "rows": rows, "checks": tax_checks,
            "header": {"issue_date": issue_date, "due_date": due_date, "currency": currency, "notes": notes,
                       "tax_scenario": scenario, "place_of_supply": place,
                       "tax_split": json.dumps(split) if split else None, "reverse_charge": reverse,
                       "doc_type": doc_type, "original_id": original and original["id"]}}


def insert_draft(conn, d, actor):
    """Save what clean_draft returned. Call inside a transaction."""
    h = {"party_id": upsert_party(conn, d["customer"], "receivable"), "number": f"DRAFT-{os.urandom(6).hex()}", **d["header"]}
    inv_id = conn.execute(
        f"""INSERT INTO invoices(kind, issue_state, subtotal_cents, total_cents, {', '.join(h)})
            VALUES ('receivable', 'draft', 0, 0, {', '.join('?' * len(h))})""", tuple(h.values())).lastrowid
    conn.execute("UPDATE invoices SET number = ? WHERE id = ?", (f"DRAFT-{inv_id}", inv_id))
    total = store_lines(conn, inv_id, d["rows"])
    write_checks(conn, inv_id, d["checks"], h["tax_scenario"])
    log(conn, actor, inv_id, "draft created", {"total_cents": total})
    return inv_id


def create_draft(conn, data, actor="claude"):
    """Draft an invoice to a customer. It gets its number when a person issues it."""
    actor = to_actor(actor)
    d = clean_draft(conn, data)
    with conn:
        inv_id = insert_draft(conn, d, actor)
    return get_row(conn, inv_id)


def set_draft_lines(conn, inv_id, lines, actor):
    actor = to_actor(actor)
    row = get_row(conn, inv_id)
    if row["issue_state"] != "draft":
        raise ValueError("only a draft's lines can be changed")
    rows = price_lines(lines, row["currency"])
    with conn:
        total = store_lines(conn, inv_id, rows)
        log(conn, actor, inv_id, "lines changed", {"total_cents": [row["total_cents"], total], "lines": len(rows)})
    return get_invoice(conn, inv_id)


def our_bank_account(conn, currency):
    """Our verified account to print, preferring one in the invoice's currency."""
    row = conn.execute("""SELECT * FROM bank_accounts WHERE party_id IS NULL AND status = 'verified'
                          ORDER BY currency IS ? DESC, id LIMIT 1""", (currency,)).fetchone()
    return dict(row) if row else None


def invoice_prefix(prefix, day):
    """{year} is the calendar year; {fy} the financial year, e.g. 2026-27."""
    # shortcut: {fy} starts in April (India, and close to the UK); add a company setting for other start months.
    fy = day.year if day.month >= 4 else day.year - 1
    return prefix.replace("{year}", str(day.year)).replace("{fy}", f"{fy}-{(fy + 1) % 100:02d}")


def issue_invoice(conn, inv_id, actor):
    """A person issues a draft: it gets the next number and today's date, and is locked."""
    actor = to_actor(actor)
    if actor.lower() == "claude":
        raise ValueError("only a person can issue an invoice")
    with conn:
        conn.execute("BEGIN IMMEDIATE")  # lock before reading the next number, so no two invoices get the same one
        row = get_row(conn, inv_id)
        if row["issue_state"] != "draft" or row["status"] == "rejected":
            raise ValueError("only an open draft can be issued")
        if not conn.execute("SELECT 1 FROM line_items WHERE invoice_id = ?", (inv_id,)).fetchone():
            raise ValueError("add at least one line first")
        if row["original_id"] and get_row(conn, row["original_id"])["status"] != "approved":
            raise ValueError("the invoice this note corrects is void")
        check_lock(conn, inv_id=inv_id)
        company = get_company(conn)
        today = datetime.date.today()
        series = row["doc_type"]
        number = invoice_prefix(company[f"{series}_prefix"], today) + str(company[f"next_{series}_no"]).zfill(4)
        if conn.execute("SELECT 1 FROM invoices WHERE kind = 'receivable' AND number = ?", (number,)).fetchone():
            raise ValueError(f"number {number} is already used; change the next {series.replace('_', ' ')} number in Settings")
        terms = conn.execute("SELECT payment_terms_days FROM parties WHERE id = ?", (row["party_id"],)).fetchone()[0]
        due = None if series == "credit_note" else row["due_date"] or (
            str(today + datetime.timedelta(days=terms)) if terms is not None else None)
        acct = None if series == "credit_note" else our_bank_account(conn, row["currency"])
        conn.execute("""UPDATE invoices SET number = ?, issue_date = ?, due_date = ?, issue_state = 'issued',
                          status = 'approved', pay_to_account_id = ? WHERE id = ?""",
                     (number, today.isoformat(), due, acct and acct["id"], inv_id))
        conn.execute(f"UPDATE company SET next_{series}_no = next_{series}_no + 1 WHERE id = 1")
        log(conn, actor, inv_id, "issued", {"number": number, "was": row["number"]})
    return get_invoice(conn, inv_id)


def mark_sent(conn, inv_id, to, actor):
    actor = to_actor(actor)
    row = get_row(conn, inv_id)
    if row["issue_state"] != "issued":
        raise ValueError("only an issued invoice can be sent")
    to = str(to or "").strip()
    if not to:
        raise ValueError("to: who it was sent to")
    with conn:
        conn.execute("UPDATE invoices SET sent_at = CURRENT_TIMESTAMP, sent_to = ? WHERE id = ?", (to, inv_id))
        log(conn, actor, inv_id, "sent", {"to": to})
    return get_invoice(conn, inv_id)


def set_payment_link(conn, inv_id, url, actor):
    """A page where the customer can pay an issued invoice (Stripe, Razorpay, ...). Only a person adds it: like bank
    details, it decides where the money goes. Empty removes it."""
    actor = to_actor(actor)
    if actor.lower() == "claude":
        raise ValueError("only a person can add a payment link")
    row = get_row(conn, inv_id)
    if row["issue_state"] != "issued" or row["doc_type"] == "credit_note":
        raise ValueError("only an issued invoice can have a payment link")
    url = str(url or "").strip() or None
    if url and not re.fullmatch(r"https://[A-Za-z0-9.-]+\.[A-Za-z]{2,}(/[^\s<>\"']*)?", url):
        raise ValueError("payment link: copy the whole link, starting with https://")
    if url != row["payment_url"]:
        with conn:
            conn.execute("UPDATE invoices SET payment_url = ? WHERE id = ?", (url, inv_id))
            log(conn, actor, inv_id, "payment link set" if url else "payment link removed", {"from": row["payment_url"], "to": url})
    return get_invoice(conn, inv_id)


def upi_link(upi_id, name, cents, note):
    """What UPI apps read from a QR code: who to pay, how much, and what for."""
    q = lambda s: urllib.parse.quote(str(s), safe="@")
    return f"upi://pay?pa={q(upi_id)}&pn={q(name[:50])}&am={Decimal(cents) / 100:.2f}&cu=INR&tn={q(note)}"


def words(language):
    """Translates the fixed text on what we send; a word without a translation stays English."""
    known = LANGUAGES.get(language, {}).get("invoice", {})
    return lambda text: known.get(text, text)


def pay_account(conn, i, pay_to):
    """Our account to print on an invoice: only one a person verified."""
    return pay_to if pay_to and pay_to["status"] == "verified" else our_bank_account(conn, i["currency"])


def share(conn, i, pay_to):
    """The message to send with an invoice we issued, in the customer's language, and a link that opens it in WhatsApp.
    None if there is nothing to send. A wa.me link cannot carry a file: the person attaches the PDF."""
    if i["issue_state"] != "issued" or i["status"] != "approved":
        return None
    party = conn.execute("SELECT * FROM parties WHERE id = ?", (i["party_id"],)).fetchone()
    us, w = (get_company(conn) or {}).get("legal_name") or "", words(party["language"])
    what = w(DOC_TITLES[i["doc_type"]])
    money = lambda c: f"{i['currency']} {fmt(c, i['currency'], ',')}"
    text = [w("Hello,"), "", w("Please find attached {what} {number} from {us} for {amount}.").format(
        what=what if party["language"] else what.lower(), number=i["number"], us=us, amount=money(i["total_cents"]))]
    if i["doc_type"] != "credit_note" and i["balance_cents"] > 0:
        text.append(w("Amount to pay: {amount}").format(amount=money(i["balance_cents"])))
        if i["due_date"]:
            text.append(f"{w('Due')}: {i['due_date']}")
        acct = pay_account(conn, i, pay_to)
        if acct and acct["upi_id"] and i["currency"] == "INR":
            text.append(f"UPI: {acct['upi_id']}")
        if i["payment_url"]:
            text.append(f"{w('Pay online')}: {i['payment_url']}")
    text = "\n".join([*text, "", w("Kind regards,"), us])
    return {"subject": f"{what} {i['number']} · {us}", "text": text, "phone": party["phone"],
            "whatsapp": f"https://wa.me/{(party['phone'] or '').lstrip('+')}?text={urllib.parse.quote(text)}"}


DOC_CSS = """  body { font: 13px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; color: #1c1c1a; max-width: 760px; margin: 32px auto; padding: 0 24px; }
  h1 { font-size: 22px; margin: 0 0 4px; } .mut { color: #6a6964; }
  .top { display: flex; justify-content: space-between; gap: 24px; margin-bottom: 28px; }
  table { width: 100%; border-collapse: collapse; margin: 16px 0; }
  th, td { padding: 6px 8px; border-bottom: 1px solid #dddbd4; text-align: start; vertical-align: top; }
  th { font-size: 11px; color: #6a6964; } .n { text-align: end; white-space: nowrap; font-variant-numeric: tabular-nums; }
  .totals { width: 50%; margin-inline-start: auto; } .totals tr:last-child td { font-weight: 700; border-bottom: 2px solid #1c1c1a; }
  .einv { display: flex; gap: 16px; align-items: center; margin-bottom: 20px; font-size: 12px; } .einv code { word-break: break-all; }
  .banner { border: 2px solid #9a3f16; color: #9a3f16; padding: 8px; text-align: center; font-weight: 700; margin-bottom: 20px; }
  @media print { body { margin: 0 auto; } }
"""


def doc_page(conn, doc, lines, party, title, to, banner="", top="", ref="", until="", bottom="", stored_tax=False):
    """The printed page of an invoice, quote or purchase order. top, ref, until and bottom are HTML; stored_tax shows
    the document's own tax amount instead of working it out from the lines."""
    co, w = get_company(conn) or {}, words(party["language"])
    if w(title.capitalize()) != title.capitalize():  # the law may ask for the title as it is, so it stays
        title += " / " + w(title.capitalize())
    money = lambda c: f"{doc['currency']} {fmt(c, doc['currency'], ',')}"
    on = lambda name, base: esc(w("{tax} on {amount}").format(tax=name, amount=money(base)))
    rows = [(l["description"], l["quantity"], l["unit_price_cents"], l["amount_cents"], l["tax_rate"], l["item_code"],
             l["unit"]) for l in lines]
    rules = (get_rules(conn, co.get("country")) or {}).get("rules", {})
    has_code = any(r[5] for r in rows)
    split = json.loads(doc["tax_split"]) if doc["tax_split"] else None
    lines_html = "".join(
        f"<tr><td>{esc(r[0])}</td>{f'<td>{esc(r[5])}</td>' if has_code else ''}<td class=n>{'' if r[1] is None else f'{r[1]:g}'}{' ' + esc(r[6]) if r[6] else ''}</td>"
        f"<td class=n>{'' if r[2] is None else money(r[2])}</td>"
        f"<td class=n>{'' if r[4] is None else f'{r[4]:g}%'}</td><td class=n>{money(r[3])}</td></tr>" for r in rows)
    tax_html = f"<tr><td>{esc(w('Tax'))}</td><td class=n>{money(doc['tax_cents'])}</td></tr>" if stored_tax else "".join(
        "".join(f"<tr><td>{on(f'{name} {part_rate:g}%', g[0])}</td><td class=n>{money(t)}</td></tr>"
                for name, part_rate, t in g[2]) if g[2] else
        f"<tr><td>{on(w('Tax') + f' {rate:g}%', g[0])}</td><td class=n>{money(g[1])}</td></tr>"
        for rate, g in sorted(tax_by_rate(rows, split, doc["tax_cents"]).items()))
    return f"""<!doctype html><html lang="{esc(party['language'] or 'en')}" dir="{LANGUAGES.get(party['language'], {}).get('dir', 'ltr')}"><head><meta charset="utf-8"><title>{esc(doc['number'])}</title>
<style>
{DOC_CSS}</style></head><body>
{f'<div class="banner">{esc(banner)}</div>' if banner else ''}
{top}
<div class="top">
  <div><h1>{esc(co.get('legal_name'))}</h1><div>{br(co.get('address'))}</div>
    {f"<div>{esc(w('VAT / tax ID'))}: {esc(co['tax_id'])}</div>" if co.get('tax_id') else ''}
    {f"<div>{esc(w('Registration'))}: {esc(co['registration_no'])}</div>" if co.get('registration_no') else ''}
    {f"<div>{esc(co['email'])}</div>" if co.get('email') else ''}</div>
  <div style="text-align:end"><h1>{esc(title)}</h1><div><strong>{esc(doc['number'])}</strong></div>
    {ref}
    <div>{esc(w('Date'))}: {esc(doc['issue_date'])}</div>{until}
    {f"<div>{esc(w('Place of supply'))}: {esc(doc['place_of_supply'])}</div>" if doc['place_of_supply'] else ''}</div>
</div>
<div><span class="mut">{esc(w(to))}</span><br><strong>{esc(party['name'])}</strong><br>{br(party['address'])}
  {f"<br>{esc(w('VAT / tax ID'))}: {esc(party['tax_id'])}" if party['tax_id'] else ''}</div>
<table><thead><tr><th>{esc(w('Description'))}</th>{f"<th>{esc(rules.get('item_code_name') or w('Code'))}</th>" if has_code else ''}<th class=n>{esc(w('Qty'))}</th><th class=n>{esc(w('Unit price'))}</th><th class=n>{esc(w('Tax'))}</th><th class=n>{esc(w('Amount'))}</th></tr></thead>
<tbody>{lines_html}</tbody></table>
<table class="totals"><tbody><tr><td>{esc(w('Subtotal'))}</td><td class=n>{money(doc['subtotal_cents'])}</td></tr>{tax_html}
<tr><td>{esc(w('Total'))}</td><td class=n>{money(doc['total_cents'])}</td></tr></tbody></table>
{f"<p>{br(doc['notes'])}</p>" if doc['notes'] else ''}
{bottom}
</body></html>"""


def esc(value):
    return html.escape(str(value or ""))


def br(value):
    return esc(value).replace("\n", "<br>")


def render_invoice(conn, inv_id):
    """A self-contained printable HTML page of an invoice we send. Print or convert it to PDF."""
    d = get_invoice(conn, inv_id)
    i = d["invoice"]
    if i["kind"] != "receivable":
        raise ValueError("only invoices you send can be rendered")
    co = get_company(conn) or {}
    rules = (get_rules(conn, co.get("country")) or {}).get("rules", {})
    party = get_contact(conn, i["party_id"])["contact"]
    acct, w = pay_account(conn, i, d["pay_to"]), words(party["language"])
    ei = json.loads(i["e_invoice"]) if i["e_invoice"] else {}
    irn_qr = ei.get("qr_image") if str(ei.get("qr_image", "")).startswith("data:image/") else None
    ei_html = (f"""<div class="einv">{f'<img src="{esc(irn_qr)}" alt="Signed QR code" width="140" height="140">' if irn_qr else ''}
<div>{f"<div>IRN: <code>{esc(ei['irn'])}</code></div>" if ei.get('irn') else ''}
{f"<div>Ack no: {esc(ei['ack_no'])}{' · ' + esc(ei['ack_date']) if ei.get('ack_date') else ''}</div>" if ei.get('ack_no') else ''}
{f"<div>E-way bill: {esc(ei['ewb_no'])}{' · ' + esc(ei['ewb_date']) if ei.get('ewb_date') else ''}"
 f"{' · valid until ' + esc(ei['ewb_valid_until']) if ei.get('ewb_valid_until') else ''}</div>" if ei.get('ewb_no') else ''}
{'' if irn_qr or not ei.get('irn') else '<div class="mut">QR code image not saved yet</div>'}</div></div>""" if ei else "")
    title = DOC_TITLES[i["doc_type"]]
    title = rules.get("invoice_title") or title if i["doc_type"] == "invoice" else rules.get(f"{i['doc_type']}_title") or title
    if i["doc_type"] == "credit_note":
        acct = None  # nothing to pay
    banner = (f"DRAFT: not a valid {DOC_TITLES[i['doc_type']].lower()}" if i["issue_state"] == "draft"
              else "VOID" if i["status"] == "rejected" else "")
    pay_html = (f"<p><strong>{esc(w('Payment'))}</strong><br>{esc(acct['account_holder'] or co.get('legal_name'))}<br>"
                f"{'IBAN ' + esc(acct['iban']) if acct['iban'] else esc(acct['account_number']) + ' ' + esc(acct['bank_code'])}"
                f"{'<br>BIC ' + esc(acct['bic']) if acct['bic'] else ''}{'<br>' + esc(acct['bank_name']) if acct['bank_name'] else ''}"
                f"<br>{esc(w('Reference'))}: {esc(i['number'])}</p>") if acct else ""
    if i["issue_state"] == "issued" and i["status"] == "approved" and i["doc_type"] != "credit_note" and i["balance_cents"] > 0:
        if acct and acct["upi_id"] and i["currency"] == "INR":
            link = upi_link(acct["upi_id"], acct["account_holder"] or co.get("legal_name") or "", i["balance_cents"], i["number"])
            pay_html += (f"""<div class="einv">{qr.svg(link, "UPI payment QR code")}<div><strong>{esc(w('Scan to pay with any UPI app'))}</strong>"""
                         f"<br>INR {i['balance_cents'] / 100:,.2f} · {esc(acct['upi_id'])}</div></div>")
        if i["payment_url"]:
            pay_html += f"""<p><strong>{esc(w('Pay online'))}</strong><br><a href="{esc(i['payment_url'])}">{esc(i['payment_url'])}</a></p>"""
    ref = f"<div>{esc(w('For invoice'))}: {esc(d['original']['number'])} · {esc(d['original']['issue_date'])}</div>" if d["original"] else ""
    return doc_page(conn, i, d["lines"], party, title, "Bill to", banner, ei_html, ref,
                    f"<div>{esc(w('Due'))}: {esc(i['due_date'])}</div>" if i["due_date"] else "", pay_html,
                    stored_tax=not d["lines"] or i["issue_state"] is None)  # recorded from elsewhere: keep its tax


def set_e_invoice(conn, inv_id, fields, actor="claude"):
    """Save what the e-invoice portal returned for an issued invoice, so it prints on the invoice.
    The invoice itself stays locked; changes are logged with the old values. Empty values remove a field."""
    actor = to_actor(actor)
    unknown = set(fields) - set(E_INVOICE_FIELDS)
    if unknown:
        raise ValueError(f"cannot set: {', '.join(sorted(unknown))} (allowed: {', '.join(E_INVOICE_FIELDS)})")
    row = get_row(conn, inv_id)
    if row["kind"] != "receivable" or row["issue_state"] != "issued":
        raise ValueError("only invoices issued here get e-invoice details")
    old = json.loads(row["e_invoice"]) if row["e_invoice"] else {}
    new = dict(old)
    for key, value in fields.items():
        value = str(value or "").strip()
        if not value:
            new.pop(key, None)
            continue
        if key == "irn" and not re.fullmatch(r"[0-9a-fA-F]{64}", value):
            raise ValueError("irn: the 64-character code the portal returned")
        if key in ("ack_date", "ewb_date", "ewb_valid_until"):
            value = value[:19]  # the portal sends "2026-11-25 14:32:00"; keep date and time as given
        if key == "qr_image":
            path = Path(value)
            if not path.is_file():
                raise ValueError(f"qr_image: no file {value}")
            data = path.read_bytes()
            mime = ("image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg" if data[:3] == b"\xff\xd8\xff"
                    else "image/svg+xml" if b"<svg" in data[:500] else None)
            if not mime or len(data) > 512_000:
                raise ValueError("qr_image: a PNG, JPEG or SVG file under 500 KB")
            value = f"data:{mime};base64,{base64.b64encode(data).decode()}"  # kept in the database, not as a path
        new[key] = value
    if new != old:
        with conn:
            conn.execute("UPDATE invoices SET e_invoice = ? WHERE id = ?", (json.dumps(new) if new else None, inv_id))
            short = lambda d: {k: (v[:40] + "…" if len(v) > 40 else v) for k, v in d.items()}
            log(conn, actor, inv_id, "e-invoice details saved", {"from": short(old), "to": short(new)})
    return get_row(conn, inv_id)


def show_invoice(conn, inv_id):
    """Everything needed to build an e-invoice or other export: the invoice with lines, tax per rate and part,
    our company, the customer, and the bank account printed on it."""
    d = get_invoice(conn, inv_id)
    i = d["invoice"]
    rows = [tuple(l[k] for k in ("description", "quantity", "unit_price_cents", "amount_cents", "tax_rate",
                                 "item_code", "unit")) for l in d["lines"]]
    return {"invoice": i, "lines": d["lines"], "rates": doc_tax(i, rows), "company": get_company(conn),
            "party": get_contact(conn, i["party_id"])["contact"], "pay_to": d["pay_to"], "checks": d["checks"],
            "payments": d["payments"]}


# ---------- Peppol / UBL e-invoices ----------
UBL_NS = {"inv": "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2",
          "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
          "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"}
# EU members, to tell an intra-EU supply (category K) from an export (G). Greece's VAT prefix is EL.
EU = set("AT BE BG CY CZ DE DK EE ES FI FR GR HR HU IE IT LT LU LV MT NL PL PT RO SE SI SK".split())
# Peppol endpoint schemes that can be derived from a VAT number; set peppol_id for anything else.
VAT_EAS = {"NL": "9944", "BE": "9925", "DE": "9930", "FR": "9957", "IT": "9906", "ES": "9920", "AT": "9914"}
UNIT_CODES = {"NOS": "H87", "PCS": "H87", "EA": "H87", "PIECE": "H87", "KGS": "KGM", "KG": "KGM", "HRS": "HUR",
              "HOUR": "HUR", "HOURS": "HUR", "H": "HUR", "DAYS": "DAY", "MTR": "MTR", "M": "MTR", "LTR": "LTR", "L": "LTR"}
EXEMPT = {"AE": ("VATEX-EU-AE", "Reverse charge"), "K": ("VATEX-EU-IC", "Intra-community supply"),
          "G": ("VATEX-EU-G", "Export outside the EU"), "E": (None, "Exempt from VAT")}


def peppol_endpoint(party):
    if party.get("peppol_id"):
        return party["peppol_id"].split(":", 1)
    tax_id, country = party.get("tax_id") or "", party.get("country") or ""
    if country == "NO" and re.fullmatch(r"(NO)?\d{9}(MVA)?", tax_id):
        return "0192", re.sub(r"\D", "", tax_id)  # Norwegian organisation number
    if country in VAT_EAS and tax_id:
        return VAT_EAS[country], tax_id
    raise ValueError(f"{party.get('legal_name') or party.get('name')}: no Peppol id; set peppol_id=scheme:id "
                     "(ask the customer or your Peppol access point)")


def split_address(text):
    """(street, city, postcode, other lines) from a free-text address.
    shortcut: guesses postcode and city with common European, UK and Indian patterns; add structured address
    fields if validators start rejecting real addresses."""
    parts = [p.strip() for p in re.split(r"[\n,]", text or "") if p.strip()]
    for i, p in enumerate(parts):
        m = (re.fullmatch(r"(\d{4}\s?[A-Z]{2}|\d{3}\s\d{2}|\d{4,5})\s+(.+)", p)
             or re.fullmatch(r"(.+?)\s+([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}|\d{6})", p))
        if m:
            pc, city = (m[1], m[2]) if m[1][0].isdigit() and not m[2][-1].isdigit() else (m[2], m[1])
            return parts[0] if i else None, city, pc, parts[1:i]
    return (parts[0] if parts else None), (parts[-1] if len(parts) > 1 else None), None, parts[1:-1]


def peppol_invoice(conn, inv_id, buyer_reference=None, delivery_date=None, zero_category=None):
    """Peppol BIS Billing 3.0 UBL XML for an invoice issued here. Returns (xml text, notes for the user)."""
    d = show_invoice(conn, inv_id)
    i, lines, co, cust = d["invoice"], d["lines"], d["company"], d["party"]
    if i["kind"] != "receivable" or i["issue_state"] != "issued":
        raise ValueError("only invoices issued here can be exported")
    if i["doc_type"] == "credit_note":
        raise ValueError("Peppol credit notes are not supported yet; send the PDF")
    if i["tax_split"]:
        raise ValueError("Peppol has one VAT per rate; this invoice splits its tax (for example CGST and SGST)")
    notes, cur = [], i["currency"]
    if units(cur) != 100:
        raise ValueError(f"Peppol BIS allows two decimals and {cur} has three; send the PDF")
    if not buyer_reference:
        buyer_reference = i["number"]
        notes.append("buyer reference set to the invoice number; pass --buyer-reference with the customer's "
                     "PO or reference if they gave one")
    home, there = co.get("country"), cust.get("country")
    if not there:
        raise ValueError("customer has no country; set it on the contact")

    def category(rate):
        if rate:
            if i["reverse_charge"]:
                raise ValueError("a reverse-charge invoice cannot charge VAT")
            return "S"
        if zero_category:
            return zero_category
        if i["reverse_charge"]:
            return "AE"
        if there != home and there in EU and home in EU and cust.get("tax_id"):
            return "K"
        return "G" if there != home and there not in EU else "Z"

    ns_c, ns_b = "{%s}" % UBL_NS["cac"], "{%s}" % UBL_NS["cbc"]
    for p, uri in UBL_NS.items():
        ET.register_namespace("" if p == "inv" else p, uri)
    root = ET.Element("{%s}Invoice" % UBL_NS["inv"])

    def add(parent, tag, text=None, **attrs):
        el = ET.SubElement(parent, (ns_b if tag.startswith("b:") else ns_c) + tag[2:], attrs)
        if text is not None:
            el.text = str(text)
        return el
    money = lambda c: fmt(c, cur)
    amt = lambda parent, tag, c: add(parent, tag, money(c), currencyID=cur)

    add(root, "b:CustomizationID", "urn:cen.eu:en16931:2017#compliant#urn:fdc:peppol.eu:2017:poacc:billing:3.0")
    add(root, "b:ProfileID", "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0")
    add(root, "b:ID", i["number"])
    add(root, "b:IssueDate", i["issue_date"])
    if i["due_date"]:
        add(root, "b:DueDate", i["due_date"])
    add(root, "b:InvoiceTypeCode", "380")
    if i["notes"]:
        add(root, "b:Note", i["notes"])
    add(root, "b:DocumentCurrencyCode", cur)
    add(root, "b:BuyerReference", buyer_reference)

    def party(tag, p, name):
        scheme, eid = peppol_endpoint(p)
        el = add(add(root, tag), "c:Party")
        add(el, "b:EndpointID", eid, schemeID=scheme)
        add(add(el, "c:PartyName"), "b:Name", name)
        street, city, pc, other = split_address(p.get("address"))
        a = add(el, "c:PostalAddress")
        if street:
            add(a, "b:StreetName", street)
        if other:
            add(a, "b:AdditionalStreetName", ", ".join(other))
        if city:
            add(a, "b:CityName", city)
        if pc:
            add(a, "b:PostalZone", pc)
        add(add(a, "c:Country"), "b:IdentificationCode", p.get("country"))
        if p.get("tax_id"):
            ts = add(el, "c:PartyTaxScheme")
            add(ts, "b:CompanyID", p["tax_id"])
            add(add(ts, "c:TaxScheme"), "b:ID", "VAT")
        le = add(el, "c:PartyLegalEntity")
        add(le, "b:RegistrationName", name)
        if p.get("registration_no"):  # Peppol's Dutch rules want a KvK number marked as one
            kvk = p.get("country") == "NL" and re.fullmatch(r"\d{8}", p["registration_no"])
            add(le, "b:CompanyID", p["registration_no"], **({"schemeID": "0106"} if kvk else {}))
        if p.get("email"):
            add(add(el, "c:Contact"), "b:ElectronicMail", p["email"])
    party("c:AccountingSupplierParty", co, co["legal_name"])
    party("c:AccountingCustomerParty", cust, cust["name"])

    groups = {r["rate"]: r for r in d["rates"]}
    cats = {rate: category(rate) for rate in groups}
    if "K" in cats.values() or "G" in cats.values():
        dl = add(root, "c:Delivery")
        add(dl, "b:ActualDeliveryDate", delivery_date or i["issue_date"])
        if not delivery_date:
            notes.append("delivery date set to the issue date; pass --delivery-date if the goods or service were delivered on another day")
        add(add(add(add(dl, "c:DeliveryLocation"), "c:Address"), "c:Country"), "b:IdentificationCode", there)
    bank = d["pay_to"] or our_bank_account(conn, cur)
    if bank and (bank.get("iban") or bank.get("account_number")):
        pm = add(root, "c:PaymentMeans")
        add(pm, "b:PaymentMeansCode", "58" if bank.get("iban") else "30")
        add(pm, "b:PaymentID", i["number"])
        acct = add(pm, "c:PayeeFinancialAccount")
        add(acct, "b:ID", re.sub(r"\s+", "", bank.get("iban") or bank["account_number"]))
        if bank.get("account_holder"):
            add(acct, "b:Name", bank["account_holder"])
        if bank.get("bic"):
            add(add(acct, "c:FinancialInstitutionBranch"), "b:ID", bank["bic"])
    else:
        notes.append("no verified bank account of ours to print, so no payment details are in the file")
    tt = add(root, "c:TaxTotal")
    amt(tt, "b:TaxAmount", i["tax_cents"])

    def tax_cat(parent, tag, rate):
        c = cats[rate]
        el = add(parent, tag)
        add(el, "b:ID", c)
        if c != "O":  # "not subject to VAT" carries no rate
            add(el, "b:Percent", f"{Decimal(str(rate)).normalize():f}" if c == "S" else "0")
        if tag == "c:TaxCategory" and c in EXEMPT:
            code, reason = EXEMPT[c]
            if code:
                add(el, "b:TaxExemptionReasonCode", code)
            add(el, "b:TaxExemptionReason", reason)
        add(add(el, "c:TaxScheme"), "b:ID", "VAT")
    for rate, g in groups.items():
        st = add(tt, "c:TaxSubtotal")
        amt(st, "b:TaxableAmount", g["taxable_cents"])
        amt(st, "b:TaxAmount", g["tax_cents"])
        tax_cat(st, "c:TaxCategory", rate)
    paid = sum(p["amount_cents"] for p in d["payments"])
    mt = add(root, "c:LegalMonetaryTotal")
    amt(mt, "b:LineExtensionAmount", i["subtotal_cents"])
    amt(mt, "b:TaxExclusiveAmount", i["subtotal_cents"])
    amt(mt, "b:TaxInclusiveAmount", i["total_cents"])
    if paid:
        amt(mt, "b:PrepaidAmount", paid)
    amt(mt, "b:PayableAmount", i["total_cents"] - paid)
    for n, l in enumerate(lines, 1):
        qty, price = Decimal(str(l["quantity"])), l["unit_price_cents"]
        if price < 0:  # Peppol prices cannot be negative: a discount is a negative quantity instead
            qty, price = -qty, -price
        il = add(root, "c:InvoiceLine")
        add(il, "b:ID", n)
        unit = (l["unit"] or "").upper()
        add(il, "b:InvoicedQuantity", f"{qty.normalize():f}", unitCode=UNIT_CODES.get(unit, unit if re.fullmatch(r"[A-Z0-9]{2,3}", unit) else "C62"))
        amt(il, "b:LineExtensionAmount", l["amount_cents"])
        item = add(il, "c:Item")
        add(item, "b:Name", l["description"][:200])
        if l["item_code"]:
            add(add(item, "c:CommodityClassification"), "b:ItemClassificationCode", l["item_code"], listID="HS")
        tax_cat(item, "c:ClassifiedTaxCategory", l["tax_rate"] or 0)
        amt(add(il, "c:Price"), "b:PriceAmount", price)
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n", notes


def parse_ubl(data, file_name):
    """Turn a UBL invoice (Peppol BIS 3.0 and most other UBL 2.1) into ingest JSON. No model needed."""
    if len(data) > 5_000_000 or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError("not a UBL invoice file (too large, or has a DOCTYPE)")
    # The byte search above only works on UTF-8: in UTF-16 a zero byte sits between the letters of <!DOCTYPE.
    # Peppol requires UTF-8 anyway.
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("not a UBL invoice file: save it as UTF-8")
    if b"\0" in data:
        raise ValueError("not a UBL invoice file: save it as UTF-8 (this looks like UTF-16)")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ValueError(f"not valid XML: {e}")
    if root.tag.endswith("}CreditNote"):
        raise ValueError("this is a credit note; credit notes are not supported yet")
    if root.tag != "{%s}Invoice" % UBL_NS["inv"]:
        raise ValueError("not a UBL Invoice")
    t = lambda el, path: (el.findtext(path, namespaces=UBL_NS) or "").strip() if el is not None else ""
    cur = t(root, "cbc:DocumentCurrencyCode")

    def amount(el, path):  # exact, unlike to_cents: unit prices may have more decimals than the currency
        text = t(el, path)
        if text:
            to_cents(text, path, cur)  # refuses text, infinite and absurdly large numbers
        return Decimal(text) if text else None

    def party(path):
        p = root.find(path + "/cac:Party", UBL_NS)
        if p is None:
            return {}
        a = p.find("cac:PostalAddress", UBL_NS)
        vat = next((t(ts, "cbc:CompanyID") for ts in p.findall("cac:PartyTaxScheme", UBL_NS)
                    if t(ts, "cac:TaxScheme/cbc:ID") == "VAT"), "") or t(p, "cac:PartyTaxScheme/cbc:CompanyID")
        ep = p.find("cbc:EndpointID", UBL_NS)
        out = {"name": t(p, "cac:PartyLegalEntity/cbc:RegistrationName") or t(p, "cac:PartyName/cbc:Name"),
               "tax_id": vat or None, "country": t(a, "cac:Country/cbc:IdentificationCode") or None,
               "address": ", ".join(x for x in [t(a, "cbc:StreetName"), t(a, "cbc:AdditionalStreetName"),
                                               t(a, "cac:AddressLine/cbc:Line"),
                                               " ".join(x for x in [t(a, "cbc:PostalZone"), t(a, "cbc:CityName")] if x),
                                               t(a, "cbc:CountrySubentity")] if x) or None}
        if ep is not None and re.fullmatch(r"\d{4}", ep.get("schemeID", "")) and (ep.text or "").strip():
            out["peppol_id"] = f"{ep.get('schemeID')}:{ep.text.strip()}"
        return {k: v for k, v in out.items() if v}
    seller, buyer = party("cac:AccountingSupplierParty"), party("cac:AccountingCustomerParty")
    acct = root.find("cac:PaymentMeans/cac:PayeeFinancialAccount", UBL_NS)
    if acct is not None and t(acct, "cbc:ID"):
        no = re.sub(r"\s+", "", t(acct, "cbc:ID"))
        seller["bank"] = {k: v for k, v in {
            "iban" if re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{10,30}", no) else "account_number": no,
            "bic": t(acct, "cac:FinancialInstitutionBranch/cbc:ID"), "account_holder": t(acct, "cbc:Name")}.items() if v}
    total = root.find("cac:LegalMonetaryTotal", UBL_NS)
    tax = next((tt for tt in root.findall("cac:TaxTotal", UBL_NS)
                if tt.find("cbc:TaxAmount", UBL_NS) is not None and tt.find("cbc:TaxAmount", UBL_NS).get("currencyID") == cur), None)
    lines = []
    for il in root.findall("cac:InvoiceLine", UBL_NS):
        price = amount(il, "cac:Price/cbc:PriceAmount")
        unit_price = price / (amount(il, "cac:Price/cbc:BaseQuantity") or 1) if price is not None else None
        q = il.find("cbc:InvoicedQuantity", UBL_NS)
        lines.append({k: v for k, v in {
            "description": t(il, "cac:Item/cbc:Name") or t(il, "cac:Item/cbc:Description") or f"Line {t(il, 'cbc:ID')}",
            "quantity": t(il, "cbc:InvoicedQuantity"),
            "unit_price": f"{unit_price.normalize():f}" if unit_price is not None and unit_price.normalize().as_tuple().exponent >= (-3 if cur in THREE_DECIMALS else -2) else None,
            "amount": t(il, "cbc:LineExtensionAmount"),
            "tax_rate": t(il, "cac:Item/cac:ClassifiedTaxCategory/cbc:Percent"),
            "code": t(il, "cac:Item/cac:CommodityClassification/cbc:ItemClassificationCode") or None,
            "unit": q.get("unitCode") if q is not None else None}.items() if v not in (None, "")})
    for ac in root.findall("cac:AllowanceCharge", UBL_NS):  # document-level discounts and charges become lines
        charge = t(ac, "cbc:ChargeIndicator") == "true"
        value = amount(ac, "cbc:Amount") or Decimal(0)
        lines.append({"description": t(ac, "cbc:AllowanceChargeReason") or ("Charge" if charge else "Discount"),
                      "amount": f"{value if charge else -value:f}",
                      "tax_rate": t(ac, "cac:TaxCategory/cbc:Percent")})
    notes = [n.text.strip() for n in root.findall("cbc:Note", UBL_NS) if (n.text or "").strip()]
    for label, path in (("Buyer reference", "cbc:BuyerReference"), ("Order", "cac:OrderReference/cbc:ID"),
                        ("Payment terms", "cac:PaymentTerms/cbc:Note")):
        if t(root, path):
            notes.append(f"{label}: {t(root, path)}")
    payable, inclusive = t(total, "cbc:PayableAmount"), t(total, "cbc:TaxInclusiveAmount")
    if payable and inclusive and amount(total, "cbc:PayableAmount") != amount(total, "cbc:TaxInclusiveAmount"):
        notes.append(f"Amount due on the e-invoice is {payable} {cur} (prepaid or rounding)")
    notes.append(f"Imported from the UBL e-invoice {file_name}, not read by a model.")
    reverse = any(t(st, "cac:TaxCategory/cbc:ID") == "AE" for st in (tax.findall("cac:TaxSubtotal", UBL_NS) if tax is not None else []))
    return {k: v for k, v in {
        "seller": seller, "buyer": buyer, "number": t(root, "cbc:ID"), "issue_date": t(root, "cbc:IssueDate"),
        "due_date": t(root, "cbc:DueDate") or t(root, "cac:PaymentMeans/cbc:PaymentDueDate") or None,
        "currency": cur or None, "subtotal": t(total, "cbc:TaxExclusiveAmount") or None,
        "tax": t(tax, "cbc:TaxAmount") or None, "total": inclusive or payable or None,
        "lines": lines, "reverse_charge": reverse, "notes": "\n".join(notes)}.items() if v not in (None, "")}


# ---------- bank statements ----------

def get_txn(conn, txn_id):
    row = conn.execute("SELECT * FROM bank_txn_view WHERE id = ?", (txn_id,)).fetchone()
    if not row:
        raise LookupError(f"no bank transaction {txn_id}")
    return dict(row)


def import_statement(conn, account_id, data, actor="claude"):
    """Save statement lines for one of our own accounts. Lines imported before are skipped."""
    actor = to_actor(actor)
    acct = get_bank_account(conn, account_id)
    if acct["party_id"] is not None:
        raise ValueError("statements go into one of your own company's bank accounts, not a contact's")
    if not isinstance(data, dict) or not isinstance(data.get("transactions"), list) or not data["transactions"]:
        raise ValueError('statement: an object with a non-empty "transactions" list')
    default_cur = acct["currency"] or (get_company(conn) or {}).get("base_currency") or "USD"
    text = lambda v: str(v or "").strip() or None
    rows, seen, old_keys = [], {}, {}
    for n, t in enumerate(data["transactions"], 1):
        p = f"transactions[{n}]."
        if not isinstance(t, dict):
            raise ValueError(f"{p[:-1]}: must be an object")
        unknown = set(t) - set(TXN_FIELDS)
        if unknown:
            raise ValueError(f"{p}unknown fields: {', '.join(sorted(unknown))} (allowed: {', '.join(TXN_FIELDS)})")
        currency = to_currency(t.get("currency") or default_cur)
        amount = to_cents(t.get("amount"), p + "amount", currency)
        if not amount:
            raise ValueError(f"{p}amount: required and not zero (money in positive, money out negative)")
        row = {"account_id": account_id, "booked_on": to_date(t.get("date"), p + "date"), "amount_cents": amount,
               "currency": currency, "counterparty": text(t.get("counterparty")),
               "counterparty_iban": re.sub(r"[^0-9A-Z]", "", str(t.get("counterparty_iban") or "").upper()) or None,
               "description": text(t.get("description")), "reference": text(t.get("reference")),
               "bank_ref": text(t.get("bank_ref")), "statement_file": text(data.get("file"))}
        if not row["booked_on"]:
            raise ValueError(f"{p}date: required")
        key_for = lambda amount: row["bank_ref"] or "|".join(
            str(v or "") for v in (row["booked_on"], amount, row["counterparty"], row["description"], row["reference"]))
        key = key_for(amount)
        seen[key] = seen.get(key, 0) + 1  # two identical card payments on one day stay two lines
        row["fingerprint"] = f"{account_id}|{key}|{seen[key]}"
        if currency in THREE_DECIMALS and not row["bank_ref"]:  # it may be here from before, in hundredths (add_third_decimal)
            key = key_for(round_cents(Decimal(amount) / 10, "amount"))
            seen["2dp", key] = seen.get(("2dp", key), 0) + 1
            old_keys[row["fingerprint"]] = f"2dp:{account_id}|{key}|{seen['2dp', key]}"
        rows.append(row)
    opening = to_cents(data.get("opening_balance"), "opening_balance", default_cur)
    closing = to_cents(data.get("closing_balance"), "closing_balance", default_cur)
    if opening is not None and closing is not None and opening + sum(
            Decimal(r["amount_cents"]) * units(default_cur) / units(r["currency"]) for r in rows) != closing:
        raise ValueError("opening balance + lines does not equal closing balance: a line is missing or misread")
    added = []
    with conn:
        for r in rows:
            if conn.execute("SELECT 1 FROM bank_transactions WHERE fingerprint = ?", (old_keys.get(r["fingerprint"]),)).fetchone():
                continue
            cur = conn.execute(f"INSERT OR IGNORE INTO bank_transactions({', '.join(r)}) VALUES ({', '.join('?' * len(r))})",
                               list(r.values()))
            if cur.rowcount:
                check_lock(conn, r["booked_on"])  # lines already imported are fine; a new one undoes the whole import
                added.append(cur.lastrowid)
        log(conn, actor, None, "statement imported",
            {"bank_account_id": account_id, "file": text(data.get("file")), "lines": len(rows), "new": len(added)})
    return {"imported": len(added), "already_imported": len(rows) - len(added), "ids": added}


def suggest_matches(conn, txn_id, limit=5):
    """Open approved invoices this line probably pays, best first, with the reasons."""
    t = get_txn(conn, txn_id)
    if t["state"] in ("ignored", "matched"):
        return []
    money_in = t["amount_cents"] > 0
    text = norm_name(f"{t['description'] or ''} {t['reference'] or ''}")
    out = []
    kind = "receivable" if money_in else "payable"
    for inv in conn.execute(  # money in: customer invoices and refunds of vendor credit notes; out: the reverse
            """SELECT *, ABS(balance_cents) AS open_cents FROM invoice_view WHERE status = 'approved'
               AND ((kind = ? AND balance_cents > 0) OR (kind <> ? AND doc_type = 'credit_note' AND balance_cents < 0))""",
            (kind, kind)):
        score, why, warn = 0, [], []
        number = norm_name(inv["number"])
        if len(number) >= 3 and number in text:
            score += 50; why.append("invoice number is in the payment text")
        if inv["currency"] != t["currency"]:
            why.append("in another currency")
        elif inv["open_cents"] == t["unmatched_cents"]:
            score += 30; why.append("amount equals the open balance")
        if similar_names(t["counterparty"], inv["party"]):
            score += 20; why.append("name matches")
        if t["counterparty_iban"]:
            ibans = dict(conn.execute("SELECT iban, status FROM bank_accounts WHERE party_id = ? AND iban IS NOT NULL",
                                      (inv["party_id"],)).fetchall())
            if t["counterparty_iban"] in ibans:
                score += 20; why.append("their bank account")
            if not money_in and ibans.get(t["counterparty_iban"]) != "verified":
                warn.append(f"money went to {t['counterparty_iban']}, which is not a verified account of this vendor")
        if score >= 30:
            keep = ("id", "doc_type", "number", "party", "issue_date", "due_date", "currency", "total_cents", "balance_cents")
            out.append({"invoice": {k: inv[k] for k in keep}, "score": score, "reasons": why, "warnings": warn})
    return sorted(out, key=lambda m: -m["score"])[:limit]


def get_txn_detail(conn, txn_id):
    return {"transaction": get_txn(conn, txn_id),
            "payments": [dict(r) for r in conn.execute(
                """SELECT pm.*, p.name AS party FROM payment_view pm JOIN parties p ON p.id = pm.party_id
                   WHERE pm.bank_txn_id = ? ORDER BY pm.id""", (txn_id,))],
            "suggestions": suggest_matches(conn, txn_id)}


def list_txns(conn, open_only=True):
    sql = "SELECT * FROM bank_txn_view"
    if open_only:
        sql += " WHERE state IN ('unmatched', 'partial')"
    return [dict(r) for r in conn.execute(sql + " ORDER BY booked_on DESC, id DESC")]


def exchange(conn, t, inv, open_cents, amount, line_amount, rate):
    """Work out a payment in another currency. Returns (cents paid of the invoice, fx for add_payment)."""
    pair = f"1 {inv['currency']} = ? {t['currency']}"
    used = conn.execute("SELECT invoice_rate FROM payment_view WHERE invoice_id = ? AND paid_currency = ? AND bank_cents IS NOT NULL",
                        (inv["id"], t["currency"])).fetchone()
    if rate in (None, ""):
        if not used:
            raise ValueError(f"rate: the line is in {t['currency']}, the invoice in {inv['currency']}. "
                             f"Give the rate of the invoice date, {inv['issue_date']}: {pair}")
        rate = used[0]
    try:
        rate = Decimal(str(rate).strip())
    except InvalidOperation:
        raise ValueError(f"rate: not a plain number: {rate!r} ({pair}, like 0.92)")
    if not rate.is_finite() or rate <= 0:
        raise ValueError(f"rate: must be more than zero ({pair})")
    if used and float(rate) != used[0]:
        raise ValueError(f"rate: an earlier payment of this invoice used {used[0]:g}; use that, or unmatch it first")
    cents = open_cents if amount in (None, "") else to_cents(amount, "amount", inv["currency"])
    bank = t["unmatched_cents"] if line_amount in (None, "") else to_cents(line_amount, "line_amount", t["currency"])
    if cents <= 0 or bank <= 0:
        raise ValueError("nothing left to match: the line or the invoice is already fully matched")
    book = round_cents(cents * rate * units(t["currency"]) / units(inv["currency"]), "rate")
    if not book:
        raise ValueError(f"rate: too small ({pair})")
    if (amount in (None, "") or line_amount in (None, "")) and abs(bank - book) * 10 > book:
        raise ValueError(f"{inv['currency']} {fmt(cents, inv['currency'], ',')} at that rate is {t['currency']} {fmt(book, t['currency'], ',')}, but the line has "
                         f"{t['currency']} {fmt(bank, t['currency'], ',')}. Check the rate ({pair}). If the line pays only a part, or more than "
                         "this invoice, give both amounts")
    return cents, {"bank_cents": bank, "invoice_rate": float(rate), "book_cents": book}


def match_txn(conn, txn_id, inv_id, amount=None, actor="claude", line_amount=None, rate=None):
    """Record a statement line (or part of it) as payment of an invoice. amount is in the invoice's currency. If the
    line has another one, line_amount is the part of the line used (default: all) and rate that of the invoice date."""
    t, inv = get_txn(conn, txn_id), get_row(conn, inv_id)
    refund = inv["doc_type"] == "credit_note"
    if t["state"] == "ignored":
        raise ValueError("this line is ignored; undo that first")
    if (t["amount_cents"] > 0) != ((inv["kind"] == "receivable") != refund):
        want = "receivable" if t["amount_cents"] > 0 else "payable"
        raise ValueError(f"money {'in' if t['amount_cents'] > 0 else 'out'} can only pay a {want}"
                         + (" or refund a credit note from a " + ("vendor" if want == "receivable" else "customer")))
    open_cents = -inv["balance_cents"] if refund else inv["balance_cents"]
    if refund and inv["original_id"]:  # applied to an invoice: refund only what was paid on top of it
        open_cents = min(inv["total_cents"] - inv["paid_cents"], -get_row(conn, inv["original_id"])["balance_cents"])
    if inv["status"] != "approved":
        raise ValueError("only approved invoices can be matched")
    fx = None
    if inv["currency"] != t["currency"]:
        cents, fx = exchange(conn, t, inv, open_cents, amount, line_amount, rate)
    elif line_amount not in (None, "") or rate not in (None, ""):
        raise ValueError(f"rate, line_amount: only when the currencies differ; both are in {t['currency']}")
    else:
        cents = to_cents(amount, "amount", t["currency"]) if amount not in (None, "") else min(t["unmatched_cents"], open_cents)
    used = fx["bank_cents"] if fx else cents  # of the line
    if not cents or cents <= 0:
        raise ValueError("nothing left to match: the line or the invoice is already fully matched")
    if used > t["unmatched_cents"]:
        raise ValueError(f"amount: only {fmt(t['unmatched_cents'], t['currency'])} of this line is unmatched")
    if cents > open_cents:
        raise ValueError(f"amount: only {fmt(open_cents, inv['currency'])} is open on it")
    add_payment(conn, inv_id, fmt(cents, inv["currency"]), t["booked_on"], "bank",
                t["reference"] or t["description"], actor, bank_txn_id=txn_id, fx=fx)
    return get_txn_detail(conn, txn_id)


def set_txn_ignored(conn, txn_id, note, actor, account=None):
    """Mark a line as paying no invoice (bank fee, own transfer, salary), or undo that with no note.
    account is the ledger account it goes to (e.g. bank fees); without one it stays in 1900 Suspense."""
    actor = to_actor(actor)
    t = get_txn(conn, txn_id)
    note = str(note or "").strip() or None
    account = posting_account(conn, account) if note else None
    if note and t["state"] == "matched":
        raise ValueError("this line is fully matched; remove its payments first")
    check_lock(conn, t["booked_on"])
    with conn:
        conn.execute("UPDATE bank_transactions SET ignored_note = ?, ignored_by = ?, account_code = ? WHERE id = ?",
                     (note, note and actor, account, txn_id))
        log(conn, actor, None, "bank line ignored" if note else "bank line un-ignored",
            {"bank_txn_id": txn_id, "note": note, "account": account})
    return get_txn_detail(conn, txn_id)


# ---------- ledger: chart of accounts, journals, reports ----------
# The ledger itself is the `ledger` view in schema.sql, worked out from approved invoices, payments,
# bank lines and approved journals, so it always balances and never needs re-posting.

def get_account(conn, code):
    row = conn.execute("SELECT * FROM chart WHERE code = ?", (str(code or "").strip(),)).fetchone()
    if not row:
        raise ValueError(f"account: no account {code!r} in the chart of accounts (books.py accounts)")
    return dict(row)


def posting_account(conn, code):
    """An account an invoice or bank line may be posted to: not a bank or a control account. None = default."""
    if code is None or str(code).strip() == "":
        return None
    acct = get_account(conn, code)
    if acct["code"] in CONTROL_ACCOUNTS or acct["code"].startswith("BANK-"):
        raise ValueError(f"account: {acct['code']} {acct['name']} is posted automatically; choose an income, "
                         "expense or other account")
    return acct["code"]


def list_accounts(conn):
    return [dict(r) for r in conn.execute(
        """SELECT c.*, (SELECT COUNT(*) FROM ledger l WHERE l.account_code = c.code) AS entries
           FROM chart c ORDER BY c.code""")]


def save_account(conn, code, fields, actor):
    """Add an account, or rename / retype one. Codes never change; system accounts keep their type."""
    actor = to_actor(actor)
    code = str(code or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.\-]{0,19}", code) or code.upper().startswith("BANK-"):
        raise ValueError("code: letters, digits, dots or dashes, up to 20 (BANK- is reserved for bank accounts)")
    unknown = set(fields) - {"name", "type"}
    if unknown:
        raise ValueError(f"cannot set: {', '.join(sorted(unknown))} (allowed: name, type)")
    old = conn.execute("SELECT * FROM ledger_accounts WHERE code = ?", (code,)).fetchone()
    name = str(fields.get("name") or (old and old["name"]) or "").strip()
    typ = str(fields.get("type") or (old and old["type"]) or "").strip().lower()
    if not name:
        raise ValueError("name: required")
    if typ not in ACCOUNT_TYPES:
        raise ValueError(f"type: one of {', '.join(ACCOUNT_TYPES)}")
    if old and old["system"] and typ != old["type"]:
        raise ValueError(f"{code} is a system account; its type stays {old['type']}")
    if old and typ != old["type"]:  # moves its past entries between the profit and loss and the balance sheet
        check_lock(conn, conn.execute("SELECT MIN(entry_date) FROM ledger WHERE account_code = ?", (code,)).fetchone()[0])
    with conn:
        conn.execute("""INSERT INTO ledger_accounts(code, name, type) VALUES (?,?,?)
                        ON CONFLICT(code) DO UPDATE SET name = excluded.name, type = excluded.type""", (code, name, typ))
        log(conn, actor, None, "account edited" if old else "account added",
            {"code": code, "name": name, "type": typ, **({"was": dict(old)} if old else {})})
    return get_account(conn, code)


def get_journal(conn, journal_id):
    j = conn.execute("SELECT * FROM journals WHERE id = ?", (journal_id,)).fetchone()
    if not j:
        raise LookupError(f"no journal {journal_id}")
    lines = [dict(r) for r in conn.execute(
        """SELECT l.*, c.name AS account_name FROM journal_lines l LEFT JOIN chart c ON c.code = l.account_code
           WHERE journal_id = ? ORDER BY l.id""", (journal_id,))]
    return {**dict(j), "lines": lines}


def list_journals(conn, open_only=True):
    sql = "SELECT id FROM journals" + (" WHERE status = 'needs_review'" if open_only else "") + " ORDER BY entry_date DESC, id DESC"
    return [get_journal(conn, r[0]) for r in conn.execute(sql).fetchall()]


def create_journal(conn, data, actor="claude"):
    """Draft a journal entry: {"date", "memo", "currency", "lines": [{"account", "debit" | "credit", "memo"}]}.
    It must balance. It counts in the ledger only once a person approves it."""
    actor = to_actor(actor)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    errors = []

    def check(fn):
        try:
            return fn()
        except ValueError as e:
            errors.append(str(e))

    entry_date = check(lambda: to_date(data.get("date"), "date"))
    if entry_date is None and not errors:
        errors.append("date: required")
    memo = str(data.get("memo") or "").strip()
    if not memo:
        errors.append("memo: required, say what the entry is for")
    currency = check(lambda: to_currency(data.get("currency") or (get_company(conn) or {}).get("base_currency")))
    rows = []
    lines = data.get("lines")
    if not isinstance(lines, list) or len(lines) < 2:
        errors.append("lines: at least two, each {\"account\": ..., \"debit\": ...} or {\"account\": ..., \"credit\": ...}")
        lines = []
    for n, line in enumerate(lines, 1):
        f = f"lines[{n}]"
        if not isinstance(line, dict):
            errors.append(f"{f}: expected an object")
            continue
        acct = check(lambda: get_account(conn, line.get("account")))
        debit = check(lambda: to_cents(line.get("debit"), f"{f}.debit", currency))
        credit = check(lambda: to_cents(line.get("credit"), f"{f}.credit", currency))
        if (debit is None) == (credit is None):
            errors.append(f"{f}: give either debit or credit")
            continue
        amount = debit if debit is not None else -credit
        if amount == 0 or (debit is not None and debit < 0) or (credit is not None and credit < 0):
            errors.append(f"{f}: amount must be more than zero")
            continue
        if acct:
            rows.append((acct["code"], amount, str(line.get("memo") or "").strip() or None))
    if not errors and sum(r[1] for r in rows) != 0:
        d = sum(r[1] for r in rows if r[1] > 0); c = -sum(r[1] for r in rows if r[1] < 0)
        errors.append(f"does not balance: debits {fmt(d, currency)} and credits {fmt(c, currency)}")
    if errors:
        raise ValueError("journal not saved:\n  " + "\n  ".join(errors))
    check_lock(conn, entry_date)
    with conn:
        jid = conn.execute("INSERT INTO journals(entry_date, memo, created_by) VALUES (?,?,?)",
                           (entry_date, memo, actor)).lastrowid
        conn.executemany("INSERT INTO journal_lines(journal_id, account_code, currency, amount_cents, memo) VALUES (?,?,?,?,?)",
                         [(jid, code, currency, amount, m) for code, amount, m in rows])
        log(conn, actor, None, "journal drafted", {"journal_id": jid, "memo": memo})
    return get_journal(conn, jid)


def set_journal_status(conn, journal_id, status, actor):
    """Only a person approves or rejects a journal. An approved one can still be rejected (it then drops out)."""
    actor = to_actor(actor)
    if actor.lower() == "claude":
        raise ValueError("only a person can approve or reject a journal entry")
    if status not in ("approved", "rejected"):
        raise ValueError("status: approved or rejected")
    j = get_journal(conn, journal_id)
    if j["status"] == "rejected":
        raise ValueError("this journal was rejected; draft a new one")
    if j["status"] != status:
        if "approved" in (j["status"], status):
            check_lock(conn, j["entry_date"])
        with conn:
            conn.execute("UPDATE journals SET status = ?, approved_by = ? WHERE id = ?",
                         (status, actor if status == "approved" else j["approved_by"], journal_id))
            log(conn, actor, None, f"journal {status}", {"journal_id": journal_id, "from": j["status"]})
    return get_journal(conn, journal_id)


def period(start=None, end=None):
    start, end = to_date(start, "from"), to_date(end, "to")
    if start and end and start > end:
        raise ValueError("from: must be on or before to")
    where, args = [], []
    if start:
        where.append("entry_date >= ?"); args.append(start)
    if end:
        where.append("entry_date <= ?"); args.append(end)
    return where, args, start, end


def ledger_entries(conn, start=None, end=None, account=None):
    where, args, _, _ = period(start, end)
    if account:
        where.append("account_code = ?"); args.append(get_account(conn, account)["code"])
    sql = "SELECT * FROM ledger" + (" WHERE " + " AND ".join(where) if where else "")
    return [dict(r) for r in conn.execute(sql + " ORDER BY entry_date, source, source_id, account_code", args)]


def account_balances(conn, start=None, end=None, types=None):
    """Sum per account and currency. 'balance_cents' is shown the natural way: credits positive for
    liabilities, equity and income."""
    where, args, _, _ = period(start, end)
    if types:
        where.append(f"account_type IN ({','.join('?' * len(types))})"); args += list(types)
    rows = conn.execute(
        "SELECT account_code AS code, account_name AS name, account_type AS type, currency, SUM(amount_cents) AS net_cents "
        "FROM ledger" + (" WHERE " + " AND ".join(where) if where else "") +
        " GROUP BY 1, 2, 3, 4 HAVING SUM(amount_cents) <> 0 ORDER BY currency, code", args)
    return [{**dict(r), "balance_cents": -r["net_cents"] if r["type"] in CREDIT_TYPES else r["net_cents"]} for r in rows]


def trial_balance(conn, end=None):
    _, _, _, end = period(None, end)
    out = {}
    for r in account_balances(conn, None, end):
        cur = out.setdefault(r["currency"], {"accounts": [], "debit_cents": 0, "credit_cents": 0})
        r["debit_cents"], r["credit_cents"] = max(r["net_cents"], 0), max(-r["net_cents"], 0)
        cur["accounts"].append(r)
        cur["debit_cents"] += r["debit_cents"]; cur["credit_cents"] += r["credit_cents"]
    for cur in out.values():
        cur["balanced"] = cur["debit_cents"] == cur["credit_cents"]
    return {"to": end, "currencies": out}


def profit_loss(conn, start=None, end=None):
    _, _, start, end = period(start, end)
    out = {}
    for r in account_balances(conn, start, end, ("income", "expense")):
        cur = out.setdefault(r["currency"], {"income": [], "expense": [], "income_cents": 0, "expense_cents": 0})
        cur[r["type"]].append(r)
        cur[r["type"] + "_cents"] += r["balance_cents"]
    for cur in out.values():
        cur["profit_cents"] = cur["income_cents"] - cur["expense_cents"]
    return {"from": start, "to": end, "currencies": out}


def balance_sheet(conn, end=None):
    """Assets = liabilities + equity, per currency. Profit not yet closed to equity shows as its own line."""
    _, _, _, end = period(None, end)
    out = {}
    for r in account_balances(conn, None, end):
        cur = out.setdefault(r["currency"], {"asset": [], "liability": [], "equity": [], "profit_cents": 0})
        if r["type"] in ("income", "expense"):
            cur["profit_cents"] -= r["net_cents"]
        else:
            cur[r["type"]].append(r)
    for cur in out.values():
        if cur["profit_cents"]:
            cur["equity"].append({"code": None, "name": "Profit to date (not yet closed)", "type": "equity",
                                  "balance_cents": cur["profit_cents"]})
        for t in ("asset", "liability", "equity"):
            cur[t + "_cents"] = sum(r["balance_cents"] for r in cur[t])
        cur["balanced"] = cur["asset_cents"] == cur["liability_cents"] + cur["equity_cents"]
    return {"to": end, "currencies": out}


# ---------- tax returns ----------
# Country-neutral data for any tax return (GSTR-1 and 3B in India, VAT returns elsewhere). Claude turns it
# into the authority's current file format, which changes too often to hard-code.

def split_amount(tax_cents, split):
    """Divide a printed tax amount by the split's shares; the last part takes the rounding remainder."""
    if not split:
        return [("tax", tax_cents)]
    parts, left = [], tax_cents
    for i, p in enumerate(split):
        cents = left if i == len(split) - 1 else int((Decimal(tax_cents) * Decimal(str(p["share"])) / 100)
                                                     .quantize(Decimal(1), ROUND_HALF_UP))
        parts.append((p["name"], cents))
        left -= cents
    return parts


def doc_tax(inv, rows, known_rates=()):
    """Tax per rate for one invoice: [{rate, taxable_cents, tax_cents, parts: {name: cents}}].
    Invoices issued here are worked out from their lines. Recorded ones keep the tax they show; their rate is
    known when every line gives the same one, or when the tax fits exactly one of the country's known rates."""
    split = json.loads(inv["tax_split"]) if inv["tax_split"] else None
    if inv["issue_state"] == "issued":
        return [{"rate": rate, "taxable_cents": g[0], "tax_cents": g[1],
                 "parts": {n: c for n, _, c in g[2]} if g[2] else {"tax": g[1]}}
                for rate, g in sorted(tax_by_rate(rows, split, inv["tax_cents"]).items())]
    rates = {r[4] for r in rows}
    rate = rates.pop() if len(rates) == 1 and None not in rates else None
    if rate is None and inv["tax_cents"] and inv["subtotal_cents"] and not any(r[4] is not None for r in rows):
        fits = [r for r in known_rates if abs(Decimal(inv["subtotal_cents"]) * r / 100 - inv["tax_cents"]) <= max(len(rows), 1)]
        rate = float(fits[0]) if len(fits) == 1 else None  # within a cent per line of exactly one rate
    return [{"rate": rate, "taxable_cents": inv["subtotal_cents"], "tax_cents": inv["tax_cents"],
             "parts": dict(split_amount(inv["tax_cents"], split))}]


def tax_report(conn, start, end):
    """Approved sales and purchases dated in the period, with tax per rate and part, totals, and an item-code
    (HSN/SAC) summary of sales. Amounts per currency, never added across currencies."""
    _, _, start, end = period(start, end)
    if not (start and end):
        raise ValueError("from and to: the return period is required")
    invs = conn.execute(
        """SELECT v.*, p.tax_id AS party_tax_id, p.country AS party_country FROM invoice_view v
           JOIN parties p ON p.id = v.party_id
           WHERE v.status = 'approved' AND v.issue_date BETWEEN ? AND ? ORDER BY v.issue_date, v.id""",
        (start, end)).fetchall()
    home = (get_company(conn) or {}).get("country")
    known = [Decimal(str(r["rate"])) for r in ((get_rules(conn, home) or {}).get("rules") or {}).get("rates", [])
             if isinstance(r, dict) and isinstance(r.get("rate"), (int, float)) and r["rate"] > 0]
    docs, totals, items = [], {}, {}
    for inv in invs:
        rows = [tuple(r) for r in conn.execute(
            """SELECT description, quantity, unit_price_cents, amount_cents, tax_rate, item_code, unit
               FROM line_items WHERE invoice_id = ? ORDER BY id""", (inv["id"],))]
        buckets = doc_tax(inv, rows, known if (inv["party_country"] or home) == home else ())
        sg = -1 if inv["doc_type"] == "credit_note" else 1  # a credit note reduces the period's tax
        if sg < 0:
            buckets = [b | {"taxable_cents": -b["taxable_cents"], "tax_cents": -b["tax_cents"],
                            "parts": {n: -c for n, c in b["parts"].items()}} for b in buckets]
        docs.append({k: inv[k] for k in ("id", "kind", "doc_type", "number", "original_number", "issue_date", "party",
                                         "party_tax_id", "party_country", "place_of_supply", "currency", "side_check",
                                         "reverse_charge")}
                     | {"total_cents": sg * inv["total_cents"], "rates": buckets})
        for b in buckets:
            t = totals.setdefault((inv["kind"], inv["currency"], b["rate"]), {"taxable_cents": 0, "tax_cents": 0, "parts": {}})
            t["taxable_cents"] += b["taxable_cents"]; t["tax_cents"] += b["tax_cents"]
            for name, cents in b["parts"].items():
                t["parts"][name] = t["parts"].get(name, 0) + cents
        if inv["kind"] == "receivable":
            split = json.loads(inv["tax_split"]) if inv["tax_split"] else None
            for desc, qty, _, amount, rate, code, unit in rows:
                key = (inv["currency"], code, unit, rate, bool(inv["party_tax_id"]))
                it = items.setdefault(key, {"description": desc, "quantity": 0, "taxable_cents": 0, "parts": {}})
                it["quantity"] += sg * (qty or 0)
                it["taxable_cents"] += sg * amount
                for name, part_rate in ([(p["name"], rate * p["share"] / 100) for p in split] if split and rate
                                        else [("tax", rate or 0)]):
                    it["parts"][name] = it["parts"].get(name, 0) + sg * int(
                        (Decimal(amount) * Decimal(str(part_rate)) / 100).quantize(Decimal(1), ROUND_HALF_UP))
    # drafts are left out: issuing one gives it that day's date, so it never belongs to an earlier period
    pending = conn.execute("""SELECT COUNT(*) FROM invoices WHERE status = 'needs_review' AND issue_state IS NULL
                              AND issue_date BETWEEN ? AND ?""", (start, end)).fetchone()[0]
    notes = []
    if pending:
        notes.append(f"{pending} invoice(s) dated in this period still need review and are left out")
    unknown = [d["number"] for d in docs if any(b["rate"] is None and b["tax_cents"] for b in d["rates"])]
    if unknown:
        notes.append("tax rate unknown (lines give no single rate) on: " + ", ".join(unknown))
    return {
        "from": start, "to": end, "notes": notes, "documents": docs,
        "totals": [{"kind": k, "currency": c, "rate": r, **t} for (k, c, r), t in totals.items()],
        # per line tax, so the summary can differ from invoice totals by a cent per line
        "items": [{"currency": c, "code": code, "unit": u, "rate": r, "with_tax_id": b2b, **it}
                  for (c, code, u, r, b2b), it in items.items()],
    }


RETURN_FILTER_KEYS = {"kind", "rates", "party", "countries", "not_countries", "reverse_charge", "with_tax_id", "tax"}


def clean_return(ret):
    """Check the `return` part of a country's rules: which sales and purchases go in which box.
    {"name": "...", "lists": {"EU": ["BE", ...]}, "boxes": [{"box": "1a", "label": "...", "include": [filter, ...]}],
     "due": {"add": ["1a", ...], "subtract": ["5b"]}}
    A filter picks tax lines: kind sale|purchase, rates [21], party domestic|foreign, countries / not_countries
    (codes or a list name), reverse_charge, with_tax_id (true/false), and tax: "printed" (default), "none", or a
    rate to work out the tax the buyer owes under reverse charge."""
    if not isinstance(ret, dict) or not isinstance(ret.get("boxes"), list) or not ret["boxes"]:
        raise ValueError('rules.return: {"boxes": [{"box": "1a", "label": ..., "include": [...]}], "due": {...}}')
    lists = ret.get("lists") or {}
    if not isinstance(lists, dict) or not all(isinstance(v, list) for v in lists.values()):
        raise ValueError("rules.return.lists: names mapped to lists of country codes")
    names = []
    for n, box in enumerate(ret["boxes"], 1):
        f = f"rules.return.boxes[{n}]"
        if not isinstance(box, dict) or not str(box.get("box") or "").strip():
            raise ValueError(f"{f}.box: required")
        names.append(str(box["box"]))
        if not isinstance(box.get("include"), list):
            raise ValueError(f"{f}.include: a list of filters (it may be empty for a box you fill in by hand)")
        for flt in box["include"]:
            bad = set(flt) - RETURN_FILTER_KEYS if isinstance(flt, dict) else {"(not an object)"}
            if bad:
                raise ValueError(f"{f}.include: unknown {', '.join(sorted(bad))}; use {', '.join(sorted(RETURN_FILTER_KEYS))}")
            if flt.get("kind") not in (None, "sale", "purchase") or flt.get("party") not in (None, "domestic", "foreign"):
                raise ValueError(f"{f}.include: kind is sale or purchase; party is domestic or foreign")
            for key in ("countries", "not_countries"):
                if isinstance(flt.get(key), str) and flt[key] not in lists:
                    raise ValueError(f"{f}.include.{key}: no list named {flt[key]!r} in rules.return.lists")
            tax = flt.get("tax", "printed")
            if tax not in ("printed", "none") and not (isinstance(tax, (int, float)) and 0 <= tax <= 100):
                raise ValueError(f'{f}.include.tax: "printed", "none", or a rate to self-assess')
    if len(set(names)) != len(names):
        raise ValueError("rules.return.boxes: each box name once")
    due = ret.get("due") or {}
    unknown = [b for b in (due.get("add") or []) + (due.get("subtract") or []) if b not in names]
    if unknown:
        raise ValueError(f"rules.return.due: no box {', '.join(map(str, unknown))}")
    return ret


def return_filter_matches(flt, doc, line, home, lists):
    country = (doc["party_country"] or home or "").upper()
    in_list = lambda v: country in [c.upper() for c in (lists.get(v, []) if isinstance(v, str) else v)]
    return ((flt.get("kind") is None or flt["kind"] == ("sale" if doc["kind"] == "receivable" else "purchase"))
            and ("rates" not in flt or line["rate"] in flt["rates"])
            and (flt.get("party") is None or (country == home) == (flt["party"] == "domestic"))
            and ("countries" not in flt or in_list(flt["countries"]))
            and ("not_countries" not in flt or not in_list(flt["not_countries"]))
            and ("reverse_charge" not in flt or bool(doc["reverse_charge"]) == bool(flt["reverse_charge"]))
            and ("with_tax_id" not in flt or bool(doc["party_tax_id"]) == bool(flt["with_tax_id"])))


def vat_return(conn, start, end):
    """Box totals for the company's VAT (or similar) return, from the boxes saved in its country's rules.
    A tax line may count in several boxes (reverse charge: tax owed and tax deducted). Lines that fit no box,
    and documents in other currencies, are listed in notes instead of being left out silently."""
    company = get_company(conn) or {}
    home = (company.get("country") or "").upper()
    ret = ((get_rules(conn, home) or {}).get("rules") or {}).get("return")
    if not ret:
        raise ValueError(f"no return boxes saved for {home or 'your country'}: research the current return and save "
                         "them as rules.return (see SKILL.md)")
    clean_return(ret)
    lists, base = ret.get("lists") or {}, company.get("base_currency")
    report = tax_report(conn, start, end)
    boxes = {str(b["box"]): {"box": str(b["box"]), "label": b.get("label"), "taxable_cents": 0, "tax_cents": 0,
                             "documents": []} for b in ret["boxes"]}
    unplaced, other = [], []
    for doc in report["documents"]:
        if doc["currency"] != base:
            other.append(doc["number"])
            continue
        for line in doc["rates"]:
            placed = False
            for b in ret["boxes"]:
                for flt in b["include"]:
                    if not return_filter_matches(flt, doc, line, home, lists):
                        continue
                    tax = flt.get("tax", "printed")
                    out = boxes[str(b["box"])]
                    out["taxable_cents"] += line["taxable_cents"]
                    out["tax_cents"] += (line["tax_cents"] if tax == "printed" else 0 if tax == "none" else
                                         int((Decimal(line["taxable_cents"]) * Decimal(str(tax)) / 100)
                                             .quantize(Decimal(1), ROUND_HALF_UP)))
                    if doc["number"] not in out["documents"]:
                        out["documents"].append(doc["number"])
                    placed = True
                    break  # one filter per box: a line counts once in each box
            if not placed and (line["taxable_cents"] or line["tax_cents"]):
                unplaced.append({"number": doc["number"], "kind": doc["kind"], "party": doc["party"],
                                 "country": doc["party_country"], "rate": line["rate"],
                                 "reverse_charge": bool(doc["reverse_charge"]), "taxable_cents": line["taxable_cents"]})
    notes = list(report["notes"])
    if other:
        notes.append(f"in another currency than {base}, so not in any box (convert at the rate the rules require): "
                     + ", ".join(other))
    if unplaced:
        notes.append(f"{len(unplaced)} tax line(s) fit no box: see unplaced")
    due = ret.get("due") or {}
    # shortcut: amounts stay in cents; rounding to whole units, where a return asks for it, is left to Claude
    return {"country": home, "name": ret.get("name"), "from": report["from"], "to": report["to"], "currency": base,
            "boxes": list(boxes.values()), "notes": notes, "unplaced": unplaced,
            "due_cents": (sum(boxes[b]["tax_cents"] for b in due.get("add") or [])
                          - sum(boxes[b]["tax_cents"] for b in due.get("subtract") or [])) if due else None}


def invoice_key(number):
    """'INV/0042' and 'inv-42' compare equal: letters and digits only, leading zeros dropped."""
    return re.sub(r"[^0-9A-Z]", "", re.sub(r"(?<![0-9])0+(?=[0-9])", "", str(number or "").upper()))


def match_filings(conn, data, start, end, source, actor="claude"):
    """Compare what suppliers reported to the tax authority (India: GSTR-2B) with approved bills.
    data: [{"supplier_tax_id", "number", "date", "taxable", "tax", "total"}] (or {"invoices": [...]}).
    Each approved bill with tax, dated in the period, gets a check named after the source: pass when it is
    in the filing with the same amounts, warn when it is missing or differs, so the bookkeeper sees it."""
    actor = to_actor(actor)
    _, _, start, end = period(start, end)
    if not (start and end):
        raise ValueError("from and to: the period the filing covers is required")
    source = str(source or "").strip()
    if not source:
        raise ValueError("source: name the filing, e.g. GSTR-2B")
    rows = data.get("invoices") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise ValueError('expected a list of {"supplier_tax_id", "number", "taxable", "tax", "total"}')
    filed, errors, base = {}, [], (get_company(conn) or {}).get("base_currency")  # authorities report in the country's own
    for n, r in enumerate(rows, 1):
        f = f"invoices[{n}]"
        try:
            if not isinstance(r, dict):
                raise ValueError(f"{f}: expected an object")
            tid, num = norm_tax_id(r.get("supplier_tax_id")), invoice_key(r.get("number"))
            if not tid or not num:
                raise ValueError(f"{f}: supplier_tax_id and number are required")
            if (tid, num) in filed:
                raise ValueError(f"{f}: {r.get('number')} from {tid} is listed twice; keep the row that is current "
                                 "(an amendment replaces the original)")
            filed[(tid, num)] = {"supplier_tax_id": tid, "number": r.get("number"), "date": to_date(r.get("date"), f"{f}.date"),
                                 **{k + "_cents": to_cents(r.get(k), f"{f}.{k}", base) for k in ("taxable", "tax", "total")}}
        except ValueError as e:
            errors.append(str(e))
    if errors:
        raise ValueError("filing not read:\n  " + "\n  ".join(errors))
    bills = conn.execute(
        """SELECT v.id, v.number, v.party, v.issue_date, v.subtotal_cents, v.tax_cents, v.total_cents, p.tax_id
           FROM invoice_view v JOIN parties p ON p.id = v.party_id
           WHERE v.kind = 'payable' AND v.status = 'approved' AND v.tax_cents <> 0
             AND v.doc_type <> 'credit_note' ORDER BY v.id""").fetchall()  # shortcut: supplier credit notes (2B CDNR) not matched yet
    found, out = {}, {"matched": [], "differs": [], "not_filed": [], "not_in_books": []}
    with conn:
        for b in bills:
            key = (norm_tax_id(b["tax_id"]), invoice_key(b["number"]))
            f = filed.get(key) if key[0] else None
            in_period = start <= b["issue_date"] <= end
            if not f and not in_period:
                continue  # an older or later bill: another period's filing covers it
            bill = {"invoice_id": b["id"], "number": b["number"], "party": b["party"], "issue_date": b["issue_date"],
                    "tax_cents": b["tax_cents"], "total_cents": b["total_cents"]}
            if f and key in found:  # one filed row backs one bill: the same bill entered twice gets no second pass
                result, detail = "warn", f"{f['number']} in the filing is already matched to bill id {found[key]}"
                out["differs"].append({**bill, "filed": f, "differences": [detail]})
            elif f:
                found[key] = b["id"]
                diffs = [f"{k} {fmt(f[k + '_cents'], base)} filed, {fmt(b[k + '_cents'] if k != 'taxable' else b['subtotal_cents'], base)} on the bill"
                         for k in ("taxable", "tax", "total") if f[k + "_cents"] is not None
                         and abs(f[k + "_cents"] - (b["subtotal_cents"] if k == "taxable" else b[k + "_cents"])) > units(base)]
                result, detail = ("warn", "amounts differ: " + "; ".join(diffs)) if diffs else ("pass", "in the supplier's filing")
                out["differs" if diffs else "matched"].append({**bill, "filed": f, **({"differences": diffs} if diffs else {})})
            else:
                result = "warn"
                detail = (f"not in the supplier's filing for {start} to {end}"
                          + ("" if key[0] else "; the vendor has no tax ID in contacts") +
                          ". Tax on it may not be claimable until the supplier files it")
                out["not_filed"].append(bill)
            conn.execute("DELETE FROM invoice_checks WHERE invoice_id = ? AND rule = ?", (b["id"], source))
            conn.execute("INSERT INTO invoice_checks(invoice_id, rule, result, detail) VALUES (?,?,?,?)",
                         (b["id"], source, result, detail))
        out["not_in_books"] = [f for k, f in filed.items() if k not in found]
        log(conn, actor, None, FILING_MATCHED, {"source": source, "from": start, "to": end,
                                                **{k: len(v) for k, v in out.items()}})
    return {"source": source, "from": start, "to": end, **out}


# ---------- recurring invoices ----------

def next_occurrence(start, every, after):
    """The first date of the schedule that is later than `after`."""
    k = 0
    while True:
        if every == "week":
            day = start + datetime.timedelta(weeks=k)
        else:
            m = start.month - 1 + k * EVERY_MONTHS[every]
            year, month = start.year + m // 12, m % 12 + 1
            day = datetime.date(year, month, min(start.day, calendar.monthrange(year, month)[1]))
        if day > after:
            return day
        k += 1


def create_recurring(conn, data, actor="claude"):
    """Save an invoice to draft again every week, month, quarter or year."""
    actor = to_actor(actor)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    data = dict(data)
    every = data.pop("every", None)
    if every not in ("week", *EVERY_MONTHS):
        raise ValueError(f"every: one of week, {', '.join(EVERY_MONTHS)}")
    start, until = to_date(data.pop("start", None), "start"), to_date(data.pop("until", None), "until")
    if not start:
        raise ValueError("start: the date of the first invoice, YYYY-MM-DD")
    if start < str(datetime.date.today() - datetime.timedelta(days=366)):  # each missed date becomes a draft
        raise ValueError("start: more than a year ago, check the year")
    if until and until < start:
        raise ValueError("until: before start")
    if fixed := [k for k in ("issue_date", "due_date", "doc_type", "original_id", "checks") if data.get(k)]:
        raise ValueError(f"leave out {', '.join(fixed)}: each draft gets its own (due date: from the customer's payment terms)")
    if not isinstance(data.get("customer"), dict) or not data["customer"].get("id"):
        raise ValueError('customer: {"id": contact id}; add a new customer as a contact first')
    data["currency"] = clean_draft(conn, data)["header"]["currency"]  # fixed now: the prices are in it
    with conn:
        rec_id = conn.execute("INSERT INTO recurring(party_id, every, start_date, next_date, until, draft) VALUES (?,?,?,?,?,?)",
                              (int(data["customer"]["id"]), every, start, start, until, json.dumps(data))).lastrowid
        log(conn, actor, None, "recurring invoice created", {"recurring_id": rec_id, "every": every, "start": start, "until": until})
    return get_recurring(conn, rec_id)


def list_recurring(conn):
    out = []
    for r in conn.execute("""SELECT r.*, p.name AS party FROM recurring r JOIN parties p ON p.id = r.party_id
                             ORDER BY r.paused, r.next_date, r.id"""):
        d = json.loads(r["draft"])
        rows = price_lines(d["lines"], d["currency"])
        tax = sum(g[1] for g in tax_by_rate(rows, clean_split(d.get("tax_split"))).values())
        state = "ended" if r["until"] and r["next_date"] > r["until"] else "paused" if r["paused"] else "active"
        out.append({**dict(r), "draft": d, "currency": d["currency"], "total_cents": sum(l[3] for l in rows) + tax, "state": state})
    return out


def get_recurring(conn, rec_id):
    for r in list_recurring(conn):
        if r["id"] == rec_id:
            return r
    raise LookupError(f"no recurring invoice {rec_id}")


def pause_recurring(conn, rec_id, paused, actor):
    """Stop or restart the drafts. Dates that passed while paused are skipped."""
    actor = to_actor(actor)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        r = get_recurring(conn, rec_id)
        if bool(r["paused"]) != bool(paused):
            day = r["next_date"] if paused else str(max(
                datetime.date.fromisoformat(r["next_date"]),
                next_occurrence(datetime.date.fromisoformat(r["start_date"]), r["every"],
                                datetime.date.today() - datetime.timedelta(days=1))))
            conn.execute("UPDATE recurring SET paused = ?, next_date = ? WHERE id = ?", (int(bool(paused)), day, rec_id))
            log(conn, actor, None, "recurring invoice " + ("paused" if paused else "resumed"),
                {"recurring_id": rec_id, "party": r["party"], "next_date": day})
    return get_recurring(conn, rec_id)


def run_recurring(conn, actor="claude"):
    """Make a draft for every date that has come, missed ones included. Running it twice makes nothing twice."""
    actor, today = to_actor(actor), str(datetime.date.today())
    due = """SELECT * FROM recurring WHERE NOT paused AND next_date <= ? AND (until IS NULL OR next_date <= until)"""
    made, errors = [], []
    for rec_id in [r["id"] for r in conn.execute(due + " ORDER BY id", (today,)).fetchall()]:
        try:
            while True:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")  # lock, then look again: the dashboard and Claude may both run this
                    r = conn.execute(due + " AND id = ?", (today, rec_id)).fetchone()
                    if not r:
                        break
                    day = datetime.date.fromisoformat(r["next_date"])
                    fill = lambda s: str(s or "").replace("{month}", calendar.month_name[day.month]).replace(
                        "{year}", str(day.year)).replace("{date}", str(day))
                    data = json.loads(r["draft"])
                    data |= {"issue_date": str(day), "notes": fill(data.get("notes")),
                             "lines": [{**l, "description": fill(l["description"])} for l in data["lines"]]}
                    inv_id = insert_draft(conn, clean_draft(conn, data), actor)
                    conn.execute("UPDATE recurring SET next_date = ? WHERE id = ?",
                                 (str(next_occurrence(datetime.date.fromisoformat(r["start_date"]), r["every"], day)), rec_id))
                    log(conn, actor, inv_id, "drafted from recurring invoice", {"recurring_id": rec_id, "date": str(day)})
                made.append(inv_id)
        except (ValueError, LookupError) as e:  # one that fails does not stop the others
            errors.append({"recurring_id": rec_id, "error": str(e)})
    return {"drafts": [get_row(conn, i) for i in made], "errors": errors}


# ---------- bills from the mailbox ----------

def mailbox_preview(conn, items):
    """Sort invoices read from emails before any is saved: new (payable or receivable, with its flags), already in the
    books (from the same email, or the same invoice entered another way), or needs a look (what ingest would refuse).
    Each item is ingest JSON plus "source_email". Nothing is saved: they are tried on a copy of the books."""
    if not isinstance(items, list):
        raise ValueError("expected a JSON list of invoices read from emails")
    copy = sqlite3.connect(":memory:")
    copy.row_factory = sqlite3.Row
    conn.backup(copy)
    copy.execute("PRAGMA foreign_keys = ON")
    out = []
    try:
        for n, data in enumerate(items, 1):
            email = str((data or {}).get("source_email") or "").strip() if isinstance(data, dict) else ""
            entry = {"item": n, "source_email": email or None,
                     **{k: data.get(k) for k in ("number", "issue_date", "total", "currency", "source_file")}} \
                if isinstance(data, dict) else {"item": n}
            known = email and conn.execute("""SELECT i.id, i.number, i.kind, p.name AS party, i.status FROM invoices i
                                              JOIN parties p ON p.id = i.party_id WHERE i.source_email = ?""",
                                           (email,)).fetchone()
            if known:
                out.append({**entry, "state": "already entered from this email", "invoice": dict(known)})
                continue
            try:
                row = ingest(copy, data, "claude")
            except ValueError as e:
                text = str(e)
                state = "already in the books" if text.startswith("duplicate") else "needs a look"
                out.append({**entry, "state": state, "problem": text})
                continue
            out.append({**entry, "state": "new", "kind": row["kind"], "party": row["party"], "doc_type": row["doc_type"],
                        "total_cents": row["total_cents"], "flags": row["flags"]})
    finally:
        copy.close()
    counts = {}
    for e in out:
        key = f"new {e['kind']}" if e["state"] == "new" else e["state"]
        counts[key] = counts.get(key, 0) + 1
    return {"summary": counts, "invoices": out, "last_check": mailbox_last(conn)}


def mailbox_last(conn):
    """When the mailbox was last checked for bills, and up to which date, or None."""
    row = conn.execute("SELECT actor, detail, at FROM audit_log WHERE action = ? ORDER BY id DESC LIMIT 1",
                       (MAILBOX_CHECKED,)).fetchone()
    return {**json.loads(row["detail"]), "checked_at": row["at"], "by": row["actor"]} if row else None


def mailbox_done(conn, through, account, actor, entered=0):
    """Remember that the mailbox was read up to a date, so the next check starts there."""
    actor, through = to_actor(actor), to_date(through, "through")
    account = str(account or "").strip()
    if not through or not account:
        raise ValueError("through and account: the newest email date read (YYYY-MM-DD) and the mailbox address")
    with conn:
        log(conn, actor, None, MAILBOX_CHECKED, {"through": through, "account": account, "entered": int(entered or 0)})
    return mailbox_last(conn)


# ---------- payment reminders ----------

def reminder(conn, row):
    """A reminder email to check and send yourself, for a customer invoice that is overdue. None if it is not."""
    if row["kind"] != "receivable" or row["status"] != "approved" or not row["days_overdue"]:
        return None
    money = lambda c: f"{row['currency']} {fmt(c, row['currency'], ',')}"
    what, days = DOC_TITLES[row["doc_type"]].lower(), row["days_overdue"]
    us = (get_company(conn) or {}).get("legal_name") or ""
    last = conn.execute("SELECT at, detail FROM audit_log WHERE invoice_id = ? AND action = ? ORDER BY id DESC LIMIT 1",
                        (row["id"], REMINDER_SENT)).fetchone()
    still = "" if row["balance_cents"] == row["total_cents"] else f" {money(row['balance_cents'])} of it is still open."
    sent_to = row["sent_to"] if "@" in (row["sent_to"] or "") else None  # it may have gone by WhatsApp, to a number
    return {"to": sent_to or row["party_email"],
            "subject": f"Reminder: {what} {row['number']}" + (f" from {us}" if us else ""),
            "body": f"Hello,\n\nThis is a friendly reminder that {what} {row['number']} of {row['issue_date']} for "
                    f"{money(row['total_cents'])} was due on {row['due_date']}, {days} day{'s' if days > 1 else ''} ago.{still}\n\n"
                    f"Could you please pay it using the payment details on the {what}, or let us know if something is "
                    f"wrong with it? If you have already paid, please ignore this message.\n\nKind regards,\n{us}",
            "last_sent": {"at": last["at"], **json.loads(last["detail"])} if last else None}


def list_reminders(conn):
    return [{"id": r["id"], "party": r["party"], "number": r["number"], "days_overdue": r["days_overdue"], **reminder(conn, r)}
            for r in list_invoices(conn, "approved", "receivable", open_only=True) if r["days_overdue"]]


def mark_reminded(conn, inv_id, to, actor):
    actor, to = to_actor(actor), str(to or "").strip()
    if not reminder(conn, get_row(conn, inv_id)):
        raise ValueError("only an overdue customer invoice needs a reminder")
    if not to:
        raise ValueError("to: who it was sent to")
    with conn:
        log(conn, actor, inv_id, REMINDER_SENT, {"to": to})
    return get_invoice(conn, inv_id)


# ---------- quotes and purchase orders ----------

def create_order(conn, data, actor="claude"):
    """A quote to a customer or a purchase order to a vendor. Numbered when created: neither is a tax document."""
    actor = to_actor(actor)
    if not get_company(conn):
        raise ValueError("set up the company profile first (books.py company legal_name=...)")
    if not isinstance(data, dict) or data.get("type") not in ORDER_KINDS:
        raise ValueError('type: "quote" or "purchase_order"')
    k = ORDER_KINDS[data["type"]]
    errors = []

    def check(fn):
        try:
            return fn()
        except (ValueError, LookupError) as e:
            errors.append(str(e).strip("'\""))

    who = data.get(k["role"])
    if not isinstance(who, dict) or not (who.get("id") or str(who.get("name") or "").strip()):
        errors.append(f'{k["role"]}: {{"id": contact id}} or {{"name": ..., "tax_id": ..., "address": ..., "country": ...}}')
        who = {}
    contact = check(lambda: get_contact(conn, int(who["id"]))["contact"]) if who.get("id") else None
    currency = check(lambda: to_currency(data.get("currency") or (contact or {}).get("currency")
                                         or get_company(conn)["base_currency"]))
    rows = check(lambda: price_lines(data.get("lines"), currency)) or []
    issue_date = check(lambda: to_date(data.get("issue_date"), "issue_date")) or datetime.date.today().isoformat()
    valid_until = check(lambda: to_date(data.get("valid_until"), "valid_until"))
    split = check(lambda: clean_split(data.get("tax_split")))
    if errors:
        raise ValueError(f"{k['title'].lower()} not saved:\n  " + "\n  ".join(errors))
    subtotal = sum(r[3] for r in rows)
    tax = sum(g[1] for g in tax_by_rate(rows, split).values())
    with conn:
        pid = upsert_party(conn, {"name": contact["name"]} if contact else who, k["side"])
        prefix = invoice_prefix(k["prefix"], datetime.date.fromisoformat(issue_date))
        n = conn.execute("SELECT COUNT(*) FROM orders WHERE kind = ? AND number LIKE ? || '%'",
                         (data["type"], prefix)).fetchone()[0] + 1
        number = prefix + str(n).zfill(4)  # shortcut: fixed Q-/PO- prefixes; add company settings when someone asks
        order_id = conn.execute(
            """INSERT INTO orders(kind, party_id, number, issue_date, valid_until, currency, subtotal_cents, tax_cents,
                 total_cents, place_of_supply, tax_split, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (data["type"], pid, number, issue_date, valid_until, currency, subtotal, tax, subtotal + tax,
             str(data.get("place_of_supply") or "").strip() or None, json.dumps(split) if split else None,
             str(data.get("notes") or "").strip() or None)).lastrowid
        conn.executemany("""INSERT INTO order_lines(order_id, description, quantity, unit_price_cents, amount_cents,
                              tax_rate, item_code, unit) VALUES (?,?,?,?,?,?,?,?)""", [(order_id, *r) for r in rows])
        log(conn, actor, None, f"{k['title'].lower()} created", {"order_id": order_id, "number": number,
                                                                 "total_cents": subtotal + tax})
    return get_order(conn, order_id)


def get_order(conn, order_id):
    o = conn.execute("""SELECT o.*, p.name AS party FROM orders o JOIN parties p ON p.id = o.party_id
                        WHERE o.id = ?""", (order_id,)).fetchone()
    if not o:
        raise LookupError(f"no quote or purchase order {order_id}")
    q = lambda sql: [dict(r) for r in conn.execute(sql, (order_id,))]
    return {"order": dict(o), "lines": q("SELECT * FROM order_lines WHERE order_id = ? ORDER BY id"),
            "invoices": q("""SELECT id, kind, doc_type, number, issue_date, total_cents, status, flags FROM invoice_view
                             WHERE order_id = ? ORDER BY issue_date, id""")}


def list_orders(conn, open_only=False):
    sql = """SELECT o.*, p.name AS party, (SELECT COUNT(*) FROM invoices i WHERE i.order_id = o.id) AS invoices
             FROM orders o JOIN parties p ON p.id = o.party_id"""
    if open_only:
        sql += " WHERE o.status IN ('open', 'sent', 'accepted')"
    return [dict(r) for r in conn.execute(sql + " ORDER BY o.issue_date DESC, o.id DESC")]


def set_order_status(conn, order_id, status, actor, to=None):
    """open -> sent (with who it went to) -> accepted or declined -> closed when done."""
    actor = to_actor(actor)
    if status not in ORDER_STATUSES:
        raise ValueError(f"status: one of {', '.join(ORDER_STATUSES)}")
    o = get_order(conn, order_id)["order"]
    to = str(to or "").strip() or None
    if status == "sent" and not to:
        raise ValueError("to: who it was sent to")
    with conn:
        conn.execute("""UPDATE orders SET status = ?, sent_to = COALESCE(?, sent_to),
                          sent_at = CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE sent_at END WHERE id = ?""",
                     (status, to, status == "sent", order_id))
        log(conn, actor, None, f"{ORDER_KINDS[o['kind']]['title'].lower()} {status}",
            {"order_id": order_id, "number": o["number"], "from": o["status"], **({"to": to} if to else {})})
    return get_order(conn, order_id)


def invoice_from_quote(conn, order_id, actor="claude"):
    """A draft invoice with the quote's customer, lines and tax. A person still issues it."""
    actor = to_actor(actor)
    d = get_order(conn, order_id)
    o = d["order"]
    if o["kind"] != "quote":
        raise ValueError("only a quote becomes an invoice; a purchase order is matched against the vendor's bill")
    if o["status"] in ("declined", "closed"):
        raise ValueError(f"the quote is {o['status']}")
    draft = clean_draft(conn, {
        "customer": {"id": o["party_id"]}, "currency": o["currency"], "place_of_supply": o["place_of_supply"],
        "tax_split": json.loads(o["tax_split"]) if o["tax_split"] else None,
        "notes": f"As quoted in {o['number']}." + (f"\n{o['notes']}" if o["notes"] else ""),
        "lines": [{"description": l["description"], "quantity": l["quantity"],
                   "unit_price": fmt(l["unit_price_cents"], o["currency"]), "tax_rate": l["tax_rate"], "code": l["item_code"],
                   "unit": l["unit"]} for l in d["lines"]]})
    with conn:
        inv_id = insert_draft(conn, draft, actor)
        conn.execute("UPDATE invoices SET order_id = ? WHERE id = ?", (order_id, inv_id))
        if o["status"] in ("open", "sent"):  # invoicing it means the customer accepted
            conn.execute("UPDATE orders SET status = 'accepted' WHERE id = ?", (order_id,))
        log(conn, actor, inv_id, "drafted from quote", {"order_id": order_id, "number": o["number"]})
    return get_invoice(conn, inv_id)


def link_po(conn, inv_id, po_number):
    """Tie a bill to our purchase order by its number (preferring one to the same vendor), then match it.
    Call inside a transaction."""
    conn.execute("DELETE FROM invoice_checks WHERE invoice_id = ? AND rule = ?", (inv_id, PO_RULE))
    if not po_number:
        conn.execute("UPDATE invoices SET order_id = NULL WHERE id = ?", (inv_id,))
        return
    party = conn.execute("SELECT party_id FROM invoices WHERE id = ?", (inv_id,)).fetchone()[0]
    found = sorted((r for r in conn.execute("SELECT id, number, party_id FROM orders WHERE kind = 'purchase_order'")
                    if invoice_key(r["number"]) == invoice_key(po_number)), key=lambda r: r["party_id"] != party)
    conn.execute("UPDATE invoices SET order_id = ? WHERE id = ?", (found[0]["id"] if found else None, inv_id))
    if found:
        po_check(conn, inv_id)
    else:
        conn.execute("INSERT INTO invoice_checks(invoice_id, rule, result, detail) VALUES (?,?,'warn',?)",
                     (inv_id, PO_RULE, f"{po_number} is not one of your purchase orders"))


def po_check(conn, inv_id):
    """Two-way match: does the bill agree with its purchase order? Prices and quantities per line (matched by item
    code, else description), lines not ordered, and the total billed against the order so far."""
    before = conn.execute("SELECT detail FROM invoice_checks WHERE invoice_id = ? AND rule = ?", (inv_id, PO_RULE)).fetchone()
    conn.execute("DELETE FROM invoice_checks WHERE invoice_id = ? AND rule = ?", (inv_id, PO_RULE))
    bill = conn.execute("SELECT * FROM invoices WHERE id = ?", (inv_id,)).fetchone()
    d = get_order(conn, bill["order_id"])
    po, issues = d["order"], []
    money = lambda c: fmt(c, po["currency"])
    if bill["party_id"] != po["party_id"]:
        issues.append(f"the PO is to {po['party']}")
    if bill["currency"] != po["currency"]:
        issues.append(f"currency {bill['currency']}, the PO is in {po['currency']}")
    # An edit checks a linked bill again: a PO closed since it was linked is normal, one closed before is not.
    if po["status"] == "declined" or po["status"] == "closed" and (not before or "the PO is closed" in before["detail"]):
        issues.append(f"the PO is {po['status']}")
    key = lambda code, desc: ("code", code.strip().upper()) if code else ("desc", norm_name(desc))
    ordered = {}
    for l in d["lines"]:
        ordered.setdefault(key(l["item_code"], l["description"]), []).append(l)
    for l in conn.execute("SELECT * FROM line_items WHERE invoice_id = ? ORDER BY id", (inv_id,)):
        same = ordered.get(key(l["item_code"], l["description"]))
        if not same:
            issues.append(f"not on the PO: {l['description']}")
            continue
        # The order may list one item several times, e.g. at two prices: compare with the line that fits best.
        o = min(same, key=lambda o: (l["unit_price_cents"] not in (None, o["unit_price_cents"]),
                                     (l["quantity"] or 0) > o["quantity"]))
        if l["unit_price_cents"] is not None and l["unit_price_cents"] != o["unit_price_cents"]:
            issues.append(f"{l['description']}: unit price {fmt(l['unit_price_cents'], bill['currency'])}, PO {money(o['unit_price_cents'])}")
        if l["quantity"] is not None and l["quantity"] > o["quantity"]:
            issues.append(f"{l['description']}: quantity {l['quantity']:g}, PO ordered {o['quantity']:g}")
    billed = conn.execute("""SELECT COALESCE(SUM(CASE doc_type WHEN 'credit_note' THEN -total_cents ELSE total_cents END), 0)
                             FROM invoices WHERE order_id = ? AND kind = 'payable' AND status <> 'rejected'""",
                          (po["id"],)).fetchone()[0]
    if billed > po["total_cents"]:
        issues.append(f"billed {money(billed)} against this PO so far, more than its {money(po['total_cents'])}")
    conn.execute("INSERT INTO invoice_checks(invoice_id, rule, result, detail) VALUES (?,?,?,?)",
                 (inv_id, PO_RULE, "warn" if issues else "pass",
                  f"{po['number']}: " + ("; ".join(issues) if issues else "agrees with the order")))


def render_order(conn, order_id):
    """A printable HTML page of a quote or purchase order."""
    d = get_order(conn, order_id)
    o = d["order"]
    quote, party = o["kind"] == "quote", get_contact(conn, o["party_id"])["contact"]
    w = words(party["language"])
    until = (f"<div>{esc(w('Valid until' if quote else 'Deliver by'))}: {esc(o['valid_until'])}</div>" if o["valid_until"] else "")
    ask = "" if quote else f"<p>{esc(w('Please put our order number on your invoice'))}: <strong>{esc(o['number'])}</strong></p>"
    return doc_page(conn, o, d["lines"], party, ORDER_KINDS[o["kind"]]["title"],
                    "To" if quote else "Supplier", "DECLINED" if o["status"] == "declined" else "", until=until, bottom=ask)


# ---------- reads ----------

def get_row(conn, inv_id):
    row = conn.execute("SELECT * FROM invoice_view WHERE id = ?", (inv_id,)).fetchone()
    if not row:
        raise LookupError(f"no invoice {inv_id}")
    return dict(row)


def get_invoice(conn, inv_id):
    q = lambda sql: [dict(r) for r in conn.execute(sql, (inv_id,))]
    row = get_row(conn, inv_id)
    pay_to = get_bank_account(conn, row["pay_to_account_id"]) if row["pay_to_account_id"] else None
    return {
        "invoice": row,
        "pay_to": pay_to,
        "share": share(conn, row, pay_to),
        "lines": q("SELECT * FROM line_items WHERE invoice_id = ? ORDER BY id"),
        "checks": q("SELECT * FROM invoice_checks WHERE invoice_id = ? ORDER BY result = 'pass', result = 'warn', id"),
        "payments": q("SELECT * FROM payment_view WHERE invoice_id = ? ORDER BY paid_on, id"),
        "history": q("SELECT * FROM audit_log WHERE invoice_id = ? ORDER BY id DESC"),
        "reminder": reminder(conn, row),
        "original": (dict(conn.execute("SELECT id, number, issue_date, total_cents FROM invoices WHERE id = ?",
                                       (row["original_id"],)).fetchone()) if row["original_id"] else None),
        "notes_against": q("""SELECT id, doc_type, number, issue_date, total_cents, status FROM invoices
                              WHERE original_id = ? ORDER BY issue_date, id"""),
    }


def list_invoices(conn, status=None, kind=None, open_only=False, party_id=None):
    where, args = [], []
    if party_id:
        where.append("party_id = ?"); args.append(party_id)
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


# ---------- backup ----------

def backup(conn, db, folder):
    """Save the database and the original invoice files as one dated zip in folder. Returns its path."""
    folder = Path(folder)
    if not folder.is_dir():
        raise ValueError(f"no folder {folder}")
    db, files = Path(db), files_dir(db)
    target = folder / f"books-{datetime.datetime.now():%Y%m%d-%H%M%S}.zip"
    part = target.with_suffix(".part")  # renamed when complete, so a half-written file never looks like a backup
    try:
        with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(part, "x", zipfile.ZIP_DEFLATED) as z:
            copy = sqlite3.connect(Path(tmp) / "copy.db")
            try:
                conn.backup(copy)  # a consistent copy, even while the dashboard is in use
                if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("the database is damaged; keep your older backups")
            finally:
                copy.close()
            z.write(Path(tmp) / "copy.db", db.name)
            for f in sorted(files.rglob("*")):
                if f.is_file():
                    z.write(f, Path("invoices") / f.relative_to(files))
        part.replace(target)
    finally:
        part.unlink(missing_ok=True)
    return target


# ---------- CLI ----------

def read_input(file):
    # UTF-8 whatever the system's default is (often not on Windows); -sig drops the mark Windows tools put in front.
    data = sys.stdin.buffer.read() if file == "-" else Path(file).read_bytes()
    return data.decode("utf-8-sig")


def parse_changes(items):
    changes = dict(c.split("=", 1) for c in items if "=" in c)
    if len(changes) != len(items):
        raise ValueError("changes must look like field=value")
    return changes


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
    p = sub.add_parser("backup"); p.add_argument("folder", help="where to put the zip: another disk or a synced folder")
    p = sub.add_parser("export", help="one zip for an accountant: CSV tables and Tally XML")
    p.add_argument("folder"); p.add_argument("--from", dest="start"); p.add_argument("--to", dest="end")
    p = sub.add_parser("import", help="contacts and open invoices from CSV, QuickBooks, Tally XML or an export zip")
    p.add_argument("file"); p.add_argument("--kind", choices=KINDS); p.add_argument("--dates", choices=["dmy", "mdy"])
    p.add_argument("--check", action="store_true", help="show what would happen and save nothing")
    p = sub.add_parser("query"); p.add_argument("sql")
    p = sub.add_parser("company"); p.add_argument("changes", nargs="*", help="field=value")
    sub.add_parser("contacts")
    p = sub.add_parser("remember", help="the owner's standing answers, so a new chat does not ask again")
    p.add_argument("action", choices=["list", "add", "forget"])
    p.add_argument("value", nargs="?", help="add: the rule, in the owner's words; forget: the rule id")
    p.add_argument("--contact", type=int, help="the contact id it is about (leave out for every contact)")
    p = sub.add_parser("contact"); p.add_argument("id", help="contact id, or new")
    p.add_argument("changes", nargs="*", help="field=value")
    p = sub.add_parser("bank"); p.add_argument("action", choices=["list", "add"])
    p.add_argument("owner", nargs="?", default="company", help="company, or a contact id")
    p.add_argument("changes", nargs="*", help="field=value")
    # No verify command on purpose: only a person verifies bank details, in the dashboard.
    p = sub.add_parser("rules"); p.add_argument("country", nargs="?"); p.add_argument("file", nargs="?", help="JSON, or -")
    p = sub.add_parser("taxcheck"); p.add_argument("id", type=int); p.add_argument("file", help="JSON, or -")
    p = sub.add_parser("draft"); p.add_argument("file", help="JSON, or -")
    p = sub.add_parser("draftlines"); p.add_argument("id", type=int); p.add_argument("file", help="JSON list, or -")
    p = sub.add_parser("render"); p.add_argument("id", type=int)
    p = sub.add_parser("show"); p.add_argument("id", type=int)
    p = sub.add_parser("peppol"); p.add_argument("id", type=int); p.add_argument("--buyer-reference")
    p.add_argument("--delivery-date"); p.add_argument("--zero-category", choices=["Z", "E", "K", "G", "AE", "O"])
    p = sub.add_parser("ublimport"); p.add_argument("file", help="UBL invoice XML from a vendor")
    p = sub.add_parser("einvoice"); p.add_argument("id", type=int); p.add_argument("changes", nargs="+", help="field=value")
    p = sub.add_parser("sent"); p.add_argument("id", type=int); p.add_argument("--to", required=True)
    p = sub.add_parser("recurring", help="invoices to draft again every week, month, quarter or year")
    p.add_argument("action", nargs="?", default="list", choices=["list", "add", "run", "pause", "resume"])
    p.add_argument("arg", nargs="?", help="add: JSON file, or -; pause and resume: id")
    p = sub.add_parser("mailbox", help="bills found in the user's mailbox: preview before saving, and the last check")
    p.add_argument("action", choices=["preview", "last", "done"])
    p.add_argument("file", nargs="?", help="preview: JSON list of invoices read from emails, or -")
    p.add_argument("--through", help="done: date of the newest email read (YYYY-MM-DD)")
    p.add_argument("--account", help="done: the mailbox address that was read")
    p.add_argument("--entered", type=int, default=0, help="done: how many invoices were saved")
    sub.add_parser("reminders", help="overdue customer invoices with a reminder email to send yourself")
    p = sub.add_parser("reminded"); p.add_argument("id", type=int); p.add_argument("--to", required=True)
    p = sub.add_parser("order", help="create a quote or purchase order"); p.add_argument("file", help="JSON, or -")
    p = sub.add_parser("orders"); p.add_argument("--all", action="store_true", help="include declined and closed")
    p = sub.add_parser("ordershow"); p.add_argument("id", type=int)
    p = sub.add_parser("orderstatus"); p.add_argument("id", type=int); p.add_argument("status", choices=ORDER_STATUSES)
    p.add_argument("--to", help="who it was sent to (with status sent)")
    p = sub.add_parser("orderrender"); p.add_argument("id", type=int)
    p = sub.add_parser("quoteinvoice", help="draft an invoice from a quote"); p.add_argument("id", type=int)
    p = sub.add_parser("statement"); p.add_argument("account", type=int, help="id of your bank account")
    p.add_argument("file", help="JSON, or -")
    p = sub.add_parser("txns"); p.add_argument("--all", action="store_true", help="include matched and ignored lines")
    p = sub.add_parser("match"); p.add_argument("txn", type=int); p.add_argument("invoice", type=int)
    p.add_argument("--amount", help="in the invoice's currency")
    p.add_argument("--line-amount", help="when the currencies differ: how much of the line pays it")
    p.add_argument("--rate", help="when the currencies differ: 1 of the invoice's currency in the line's, on the invoice date")
    p = sub.add_parser("ignore"); p.add_argument("txn", type=int)
    g = p.add_mutually_exclusive_group(required=True); g.add_argument("--note"); g.add_argument("--undo", action="store_true")
    p.add_argument("--account", help="ledger account for the line, e.g. bank fees (default 1900 Suspense)")
    sub.add_parser("accounts")
    p = sub.add_parser("account"); p.add_argument("code"); p.add_argument("changes", nargs="+", help="name=... type=...")
    p = sub.add_parser("journal"); p.add_argument("file", help="JSON, or -")
    p = sub.add_parser("journals"); p.add_argument("--all", action="store_true", help="include approved and rejected")
    # No journal approve command on purpose: a person approves journals, in the dashboard.
    p = sub.add_parser("ledger"); p.add_argument("--from", dest="start"); p.add_argument("--to", dest="end")
    p.add_argument("--account")
    p = sub.add_parser("taxreport"); p.add_argument("--from", dest="start", required=True)
    p.add_argument("--to", dest="end", required=True)
    p = sub.add_parser("vatreturn"); p.add_argument("--from", dest="start", required=True)
    p.add_argument("--to", dest="end", required=True)
    p = sub.add_parser("taxmatch"); p.add_argument("file", help="JSON, or -")
    p.add_argument("--from", dest="start", required=True); p.add_argument("--to", dest="end", required=True)
    p.add_argument("--source", default="GSTR-2B", help="name of the filing (default GSTR-2B)")
    p = sub.add_parser("report"); p.add_argument("which", choices=["trial", "pl", "bs"])
    p.add_argument("--from", dest="start"); p.add_argument("--to", dest="end")
    # No lock or unlock command on purpose: a person does that, in the dashboard's Settings.
    # No issue command on purpose: a person issues invoices, in the dashboard.
    # No approve/reject command on purpose: approval is the bookkeeper's job, in the dashboard.
    a = ap.parse_args(argv)
    db = db_path(a.db)

    conn = None
    try:
        if a.cmd == "query":
            if db.exists():
                connect(db).close()  # bring tables and views up to date with this version first
            conn = connect(db, readonly=True)
            out = [dict(r) for r in conn.execute(a.sql)]
        else:
            if a.cmd == "backup" and not db.exists():
                raise ValueError(f"no database at {db}")
            conn = connect(db)
            if a.cmd == "init":
                out = {"database": str(db.resolve()), "invoice_files": str(files_dir(db)),
                       "company": get_company(conn) or "not set up: ask the user for it, then run books.py company"}
            elif a.cmd == "ingest":
                data = json.loads(read_input(a.file))
                if not isinstance(data, list):
                    out = ingest(conn, data, a.actor)
                else:  # each invoice saved or refused on its own, so one bad one does not hide the rest
                    out = []
                    for d in data:
                        try:
                            out.append({"saved": ingest(conn, d, a.actor)})
                        except ValueError as e:
                            out.append({"error": str(e), "number": d.get("number") if isinstance(d, dict) else None})
                    if any("error" in o for o in out):
                        print(json.dumps(out, indent=2, default=str))
                        return 1
            elif a.cmd == "update":
                update_invoice(conn, a.id, parse_changes(a.changes), a.actor)
                out = set_status(conn, a.id, "needs_review", a.actor)  # any CLI edit needs a fresh human check
            elif a.cmd == "pay":
                out = add_payment(conn, a.id, a.amount, a.date, a.method, a.reference, a.actor)
            elif a.cmd == "backup":
                out = {"backup": str(backup(conn, db, a.folder))}
            elif a.cmd == "export":
                import transfer  # here, because it imports this file
                data, notes = transfer.export_zip(conn, a.start, a.end)
                path = Path(a.folder) / f"books-export-{datetime.datetime.now():%Y%m%d-%H%M%S}.zip"
                path.write_bytes(data)
                out = {"file": str(path), "not_included": notes}
            elif a.cmd == "import":
                import transfer
                out = transfer.import_file(conn, a.file, a.actor, a.kind, a.dates, a.check)
            elif a.cmd == "recurring":
                if a.action in ("add", "pause", "resume") and not a.arg:
                    raise ValueError(f"recurring {a.action}: give " + ("a JSON file, or -" if a.action == "add" else "an id"))
                if a.action == "add":
                    out = create_recurring(conn, json.loads(read_input(a.arg)), a.actor)
                elif a.action == "run":
                    out = run_recurring(conn, a.actor)
                elif a.action == "list":
                    out = list_recurring(conn)
                else:
                    out = pause_recurring(conn, int(a.arg), a.action == "pause", a.actor)
            elif a.cmd == "mailbox":
                if a.action == "preview":
                    out = mailbox_preview(conn, json.loads(read_input(a.file or "-")))
                elif a.action == "last":
                    out = mailbox_last(conn)
                else:
                    out = mailbox_done(conn, a.through, a.account, a.actor, a.entered)
            elif a.cmd == "reminders":
                out = list_reminders(conn)
            elif a.cmd == "reminded":
                out = mark_reminded(conn, a.id, a.to, a.actor)
            elif a.cmd == "summary":
                out = summary(conn)
            elif a.cmd == "company":
                out = set_company(conn, parse_changes(a.changes), a.actor) if a.changes else get_company(conn)
            elif a.cmd == "contacts":
                out = list_contacts(conn)
            elif a.cmd == "remember":
                if a.action == "list":
                    out = list_owner_rules(conn, a.contact)
                elif a.action == "add":
                    out = add_owner_rule(conn, a.value, a.contact, a.actor)
                elif not (a.value or "").isdigit():
                    raise ValueError("forget: give the rule id from: books.py remember list")
                else:
                    out = forget_owner_rule(conn, int(a.value), a.actor)
            elif a.cmd == "contact":
                if a.id == "new":
                    out = save_contact(conn, None, parse_changes(a.changes), a.actor)
                elif not a.id.isdigit():
                    raise ValueError("contact: give an id number or new")
                elif a.changes:
                    out = save_contact(conn, int(a.id), parse_changes(a.changes), a.actor)
                else:
                    out = get_contact(conn, int(a.id))
            elif a.cmd == "rules":
                if a.file:
                    out = set_rules(conn, a.country, json.loads(read_input(a.file)), a.actor)
                elif a.country:
                    out = get_rules(conn, a.country) or f"no rules saved for {a.country.upper()}"
                else:
                    out = list_rules(conn)
            elif a.cmd == "draft":
                out = create_draft(conn, json.loads(read_input(a.file)), a.actor)
            elif a.cmd == "draftlines":
                out = set_draft_lines(conn, a.id, json.loads(read_input(a.file)), a.actor)
            elif a.cmd == "order":
                out = create_order(conn, json.loads(read_input(a.file)), a.actor)
            elif a.cmd == "orders":
                out = list_orders(conn, open_only=not a.all)
            elif a.cmd == "ordershow":
                out = get_order(conn, a.id)
            elif a.cmd == "orderstatus":
                out = set_order_status(conn, a.id, a.status, a.actor, a.to)
            elif a.cmd == "orderrender":
                number = get_order(conn, a.id)["order"]["number"]
                path = files_dir(db) / (re.sub(r"[^A-Za-z0-9._-]", "_", number) + ".html")
                path.write_text(render_order(conn, a.id), encoding="utf-8")
                out = {"file": str(path)}
            elif a.cmd == "quoteinvoice":
                out = invoice_from_quote(conn, a.id, a.actor)
            elif a.cmd == "render":
                number = get_row(conn, a.id)["number"]
                path = files_dir(db) / (re.sub(r"[^A-Za-z0-9._-]", "_", number) + ".html")
                path.write_text(render_invoice(conn, a.id), encoding="utf-8")
                out = {"file": str(path)}
            elif a.cmd == "peppol":
                xml, notes = peppol_invoice(conn, a.id, a.buyer_reference, to_date(a.delivery_date, "--delivery-date"),
                                            a.zero_category)
                path = files_dir(db) / (re.sub(r"[^A-Za-z0-9._-]", "_", get_row(conn, a.id)["number"]) + ".xml")
                path.write_text(xml, encoding="utf-8")
                out = {"file": str(path), "notes": notes}
            elif a.cmd == "ublimport":
                src = Path(a.file)
                data = src.read_bytes()
                parsed = parse_ubl(data, src.name)
                dest = files_dir(db) / src.name
                if dest.exists() and dest.read_bytes() != data:
                    dest = dest.with_name(f"{dest.stem}-{datetime.datetime.now():%Y%m%d%H%M%S}{dest.suffix}")
                if not dest.exists():
                    dest.write_bytes(data)
                parsed["source_file"] = dest.name
                out = ingest(conn, parsed, a.actor)
            elif a.cmd == "show":
                out = show_invoice(conn, a.id)
            elif a.cmd == "einvoice":
                out = set_e_invoice(conn, a.id, parse_changes(a.changes), a.actor)
            elif a.cmd == "sent":
                out = mark_sent(conn, a.id, a.to, a.actor)
            elif a.cmd == "statement":
                out = import_statement(conn, a.account, json.loads(read_input(a.file)), a.actor)
            elif a.cmd == "txns":
                out = [{**t, "suggestions": suggest_matches(conn, t["id"], 3)} for t in list_txns(conn, not a.all)]
            elif a.cmd == "match":
                out = match_txn(conn, a.txn, a.invoice, a.amount, a.actor, a.line_amount, a.rate)
            elif a.cmd == "ignore":
                out = set_txn_ignored(conn, a.txn, None if a.undo else a.note, a.actor, a.account)
            elif a.cmd == "accounts":
                out = list_accounts(conn)
            elif a.cmd == "account":
                out = save_account(conn, a.code, parse_changes(a.changes), a.actor)
            elif a.cmd == "journal":
                out = create_journal(conn, json.loads(read_input(a.file)), a.actor)
            elif a.cmd == "journals":
                out = list_journals(conn, not a.all)
            elif a.cmd == "ledger":
                out = ledger_entries(conn, a.start, a.end, a.account)
            elif a.cmd == "taxreport":
                out = tax_report(conn, a.start, a.end)
            elif a.cmd == "vatreturn":
                out = vat_return(conn, a.start, a.end)
            elif a.cmd == "taxmatch":
                out = match_filings(conn, json.loads(read_input(a.file)), a.start, a.end, a.source, a.actor)
            elif a.cmd == "report":
                if a.which == "pl":
                    out = profit_loss(conn, a.start, a.end)
                elif a.start:
                    raise ValueError("--from: only for pl; trial balance and balance sheet are as of --to")
                else:
                    out = (trial_balance if a.which == "trial" else balance_sheet)(conn, a.end)
            elif a.cmd == "taxcheck":
                out = set_checks(conn, a.id, json.loads(read_input(a.file)), a.actor)
            elif a.cmd == "bank":
                if a.owner != "company" and not a.owner.isdigit():
                    raise ValueError("bank: owner is company or a contact id")
                owner = None if a.owner == "company" else int(a.owner)
                if a.action == "list":
                    out = list_bank_accounts(conn, owner)
                else:
                    out = add_bank_account(conn, owner, parse_changes(a.changes), a.actor)
    except (ValueError, LookupError, sqlite3.Error, json.JSONDecodeError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        if conn:
            conn.close()
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
