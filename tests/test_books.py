import base64
import contextlib
import datetime
import hashlib
import io
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import books  # noqa: E402
import dashboard  # noqa: E402
import qr  # noqa: E402

def cli(argv):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return books.main(argv)


EXAMPLE = json.loads((ROOT / "examples" / "sample-invoice.json").read_text(encoding="utf-8"))
SAMPLE = {**EXAMPLE, "seller": {k: v for k, v in EXAMPLE["seller"].items() if k != "bank"}}  # bank tested separately
NL_RULES = {"tax_name": "VAT (btw)", "rates": [{"rate": 21}, {"rate": 9}, {"rate": 0}],
            "invoice_must_show": ["number", "date"], "sources": ["https://www.belastingdienst.nl/"]}
IBAN_A, IBAN_B = "GB82 WEST 1234 5698 7654 32", "DE89 3704 0044 0532 0130 00"
COMPANY = {"legal_name": "Tulip Trading B.V.", "other_names": "Tulip Trading;Tulip BV",
           "tax_id": "NL852143567B01", "country": "NL", "base_currency": "EUR"}


def pin_day_added(conn, day="2026-12-01"):
    """The sample documents have fixed dates; without this they would be flagged as old from late 2027."""
    conn.execute(f"""CREATE TRIGGER pin_day AFTER INSERT ON invoices BEGIN
                     UPDATE invoices SET created_at = '{day} 12:00:00' WHERE id = NEW.id; END""")


class BooksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "books.db"
        self.conn = books.connect(self.db)
        books.set_company(self.conn, COMPANY, "Karan")
        books.set_rules(self.conn, "NL", NL_RULES, "claude")
        pin_day_added(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_owner_rules_carry_over(self):
        vendor = books.ingest(self.conn, SAMPLE)["party_id"]
        books.add_owner_rule(self.conn, "always office supplies, account 6100", vendor, "claude")
        books.add_owner_rule(self.conn, "phone bills: 50% personal", None, "claude")
        self.conn.close(); self.conn = books.connect(self.db)  # a new chat: only the file carries over
        rules = books.list_owner_rules(self.conn, vendor)
        self.assertEqual([r["rule"] for r in rules], ["always office supplies, account 6100", "phone bills: 50% personal"])
        self.assertEqual(books.get_contact(self.conn, vendor)["owner_rules"], rules)
        other = books.save_contact(self.conn, None, {"name": "Other BV"}, "claude")["contact"]["id"]
        self.assertEqual([r["rule"] for r in books.list_owner_rules(self.conn, other)], ["phone bills: 50% personal"])
        with self.assertRaises(LookupError):
            books.add_owner_rule(self.conn, "x", 999, "claude")
        with self.assertRaises(ValueError):
            books.add_owner_rule(self.conn, "  ", vendor, "claude")
        self.assertEqual(cli(["--db", str(self.db), "remember", "forget", str(rules[0]["id"])]), 0)
        self.assertEqual(len(books.list_owner_rules(self.conn)), 1)
        actions = [r[0] for r in self.conn.execute("SELECT action FROM audit_log WHERE action LIKE 'rule %' ORDER BY id")]
        self.assertEqual(actions, ["rule saved", "rule saved", "rule removed"])

    def test_ingest_clean_invoice(self):
        row = books.ingest(self.conn, SAMPLE)
        self.assertEqual(row["status"], "needs_review")
        self.assertEqual(row["total_cents"], 141600)
        self.assertEqual(row["flags"], "")
        self.assertEqual(len(books.get_invoice(self.conn, row["id"])["lines"]), 2)

    def test_bad_arithmetic_is_flagged_not_blocked(self):
        row = books.ingest(self.conn, {**SAMPLE, "total": "1500.00"})
        self.assertIn("subtotal + tax does not equal total", row["flags"])
        lines = [{"description": "x", "quantity": "3", "unit_price": "10", "amount": "31"}]
        row = books.ingest(self.conn, {**SAMPLE, "number": "2", "subtotal": "31", "tax": "0", "total": "31", "lines": lines})
        self.assertEqual(row["flags"], "a line amount is not quantity x unit price")

    def test_missing_fields_listed_together(self):
        with self.assertRaises(ValueError) as e:
            books.ingest(self.conn, {"kind": "bill", "total": "$10", "issue_date": "28/11/2026"})
        msg = str(e.exception)
        for part in ("kind", "number", "issue_date", "total"):
            self.assertIn(part, msg)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0], 0)

    def test_bad_input_gives_an_error_not_a_crash(self):
        line = {"description": "x", "quantity": "1", "unit_price": "1"}
        for data, message in ((["oops"], "expected a JSON object"), ({**SAMPLE, "lines": ["oops"]}, r"lines\[1\]: must be an object"),
                              ({**SAMPLE, "lines": {"a": 1}}, "lines: must be a list"), ({**SAMPLE, "seller": "Acme"}, "seller: must be"),
                              ({**SAMPLE, "lines": [{**line, "quantity": "Infinity"}]}, "quantity: not a number"),
                              ({**SAMPLE, "lines": [{**line, "quantity": "NaN"}]}, "quantity: not a number"),
                              ({**SAMPLE, "lines": [{**line, "quantity": "1e30"}]}, "amount: too large"),
                              ({**SAMPLE, "total": "1e30"}, "total: too large")):
            with self.assertRaisesRegex(ValueError, message):
                books.ingest(self.conn, data)
        with self.assertRaisesRegex(ValueError, "amount: too large"):
            books.price_lines([{**line, "quantity": "1e30"}], "EUR")
        f, out = Path(self.tmp.name) / "list.json", io.StringIO()
        f.write_text(json.dumps([SAMPLE, "oops"]))
        with contextlib.redirect_stdout(out):
            self.assertEqual(books.main(["--db", str(self.db), "ingest", str(f)]), 1)
        saved, refused = json.loads(out.getvalue())  # the good one is saved and reported
        self.assertEqual((saved["saved"]["number"], refused["number"]), (SAMPLE["number"], None))

    def test_line_amounts_round_half_up_like_our_own_invoices(self):
        line = {"description": "x", "quantity": "0.5", "unit_price": "0.25"}
        row = books.ingest(self.conn, {**SAMPLE, "lines": [line]})
        self.assertEqual(books.get_invoice(self.conn, row["id"])["lines"][0]["amount_cents"], 13)
        self.assertEqual(books.price_lines([line], "EUR")[0][3], 13)

    def test_duplicate_refused_case_insensitive_party(self):
        books.ingest(self.conn, SAMPLE)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            books.ingest(self.conn, {**SAMPLE, "seller": {"name": "ACME SUPPLIES LTD"}})

    def test_same_bill_spelled_differently_is_flagged(self):
        acme = lambda name, **kw: books.ingest(self.conn, {**SAMPLE, "seller": {"name": name}, **kw})
        first = books.ingest(self.conn, SAMPLE)
        self.assertEqual(first["flags"], "")
        flag = f"WARN possible duplicate: looks like {first['number']} from {first['party']} of 2026-11-28 (id {first['id']})"
        self.assertIn(flag, acme("Acme Supplies")["flags"])  # part of the name
        self.assertIn(flag, acme("Akme Suplies", number=SAMPLE["number"].lower().replace("-", " "))["flags"])  # same date
        other = acme("Zeta GmbH", issue_date="2026-11-02")  # two vendors can use one number
        self.assertNotIn("duplicate", other["flags"])
        self.assertNotIn("duplicate", acme("Zeta Holding", number="other")["flags"])
        books.update_invoice(self.conn, other["id"], {"issue_date": "2026-11-28"}, "Priya")  # corrected into a match
        books.set_checks(self.conn, other["id"], {"checks": []}, "claude")  # a tax check keeps the warning
        self.assertIn(flag, books.get_row(self.conn, other["id"])["flags"])
        books.update_invoice(self.conn, other["id"], {"total": "7"}, "Priya")
        self.assertNotIn("duplicate", books.get_row(self.conn, other["id"])["flags"])

    def test_two_slips_of_the_same_price_are_not_duplicates(self):
        slip = {"receipt": True, "issue_date": "2026-11-28", "total": "5"}
        books.ingest(self.conn, {**slip, "seller": {"name": "City Taxi"}})
        self.assertEqual(books.ingest(self.conn, {**slip, "seller": {"name": "Corner Cafe"}})["flags"], "")
        self.assertIn("possible duplicate", books.ingest(self.conn, {**slip, "seller": {"name": "City Taxi Ltd"}})["flags"])

    def test_misread_year_is_flagged_until_approved(self):
        for n, (day, flag) in enumerate((("2062-11-05", "in the future"), ("2025-11-05", "more than a year ago"),
                                         ("2026-12-20", ""), ("2025-12-20", ""))):
            row = books.ingest(self.conn, {**SAMPLE, "number": f"d{n}", "issue_date": day, "due_date": None})
            self.assertIn(flag, row["flags"]) if flag else self.assertEqual(row["flags"], "")
            books.set_status(self.conn, row["id"], "approved", "Priya")  # a person has looked at it
            self.assertEqual(books.get_row(self.conn, row["id"])["flags"], "")

    def test_text_is_utf8_whatever_the_system_default_is(self):
        # Windows often has a default that cannot hold Hindi or the rupee sign. Python can turn every use of the
        # default into an error, so this catches it on any system.
        run = lambda *args, **kw: subprocess.run(
            [sys.executable, "-X", "warn_default_encoding", "-W", "error::EncodingWarning",
             str(ROOT / "scripts" / "books.py"), "--db", str(self.db), *args], capture_output=True, check=True, **kw).stdout
        draft = {"customer": {"name": "\u0906\u0936\u093e Stores"}, "notes": "\u20b9", "lines": [{"description": "x", "unit_price": 1}]}
        raw = json.dumps(draft, ensure_ascii=False).encode("utf-8-sig")  # with the mark Notepad and PowerShell add
        f = Path(self.tmp.name) / "d.json"
        f.write_bytes(raw)
        for row in (json.loads(run("draft", str(f))), json.loads(run("draft", "-", input=raw))):
            self.assertEqual(row["party"], "\u0906\u0936\u093e Stores")
        page = Path(json.loads(run("render", str(row["id"])))["file"]).read_bytes().decode("utf-8")
        self.assertIn("\u0906\u0936\u093e Stores", page)

    def test_backup_holds_the_books_and_the_files(self):
        books.ingest(self.conn, SAMPLE)
        (books.files_dir(self.db) / "bill.pdf").write_bytes(b"original")
        out = Path(self.tmp.name) / "usb"
        self.assertEqual(cli(["--db", str(self.db), "backup", str(out)]), 1)  # no such folder: say so, do not create it
        out.mkdir()
        self.assertEqual(cli(["--db", str(self.db), "backup", str(out)]), 0)
        [saved] = out.iterdir()
        with zipfile.ZipFile(saved) as z:
            z.extractall(out / "restored")
        with contextlib.closing(books.connect(out / "restored" / "books.db")) as conn:
            self.assertEqual(books.list_invoices(conn), books.list_invoices(self.conn))
        self.assertEqual((out / "restored" / "invoices" / "bill.pdf").read_bytes(), b"original")
        missing = Path(self.tmp.name) / "typo.db"
        self.assertEqual(cli(["--db", str(missing), "backup", str(out)]), 1)
        self.assertFalse(missing.exists())  # an empty database must not look like a backup

    def test_payments_aging_and_audit(self):
        inv = books.ingest(self.conn, {**SAMPLE, "due_date": "2000-01-01", "issue_date": "1999-12-01"})
        books.set_status(self.conn, inv["id"], "approved", "Priya")
        row = books.add_payment(self.conn, inv["id"], "416.00", "2026-12-01", actor="Priya")
        self.assertEqual((row["payment_state"], row["balance_cents"]), ("partial", 100000))
        aging = books.summary(self.conn)["aging"]
        self.assertEqual(aging[0]["d90_plus_cents"], 100000)
        cash = books.summary(self.conn)["monthly_cash"]
        self.assertEqual(cash[0]["paid_cents"], 41600)

        row = books.update_invoice(self.conn, inv["id"], {"total": "1416.00", "notes": "checked"}, "Priya")
        history = books.get_invoice(self.conn, inv["id"])["history"]
        self.assertEqual(json.loads(history[0]["detail"]), {"notes": ["PO 7781", "checked"]})
        self.assertEqual([h["actor"] for h in history], ["Priya"] * 3 + ["claude"])

        pid = books.get_invoice(self.conn, inv["id"])["payments"][0]["id"]
        row = books.delete_payment(self.conn, pid, "Priya")
        self.assertEqual(row["payment_state"], "unpaid")

    def test_unapproved_invoices_stay_out_of_reports(self):
        books.ingest(self.conn, SAMPLE)
        s = books.summary(self.conn)
        self.assertEqual((s["aging"], s["monthly_billed"]), ([], []))

    def test_cli_query_is_read_only_and_has_no_approve(self):
        books.ingest(self.conn, SAMPLE)
        self.assertEqual(cli(["--db", str(self.db), "query", "UPDATE invoices SET status='approved'"]), 1)
        self.assertEqual(self.conn.execute("SELECT status FROM invoices").fetchone()[0], "needs_review")
        with self.assertRaises(SystemExit):
            cli(["--db", str(self.db), "approve", "1"])

    def test_claude_cannot_approve_through_the_library(self):
        inv = books.ingest(self.conn, SAMPLE)
        with self.assertRaisesRegex(ValueError, "only a person"):
            books.set_status(self.conn, inv["id"], "approved", " Claude ")
        books.set_status(self.conn, inv["id"], "rejected", "claude")  # rejecting stays allowed

    # ----- payable / receivable detection -----

    def test_detects_payable_by_tax_id_despite_formatting(self):
        row = books.ingest(self.conn, SAMPLE)  # buyer tax ID printed as "NL 8521.43.567.B01"
        self.assertEqual((row["kind"], row["side_check"], row["party"]), ("payable", "tax_id", "Acme Supplies Ltd"))
        c = books.get_contact(self.conn, row["party_id"])["contact"]
        self.assertEqual((c["role"], c["tax_id"], c["country"]), ("vendor", "GB123456789", "GB"))

    def test_detects_receivable_by_other_name(self):
        row = books.ingest(self.conn, {**SAMPLE, "seller": {"name": "Tulip BV"}, "buyer": {"name": "Fjord Data AS"}})
        self.assertEqual((row["kind"], row["side_check"], row["party"]), ("receivable", "name", "Fjord Data AS"))

    def test_different_tax_id_beats_same_name(self):
        co = books.get_company(self.conn)
        self.assertIsNone(books.matches_company(co, {"name": "Tulip Trading B.V.", "tax_id": "BE0123456789"}))
        self.assertEqual(books.matches_company(co, {"name": "x", "tax_id": "852143567B01"}), "tax_id")

    def test_cannot_tell_asks_unless_kind_given(self):
        data = {**SAMPLE, "buyer": {"name": "Someone Else"}}
        with self.assertRaisesRegex(ValueError, "cannot tell"):
            books.ingest(self.conn, data)
        row = books.ingest(self.conn, {**data, "kind": "payable"})
        self.assertIn("not confirmed", row["flags"])
        row = books.set_status(self.conn, row["id"], "approved", "Priya")
        self.assertEqual(row["flags"], "")  # a person approving it is the confirmation

    def test_kind_contradicting_invoice_is_refused(self):
        with self.assertRaisesRegex(ValueError, "so it is payable"):
            books.ingest(self.conn, {**SAMPLE, "kind": "receivable"})

    def test_no_company_profile(self):
        self.conn.execute("DELETE FROM company"); self.conn.commit()
        with self.assertRaisesRegex(ValueError, "company profile"):
            books.ingest(self.conn, SAMPLE)
        row = books.ingest(self.conn, {**SAMPLE, "kind": "payable"})
        self.assertEqual(row["side_check"], "unconfirmed")
        self.assertEqual(row["party"], "Acme Supplies Ltd")

    def test_missing_currency_uses_company_currency(self):
        data = {k: v for k, v in SAMPLE.items() if k != "currency"}
        self.assertEqual(books.ingest(self.conn, data)["currency"], "EUR")

    # ----- company and contacts -----

    def test_company_validation_and_log(self):
        with self.assertRaisesRegex(ValueError, "country"):
            books.set_company(self.conn, {"country": "Netherlands"}, "Karan")
        with self.assertRaisesRegex(ValueError, "cannot set"):
            books.set_company(self.conn, {"iban": "x"}, "Karan")
        co = books.set_company(self.conn, {"country": "no"}, "Karan")
        self.assertEqual(co["country"], "NO")
        last = self.conn.execute("SELECT * FROM audit_log ORDER BY id DESC").fetchone()
        self.assertEqual(json.loads(last["detail"]), {"country": ["NL", "NO"]})

    def test_contact_reused_and_person_edits_kept(self):
        first = books.ingest(self.conn, SAMPLE)
        books.save_contact(self.conn, first["party_id"], {"address": "Entered by Priya"}, "Priya")
        # same vendor, different spelling, matched by tax ID; also a receivable to them
        again = books.ingest(self.conn, {**SAMPLE, "number": "INV-2", "seller": {"name": "Acme Supplies", "tax_id": "GB 123 456 789", "address": "Other"}})
        self.assertEqual(again["party_id"], first["party_id"])
        sale = books.ingest(self.conn, {**SAMPLE, "number": "S-1", "seller": SAMPLE["buyer"], "buyer": SAMPLE["seller"]})
        self.assertEqual(sale["kind"], "receivable")
        c = books.get_contact(self.conn, first["party_id"])
        self.assertEqual((c["contact"]["address"], c["contact"]["role"], len(c["invoices"])), ("Entered by Priya", "both", 3))

    def test_contact_create_edit_and_duplicate(self):
        c = books.save_contact(self.conn, None, {"name": "Fjord Data AS", "role": "customer", "tax_id": "NO 923 609 016 MVA",
                                                 "payment_terms_days": "30", "country": "no"}, "Priya")["contact"]
        self.assertEqual((c["tax_id"], c["payment_terms_days"], c["country"]), ("NO923609016MVA", 30, "NO"))
        books.save_contact(self.conn, c["id"], {"email": "ap@fjord.example"}, "Priya")
        with self.assertRaisesRegex(ValueError, "already exists"):
            books.save_contact(self.conn, None, {"name": "FJORD DATA AS"}, "Priya")
        with self.assertRaisesRegex(ValueError, "role"):
            books.save_contact(self.conn, c["id"], {"role": "supplier"}, "Priya")
        actions = [r[0] for r in self.conn.execute("SELECT action FROM audit_log WHERE action LIKE 'contact%' ORDER BY id")]
        self.assertEqual(actions, ["contact added", "contact edited"])

    def test_cli_company_and_contacts(self):
        self.assertEqual(cli(["--db", str(self.db), "company", "email=books@tulip.example"]), 0)
        self.assertEqual(cli(["--db", str(self.db), "contact", "new", "name=Fjord Data AS", "role=vendor"]), 0)
        self.assertEqual(cli(["--db", str(self.db), "contact", "abc"]), 1)
        self.assertEqual(books.list_contacts(self.conn)[0]["name"], "Fjord Data AS")

    # ----- bank accounts -----

    def bill(self, number, iban):
        seller = {**SAMPLE["seller"], "bank": {"iban": iban, "bic": "WESTGB2L"}}
        return books.ingest(self.conn, {**SAMPLE, "number": number, "seller": seller})

    def test_example_file_has_unverified_bank(self):
        row = books.ingest(self.conn, EXAMPLE)
        self.assertEqual((row["pay_to_status"], row["flags"]), ("unverified", "bank account not verified yet"))
        acct = books.get_invoice(self.conn, row["id"])["pay_to"]
        self.assertEqual((acct["iban"], acct["party_id"], acct["source"]), ("GB82WEST12345698765432", row["party_id"], "invoice"))

    def test_iban_and_bic_checks(self):
        for good in ("NL91ABNA0417164300", "de89 3704 0044 0532 0130 00", "NO93 8601 1117 947"):
            self.assertTrue(books.check_iban(good))
        for bad in ("NL91ABNA0417164301", "NL91", "1234567890123456"):
            with self.assertRaisesRegex(ValueError, "iban"):
                books.check_iban(bad)
        self.assertEqual(books.clean_bank({"iban": IBAN_A, "bic": "westgb2lxxx"})["bic"], "WESTGB2LXXX")
        with self.assertRaisesRegex(ValueError, "bic"):
            books.clean_bank({"iban": IBAN_A, "bic": "WEST"})
        with self.assertRaisesRegex(ValueError, "one is required"):
            books.clean_bank({"bank_name": "DNB"})

    def test_invalid_iban_refuses_invoice(self):
        with self.assertRaisesRegex(ValueError, "seller.bank.iban"):
            self.bill("X", "GB82 WEST 1234 5698 7654 33")

    def test_verified_then_changed_then_retired(self):
        first = self.bill("1", IBAN_A)
        books.set_bank_status(self.conn, first["pay_to_account_id"], "verified", "Priya", "called them on contract number")
        self.assertEqual(books.get_row(self.conn, first["id"])["flags"], "")
        same = self.bill("2", IBAN_A)
        self.assertEqual((same["pay_to_account_id"], same["flags"]), (first["pay_to_account_id"], ""))
        changed = self.bill("3", IBAN_B)
        self.assertIn("BANK DETAILS CHANGED", changed["flags"])
        books.set_bank_status(self.conn, changed["pay_to_account_id"], "retired", "Priya")
        self.assertEqual(books.get_row(self.conn, changed["id"])["flags"], "asks for payment to a retired bank account")
        self.assertEqual(len(books.list_bank_accounts(self.conn, first["party_id"])), 2)

    def test_only_a_person_with_a_note_verifies(self):
        acct = self.bill("1", IBAN_A)["pay_to_account_id"]
        with self.assertRaisesRegex(ValueError, "only a person"):
            books.set_bank_status(self.conn, acct, "verified", "Claude", "looks fine")
        with self.assertRaisesRegex(ValueError, "note"):
            books.set_bank_status(self.conn, acct, "verified", "Priya", " ")
        books.set_bank_status(self.conn, acct, "retired", "Priya")
        with self.assertRaisesRegex(ValueError, "retired"):
            books.set_bank_status(self.conn, acct, "verified", "Priya", "called")

    def test_our_invoices_checked_against_company_accounts(self):
        ours = books.add_bank_account(self.conn, None, {"iban": "NL91 ABNA 0417 1643 00"}, "Karan")
        books.set_bank_status(self.conn, ours["id"], "verified", "Karan", "our bank statement")
        sale = {**SAMPLE, "seller": {**SAMPLE["buyer"], "bank": {"iban": "NL91ABNA0417164300"}}, "buyer": SAMPLE["seller"]}
        row = books.ingest(self.conn, sale)
        self.assertEqual((row["kind"], row["pay_to_account_id"], row["flags"]), ("receivable", ours["id"], ""))
        tampered = {**sale, "number": "S-2", "seller": {**sale["seller"], "bank": {"iban": IBAN_B}}}
        self.assertIn("BANK DETAILS CHANGED", books.ingest(self.conn, tampered)["flags"])

    def test_add_account_duplicates_and_readding_retired(self):
        acct = books.add_bank_account(self.conn, None, {"iban": IBAN_A}, "Karan")
        with self.assertRaisesRegex(ValueError, "already on file"):
            books.add_bank_account(self.conn, None, {"iban": IBAN_A.lower()}, "Karan")
        books.set_bank_status(self.conn, acct["id"], "retired", "Karan")
        again = books.add_bank_account(self.conn, None, {"iban": IBAN_A}, "Karan")
        self.assertEqual(again["status"], "unverified")
        with self.assertRaises(LookupError):
            books.add_bank_account(self.conn, 999, {"iban": IBAN_B}, "Karan")

    def test_cli_bank_has_no_verify(self):
        self.assertEqual(cli(["--db", str(self.db), "bank", "add", "company", f"iban={IBAN_A}"]), 0)
        self.assertEqual(cli(["--db", str(self.db), "bank", "list", "company"]), 0)
        self.assertEqual(cli(["--db", str(self.db), "bank", "add", "acme", f"iban={IBAN_B}"]), 1)
        with self.assertRaises(SystemExit):
            cli(["--db", str(self.db), "bank", "verify", "1"])

    # ----- country rules and tax checks -----

    def test_missing_rules_for_company_country_is_flagged(self):
        self.conn.execute("DELETE FROM country_rules"); self.conn.commit()
        self.assertEqual(books.ingest(self.conn, SAMPLE)["flags"], "no tax rules saved for NL yet, so tax was not checked")

    def test_rules_validation(self):
        for bad, msg in [({"rates": []}, "missing"), ({**NL_RULES, "rates": "21%"}, "rates"),
                         ({**NL_RULES, "sources": ["javascript:alert(1)"]}, "sources"), ([], "object")]:
            with self.assertRaisesRegex(ValueError, msg):
                books.set_rules(self.conn, "NO", bad, "claude")
        with self.assertRaisesRegex(ValueError, "country"):
            books.set_rules(self.conn, "Norway", NL_RULES, "claude")

    def test_rules_replaced_and_logged(self):
        books.set_rules(self.conn, "nl", {**NL_RULES, "record_retention_years": 7}, "claude")
        r = books.get_rules(self.conn, "NL")
        self.assertEqual((r["rules"]["record_retention_years"], r["rules"]["country"]), (7, "NL"))
        self.assertEqual([x["country"] for x in books.list_rules(self.conn)], ["NL"])
        actions = [a[0] for a in self.conn.execute("SELECT action FROM audit_log WHERE action LIKE 'tax rules%' ORDER BY id")]
        self.assertEqual(actions, ["tax rules added", "tax rules updated"])

    def test_checks_become_flags(self):
        checks = [{"rule": "rate fits supply", "result": "pass", "country": "NL"},
                  {"rule": "reverse charge wording", "result": "warn", "detail": "missing", "country": "NL"},
                  {"rule": "supplier VAT number", "result": "fail"}]
        row = books.ingest(self.conn, {**SAMPLE, "tax_scenario": "import of goods", "checks": checks})
        self.assertEqual(row["flags"], "WARN reverse charge wording: missing; FAIL supplier VAT number")
        self.assertEqual(row["tax_scenario"], "import of goods")
        stored = books.get_invoice(self.conn, row["id"])["checks"]
        self.assertEqual([c["result"] for c in stored], ["fail", "warn", "pass"])

    def test_bad_check_refuses_invoice(self):
        with self.assertRaisesRegex(ValueError, r"checks\[1\].result"):
            books.ingest(self.conn, {**SAMPLE, "checks": [{"rule": "x", "result": "ok"}]})

    def test_taxcheck_replaces_checks(self):
        row = books.ingest(self.conn, {**SAMPLE, "checks": [{"rule": "x", "result": "fail"}]})
        d = books.set_checks(self.conn, row["id"], {"tax_scenario": "domestic", "checks": [{"rule": "x", "result": "pass"}]}, "claude")
        self.assertEqual((d["invoice"]["flags"], d["invoice"]["tax_scenario"]), ("", "domestic"))
        self.assertEqual(d["history"][0]["action"], "tax checked")

    def test_cli_rules_and_taxcheck(self):
        f = Path(self.tmp.name) / "no.json"
        f.write_text(json.dumps({"tax_name": "MVA", "rates": [{"rate": 25}], "invoice_must_show": ["MVA number"]}))
        self.assertEqual(cli(["--db", str(self.db), "rules", "NO", str(f)]), 0)
        self.assertEqual(books.get_rules(self.conn, "NO")["rules"]["tax_name"], "MVA")
        self.assertEqual(cli(["--db", str(self.db), "rules"]), 0)
        inv = books.ingest(self.conn, SAMPLE)
        f.write_text(json.dumps({"checks": [{"rule": "y", "result": "warn"}]}))
        self.assertEqual(cli(["--db", str(self.db), "taxcheck", str(inv["id"]), str(f)]), 0)
        self.assertEqual(books.get_row(self.conn, inv["id"])["flags"], "WARN y")

    # ----- invoices we create and send -----

    def customer(self, **extra):
        return books.save_contact(self.conn, None, {"name": "Fjord Data AS", "role": "customer",
                                                    "payment_terms_days": "14", **extra}, "Priya")["contact"]

    def draft(self, lines=None, **extra):
        lines = lines or [{"description": "Consulting", "quantity": "10", "unit_price": "95.00", "tax_rate": "21"}]
        return books.create_draft(self.conn, {"customer": {"id": self.customer()["id"]} if "customer" not in extra else None,
                                              "lines": lines, **extra})

    def test_draft_totals_round_tax_once_per_rate(self):
        row = self.draft([{"description": "Consulting", "quantity": "10", "unit_price": "95.00", "tax_rate": "21"},
                          {"description": "Support", "quantity": "3", "unit_price": "33.33", "tax_rate": "21"},
                          {"description": "Book", "unit_price": "40", "tax_rate": "9"}])
        # 21% of 1049.99 = 220.4979 -> 220.50 ; 9% of 40 = 3.60
        self.assertEqual((row["subtotal_cents"], row["tax_cents"], row["total_cents"]), (108999, 22410, 131409))
        self.assertEqual((row["number"], row["kind"], row["status"], row["issue_state"], row["currency"]),
                         (f"DRAFT-{row['id']}", "receivable", "needs_review", "draft", "EUR"))
        self.assertIsNone(row["side_check"])

    def test_draft_errors_listed_together(self):
        with self.assertRaises(ValueError) as e:
            books.create_draft(self.conn, {"lines": [{"description": "", "unit_price": "x", "tax_rate": "150"}]})
        for part in ("customer", "description", "tax_rate"):
            self.assertIn(part, str(e.exception))
        with self.assertRaisesRegex(ValueError, "at least one line"):
            books.create_draft(self.conn, {"customer": {"name": "New Co"}, "lines": []})

    def test_issue_numbers_dates_and_locks(self):
        acct = books.add_bank_account(self.conn, None, {"iban": IBAN_A, "currency": "EUR"}, "Karan")
        books.set_bank_status(self.conn, acct["id"], "verified", "Karan", "our bank statement")
        first, second = self.draft(), books.create_draft(self.conn, {"customer": {"name": "Blue Fern"}, "lines": [{"description": "x", "unit_price": "1"}]})
        with self.assertRaisesRegex(ValueError, "only a person"):
            books.issue_invoice(self.conn, first["id"], "claude")
        year, today = datetime.date.today().year, datetime.date.today()
        d = books.issue_invoice(self.conn, first["id"], "Priya")["invoice"]
        self.assertEqual((d["number"], d["status"], d["issue_state"], d["issue_date"], d["due_date"], d["pay_to_account_id"]),
                         (f"INV-{year}-0001", "approved", "issued", today.isoformat(),
                          (today + datetime.timedelta(days=14)).isoformat(), acct["id"]))
        self.assertEqual(books.issue_invoice(self.conn, second["id"], "Priya")["invoice"]["number"], f"INV-{year}-0002")
        self.assertEqual(books.get_company(self.conn)["next_invoice_no"], 3)
        with self.assertRaisesRegex(ValueError, "locked"):
            books.update_invoice(self.conn, first["id"], {"notes": "x"}, "Priya")
        with self.assertRaisesRegex(ValueError, "voided"):
            books.set_status(self.conn, first["id"], "needs_review", "Priya")
        with self.assertRaisesRegex(ValueError, "only an open draft"):
            books.issue_invoice(self.conn, first["id"], "Priya")
        self.assertEqual(books.set_status(self.conn, first["id"], "rejected", "Priya")["status"], "rejected")

    def test_issuing_at_the_same_moment_gives_different_numbers(self):
        customer = {"id": self.customer()["id"]}
        ids = [self.draft(customer=customer)["id"] for _ in range(8)]
        start, numbers = threading.Barrier(len(ids)), []

        def issue(inv_id):
            with contextlib.closing(books.connect(self.db)) as conn:
                start.wait()
                numbers.append(books.issue_invoice(conn, inv_id, "Priya")["invoice"]["number"][-4:])
        threads = [threading.Thread(target=issue, args=(i,)) for i in ids]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(numbers), [f"{n:04d}" for n in range(1, 9)])

    def test_number_already_used(self):
        books.issue_invoice(self.conn, self.draft()["id"], "Priya")
        books.set_company(self.conn, {"next_invoice_no": "1"}, "Karan")
        again = books.create_draft(self.conn, {"customer": {"name": "Blue Fern"}, "lines": [{"description": "x", "unit_price": "1"}]})
        with self.assertRaisesRegex(ValueError, "already used"):
            books.issue_invoice(self.conn, again["id"], "Priya")

    def test_draft_edits(self):
        row = self.draft()
        with self.assertRaisesRegex(ValueError, "come from the lines"):
            books.update_invoice(self.conn, row["id"], {"total": "1"}, "Priya")
        with self.assertRaisesRegex(ValueError, "issuing"):
            books.set_status(self.conn, row["id"], "approved", "Priya")
        d = books.set_draft_lines(self.conn, row["id"], [{"description": "Less", "unit_price": "100", "tax_rate": "21"}], "claude")
        self.assertEqual((d["invoice"]["total_cents"], len(d["lines"]), d["history"][0]["action"]), (12100, 1, "lines changed"))
        books.update_invoice(self.conn, row["id"], {"notes": "VAT reverse charged"}, "Priya")

    def test_sent_only_after_issue(self):
        row = self.draft()
        with self.assertRaisesRegex(ValueError, "issued"):
            books.mark_sent(self.conn, row["id"], "a@b.example", "claude")
        books.issue_invoice(self.conn, row["id"], "Priya")
        d = books.mark_sent(self.conn, row["id"], "ap@fjord.example", "claude")["invoice"]
        self.assertEqual(d["sent_to"], "ap@fjord.example")
        self.assertTrue(d["sent_at"])

    def test_render(self):
        acct = books.add_bank_account(self.conn, None, {"iban": IBAN_A}, "Karan")
        books.set_bank_status(self.conn, acct["id"], "verified", "Karan", "statement")
        row = self.draft([{"description": "<script>x</script>", "unit_price": "10", "tax_rate": "21"}])
        page = books.render_invoice(self.conn, row["id"])
        self.assertIn("DRAFT: not a valid invoice", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>x", page)
        for text in ("Fjord Data AS", "Tax 21% on EUR 10.00", "EUR 12.10", "IBAN GB82WEST12345698765432", "Tulip Trading B.V."):
            self.assertIn(text, page)
        books.issue_invoice(self.conn, row["id"], "Priya")
        self.assertNotIn("DRAFT", books.render_invoice(self.conn, row["id"]))
        with self.assertRaisesRegex(ValueError, "only invoices you send"):
            books.render_invoice(self.conn, books.ingest(self.conn, SAMPLE)["id"])

    def test_cli_draft_render_sent(self):
        f = Path(self.tmp.name) / "draft.json"
        f.write_text(json.dumps({"customer": {"name": "Blue Fern"}, "lines": [{"description": "x", "unit_price": "5"}]}))
        self.assertEqual(cli(["--db", str(self.db), "draft", str(f)]), 0)
        inv = books.list_invoices(self.conn)[0]["id"]
        self.assertEqual(cli(["--db", str(self.db), "render", str(inv)]), 0)
        self.assertTrue((books.files_dir(self.db) / f"DRAFT-{inv}.html").exists())
        self.assertEqual(cli(["--db", str(self.db), "sent", str(inv), "--to", "x@y.example"]), 1)  # not issued
        with self.assertRaises(SystemExit):
            cli(["--db", str(self.db), "issue", str(inv)])

    def test_cli_update_sends_back_to_review(self):
        inv = books.ingest(self.conn, SAMPLE)
        books.set_status(self.conn, inv["id"], "approved", "Priya")
        self.assertEqual(cli(["--db", str(self.db), "update", str(inv["id"]), "tax=216.00", "notes=fixed"]), 0)
        self.assertEqual(books.get_row(self.conn, inv["id"])["status"], "needs_review")


class StatementTest(unittest.TestCase):
    tearDown = BooksTest.tearDown

    def setUp(self):
        BooksTest.setUp(self)
        self.acct = books.add_bank_account(self.conn, None, {"iban": IBAN_B, "currency": "EUR"}, "Karan")["id"]
        self.bill = books.ingest(self.conn, {**SAMPLE, "seller": {**SAMPLE["seller"], "bank": {"iban": IBAN_A}}})
        books.set_status(self.conn, self.bill["id"], "approved", "Priya")
        self.bill = books.get_row(self.conn, self.bill["id"])
        cur = self.bill["currency"]
        self.lines = [
            {"date": "2026-12-01", "amount": "-1416.00", "currency": cur, "counterparty": "Acme Supplies",
             "counterparty_iban": IBAN_A.replace(" ", ""), "description": f"Invoice {SAMPLE['number']}"},
            {"date": "2026-12-01", "amount": "-2.50", "currency": cur, "description": "Fee"},
            {"date": "2026-12-01", "amount": "-2.50", "currency": cur, "description": "Fee"}]

    def test_import_skips_repeats_and_checks_balance(self):
        data = {"transactions": self.lines, "opening_balance": "2000", "closing_balance": "579.00"}
        self.assertEqual(books.import_statement(self.conn, self.acct, data)["imported"], 3)  # equal fees kept apart
        self.assertEqual(books.import_statement(self.conn, self.acct, data)["imported"], 0)
        with self.assertRaisesRegex(ValueError, "closing balance"):
            books.import_statement(self.conn, self.acct, {**data, "closing_balance": "580"})
        with self.assertRaisesRegex(ValueError, "own company"):
            party = self.bill["party_id"]
            other = books.add_bank_account(self.conn, party, {"iban": "NL91ABNA0417164300"}, "K")["id"]
            books.import_statement(self.conn, other, data)

    def test_suggest_match_and_unmatch(self):
        books.import_statement(self.conn, self.acct, {"transactions": self.lines})
        txn = books.list_txns(self.conn)[-1]["id"]  # the bill payment
        top = books.suggest_matches(self.conn, txn)[0]
        self.assertEqual(top["invoice"]["id"], self.bill["id"])
        self.assertEqual(top["score"], 120)
        self.assertIn("not a verified account", top["warnings"][0])  # IBAN from the invoice is still unverified
        with self.assertRaisesRegex(ValueError, "only 1416.00"):
            books.match_txn(self.conn, txn, self.bill["id"], "2000", "Priya")
        d = books.match_txn(self.conn, txn, self.bill["id"], None, "Priya")
        self.assertEqual((d["transaction"]["state"], d["suggestions"]), ("matched", []))
        self.assertEqual(books.get_row(self.conn, self.bill["id"])["payment_state"], "paid")
        books.delete_payment(self.conn, d["payments"][0]["id"], "Priya")
        self.assertEqual(books.get_txn(self.conn, txn)["state"], "unmatched")

    def test_wrong_direction_and_ignore(self):
        books.import_statement(self.conn, self.acct, {"transactions": [{**self.lines[0], "amount": "1416"}] + self.lines[1:]})
        txns = books.list_txns(self.conn)
        with self.assertRaisesRegex(ValueError, "money in can only pay a receivable"):
            books.match_txn(self.conn, txns[-1]["id"], self.bill["id"], None, "Priya")
        books.set_txn_ignored(self.conn, txns[0]["id"], "bank fee", "Priya")
        self.assertEqual(len(books.list_txns(self.conn)), 2)
        books.set_txn_ignored(self.conn, txns[0]["id"], "", "Priya")
        self.assertEqual(len(books.list_txns(self.conn)), 3)

    def test_cli(self):
        f = Path(self.tmp.name) / "s.json"
        f.write_text(json.dumps({"transactions": self.lines}))
        self.assertEqual(cli(["--db", str(self.db), "statement", str(self.acct), str(f)]), 0)
        self.assertEqual(cli(["--db", str(self.db), "txns"]), 0)
        txn = books.list_txns(self.conn)[-1]["id"]
        self.assertEqual(cli(["--db", str(self.db), "match", str(txn), str(self.bill["id"]), "--amount", "16"]), 0)
        self.assertEqual(books.get_txn(self.conn, txn)["state"], "partial")
        self.assertEqual(cli(["--db", str(self.db), "ignore", str(txn), "--note", "rest is a deposit"]), 0)


class ExchangeTest(unittest.TestCase):
    """A USD invoice and a EUR bank account."""
    tearDown = BooksTest.tearDown

    def setUp(self):
        BooksTest.setUp(self)
        self.acct = books.add_bank_account(self.conn, None, {"iban": IBAN_B, "currency": "EUR"}, "Karan")["id"]

    def doc(self, kind, number, total="1000", **extra):
        self.conn.execute("INSERT INTO parties(name) VALUES ('Blue Fern') ON CONFLICT DO NOTHING")
        pid = self.conn.execute("SELECT id FROM parties").fetchone()[0]
        row = {"kind": kind, "party_id": pid, "number": number, "issue_date": "2026-11-01", "currency": "USD",
               "subtotal_cents": int(total) * 100, "total_cents": int(total) * 100, "status": "approved", **extra}
        c = self.conn.execute(f"INSERT INTO invoices({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
        self.conn.commit()
        return c.lastrowid

    def line(self, amount, **extra):
        return books.import_statement(self.conn, self.acct, {"transactions": [
            {"date": "2026-12-01", "amount": amount, **extra}]})["ids"][0]

    def ledger(self):
        """{(account, currency): cents}, after checking that every source balances per currency."""
        self.assertEqual(self.conn.execute("SELECT * FROM (SELECT SUM(amount_cents) AS s FROM ledger "
                                           "GROUP BY source, source_id, currency) WHERE s <> 0").fetchall(), [])
        return {(r[0], r[1]): r[2] for r in self.conn.execute(
            "SELECT account_code, currency, SUM(amount_cents) FROM ledger GROUP BY 1, 2 HAVING SUM(amount_cents) <> 0")}

    def test_usd_invoice_paid_into_eur_account(self):
        inv, txn = self.doc("receivable", "INV-77"), self.line("910", description="INV-77")
        self.assertEqual(books.suggest_matches(self.conn, txn)[0]["invoice"]["id"], inv)
        with self.assertRaisesRegex(ValueError, "rate of the invoice date, 2026-11-01: 1 USD = [?] EUR"):
            books.match_txn(self.conn, txn, inv)
        d = books.match_txn(self.conn, txn, inv, rate="0.92")
        p = d["payments"][0]
        self.assertEqual((d["transaction"]["state"], p["bank_cents"], p["invoice_rate"], p["fx_gain_cents"]),
                         ("matched", 91000, 0.92, -1000))
        self.assertEqual(books.get_row(self.conn, inv)["payment_state"], "paid")
        bank = f"BANK-{self.acct}"
        self.assertEqual(self.ledger(), {(bank, "EUR"): 91000, ("FX", "EUR"): -92000, ("FX-DIFF", "EUR"): 1000,
                                         ("FX", "USD"): 100000, ("4000", "USD"): -100000})
        cash = books.summary(self.conn)["monthly_cash"][0]
        self.assertEqual((cash["currency"], cash["paid_cents"]), ("EUR", 91000))  # what the bank moved
        with self.assertRaisesRegex(ValueError, "unmatch it first"):
            books.update_invoice(self.conn, inv, {"currency": "EUR"}, "Priya")
        books.delete_payment(self.conn, p["id"], "Priya")
        self.assertEqual(self.ledger(), {(bank, "EUR"): 91000, ("1900", "EUR"): -91000,
                                         ("1100", "USD"): 100000, ("4000", "USD"): -100000})

    def test_gain_or_loss_in_each_direction(self):
        for n, (kind, doc_type, amount, gain) in enumerate((
                ("receivable", "invoice", "930", 1000), ("payable", "invoice", "-910", 1000), ("payable", "invoice", "-930", -1000),
                ("receivable", "credit_note", "-930", -1000), ("payable", "credit_note", "930", 1000))):
            with self.subTest(kind=kind, doc_type=doc_type, amount=amount):
                inv = self.doc(kind, f"N-{n}", doc_type=doc_type)
                d = books.match_txn(self.conn, self.line(amount, description=f"line {n}"), inv, rate="0.92")
                self.assertEqual((d["transaction"]["state"], d["payments"][0]["fx_gain_cents"]), ("matched", gain))
                self.assertEqual(books.get_row(self.conn, inv)["balance_cents"], 0)
                self.ledger()

    def test_parts_and_several_invoices(self):
        a, b, txn = self.doc("receivable", "A"), self.doc("receivable", "B"), self.line("1365")
        with self.assertRaisesRegex(ValueError, "give both amounts"):  # 1365 would hide a 445 "gain"
            books.match_txn(self.conn, txn, a, rate="0.92")
        books.match_txn(self.conn, txn, a, rate="0.92", line_amount="910")
        self.assertEqual(books.get_txn(self.conn, txn)["unmatched_cents"], 45500)
        with self.assertRaisesRegex(ValueError, "only 455.00"):
            books.match_txn(self.conn, txn, b, "500", rate="0.92", line_amount="456")
        books.match_txn(self.conn, txn, b, "500", rate="0.92")
        self.assertEqual((books.get_txn(self.conn, txn)["state"], books.get_row(self.conn, b)["balance_cents"]), ("matched", 50000))
        rest = self.line("450")
        with self.assertRaisesRegex(ValueError, "earlier payment of this invoice used 0.92"):
            books.match_txn(self.conn, rest, b, rate="0.95")
        with self.assertRaisesRegex(ValueError, "only 500.00 is open"):
            books.match_txn(self.conn, rest, b, "501", line_amount="450")
        books.match_txn(self.conn, rest, b)  # the earlier rate is used again
        self.assertEqual(self.ledger()[("FX", "EUR")], -2 * 92000)

    def test_bad_rates(self):
        inv, txn = self.doc("receivable", "A"), self.line("920")
        for rate in ("x", "nan", "0", "-1", "inf", "1.09", "0.00000001", "1e30"):  # 1.09: the wrong way round
            with self.subTest(rate=rate), self.assertRaises(ValueError):
                books.match_txn(self.conn, txn, inv, rate=rate)
        with self.assertRaisesRegex(ValueError, "only when the currencies differ"):
            books.match_txn(self.conn, txn, self.doc("receivable", "E", "920", currency="EUR"), rate="1")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0], 0)

    def test_cli(self):
        inv, txn = self.doc("receivable", "A"), self.line("455")
        self.assertEqual(cli(["--db", str(self.db), "match", str(txn), str(inv), "--amount", "500", "--line-amount", "455",
                              "--rate", "0.92"]), 0)
        self.assertEqual(books.get_row(self.conn, inv)["balance_cents"], 50000)


class PlainTextTest(unittest.TestCase):
    setUp, tearDown = BooksTest.setUp, BooksTest.tearDown

    def test_names_and_addresses_must_be_text(self):
        who, conn = {"name": "Acme"}, self.conn
        bill = {"kind": "payable", "number": "1", "issue_date": "2026-11-01", "total": "10"}
        line = {"lines": [{"description": "x", "unit_price": "1"}]}
        ok = books.ingest(conn, {**bill, "party": "Acme"})
        for fn in (lambda: books.ingest(conn, {**bill, "number": "2", "party": who}),
                   lambda: books.ingest(conn, {**bill, "number": "2", "seller": {"name": ["Acme"]}}),
                   lambda: books.ingest(conn, {**bill, "number": "2", "seller": {"name": "New", "address": {"city": "Delft"}}}),
                   lambda: books.update_invoice(conn, ok["id"], {"party": who}, "Asha"),
                   lambda: books.create_draft(conn, {"customer": {"name": who}, **line}),
                   lambda: books.create_order(conn, {"type": "quote", "customer": {"name": who}, **line}),
                   lambda: books.save_contact(conn, None, {"name": who, "role": "vendor"}, "Asha")):
            with self.assertRaisesRegex(ValueError, "must be plain text"):
                fn()
        self.assertEqual([r[0] for r in conn.execute("SELECT name FROM parties")], ["Acme"])


class ThreeDecimalsTest(unittest.TestCase):
    """KWD and the other currencies with thousandths."""
    tearDown = BooksTest.tearDown

    def setUp(self):
        BooksTest.setUp(self)
        books.set_company(self.conn, {"legal_name": "Gulf Trading", "country": "KW", "base_currency": "KWD"}, "Noor")
        self.acct = books.add_bank_account(self.conn, None, {"account_number": "77", "currency": "KWD"}, "Noor")["id"]

    def bill(self, number="B-1", **extra):
        b = books.ingest(self.conn, {"kind": "payable", "party": "Vendor", "number": number, "issue_date": "2026-11-01",
                                     "subtotal": "1.234", "tax": "0.062", "total": "1.296",
                                     "lines": [{"description": "Tea", "quantity": "2", "unit_price": "0.617"}], **extra})
        return books.set_status(self.conn, b["id"], "approved", "Noor")

    def line(self, *amounts, **extra):
        return books.import_statement(self.conn, self.acct, {"transactions": [
            {"date": "2026-12-01", "amount": a, "description": "x"} for a in amounts], **extra})

    def dump(self, conn=None):
        """Every amount in the books, as its value and not as the integer stored."""
        conn, out = conn or self.conn, []
        for table, columns, cur in (
                ("invoice_view", "id, subtotal_cents, tax_cents, total_cents, paid_cents, balance_cents", "currency"),
                ("line_items JOIN invoices i ON i.id = invoice_id", "line_items.id, unit_price_cents, amount_cents", "i.currency"),
                ("payment_view", "id, amount_cents", "currency"), ("payment_view", "id, bank_cents, book_cents", "paid_currency"),
                ("bank_txn_view", "id, amount_cents, unmatched_cents", "currency"),
                ("orders", "id, subtotal_cents, tax_cents, total_cents", "currency"),
                ("order_lines JOIN orders o ON o.id = order_id", "order_lines.id, unit_price_cents, amount_cents", "o.currency"),
                ("journal_lines", "id, amount_cents", "currency"), ("ledger", "source_id, amount_cents", "currency")):
            out.append(sorted(((r[0], r[1], *(None if c is None else Decimal(c) / books.units(r[0]) for c in r[2:]))
                              for r in conn.execute(f"SELECT {cur}, {columns} FROM {table}")), key=str))
        return out

    def test_bill_paid_from_the_bank(self):
        b = self.bill()
        self.assertEqual((b["total_cents"], b["flags"].count("line")), (1296, 0))
        self.line("-1.296", opening_balance="10.500", closing_balance="9.204")
        txn = books.list_txns(self.conn)[0]["id"]
        with self.assertRaisesRegex(ValueError, "only 1.296 of this line"):
            books.match_txn(self.conn, txn, b["id"], "1.297")
        books.match_txn(self.conn, txn, b["id"])
        self.assertEqual(books.get_row(self.conn, b["id"])["payment_state"], "paid")
        with self.assertRaisesRegex(ValueError, "closing balance"):
            self.line("-1", opening_balance="10.500", closing_balance="9.501")

    def test_paid_in_another_currency(self):
        b = self.bill(currency="USD", subtotal="100", tax="0", total="100", lines=[])
        self.line("-30.800")
        d = books.match_txn(self.conn, books.list_txns(self.conn)[0]["id"], b["id"], rate="0.3075")
        self.assertEqual((d["payments"][0]["book_cents"], d["payments"][0]["fx_gain_cents"]), (30750, -50))
        b = self.bill("B-2")
        eur = books.add_bank_account(self.conn, None, {"iban": IBAN_B, "currency": "EUR"}, "Noor")["id"]
        books.import_statement(self.conn, eur, {"transactions": [{"date": "2026-12-01", "amount": "-3.67"}]})
        d = books.match_txn(self.conn, books.list_txns(self.conn)[0]["id"], b["id"], rate="2.8")
        self.assertEqual((d["payments"][0]["book_cents"], d["payments"][0]["fx_gain_cents"]), (363, -4))

    def test_our_invoice_and_quote(self):
        data = {"customer": {"name": "Blue Fern", "country": "KW"}, "lines": [{"description": "Rent", "unit_price": "1234.567", "tax_rate": "5"}]}
        inv = books.create_draft(self.conn, data)
        self.assertEqual(inv["total_cents"], 1234567 + 61728)
        self.assertIn("KWD 1,296.295", books.render_invoice(self.conn, inv["id"]))
        quote = books.create_order(self.conn, {"type": "quote", **data})["order"]
        self.assertEqual(books.invoice_from_quote(self.conn, quote["id"])["invoice"]["total_cents"], 1296295)
        self.assertIn("1,234.567", books.render_order(self.conn, quote["id"]))
        issued = books.issue_invoice(self.conn, inv["id"], "Noor")
        issued = issued.get("invoice", issued)
        self.assertIn("KWD 1,296.295", books.get_invoice(self.conn, issued["id"])["share"]["text"])
        note = books.create_draft(self.conn, {"doc_type": "credit_note", "original_id": issued["id"]})
        self.assertEqual(note["total_cents"], 1296295)
        with self.assertRaisesRegex(ValueError, "two decimals"):
            books.peppol_invoice(self.conn, issued["id"])

    def test_changing_the_currency_keeps_the_amounts(self):
        b = books.ingest(self.conn, {"kind": "payable", "party": "Vendor", "number": "X", "issue_date": "2026-11-01", "currency": "EUR",
                                     "subtotal": "100", "tax": "21", "total": "121", "lines": [{"description": "a", "quantity": "1", "unit_price": "100"}]})
        books.add_payment(self.conn, b["id"], "21")
        was = [r[2:] for part in self.dump()[:3] for r in part]
        b = books.update_invoice(self.conn, b["id"], {"currency": "KWD"}, "Noor")
        self.assertEqual((b["total_cents"], [r[2:] for part in self.dump()[:3] for r in part]), (121000, was))
        b = books.update_invoice(self.conn, b["id"], {"total": "121.5", "currency": "EUR"}, "Noor")
        self.assertEqual((b["total_cents"], b["subtotal_cents"], b["balance_cents"]), (12150, 10000, 10050))

    def test_books_from_before_keep_their_value(self):
        self.bill(subtotal="1.23", tax="0.06", total="1.29", lines=[{"description": "Tea", "quantity": "1", "unit_price": "1.23"}])
        eur = self.bill("E-1", currency="EUR", subtotal="10", tax="2", total="12", lines=[])
        self.line("-3.700", "-1.290", "-1.290")
        books.match_txn(self.conn, 1, eur["id"], rate="0.31")
        books.match_txn(self.conn, 2, 1)
        data = {"customer": {"name": "Blue Fern"}, "lines": [{"description": "Rent", "unit_price": "1.23", "tax_rate": "5"}]}
        books.create_order(self.conn, {"type": "quote", **data})
        inv = books.issue_invoice(self.conn, books.create_draft(self.conn, data)["id"], "Noor")
        inv_id = inv.get("invoice", inv)["id"]
        self.conn.execute("UPDATE invoices SET tax_cents = 60, total_cents = 1290 WHERE id = ?", (inv_id,))  # as 0.3.0 rounded it
        self.conn.execute("UPDATE orders SET tax_cents = 60, total_cents = 1290")
        books.create_journal(self.conn, {"date": "2026-01-01", "memo": "Start", "lines": [
            {"account": "1000", "debit": "5.5"}, {"account": "3000", "credit": "5.5"}]})
        before = self.dump()
        # back to how 0.3.0 stored it
        kwd = "currency = 'KWD'"
        for table, columns, where in (
                ("line_items", "unit_price amount", f"invoice_id IN (SELECT id FROM invoices WHERE {kwd})"),
                ("payments", "amount", f"invoice_id IN (SELECT id FROM invoices WHERE {kwd})"), ("payments", "bank book", "1"),
                ("order_lines", "unit_price amount", "1"), ("orders", "subtotal tax total", kwd), ("invoices", "subtotal tax total", kwd),
                ("journal_lines", "amount", kwd), ("bank_transactions", "amount", kwd)):
            self.conn.execute(f"UPDATE {table} SET " + ", ".join(f"{c}_cents = {c}_cents / 10" for c in columns.split()) + f" WHERE {where}")
        for n, (amount, count) in enumerate(((-370, 1), (-129, 1), (-129, 2)), 1):
            self.conn.execute("UPDATE bank_transactions SET fingerprint = ? WHERE id = ?",
                              (f"{self.acct}|2026-12-01|{amount}||x||{count}", n))
        self.conn.execute("PRAGMA user_version = 0")
        self.conn.commit()
        for _ in range(2):  # the second time it must change nothing
            with contextlib.closing(books.connect(self.db)) as conn:
                self.assertEqual(self.dump(conn), before)
                self.assertEqual(conn.execute("SELECT total_cents FROM invoices WHERE id = 1").fetchone()[0], 1290)
                self.assertEqual(books.show_invoice(conn, inv_id)["rates"][0]["tax_cents"], 60)  # still what we sent
                self.assertIn("KWD 0.060", books.render_invoice(conn, inv_id))
        again = self.line("-1.290", "-1.290", "-3.701", "-1.294")  # two were there; 3.701 was kept as 3.70
        self.assertEqual((again["imported"], again["already_imported"]), (1, 3))

    def test_dashboard_knows_the_same_currencies(self):
        page = (ROOT / "scripts" / "dashboard.html").read_text(encoding="utf-8")
        self.assertEqual(json.loads(re.search(r"threeDecimals = (\[.*?\])", page)[1]), list(books.THREE_DECIMALS))


class LedgerTest(unittest.TestCase):
    tearDown = BooksTest.tearDown

    def setUp(self):
        StatementTest.setUp(self)  # an approved USD bill of 1416.00 (tax 216.00) and a company bank account
        self.bank = f"BANK-{self.acct}"
        books.save_account(self.conn, "6100", {"name": "Bank fees", "type": "expense"}, "Karan")

    def balances(self, **kw):
        return {(r["code"], r["currency"]): r["balance_cents"] for r in books.account_balances(self.conn, **kw)}

    def test_every_source_posts_balanced_entries(self):
        sale = books.ingest(self.conn, {**SAMPLE, "seller": {"name": COMPANY["legal_name"], "tax_id": COMPANY["tax_id"]},
                                        "buyer": {"name": "Fjord Data AS"}, "number": "S-1"})
        books.set_status(self.conn, sale["id"], "approved", "Priya")
        books.ingest(self.conn, {**SAMPLE, "number": "UNAPPROVED"})  # needs review: not in the ledger
        books.import_statement(self.conn, self.acct, {"transactions": self.lines})
        pay, fee, other = [t["id"] for t in reversed(books.list_txns(self.conn))]
        books.match_txn(self.conn, pay, self.bill["id"], "1000", "Priya")  # part of the line
        books.set_txn_ignored(self.conn, fee, "bank fee", "Priya", "6100")
        books.add_payment(self.conn, sale["id"], "100", "2026-12-02", actor="Priya")  # not via the bank: cash
        j = books.create_journal(self.conn, {"date": "2026-01-01", "memo": "Opening balance", "currency": "USD",
                                             "lines": [{"account": self.bank, "debit": "5000"},
                                                       {"account": "3000", "credit": "5000"}]})
        self.assertEqual(self.balances().get(("3000", "USD")), None)  # not approved yet
        books.set_journal_status(self.conn, j["id"], "approved", "Priya")

        b = self.balances()
        self.assertEqual(b[("2000", "USD")], 41600)            # bill 1416 - 1000 paid
        self.assertEqual(b[("1100", "USD")], 131600)           # sale 1416 - 100 cash
        self.assertEqual(b[("1200", "USD")], 21600)
        self.assertEqual(b[("2100", "USD")], 21600)
        self.assertEqual(b[("6100", "USD")], 250)
        self.assertEqual(b[("1900", "USD")], 41850)            # unexplained: 416 left of the payment line + other fee
        self.assertEqual(b[(self.bank, "USD")], 500000 - 141600 - 500)
        self.assertEqual(b[("1000", "USD")], 10000)
        tb = books.trial_balance(self.conn)["currencies"]["USD"]
        self.assertTrue(tb["balanced"])
        pl = books.profit_loss(self.conn)["currencies"]["USD"]
        self.assertEqual((pl["income_cents"], pl["expense_cents"], pl["profit_cents"]), (120000, 120250, -250))
        bs = books.balance_sheet(self.conn)["currencies"]["USD"]
        self.assertTrue(bs["balanced"])
        self.assertEqual(bs["equity"][-1]["balance_cents"], -250)  # profit to date

    def test_periods(self):
        books.import_statement(self.conn, self.acct, {"transactions": self.lines})
        self.assertEqual(books.profit_loss(self.conn, "2027-01-01")["currencies"], {})
        bs = books.balance_sheet(self.conn, self.bill["issue_date"])["currencies"]["USD"]
        self.assertEqual(bs["liability_cents"], 141600)  # the bank lines come later
        with self.assertRaisesRegex(ValueError, "on or before"):
            books.profit_loss(self.conn, "2026-12-31", "2026-01-01")

    def test_journal_must_balance_and_needs_a_person(self):
        with self.assertRaisesRegex(ValueError, "does not balance"):
            books.create_journal(self.conn, {"date": "2026-01-01", "memo": "x",
                                             "lines": [{"account": "1000", "debit": "10"}, {"account": "3000", "credit": "9"}]})
        with self.assertRaisesRegex(ValueError, "no account '9999'"):
            books.create_journal(self.conn, {"date": "2026-01-01", "memo": "x",
                                             "lines": [{"account": "9999", "debit": "10"}, {"account": "3000", "credit": "10"}]})
        j = books.create_journal(self.conn, {"date": "2026-01-01", "memo": "x",
                                             "lines": [{"account": "1000", "debit": "10"}, {"account": "3000", "credit": "10"}]})
        with self.assertRaisesRegex(ValueError, "only a person"):
            books.set_journal_status(self.conn, j["id"], "approved", "claude")
        books.set_journal_status(self.conn, j["id"], "approved", "Priya")
        books.set_journal_status(self.conn, j["id"], "rejected", "Priya")
        self.assertNotIn(("1000", "EUR"), self.balances())

    def test_accounts_on_invoices_and_chart_rules(self):
        books.update_invoice(self.conn, self.bill["id"], {"account": "6100"}, "Priya")
        b = self.balances()
        self.assertEqual((b.get(("5000", "USD")), b[("6100", "USD")]), (None, 120000))
        for code in ("1100", self.bank):
            with self.assertRaisesRegex(ValueError, "posted automatically"):
                books.update_invoice(self.conn, self.bill["id"], {"account": code}, "Priya")
        with self.assertRaisesRegex(ValueError, "system account"):
            books.save_account(self.conn, "4000", {"type": "expense"}, "Priya")
        self.assertEqual(books.save_account(self.conn, "4000", {"name": "Omzet"}, "Priya")["name"], "Omzet")
        with self.assertRaisesRegex(ValueError, "reserved"):
            books.save_account(self.conn, "BANK-9", {"name": "x", "type": "asset"}, "Priya")

    def test_cli_reports(self):
        self.assertEqual(cli(["--db", str(self.db), "report", "bs", "--to", "2026-12-31"]), 0)
        self.assertEqual(cli(["--db", str(self.db), "report", "bs", "--from", "2026-01-01"]), 1)


class ReceiptTest(unittest.TestCase):
    setUp, tearDown = BooksTest.setUp, BooksTest.tearDown
    SLIP = {"receipt": True, "seller": {"name": "Shell Station A12"}, "issue_date": "2026-12-03", "currency": "EUR",
            "total": "60.50", "tax": "10.50", "lines": [{"description": "Diesel", "amount": "50.00"}]}

    def test_cash_receipt_is_a_paid_expense(self):
        books.save_account(self.conn, "6300", {"name": "Fuel", "type": "expense"}, "Karan")
        row = books.ingest(self.conn, {**self.SLIP, "account": "6300", "paid": {"method": "cash"}})
        self.assertEqual((row["kind"], row["side_check"], row["number"]), ("payable", "receipt", "RECEIPT 2026-12-03 60.50"))
        self.assertEqual((row["payment_state"], row["flags"]), ("paid", ""))
        self.assertEqual(books.summary(self.conn)["monthly_cash"], [])  # not approved yet
        books.set_status(self.conn, row["id"], "approved", "Priya")
        self.assertEqual(books.summary(self.conn)["monthly_cash"][0]["paid_cents"], 6050)
        b = {(r["code"]): r["balance_cents"] for r in books.account_balances(self.conn)}
        self.assertEqual((b["6300"], b["1200"], b["1000"]), (5000, 1050, -6050))  # paid out of cash
        with self.assertRaisesRegex(ValueError, "duplicate"):  # the same slip again
            books.ingest(self.conn, {**self.SLIP, "paid": {"method": "cash"}})

    def test_card_receipt_waits_for_the_bank_line(self):
        row = books.ingest(self.conn, {**self.SLIP, "number": "T-88"})
        self.assertEqual((row["number"], row["payment_state"]), ("T-88", "unpaid"))

    def test_receipt_and_paid_mistakes(self):
        with self.assertRaisesRegex(ValueError, "seller is your company"):
            books.ingest(self.conn, {**self.SLIP, "seller": {"name": COMPANY["legal_name"]}})
        with self.assertRaisesRegex(ValueError, "paid:"):
            books.ingest(self.conn, {**self.SLIP, "paid": {"date": "2026-12-03"}})
        with self.assertRaisesRegex(ValueError, "number: required"):
            books.ingest(self.conn, {**SAMPLE, "number": ""})  # invoices still need their number


class MailboxTest(unittest.TestCase):
    setUp, tearDown = BooksTest.setUp, BooksTest.tearDown

    def test_preview_sorts_emailed_invoices_and_saves_nothing(self):
        mail = lambda n: f"karan@example.com:msg{n}:invoice.pdf"
        books.ingest(self.conn, {**SAMPLE, "source_email": mail(1)})
        ours = {"name": COMPANY["legal_name"], "tax_id": COMPANY["tax_id"]}
        sale = {**SAMPLE, "number": "S-1", "seller": ours, "buyer": {"name": "Client Ltd"}, "source_email": mail(4)}
        items = [{**SAMPLE, "source_email": mail(1)},                    # read before from the same email
                 {**SAMPLE, "source_email": mail(2)},                    # same bill, sent again in another email
                 {**SAMPLE, "number": "NEW-1", "source_email": mail(3)},  # a new bill
                 sale,                                                   # an invoice we sent
                 {**SAMPLE, "number": "X", "buyer": {"name": "Someone Else"}, "source_email": mail(5)}]
        out = books.mailbox_preview(self.conn, items)
        self.assertEqual([e["state"] for e in out["invoices"]], ["already entered from this email", "already in the books",
                                                                 "new", "new", "needs a look"])
        self.assertEqual([e.get("kind") for e in out["invoices"]][2:4], ["payable", "receivable"])
        self.assertEqual(out["summary"]["new payable"], 1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM invoices").fetchone()[0], 1)  # nothing saved
        with self.assertRaisesRegex(ValueError, "this email was entered already"):
            books.ingest(self.conn, {**SAMPLE, "number": "OTHER", "source_email": mail(1)})

    def test_last_check_is_remembered(self):
        self.assertIsNone(books.mailbox_last(self.conn))
        books.mailbox_done(self.conn, "2026-12-15", "karan@example.com", "claude", 3)
        last = books.mailbox_last(self.conn)
        self.assertEqual((last["through"], last["account"], last["entered"]), ("2026-12-15", "karan@example.com", 3))
        with self.assertRaisesRegex(ValueError, "through and account"):
            books.mailbox_done(self.conn, "2026-12-16", "", "claude")


class MigrationTest(unittest.TestCase):
    def test_parallel_connects_do_not_collide(self):  # the dashboard serves requests on threads
        with tempfile.TemporaryDirectory() as tmp:
            db, errors = Path(tmp) / "b.db", []
            books.connect(db).close()

            def go():
                try:
                    for _ in range(10):
                        books.connect(db).close()
                except sqlite3.Error as e:
                    errors.append(e)
            threads = [threading.Thread(target=go) for _ in range(6)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            self.assertEqual(errors, [])

    def test_old_database_gains_new_columns_and_roles(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "books.db"
            old = sqlite3.connect(db)
            old.executescript("""
              CREATE TABLE company (id INTEGER PRIMARY KEY CHECK (id = 1), legal_name TEXT NOT NULL, other_names TEXT,
                tax_id TEXT, registration_no TEXT, address TEXT, country TEXT, base_currency TEXT NOT NULL DEFAULT 'USD', email TEXT);
              CREATE TABLE parties (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, email TEXT, tax_id TEXT);
              CREATE TABLE invoices (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, party_id INTEGER NOT NULL, number TEXT NOT NULL,
                issue_date TEXT NOT NULL, due_date TEXT, currency TEXT NOT NULL DEFAULT 'USD', subtotal_cents INTEGER NOT NULL,
                tax_cents INTEGER NOT NULL DEFAULT 0, total_cents INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'needs_review',
                source_file TEXT, notes TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
              INSERT INTO parties(name) VALUES ('Vendor'), ('Customer'), ('Both');
              INSERT INTO invoices(kind, party_id, number, issue_date, subtotal_cents, total_cents) VALUES
                ('payable', 1, 'a', '2026-01-01', 1, 1), ('receivable', 2, 'b', '2026-01-01', 1, 1),
                ('payable', 3, 'c', '2026-01-01', 1, 1), ('receivable', 3, 'd', '2026-01-01', 1, 1);""")
            old.close()
            with contextlib.closing(books.connect(db)) as conn:
                self.assertEqual([c["role"] for c in books.list_contacts(conn)], ["both", "customer", "vendor"])
                self.assertEqual(len(books.list_invoices(conn)), 4)  # views rebuilt over migrated tables
                plan = conn.execute("EXPLAIN QUERY PLAN SELECT * FROM line_items WHERE invoice_id = 1").fetchone()[3]
                self.assertIn("idx_lines_invoice", plan)  # tax reports look lines up once per invoice
                self.assertEqual(books.set_company(conn, {"legal_name": "X", "tax_regime": "GST regular"}, "K")["tax_regime"], "GST regular")


class DashboardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "books.db"
        with contextlib.closing(books.connect(cls.db)) as c:
            books.set_company(c, COMPANY, "Karan")
            books.set_rules(c, "NL", NL_RULES, "claude")
            cls.inv = books.ingest(c, SAMPLE)
        (books.files_dir(cls.db) / "a.txt").write_text("original")
        cls.server = dashboard.make_server(cls.db, 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def req(self, path, body=None, ctype="application/json", host=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": ctype} if data else {})
        if host:
            r.add_header("Host", host)
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read()

    def test_page_and_api(self):
        self.assertEqual(self.req("/")[0], 200)
        code, body = self.req("/api/invoices")
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(json.loads(body)), 1)  # other tests in this class add invoices

    def test_orders_api(self):
        with contextlib.closing(books.connect(self.db)) as conn:
            o = books.create_order(conn, {"type": "quote", "customer": {"name": "Order Co"},
                                          "lines": [{"description": "x", "unit_price": "5"}]})["order"]
        self.assertEqual(self.req("/api/orders")[0], 200)
        self.assertEqual(self.req(f"/orders/{o['id']}/print")[0], 200)
        code, body = self.req(f"/api/orders/{o['id']}/status", {"status": "sent", "to": "a@b.c", "actor": "Priya"})
        self.assertEqual((code, json.loads(body)["order"]["status"]), (200, "sent"))
        code, body = self.req(f"/api/orders/{o['id']}/invoice", {"actor": "Priya"})
        self.assertEqual((code, json.loads(body)["invoice"]["order_id"]), (200, o["id"]))

    def test_recurring_and_reminder_api(self):
        with contextlib.closing(books.connect(self.db)) as conn:
            cid = books.save_contact(conn, None, {"name": "Rent Co", "role": "customer"}, "Priya")["contact"]["id"]
            rec = books.create_recurring(conn, {"customer": {"id": cid}, "every": "year", "start": str(datetime.date.today()),
                                                "lines": [{"description": "Rent {year}", "unit_price": "5"}]})
        drafts = lambda: [i for i in json.loads(self.req("/api/invoices?status=needs_review")[1]) if i["party"] == "Rent Co"]
        self.assertEqual(drafts(), [])
        self.assertEqual((self.req("/")[0], self.req("/")[0]), (200, 200))  # opening the page drafts it, once
        [draft] = drafts()
        path = f"/api/recurring/{rec['id']}/"
        self.assertEqual(self.req(path + "pause", {"actor": "claude"})[0], 400)
        self.assertEqual(json.loads(self.req(path + "pause", {"actor": "Priya"})[1])["state"], "paused")
        self.assertEqual(json.loads(self.req(path + "resume", {"actor": "Priya"})[1])["state"], "active")
        self.assertEqual(len(json.loads(self.req("/api/recurring")[1])), 1)
        self.assertEqual(self.req(f"/api/invoices/{draft['id']}/issue", {"actor": "Priya"})[0], 200)
        path = f"/api/invoices/{draft['id']}/reminded"
        self.assertEqual(self.req(path, {"to": "a@b.c", "actor": "Priya"})[0], 400)  # not overdue
        with contextlib.closing(books.connect(self.db)) as conn, conn:
            conn.execute("UPDATE invoices SET due_date = '2026-01-01' WHERE id = ?", (draft["id"],))
        code, body = self.req(path, {"to": "a@b.c", "actor": "Priya"})
        self.assertEqual((code, json.loads(body)["reminder"]["last_sent"]["to"]), (200, "a@b.c"))

    def test_only_the_dashboards_own_script_may_run(self):
        # text from an invoice that slipped past esc() still cannot run script
        with urllib.request.urlopen(self.base + "/") as r:
            page, csp = r.read(), r.headers["Content-Security-Policy"]
        script = re.search(rb'<script type="module">(.*?)</script>', page, re.S)[1]
        self.assertIn("script-src 'sha256-%s'" % base64.b64encode(hashlib.sha256(script).digest()).decode(), csp)
        self.assertNotIn("unsafe-inline", csp.split("script-src")[1].split(";")[0])

    def test_other_host_names_and_non_objects_are_refused(self):
        self.assertEqual(self.req("/api/summary", host="evil.example:8787")[0], 403)  # DNS rebinding
        self.assertEqual(self.req("/api/company", []), (400, b'{"error": "send a JSON object"}'))

    def test_approve_needs_a_real_name_and_json(self):
        path = f"/api/invoices/{self.inv['id']}/status"
        self.assertEqual(self.req(path, {"status": "approved", "actor": "claude"})[0], 400)
        self.assertEqual(self.req(path, {"status": "approved", "actor": ""})[0], 400)
        self.assertEqual(self.req(path, {"status": "approved", "actor": "Priya"}, "text/plain")[0], 415)
        code, body = self.req(path, {"status": "approved", "actor": "Priya"})
        self.assertEqual((code, json.loads(body)["invoice"]["status"]), (200, "approved"))

    def test_company_and_contacts_api(self):
        code, body = self.req("/api/company")
        self.assertEqual(json.loads(body)["legal_name"], "Tulip Trading B.V.")
        code, body = self.req("/api/contacts", {"fields": {"name": "Fjord Data AS", "role": "customer"}, "actor": "Priya"})
        self.assertEqual(code, 200)
        cid = json.loads(body)["contact"]["id"]
        code, body = self.req(f"/api/contacts/{cid}", {"fields": {"country": "Norway"}, "actor": "Priya"})
        self.assertEqual(code, 400)
        self.assertEqual(len(json.loads(self.req("/api/contacts")[1])), 2)

    def test_bank_api(self):
        code, body = self.req("/api/bank-accounts", {"party_id": None, "fields": {"iban": IBAN_B}, "actor": "Priya"})
        self.assertEqual(code, 200)
        acct = json.loads(body)["id"]
        path = f"/api/bank-accounts/{acct}/status"
        self.assertEqual(self.req(path, {"status": "verified", "note": "x", "actor": "claude"})[0], 400)
        self.assertEqual(self.req(path, {"status": "verified", "actor": "Priya"})[0], 400)
        code, body = self.req(path, {"status": "verified", "note": "bank letter", "actor": "Priya"})
        self.assertEqual((code, json.loads(body)["status"]), (200, "verified"))
        self.assertEqual(len(json.loads(self.req("/api/bank-accounts")[1])), 1)

    def test_rules_api(self):
        rules = json.loads(self.req("/api/rules")[1])
        self.assertEqual((rules[0]["country"], rules[0]["rules"]["tax_name"]), ("NL", "VAT (btw)"))

    def test_draft_issue_print_api(self):
        with contextlib.closing(books.connect(self.db)) as c:
            cust = books.save_contact(c, None, {"name": "Api Customer", "role": "customer"}, "Priya")["contact"]["id"]
        line = [{"description": "Work", "quantity": "2", "unit_price": "50", "tax_rate": "21"}]
        code, body = self.req("/api/drafts", {"fields": {"customer_id": str(cust)}, "lines": line, "actor": "Priya"})
        self.assertEqual(code, 200)
        inv = json.loads(body)["invoice"]["id"]
        code, body = self.req(f"/api/invoices/{inv}/draft", {"fields": {"customer_id": str(cust), "notes": "Thanks"},
                                                             "lines": line * 2, "actor": "Priya"})
        self.assertEqual(json.loads(body)["invoice"]["total_cents"], 24200)
        self.assertEqual(self.req(f"/api/invoices/{inv}/issue", {"actor": "claude"})[0], 400)
        code, body = self.req(f"/api/invoices/{inv}/issue", {"actor": "Priya"})
        self.assertEqual(json.loads(body)["invoice"]["issue_state"], "issued")
        code, body = self.req(f"/invoices/{inv}/print")
        self.assertEqual(code, 200)
        self.assertIn(b"Api Customer", body)

    def test_ledger_api(self):
        with contextlib.closing(books.connect(self.db)) as c:
            jid = books.create_journal(c, {"date": "2026-01-01", "memo": "Opening cash", "lines": [
                {"account": "1000", "debit": "50"}, {"account": "3000", "credit": "50"}]})["id"]
        self.assertEqual(json.loads(self.req("/api/journals")[1])[0]["id"], jid)
        path = f"/api/journals/{jid}/status"
        self.assertEqual(self.req(path, {"status": "approved", "actor": "claude"})[0], 400)
        self.assertEqual(self.req(path, {"status": "approved", "actor": "Priya"})[0], 200)
        bs = json.loads(self.req("/api/reports/bs?to=2026-12-31")[1])["currencies"]["EUR"]
        self.assertEqual((bs["asset_cents"], bs["balanced"]), (5000, True))
        self.assertEqual(self.req("/api/reports/pl?from=2026-12-31&to=2026-01-01")[0], 400)
        code, body = self.req("/api/accounts", {"code": "6200", "fields": {"name": "Rent", "type": "expense"}, "actor": "Priya"})
        self.assertEqual((code, json.loads(body)["name"]), (200, "Rent"))
        self.assertEqual(len(json.loads(self.req("/api/ledger?account=1000")[1])), 1)

    def test_bank_lines_api(self):
        with contextlib.closing(books.connect(self.db)) as c:
            acct = books.add_bank_account(c, None, {"iban": "NL91ABNA0417164300"}, "Priya")["id"]
            books.import_statement(c, acct, {"transactions": [{"date": "2026-12-01", "amount": "-9.99", "description": "x"}]})
        txn = json.loads(self.req("/api/transactions")[1])[0]["id"]
        self.assertEqual(self.req(f"/api/transactions/{txn}/ignore", {"note": "fee", "actor": "claude"})[0], 400)
        code, body = self.req(f"/api/transactions/{txn}/ignore", {"note": "fee", "actor": "Priya"})
        self.assertEqual(json.loads(body)["transaction"]["state"], "ignored")
        self.assertEqual(self.req(f"/api/transactions/{txn}/match", {"invoice_id": "", "actor": "Priya"})[0], 400)
        self.assertEqual(json.loads(self.req("/api/transactions?all=1")[1])[0]["id"], txn)

    def test_files_cannot_escape_folder(self):
        self.assertEqual(self.req("/files/a.txt"), (200, b"original"))
        self.assertEqual(self.req("/files/..%2Fbooks.db")[0], 404)
        self.assertEqual(self.req("/files/%2Fetc%2Fpasswd")[0], 404)

    def test_files_that_can_run_scripts_are_downloaded(self):  # they would run with the dashboard's access
        for name, download in (("a.pdf", False), ("a.PNG", False), ("a.txt", False), ("evil.xml", True),
                               ("evil.html", True), ("evil.svg", True), ("evil.xhtml", True), ("evil", True)):
            path = books.files_dir(self.db) / name
            if not path.exists():
                path.write_text("x")
            with urllib.request.urlopen(f"{self.base}/files/{name}") as r:
                self.assertEqual(r.headers["Content-Disposition"], "attachment" if download else None, name)
                self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")


if __name__ == "__main__":
    unittest.main()


class CreditNoteTest(unittest.TestCase):
    tearDown = BooksTest.tearDown
    customer, draft = BooksTest.customer, BooksTest.draft

    def setUp(self):
        StatementTest.setUp(self)  # an approved bill of 1416.00 from Acme Supplies, and a company bank account
        books.set_bank_status(self.conn, self.acct, "verified", "Karan", note="test setup")
        self.inv = books.issue_invoice(self.conn, self.draft()["id"], "Priya")["invoice"]  # 950 + 21% = 1149.50
        self.year = datetime.date.today().year

    def note(self, doc_type="credit_note", **data):
        return books.create_draft(self.conn, {"doc_type": doc_type, "original_id": self.inv["id"], **data})

    def test_partial_credit_note_reduces_balance_aging_ledger_and_tax(self):
        cn = self.note(lines=[{"description": "Consulting hour not delivered", "quantity": "1", "unit_price": "95",
                               "tax_rate": "21"}])
        self.assertEqual((cn["party_id"], cn["total_cents"]),
                         (self.inv["party_id"], 11495))
        self.assertEqual(books.get_row(self.conn, self.inv["id"])["balance_cents"], 114950)  # drafts do nothing
        cn = books.issue_invoice(self.conn, cn["id"], "Priya")["invoice"]
        self.assertEqual((cn["number"], cn["due_date"], cn["pay_to_account_id"], cn["balance_cents"], cn["payment_state"]),
                         (f"CN-{self.year}-0001", None, None, 0, "applied"))
        inv = books.get_row(self.conn, self.inv["id"])
        self.assertEqual((inv["credited_cents"], inv["balance_cents"], inv["payment_state"], inv["flags"]),
                         (11495, 103455, "partial", ""))
        aging = {a["kind"]: a for a in books.summary(self.conn)["aging"]}["receivable"]
        self.assertEqual((aging["open_cents"], aging["open_invoices"]), (103455, 1))
        b = {(r["code"]): r["balance_cents"] for r in books.account_balances(self.conn) if r["currency"] == "EUR"}
        self.assertEqual((b["1100"], b["4000"], b["2100"]), (103455, 85500, 17955))
        docs = {d["number"]: d for d in books.tax_report(self.conn, "2000-01-01", "2099-12-31")["documents"]}
        self.assertEqual(docs[cn["number"]]["rates"][0]["tax_cents"], -1995)
        self.assertEqual(docs[cn["number"]]["original_number"], self.inv["number"])
        page = books.render_invoice(self.conn, cn["id"])
        self.assertIn("<h1>Credit note</h1>", page)
        self.assertIn(f"For invoice: {self.inv['number']}", page)
        self.assertNotIn("Payment</strong>", page)
        self.assertEqual(books.get_invoice(self.conn, self.inv["id"])["notes_against"][0]["number"], cn["number"])

    def test_full_credit_copies_lines_and_overcredit_is_refunded(self):
        books.add_payment(self.conn, self.inv["id"], "1149.50", "2026-12-01", actor="Priya")
        cn = books.issue_invoice(self.conn, self.note()["id"], "Priya")["invoice"]  # no lines: the whole invoice
        self.assertEqual(cn["total_cents"], 114950)
        inv = books.get_row(self.conn, self.inv["id"])
        self.assertEqual(inv["balance_cents"], -114950)
        self.assertIn("a refund is owed", inv["flags"])
        books.import_statement(self.conn, self.acct, {"transactions": [
            {"date": "2026-12-05", "amount": "-1149.50", "currency": "EUR", "description": "Refund"}]})
        txn = books.list_txns(self.conn)[0]["id"]
        with self.assertRaisesRegex(ValueError, "money out can only pay a payable"):
            books.match_txn(self.conn, txn, self.inv["id"], None, "Priya")
        books.match_txn(self.conn, txn, cn["id"], None, "Priya")
        self.assertEqual(books.get_row(self.conn, self.inv["id"])["balance_cents"], 0)
        b = {(r["code"]): r["balance_cents"] for r in books.account_balances(self.conn) if r["currency"] == "EUR"}
        self.assertEqual((b.get("1100", 0), b.get("4000", 0), b["1000"] + b[f"BANK-{self.acct}"]), (0, 0, 0))

    def test_debit_note_is_owed_on_its_own(self):
        dn = self.note("debit_note", lines=[{"description": "Extra travel", "unit_price": "40", "tax_rate": "21"}])
        dn = books.issue_invoice(self.conn, dn["id"], "Priya")["invoice"]
        self.assertEqual((dn["number"], dn["balance_cents"], dn["original_number"]),
                         (f"DN-{self.year}-0001", 4840, self.inv["number"]))
        self.assertIsNotNone(dn["due_date"])
        self.assertIn("<h1>Debit note</h1>", books.render_invoice(self.conn, dn["id"]))
        self.assertEqual(books.get_row(self.conn, self.inv["id"])["balance_cents"], 114950)

    def test_note_needs_an_issued_invoice(self):
        with self.assertRaisesRegex(ValueError, "original_id: the id"):
            books.create_draft(self.conn, {"doc_type": "credit_note"})
        other = books.create_draft(self.conn, {"customer": {"id": self.inv["party_id"]},
                                               "lines": [{"description": "x", "unit_price": "1"}]})
        with self.assertRaisesRegex(ValueError, "issued here and not void"):
            books.create_draft(self.conn, {"doc_type": "credit_note", "original_id": other["id"]})
        cn = self.note()
        books.set_status(self.conn, self.inv["id"], "rejected", "Priya")
        with self.assertRaisesRegex(ValueError, "void"):
            books.issue_invoice(self.conn, cn["id"], "Priya")

    def test_invoice_with_an_active_credit_note_cannot_be_voided(self):
        cn = books.issue_invoice(self.conn, self.note()["id"], "Priya")["invoice"]
        with self.assertRaisesRegex(ValueError, f"credit note {cn['number']} still counts"):
            books.set_status(self.conn, self.inv["id"], "rejected", "Priya")
        books.set_status(self.conn, cn["id"], "rejected", "Priya")
        books.set_status(self.conn, self.inv["id"], "rejected", "Priya")
        self.assertNotIn("4000", [r["code"] for r in books.account_balances(self.conn)])  # no sales left, none negative
        vcn = books.ingest(self.conn, {**SAMPLE, "doc_type": "credit_note", "number": "CN-77",
                                       "original_number": SAMPLE["number"]})
        books.set_status(self.conn, self.bill["id"], "rejected", "Priya")
        with self.assertRaisesRegex(ValueError, "is rejected"):  # the same, in the other order
            books.set_status(self.conn, vcn["id"], "approved", "Priya")

    def test_vendor_credit_note_linked_unlinked_and_refunded(self):
        vcn = {**SAMPLE, "doc_type": "credit_note", "number": "CN-77", "original_number": SAMPLE["number"],
               "subtotal": "100", "tax": "18", "total": "118", "lines": []}
        row = books.ingest(self.conn, vcn)
        self.assertEqual((row["original_id"], row["flags"]), (self.bill["id"], ""))
        books.set_status(self.conn, row["id"], "approved", "Priya")
        self.assertEqual(books.get_row(self.conn, self.bill["id"])["balance_cents"], 141600 - 11800)
        loose = books.ingest(self.conn, {**vcn, "number": "CN-78", "original_number": "NOPE-1"})
        self.assertIn("WARN original invoice: NOPE-1 is not in the books", loose["flags"])
        self.assertIn("not linked to the invoice it corrects", loose["flags"])
        books.set_status(self.conn, loose["id"], "approved", "Priya")
        loose = books.get_row(self.conn, loose["id"])
        self.assertEqual((loose["balance_cents"], loose["payment_state"]), (-11800, "open credit"))
        books.import_statement(self.conn, self.acct, {"transactions": [
            {"date": "2026-12-05", "amount": "118.00", "currency": loose["currency"], "description": "Refund CN-78"}]})
        txn = books.list_txns(self.conn)[0]["id"]
        self.assertEqual(books.suggest_matches(self.conn, txn)[0]["invoice"]["id"], loose["id"])
        books.match_txn(self.conn, txn, loose["id"], None, "Priya")
        self.assertEqual(books.get_row(self.conn, loose["id"])["payment_state"], "refunded")
        cash = {(m["kind"]): m["paid_cents"] for m in books.summary(self.conn)["monthly_cash"]}
        self.assertEqual(cash["payable"], -11800)
        self.assertEqual(sum(r["amount_cents"] for r in books.ledger_entries(self.conn)), 0)


QR_CODES = (("upi://pay?pa=asha@okicici&am=1180.00&cu=INR", 33, "1c48636192542dfa"),
            ("x" * 130, 49, "501dad71471be203"),
            ("\u0906\u0936\u093e " * 30, 69, "7e01968a710d4d46"))


class PayFromInvoiceTest(unittest.TestCase):
    setUp, tearDown, customer, draft = BooksTest.setUp, BooksTest.tearDown, BooksTest.customer, BooksTest.draft

    def test_qr_codes_are_unchanged(self):
        # Made once and read back with two independent QR readers, at every size. If you change qr.py, scan again.
        for text, size, digest in QR_CODES:
            rows = qr.matrix(text)
            self.assertEqual((len(rows), hashlib.sha256(bytes(v for r in rows for v in r)).hexdigest()[:16]), (size, digest))
        with self.assertRaisesRegex(ValueError, "too long"):
            qr.matrix("x" * 667)

    def account(self, **extra):
        return books.add_bank_account(self.conn, None, {"account_number": "123456789", "bank_code": "HDFC0000001", **extra}, "claude")

    def test_upi_qr_has_the_open_amount_and_number(self):
        acct = self.account(upi_id="tulip@okhdfc", currency="INR", account_holder="Tulip & Co")
        link = "upi://pay?pa=tulip@okhdfc&pn=Tulip%20%26%20Co&am={}&cu=INR&tn=" + f"INV-{datetime.date.today().year}-0001"
        page = lambda: books.render_invoice(self.conn, inv["id"])
        inv = self.draft(currency="INR")
        self.assertNotIn("UPI", page())  # a draft cannot be paid
        inv = books.issue_invoice(self.conn, inv["id"], "Priya")["invoice"]
        self.assertNotIn("UPI", page())  # not verified by a person yet
        books.set_bank_status(self.conn, acct["id"], "verified", "Priya", "bank app")
        self.assertIn(qr.svg(link.format("1149.50"), "UPI payment QR code"), page())
        self.assertIn("INR 1,149.50 · tulip@okhdfc", page())
        books.add_payment(self.conn, inv["id"], "149.50", actor="Priya")
        self.assertIn(qr.svg(link.format("1000.00"), "UPI payment QR code"), page())
        books.add_payment(self.conn, inv["id"], "1000", actor="Priya")
        self.assertNotIn("UPI", page())  # paid

    def test_upi_only_on_rupee_invoices(self):
        books.set_bank_status(self.conn, self.account(upi_id="tulip@okhdfc")["id"], "verified", "Priya", "bank app")
        inv = books.issue_invoice(self.conn, self.draft()["id"], "Priya")["invoice"]
        self.assertNotIn("UPI", books.render_invoice(self.conn, inv["id"]))  # EUR

    def test_a_new_upi_id_needs_a_person_again(self):
        acct = self.account()
        books.set_bank_status(self.conn, acct["id"], "verified", "Priya", "bank app")
        acct2 = self.account(upi_id="thief@bank")
        self.assertEqual((acct2["id"], acct2["upi_id"], acct2["status"], acct2["verified_by"]), (acct["id"], "thief@bank", "unverified", None))
        with self.assertRaisesRegex(ValueError, "already on file"):
            self.account(upi_id="thief@bank")
        with self.assertRaisesRegex(ValueError, "name@bank"):
            self.account(upi_id="tulip")
        with self.assertRaisesRegex(ValueError, "only for your own"):
            books.add_bank_account(self.conn, self.customer()["id"], {"account_number": "1", "upi_id": "a1@bank"}, "Priya")

    def test_payment_link_is_added_by_a_person(self):
        inv = self.draft()
        url = "https://buy.stripe.com/test?a=1&b=2"
        with self.assertRaisesRegex(ValueError, "issued"):
            books.set_payment_link(self.conn, inv["id"], url, "Priya")
        books.issue_invoice(self.conn, inv["id"], "Priya")
        with self.assertRaisesRegex(ValueError, "only a person"):
            books.set_payment_link(self.conn, inv["id"], url, "claude")
        for bad in ("http://pay.example/x", "javascript:alert(1)", 'https://pay.example/"onclick=x', "https://pay.example/ x"):
            with self.assertRaisesRegex(ValueError, "https"):
                books.set_payment_link(self.conn, inv["id"], bad, "Priya")
        d = books.set_payment_link(self.conn, inv["id"], url, "Priya")
        self.assertEqual((d["invoice"]["payment_url"], d["history"][0]["action"]), (url, "payment link set"))
        self.assertIn('<a href="https://buy.stripe.com/test?a=1&amp;b=2">', books.render_invoice(self.conn, inv["id"]))
        books.set_payment_link(self.conn, inv["id"], "", "Priya")
        self.assertNotIn("Pay online", books.render_invoice(self.conn, inv["id"]))


class LockTest(unittest.TestCase):
    tearDown = BooksTest.tearDown

    def setUp(self):
        StatementTest.setUp(self)  # an approved bill of 1416.00 of 2026-11-28, and a company bank account

    def lock(self, until="2026-11-30", actor="Priya", note=None):
        return books.set_lock(self.conn, until, actor, note)

    def ledger(self):
        return [tuple(r) for r in self.conn.execute(
            """SELECT entry_date, source, source_id, currency, account_code, amount_cents, account_type FROM ledger
               WHERE entry_date <= '2026-11-30' ORDER BY 1, 2, 3, 5, 6""")]

    def test_nothing_that_counts_in_a_locked_period_can_change(self):
        conn, bill = self.conn, self.bill["id"]
        books.save_account(conn, "6100", {"name": "Bank fees", "type": "expense"}, "Priya")
        statement = lambda day, amount: {"transactions": [{"date": day, "amount": amount, "currency": "USD", "description": "x" + amount}]}
        old_line, old_fee = [books.import_statement(conn, self.acct, statement("2026-11-29", a))["ids"][0] for a in ("-1000.00", "-5.00")]
        books.set_txn_ignored(conn, old_fee, "fee", "Priya", "6100")
        paid = books.match_txn(conn, old_line, bill, "400", "Priya")["payments"][0]["id"]
        entry = lambda day: {"date": day, "memo": "m", "lines": [{"account": "3000", "debit": 1}, {"account": "4000", "credit": 1}]}
        done, waiting = [books.create_journal(conn, entry("2026-11-30"))["id"] for _ in range(2)]
        books.set_journal_status(conn, done, "approved", "Priya")
        prepaid = books.ingest(conn, {**SAMPLE, "number": "DEC", "issue_date": "2026-12-01", "paid": {"method": "cash", "date": "2026-11-30"}})["id"]
        draft = books.create_draft(conn, {"customer": {"name": "C"}, "lines": [{"description": "x", "unit_price": "5"}]})["id"]
        books.add_payment(conn, draft, "5", "2026-11-30", actor="Priya")
        left = self.lock()["left_open"]
        self.assertEqual(left, {"invoices to review": 0, "bank lines to match": 1, "journal entries to approve": 1})
        late = books.ingest(conn, {**SAMPLE, "number": "LATE", "receipt": True, "paid": {"method": "cash", "date": "2026-11-28"}})
        self.assertIn("locked period", late["flags"])  # read in, but it does not count yet
        before = self.ledger()
        for what, change in {
            "edit": lambda: books.update_invoice(conn, bill, {"total": "9"}, "Priya"),
            "move out": lambda: books.update_invoice(conn, bill, {"issue_date": "2026-12-05"}, "Priya"),
            "reject": lambda: books.set_status(conn, bill, "rejected", "Priya"),
            "approve late": lambda: books.set_status(conn, late["id"], "approved", "Priya"),
            "approve one paid in it": lambda: books.set_status(conn, prepaid, "approved", "Priya"),
            "issue one paid in it": lambda: books.issue_invoice(conn, draft, "Priya"),
            "pay": lambda: books.add_payment(conn, bill, "1", "2026-11-30", actor="Priya"),
            "remove payment": lambda: books.delete_payment(conn, paid, "Priya"),
            "match": lambda: books.match_txn(conn, old_line, bill, "1", "Priya"),
            "ignore": lambda: books.set_txn_ignored(conn, old_fee, "", "Priya"),
            "import": lambda: books.import_statement(conn, self.acct, statement("2026-11-30", "-7.00")),
            "new journal": lambda: books.create_journal(conn, entry("2026-11-01")),
            "approve journal": lambda: books.set_journal_status(conn, waiting, "approved", "Priya"),
            "reject journal": lambda: books.set_journal_status(conn, done, "rejected", "Priya"),
            "retype account": lambda: books.save_account(conn, "6100", {"type": "asset"}, "Priya"),
        }.items():
            with self.subTest(what), self.assertRaisesRegex(ValueError, "locked period"):
                change()
        self.assertEqual(self.ledger(), before)
        # What belongs to the open period still works.
        self.assertEqual(books.import_statement(conn, self.acct, statement("2026-11-29", "-5.00"))["already_imported"], 1)
        new = books.import_statement(conn, self.acct, statement("2026-12-01", "-50.00"))["ids"][0]
        books.match_txn(conn, new, bill, None, "Priya")
        books.update_invoice(conn, late["id"], {"issue_date": "2026-12-02"}, "Priya")  # a misread date can be fixed
        books.save_account(conn, "6100", {"name": "Fees"}, "Priya")
        books.set_journal_status(conn, waiting, "rejected", "Priya")
        self.assertEqual(self.ledger(), before)

    def test_only_a_person_unlocks_and_says_why(self):
        with self.assertRaisesRegex(ValueError, "only a person"):
            self.lock(actor="claude")
        with self.assertRaisesRegex(ValueError, "cannot set"):
            books.set_company(self.conn, {"locked_until": "2026-11-30"}, "claude")
        with self.assertRaisesRegex(ValueError, "before today"):
            self.lock("2099-01-01")
        self.lock()
        for until in ("2026-10-31", ""):
            with self.assertRaisesRegex(ValueError, "why"):
                self.lock(until)
        self.assertIsNone(self.lock("", note="late bill from Acme")["locked_until"])
        books.set_status(self.conn, self.bill["id"], "rejected", "Priya")
        self.assertEqual([r[0] for r in self.conn.execute("SELECT action FROM audit_log WHERE action LIKE 'period%' ORDER BY id")],
                         ["period locked", "period unlocked"])


class LanguageTest(unittest.TestCase):
    setUp, tearDown = BooksTest.setUp, BooksTest.tearDown

    def test_every_translation_fits_its_text(self):
        holes = lambda text: sorted(re.findall(r"\{\w+\}", text))
        for code, lang in books.LANGUAGES.items():
            self.assertTrue(lang["name"], code)
            for part in ("invoice", "dashboard"):
                for text, translated in lang[part].items():
                    with self.subTest(code, text=text):
                        self.assertTrue(translated)
                        self.assertEqual(holes(text), holes(translated))

    def issued(self, **contact):
        conn = self.conn
        acct = books.add_bank_account(conn, None, {"iban": IBAN_B, "currency": "EUR"}, "Karan")["id"]
        books.set_bank_status(conn, acct, "verified", "Karan", "checked")
        c = books.save_contact(conn, None, {"name": "Müller & Söhne", "role": "customer", **contact}, "Karan")["contact"]["id"]
        d = books.create_draft(conn, {"customer": {"id": c}, "currency": "EUR", "due_date": "2099-01-31",
                                      "lines": [{"description": "Total", "unit_price": "1000", "tax_rate": "21"}]})["id"]
        self.assertIsNone(books.get_invoice(conn, d)["share"])  # a draft is not for sending
        return books.issue_invoice(conn, d, "Karan")["invoice"]

    def test_invoice_in_the_customers_language(self):
        i = self.issued(language="DE", phone="+49 (151) 234-56789")
        page = books.render_invoice(self.conn, i["id"])
        for text in ('<html lang="de" dir="ltr">', " / Rechnung</h1>", "Fällig am: 2099-01-31", "USt. 21% auf EUR 1,000.00", "Gesamtbetrag"):
            self.assertIn(text, page)
        self.assertIn("<td>Total</td>", page)  # what the user wrote is never translated
        books.set_payment_link(self.conn, i["id"], "https://pay.example/x?a=1&b=2", "Karan")
        share = books.get_invoice(self.conn, i["id"])["share"]
        self.assertIn(f"Rechnung {i['number']} von", share["text"])
        self.assertIn("Online bezahlen: https://pay.example/x?a=1&b=2", share["text"])
        url = urllib.parse.urlparse(share["whatsapp"])
        self.assertEqual((url.netloc, url.path), ("wa.me", "/4915123456789"))
        self.assertEqual(urllib.parse.parse_qs(url.query), {"text": [share["text"]]})
        books.mark_sent(self.conn, i["id"], "+4915123456789", "Karan")
        row = {**books.get_row(self.conn, i["id"]), "days_overdue": 3, "party_email": "m@example.com"}
        self.assertEqual(books.reminder(self.conn, row)["to"], "m@example.com")  # an email never goes to a phone number
        books.set_status(self.conn, i["id"], "rejected", "Karan")
        self.assertIsNone(books.get_invoice(self.conn, i["id"])["share"])

    def test_english_stays_and_bad_contact_details_are_refused(self):
        i = self.issued()
        page = books.render_invoice(self.conn, i["id"])
        self.assertIn('<html lang="en" dir="ltr">', page)
        self.assertNotIn(" / ", page[page.index("<body>"):page.index("<table")].replace("VAT / tax ID", ""))
        self.assertTrue(books.get_invoice(self.conn, i["id"])["share"]["whatsapp"].startswith("https://wa.me/?text="))
        for field, value in (("phone", "0151 23456789"), ("phone", "+49 call me"), ("language", "xx")):
            with self.subTest(value), self.assertRaisesRegex(ValueError, field):
                books.save_contact(self.conn, i["party_id"], {field: value}, "Karan")


class RecurringTest(unittest.TestCase):
    setUp, tearDown, customer = BooksTest.setUp, BooksTest.tearDown, BooksTest.customer

    def add(self, **extra):
        return books.create_recurring(self.conn, {
            "customer": extra.pop("customer", None) or {"id": self.customer()["id"]}, "every": "month", "start": str(self.months_ago(2)),
            "lines": [{"description": "Rent {month} {year}", "unit_price": "500", "tax_rate": "21"}], **extra})

    def months_ago(self, n):
        day = datetime.date.today().replace(day=1)
        for _ in range(n):
            day = (day - datetime.timedelta(days=1)).replace(day=1)
        return day

    def test_schedule_keeps_the_day_it_started_on(self):
        d, seen = datetime.date(2027, 1, 31), []
        for _ in range(3):
            d = books.next_occurrence(datetime.date(2027, 1, 31), "month", d)
            seen.append(str(d))
        self.assertEqual(seen, ["2027-02-28", "2027-03-31", "2027-04-30"])
        nxt = lambda *a: str(books.next_occurrence(datetime.date(*a[:3]), a[3], datetime.date(*a[:3])))
        self.assertEqual(nxt(2026, 11, 30, "quarter"), "2027-02-28")
        self.assertEqual(nxt(2028, 2, 29, "year"), "2029-02-28")
        self.assertEqual(nxt(2026, 12, 28, "week"), "2027-01-04")

    def test_due_dates_become_drafts_once(self):
        rec = self.add()
        self.assertEqual((rec["total_cents"], rec["currency"], rec["state"]), (60500, "EUR", "active"))
        drafts = books.run_recurring(self.conn)["drafts"]
        self.assertEqual([d["issue_date"] for d in drafts], [str(self.months_ago(n)) for n in (2, 1, 0)])
        self.assertEqual({(d["issue_state"], d["status"], d["total_cents"]) for d in drafts}, {("draft", "needs_review", 60500)})
        line = books.get_invoice(self.conn, drafts[0]["id"])["lines"][0]["description"]
        self.assertEqual(line, f"Rent {self.months_ago(2):%B %Y}")
        self.assertEqual(books.run_recurring(self.conn), {"drafts": [], "errors": []})
        self.assertGreater(books.get_recurring(self.conn, rec["id"])["next_date"], str(datetime.date.today()))

    def test_pause_skips_and_until_ends(self):
        rec = self.add(until=str(self.months_ago(1)))
        books.pause_recurring(self.conn, rec["id"], True, "Priya")
        self.assertEqual(books.run_recurring(self.conn)["drafts"], [])
        self.conn.execute("UPDATE recurring SET paused = 0")
        self.conn.commit()
        self.assertEqual(len(books.run_recurring(self.conn)["drafts"]), 2)
        self.assertEqual(books.get_recurring(self.conn, rec["id"])["state"], "ended")
        self.conn.execute("UPDATE recurring SET until = NULL, paused = 1, next_date = start_date")
        self.conn.commit()
        self.assertGreaterEqual(books.pause_recurring(self.conn, rec["id"], False, "Priya")["next_date"],
                                str(datetime.date.today()))  # the months it was paused are not billed

    def test_one_that_fails_does_not_stop_the_others(self):
        bad = self.add()["id"]
        good = books.create_recurring(self.conn, {"customer": {"id": self.conn.execute("SELECT MAX(id) FROM parties").fetchone()[0]},
            "every": "year", "start": str(datetime.date.today()), "lines": [{"description": "Domain", "unit_price": "10"}]})["id"]
        self.conn.execute("UPDATE recurring SET draft = json_set(draft, '$.currency', 'nonsense') WHERE id = ?", (bad,))
        self.conn.commit()
        out = books.run_recurring(self.conn)
        self.assertEqual(([d["total_cents"] for d in out["drafts"]], [e["recurring_id"] for e in out["errors"]]), ([1000], [bad]))
        self.assertNotEqual(good, bad)

    def test_what_cannot_repeat_is_refused(self):
        c = {"id": self.customer()["id"]}
        self.assertEqual(self.add(customer=c)["party_id"], c["id"])
        for extra, msg in (({"every": "day"}, "every"), ({"start": None}, "start"), ({"start": "2001-01-01"}, "year ago"),
                           ({"due_date": "2027-01-01"}, "leave out due_date"), ({"customer": {"name": "New"}}, "contact"),
                           ({"lines": []}, "at least one line"), ({"until": "2001-01-01"}, "before start")):
            with self.assertRaisesRegex(ValueError, msg):
                self.add(**{"customer": c, **extra})
        self.assertEqual(len(books.list_recurring(self.conn)), 1)

    def test_reminder_for_overdue_customer_invoices_only(self):
        inv = books.create_draft(self.conn, {"customer": {"id": self.customer(email="ap@fjord.example")["id"]},
                                             "lines": [{"description": "x", "unit_price": "1000"}]})
        inv = books.issue_invoice(self.conn, inv["id"], "Priya")
        self.assertIsNone(inv["reminder"])  # due in 14 days
        inv_id = inv["invoice"]["id"]
        with self.assertRaisesRegex(ValueError, "overdue"):
            books.mark_reminded(self.conn, inv_id, "ap@fjord.example", "Priya")
        bill = books.ingest(self.conn, {**SAMPLE, "issue_date": "2026-01-01", "due_date": "2026-01-02"})
        books.set_status(self.conn, bill["id"], "approved", "Priya")  # overdue, but we owe this one
        self.conn.execute("UPDATE invoices SET due_date = date('now', 'localtime', '-5 days') WHERE id = ?", (inv_id,))
        self.conn.commit()
        books.add_payment(self.conn, inv_id, "400", actor="Priya")
        [r] = books.list_reminders(self.conn)
        self.assertEqual((r["id"], r["to"], r["last_sent"]), (inv_id, "ap@fjord.example", None))
        for text in (inv["invoice"]["number"], "EUR 1,000.00", "5 days ago", "EUR 600.00 of it is still open"):
            self.assertIn(text, r["body"])
        sent = books.mark_reminded(self.conn, inv_id, "ap@fjord.example", "Priya")["reminder"]["last_sent"]
        self.assertEqual(sent["to"], "ap@fjord.example")
        books.add_payment(self.conn, inv_id, "600", actor="Priya")
        self.assertEqual(books.list_reminders(self.conn), [])


class OrderTest(unittest.TestCase):
    tearDown = BooksTest.tearDown
    customer = BooksTest.customer

    def setUp(self):
        BooksTest.setUp(self)
        self.year = datetime.date.today().year

    def test_quote_becomes_a_draft_invoice(self):
        q = books.create_order(self.conn, {"type": "quote", "customer": {"id": self.customer()["id"]},
                                           "valid_until": "2027-01-31", "lines": [
            {"description": "Consulting", "quantity": "10", "unit_price": "95", "tax_rate": "21"}]})["order"]
        self.assertEqual((q["number"], q["total_cents"], q["status"]), (f"Q-{self.year}-0001", 114950, "open"))
        self.assertEqual(books.summary(self.conn)["aging"], [])  # a quote is owed by nobody
        with self.assertRaisesRegex(ValueError, "to: who"):
            books.set_order_status(self.conn, q["id"], "sent", "Priya")
        books.set_order_status(self.conn, q["id"], "sent", "Priya", "fjord@example.com")
        d = books.invoice_from_quote(self.conn, q["id"])
        inv = d["invoice"]
        self.assertEqual((inv["issue_state"], inv["total_cents"], inv["order_id"], inv["party_id"]),
                         ("draft", 114950, q["id"], q["party_id"]))
        self.assertIn(q["number"], inv["notes"])
        o = books.get_order(self.conn, q["id"])
        self.assertEqual((o["order"]["status"], o["invoices"][0]["id"]), ("accepted", inv["id"]))
        self.assertIn("<h1>Quote</h1>", books.render_order(self.conn, q["id"]))
        books.set_order_status(self.conn, q["id"], "declined", "Priya")
        with self.assertRaisesRegex(ValueError, "declined"):
            books.invoice_from_quote(self.conn, q["id"])

    def test_bill_is_matched_against_its_purchase_order(self):
        po = books.create_order(self.conn, {"type": "purchase_order", "vendor": {"name": SAMPLE["seller"]["name"]},
                                            "currency": SAMPLE["currency"], "lines": [
            {"description": l["description"], "quantity": l.get("quantity"), "unit_price": l.get("unit_price"),
             "tax_rate": "18"} for l in SAMPLE["lines"]]})["order"]
        self.assertTrue(po["number"].startswith(f"PO-{self.year}-"))
        self.assertIn("put our order number", books.render_order(self.conn, po["id"]))
        same = books.ingest(self.conn, {**SAMPLE, "po_number": po["number"].lower()})
        self.assertEqual((same["order_id"], same["flags"]), (po["id"], ""))
        dear = dict(SAMPLE["lines"][0], unit_price=str(float(SAMPLE["lines"][0]["unit_price"]) + 1), amount=None)
        extra = {"description": "Rush delivery", "amount": "50"}
        off = books.ingest(self.conn, {**SAMPLE, "number": "2", "po_number": po["number"],
                                       "lines": [dear, extra], "subtotal": None})
        self.assertIn("unit price", off["flags"]); self.assertIn("not on the PO: Rush delivery", off["flags"])
        self.assertIn("billed", off["flags"])  # two bills now exceed the order
        books.set_checks(self.conn, off["id"], {"checks": [{"rule": "rate", "result": "pass"}]}, "claude")
        self.assertIn("not on the PO", books.get_row(self.conn, off["id"])["flags"])  # tax checks keep the PO check
        lost = books.ingest(self.conn, {**SAMPLE, "number": "3", "po_number": "PO-9999"})
        self.assertIn("PO-9999 is not one of your purchase orders", lost["flags"])
        books.update_invoice(self.conn, lost["id"], {"po_number": po["number"]}, "Priya")
        self.assertEqual(books.get_row(self.conn, lost["id"])["order_id"], po["id"])
        with self.assertRaisesRegex(ValueError, "matched against the vendor's bill"):
            books.invoice_from_quote(self.conn, po["id"])

    def test_correct_bill_gets_no_purchase_order_warning(self):
        lines = [{"description": "Cable", "quantity": "5", "unit_price": "10"},
                 {"description": "Cable", "quantity": "2", "unit_price": "20"}]  # one item, two prices
        po = books.create_order(self.conn, {"type": "purchase_order", "vendor": {"name": SAMPLE["seller"]["name"]},
                                            "currency": SAMPLE["currency"], "lines": lines})["order"]
        data = {**SAMPLE, "po_number": po["number"], "subtotal": "90", "tax": "0", "total": "90", "lines": lines}
        bill = books.ingest(self.conn, data)
        self.assertEqual(bill["flags"], "")
        books.set_order_status(self.conn, po["id"], "closed", "Priya")
        books.update_invoice(self.conn, bill["id"], {"notes": "paid by card"}, "Priya")
        self.assertEqual(books.get_row(self.conn, bill["id"])["flags"], "")
        late = books.ingest(self.conn, {**data, "number": "late", "lines": [{**lines[0], "unit_price": "12"}, {**lines[1], "quantity": "3"}]})
        for text in ("the PO is closed", "unit price 12.00", "quantity 3, PO ordered 2"):
            self.assertIn(text, late["flags"])
        books.update_invoice(self.conn, late["id"], {"notes": "x"}, "Priya")
        self.assertIn("the PO is closed", books.get_row(self.conn, late["id"])["flags"])

    def test_quote_prints_codes_and_units(self):
        books.set_company(self.conn, {"registration_no": "KVK 12345678"}, "Priya")
        q = books.create_order(self.conn, {"type": "quote", "customer": {"name": "Fern"}, "lines": [
            {"description": "Pipe", "code": "7306", "quantity": "10", "unit": "NOS", "unit_price": "4"}]})["order"]
        page = books.render_order(self.conn, q["id"])
        for text in ("7306", "10 NOS", "KVK 12345678"):
            self.assertIn(text, page)

    def test_cli(self):
        f = Path(self.tmp.name) / "q.json"
        f.write_text(json.dumps({"type": "quote", "customer": {"name": "Blue Fern"},
                                 "lines": [{"description": "x", "unit_price": "1"}]}))
        self.assertEqual(cli(["--db", str(self.db), "order", str(f)]), 0)
        self.assertEqual(cli(["--db", str(self.db), "orders"]), 0)
        self.assertEqual(cli(["--db", str(self.db), "quoteinvoice", "1"]), 0)
        self.assertEqual(len(books.list_orders(self.conn)), 1)
