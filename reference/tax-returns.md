# Tax returns (VAT, GST and similar)

Read this before preparing any tax return. For India, also read `india.md`.

The code gives you the data; you build the return from it, because return formats change often.
Prepare returns for the bookkeeper or accountant to check and file. Never file one or upload anything to a
tax portal yourself.

## The data

`books.py taxreport --from 2026-11-01 --to 2026-11-30` returns every approved sale and purchase dated in the
period with the customer's or vendor's tax ID, country, place of supply, reverse charge, and taxable value and
tax per rate and per part (`tax` when undivided; CGST, SGST, IGST in India), plus `totals` per kind, currency
and rate, and `items`: sales per item code, unit and rate, split by whether the customer has a tax ID.
Credit notes are in it with negative amounts and `doc_type: "credit_note"` and `original_number`, so totals and
VAT boxes are net; returns that list credit notes separately can pick them out by `doc_type`.

Read `notes` first and tell the user about them: invoices still waiting for review are left out, and a rate of
`null` means a bill's lines gave none and its tax fits none (or several) of the country's saved rates. Fix it
by re-reading the bill, or with `books.py update ID tax_split=...`.

## Building the return

1. Research the authority's current return form or file format, preferring its own pages, and save what you
   learn in the country rules with sources, so the next period uses the same mapping. Check thresholds each time.
2. Build the file or figures from the data only. Do not add sales or bills it does not contain.
3. Write files next to the database (for example `books/returns/<name>-2026-11.json`), show the user the totals
   per box or table, and say what you could not place.

4. Once the user says it is filed, suggest locking the period in the dashboard's Settings, so the books keep matching
   the return. First help them finish what is still open in it: bills to review, bank lines to match, journals to approve.

## Returns with numbered boxes (most VAT returns)

Save the boxes once in the country rules as `return`; then `books.py vatreturn --from 2026-10-01 --to 2026-12-31`
gives each box's taxable amount and tax, and `due_cents` (tax to pay; negative is a refund). Keep it simple:

```json
"return": {"name": "btw-aangifte", "lists": {"EU": ["AT", "BE", "...", "SE"]},
  "boxes": [{"box": "1a", "label": "Sales at 21%", "include": [{"kind": "sale", "party": "domestic", "rates": [21]}]},
            {"box": "3b", "label": "Supplies to EU countries", "include": [{"kind": "sale", "party": "foreign", "countries": "EU"}]},
            {"box": "4a", "label": "Services from outside the EU", "include": [{"kind": "purchase", "party": "foreign", "not_countries": "EU", "reverse_charge": true, "tax": 21}]},
            {"box": "5b", "label": "Input VAT", "include": [{"kind": "purchase", "reverse_charge": false}, {"kind": "purchase", "reverse_charge": true, "tax": 21}]}],
  "due": {"add": ["1a", "4a"], "subtract": ["5b"]}}
```

- A box adds up every tax line that matches any of its filters. Filter keys: `kind` (sale, purchase), `rates`,
  `party` (domestic, foreign: compared with the contact's country), `countries` / `not_countries` (codes or a
  list name), `reverse_charge`, `with_tax_id`, and `tax`: `"printed"` (default), `"none"`, or a rate, to work out
  the tax the buyer owes under reverse charge (put that box in `add` and, for the deduction, a box in `subtract`).
- Boxes you cannot fill from the books (corrections, import VAT paid at customs) get an empty `include`; tell the
  user to fill them in. Saving the rules checks the structure.
- Read `notes` and `unplaced` before you report: tax lines that fit no box, unknown rates, and documents in
  another currency (not converted yet) are listed there, never silently dropped.
- Round to whole units only if the form asks for it, and say which way.

## Reverse charge

Set `"reverse_charge": true` when ingesting a bill or drafting an invoice where the buyer accounts for the tax
(EU business services, imported services, domestic reverse charge), and check the contact's `country` is right:
boxes depend on both.

## What suppliers filed

Where the authority shows what suppliers reported (India: GSTR-2B), write it as
`[{"supplier_tax_id", "number", "date", "taxable", "tax", "total"}]` and run
`books.py taxmatch filing.json --from ... --to ... --source <name>`. Each approved bill with tax gets a check named
after the source: pass when found with the same amounts, warn when missing or different. Report `not_filed`,
`differs` and `not_in_books`.
