# India: GST, returns and e-invoicing

Read this when the company's country is IN, before drafting an invoice, recording a bill's GST details,
preparing a GST return, or doing any e-invoice or e-way bill work. Commands are in `SKILL.md`; generic return
steps are in `tax-returns.md`. Rates, limits and formats change: confirm them online as `SKILL.md` describes.

## Setting up

- In `tax_regime`, record whether the business is GST registered, and on the regular or composition scheme.
- In the rules, set `"invoice_title": "Tax Invoice"` (or what the current rules require) and
  `"item_code_name": "HSN/SAC"`.
- Invoice numbers usually follow the April-to-March financial year: suggest an `invoice_prefix` with `{fy}`
  (e.g. `SGT/{fy}/` gives `SGT/2026-27/0001`), and remind the user to set the next invoice number back to 1
  each April.
- Reports and returns use the financial year: April 1 to March 31.

## Invoices you draft

Give these in the draft JSON when the rules require them:
- `"code"` on each line: HSN for goods, SAC for services. Check how many digits the business's turnover needs.
- `"unit"` on each line: the GST unit code (UQC), e.g. `NOS`, `KGS`. Returns and e-invoices need it.
- `"place_of_supply"`: the customer's state and code, e.g. `"Maharashtra (27)"`.
- `"tax_split"`: `"CGST 50, SGST 50"` when you and the place of supply are in the same state,
  `"IGST 100"` when they are not. Each part is rounded separately.

## Bills you record

Copy what the bill shows: `tax_split` (e.g. `"IGST 100"` or `"CGST 50, SGST 50"`), `place_of_supply`, and per
line `tax_rate`, `code` and `unit`. A bill charging CGST + SGST across states, or IGST within one state, is a
`fail` check. A split on a recorded bill only divides the tax printed on it; it never changes its totals.

## GSTR-1 and GSTR-3B

Follow `tax-returns.md` with these points:
1. `books.py taxreport` gives sales and purchases with GSTIN, place of supply, and CGST, SGST and IGST per rate,
   plus `items`, the HSN summary per code, unit and rate, split by whether the customer has a GSTIN (B2B / B2C).
   A line with no `unit` needs one before the HSN summary is complete: ask the user, and set units on drafts so
   the next return has them.
2. Research the GST portal's current GSTR-1 JSON (offline tool) format and the GSTR-3B tables, and check the
   thresholds each time (for example when a B2C inter-state invoice counts as "large"). Save the mapping in the
   India rules under `returns`, with sources. Credit and debit notes (`doc_type`, with `original_number`) go in the
   credit/debit note tables (CDNR for customers with a GSTIN, CDNUR otherwise), not with invoices; their amounts in
   the report are negative for credit notes.
3. Write the files next to the database, e.g. `books/returns/GSTR1-2026-11.json`, and show the totals per table.
4. GSTR-3B input tax credit: base it on bills that matched GSTR-2B (below), and say which were left out and why.

## GSTR-2B: what suppliers filed

Read the 2B file the user downloads from the portal, write it as
`[{"supplier_tax_id", "number", "date", "taxable", "tax", "total"}]`, and run
`books.py taxmatch 2b.json --from 2026-11-01 --to 2026-11-30 --source GSTR-2B`. Each approved bill with tax gets
a `GSTR-2B` check: pass when found with the same amounts, warn when missing or different. Report the three lists:
`not_filed` (credit on these may not be claimable yet; the supplier may file later, so it can match next month),
`differs`, and `not_in_books` (bills the user may have missed: ask for them).

## E-invoicing (IRN) and e-way bills

Businesses above the turnover limit must get an IRN from the Invoice Registration Portal (IRP) for B2B invoices,
exports and credit notes. Check the current limit and deadlines, and whether this company is covered.

1. Issue the invoice as usual (a person issues it). Then `books.py show ID` gives everything for the upload:
   the invoice, lines with HSN code, unit and rate, tax per rate and per part, our company and the customer.
2. Research the current e-invoice JSON schema (INV-01) and its validation rules on the official IRP / NIC pages,
   and build the JSON from `show` only: document type, number and date, seller and buyer GSTIN, legal name,
   address with PIN and state code, place of supply, each item (service or goods by HSN, quantity, unit code,
   price, taxable value, GST rate and tax amounts) and the totals. Check your item totals add up to the invoice
   totals. Missing details (a PIN, the customer's state code, a unit) mean asking the user, and fixing the
   contact or a new draft, not guessing. Write it next to the database, e.g.
   `books/e-invoices/SGT-2026-27-0001.json`, and save what you learned about the schema in the India rules.
3. The user (or their GST software) uploads it to the IRP. Nothing here calls the portal.
4. Save what the IRP returns: `books.py einvoice ID irn=<Irn> ack_no=<AckNo> ack_date="<AckDt>"
   signed_qr=<SignedQRCode>`. The printed invoice must show the QR code: make a PNG of the SignedQRCode text with
   any QR tool available (for example Python's `qrcode` package in a temporary virtual environment, or
   `qrencode`), check it is not truncated by decoding it back if you can, and add `qr_image=<file.png>`. It is
   stored in the database and printed with the IRN and acknowledgement.
5. E-way bill: when goods worth more than the limit are moved (check the current limit and rules), the user
   generates it on the e-way bill portal or with the IRN. Save it with `books.py einvoice ID ewb_no=...
   ewb_date="..." ewb_valid_until="..."`; it prints on the invoice.
6. An IRN can be cancelled only within the portal's time limit. If the user cancels one, void the invoice here
   too and say so; never reuse its number.

Never register e-invoices, generate e-way bills, or type portal credentials yourself.

## Not supported yet

TDS and TCS, reversing input tax credit when a supplier is not paid within 180 days, matching supplier credit
notes against GSTR-2B, and the annual return (GSTR-9). If the user needs one, say so plainly instead of improvising it in the books.
