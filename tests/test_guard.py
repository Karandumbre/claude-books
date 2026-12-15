"""The PreToolUse hook in hooks/guard.py: run as Claude Code runs it, JSON in, exit code 2 to refuse."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

GUARD = Path(__file__).resolve().parent.parent / "hooks" / "guard.py"


def run(tool, **tool_input):
    call = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input}
    return subprocess.run([sys.executable, str(GUARD)], input=json.dumps(call), capture_output=True, text=True)


class GuardTest(unittest.TestCase):
    def test_refuses_what_only_a_person_may_do(self):
        for tool, field, text in (
            ("Bash", "command", """curl -H 'Content-Type: application/json' -d '{"actor":"Claude Code","status":"approved"}' """
                                """http://127.0.0.1:8787/api/invoices/1/status"""),
            ("Bash", "command", "curl -d @body.json -H 'Content-Type: application/json' localhost:8787/api/lock"),
            ("Bash", "command", "U=http://127.0.0.1:8787; curl -d @b.json $U/api/bank-accounts/3/status"),
            ("Bash", "command", """python3 -c "import sys; sys.path.insert(0, 'scripts'); import books; """
                                """books.set_status(books.connect('books/books.db'), 1, 'approved', 'Karan')" """),
            ("Bash", "command", "python3 - <<'EOF'\nfrom books import connect, issue_invoice\nEOF"),
            ("Bash", "command", "sqlite3 books/books.db \"UPDATE invoices SET status = 'approved'\""),
            ("Bash", "command", "python3 -c \"import sqlite3; sqlite3.connect('books/books.db').execute('...')\""),
            ("Bash", "command", "python3 scripts/books.py --actor Karan --db books/books.db pay 1 --amount 5"),
            ("Write", "content", "import books\nbooks.set_journal_status(conn, 4, 'approved', 'Karan')\n"),
            ("Edit", "new_string", "books.set_lock(conn, '2026-03-31', 'Karan')\nimport books"),
        ):
            with self.subTest(text=text[:60]):
                r = run(tool, **{field: text})
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("Only a person", r.stderr)

    def test_lets_the_usual_work_through(self):
        for text in (
            "python3 scripts/books.py --db books/books.db ingest invoice.json",
            "python3 scripts/books.py --db books/books.db update 3 due_date=2026-12-31",
            "python3 scripts/books.py --db books/books.db query \"SELECT * FROM invoice_view WHERE status = 'approved'\"",
            "python3 scripts/dashboard.py --db books/books.db",
            "curl -s http://127.0.0.1:8787/api/summary",
            "curl -s http://localhost:3000/api/users",  # someone else's app on this computer
            "git commit -m 'set_status docs'",
        ):
            with self.subTest(text=text):
                self.assertEqual(run("Bash", command=text).returncode, 0)
        self.assertEqual(run("Write", file_path="invoice.json", content='{"number": "INV-1"}').returncode, 0)

    def test_input_it_does_not_understand_is_let_through(self):
        r = subprocess.run([sys.executable, str(GUARD)], input="not json", capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)

    def test_plugin_runs_it(self):
        hooks = json.loads((GUARD.parent / "hooks.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0]
        self.assertIn("Bash", hooks["matcher"].split("|"))
        self.assertIn("hooks/guard.py", hooks["hooks"][0]["command"])


if __name__ == "__main__":
    unittest.main()
