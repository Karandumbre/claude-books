"""Moving books in and out: the CSV round trip, Tally XML, and files from other tools."""
import contextlib
import io
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import books  # noqa: E402
import transfer  # noqa: E402

GST = "CGST 50, SGST 50"


class TransferTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = self.new_books("a")

    def new_books(self, name):
        conn = books.connect(Path(self.tmp.name) / name / "books.db")
        self.addCleanup(conn.close)
        books.set_company(conn, {"legal_name": "Sharma Traders", "country": "IN", "base_currency": "INR"}, "Asha")
        return conn

    def put(self, text, name="in.csv"):
        path = Path(self.tmp.name) / name
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
        return path

    def files(self, conn, *period):
        data, self.notes = transfer.export_zip(conn, *period)
        path = self.put(data, "out.zip")
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return path, {n: z.read(n) for n in z.namelist()}

    def fill(self):
        """Books with every field in use, and text that tries to break a CSV or a spreadsheet."""
        c = self.conn
        books.save_account(c, "6100", {"name": "Rent, rates", "type": "expense"}, "Asha")
        books.save_account(c, "4000", {"name": "Sales", "type": "income"}, "Asha")
        books.save_contact(c, None, {"name": "गुप्ता स्टोर्स", "role": "customer", "tax_id": "27AAAAA0000A1Z5", "country": "IN",
                                     "email": "g@example.in", "address": 'Shop 4, "Main" Road\nPune', "currency": "INR",
                                     "payment_terms_days": "30", "notes": "'quoted'", "peppol_id": "0106:123", "phone": "+91 98765 43210", "language": "de"}, "Asha")
        books.save_contact(c, None, {"name": "=HYPERLINK(1)", "role": "both", "notes": "-5 is not a formula"}, "Asha")

        def add(**d):
            paid = d.pop("pay", ())
            inv = books.ingest(c, d)["id"]
            books.set_status(c, inv, "approved", "Asha")
            for amount, day, method, ref in paid:
                books.add_payment(c, inv, amount, day, method, ref, "Asha")
            return inv
        self.sale = add(
            kind="receivable", party="गुप्ता स्टोर्स", number="S/001", issue_date="2026-04-05", due_date="2026-05-05", subtotal="1000.01",
            tax="180.01", total="1180.02", tax_split=GST, place_of_supply="27 Maharashtra", tax_scenario="within the state",
            notes="line 1\nline 2", lines=[
                {"description": "@SUM(A1) rice", "quantity": "2.125", "unit_price": "400", "amount": "850.01", "tax_rate": "18",
                 "code": "1006", "unit": "KGS"}, {"description": "Free sample", "amount": "0", "unit_price": "0"},
                {"description": "Delivery", "amount": "150.00", "tax_rate": "18"}],
            pay=[("500", "2026-04-20", "UPI", "+91 ref"), ("500", "2026-04-20", "UPI", "+91 ref")])
        add(kind="receivable", party="गुप्ता स्टोर्स", number="CN/1", doc_type="credit_note", original_number="S/001",
            issue_date="2026-04-04", tax="18", total="118", tax_split=GST)  # dated before its invoice on purpose
        add(kind="payable", party="=HYPERLINK(1)", number="-77", issue_date="2026-04-10", tax="18", total="118", account="6100",
            reverse_charge=True, pay=[("118", "2026-04-11", "cash", None)])
        add(kind="payable", party="=HYPERLINK(1)", number="USD-1", issue_date="2026-04-12", total="10", currency="USD")
        books.ingest(c, {"kind": "payable", "party": "Late Ltd", "number": "R1", "issue_date": "2026-04-13", "total": "5"})

    def test_csv_round_trip_keeps_every_field(self):
        self.fill()
        path, first = self.files(self.conn)
        other = self.new_books("b")
        self.assertEqual(transfer.import_file(other, path, check=True)["added"]["invoices"], 4)
        self.assertEqual(books.list_invoices(other), [])  # checking saves nothing
        out = transfer.import_file(other, path)
        self.assertEqual((out["not_imported"], out["added"]),
                         ([], {"accounts": 1, "contacts": 3, "invoices": 4, "payments": 3}))
        self.assertEqual({r["status"] for r in books.list_invoices(other)}, {"needs_review"})  # a person still approves
        for r in books.list_invoices(other):
            books.set_status(other, r["id"], "approved", "Asha")
        second = self.files(other)[1]
        for name in ("accounts.csv", "contacts.csv", "invoices.csv", "invoice_lines.csv", "payments.csv"):
            self.assertEqual(first[name].decode("utf-8-sig"), second[name].decode("utf-8-sig"), name)
        again = transfer.import_file(other, path)  # the same file twice adds nothing, payments included
        self.assertEqual((again["added"], len(again["not_imported"])),
                         ({"accounts": 0, "contacts": 0, "invoices": 0, "payments": 0}, 4))

    def test_no_cell_can_run_as_a_formula(self):
        self.fill()
        rows = transfer.csv.reader(io.StringIO(self.files(self.conn)[1]["invoice_lines.csv"].decode("utf-8-sig")))
        self.assertIn("'@SUM(A1) rice", [c for r in rows for c in r])
        for text in ("=1", "'=1", "'", "''", "-", "'a", "a"):
            self.assertEqual(transfer.unguard(transfer.guard(text)), text)

    def test_tally_vouchers_balance_and_match_the_ledger(self):
        self.fill()
        _, files = self.files(self.conn)
        self.assertIn("1 entries in other currencies", self.notes[0])
        self.assertIn("1 document(s) still in Review", self.notes[1])
        masters = ET.fromstring(files["tally-1-masters.xml"])
        names = [x.get("NAME") for x in masters.iter("LEDGER")]
        self.assertEqual(len(names), len({n.lower() for n in names}))
        totals, kinds = defaultdict(Decimal), []
        for v in ET.fromstring(files["tally-2-vouchers.xml"]).iter("VOUCHER"):
            kinds.append(v.get("VCHTYPE"))
            entries = v.findall("ALLLEDGERENTRIES.LIST")
            self.assertEqual(sum(Decimal(e.findtext("AMOUNT")) for e in entries), 0)
            self.assertEqual(v.findtext("PERSISTEDVIEW"), "Accounting Voucher View")
            for e in entries:
                amount = Decimal(e.findtext("AMOUNT"))
                self.assertEqual(e.findtext("ISDEEMEDPOSITIVE"), "Yes" if amount < 0 else "No")  # debits are negative
                self.assertIn(e.findtext("LEDGERNAME"), names)
                totals[e.findtext("LEDGERNAME")] -= amount
                if (bill := e.find("BILLALLOCATIONS.LIST")) is not None:
                    self.assertEqual(bill.findtext("AMOUNT"), e.findtext("AMOUNT"))
        self.assertEqual(sorted(kinds), ["Credit Note", "Payment", "Purchase", "Receipt", "Receipt", "Sales"])
        self.assertEqual(totals["गुप्ता स्टोर्स"], Decimal("62.02"))  # 1180.02 - 1000 paid - 118 credited
        self.assertEqual(totals["Output CGST"] + totals["Output SGST"], Decimal("-162.01"))
        self.assertEqual(totals["Sales"], Decimal("-900.01"))

    def test_three_decimals_survive_the_round_trip(self):
        def kwd(conn):
            conn.execute("UPDATE company SET base_currency = 'KWD'")
            conn.commit()
        kwd(self.conn)
        inv = books.ingest(self.conn, {"kind": "payable", "party": "Gulf", "number": "G-1", "issue_date": "2026-11-01",
                                       "total": "1234.567", "lines": [{"description": "x", "quantity": "1", "unit_price": "1234.567"}]})
        books.set_status(self.conn, inv["id"], "approved", "Asha")
        books.add_payment(self.conn, inv["id"], "0.067", "2026-11-02")
        path, files = self.files(self.conn)
        for name in ("invoices.csv", "invoice_lines.csv", "ledger.csv"):
            self.assertIn(b"1234.567", files[name], name)
        self.assertIn("1234.567", files["tally-2-vouchers.xml"].decode("utf-16"))
        other = self.new_books("b")
        kwd(other)
        self.assertEqual(transfer.import_file(other, path)["not_imported"], [])
        self.assertEqual([r["balance_cents"] for r in books.list_invoices(other)], [1234500])
        transfer.import_file(other, self.put("Number,Name,Date,Open balance\nG-2,Gulf,2026-11-01,\"7,234.567\"\n"), kind="payable")
        self.assertEqual(books.list_invoices(other)[-1]["total_cents"], 7234567)

    def test_tally_takes_payments_in_another_currency(self):
        c = self.conn
        for currency, line_currency, amount, rate in (("USD", "INR", "82500", "84"), ("INR", "USD", "12", "0.012")):
            acct = books.add_bank_account(c, None, {"account_number": f"1234{currency}", "bank_code": "HDFC0000001",
                                                    "currency": line_currency}, "Asha")["id"]
            inv = books.ingest(c, {"kind": "receivable", "party": "Blue Fern", "number": currency,
                                   "issue_date": "2026-11-01", "currency": currency, "total": "1000"})["id"]
            books.set_status(c, inv, "approved", "Asha")
            txn = books.import_statement(c, acct, {"transactions": [{"date": "2026-12-01", "amount": amount}]})["ids"][0]
            books.match_txn(c, txn, inv, rate=rate)
        _, files = self.files(c)
        kinds = []
        for v in ET.fromstring(files["tally-2-vouchers.xml"]).iter("VOUCHER"):
            kinds.append(v.get("VCHTYPE"))
            self.assertEqual(sum(Decimal(e.findtext("AMOUNT")) for e in v.iter("ALLLEDGERENTRIES.LIST")), 0)
        self.assertEqual(sorted(kinds), ["Journal", "Receipt", "Sales"])

    def test_quickbooks_open_invoices_report(self):
        report = ('Sharma Traders,,,,,\nOpen Invoices,,,,,\n"As of Dec 14, 2026",,,,,\n\n'
                  ',Date,Transaction type,Num,Due date,Amount,Open balance\n'
                  'Acme Inc,,,,,,\n,12/01/2026,Invoice,1001,12/31/2026,"1,500.00",500.00\n'
                  ',12/02/2026,Credit Memo,CM-1,,-50.00,-50.00\n,12/03/2026,Payment,,,-20.00,-20.00\n'
                  'Total for Acme Inc,,,,,"$1,430.00",$430.00\nBeta LLC,,,,,,\n,12/04/2026,Invoice,1002,,75.00,75.00\nTOTAL,,,,,,\n')
        path = self.put(report)
        with_order = transfer.import_file(self.conn, path, kind="receivable", dates="mdy")
        rows = {r["number"]: r for r in books.list_invoices(self.conn)}
        self.assertEqual({n: (r["party"], r["doc_type"], r["total_cents"], r["issue_date"]) for n, r in rows.items()}, {
            "1001": ("Acme Inc", "invoice", 150000, "2026-12-01"), "CM-1": ("Acme Inc", "credit_note", 5000, "2026-12-02"),
            "1002": ("Beta LLC", "invoice", 7500, "2026-12-04")})
        self.assertEqual(rows["1001"]["paid_cents"], 100000)
        self.assertEqual(len(with_order["not_imported"]), 1)
        self.assertIn("Payment is not an invoice", with_order["not_imported"][0])
        guess = transfer.import_file(self.new_books("b"), path, kind="receivable")  # 12/01: never guessed
        self.assertEqual(guess["added"]["invoices"], 0)
        self.assertIn("two ways", guess["not_imported"][0])
        self.assertIn("--kind", transfer.import_file(self.new_books("c"), path, dates="mdy")["not_imported"][0])

    def test_contacts_fill_gaps_but_never_overwrite(self):
        books.save_contact(self.conn, None, {"name": "Acme Inc", "role": "vendor", "email": "right@acme.example"}, "Asha")
        path = self.put("Customer full name,Email,Billing address,City,Phone numbers,Country\n"
                        "acme inc,other@acme.example,1 Road,Pune,555,India\nNew Co,n@new.example,,,,\n")
        out = transfer.import_file(self.conn, path, kind="receivable")
        self.assertEqual((out["added"]["contacts"], out["contacts_filled_in"], out["columns_not_used"]), (1, 1, []))
        acme = next(c for c in books.list_contacts(self.conn) if c["name"] == "Acme Inc")
        self.assertEqual((acme["email"], acme["address"], acme["role"]), ("right@acme.example", "1 Road, Pune", "both"))
        self.assertIn("Phone: 555", acme["notes"])  # kept, but not a number WhatsApp could use

    def test_tally_masters_and_bills(self):
        masters = ('<?xml version="1.0"?>\n<ENVELOPE><BODY><TALLYMESSAGE xmlns:UDF="TallyUDF">'
                   '<GROUP NAME="Pune customers"><PARENT>Sundry Debtors</PARENT></GROUP>'
                   '<LEDGER NAME="Gupta &amp; Sons"><PARENT>Pune customers</PARENT><EMAIL>g@example.in</EMAIL>'
                   '<ADDRESS.LIST><ADDRESS>Shop 4&#4;</ADDRESS><ADDRESS>MG Road</ADDRESS></ADDRESS.LIST>'
                   '<LEDSTATENAME>Maharashtra</LEDSTATENAME><COUNTRYNAME>India</COUNTRYNAME><BILLCREDITPERIOD>30 Days</BILLCREDITPERIOD>'
                   '<PARTYGSTIN>27AAAAA0000A1Z5</PARTYGSTIN><UDF:X.LIST>1</UDF:X.LIST></LEDGER>'
                   '<LEDGER NAME="Rent"><PARENT>Indirect Expenses</PARENT></LEDGER></TALLYMESSAGE></BODY></ENVELOPE>')
        out = transfer.import_file(self.conn, self.put(masters.encode("utf-16"), "m.xml"))
        self.assertEqual((out["added"]["contacts"], out["not_imported"]), (1, []))
        c = books.list_contacts(self.conn)[0]
        self.assertEqual([c[k] for k in ("name", "role", "tax_id", "country", "payment_terms_days", "address")],
                         ["Gupta & Sons", "customer", "27AAAAA0000A1Z5", "IN", 30, "Shop 4\nMG Road\nMaharashtra"])
        bill = lambda ref, cl: (f"<BILLFIXED><BILLDATE>5-Apr-2026</BILLDATE><BILLREF>{ref}</BILLREF><BILLPARTY>Gupta &amp; Sons"
                                f"</BILLPARTY></BILLFIXED><BILLCL>{cl}</BILLCL><BILLDUE>5-May-2026</BILLDUE>")
        path = self.put(f"<ENVELOPE>{bill('S/1', '-1,23,456.50')}{bill('ADV', '100.00')}</ENVELOPE>", "b.xml")
        out = transfer.import_file(self.conn, path, kind="receivable")
        self.assertIn("advance", out["not_imported"][0])
        r = books.list_invoices(self.conn)[0]
        self.assertEqual((r["number"], r["total_cents"], r["due_date"], r["party_id"]), ("S/1", 12345650, "2026-05-05", c["id"]))
        for bad in ("<!DOCTYPE x [<!ENTITY a 'b'>]><ENVELOPE/>", "<ENVELOPE/>", "<ENVELOPE>",
                    f"<!--{'x' * 3000}--><!DOCTYPE x [<!ENTITY a 'b'>]><LEDGER NAME='&a;'><PARENT>Sundry Debtors</PARENT></LEDGER>", "a,b\n1,2\n", ""):
            with self.subTest(bad), self.assertRaises(ValueError):
                transfer.import_file(self.conn, self.put(bad, "bad"))

    def test_dashboard_and_command_line(self):
        import dashboard
        self.fill()
        db = Path(self.tmp.name) / "a" / "books.db"
        import threading
        import urllib.request
        server = dashboard.make_server(db, 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/export.zip?from=2026-04-11&to=2026-04-30") as r:
            self.assertIn("attachment", r.headers["Content-Disposition"])
            z = zipfile.ZipFile(io.BytesIO(r.read()))
        self.assertEqual(z.read("invoices.csv").decode("utf-8-sig").count("USD-1"), 1)
        self.assertNotIn("S/001", z.read("invoices.csv").decode("utf-8-sig"))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(books.main(["--db", str(db), "export", self.tmp.name]), 0)
            path = next(Path(self.tmp.name).glob("books-export-*.zip"))
            self.assertEqual(books.main(["--db", str(Path(self.tmp.name) / "n" / "b.db"), "import", str(path), "--check"]), 0)


if __name__ == "__main__":
    unittest.main()
