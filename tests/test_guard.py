"""The PreToolUse hook in hooks/guard.py: run as Claude Code runs it, JSON in, exit code 2 to refuse."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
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

    def test_input_it_cannot_read_is_a_visible_error(self):
        r = subprocess.run([sys.executable, str(GUARD)], input="not json", capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)  # a hook error the user sees; hooks.json lets the call go on
        self.assertIn("could not read", r.stderr)

    def test_byte_order_mark_is_read(self):
        """Windows PowerShell 5.1 puts one in front of what it pipes to a program."""
        call = {"tool_name": "Bash", "tool_input": {"command": "sqlite3 books/books.db \"UPDATE invoices SET status = 1\""}}
        r = subprocess.run([sys.executable, str(GUARD)], input=b"\xef\xbb\xbf" + json.dumps(call).encode(), capture_output=True)
        self.assertEqual(r.returncode, 2)

    def test_plugin_runs_it(self):
        hooks = json.loads((GUARD.parent / "hooks.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0]
        self.assertIn("Bash", hooks["matcher"].split("|"))
        self.assertIn("hooks/guard.py", hooks["hooks"][0]["command"])

    def test_plugin_version_is_the_newest_release(self):
        root = GUARD.parent.parent
        plugin = json.loads((root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        newest = re.search(r"^## (\d+\.\d+\.\d+):", (root / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)[1]
        self.assertEqual(plugin["version"], newest, "raise version in .claude-plugin/plugin.json with each release")

    def test_command_finds_a_python(self):
        """Claude Code runs the command in sh (Git Bash on Windows), or in PowerShell on Windows without Git Bash.
        Windows may have only py, with a python3 and python that are the Microsoft Store's stub: they exist, print a
        message and fail."""
        git_bash = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
        shells = [[str(git_bash), "-c"]] if os.name == "nt" and git_bash.exists() else \
            [[s, "-c"] for s in ("sh", "bash") if shutil.which(s)]
        shells += [[s, "-NoProfile", "-NonInteractive", "-Command"] for s in ("powershell", "pwsh") if shutil.which(s)]
        command = json.loads((GUARD.parent / "hooks.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        exe = Path(sys.executable)
        stubs = {  # sh scripts for sh and bash, .cmd files for PowerShell on Windows
            "stub": ('#!/bin/sh\necho "Python was not found; run without arguments to install from the Microsoft Store" >&2\n'
                     'exit 9009\n', "@echo Python was not found; run without arguments to install from the Microsoft Store 1>&2\r\n"
                     "@exit /b 9009\r\n"),
            "shim": (f'#!/bin/sh\nexec "{exe.as_posix()}" "$@"\n', f'@"{exe}" %*\r\n@exit /b %errorlevel%\r\n'),
        }
        bad = {"tool_name": "Bash", "tool_input": {"command": "sqlite3 books/books.db \"UPDATE invoices SET status = 'approved'\""}}
        ok = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
        for shell in shells:
            for case, py, want_bad, want_ok in (("normal", None, 2, 0), ("only py", "shim", 2, 0), ("no python", "stub", 1, 1)):
                with self.subTest(shell=Path(shell[0]).name, case=case), tempfile.TemporaryDirectory() as tmp:
                    path = os.environ["PATH"]
                    if py:  # these shadow the real ones on PATH
                        for name, kind in (("python3", "stub"), ("python", "stub"), ("py", py)):
                            sh_text, cmd_text = stubs[kind]
                            (Path(tmp) / name).write_text(sh_text, encoding="utf-8", newline="")
                            (Path(tmp) / name).chmod(0o755)
                            if os.name == "nt":
                                (Path(tmp) / f"{name}.cmd").write_text(cmd_text, encoding="utf-8", newline="")
                        path = tmp + os.pathsep + path
                    env = {**os.environ, "PATH": path, "CLAUDE_PLUGIN_ROOT": str(GUARD.parent.parent)}
                    run = lambda call: subprocess.run([*shell, command], input=json.dumps(call), env=env,
                                                      capture_output=True, text=True)
                    r = run(bad)
                    self.assertEqual(r.returncode, want_bad, r.stdout + r.stderr)
                    self.assertEqual(r.stdout.strip(), "")  # Claude Code reads stdout as JSON
                    self.assertIn("Only a person" if want_bad == 2 else "no working Python", r.stderr)
                    if want_bad == 2:
                        self.assertNotIn("Microsoft Store", r.stderr)
                    r = run(ok)
                    self.assertEqual((r.returncode, r.stdout.strip()), (want_ok, ""), r.stderr)

if __name__ == "__main__":
    unittest.main()
