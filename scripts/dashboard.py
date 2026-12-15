#!/usr/bin/env python3
"""Local dashboard for the bookkeeper: review, correct, approve, record payments, see reports.

  python3 scripts/dashboard.py [--db books/books.db] [--port 8787]

Listens on 127.0.0.1 only. There is no login, so do not expose it to a network as is.
"""
import argparse
import base64
import hashlib
import json
import mimetypes
import re
import sqlite3
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import books
import transfer

PAGE = Path(__file__).with_name("dashboard.html")
# Invoice files come from outside. Only these open in the browser; HTML, XML and SVG can run scripts with the
# dashboard's access, so anything else is downloaded.
# Content-Security-Policy: the browser runs only the dashboard's own script, found by its hash, so text from an
# invoice that slipped past esc() still cannot run. Print pages have no script at all.
# Hashed as bytes, as served: a Windows checkout may have other line endings than this one.
_script = re.search(rb'<script type="module">(.*?)</script>', PAGE.read_bytes(), re.S)[1]
PAGE_CSP = ("default-src 'self'; script-src 'sha256-" + base64.b64encode(hashlib.sha256(_script).digest()).decode()
            + "'; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
PRINT_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'"
INLINE_TYPES = ("application/pdf", "text/plain", "image/png", "image/jpeg", "image/gif", "image/webp", "image/heic",
                "image/tiff")


class Handler(BaseHTTPRequestHandler):
    db = None  # set by make_server

    def log_message(self, *args):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8", download=False, csp=None):
        if not isinstance(body, bytes):
            body = json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")  # a script renamed to .txt stays text
        if download:
            self.send_header("Content-Disposition", "attachment")
        if csp:
            self.send_header("Content-Security-Policy", csp)
        self.end_headers()
        self.wfile.write(body)

    def local_host(self):
        # Refuse requests addressed to any other host name (DNS rebinding).
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        return host in ("127.0.0.1", "localhost", "[::1]")

    def handle_route(self, fn):
        if not self.local_host():
            return self.send(403, {"error": "local access only"})
        try:
            with closing(books.connect(self.db)) as conn:
                fn(conn)
        except ValueError as e:
            self.send(400, {"error": str(e)})
        except LookupError as e:
            self.send(404, {"error": str(e)})
        except sqlite3.Error as e:
            self.send(500, {"error": f"database: {e}"})

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path

        def route(conn):
            if path == "/":
                books.run_recurring(conn, "schedule")  # opening the dashboard makes the drafts that are due
                return self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8", csp=PAGE_CSP)
            if path == "/api/invoices":
                return self.send(200, books.list_invoices(conn, q.get("status"), q.get("kind"), q.get("open") == "1"))
            if m := re.fullmatch(r"/api/invoices/(\d+)", path):
                return self.send(200, books.get_invoice(conn, int(m[1])))
            if path == "/api/summary":
                return self.send(200, books.summary(conn))
            if path == "/api/activity":
                return self.send(200, books.recent_activity(conn))
            if path == "/api/company":
                return self.send(200, books.get_company(conn))
            if path == "/api/contacts":
                return self.send(200, books.list_contacts(conn))
            if m := re.fullmatch(r"/api/contacts/(\d+)", path):
                return self.send(200, books.get_contact(conn, int(m[1])))
            if path == "/api/rules":
                return self.send(200, [books.get_rules(conn, r["country"]) for r in books.list_rules(conn)])
            if path == "/api/bank-accounts":  # ?party=ID for a contact, none for our company
                party = q.get("party")
                return self.send(200, books.list_bank_accounts(conn, int(party) if party and party.isdigit() else None))
            if path == "/api/recurring":
                return self.send(200, books.list_recurring(conn))
            if path == "/api/orders":
                return self.send(200, books.list_orders(conn))
            if m := re.fullmatch(r"/api/orders/(\d+)", path):
                return self.send(200, books.get_order(conn, int(m[1])))
            if m := re.fullmatch(r"/orders/(\d+)/print", path):
                return self.send(200, books.render_order(conn, int(m[1])).encode(), "text/html; charset=utf-8", csp=PRINT_CSP)
            if path == "/api/transactions":
                return self.send(200, books.list_txns(conn, q.get("all") != "1"))
            if m := re.fullmatch(r"/api/transactions/(\d+)", path):
                return self.send(200, books.get_txn_detail(conn, int(m[1])))
            if path == "/api/accounts":
                return self.send(200, books.list_accounts(conn))
            if path == "/api/journals":
                return self.send(200, books.list_journals(conn, q.get("all") != "1"))
            if path == "/api/ledger":
                return self.send(200, books.ledger_entries(conn, q.get("from"), q.get("to"), q.get("account")))
            if path == "/api/reports/pl":
                return self.send(200, books.profit_loss(conn, q.get("from"), q.get("to")))
            if path == "/api/reports/bs":
                return self.send(200, books.balance_sheet(conn, q.get("to")))
            if path == "/api/reports/trial":
                return self.send(200, books.trial_balance(conn, q.get("to")))
            if m := re.fullmatch(r"/invoices/(\d+)/print", path):
                return self.send(200, books.render_invoice(conn, int(m[1])).encode(), "text/html; charset=utf-8", csp=PRINT_CSP)
            if path == "/languages.json":
                return self.send(200, {k: {"name": v["name"], "dir": v.get("dir"), "words": v["dashboard"]} for k, v in books.LANGUAGES.items()})
            if path == "/export.zip":
                return self.send(200, transfer.export_zip(conn, q.get("from"), q.get("to"))[0], "application/zip", download=True)
            if path.startswith("/files/"):
                return self.send_file(unquote(path[len("/files/"):]))
            self.send(404, {"error": "not found"})

        self.handle_route(route)

    def send_file(self, name):
        root = books.files_dir(self.db)
        target = (root / name).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return self.send(404, {"error": "file not found"})
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send(200, target.read_bytes(), ctype, download=ctype not in INLINE_TYPES)

    def do_POST(self):
        # A JSON content type forces a CORS preflight, so other websites cannot post here.
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self.send(415, {"error": "send application/json"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except json.JSONDecodeError:
            return self.send(400, {"error": "invalid JSON"})
        if not isinstance(body, dict):
            return self.send(400, {"error": "send a JSON object"})
        path = urlparse(self.path).path
        actor = str(body.get("actor") or "").strip()

        def route(conn):
            if actor.lower() == "claude":
                raise ValueError("enter your own name: 'claude' is reserved for the assistant")
            if m := re.fullmatch(r"/api/invoices/(\d+)", path):
                books.update_invoice(conn, int(m[1]), body.get("fields") or {}, actor)
                return self.send(200, books.get_invoice(conn, int(m[1])))
            if m := re.fullmatch(r"/api/invoices/(\d+)/status", path):
                books.set_status(conn, int(m[1]), body.get("status"), actor)
                return self.send(200, books.get_invoice(conn, int(m[1])))
            if m := re.fullmatch(r"/api/invoices/(\d+)/payments", path):
                books.add_payment(conn, int(m[1]), body.get("amount"), body.get("paid_on"),
                                  body.get("method"), body.get("reference"), actor)
                return self.send(200, books.get_invoice(conn, int(m[1])))
            if path == "/api/company":
                return self.send(200, books.set_company(conn, body.get("fields") or {}, actor))
            if path == "/api/lock":
                return self.send(200, books.set_lock(conn, body.get("until"), actor, body.get("note")))
            if path == "/api/drafts":
                f = body.get("fields") or {}
                if not str(f.get("customer_id") or "").isdigit():
                    raise ValueError("customer: choose a contact")
                row = books.create_draft(conn, {"customer": {"id": int(f["customer_id"])}, "due_date": f.get("due_date"),
                                                "currency": f.get("currency"), "notes": f.get("notes"),
                                                "place_of_supply": f.get("place_of_supply"), "tax_split": f.get("tax_split"),
                                                "lines": body.get("lines")}, actor)
                return self.send(200, books.get_invoice(conn, row["id"]))
            if m := re.fullmatch(r"/api/invoices/(\d+)/draft", path):  # a draft's header and lines together
                inv_id, f = int(m[1]), body.get("fields") or {}
                if not str(f.get("customer_id") or "").isdigit():
                    raise ValueError("customer: choose a contact")
                party = books.get_contact(conn, int(f["customer_id"]))["contact"]["name"]
                books.update_invoice(conn, inv_id, {"party": party, "due_date": f.get("due_date"),
                                                    "currency": f.get("currency"), "notes": f.get("notes"),
                                                    "place_of_supply": f.get("place_of_supply"),
                                                    "tax_split": f.get("tax_split")}, actor)
                return self.send(200, books.set_draft_lines(conn, inv_id, body.get("lines"), actor))
            if m := re.fullmatch(r"/api/invoices/(\d+)/issue", path):
                return self.send(200, books.issue_invoice(conn, int(m[1]), actor))
            if m := re.fullmatch(r"/api/invoices/(\d+)/sent", path):
                return self.send(200, books.mark_sent(conn, int(m[1]), body.get("to"), actor))
            if m := re.fullmatch(r"/api/invoices/(\d+)/paylink", path):
                return self.send(200, books.set_payment_link(conn, int(m[1]), body.get("url"), actor))
            if m := re.fullmatch(r"/api/invoices/(\d+)/reminded", path):
                return self.send(200, books.mark_reminded(conn, int(m[1]), body.get("to"), actor))
            if m := re.fullmatch(r"/api/recurring/(\d+)/(pause|resume)", path):
                return self.send(200, books.pause_recurring(conn, int(m[1]), m[2] == "pause", actor))
            if m := re.fullmatch(r"/api/orders/(\d+)/status", path):
                return self.send(200, books.set_order_status(conn, int(m[1]), body.get("status"), actor, body.get("to")))
            if m := re.fullmatch(r"/api/orders/(\d+)/invoice", path):
                return self.send(200, books.invoice_from_quote(conn, int(m[1]), actor))
            if path == "/api/contacts":
                return self.send(200, books.save_contact(conn, None, body.get("fields") or {}, actor))
            if m := re.fullmatch(r"/api/contacts/(\d+)", path):
                return self.send(200, books.save_contact(conn, int(m[1]), body.get("fields") or {}, actor))
            if path == "/api/bank-accounts":
                party = body.get("party_id")
                return self.send(200, books.add_bank_account(conn, int(party) if party else None, body.get("fields") or {}, actor))
            if m := re.fullmatch(r"/api/bank-accounts/(\d+)/status", path):
                return self.send(200, books.set_bank_status(conn, int(m[1]), body.get("status"), actor, body.get("note")))
            if m := re.fullmatch(r"/api/transactions/(\d+)/match", path):
                if not str(body.get("invoice_id") or "").isdigit():
                    raise ValueError("invoice: choose one")
                return self.send(200, books.match_txn(conn, int(m[1]), int(body["invoice_id"]), body.get("amount"), actor,
                                                      body.get("line_amount"), body.get("rate")))
            if m := re.fullmatch(r"/api/transactions/(\d+)/ignore", path):
                return self.send(200, books.set_txn_ignored(conn, int(m[1]), body.get("note"), actor, body.get("account")))
            if path == "/api/accounts":
                return self.send(200, books.save_account(conn, body.get("code"), body.get("fields") or {}, actor))
            if m := re.fullmatch(r"/api/journals/(\d+)/status", path):
                return self.send(200, books.set_journal_status(conn, int(m[1]), body.get("status"), actor))
            if m := re.fullmatch(r"/api/payments/(\d+)/delete", path):
                row = books.delete_payment(conn, int(m[1]), actor)
                return self.send(200, books.get_invoice(conn, row["id"]))
            self.send(404, {"error": "not found"})

        self.handle_route(route)


def make_server(db, port=8787):
    books.connect(db).close()  # create the database and invoices/ folder if missing
    handler = type("BoundHandler", (Handler,), {"db": Path(db)})
    return ThreadingHTTPServer(("127.0.0.1", port), handler)


def main():
    ap = argparse.ArgumentParser(description="claude-books dashboard")
    ap.add_argument("--db", help="database file (default $BOOKS_DB or books/books.db)")
    ap.add_argument("--port", type=int, default=8787)
    a = ap.parse_args()
    db = books.db_path(a.db)
    server = make_server(db, a.port)
    sys.stdout.reconfigure(errors="backslashreplace")  # Windows: a folder name the console cannot print
    print(f"claude-books dashboard: http://127.0.0.1:{server.server_port}  (database: {db.resolve()})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
