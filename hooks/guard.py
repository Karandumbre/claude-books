#!/usr/bin/env python3
"""PreToolUse hook: stops the agent from doing what only a person may do, by a way other than the CLI.

The CLI has no command to approve, issue, lock, verify bank details or set payment links, and the library and the
dashboard refuse the name "claude". But a name is only a word: the agent could post to the dashboard as "Karan",
call the library from Python, write to books.db with sqlite3, or pass --actor. This hook refuses those tool calls.

Claude Code sends the tool call as JSON on stdin; exit code 2 refuses it and shows stderr to the agent.
shortcut: a text check, so a determined agent can hide the words (getattr, base64, a URL built in parts); the hook
raises the bar, it is not a lock. Agents other than Claude Code, and copies outside the plugin, do not run it.
"""
import json
import re
import sys

PERSON_ONLY = r"\b(?:set_status|issue_invoice|set_lock|set_payment_link|set_bank_status|set_journal_status)\b"
RULES = (  # a tool call is refused when every pattern of one rule is in it
    # the library from Python, calling what only a person may do
    (r"\b(?:import|from)\s+(?:books|dashboard)\b|__import__|import_module|runpy|SourceFileLoader|spec_from_file_location",
     PERSON_ONLY),
    # the dashboard's API: every write names an actor, and these endpoints are a person's alone
    (r"127\.0\.0\.1|localhost|\[::1\]|0\.0\.0\.0", r"/api/",
     r"\bactor\b|/api/(?:invoices/\d+/(?:status|issue|paylink)|lock\b|bank-accounts/\d+/status|journals/\d+/status)"),
    # the database itself, past the CLI and its log
    (r"\bsqlite3?\b", r"books\.db|BOOKS_DB"),
    # the CLI under someone else's name
    (r"books\.py", r"--actor\b"),
)
REFUSED = ("claude-books: refused. Only a person may approve, issue, lock or unlock, verify bank details or set payment "
           "links, and the change log must show who really made each change. Use books.py without --actor, and ask "
           "the user to do the rest in the dashboard.")


def texts(value):
    """Every string in the tool's input: a Bash command, a file's new content, an edit."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from texts(v)
    elif isinstance(value, list):
        for v in value:
            yield from texts(v)


def refused(call):
    text = "\n".join(texts(call.get("tool_input")))
    return any(all(re.search(p, text) for p in rule) for rule in RULES)


if __name__ == "__main__":
    # Bytes, as utf-8-sig: Windows PowerShell 5.1 puts a byte-order mark in front of what it pipes, and Python on
    # Windows would otherwise read stdin in the local code page.
    try:
        call = json.loads(sys.stdin.buffer.read().decode("utf-8-sig", errors="replace") or "{}")
    except ValueError:
        # Exit 1 is a hook error the user sees, never a silent pass; hooks.json lets the call go on (onFailure).
        print("claude-books: the safety hook could not read the tool call", file=sys.stderr)
        sys.exit(1)
    if isinstance(call, dict) and refused(call):
        print(REFUSED, file=sys.stderr)
        sys.exit(2)
