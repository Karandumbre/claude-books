---
name: claude-books
description: Track payables and receivables in a local SQLite database. Read uploaded invoices and bills (PDF or image), extract them into the books for a bookkeeper to review, record payments, and answer questions about what is owed, overdue, aging, cash in and out, and monthly totals. Use when the user uploads or mentions an invoice or bill, asks about payables, receivables, AR/AP, aging, overdue invoices, vendors or customers owing money, or wants the bookkeeping dashboard.
---

# claude-books

Payables (bills the business owes) and receivables (invoices customers owe) live in one SQLite file.
You do the data entry and answer questions. A person (the bookkeeper) checks every invoice you enter
in a local dashboard, corrects it and approves it. Only approved invoices count in reports.

All commands below are run with Python 3.9+ from this skill's folder; `books.py` means `python3 <skill folder>/scripts/books.py`.
There are no dependencies to install.

## Where the books are

Use the database at `$BOOKS_DB` if it is set. Otherwise ask the user once where their books should
live, and pass `--db <path>/books.db` on every command (default: `books/books.db` in the current folder).
Original invoice files go in the `invoices/` folder next to the database file. `books.py init` creates both.

## Adding an invoice the user uploads

1. Copy the original file into the `invoices/` folder next to the database, with a clear name
   (for example `acme-INV-1042.pdf`). The bookkeeper opens it from the dashboard to check your work.
2. Read the invoice. If it is a PDF you cannot read directly, extract its text or render its pages first.
3. Decide the kind:
   - `payable`: someone else is billing this business (a bill to pay).
   - `receivable`: this business issued the invoice to a customer.
   If you cannot tell which side the user's business is on, ask. Do not guess.
4. Write the extracted data as JSON (see below) to a temporary file and run `books.py ingest <file>`.
   A JSON list of several invoices also works; each is saved or refused on its own.
5. Tell the user what you saved, its id, and any `flags` in the output. The invoice is now
   waiting in the dashboard's Review tab.

```json
{
  "kind": "payable",
  "party": "Acme Supplies Ltd",
  "number": "INV-1042",
  "issue_date": "2026-11-28",
  "due_date": "2026-12-28",
  "currency": "USD",
  "subtotal": "1200.00",
  "tax": "216.00",
  "total": "1416.00",
  "source_file": "acme-INV-1042.pdf",
  "notes": "PO 7781. Bank details on page 2.",
  "lines": [
    {"description": "Steel brackets", "quantity": "100", "unit_price": "12.00", "amount": "1200.00"}
  ]
}
```

Rules for extraction:
- Copy values exactly as printed. Never invent or estimate a value. Leave out a field you cannot find,
  and say so in `notes` (for example "due date not printed; terms say net 30").
  If the terms say "net 30" and no due date is printed, you may compute it, and say so in `notes`.
- Required: `kind`, `party`, `number`, `issue_date`, `total`.
- Dates are `YYYY-MM-DD`. Watch day/month order: use the invoice's country and other dates on it to decide,
  and note it if it is still ambiguous.
- Amounts are plain decimal strings: `"1234.50"`. No currency symbols, no thousands separators,
  and a dot for decimals (convert `1.234,50` to `"1234.50"`).
- `currency` is a 3-letter ISO code (USD, EUR, GBP, INR, ...).
- `party` is the other business: the vendor for a payable, the customer for a receivable.
  Reuse the exact spelling of an existing party when it is the same business
  (check with `books.py query "SELECT name FROM parties"`).
- Discounts, shipping and similar charges go in `lines` as their own line (discounts negative).

When `ingest` refuses an invoice it lists every problem. Fix the ones that are your extraction
mistakes and run it again. If it says `duplicate`, do not change the number to get around it:
tell the user it is already in the books and give the existing id.

`flags` are arithmetic or date checks that failed (for example "line items do not add up to subtotal").
They do not block saving. Re-read the invoice: if you misread a number, fix it with `books.py update`;
if the invoice itself is wrong, leave it and tell the user, so the bookkeeper sees it.

## Things you must not do

- Do not approve or reject invoices. There is no command for it on purpose: that is the bookkeeper's job.
- Do not write to the database with your own SQL. Use `books.py` commands so every change is logged.
- Do not record a payment unless the user tells you it was paid (amount and date, or "paid in full today").

## Other commands

- Correct a field you extracted: `books.py update 12 total=1416.00 due_date=2026-12-28`
  Editable: kind, party, number, issue_date, due_date, currency, subtotal, tax, total, notes.
  This sends the invoice back to review, so the bookkeeper checks it again. Line items cannot be edited;
  if they are badly wrong, tell the user.
- Record a payment: `books.py pay 12 --amount 500.00 --date 2026-12-09 --method "bank transfer" --reference "TX-991"`
- Overview: `books.py summary` (counts by status, aging, cash and invoicing by month).
- Any question: `books.py query "<SELECT ...>"`. The connection is read-only.
- Open the dashboard for the user: run `python3 <skill folder>/scripts/dashboard.py --db <path>` in the
  background and give them the URL it prints (http://127.0.0.1:8787).

## Answering questions

Query the views, not the raw tables. Money columns end in `_cents` (integers): divide by 100
when you show them, and always show the currency. Never add amounts in different currencies together.
Unless the user asks about drafts, filter on `status = 'approved'` and say that unreviewed invoices are
not included (and how many there are).

- `invoice_view`: one row per invoice: id, kind, party, number, issue_date, due_date, currency,
  subtotal_cents, tax_cents, total_cents, paid_cents, balance_cents, status, payment_state
  (unpaid, partial, paid), days_overdue (0 if not yet due, empty if no due date or nothing left to pay),
  flags, source_file, notes.
- `aging`: open balances of approved invoices per kind and currency, in buckets
  current_cents, d1_30_cents, d31_60_cents, d61_90_cents, d90_plus_cents, plus open_cents, open_invoices.
- `monthly_billed`: month, kind, currency, invoices, billed_cents.
- `monthly_cash`: month, kind, currency, paid_cents (receivable = money in, payable = money out).
- Tables: `parties`, `invoices`, `line_items`, `payments`, `audit_log` (who changed what, when, in UTC).

Examples:

```sql
-- What do we owe this week?
SELECT party, number, due_date, balance_cents, currency FROM invoice_view
WHERE kind = 'payable' AND status = 'approved' AND balance_cents > 0
  AND due_date <= date('now', '+7 days') ORDER BY due_date;

-- Which customers are late, and by how much?
SELECT party, currency, SUM(balance_cents) AS overdue_cents, MAX(days_overdue) AS worst_days
FROM invoice_view WHERE kind = 'receivable' AND status = 'approved' AND days_overdue > 0
GROUP BY party, currency ORDER BY overdue_cents DESC;
```

For a report the user will share, write it up from these numbers. State the date it covers and that it
includes approved invoices only.

## Privacy

Invoice contents are sent to the model when you read them. If the user's invoices hold data they
are not allowed to share with an AI provider, say so before reading them.
