# Contributing

Thanks for helping. Developers, accountants and small-business owners are all welcome: a bug report from someone
using it with a real bookkeeper is as useful as code.

## Ways to help

- **Try it** with your own invoices and open an issue for anything wrong or confusing.
- **Pick an open issue.** Ones labelled `good first issue` are small; `help wanted` ones are bigger.
- **Add a country.** Write an eval case for your country's invoices (see below). You don't need to write any code.
- **Check the tax logic.** If you know a country's rules (GST, VAT, MVA...), check that the tests and eval cases are right.

For anything big (a ledger, GST returns, a new file format), open an issue first so we can agree on the approach.

## Set up

Python 3.10+ and nothing else. There are no dependencies, and please keep it that way: use the standard library.

```bash
git clone https://github.com/Karandumbre/claude-books.git
cd claude-books
python3 -m unittest discover tests
```

To try the dashboard with the sample invoice:

```bash
python3 scripts/books.py --db /tmp/books.db company "legal_name=Tulip Trading B.V." tax_id=NL852143567B01 country=NL base_currency=EUR
python3 scripts/books.py --db /tmp/books.db ingest examples/sample-invoice.json
python3 scripts/dashboard.py --db /tmp/books.db
```

Then open http://127.0.0.1:8787.

If you have the bookkeeping plugin installed, its hook (`hooks/guard.py`) also runs while you work on this code, and
refuses edits such as tests that import `books` and call `set_status`. Disable the plugin for this folder in the
`/plugin` menu while you work on it.

## Where things are

| File | What it is |
| --- | --- |
| `SKILL.md` | Instructions Claude follows: setup, reading invoices, tax rules, what it must never do. |
| `reference/` | Extra instructions Claude reads only when needed: `india.md` (GST, returns, IRN), `tax-returns.md`, `ledger.md`. Country-specific steps go here, not in `SKILL.md`. |
| `schema.sql` | SQLite tables and views. New columns also go in `NEW_COLUMNS` in `books.py` so existing databases are updated. |
| `scripts/books.py` | All logic and the command line Claude uses. |
| `scripts/qr.py` | QR codes for invoices, with no dependency. |
| `scripts/dashboard.py`, `dashboard.html` | The local review dashboard (no build step, no framework). |
| `tests/test_books.py` | Unit tests for the core and the dashboard API. |
| `tests/test_countries.py` | India, Netherlands and Norway scenarios against sample rules. |
| `tests/country_cases.json`, `country_eval.py` | The eval: real Claude runs that must work out each country's rules on their own. |

## Rules that keep the books safe

Please keep these in every change:

- **Claude never approves.** Only a named person approves invoices, verifies bank details, or matches payments.
- **Money is integer cents.** No floats for amounts. Never add amounts in different currencies together.
- **Everything is logged.** Every change goes to the activity log with who made it.
- **Warn, don't block.** Doubtful data shows as a warning for the bookkeeper instead of being refused or silently fixed.
- **No country is hard-coded.** Country rules live in the saved rules JSON that Claude researches, not in Python `if country == ...` branches.
- **The dashboard stays local.** It listens on 127.0.0.1 and accepts JSON posts only.

## Adding a country eval case

1. Add a company to `companies` in `tests/country_cases.json` (name, tax ID with valid check digits, currency).
2. Add a case with the invoice text and what must happen: expected tax rates, payable or receivable, and any mistake
   that must be flagged.
3. Run it as described under **Tests** in the README and include the result in your pull request.

## Pull requests

- Keep each pull request to one change, with a test.
- Run `python3 -m unittest discover tests` before you push.
- If you change what Claude does, update `SKILL.md` (or the matching file in `reference/`); if you change what users see, update `README.md`.

## Releases

Add a section at the top of `CHANGELOG.md`, like `## 0.4.3: faster imports`, with the notes under it, and set the same
`version` in `.claude-plugin/plugin.json` (a test checks they match). When it reaches
main and the tests pass, GitHub publishes release v0.4.3 from it, and the website shows it. Raise the last number for
fixes and the middle one for new features.

By contributing you agree your work is released under the MIT license.
