---
name: claude-books
description: Track payables and receivables in a local SQLite database. Read uploaded invoices and bills (PDF or image), extract them into the books for a bookkeeper to review, record payments, and answer questions about what is owed, overdue, aging, cash in and out, and monthly totals. Use when the user uploads or mentions an invoice or bill, asks about payables, receivables, AR/AP, aging, overdue invoices, vendors or customers owing money, or wants the bookkeeping dashboard.
---

# claude-books

Payables (bills the business owes) and receivables (invoices customers owe) live in one SQLite file.
You do the data entry and answer questions. A person (the bookkeeper) checks every invoice you enter
in a local dashboard, corrects it and approves it. Only approved invoices count in reports.

All commands below are run with Python 3.10+ from this skill's folder; `books.py` means `python3 <skill folder>/scripts/books.py`.
There are no dependencies to install.

## Where the books are

Use the database at `$BOOKS_DB` if it is set. Otherwise ask the user once where their books should
live, and pass `--db <path>/books.db` on every command (default: `books/books.db` in the current folder).
Original invoice files go in the `invoices/` folder next to the database file. `books.py init` creates both.

## First-time setup: the company profile

`books.py init` shows the company profile. If it says "not set up", ask the user for their business's
legal name, other names it appears under on invoices (trading names, short forms), VAT number or other
tax ID (GSTIN, MVA number, ...), country, and main currency. Then save it:

`books.py company legal_name="Tulip Trading B.V." "other_names=Tulip Trading;Tulip BV" tax_id="NL852143567B01" country=NL base_currency=EUR`

Other fields: registration_no, address, email, tax_regime. Run `books.py company` to see it, and the same command with
field=value to change it. This profile is how payables and receivables are told apart, so do not skip it.

## Tax rules for any country

There are no built-in rule packs. You work out the rules for the company's country yourself, save them,
and check every invoice against what you saved, so all invoices are judged the same way.

**Setting up** (right after the company profile, and whenever `books.py rules` has no entry for the company's country):

1. Ask about the tax situation in plain words and save it as `tax_regime`. For example: registered for VAT/GST or not;
   which scheme (India: regular or composition; small-business exemptions such as NL's KOR); goods or services;
   selling to businesses, consumers or both; buying or selling abroad.
2. Research the current rules for that country and situation online. Tax rates and invoice rules change often
   (India rebuilt its GST rates in 2025), so what you remember may be out of date. If you have a web search or fetch
   tool, you must use it before saving: confirm the rates, the invoice requirements and any e-invoicing rules on the
   tax authority's own pages, and put the links you actually read in `sources`. Only if you have no web tool at all,
   or it fails, use what you know, write "not verified online" in `notes`, and tell the user.
3. Save them: `books.py rules NL rules.json`. Required keys: `tax_name`, `rates`, `invoice_must_show`. Add whatever
   else applies, for example:

```json
{
  "tax_name": "VAT (btw)",
  "rates": [{"rate": 21, "applies_to": "standard"}, {"rate": 9, "applies_to": "food, books, some services"},
            {"rate": 0, "applies_to": "intra-EU supplies to businesses, exports"}],
  "tax_id": {"name": "btw-id", "pattern": "NL + 9 digits + B + 2 digits", "example": "NL123456789B01"},
  "invoice_must_show": ["sequential number", "issue date", "supplier name, address, VAT number",
                        "customer name and address", "VAT rate and amount per rate"],
  "cross_border": [{"case": "services bought from a business abroad",
                    "treatment": "reverse charge: no foreign VAT on the invoice; declare Dutch VAT yourself"}],
  "e_invoicing": "what is mandatory, for whom, from when",
  "invoice_title": "heading the law requires on invoices, if any (India: Tax Invoice)",
  "item_code_name": "name of a required per-line product/service code, if any (India: HSN/SAC)",
  "record_retention_years": 7,
  "notes": "assumptions, anything uncertain",
  "sources": ["https://..."]
}
```

4. Show the user a short plain-language summary of what you saved, and say these are checks to help them, not tax advice.

**Keeping them current:** research again and save when `checked_on` is more than a year old, when an invoice shows a
rate or situation the saved rules do not cover, or when the user says something changed. Afterwards, re-check the
invoices still waiting for review with `books.py taxcheck`.

**Other countries:** when an invoice comes from or goes to another country, the main treatment comes from the company's
own country rules (`cross_border`). If you also need the other country's details (its tax ID format, its rates when
foreign tax was charged), save rules for that country too.

**Checking each invoice:** add `tax_scenario` and `checks` to the invoice JSON before ingesting it:

```json
"tax_scenario": "service bought from a Norwegian business (outside the EU) by an NL business: reverse charge",
"checks": [
  {"rule": "no foreign VAT charged", "result": "pass", "country": "NL"},
  {"rule": "reverse charge wording", "result": "warn", "country": "NL",
   "detail": "invoice does not state that VAT is reverse charged"}
]
```

- `tax_scenario`: domestic or cross-border, goods or services, business or consumer buyer, and who pays the tax.
- Check against the saved rules only: required fields, whether the rate fits this kind of supply, the tax amount,
  both parties' tax ID formats, wording that must appear, e-invoicing requirements (for example an IRN and QR code
  on Indian e-invoices above the threshold). If a rule you need is missing, update the rules first.
- `fail`: clearly breaks a saved rule. `warn`: likely wrong, or you cannot confirm it. `pass`: checked and fine.
  `warn` and `fail` show as flags for the bookkeeper. Say why in `detail`.
- To redo an invoice's checks: `books.py taxcheck 12 checks.json` with the same two keys. It replaces the old checks.

## Adding an invoice the user uploads

1. Copy the original file into the `invoices/` folder next to the database, with a clear name
   (for example `acme-INV-1042.pdf`). The bookkeeper opens it from the dashboard to check your work.
2. Read the invoice. If it is a PDF you cannot read directly, extract its text or render its pages first.
3. Extract both the `seller` (who issued the invoice) and the `buyer` (who it is addressed to).
   Do not decide payable or receivable yourself: `ingest` compares seller and buyer with the company
   profile (tax ID first, then names) and works it out.
   - Our company is the buyer → `payable` (a bill to pay). The seller becomes the vendor contact.
   - Our company is the seller → `receivable` (we invoiced a customer). The buyer becomes the customer contact.
   - If it refuses with "cannot tell", the company's name or tax ID on the invoice did not match.
     Ask the user which it is. If the invoice uses a name for the company that is not in the profile,
     offer to add it to `other_names`. Only add `"kind"` to the JSON when the user has told you.
4. Write the extracted data as JSON (see below) to a temporary file and run `books.py ingest <file>`.
   A JSON list of several invoices also works; each is saved or refused on its own.
5. Tell the user what you saved, its id, and any `flags` in the output. The invoice is now
   waiting in the dashboard's Review tab.

```json
{
  "seller": {"name": "Acme Supplies Ltd", "tax_id": "GB123456789", "country": "GB",
             "address": "1 Mill Lane, Leeds LS1 4AB",
             "bank": {"iban": "GB82 WEST 1234 5698 7654 32", "bic": "WESTGB2L",
                      "bank_name": "Westminster Bank", "account_holder": "Acme Supplies Ltd"}},
  "buyer":  {"name": "Tulip Trading B.V.", "tax_id": "NL852143567B01", "country": "NL"},
  "number": "INV-1042",
  "issue_date": "2026-11-28",
  "due_date": "2026-12-28",
  "currency": "USD",
  "subtotal": "1200.00",
  "tax": "216.00",
  "total": "1416.00",
  "source_file": "acme-INV-1042.pdf",
  "notes": "PO 7781. Bank details on page 2.",
  "account": "5000",
  "lines": [
    {"description": "Steel brackets", "quantity": "100", "unit_price": "12.00", "amount": "1200.00",
     "tax_rate": "18", "code": "7326", "unit": "NOS"}
  ]
}
```

`tax_rate`, `code` (HSN/SAC or other item code) and `unit` (NOS, KGS, ...) per line, and `tax_split` and `place_of_supply` on the
invoice, are optional: copy them when printed; tax returns use them.

`account` is optional: the ledger account for the amount before tax (see **The ledger**). Leave it out for
the default (5000 Purchases and expenses on bills, 4000 Sales on invoices) unless the chart has a better one,
such as 6200 Rent for a rent bill.

Rules for extraction:
- Copy values exactly as printed. Never invent or estimate a value. Leave out a field you cannot find,
  and say so in `notes` (for example "due date not printed; terms say net 30").
  If the terms say "net 30" and no due date is printed, you may compute it, and say so in `notes`.
- Required: `seller.name`, `buyer.name`, `number`, `issue_date`, `total`.
- `tax_id` is the VAT number, GSTIN or other tax ID exactly as printed; spaces and dots are fine.
  `country` is a 2-letter code (NL, NO, DE, IN, GB, ...). Include them whenever the invoice shows them.
- Dates are `YYYY-MM-DD`. Watch day/month order: use the invoice's country and other dates on it to decide,
  and note it if it is still ambiguous.
- Amounts are plain decimal strings: `"1234.50"`. No currency symbols, no thousands separators,
  and a dot for decimals (convert `1.234,50` to `"1234.50"`).
- `currency` is a 3-letter ISO code (USD, EUR, GBP, INR, ...). If left out, the company's main currency is used.
- Contacts are matched by tax ID, then by name. When the invoice has no tax ID, reuse the exact spelling of an
  existing contact if it is the same business (check with `books.py contacts`).
- Discounts, shipping and similar charges go in `lines` as their own line (discounts negative).
- `seller.bank` is the account the invoice asks to be paid into, copied character for character.
  Fields: iban, account_number (when there is no IBAN), bank_code (sort code, routing number, IFSC),
  bic, bank_name, account_holder, currency. If `ingest` says the IBAN or BIC is not valid, re-read it;
  if it really is printed that way, leave `bank` out, say so in `notes`, and tell the user, because a wrong
  IBAN on an invoice can be a typo or fraud.

When `ingest` refuses an invoice it lists every problem. Fix the ones that are your extraction
mistakes and run it again. If it says `duplicate`, do not change the number to get around it:
tell the user it is already in the books and give the existing id.

Bank flags matter most. "BANK DETAILS CHANGED" means the invoice asks for payment to an account
that is not the vendor's verified one: tell the user plainly, and say they should confirm the change with
the vendor using contact details they already had, not ones printed on this invoice.
"bank account not verified yet" is normal for a new vendor.

`flags` are arithmetic or date checks that failed (for example "line items do not add up to subtotal").
They do not block saving. Re-read the invoice: if you misread a number, fix it with `books.py update`;
if the invoice itself is wrong, leave it and tell the user, so the bookkeeper sees it.

## Receipts and cash expenses

Most small spending has a receipt or till slip, not an invoice: fuel, a taxi, office tea, a cash purchase.
Ingest it the same way, with `"receipt": true`:

```json
{"receipt": true, "seller": {"name": "Shell Station A12"}, "issue_date": "2026-12-03", "currency": "EUR",
 "total": "60.50", "tax": "10.50", "account": "6300", "paid": {"method": "cash"},
 "lines": [{"description": "Diesel 32 l", "amount": "50.00"}], "source_file": "shell-2026-12-03.jpg"}
```

- A receipt is always something the company bought, so no buyer is needed. Leave `number` out if none is
  printed: it gets `RECEIPT <date> <total>`, so the same slip uploaded twice is caught as a duplicate.
- Put it on a fitting expense `account` (add one such as 6300 Fuel or 6400 Travel if the chart lacks it).
  Copy the tax only if the receipt shows it separately; otherwise leave `tax` out.
- `paid` records the payment at once. Use it only when the receipt shows it was paid in **cash**: cash
  payments go to account 1000 Cash (petty cash). Paid by card or bank transfer? Leave `paid` out; the
  payment is recorded when the bank statement line is matched, so it is not counted twice.
- Taking cash out of the bank for petty cash: ignore that bank line with `--account 1000`.
- Like every bill, a receipt counts only once the bookkeeper approves it.

## Creating and sending invoices

When the user asks you to invoice a customer:

1. Make sure the customer is a contact (`books.py contacts`); you can also pass their details inline.
2. Use the saved tax rules to pick each line's tax rate and any wording the invoice must carry
   (for example "VAT reverse charged" for an EU business customer), and put that wording in `notes`.
3. Write a draft and run `books.py draft draft.json`:

```json
{
  "customer": {"id": 7},
  "lines": [
    {"description": "Consulting, November", "quantity": "10", "unit_price": "95.00", "tax_rate": "21"},
    {"description": "Travel", "unit_price": "40.00", "tax_rate": "0"}
  ],
  "due_date": "2027-01-08",
  "currency": "EUR",
  "notes": "Thank you for your business.",
  "tax_scenario": "domestic B2B service",
  "checks": [{"rule": "rate fits supply", "result": "pass", "country": "NL"}]
}
```

   When the rules require it, also give:
   - `"code"` on each line: the product or service code (India: HSN for goods, SAC for services).
   - `"place_of_supply"`: India: the customer's state and code, e.g. `"Maharashtra (27)"`.
   - `"tax_split"`: how each rate's tax is divided and named on the invoice. India: `"CGST 50, SGST 50"` when you
     and the place of supply are in the same state, `"IGST 100"` when they are not. Each part is rounded separately.
     Leave it out where one undivided tax is shown (most VAT countries).

   `customer` can instead be `{"name": ..., "tax_id": ..., "address": ..., "country": ...}` for someone new.
   Amounts, tax per rate and totals are calculated for you. Leave `due_date` out to use the customer's payment terms.
   Change lines later with `books.py draftlines ID lines.json` (a JSON list of lines).
4. Tell the user the total and that the draft is waiting in the dashboard's Review tab. A person checks it and
   clicks **Issue**, which gives it the next number (company `invoice_prefix` and `next_invoice_no`, set in Settings
   or with `books.py company`), today's date, and locks it. You cannot issue invoices. In the prefix, `{year}` is the
   calendar year and `{fy}` the April-to-March financial year (e.g. `SGT/{fy}/` gives `SGT/2026-27/0001`); for an
   Indian business suggest `{fy}` and remind them to set the next number back to 1 each April.
5. To send it: `books.py render ID` writes a printable HTML file next to the invoice files. Turn it into a PDF with
   what you have (for example a headless browser's print-to-PDF), or ask the user to open
   "Print / save as PDF" in the dashboard. If you have an email tool, prepare the email with the PDF attached as a
   **draft** for the user to send, or send it only after the user has approved that exact recipient and text.
   Then record it: `books.py sent ID --to customer@example.com`.

Issued invoices cannot be edited. A mistake is fixed by voiding it in the dashboard and issuing a new one
(credit notes are not supported yet).

## E-invoicing (India: IRN and e-way bills)

Some countries need an invoice registered with the tax authority before it is valid. In India, businesses
above the turnover limit must get an IRN from the Invoice Registration Portal (IRP) for B2B invoices, exports
and credit notes. Check the current limit and deadlines (they change) and whether this company is covered.

1. Issue the invoice as usual (a person issues it). Then `books.py show ID` gives everything for the upload:
   the invoice, lines with HSN code, unit and rate, tax per rate and per part, our company and the customer.
2. Research the current e-invoice JSON schema (INV-01) and its validation rules on the official IRP / NIC
   pages, and build the JSON from `show` only: document type, number and date, seller and buyer GSTIN, legal
   name, address with PIN and state code, place of supply, each item (service or goods by HSN, quantity,
   unit code, price, taxable value, GST rate and tax amounts) and the totals. Check your item totals add up
   to the invoice totals. Missing details (a PIN, the customer's state code, a unit) mean asking the user,
   and fixing the contact or a new draft, not guessing. Write it next to the database, e.g.
   `books/e-invoices/SGT-2026-27-0001.json`, and save what you learned about the schema in the India rules.
3. The user (or their GST software) uploads it to the IRP. Nothing here calls the portal.
4. Save what the IRP returns: `books.py einvoice ID irn=<Irn> ack_no=<AckNo> ack_date="<AckDt>"
   signed_qr=<SignedQRCode>`. The printed invoice must show the QR code: make a PNG of the SignedQRCode
   text with any QR tool available (for example Python's `qrcode` package in a temporary virtual
   environment, or `qrencode`), check it is not truncated, and add `qr_image=<file.png>`. It is stored in
   the database and printed with the IRN and acknowledgement.
5. E-way bill: when goods worth more than the limit are moved (check the current limit and rules), the user
   generates it on the e-way bill portal or with the IRN. Save it with `books.py einvoice ID ewb_no=...
   ewb_date="..." ewb_valid_until="..."`; it prints on the invoice.
6. An IRN can be cancelled only within the portal's time limit. If the user cancels one, void the invoice
   here too and say so; never reuse its number.

## Bank statements and matching payments

When the user gives you a bank statement (CSV export, PDF, MT940 or CAMT file, or a screenshot):

1. Find which of the company's accounts it is: `books.py bank list company`, matching the IBAN or account
   number printed on the statement. If it is not there, ask the user and add it with `books.py bank add company ...`.
2. Read every line and write JSON. Money in is positive, money out negative, plain numbers:

```json
{
  "file": "abn-2026-11.csv",
  "opening_balance": "12000.00",
  "closing_balance": "12976.00",
  "transactions": [
    {"date": "2026-11-28", "amount": "1416.00", "counterparty": "Blue Fern BV",
     "counterparty_iban": "NL91ABNA0417164300", "description": "Payment INV-2026-0001", "bank_ref": "TX123"},
    {"date": "2026-11-30", "amount": "-440.00", "counterparty": "Fjord Data AS", "reference": "FD-77"}
  ]
}
```

   Fields per line: date, amount, currency (defaults to the account's), counterparty, counterparty_iban,
   description, reference, bank_ref (the bank's own id for the line, if shown). Always include
   `opening_balance` and `closing_balance` when the statement shows them: the import is refused if the lines
   do not add up, which catches a missed or misread line.
3. Import: `books.py statement ACCOUNT_ID statement.json`. Lines imported before are skipped, so overlapping
   statements are fine.
4. `books.py txns` lists unmatched lines, each with suggested invoices and the reasons (invoice number in the
   text, amount equals the open balance, name, their bank account). Tell the user what you found:
   likely matches, and lines with no match. Point out any warning that money went to an account that is not a
   verified account of the vendor.
5. The bookkeeper confirms matches in the dashboard's **Bank** tab. When the user tells you to, you can match
   with `books.py match TXN_ID INVOICE_ID [--amount 500.00]` (one line can pay several invoices; leave
   `--amount` out to match as much as fits), or mark a line that pays no invoice with
   `books.py ignore TXN_ID --note "bank fee" [--account 6100]`. The account is where the line goes in the ledger
   (bank fees, salaries, loan); without one it stays in 1900 Suspense. Leave transfers between the company's
   own accounts without an account: both sides land in Suspense and cancel out. Matching records a payment on the invoice; removing that payment
   unmatches the line.

Only approved invoices in the same currency can be matched.

## The ledger

The books keep a double-entry ledger. It is not posted by hand: the `ledger` view works it out from
approved invoices, payments, bank lines and approved journal entries, so it always balances:

| Source | Debit | Credit |
| --- | --- | --- |
| Approved bill | expense account (amount before tax), 1200 input tax | 2000 Accounts payable |
| Approved invoice | 1100 Accounts receivable | sales account, 2100 output tax |
| Payment | BANK-id if matched to a bank line, else 1000 Cash | (reverse of the above) |
| Bank line, part not matched | its account, or 1900 Suspense | the bank, or the reverse |

- Chart of accounts: `books.py accounts`. The system accounts (1000, 1100, 1200, 1900, 2000, 2100, 3000,
  4000, 5000) and one `BANK-<id>` per company bank account always exist. Add accounts the business needs
  with `books.py account 6200 name="Rent" type=expense` (types: asset, liability, equity, income, expense),
  or rename one with `books.py account 4000 name="Omzet"`. At setup, offer a short chart that fits the
  country and business (a shop needs stock and rent; a consultant needs travel and software); keep it small.
- Journal entries are for what no invoice or bank line covers: opening balances, depreciation, loans,
  owner's money, corrections. Draft one with `books.py journal entry.json`:
  `{"date": "2026-01-01", "memo": "Opening balances", "currency": "EUR", "lines": [{"account": "BANK-1", "debit": "5000"}, {"account": "3000", "credit": "5000"}]}`.
  It must balance. It counts only after a person approves it in the dashboard's **Ledger** tab;
  `books.py journals` lists those waiting. Only draft one when the user asks for it or agrees to it.
- Reports: `books.py report pl --from 2026-04-01 --to 2027-03-31` (profit and loss),
  `books.py report bs --to 2027-03-31` (balance sheet), `books.py report trial --to ...` (trial balance),
  and `books.py ledger --account 6200 --from ... --to ...` for the entries behind a number. Use the
  company's financial year (April to March in India). Each currency is reported on its own: there is
  no exchange to a base currency yet.
- Money in 1900 Suspense is bank activity nobody has explained yet. Mention it when you report: the
  numbers are not final until it is matched or given an account.
- These reports help the bookkeeper and accountant; they are not filed accounts or tax returns.

## Tax returns (GST, VAT)

The code gives you the data; you build the return from it, because return formats change often.
Prepare returns for the bookkeeper or accountant to check and file. Never file one yourself.

1. `books.py taxreport --from 2026-11-01 --to 2026-11-30` returns every approved sale and purchase dated in
   the period with the customer's or vendor's tax ID, country, place of supply, and taxable value and tax per
   rate and per part (CGST, SGST, IGST, or `tax` when undivided), plus `totals` per kind, currency and rate,
   and `items`: sales per item code (HSN/SAC), unit and rate, split by whether the customer has a tax ID.
   A line with no `unit` needs one before an Indian HSN summary is complete: ask the user, and set units
   on invoice drafts (`unit` per line, e.g. the GST UQC code) so the next return has them.
   Read `notes` first and tell the user about them: invoices still waiting for review are left out, and a
   rate of `null` means the bill's lines did not give one (fix it with `books.py update ID tax_split=...` or
   by re-reading the bill).
2. Research the authority's current return format before building it, preferring its own pages:
   for India the GST portal's GSTR-1 JSON (offline tool) schema and the GSTR-3B tables; for VAT, the
   country's return boxes. Save what you learn in the country rules (for example a `returns` key) with
   sources, so next month uses the same mapping. Check thresholds again each time (India: when a B2C
   inter-state invoice counts as "large").
3. Build the file or the figures from `taxreport` only. Do not add sales or bills it does not contain.
   Write files next to the database (for example `books/returns/GSTR1-2026-11.json`), show the user the
   totals per table, and say what you could not place (for example a sale with no place of supply).
4. Matching what suppliers filed (India: GSTR-2B). Read the file the user downloads from the portal, write
   it as `[{"supplier_tax_id", "number", "date", "taxable", "tax", "total"}]`, and run
   `books.py taxmatch 2b.json --from 2026-11-01 --to 2026-11-30 --source GSTR-2B`. Each approved bill with
   tax gets a `GSTR-2B` check: pass when found with the same amounts, warn when missing or different, and
   the bookkeeper sees it on the bill. Report the three lists: `not_filed` (tax on these may not be
   claimable yet; the supplier may file it later, so it can match next month), `differs`, and
   `not_in_books` (bills the user may have missed: ask for them).
5. For GSTR-3B, base input tax credit on bills that matched 2B, and say which were left out and why.
6. VAT and similar returns with numbered boxes: save the boxes once in the country rules as `return`, then
   `books.py vatreturn --from 2026-10-01 --to 2026-12-31` gives each box's taxable amount and tax, and
   `due_cents` (tax to pay; negative is a refund). Research the current return form first and keep it simple:

   ```json
   "return": {"name": "btw-aangifte", "lists": {"EU": ["AT", "BE", "...", "SE"]},
     "boxes": [{"box": "1a", "label": "Sales at 21%", "include": [{"kind": "sale", "party": "domestic", "rates": [21]}]},
               {"box": "3b", "label": "Supplies to EU countries", "include": [{"kind": "sale", "party": "foreign", "countries": "EU"}]},
               {"box": "4a", "label": "Services from outside the EU", "include": [{"kind": "purchase", "party": "foreign", "not_countries": "EU", "reverse_charge": true, "tax": 21}]},
               {"box": "5b", "label": "Input VAT", "include": [{"kind": "purchase", "reverse_charge": false}, {"kind": "purchase", "reverse_charge": true, "tax": 21}]}],
     "due": {"add": ["1a", "4a"], "subtract": ["5b"]}}
   ```

   A box adds up every tax line that matches any of its filters. Filter keys: `kind` (sale, purchase),
   `rates`, `party` (domestic, foreign: compared with the contact's country), `countries` / `not_countries`
   (codes or a list name), `reverse_charge`, `with_tax_id`, and `tax`: `"printed"` (default), `"none"`, or a
   rate, to work out the tax the buyer owes under reverse charge (put that box in both `add` and, for the
   deduction, a box in `subtract`). Boxes you cannot fill from the books (corrections, import VAT paid at
   customs) get an empty `include`; tell the user to fill them in. `set_rules` checks the structure.
   Read `notes` and `unplaced` before you report: tax lines that fit no box, unknown rates, and documents in
   another currency (not converted yet) are listed there, never silently dropped. Round to whole units only
   if the form asks for it, and say which way.
7. Mark reverse charge: set `"reverse_charge": true` when ingesting a bill or drafting an invoice where the
   buyer accounts for the tax (EU business services, imported services, domestic reverse charge), and
   check the contact's `country` is right: boxes depend on both.
8. Record purchases with what the return needs: `tax_split` (e.g. `"IGST 100"` or `"CGST 50, SGST 50"`),
   `place_of_supply`, and per line `tax_rate` and `code` when the bill shows them.

## Things you must not do

- Do not approve or reject invoices. There is no command for it on purpose: that is the bookkeeper's job.
- Do not write to the database with your own SQL. Use `books.py` commands so every change is logged.
- Do not record a payment unless the user tells you it was paid (amount and date, or "paid in full today").
  Do not match or ignore bank lines unless the user tells you to; suggest, and let them confirm.
- Do not register e-invoices or generate e-way bills yourself, and never type portal credentials.
- Do not file tax returns or upload anything to a tax portal; prepare them for a person to check and file.
- Do not approve journal entries. There is no command for it: a person approves them in the dashboard.
- Do not send an invoice or any email without the user's explicit OK for that recipient and message.
- Do not verify bank accounts. There is no command for it: a person confirms details outside the invoice
  and marks them verified in the dashboard. Never tell the user an account is safe to pay because it
  appears on an invoice.

## Other commands

- Correct a field you extracted: `books.py update 12 total=1416.00 due_date=2026-12-28`
  Editable: kind, party, number, issue_date, due_date, currency, subtotal, tax, total, notes, account.
  This sends the invoice back to review, so the bookkeeper checks it again. Line items cannot be edited;
  if they are badly wrong, tell the user.
- Record a payment: `books.py pay 12 --amount 500.00 --date 2026-12-09 --method "bank transfer" --reference "TX-991"`
- Overview: `books.py summary` (counts by status, aging, cash and invoicing by month).
- Any question: `books.py query "<SELECT ...>"`. The connection is read-only.
- Contacts (customers and vendors): `books.py contacts` lists them, `books.py contact 7` shows one with its
  invoices, `books.py contact new name="Fjord Data AS" role=vendor tax_id="NO923609016MVA" country=NO payment_terms_days=30`
  adds one, and `books.py contact 7 email=billing@fjord.example` changes one.
  Fields: name, role (customer, vendor, both), tax_id, email, address, country, payment_terms_days, currency, notes.
  Ingest fills in a contact's empty fields from invoices but never overwrites what a person entered.
- Bank accounts: `books.py bank list company` (ours) or `books.py bank list 7` (a contact's).
  When the user gives you account details, add them with
  `books.py bank add company iban="NL91 ABNA 0417 1643 00" bic=ABNANL2A bank_name="ABN AMRO"`
  (or a contact id instead of company). They start unverified until a person verifies them in the dashboard.
  Account numbers cannot be edited; if one changes, the person retires the old one and adds the new one.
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
- `ledger`: entry_date, source (invoice, payment, bank, journal), source_id, memo, currency, account_code,
  account_name, account_type, amount_cents (debit > 0, credit < 0). `chart`: every account.
  Prefer `books.py report` for profit and loss, balance sheet and trial balance.
- Tables: `company`, `country_rules`, `invoice_checks`, `parties` (contacts), `bank_accounts` (party_id empty = ours; status unverified, verified,
  retired), `invoices` (pay_to_account_id), `line_items`, `payments`, `audit_log` (who changed what, when, in UTC).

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
