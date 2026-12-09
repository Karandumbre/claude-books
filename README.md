# claude-books

A Claude skill for small-business payables and receivables.

- **Claude does the data entry.** Upload an invoice or bill (PDF or photo). Claude reads it, checks the
  arithmetic and saves it to a local SQLite database.
- **A person checks it.** The bookkeeper opens a local dashboard, compares each entry with the original file,
  corrects it and approves it. Only approved invoices count in reports.
- **Anyone can ask questions.** "What do we owe this week?", "Which customers are more than 30 days late?",
  "Cash in and out for November". Claude answers from the database.

Every change is logged with who made it, Claude or a named person.

No server to host, no account, no dependencies: Python 3.9+ and one `.db` file.

## Install

```bash
git clone <this repo> ~/.claude/skills/claude-books
```

Claude Code and the Claude desktop app pick it up automatically. It needs a local file system, so it
does not work in the claude.ai web chat, where files do not persist between conversations.

## Use

Ask Claude in a project folder:

> Here's a bill from Acme, add it to the books. *(attach the PDF)*

Claude creates `books/books.db` (or the path in `$BOOKS_DB`), copies the file into `books/invoices/`,
and saves the invoice as **needs review**.

Then open the dashboard (or ask Claude to start it):

```bash
python3 ~/.claude/skills/claude-books/scripts/dashboard.py --db books/books.db
```

Open http://127.0.0.1:8787 and enter your name (it goes in the change log). The tabs:

| Tab | What it shows |
| --- | --- |
| Review | Invoices Claude entered that nobody has checked yet. Open one, compare with the original, fix, approve or reject. |
| Payables / Receivables | Approved bills and invoices, with balance, due date and overdue days. Record or remove payments. |
| All invoices | Everything, including rejected ones. |
| Reports | Aging (not yet due, 1–30, 31–60, 61–90, 90+ days), cash in and out by month, invoiced by month. |
| Activity | Every change, newest first. |

To share the books within a team, put the `books/` folder somewhere everyone's Claude can reach
(a shared drive). SQLite handles a few people well; it is not meant for many people writing at once.

## Command line

Claude uses `scripts/books.py`; you can too:

```bash
python3 scripts/books.py --db books/books.db ingest examples/sample-invoice.json
python3 scripts/books.py --db books/books.db pay 1 --amount 500 --date 2026-12-09
python3 scripts/books.py --db books/books.db summary
python3 scripts/books.py --db books/books.db query "SELECT * FROM aging"
```

## Safety design

- Claude cannot approve. The CLI has no approve command, `query` opens the database read-only,
  and the dashboard refuses the name "claude".
- Arithmetic checks (line items vs subtotal, subtotal + tax vs total, quantity x price, due before issue,
  overpaid) show as warnings on the invoice instead of blocking it, so a person decides.
- Duplicates (same kind, party and number) are refused.
- Money is stored as integer cents. Amounts in different currencies are never added together.
- The dashboard listens on 127.0.0.1 only, rejects requests for other host names, and only accepts
  JSON posts, so other websites open in your browser cannot change your books. It has no login:
  do not expose it to a network without putting authentication in front of it.
- Invoice contents are sent to the model when Claude reads them. Check that is allowed for your data.

## What it does not do

It tracks invoices, bills and payments. It is not full accounting: no double-entry ledger, chart of accounts,
bank reconciliation, tax returns, or multi-company support. Line items cannot be edited in the dashboard
(header fields and totals can).

## Tests

```bash
python3 -m unittest discover tests
```

## License

MIT
