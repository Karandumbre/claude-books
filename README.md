# claude-books

A Claude skill for small-business payables and receivables.

- **Claude does the data entry.** Upload an invoice or bill (PDF or photo). Claude reads it, checks the
  arithmetic and saves it to a local SQLite database.
- **A person checks it.** The bookkeeper opens a local dashboard, compares each entry with the original file,
  corrects it and approves it. Only approved invoices count in reports.
- **Anyone can ask questions.** "What do we owe this week?", "Which customers are more than 30 days late?",
  "Cash in and out for November". Claude answers from the database.

Every change is logged with who made it, Claude or a named person.

![The Review tab: bills Claude read, waiting for a person. One asks for payment to a new bank account, so it is flagged.](docs/dashboard.png)

*Made-up company and bills.*

No server to host, no account, no dependencies: Python 3.10+ and one `.db` file.

Website, with screenshots of every part: https://claude-books-bjg.pages.dev

## Install

In Claude Code (2.1.275 or later), type:

```text
/plugin install bookkeeping --marketplace Karandumbre/claude-books
```

Or copy it into your skills folder, which also works in the Claude desktop app:

```bash
git clone https://github.com/Karandumbre/claude-books.git ~/.claude/skills/claude-books
```

Claude picks it up automatically. Your books are kept in your project folder, never inside the plugin, so
updating or removing the plugin does not touch them. It needs a local file system, so it
does not work in the claude.ai web chat, where files do not persist between conversations.

### Other agents

The skill follows the open [Agent Skills](https://agentskills.io) format, so any agent that supports it can use it.
Copy the folder to where your agent looks for skills:

| Agent | Skills folder |
|---|---|
| OpenAI Codex, Gemini CLI, OpenCode | `~/.agents/skills/` (all projects) or `.agents/skills/` (one project) |
| Cursor | `.cursor/skills/` in your project |
| Others | See [the list of supporting agents](https://agentskills.io/clients) and each one's setup page |

For example:

```bash
git clone https://github.com/Karandumbre/claude-books.git ~/.agents/skills/claude-books
```

It is built and tested with Claude. Other agents should work, because the skill is instructions plus plain Python
scripts, but they have not been tested. Where the docs below say Claude, read your agent.

### What it needs

Python 3.10 or newer. If it is missing, the agent offers to install it. On Windows, type `py` where the
commands below say `python3`.

If your agent has your mailbox connected (for example a Gmail or Outlook connector), it can email invoices and
payment reminders from it. It shows you each email first and sends only after you say yes.

## Use

Ask Claude in a project folder:

> Here's a bill from Acme, add it to the books. *(attach the PDF)*

The first time, Claude asks for your company's name, VAT number or tax ID, country and main currency.
It compares every invoice's seller and buyer with these to decide, without guessing, whether it is a
bill you owe (payable) or an invoice you sent (receivable). If neither side matches, it asks you.

Claude creates `books/books.db` (or the path in `$BOOKS_DB`), copies the file into `books/invoices/`,
adds the vendor or customer to your contacts, and saves the invoice as **needs review**.

Then ask Claude to open the dashboard, or start it yourself (this path is for the copied skills folder):

```bash
python3 ~/.claude/skills/claude-books/scripts/dashboard.py --db books/books.db
```

Open http://127.0.0.1:8787 and enter your name (it goes in the change log). The tabs:

| Tab | What it shows |
| --- | --- |
| Review | Invoices Claude entered that nobody has checked yet. Open one, compare with the original, fix, approve or reject. |
| Payables / Receivables | Approved bills and invoices, with balance, due date and overdue days. Record or remove payments. Create a new invoice from Receivables. |
| All invoices | Everything, including rejected ones. |
| Reports | Aging (not yet due, 1–30, 31–60, 61–90, 90+ days), cash in and out by month, invoiced by month. |
| Ledger | Profit and loss, balance sheet and trial balance for any period, the chart of accounts, and journal entries waiting for approval. Click an account to see its entries. |
| Contacts | Customers and vendors with tax ID, country, payment terms, bank accounts and their invoices. Add or correct them. |
| Activity | Every change, newest first. |
| Settings | Your company profile, bank accounts, and the tax rules Claude is using. |

To share the books within a team, put the `books/` folder somewhere everyone's Claude can reach
(a shared drive). SQLite handles a few people well; it is not meant for many people writing at once.

## Backups

Everything is in one folder, and nothing copies it for you. Back it up often to another disk or a synced folder
(or ask Claude to):

```bash
python3 ~/.claude/skills/claude-books/scripts/books.py --db books/books.db backup /Volumes/USB
```

That saves one dated zip with the database and the original invoice files. It is safe while the dashboard is open.
The zip is not encrypted and holds bank details, so keep it somewhere private. To restore, unzip it into an empty
folder and use the `books.db` inside it.

## Moving books in and out

**To your accountant:** pick a period under **Ledger** and click **Export for accountant**. You get one zip with CSV
tables (contacts, invoices, lines, payments, ledger) and two files for TallyPrime. Only approved documents are in it.
The Tally files follow Tally's published format but have not been tried in a real Tally yet, so make a Tally backup first
and compare the trial balance. They cover your main currency only.

**From another tool:** give Claude the file and say where it is from. It reads contacts and open invoices from a CSV file,
from QuickBooks reports saved as CSV, and from Tally exports (Masters, Bills Receivable, Bills Payable) saved as XML. Claude
shows you what it would add before saving. Invoices then wait in Review for you, like any other.

## Other languages

Pick the dashboard's language at the top right. Each contact can also have a language: their invoices, quotes and the
message that goes with them are then printed in it. The legal title stays and gets the translation next to it
("Invoice / Rechnung"). English and German are included; a German speaker should still check the accounting words.

To add a language, copy the `"de"` block in [scripts/languages.json](scripts/languages.json), give it your language code
and `"name"`, and translate the right-hand side. Keep `{0}` and `{amount}` as they are. For a language written from right
to left, add `"dir": "rtl"`. No code changes; a text you leave out stays English. Pull requests are welcome. What Claude
writes itself (notes, tax checks, reminder emails), error messages and the history stay as they are.

## Receipts and petty cash

Upload a receipt or till slip (fuel, taxi, a cash purchase) and Claude saves it as an expense on the right account,
with no invoice number or buyer needed. Paid in cash, it is recorded as paid from petty cash straight away; paid by
card, it is paid when the bank statement line is matched. The same slip uploaded twice is caught as a duplicate.
Receipts go through the same review and approval as bills.

## Bills from your email

If your agent has your mailbox connected (Gmail, Outlook), ask it to "check my email for bills". It finds emails with
invoice or receipt attachments since the last check and reads them, then shows you a summary before saving anything:
new bills to pay, new invoices you sent, ones already in your books, and ones it could not read. You choose which to
add; they go to Review like any upload. It only reads your mailbox: it never deletes, moves or replies to an email.
The same email or the same invoice is never entered twice.

## It remembers your answers

When you tell the agent something that should hold from now on, such as "Amazon is always office supplies" or
"split the phone bill 50/50 with personal", it saves that as a rule in the books file. The next chat reads the rules
and applies them instead of asking again, and says which rule it used so you can check. Rules only change how the
agent fills in an entry: everything still goes to Review, and a rule can never approve, verify bank details or change
where money is paid. Ask the agent to list or forget a rule at any time (`books.py remember list`).

## Sending invoices

Ask Claude ("invoice Blue Fern for 10 hours of consulting at €95") or click **New invoice** under Receivables.
Claude picks tax rates and required wording from your country's rules and creates a **draft**; totals and tax per
rate are calculated by the code. A person checks the draft and clicks **Issue**: it gets the next number in your
sequence (for example `INV-2026-0001`, set in Settings), today's date, and is locked. Then print or save it as a PDF,
email it (the **Email** button fills in the message), and mark it as sent. Where the law asks for it, invoices show a
tax split (India: CGST + SGST, or IGST), a code per line (HSN/SAC), the place of supply, and a heading such as
"Tax Invoice"; numbers can follow the financial year (`{fy}` gives `2026-27`). Claude can draft the email for you if it
has an email connector, but never sends without your OK.

**WhatsApp:** open an issued invoice and click **Share on WhatsApp**. WhatsApp opens with the message written, and the
customer's chat if their phone number is in Contacts. A link cannot carry a file, so save the PDF first and attach it
yourself. Nothing is sent until you press send.

## Getting paid from the invoice

- **UPI (India):** add your UPI ID to your bank account in Settings and verify it. Every INR invoice you issue then
  prints a QR code with the amount still due and the invoice number. Customers scan it with any UPI app. Banks limit how
  much one UPI payment can be, so large invoices may need a bank transfer; those details are printed too.
- **Stripe, Razorpay and others:** make a payment link there and paste it on the issued invoice. It prints on the
  invoice as a link. Only a person can add one, because it decides where the money goes.

Payments are not confirmed automatically: record them, or match the bank line, as usual.

## Recurring invoices and reminders

For rent or a monthly retainer, ask Claude once ("invoice Blue Fern €500 rent on the 1st of every month"). On each
date it becomes a **draft** in Review: opening or reloading the dashboard makes the drafts that are due, including any
you missed. Nothing runs while it is closed, and a person still issues every invoice. Pause or resume them under
Receivables.

An overdue customer invoice has a **Payment reminder** with a polite email ready. Check it, send it from your own
email, and record it so nobody chases the customer twice. Or ask Claude "who is late?" and have it draft the reminders.

## Quotes and purchase orders

Ask Claude for a quote ("quote Blue Fern for a website redesign at €2,400"). Print it from the **Quotes & POs** tab,
send it, and when the customer accepts, click **Make draft invoice**: the invoice gets the quote's lines, and a
person issues it as usual. Purchase orders work the same way the other direction: when the vendor's bill arrives
with your PO number, it is checked against the order, and a different price, an extra line or a bill above the
order total shows as a warning in Review.

## Bank statements

Give Claude a statement in any format (CSV, PDF, MT940, CAMT). It imports the lines into one of your accounts,
checking that they add up from the opening to the closing balance, and skips lines it has seen before. The **Bank**
tab lists unmatched lines with suggested invoices and the reasons (invoice number in the payment text, amount equals
the balance, name, known bank account). Click **Match** to record the payment, or ignore lines that pay no invoice
(fees, transfers between your accounts). A line can pay an invoice in another currency: give the rate of the invoice
date, and the exchange gain or loss is worked out and booked. Money paid to an account that is not the vendor's verified one is flagged.

## Ledger: profit and loss, balance sheet

The books keep a double-entry ledger, worked out from what is already there: approved bills and invoices
(with tax on its own account), payments, and bank lines. Nothing is posted by hand, so it always balances.
Each bill or invoice can go to its own account (rent, software, sales of services); bank lines that pay no
invoice, such as fees, can too. Bank activity nobody has explained yet waits in a Suspense account.

For what no invoice covers (opening balances, depreciation, a loan, the owner putting money in), Claude
drafts a journal entry and a person approves it in the **Ledger** tab. Ask Claude "profit and loss for
this financial year" or "balance sheet at 31 March", or open the Ledger tab.

Each currency is reported on its own (there is no single report in your main currency yet), and the reports are for the bookkeeper and
accountant, not filed accounts.

```bash
python3 scripts/books.py --db books/books.db report pl --from 2026-04-01 --to 2027-03-31
python3 scripts/books.py --db books/books.db report bs --to 2027-03-31
```

## Tax returns: GSTR-1, GSTR-3B, VAT

`books.py taxreport --from --to` gives the data for a return: every approved sale and purchase in the period with
tax per rate and per part (CGST, SGST, IGST), totals, and an HSN/SAC summary. Claude checks the authority's current
format and builds the return from it (for India, the GSTR-1 JSON and the GSTR-3B figures) for your accountant to
check and file. It never files anything itself.

Give Claude your GSTR-2B (what suppliers reported) and it matches it with your approved bills: bills missing from
it or with different amounts get a warning, so you know which input tax credit is at risk, and invoices in 2B that
are not in your books are listed.

For VAT returns with numbered boxes (the Dutch btw-aangifte, the Norwegian mva-melding, ...), Claude saves which
sales and purchases go in each box with your country's rules, and `books.py vatreturn --from --to` adds them up:
taxable amount and tax per box, reverse charge counted on both sides, and the amount to pay or reclaim. Anything
that fits no box, or is in another currency, is listed rather than left out.

## Locking past periods

After a return is filed, lock its period under **Settings**. Nothing that counts up to that date can change any more:
approved invoices, payments, matched bank lines and journal entries. A bill that turns up late can still be read into
Review, but not approved until a person unlocks the period and says why; that stays in the activity log. Claude cannot
lock or unlock. Contacts and tax rules are not locked, so do not change a vendor's tax ID and expect an old report to stay
the same.

## Peppol e-invoices (Europe)

`books.py peppol ID` turns an issued invoice into Peppol BIS 3.0 UBL XML for your access point to send, and
`books.py ublimport FILE` puts a vendor's UBL e-invoice straight into Review without anyone reading a PDF.

## E-invoicing in India: IRN and e-way bills

For businesses that must register invoices with the IRP, Claude builds the e-invoice JSON from an issued invoice
(checking the current schema), you upload it, and Claude saves the IRN, acknowledgement and signed QR code the
portal returns. They print on the invoice with the QR code, as does an e-way bill number. Nothing here logs in to
a government portal.

## Tax rules for any country

There are no built-in country packs. At setup Claude asks about your tax situation (registered or not, which scheme,
who you sell to), researches the current rules for your country, preferring the tax authority's own pages, and saves
them with their sources. Every invoice is then checked against those saved rules: rates, required invoice details,
tax ID formats, reverse charge and e-invoicing requirements. Anything doubtful shows as a warning for the bookkeeper.
Claude refreshes the rules when they are a year old or an invoice does not fit them.

This works for any country, from a Dutch BV to an Indian shop registered for GST. The checks help a bookkeeper catch
mistakes; they are not tax advice, and Claude's research can be wrong. You can read the rules and their sources under
Settings.

## Command line

Claude uses `scripts/books.py`; you can too:

```bash
python3 scripts/books.py --db books/books.db ingest examples/sample-invoice.json
python3 scripts/books.py --db books/books.db pay 1 --amount 500 --date 2026-12-09
python3 scripts/books.py --db books/books.db summary
python3 scripts/books.py --db books/books.db statement 1 statement.json
python3 scripts/books.py --db books/books.db txns
python3 scripts/books.py --db books/books.db mailbox last
python3 scripts/books.py --db books/books.db query "SELECT * FROM aging"
```

## Safety design

- Claude cannot approve. The CLI has no approve command, `query` opens the database read-only,
  and the dashboard refuses the name "claude". Installed as a Claude Code plugin, a hook (`hooks/guard.py`) also
  refuses the other ways around it: posting to the dashboard's API under a person's name, calling the library from
  Python, opening `books.db` with `sqlite3`, and `--actor`. It checks the text of each command, so it raises the bar
  rather than locking the door, and it does not run for a copied folder, in other agents, or on Windows without Git Bash.
  Approvals there rest on the agent following the skill's instructions. The hook is a short Python script that runs on
  your computer before each command or file edit; it saves and sends nothing.
- Arithmetic checks (line items vs subtotal, subtotal + tax vs total, quantity x price, due before issue,
  overpaid) show as warnings on the invoice instead of blocking it, so a person decides.
- Duplicates (same kind, party and number) are refused. The same number and total under another spelling of the
  vendor, or on the same date, gets a **possible duplicate** warning.
- An issue date more than a month ahead or a year back shows as a warning: often the year was misread.
- Bank details read from an invoice start **unverified**. Only a person can verify them, with a note on how they
  were confirmed. If a vendor's invoice asks for payment to a different account from the verified one, it is
  flagged **BANK DETAILS CHANGED**, the classic invoice-fraud pattern. IBANs and BICs are checked for format and
  check digits. Account numbers are never edited in place: the old one is retired and kept for the record.
- A new UPI ID makes its account unverified until a person confirms it, and Claude cannot add payment links.
- Money is stored as integers: cents, or thousandths for currencies with three decimals (BHD, IQD, JOD, KWD, LYD,
  OMR, TND). Amounts in different currencies are never added together.
- The dashboard listens on 127.0.0.1 only, rejects requests for other host names, and only accepts
  JSON posts, so other websites open in your browser cannot change your books. It has no login:
  do not expose it to a network without putting authentication in front of it.
- Invoice contents are sent to the model when Claude reads them. Check that is allowed for your data.

## What it does not do

It tracks invoices, bills, payments and contacts, creates quotes, purchase orders, one-off and recurring invoices to send, drafts payment reminders, and matches bank statement lines to them. Peppol credit notes are not supported yet (credit notes are printed),
and e-invoices are sent or uploaded by you: there is no direct Peppol or tax portal connection. It keeps a double-entry ledger with profit and loss and a balance
sheet and prepares tax return data, but does not file tax returns, close years, depreciate assets on its own, or
handle several companies. Open invoices in other currencies are not revalued at year end, Peppol
files cannot be made in currencies with three decimals, and lines
are not fetched from the bank automatically. Line items cannot be edited in the dashboard
(header fields and totals can).

## Tests

```bash
python3 -m unittest discover tests
```

`tests/test_countries.py` runs India, Netherlands and Norway scenarios (GSTIN and MVA tax IDs, rates, rounding per
rate, CGST/SGST and IGST splits, HSN codes, place of supply, financial-year numbering, reverse charge, IFSC
accounts, UPI payments) against sample rules.

Those tests use hand-written rules. To check that Claude works out the right rules itself, run the country eval in
`tests/country_cases.json`: eight invoices (correct ones, and ones with a known mistake such as CGST+SGST charged
between states, a 9% rate on consulting in the NL, or a Norwegian seller without "MVA" after its org number).

```bash
python3 tests/country_eval.py prepare /tmp/books-eval
for d in /tmp/books-eval/*/; do (cd "$d" && claude -p "$(cat prompt.txt)" --allowedTools "Bash Read Write WebSearch WebFetch"); done
python3 tests/country_eval.py grade /tmp/books-eval
```

Each run starts from a fresh database with only the company profile, so Claude researches the rules every time.
Add a case to the JSON file for each new country or mistake you want covered.

## Security

Found a security problem? Please report it privately: see [SECURITY.md](SECURITY.md).

## License

MIT
