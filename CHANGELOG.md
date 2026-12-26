# Changelog

Each release gets a section at the top: `## X.Y.Z: short title`, then its notes. Once that reaches main and the
tests pass, GitHub creates release vX.Y.Z from it and adds the update steps below the notes. Changes without a new
section are not released yet.

## 0.7.2: safety hook back on every Windows

**Fixed**
- The safety hook runs again on Windows without Git Bash. 0.7.1 had dropped that to meet the rules of Claude's plugin
  directory, but the directory takes plugins with hooks or scripts only from verified organizations, so claude-books is
  not listed there. Installing from GitHub works as before.

## 0.7.1: ready for Claude's plugin directory

**Changed**
- The plugin has a manifest (`.claude-plugin/plugin.json`) with its version, as Claude's plugin directory requires.
- The safety hook starts with a simpler command, because the directory refuses the old one. It still finds `python3`,
  `py` or `python`. On Windows without Git Bash the hook no longer runs: Claude Code shows a hook error and goes on, and
  approvals there rest on Claude following the skill's instructions. Installing Git for Windows brings the hook back.

## 0.7.0: it remembers your answers

**New**
- When you tell the agent something that should hold from now on ("Amazon is always office supplies", "split the
  phone bill 50/50 with personal"), it saves it as a rule in the books file. A new chat applies the saved rules
  instead of asking again, and says when an entry followed one. Rules can be for one contact or for all of them.
- `books.py remember list | add | forget` to see, save and remove rules. A contact's rules also show with
  `books.py contact ID`. Every rule saved or removed is in the change log.
- Rules never replace a person's check: entries still go to Review, and the agent refuses a rule that would approve,
  verify bank details or change where money is paid.

**Updating**
- Existing books get one new table the first time 0.7.0 opens them. Older versions ignore it, so going back is safe.

## 0.6.0: bills from your email

**New**
- Ask the agent to "check my email for bills". With a Gmail or Outlook connector, it finds emails with invoice or
  receipt attachments since the last check and reads them. Before saving anything, it shows a summary: new bills to
  pay, new invoices you sent, ones already in your books (from the same email, or the same invoice entered another
  way), and ones it could not read, with the reason. You choose which to add; they go to Review like any upload.
- It only reads the mailbox: it never deletes, moves, labels or replies to an email.
- New command `books.py mailbox`: `preview` sorts invoices read from emails without saving them, `last` shows when
  the mailbox was last checked, and `done` remembers up to which date it was read.
- An invoice now remembers which email attachment it came from, and the same attachment is refused a second time.

**Good to know**
- Your books get one new column the first time this version opens them. Older versions ignore it, so going back is
  safe.

## 0.5.3: one GSTR-2B row matches one bill

**Fixed**
- GSTR-2B matching (`taxmatch`): when the same supplier bill was in the books twice (for example `BSI/1187` and
  `BSI/01187`), one row in the supplier's filing marked both bills as matched, so the tax report counted the input
  tax twice. A filed row now matches only the first bill; the second gets a warning that names the bill already
  matched.

## 0.5.2: the safety hook on Windows without Git Bash

**Fixed**
- On Windows without Git Bash, Claude Code runs hooks in PowerShell, and there a hook that fails blocks the tool call.
  The hook's command was written for bash, so it failed, and Claude Code refused every command and file edit. The
  command now runs in both: sh and bash use the first part, PowerShell the second, and each finds `py`, `python` or
  `python3`.
- If the hook cannot start at all, Claude Code now carries on with a hook error instead of refusing everything
  (`onFailure: continue`, Claude Code 2.1.295 or later).
- If the hook cannot read a tool call, it now says so as a hook error instead of letting it through silently.

## 0.5.1: the safety hook on Windows

**Fixed**
- The safety hook from 0.5.0 started only with `python3`. On Windows that is often missing, or is the Microsoft
  Store's placeholder, so the hook could not run and did not stop anything. It now tries `python3`, then `py`, then
  `python`, and uses the first one that works.

**Good to know**
- Claude Code runs the hook in Git Bash on Windows. Without Git Bash, it cannot run there.
- With no working Python at all, Claude Code shows "the safety hook found no working Python" on each command instead
  of refusing. The skill needs Python anyway.

## 0.5.0: a hook that keeps approvals with a person

**New**
- The plugin now has a Claude Code hook (`hooks/guard.py`). Claude could not approve with the commands it is given,
  but it could still post to the dashboard under your name, call the library from Python, change `books.db` with
  `sqlite3`, or use `--actor`. The hook refuses those, so approving, issuing, locking, verifying bank details and
  payment links stay with a person, and the change log shows who really made each change.

**Good to know**
- The hook checks the text of each command. It makes going around the rules much harder, not impossible.
- It runs only when claude-books is installed as a Claude Code plugin, not for a copied folder or in other agents.
- It needs `python3` on the path. On Windows, if only `py` is installed, the hook cannot start and Claude Code shows
  a hook error instead of refusing.
- It runs in every Claude Code session while the plugin is enabled. If you work on the claude-books code itself,
  disable the plugin for that folder.

## 0.4.3: safer e-invoice import

A small security fix.

**Fixed**
- An e-invoice (UBL XML) saved as UTF-16 could hide a DOCTYPE from the import's safety check and define its own text
  that the import then filled into fields such as the invoice number. E-invoice imports now accept only UTF-8, which
  Peppol requires anyway, and the check covers the whole file.

**Good to know**
- An e-invoice in another encoding is now refused with "save it as UTF-8". Peppol files are always UTF-8.
- No change to how your books are stored, so updating is safe both ways.

## 0.4.2: tax report and GSTR-2B fixes, safer dashboard

A small fix release.

**Fixed**
- The tax report no longer counts unsent draft invoices as invoices still to review. A draft gets the date it is issued, so it never belongs to an earlier period. A November draft used to make the November report say "1 invoice(s) dated in this period still need review".
- The India GSTR-2B check refuses a filing that lists the same supplier invoice twice, naming the row. Before, it silently kept the last row, which could be the old amounts.

**Safer dashboard**
- The dashboard now tells the browser to run only its own script, and print pages no script at all. Text from an invoice can already not run as code; this is a second line of defence if a future change forgets to escape something.

**Good to know**
- No change to how your books are stored, so updating is safe both ways.
- This is still an early version. Keep backups, and have an accountant check your tax figures.

## 0.4.1: Claude can't approve, dashboard fixes

A small fix release.

**Fixed**
- Claude can no longer approve an invoice through the skill's own code. Only the dashboard and the missing CLI command stopped it before. Issuing invoices, approving journals and locking periods already worked this way. Claude can still reject an invoice or send it back for review.
- If the dashboard remembered a tab that no longer exists, it showed an error ("tabs[state.tab] is not a function") until you clicked a tab. It now opens Review.
- A request to the dashboard with a JSON list instead of an object got a dropped connection. It now gets a clear error.

**Tests**
- New tests for the approval rule, and for the guard that refuses requests addressed to any host other than your own computer.

**Good to know**
- No change to how your books are stored, so updating is safe both ways.
- This is still an early version. Keep backups, and have an accountant check your tax figures.

## 0.4.0: one-line install, email, other agents

Install in one line, email from your own mailbox, and support for other AI agents.

**New**
- **One-line install in Claude Code:** `/plugin install bookkeeping --marketplace Karandumbre/claude-books`. Your books stay in your project folder, so updating or removing the plugin never touches them.
- **Email invoices and reminders:** if your agent has your mailbox connected (for example a Gmail or Outlook connector), it can send issued invoices and payment reminders. It shows you each email first and sends only after you say yes. Without a connector it tells you how to connect one, and gives you the text and file to send yourself.
- **Python check:** before the first command, the agent checks for Python 3.10 or newer and offers to install it if it is missing.
- **Other agents:** the skill follows the open Agent Skills format. The README explains how to install it in OpenAI Codex, Gemini CLI, OpenCode and Cursor. It is built and tested with Claude; other agents should work but are untested.
- **Website** with screenshots of every part: https://claude-books-bjg.pages.dev

**Changed**
- The dashboard says "the assistant" instead of "Claude", in English and German. The change log still records the agent's entries as `claude`, so existing books work as before.

**Fixed**
- A contact name or address sent as a group of details instead of plain text was saved as text like `{'name': 'Müller GmbH'}`. It is now refused with a clear message.

**Good to know**
- No change to how your books are stored, so updating is safe both ways.
- This is still an early version. Keep backups, and have an accountant check your tax figures.

## 0.3.1: currencies with three decimals

Exact amounts in currencies with three decimals.

**Before you update:** make a backup. This version changes how amounts in the currencies below are stored, once, when your books are next opened. Do not go back to 0.3.0 or older afterwards: they would show these amounts ten times too high. Books without these currencies keep their amounts exactly as they are.

**Fixed**
- The dinars of Bahrain, Iraq, Jordan, Kuwait, Libya and Tunisia and the Omani rial (BHD, IQD, JOD, KWD, LYD, TND, OMR) now keep three decimals. A bill of KWD 1.234 was saved as 1.23. This covers bills, invoices, quotes, payments, bank lines, the ledger, tax, printing, import and export.
- Changing an invoice's currency keeps its amounts, also between currencies with two and three decimals.

**Good to know**
- A third decimal that was rounded away before cannot be brought back: 1.23 becomes 1.230. Correct the bill if the real amount was different.
- Invoices you already sent keep the tax they were sent with.
- Peppol e-invoices allow two decimals only, so the export refuses these currencies. Send the PDF instead.
- This is still an early version. Keep backups, and have an accountant check your tax figures.

## 0.3.0: languages, WhatsApp, and other currencies

Other languages, WhatsApp sharing, and invoices paid in another currency.

**New**
- **Languages:** switch the dashboard's language, and print each customer's invoices and quotes in theirs. German is included. To add a language, translate one block in `scripts/languages.json`; no code changes. Right-to-left languages work too.
- **Share on WhatsApp:** opens the chat with the message already written in the customer's language. You attach the PDF and press send.
- **Paid in another currency:** match a USD invoice to a euro bank line. Give the rate of the invoice date, and the exchange gain or loss is worked out and booked. Part payments, and one line for several invoices, work too.

**Changed**
- An invoice's currency and type cannot change while a bank line is matched to it. Unmatch the line first.

**Good to know**
- The German texts have not been checked by a German-speaking accountant yet. Corrections and new languages are welcome as pull requests.
- Reminder emails, error messages and the change log are still in English.
- Each currency has its own profit and loss: there is no single report in your main currency yet, and open foreign invoices are not revalued at year end.
- Amounts have two decimals, so currencies with three, such as the Kuwaiti dinar, are not supported properly.
- This is still an early version. Keep backups, and have an accountant check your tax figures and how exchange differences are booked.

**Updating from 0.2.0:** make a backup, then run `git pull` in the claude-books folder. Your books are updated the next time they are opened. Do not go back to 0.2.0 after matching a payment in another currency: it does not know about them.

## 0.2.0: getting paid, locked periods, import and export

Getting paid, closing periods, and moving books in and out.

**New**
- **Recurring invoices:** set one up once and the next draft is made when it is due. A person still issues it.
- **Payment reminders:** a list of overdue invoices, each with an email ready for you to send.
- **Pay from the invoice:** a UPI QR code on rupee invoices, or a payment link you add.
- **Lock past periods:** after a tax return is filed, lock its dates. Nothing that counts in them can change until a person unlocks them and says why.
- **Export for your accountant:** one zip with CSV tables and files for TallyPrime.
- **Import from another tool:** contacts and open invoices from CSV, QuickBooks reports and Tally XML. Claude shows you the result before saving, and invoices wait in Review.

**Good to know**
- The Tally files and the QuickBooks import have not been tried with the real programs yet. Make a backup first. If you can test them, please tell us in [issue 14](https://github.com/Karandumbre/claude-books/issues/14).
- Try a UPI QR code with a small payment before you send it to customers.
- This is still an early version. Keep backups, and have an accountant check your tax figures.

**Updating from 0.1.0:** make a backup, then run `git pull` in the claude-books folder. Your books are updated the next time they are opened.

## 0.1.0: first release

Bookkeeping for small businesses, inside Claude. Claude reads your bills and bank statements. A person checks and approves them.

**What it does**
- Reads bills, receipts and bank statements into one file on your computer
- Creates invoices, credit notes, quotes and purchase orders
- Matches bank lines to invoices
- Warns about changed bank details, possible duplicate bills and wrong totals
- Shows profit and loss, a balance sheet and who owes you money
- Prepares data for GST and VAT returns, and Peppol e-invoices

**What it never does:** approve a bill, issue or send an invoice without your OK, or file a tax return.

**Good to know**
- This is an early version. Keep backups, and have an accountant check your tax figures.
- It has no login, so run it only on your own computer.
- Claude reads your documents, so their contents are sent to Anthropic's AI model.

Bookkeepers, accountants and developers are welcome: try it, open an issue or pick one up.
