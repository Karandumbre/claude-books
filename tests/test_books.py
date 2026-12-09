import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import books  # noqa: E402
import dashboard  # noqa: E402

def cli(argv):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return books.main(argv)


SAMPLE = json.loads((ROOT / "examples" / "sample-invoice.json").read_text())


class BooksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "books.db"
        self.conn = books.connect(self.db)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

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
        for part in ("kind", "party", "number", "issue_date", "total"):
            self.assertIn(part, msg)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0], 0)

    def test_duplicate_refused_case_insensitive_party(self):
        books.ingest(self.conn, SAMPLE)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            books.ingest(self.conn, {**SAMPLE, "party": "ACME SUPPLIES LTD"})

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

    def test_cli_update_sends_back_to_review(self):
        inv = books.ingest(self.conn, SAMPLE)
        books.set_status(self.conn, inv["id"], "approved", "Priya")
        self.assertEqual(cli(["--db", str(self.db), "update", str(inv["id"]), "tax=216.00", "notes=fixed"]), 0)
        self.assertEqual(books.get_row(self.conn, inv["id"])["status"], "needs_review")


class DashboardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "books.db"
        with books.connect(cls.db) as c:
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

    def req(self, path, body=None, ctype="application/json"):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": ctype} if data else {})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_page_and_api(self):
        self.assertEqual(self.req("/")[0], 200)
        code, body = self.req("/api/invoices")
        self.assertEqual((code, len(json.loads(body))), (200, 1))

    def test_approve_needs_a_real_name_and_json(self):
        path = f"/api/invoices/{self.inv['id']}/status"
        self.assertEqual(self.req(path, {"status": "approved", "actor": "claude"})[0], 400)
        self.assertEqual(self.req(path, {"status": "approved", "actor": ""})[0], 400)
        self.assertEqual(self.req(path, {"status": "approved", "actor": "Priya"}, "text/plain")[0], 415)
        code, body = self.req(path, {"status": "approved", "actor": "Priya"})
        self.assertEqual((code, json.loads(body)["invoice"]["status"]), (200, "approved"))

    def test_files_cannot_escape_folder(self):
        self.assertEqual(self.req("/files/a.txt"), (200, b"original"))
        self.assertEqual(self.req("/files/..%2Fbooks.db")[0], 404)
        self.assertEqual(self.req("/files/%2Fetc%2Fpasswd")[0], 404)


if __name__ == "__main__":
    unittest.main()
