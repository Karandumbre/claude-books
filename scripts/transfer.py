"""Moving books in and out: CSV and Tally XML for an accountant, and CSV, QuickBooks or Tally files from another tool.

Imported invoices go through books.ingest like any other, so they wait in Review for a person.
"""
import csv
import datetime
import io
import json
import re
import sqlite3
import uuid
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal
from pathlib import Path

import books

MAX_BYTES = 50_000_000
INVOICE_COLS = ("kind", "party", "number", "doc_type", "original_number", "issue_date", "due_date", "currency", "subtotal",
                "tax", "total", "account", "place_of_supply", "tax_split", "reverse_charge", "tax_scenario", "notes")
LINE_COLS = ("kind", "party", "number", "description", "quantity", "unit_price", "amount", "tax_rate", "code", "unit")
PAYMENT_COLS = ("kind", "party", "number", "date", "amount", "method", "reference")
LEDGER_COLS = ("date", "source", "source_id", "memo", "account", "account_name", "type", "currency", "debit", "credit")

# Column names other tools use, first match wins. Ours come first. Compared as lowercase letters and digits.
ALIASES = {
    "name": "name, full name, customer, customer name, customer full name, vendor, vendor name, supplier, display name, company name",
    "role": "role", "email": "email, email address, main email", "country": "country, billing country",
    "tax_id": "tax id, gstin, gst number, vat number, vat no, tax number, tax reg no",
    "address": "address, billing address, bill address, street address, street", "city": "city, billing city",
    "state": "state, billing state", "zip": "zip, pincode, pin code, postcode, postal code, billing zip",
    "phone": "phone, mobile, phone number, phone numbers", "language": "language", "notes": "notes, note", "peppol_id": "peppol id", "payment_terms_days": "payment terms days", "currency": "currency",
    "kind": "kind", "doc_type": "doc type, transaction type, type", "original_number": "original number",
    "party": "party, customer, customer name, customer full name, vendor, vendor name, supplier, name, display name",
    "number": "number, invoice number, invoice no, bill number, bill no, num, no, ref no, doc number",
    "issue_date": "issue date, invoice date, bill date, transaction date, txn date, date", "due_date": "due date",
    "total": "total, total amount, invoice amount, original amount, amount", "subtotal": "subtotal",
    "open": "open balance, amount due, balance due, balance, outstanding", "tax": "tax, tax amount",
    "account": "account", "place_of_supply": "place of supply", "tax_split": "tax split",
    "reverse_charge": "reverse charge", "tax_scenario": "tax scenario",
}
CONTACT_COLS = (*books.CONTACT_FIELDS, "city", "state", "zip")
OPEN_INVOICE_COLS = (*INVOICE_COLS, "open")
DOC_TYPES = {"": "invoice", "invoice": "invoice", "bill": "invoice", "creditnote": "credit_note", "debitnote": "debit_note",
             "creditmemo": "credit_note", "vendorcredit": "credit_note"}


def squash(text):
    return re.sub(r"[\W_]", "", str(text or "")).lower()


# ---------- CSV ----------

RISKY = ("=", "+", "-", "@", "'", "\t", "\r")


def guard(text):
    """A spreadsheet runs a cell that starts like a formula, and this text comes from other people's invoices."""
    return f"'{text}" if text.startswith(RISKY) else text


def unguard(text):
    return text[1:] if text[:1] == "'" and text[1:].startswith(RISKY) else text


def money(cents, currency):
    return "" if cents is None else books.fmt(cents, currency)


def plain(n):
    return "" if n is None else f"{Decimal(str(n)).normalize():f}"


def to_csv(cols, rows):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(cols)
    for row in rows:
        w.writerow([guard(v) if isinstance(v, str) else v for v in row])
    return out.getvalue().encode("utf-8-sig")  # with the mark Excel needs to show Hindi and accents


def text_of(data):
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):  # how Tally writes its files
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("not UTF-8 text; save it as 'CSV UTF-8' and try again")


# ---------- export ----------

def export_zip(conn, start=None, end=None):
    """Everything an accountant needs, as one zip. Returns (bytes, notes). Only approved documents count."""
    _, _, start, end = books.period(start, end)
    lo, hi = start or "", end or "9999"
    company = books.get_company(conn)
    if not company:
        raise ValueError("set up the company profile first")
    invoices = conn.execute(
        """SELECT i.*, p.name AS party, o.number AS original_number FROM invoices i JOIN parties p ON p.id = i.party_id
           LEFT JOIN invoices o ON o.id = i.original_id
           WHERE i.status = 'approved' AND i.issue_date BETWEEN ? AND ? ORDER BY i.issue_date, i.id""", (lo, hi)).fetchall()
    payments = conn.execute(
        """SELECT i.kind, p.name, i.number, m.paid_on, m.amount_cents, m.method, m.reference, i.currency
           FROM payments m JOIN invoices i ON i.id = m.invoice_id JOIN parties p ON p.id = i.party_id
           WHERE i.status = 'approved' AND m.paid_on BETWEEN ? AND ? ORDER BY m.paid_on, m.id""", (lo, hi)).fetchall()
    ledger = books.ledger_entries(conn, start, end)
    lines = {}
    for r in conn.execute("SELECT * FROM line_items ORDER BY id"):
        lines.setdefault(r["invoice_id"], []).append(r)
    files = {
        "accounts.csv": to_csv(("code", "name", "type"), [(a["code"], a["name"], a["type"]) for a in books.list_accounts(conn)]),
        "contacts.csv": to_csv(books.CONTACT_FIELDS, conn.execute(
            f"SELECT {', '.join(books.CONTACT_FIELDS)} FROM parties ORDER BY id")),
        "invoices.csv": to_csv(INVOICE_COLS, [(
            i["kind"], i["party"], i["number"], i["doc_type"], i["original_number"], i["issue_date"], i["due_date"],
            i["currency"], *(Decimal(money(i[f"{c}_cents"], i["currency"])) for c in ("subtotal", "tax", "total")), i["account_code"],
            i["place_of_supply"], ", ".join(f"{p['name']} {plain(p['share'])}" for p in json.loads(i["tax_split"] or "[]")),
            i["reverse_charge"], i["tax_scenario"], i["notes"]) for i in invoices]),
        "invoice_lines.csv": to_csv(LINE_COLS, [(
            i["kind"], i["party"], i["number"], l["description"], plain(l["quantity"]) and Decimal(plain(l["quantity"])),
            "" if l["unit_price_cents"] is None else Decimal(money(l["unit_price_cents"], i["currency"])),
            Decimal(money(l["amount_cents"], i["currency"])), plain(l["tax_rate"]), l["item_code"], l["unit"])
            for i in invoices for l in lines.get(i["id"], [])]),
        "payments.csv": to_csv(PAYMENT_COLS, [(*p[:4], money(p[4], p["currency"]), *p[5:7]) for p in payments]),
        "ledger.csv": to_csv(LEDGER_COLS, [(
            e["entry_date"], e["source"], e["source_id"], e["memo"], e["account_code"], e["account_name"], e["account_type"],
            e["currency"], money(max(e["amount_cents"], 0), e["currency"]), money(max(-e["amount_cents"], 0), e["currency"])) for e in ledger]),
    }
    masters, vouchers, notes = tally_files(conn, company, ledger, lines)
    files["tally-1-masters.xml"], files["tally-2-vouchers.xml"] = masters, vouchers
    waiting = conn.execute("""SELECT COUNT(*) FROM invoices WHERE status = 'needs_review' AND issue_state IS NULL
                              AND issue_date BETWEEN ? AND ?""", (lo, hi)).fetchone()[0]
    if waiting:
        notes.append(f"{waiting} document(s) still in Review are left out.")
    if start:
        notes.append(f"Opening balances from before {start} are left out.")
    files["READ-ME.txt"] = README.format(name=company["legal_name"], start=start or "the beginning", end=end or "today",
                                         notes="".join(f"- {n}\n" for n in notes) or "- Nothing.\n").encode("utf-8-sig")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out.getvalue(), notes


README = """Books of {name}, from {start} up to {end}.

accounts, contacts, invoices, invoice_lines, payments: one CSV table each. Only approved documents are in them.
ledger.csv: the full double-entry ledger, with bank fees and journal entries too.
Text that starts like a spreadsheet formula has a ' in front of it, so that it cannot run.

TallyPrime: make a backup first. Import tally-1-masters.xml under Import > Masters, then tally-2-vouchers.xml under
Import > Transactions. Import each period once, and check the trial balance against ledger.csv afterwards.
GST details on ledgers and stock items are not filled in.

Not included:
{notes}- Bank account details, attached files, tax checks, IRN and QR codes. A backup has those.
"""


# ---------- Tally XML, out ----------

TALLY_GROUPS = {"1000": "Cash-in-Hand", "1100": "Sundry Debtors", "1200": "Duties & Taxes", "1900": "Suspense A/c",
                "2000": "Sundry Creditors", "2100": "Duties & Taxes", "4000": "Sales Accounts", "5000": "Purchase Accounts"}
TALLY_TYPES = {"asset": "Current Assets", "liability": "Current Liabilities", "equity": "Capital Account",
               "income": "Indirect Incomes", "expense": "Indirect Expenses"}


def el(parent, tag, text=None, **attrs):
    e = ET.SubElement(parent, tag, attrs)
    if text is not None:
        e.text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]", "", str(text))  # not allowed in XML
    return e


def envelope(report):
    root = ET.Element("ENVELOPE")
    el(el(root, "HEADER"), "TALLYREQUEST", "Import Data")
    data = el(el(root, "BODY"), "IMPORTDATA")
    el(el(data, "REQUESTDESC"), "REPORTNAME", report)
    return root, el(data, "REQUESTDATA")


def tally_files(conn, company, ledger, lines):
    """One voucher per balanced group of ledger entries, so Tally gets exactly what our own reports show."""
    base, notes = company["base_currency"], []
    skipped = {(e["source"], e["source_id"]) for e in ledger if e["currency"] != base}
    if skipped:  # shortcut: only paid invoices have a rate, so no foreign vouchers; add them when every invoice has one
        notes.append(f"tally-2-vouchers.xml has {base} only: {len(skipped)} entries in other currencies are in ledger.csv.")
    groups = {}
    for e in ledger:
        if e["currency"] == base:
            groups.setdefault((e["source"], e["source_id"]), []).append(e)

    masters, mdata = envelope("All Masters")
    vouchers, vdata = envelope("Vouchers")
    taken, names = {"cash"}, {}  # Tally has a Cash ledger of its own; names are unique there, whatever the case

    def name_of(key, name, group, party=None):
        if key not in names:
            name, n = " ".join(str(name).split()), 2
            unique = name
            while unique.lower() in taken:
                unique, n = f"{name} ({n})", n + 1
            taken.add(unique.lower())
            names[key] = unique
            ledger_el = el(el(mdata, "TALLYMESSAGE"), "LEDGER", NAME=unique, ACTION="Create")
            el(el(ledger_el, "NAME.LIST"), "NAME", unique)
            el(ledger_el, "PARENT", group)
            if party:
                el(ledger_el, "ISBILLWISEON", "Yes")
                if party["address"]:
                    box = el(ledger_el, "ADDRESS.LIST")
                    for part in party["address"].splitlines():
                        el(box, "ADDRESS", part)
                for tag, value in (("EMAIL", party["email"]), ("LEDGERMOBILE", party["phone"]), ("PARTYGSTIN", party["tax_id"])):
                    if value:
                        el(ledger_el, tag, value)
        return names[key]

    parties = {p["id"]: p for p in conn.execute("SELECT * FROM parties ORDER BY id")}

    def party_name(pid):
        p = parties[pid]
        return name_of(("party", pid), p["name"], "Sundry Debtors" if p["role"] == "customer" else "Sundry Creditors", p)

    def account_name(e):
        code = e["account_code"]
        group = "Bank Accounts" if code.startswith("BANK-") else TALLY_GROUPS.get(code) or TALLY_TYPES[e["account_type"]]
        return name_of(code, e["account_name"], group)

    for pid in parties:  # every contact, also the ones without a voucher in this period
        party_name(pid)
    for (source, sid), rows in groups.items():
        inv = None
        if source in ("invoice", "payment"):
            inv = conn.execute(
                """SELECT i.*, o.number AS original_number FROM invoices i LEFT JOIN invoices o ON o.id = i.original_id WHERE i.id = """
                + ("?" if source == "invoice" else "(SELECT invoice_id FROM payments WHERE id = ?)"), (sid,)).fetchone()
        sale = inv and inv["kind"] == "receivable"
        if source == "invoice":
            kind = {"credit_note": "Credit Note" if sale else "Debit Note", "debit_note": "Debit Note" if sale else "Purchase",
                    "invoice": "Sales" if sale else "Purchase"}[inv["doc_type"]]
        elif source == "journal":
            kind = "Journal"
        else:
            # None when the bank line was in another currency: here only the invoice's side is in ours
            cash = next((e for e in rows if e["account_code"] == "1000" or e["account_code"].startswith("BANK-")), None)
            kind = "Journal" if not cash else "Receipt" if cash["amount_cents"] > 0 else "Payment"

        entries = []  # (ledger name, cents, bill reference)
        for e in rows:
            code, cents = e["account_code"], e["amount_cents"]
            if inv and code in ("1100", "2000"):
                new = source == "invoice" and not inv["original_number"]
                bill = ("New Ref", inv["number"]) if new else ("Agst Ref", inv["original_number"] or inv["number"])
                if source == "invoice" and inv["doc_type"] == "debit_note":
                    bill = ("New Ref", inv["number"])  # owed on its own
                entries.insert(0, (party_name(inv["party_id"]), cents, bill))
            elif source == "invoice" and code in ("1200", "2100") and inv["tax_split"]:
                parts = {}
                for rate in books.doc_tax(inv, [(None, l["quantity"], l["unit_price_cents"], l["amount_cents"], l["tax_rate"])
                                                for l in lines.get(sid, [])]):
                    for part, c in rate["parts"].items():
                        parts[part] = parts.get(part, 0) + c
                sign = 1 if cents > 0 else -1
                if sum(parts.values()) != abs(cents):  # the total on the document always wins
                    parts = dict(books.split_amount(abs(cents), json.loads(inv["tax_split"])))
                side = "Output" if code == "2100" else "Input"
                entries += [(name_of((code, part), f"{side} {part}", "Duties & Taxes"), sign * c, None)
                            for part, c in parts.items() if c]
            else:
                entries.append((account_name(e), cents, None))

        v = el(el(vdata, "TALLYMESSAGE"), "VOUCHER", VCHTYPE=kind, ACTION="Create", OBJVIEW="Accounting Voucher View",
               REMOTEID=str(uuid.uuid5(uuid.NAMESPACE_URL, f"claude-books/{company['legal_name']}/{source}/{sid}")))
        el(v, "DATE", rows[0]["entry_date"].replace("-", ""))
        el(v, "VOUCHERTYPENAME", kind)
        if source == "invoice":
            if sale:
                el(v, "VOUCHERNUMBER", inv["number"])
            el(v, "REFERENCE", inv["number"])
        if inv:
            el(v, "PARTYLEDGERNAME", party_name(inv["party_id"]))
        el(v, "PERSISTEDVIEW", "Accounting Voucher View")  # without it Tally says "No Entries in Voucher"
        el(v, "ISINVOICE", "No")
        el(v, "NARRATION", rows[0]["memo"])
        for name, cents, bill in entries:
            line = el(v, "ALLLEDGERENTRIES.LIST")
            el(line, "LEDGERNAME", name)
            el(line, "ISDEEMEDPOSITIVE", "Yes" if cents > 0 else "No")
            el(line, "AMOUNT", money(-cents, base))  # Tally writes debits as negative
            if bill:
                box = el(line, "BILLALLOCATIONS.LIST")
                el(box, "NAME", bill[1])
                el(box, "BILLTYPE", bill[0])
                el(box, "AMOUNT", money(-cents, base))
    return (*(ET.tostring(x, encoding="utf-16", xml_declaration=True) for x in (masters, vouchers)), notes)


# ---------- import ----------

def parse_amount(value, field, currency):
    """Like to_cents, but takes the separators and signs other tools print: 1,23,456.00 and (50.00)."""
    s = re.sub(r"\s", "", str(value or ""))
    if m := re.fullmatch(r"\((.+)\)", s):
        s = "-" + m[1]
    if re.fullmatch(r"-?\d{1,3}(,\d{2,3})*,\d{3}(\.\d{1,3})?", s):
        s = s.replace(",", "")
    cents = books.to_cents(s, field, currency)
    return None if cents is None else Decimal(cents) / books.units(currency)


def parse_day(value, field, order):
    s = str(value or "").strip()
    if not s or re.match(r"\d{4}-", s):
        return books.to_date(s, field)
    for form in ("%Y%m%d", "%d-%b-%Y", "%d-%b-%y", "%d %b %Y", "%b %d, %Y"):
        try:
            return datetime.datetime.strptime(s, form).date().isoformat()
        except ValueError:
            pass
    m = re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2})", s)
    if not m:
        raise ValueError(f"{field}: not a date: {value!r}")
    if not order:
        raise ValueError(f"{field}: {value!r} can be read two ways; say --dates dmy (day first) or --dates mdy (month first)")
    a, b, year = int(m[1]), int(m[2]), int(m[3])
    d, mo = (a, b) if order == "dmy" else (b, a)
    try:
        return datetime.date(year + 2000 if year < 100 else year, mo, d).isoformat()
    except ValueError:
        raise ValueError(f"{field}: not a date when read as {order}: {value!r}")


def read_table(data, fields):
    """(row number, {field: text}, the group it is under) for each row, and the columns that were not understood.
    Finds the header below a report's title lines, as in QuickBooks, where each customer's rows follow their name."""
    rows = list(csv.reader(io.StringIO(text_of(data), newline="")))
    wanted = {f: [squash(a) for a in ALIASES[f].split(",")] for f in fields}
    best = {}
    for at, row in enumerate(rows[:15]):
        head = [squash(c) for c in row]
        found = {f: next(head.index(a) for a in names if a in head) for f, names in wanted.items() if set(names) & set(head)}
        if len(found) > len(best):
            best, start = found, at
    if not best:
        return [], []
    unread = [c.strip() for i, c in enumerate(rows[start]) if c.strip() and i not in best.values()]
    out, group = [], None
    for n, row in enumerate(rows[start + 1:], start + 2):
        cells = [c.strip() for c in row]
        filled = [c for c in cells if c]
        if not filled or re.match(r"total\b", cells[0], re.I):
            continue
        if len(filled) == 1 and cells[0] and len(best) > 1:
            group = cells[0]
        out.append((n, {f: unguard(cells[i]) if i < len(cells) else "" for f, i in best.items()}, group))
    return out, unread


class Import:
    """One import: what was added, and every row that was not, with the reason."""

    def __init__(self, conn, actor, kind=None, dates=None):
        self.conn, self.actor, self.kind, self.dates = conn, actor, kind, dates
        self.base = (books.get_company(conn) or {}).get("base_currency")
        self.added = {"accounts": 0, "contacts": 0, "invoices": 0, "payments": 0}
        self.updated, self.problems, self.ignored = 0, [], []

    def row(self, where, fn):
        try:
            fn()
        except (ValueError, LookupError) as e:
            self.problems.append(f"{where}: {e}")

    def account(self, r):
        old = self.conn.execute("SELECT name, type FROM chart WHERE code = ?", (r["code"],)).fetchone()
        if not old and not r["code"].startswith("BANK-"):
            books.save_account(self.conn, r["code"], {"name": r["name"], "type": r["type"]}, self.actor)
            self.added["accounts"] += 1

    def contact(self, r):
        r = {k: v for k, v in r.items() if v}
        place = [r.pop(k, "") for k in ("city", "state", "zip")]
        if r.get("address") and any(place):
            r["address"] += ", " + ", ".join(p for p in place if p)
        if "role" not in r:
            if not self.kind:
                raise ValueError("say --kind receivable (customers) or --kind payable (vendors)")
            r["role"] = "customer" if self.kind == "receivable" else "vendor"
        if len(r.get("country", "")) > 2:
            r["notes"] = "\n".join(x for x in (r.get("notes"), f"Country: {r.pop('country')}") if x)  # we store a 2-letter code
        try:
            books.clean_field("phone", r.get("phone"))
        except ValueError:  # no country code; a person can add it
            r["notes"] = "\n".join(x for x in (r.get("notes"), f"Phone: {r.pop('phone')}") if x)
        tax_id = books.norm_tax_id(r.get("tax_id"))
        old = (tax_id and self.conn.execute("SELECT * FROM parties WHERE tax_id = ?", (tax_id,)).fetchone()) or \
            self.conn.execute("SELECT * FROM parties WHERE name = ?", (r.get("name"),)).fetchone()
        if not old:
            books.save_contact(self.conn, None, r, self.actor)
            self.added["contacts"] += 1
            return
        fill = {k: v for k, v in r.items() if k != "role" and not old[k]}  # never over what a person entered
        if old["role"] not in (r["role"], "both"):
            fill["role"] = "both"
        if fill:
            books.save_contact(self.conn, old["id"], fill, self.actor)
            self.updated += 1

    def invoice(self, r, group=None, lines=(), payments=()):
        r = {k: v for k, v in r.items() if v}
        kind, party = r.get("kind") or self.kind, r.get("party") or group
        if not kind:
            raise ValueError("say --kind receivable (your customers owe you) or --kind payable (you owe vendors)")
        doc = DOC_TYPES.get(squash(r.get("doc_type")))
        if not doc:
            raise ValueError(f"a {r['doc_type']} is not an invoice, bill or credit note")
        currency = books.to_currency(r.get("currency") or self.base)
        total, left = (parse_amount(r.get(k), k, currency) for k in ("total", "open"))
        if left is not None and total is None:
            total = left
        if doc == "credit_note" and total is not None and total < 0:  # other tools print credits below zero, we do not
            total, left = -total, None if left is None else -left
        if left == 0:
            raise ValueError("nothing is open on it")
        if left is not None and not 0 < left <= total:
            raise ValueError(f"open balance {left} does not fit the total {total}")
        data = {k: r.get(k) for k in ("number", "original_number", "currency", "account", "place_of_supply", "tax_split",
                                      "reverse_charge", "tax_scenario", "notes")}
        data.update(kind=kind, party=party, doc_type=doc, total=total, lines=[
            {**l, **{k: parse_amount(l[k], k, currency) for k in ("unit_price", "amount")}} for l in lines])
        for k in ("issue_date", "due_date"):
            data[k] = parse_day(r.get(k), k, self.dates)
        for k in ("subtotal", "tax"):
            data[k] = parse_amount(r.get(k), k, currency)
        inv = books.ingest(self.conn, data, self.actor)
        self.added["invoices"] += 1
        if left is not None and left < total:
            payments = [{"amount": total - left, "date": inv["issue_date"], "method": "paid before import", "reference": None}]
        for p in payments:
            def pay(p=p):
                books.add_payment(self.conn, inv["id"], p["amount"], parse_day(p["date"], "date", self.dates), p["method"],
                                  p["reference"], self.actor)
                self.added["payments"] += 1
            self.row(f"payment on {inv['number']}", pay)

    def own_zip(self, data):
        """A zip made by export_zip."""
        tables = {}
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name, cols in (("accounts", None), ("contacts", ("name", "role")), ("invoices", INVOICE_COLS),
                               ("invoice_lines", LINE_COLS), ("payments", PAYMENT_COLS)):
                try:
                    info = z.getinfo(f"{name}.csv")
                except KeyError:
                    raise ValueError(f"no {name}.csv in it; give a zip made by the export, or one CSV or XML file")
                if info.file_size > MAX_BYTES:
                    raise ValueError(f"{name}.csv is too large")
                rows = csv.DictReader(io.StringIO(text_of(z.read(info)), newline=""))
                tables[name] = [{k: unguard(v or "") for k, v in row.items() if k} for row in rows]
                if cols and rows.fieldnames and set(cols) - set(rows.fieldnames):
                    raise ValueError(f"{name}.csv: missing {', '.join(sorted(set(cols) - set(rows.fieldnames)))}")
        key = lambda r: (r["kind"], r["party"].lower(), r["number"])
        lines, payments = {}, {}
        for into, name in ((lines, "invoice_lines"), (payments, "payments")):
            for r in tables[name]:
                into.setdefault(key(r), []).append(r)
        for what, fn in (("accounts", self.account), ("contacts", self.contact)):
            for n, r in enumerate(tables[what], 2):
                self.row(f"{what}.csv row {n}", lambda: fn(r))
        # Notes last, so the invoice a note corrects is there already.
        for n, r in sorted(enumerate(tables["invoices"], 2), key=lambda x: x[1]["doc_type"] != "invoice"):
            self.row(f"invoices.csv row {n} ({r['number']})",
                     lambda: self.invoice(r, None, lines.get(key(r), ()), payments.pop(key(r), ())))
        for k, left in payments.items():
            self.problems.append(f"payments.csv: {len(left)} payment(s) for {k[2]}, which is not in invoices.csv")

    def table(self, data):
        rows, unread = read_table(data, OPEN_INVOICE_COLS)
        if rows and "number" in rows[0][1] and ("total" in rows[0][1] or "open" in rows[0][1]):
            for n, r, group in rows:
                if r["number"] or r.get("total") or r.get("open"):  # anything else is a heading
                    self.row(f"row {n} ({r['number'] or 'no number'})", lambda: self.invoice(r, group))
        else:
            rows, unread = read_table(data, CONTACT_COLS)
            if not rows or "name" not in rows[0][1]:
                raise ValueError("no contacts or invoices found: it needs a header row with a name column, or with a number "
                                 "and a total or open balance column")
            for n, r, _ in rows:
                self.row(f"row {n} ({r['name']})", lambda: self.contact(r))
        self.ignored += unread

    def tally(self, data):
        """Contacts from a Masters export, or open bills from a Bills Receivable or Bills Payable export."""
        text = text_of(data)
        if "<!DOCTYPE" in text[:2000] or "<!ENTITY" in text:
            raise ValueError("not a Tally file (it has a DOCTYPE)")
        text = re.sub(r"^\s*<\?xml.*?\?>", "", text)
        text = re.sub(r"&#(?:[0-8]|1[124-9]|2\d|3[01]);|[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)  # Tally writes these; XML forbids them
        text = re.sub(r"<(/?)\w+:", r"<\1", text)  # UDF: fields without a namespace
        try:
            root = ET.fromstring(text)
        except ET.ParseError as e:
            raise ValueError(f"not valid XML: {e}")
        groups = {g.get("NAME") or g.findtext("NAME") or "": (g.findtext("PARENT") or "").strip() for g in root.iter("GROUP")}

        def side(group):  # "Delhi customers" may sit under "Sundry Debtors"
            for _ in range(20):
                if group in ("Sundry Debtors", "Sundry Creditors"):
                    return "customer" if group == "Sundry Debtors" else "vendor"
                group = groups.get(group, "")
            return None

        found = False
        for led in root.iter("LEDGER"):
            role = side((led.findtext("PARENT") or "").strip())
            if not role:
                continue
            found = True
            name = led.get("NAME") or led.findtext("NAME.LIST/NAME") or led.findtext("NAME") or ""
            every = lambda *tags: list(dict.fromkeys(e.text.strip() for t in tags for e in led.iter(t) if (e.text or "").strip()))
            last = lambda *tags: (every(*tags) or [""])[-1]
            days = re.match(r"(\d+)\s*Days?\b", last("BILLCREDITPERIOD"), re.I)
            country = last("COUNTRYNAME", "COUNTRYOFRESIDENCE")
            self.row(f"ledger {name}", lambda: self.contact({
                "name": name.strip(), "role": role, "email": last("EMAIL"), "phone": last("LEDGERMOBILE", "LEDGERPHONE"), "tax_id": last("PARTYGSTIN", "GSTIN"),
                "address": "\n".join([*every("ADDRESS"), *(x for x in (last("LEDSTATENAME"), last("PINCODE")) if x)]),
                "country": "IN" if country == "India" else country, "payment_terms_days": days[1] if days else ""}))
        bills = []
        for e in root.iter():
            if e.tag == "BILLFIXED":
                bills.append({})
            elif bills and e.tag.startswith("BILL") and (e.text or "").strip():
                bills[-1][e.tag] = e.text.strip()
        for b in bills:
            self.row(f"bill {b.get('BILLREF', '(no reference)')}", lambda: self.tally_bill(b))
        if not found and not bills:
            raise ValueError("no customers, vendors or open bills in it. In Tally, export Masters, or the Bills Receivable "
                             "or Bills Payable report, as XML")

    def tally_bill(self, b):
        if not self.kind:
            raise ValueError("say --kind receivable (Bills Receivable) or --kind payable (Bills Payable)")
        amount = parse_amount(b.get("BILLCL"), "BILLCL", self.base)
        if amount is None:
            raise ValueError("no closing balance (BILLCL)")
        owed = -amount if self.kind == "receivable" else amount  # Tally writes debits as negative
        if owed < 0:
            raise ValueError(f"{-owed} the other way round: an advance or a credit note. Enter it yourself")
        self.invoice({"party": b.get("BILLPARTY"), "number": b.get("BILLREF"), "issue_date": b.get("BILLDATE"),
                      "due_date": b.get("BILLDUE"), "open": str(owed)})


def import_file(conn, path, actor="claude", kind=None, dates=None, check=False):
    """Import contacts and invoices from a file. With check, try it on a copy and save nothing."""
    path = Path(path)
    data = path.read_bytes()
    if len(data) > MAX_BYTES:
        raise ValueError("the file is too large")
    if check:
        copy = sqlite3.connect(":memory:")
        copy.row_factory = conn.row_factory
        conn.backup(copy)
        conn = copy
    job = Import(conn, actor, kind, dates)
    if zipfile.is_zipfile(path):
        job.own_zip(data)
    elif text_of(data).lstrip()[:1] == "<":
        job.tally(data)
    else:
        job.table(data)
    with conn:
        books.log(conn, books.to_actor(actor), None, "file imported", {"file": path.name, **job.added})
    if check:
        conn.close()
    return {"checked_only": check, "added": job.added, "contacts_filled_in": job.updated, "not_imported": job.problems,
            "columns_not_used": job.ignored}
