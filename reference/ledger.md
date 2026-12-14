# The ledger: accounts, journals, profit and loss, balance sheet

Read this for the chart of accounts, journal entries, or any profit and loss, balance sheet or trial balance.

The books keep a double-entry ledger. It is not posted by hand: the `ledger` view works it out from approved
invoices, payments, bank lines and approved journal entries, so it always balances:

| Source | Debit | Credit |
| --- | --- | --- |
| Approved bill | expense account (amount before tax), 1200 input tax | 2000 Accounts payable |
| Approved invoice | 1100 Accounts receivable | sales account, 2100 output tax |
| Approved credit note | the reverse of the bill or invoice it corrects | |
| Payment | BANK-id if matched to a bank line, else 1000 Cash | (reverse of the above; a credit note refund the other way) |
| Payment from a bank line in another currency | BANK-id and FX in the bank's currency, the difference in FX-DIFF | 1100 or 2000 against FX in the invoice's currency |
| Bank line, part not matched | its account, or 1900 Suspense | the bank, or the reverse |

- Chart of accounts: `books.py accounts`. The system accounts (1000, 1100, 1200, 1900, 2000, 2100, 3000, 4000,
  5000, FX, FX-DIFF) and one `BANK-<id>` per company bank account always exist. Add accounts the business needs with
  `books.py account 6200 name="Rent" type=expense` (types: asset, liability, equity, income, expense), or rename
  one with `books.py account 4000 name="Omzet"`. At setup, offer a short chart that fits the country and business
  (a shop needs stock and rent; a consultant needs travel and software); keep it small.
- Journal entries are for what no invoice or bank line covers: opening balances, depreciation, loans, owner's
  money, corrections. Draft one with `books.py journal entry.json`:
  `{"date": "2026-01-01", "memo": "Opening balances", "currency": "EUR", "lines": [{"account": "BANK-1", "debit": "5000"}, {"account": "3000", "credit": "5000"}]}`.
  It must balance. It counts only after a person approves it in the dashboard's **Ledger** tab;
  `books.py journals` lists those waiting. Only draft one when the user asks for it or agrees to it.
  Never approve one: there is no command for it.
- Reports: `books.py report pl --from 2026-04-01 --to 2027-03-31` (profit and loss),
  `books.py report bs --to 2027-03-31` (balance sheet), `books.py report trial --to ...` (trial balance), and
  `books.py ledger --account 6200 --from ... --to ...` for the entries behind a number. Use the company's financial
  year (April to March in India). Each currency is reported on its own: there is no
  one report in the main currency yet, and open foreign invoices are not revalued at year end.
- FX-DIFF holds exchange gains (credit) and losses (debit) on paid invoices. FX holds what one currency gave and another
  received: a USD sale paid in EUR leaves USD +1,000 and EUR -920 there, which cancel out at the invoice's rate.
- Money in 1900 Suspense is bank activity nobody has explained yet. Mention it when you report: the numbers are
  not final until it is matched or given an account.
- These reports help the bookkeeper and accountant; they are not filed accounts or tax returns.
- In SQL: `ledger` (entry_date, source: invoice, payment, bank, journal; source_id, memo, currency, account_code,
  account_name, account_type, amount_cents with debit > 0 and credit < 0) and `chart` (every account).
