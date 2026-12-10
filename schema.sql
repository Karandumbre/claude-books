-- claude-books schema. Safe to run on every connect: tables are created once, views are rebuilt.
-- Money is stored as integer cents to avoid floating-point rounding.
PRAGMA foreign_keys = ON;

-- The business these books belong to. One row. Used to tell payables from receivables.
CREATE TABLE IF NOT EXISTS company (
  id              INTEGER PRIMARY KEY CHECK (id = 1),
  legal_name      TEXT NOT NULL,
  other_names     TEXT,            -- one per line: trading names and spellings seen on invoices
  tax_id          TEXT,            -- VAT number, GSTIN or other tax ID, stored without spaces or dots
  registration_no TEXT,
  address         TEXT,
  country         TEXT,            -- ISO 3166 two-letter code
  base_currency   TEXT NOT NULL DEFAULT 'USD',
  email           TEXT,
  tax_regime      TEXT,            -- e.g. "GST regular, registered; sells B2B and B2C". Columns from here on
                                   -- are added to older databases by books.migrate().
  invoice_prefix  TEXT NOT NULL DEFAULT 'INV-{year}-',  -- {year} becomes the year an invoice is issued
  next_invoice_no INTEGER NOT NULL DEFAULT 1,
  peppol_id       TEXT             -- Peppol participant "scheme:id", e.g. 0106:12345678 or 0192:923609016
);

-- Contacts: customers, vendors, or both.
-- Columns after tax_id are added to older databases by books.migrate().
CREATE TABLE IF NOT EXISTS parties (
  id                 INTEGER PRIMARY KEY,
  name               TEXT NOT NULL UNIQUE COLLATE NOCASE,
  email              TEXT,
  tax_id             TEXT,
  role               TEXT NOT NULL DEFAULT 'vendor' CHECK (role IN ('customer', 'vendor', 'both')),
  address            TEXT,
  country            TEXT,
  payment_terms_days INTEGER,
  currency           TEXT,
  notes              TEXT,
  peppol_id          TEXT
);

CREATE TABLE IF NOT EXISTS invoices (
  id             INTEGER PRIMARY KEY,
  kind           TEXT NOT NULL CHECK (kind IN ('payable', 'receivable')),
  party_id       INTEGER NOT NULL REFERENCES parties(id),
  number         TEXT NOT NULL,
  issue_date     TEXT NOT NULL,
  due_date       TEXT,
  currency       TEXT NOT NULL DEFAULT 'USD',
  subtotal_cents INTEGER NOT NULL,
  tax_cents      INTEGER NOT NULL DEFAULT 0,
  total_cents    INTEGER NOT NULL,
  status         TEXT NOT NULL DEFAULT 'needs_review'
                 CHECK (status IN ('needs_review', 'approved', 'rejected')),
  source_file    TEXT,
  notes          TEXT,
  created_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  side_check     TEXT,  -- how kind was confirmed: 'tax_id', 'name', or 'unconfirmed'
  pay_to_account_id INTEGER REFERENCES bank_accounts(id),  -- the account the invoice asks to be paid into
  tax_scenario   TEXT,  -- Claude's reading of the tax situation, e.g. "import of services NO -> NL, reverse charge"
  issue_state    TEXT CHECK (issue_state IN ('draft', 'issued')),  -- only for invoices created here; NULL if recorded
  sent_at        TEXT,
  sent_to        TEXT,
  place_of_supply TEXT,  -- where the supply is taxed, when the country requires it (e.g. India: state and code)
  tax_split      TEXT,   -- JSON: how each rate's tax is divided, e.g. [{"name":"CGST","share":50},{"name":"SGST","share":50}]
  account_code   TEXT,   -- ledger account for the amount before tax; NULL = 4000 Sales or 5000 Purchases
  reverse_charge INTEGER NOT NULL DEFAULT 0 CHECK (reverse_charge IN (0, 1)),  -- the buyer accounts for the tax
  e_invoice      TEXT,   -- JSON: what a tax authority's e-invoice / e-way bill system returned (India: IRN, QR)
  UNIQUE (kind, party_id, number)
);

-- Bank accounts of our company (party_id NULL) and of contacts.
-- Numbers are never edited: a changed account is a new row, and the old one is retired.
-- Only a person can mark an account verified; one read from an invoice starts unverified.
CREATE TABLE IF NOT EXISTS bank_accounts (
  id                INTEGER PRIMARY KEY,
  party_id          INTEGER REFERENCES parties(id),
  account_holder    TEXT,
  bank_name         TEXT,
  iban              TEXT,
  account_number    TEXT,
  bic               TEXT,
  bank_code         TEXT,   -- sort code, routing number, IFSC, ...
  currency          TEXT,
  status            TEXT NOT NULL DEFAULT 'unverified' CHECK (status IN ('unverified', 'verified', 'retired')),
  source            TEXT NOT NULL CHECK (source IN ('person', 'invoice')),
  source_invoice_id INTEGER REFERENCES invoices(id) ON DELETE SET NULL,
  verified_by       TEXT,
  verified_at       TEXT,
  verify_note       TEXT,   -- how it was confirmed, e.g. "called vendor on number from contract"
  created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CHECK (iban IS NOT NULL OR account_number IS NOT NULL)
);

-- Tax and invoicing rules per country, worked out by Claude (see SKILL.md). One JSON document per country.
-- Saved so every invoice is checked against the same rules until Claude refreshes them.
CREATE TABLE IF NOT EXISTS country_rules (
  country    TEXT PRIMARY KEY,   -- ISO 3166 two-letter code
  rules      TEXT NOT NULL,      -- JSON
  checked_on TEXT NOT NULL,      -- date Claude last researched them
  updated_by TEXT NOT NULL
);

-- What Claude checked on each invoice against those rules. warn and fail show as flags.
CREATE TABLE IF NOT EXISTS invoice_checks (
  id         INTEGER PRIMARY KEY,
  invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  rule       TEXT NOT NULL,
  result     TEXT NOT NULL CHECK (result IN ('pass', 'warn', 'fail')),
  detail     TEXT,
  country    TEXT                -- whose rule it is
);

CREATE TABLE IF NOT EXISTS line_items (
  id               INTEGER PRIMARY KEY,
  invoice_id       INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  description      TEXT NOT NULL,
  quantity         REAL,
  unit_price_cents INTEGER,
  amount_cents     INTEGER NOT NULL,
  tax_rate         REAL,           -- percent; set on invoices created here
  item_code        TEXT,           -- e.g. HSN/SAC code in India
  unit             TEXT            -- unit of quantity as printed or required, e.g. NOS, KGS (India: UQC)
);

CREATE TABLE IF NOT EXISTS payments (
  id           INTEGER PRIMARY KEY,
  invoice_id   INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  paid_on      TEXT NOT NULL,
  amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  method       TEXT,
  reference    TEXT,
  created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  bank_txn_id  INTEGER REFERENCES bank_transactions(id)  -- set when matched to a bank statement line
);

-- Lines from your own bank statements. Claude reads the statement (CSV, PDF, MT940, CAMT, ...) and imports them.
-- A line is matched by recording payments against it (one line can pay several invoices);
-- removing the payment unmatches it. Lines that pay no invoice (fees, transfers) are ignored with a note.
CREATE TABLE IF NOT EXISTS bank_transactions (
  id                INTEGER PRIMARY KEY,
  account_id        INTEGER NOT NULL REFERENCES bank_accounts(id),  -- one of our company's accounts
  booked_on         TEXT NOT NULL,
  amount_cents      INTEGER NOT NULL CHECK (amount_cents <> 0),     -- money in > 0, money out < 0
  currency          TEXT NOT NULL,
  counterparty      TEXT,
  counterparty_iban TEXT,
  description       TEXT,
  reference         TEXT,
  bank_ref          TEXT,            -- the bank's own id for the line, if the statement has one
  statement_file    TEXT,
  fingerprint       TEXT NOT NULL UNIQUE,  -- stops the same line being imported twice
  ignored_note      TEXT,            -- set when a person says this line pays no invoice
  ignored_by        TEXT,
  account_code      TEXT,            -- ledger account for the unmatched part; NULL = 1900 Suspense
  created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Chart of accounts. Bank accounts of our company are accounts too, as BANK-<id> (see the chart view).
-- The system accounts below are what the ledger view posts to; their codes never change, names can.
-- shortcut: system codes are fixed, so a country's own numbering (e.g. Dutch RGS) only fits around them;
-- add a role column mapping when someone needs their statutory codes on those accounts.
CREATE TABLE IF NOT EXISTS ledger_accounts (
  code   TEXT PRIMARY KEY,
  name   TEXT NOT NULL,
  type   TEXT NOT NULL CHECK (type IN ('asset', 'liability', 'equity', 'income', 'expense')),
  system INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO ledger_accounts(code, name, type, system) VALUES
  ('1000', 'Cash and payments not matched to a bank line', 'asset', 1),
  ('1100', 'Accounts receivable', 'asset', 1),
  ('1200', 'Tax paid on purchases (input tax)', 'asset', 1),
  ('1900', 'Suspense: bank lines not yet explained', 'asset', 1),
  ('2000', 'Accounts payable', 'liability', 1),
  ('2100', 'Tax charged on sales (output tax)', 'liability', 1),
  ('3000', 'Opening balances', 'equity', 1),
  ('3100', 'Retained earnings', 'equity', 0),
  ('4000', 'Sales', 'income', 1),
  ('5000', 'Purchases and expenses', 'expense', 1);

-- Manual journal entries: opening balances, depreciation, corrections. Claude may draft them;
-- only approved ones count, and only a person approves. Each must balance per currency.
CREATE TABLE IF NOT EXISTS journals (
  id          INTEGER PRIMARY KEY,
  entry_date  TEXT NOT NULL,
  memo        TEXT NOT NULL,
  status      TEXT NOT NULL DEFAULT 'needs_review' CHECK (status IN ('needs_review', 'approved', 'rejected')),
  created_by  TEXT NOT NULL,
  approved_by TEXT,
  created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS journal_lines (
  id           INTEGER PRIMARY KEY,
  journal_id   INTEGER NOT NULL REFERENCES journals(id) ON DELETE CASCADE,
  account_code TEXT NOT NULL,      -- checked against the chart view in books.py (BANK-<id> has no table row)
  currency     TEXT NOT NULL,
  amount_cents INTEGER NOT NULL CHECK (amount_cents <> 0),  -- debit > 0, credit < 0
  memo         TEXT
);

-- Every change, by Claude or by a person. Never updated or deleted by the app.
CREATE TABLE IF NOT EXISTS audit_log (
  id         INTEGER PRIMARY KEY,
  at         TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  actor      TEXT NOT NULL,
  invoice_id INTEGER,
  action     TEXT NOT NULL,
  detail     TEXT
);

CREATE INDEX IF NOT EXISTS idx_invoices_status ON invoices(status, kind);
CREATE INDEX IF NOT EXISTS idx_payments_invoice ON payments(invoice_id);
CREATE INDEX IF NOT EXISTS idx_audit_invoice ON audit_log(invoice_id);
CREATE INDEX IF NOT EXISTS idx_bank_party ON bank_accounts(party_id);
CREATE INDEX IF NOT EXISTS idx_checks_invoice ON invoice_checks(invoice_id);
CREATE INDEX IF NOT EXISTS idx_payments_txn ON payments(bank_txn_id);
CREATE INDEX IF NOT EXISTS idx_journal_lines ON journal_lines(journal_id);

-- One row per invoice with paid amount, balance, overdue days and review flags.
DROP VIEW IF EXISTS invoice_view;
CREATE VIEW invoice_view AS
SELECT
  i.id, i.kind, p.name AS party, i.number, i.issue_date, i.due_date, i.currency,
  i.subtotal_cents, i.tax_cents, i.total_cents,
  COALESCE(pay.paid, 0)                 AS paid_cents,
  i.total_cents - COALESCE(pay.paid, 0) AS balance_cents,
  i.status, i.source_file, i.notes, i.created_at, i.party_id, i.side_check,
  i.pay_to_account_id, ba.status AS pay_to_status, i.tax_scenario,
  i.issue_state, i.sent_at, i.sent_to, p.email AS party_email, i.place_of_supply, i.tax_split, i.account_code, i.reverse_charge, i.e_invoice,
  CASE WHEN COALESCE(pay.paid, 0) = 0 THEN 'unpaid'
       WHEN COALESCE(pay.paid, 0) < i.total_cents THEN 'partial'
       ELSE 'paid' END AS payment_state,
  CASE WHEN i.due_date IS NOT NULL AND i.total_cents - COALESCE(pay.paid, 0) > 0
       THEN MAX(0, CAST(julianday('now', 'localtime') - julianday(i.due_date) AS INTEGER))
  END AS days_overdue,
  TRIM(
    CASE WHEN i.subtotal_cents + i.tax_cents <> i.total_cents THEN 'subtotal + tax does not equal total; ' ELSE '' END ||
    CASE WHEN li.n > 0 AND li.sum_amount <> i.subtotal_cents THEN 'line items do not add up to subtotal; ' ELSE '' END ||
    CASE WHEN li.bad > 0 THEN 'a line amount is not quantity x unit price; ' ELSE '' END ||
    CASE WHEN i.due_date < i.issue_date THEN 'due date is before issue date; ' ELSE '' END ||
    CASE WHEN COALESCE(pay.paid, 0) > i.total_cents THEN 'overpaid; ' ELSE '' END ||
    CASE WHEN i.total_cents <= 0 THEN 'total is zero or negative; ' ELSE '' END ||
    CASE WHEN i.side_check = 'unconfirmed' AND i.status = 'needs_review' THEN 'payable or receivable not confirmed against your company details; ' ELSE '' END ||
    CASE WHEN ba.status = 'retired' THEN 'asks for payment to a retired bank account; '
         WHEN ba.status = 'unverified' AND EXISTS (
           SELECT 1 FROM bank_accounts v WHERE v.party_id IS ba.party_id AND v.status = 'verified' AND v.id <> ba.id)
         THEN 'BANK DETAILS CHANGED: not the verified account on file. Confirm using contact details you already had before paying; '
         WHEN ba.status = 'unverified' THEN 'bank account not verified yet; '
         ELSE '' END ||
    COALESCE(ck.issues || '; ', '') ||
    CASE WHEN i.issue_state = 'draft' AND NOT EXISTS (
           SELECT 1 FROM bank_accounts WHERE party_id IS NULL AND status = 'verified')
         THEN 'no verified bank account of yours to print on it; ' ELSE '' END ||
    CASE WHEN (SELECT country FROM company) IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM country_rules r WHERE r.country = (SELECT country FROM company))
         THEN 'no tax rules saved for ' || (SELECT country FROM company) || ' yet, so tax was not checked; ' ELSE '' END,
  '; ') AS flags
FROM invoices i
JOIN parties p ON p.id = i.party_id
LEFT JOIN bank_accounts ba ON ba.id = i.pay_to_account_id
LEFT JOIN (SELECT invoice_id, group_concat(
             UPPER(result) || ' ' || rule || COALESCE(': ' || detail, ''), '; ') AS issues
           FROM invoice_checks WHERE result IN ('warn', 'fail') GROUP BY invoice_id) ck
  ON ck.invoice_id = i.id
LEFT JOIN (SELECT invoice_id, SUM(amount_cents) AS paid FROM payments GROUP BY invoice_id) pay
  ON pay.invoice_id = i.id
LEFT JOIN (
  SELECT invoice_id, COUNT(*) AS n, SUM(amount_cents) AS sum_amount,
         SUM(quantity IS NOT NULL AND unit_price_cents IS NOT NULL
             AND ABS(quantity * unit_price_cents - amount_cents) > 1) AS bad
  FROM line_items GROUP BY invoice_id) li
  ON li.invoice_id = i.id;

-- Open balances of approved invoices by age. Grouped by currency so amounts are never mixed.
DROP VIEW IF EXISTS aging;
CREATE VIEW aging AS
SELECT kind, currency,
  SUM(CASE WHEN COALESCE(days_overdue, 0) = 0 THEN balance_cents ELSE 0 END) AS current_cents,
  SUM(CASE WHEN days_overdue BETWEEN 1 AND 30 THEN balance_cents ELSE 0 END)  AS d1_30_cents,
  SUM(CASE WHEN days_overdue BETWEEN 31 AND 60 THEN balance_cents ELSE 0 END) AS d31_60_cents,
  SUM(CASE WHEN days_overdue BETWEEN 61 AND 90 THEN balance_cents ELSE 0 END) AS d61_90_cents,
  SUM(CASE WHEN days_overdue > 90 THEN balance_cents ELSE 0 END)              AS d90_plus_cents,
  SUM(balance_cents) AS open_cents,
  COUNT(*) AS open_invoices
FROM invoice_view
WHERE status = 'approved' AND balance_cents > 0
GROUP BY kind, currency;

-- Amount invoiced per month (approved only).
DROP VIEW IF EXISTS monthly_billed;
CREATE VIEW monthly_billed AS
SELECT substr(issue_date, 1, 7) AS month, kind, currency,
       COUNT(*) AS invoices, SUM(total_cents) AS billed_cents
FROM invoice_view WHERE status = 'approved'
GROUP BY 1, 2, 3;

-- Cash actually moved per month: receivable payments are money in, payable payments money out.
DROP VIEW IF EXISTS monthly_cash;
CREATE VIEW monthly_cash AS
SELECT substr(pm.paid_on, 1, 7) AS month, i.kind, i.currency,
       SUM(pm.amount_cents) AS paid_cents
FROM payments pm JOIN invoices i ON i.id = pm.invoice_id
WHERE i.status = 'approved'
GROUP BY 1, 2, 3;

-- Bank statement lines with how much of each is matched to invoices.
DROP VIEW IF EXISTS bank_txn_view;
CREATE VIEW bank_txn_view AS
SELECT t.*, COALESCE(ba.iban, ba.account_number) AS account, ba.bank_name,
  COALESCE(m.cents, 0)                       AS matched_cents,
  ABS(t.amount_cents) - COALESCE(m.cents, 0) AS unmatched_cents,
  CASE WHEN t.ignored_note IS NOT NULL THEN 'ignored'
       WHEN COALESCE(m.cents, 0) = 0 THEN 'unmatched'
       WHEN m.cents < ABS(t.amount_cents) THEN 'partial'
       ELSE 'matched' END AS state
FROM bank_transactions t
JOIN bank_accounts ba ON ba.id = t.account_id
LEFT JOIN (SELECT bank_txn_id, SUM(amount_cents) AS cents FROM payments
           WHERE bank_txn_id IS NOT NULL GROUP BY bank_txn_id) m ON m.bank_txn_id = t.id;

-- Every account, including one per bank account of our company.
DROP VIEW IF EXISTS chart;
CREATE VIEW chart AS
SELECT code, name, type, system FROM ledger_accounts
UNION ALL
SELECT 'BANK-' || id, 'Bank ' || COALESCE(bank_name || ' ', '') || COALESCE(iban, account_number), 'asset', 1
FROM bank_accounts WHERE party_id IS NULL;

-- The double-entry ledger, worked out from the books: debits > 0, credits < 0.
-- Every source posts balanced amounts in one currency, so each currency balances on its own.
--   approved invoice   receivable: AR / sales + output tax     payable: expense + input tax / AP
--   payment            to BANK-<id> when matched to a bank line, else 1000 Cash
--   bank line          the part not matched to a payment, against its account or 1900 Suspense
--   approved journal   as entered
DROP VIEW IF EXISTS ledger;
CREATE VIEW ledger AS
WITH inv AS (SELECT * FROM invoices WHERE status = 'approved'),
pay AS (SELECT pm.*, i.kind, i.currency, i.number, t.account_id
        FROM payments pm JOIN inv i ON i.id = pm.invoice_id
        LEFT JOIN bank_transactions t ON t.id = pm.bank_txn_id),
bank_rest AS (  -- the signed part of each bank line that no payment on an approved invoice explains
  SELECT t.id, t.booked_on, t.currency, t.account_id, t.account_code,
         COALESCE(t.ignored_note, t.counterparty, t.description) AS memo,
         t.amount_cents - (CASE WHEN t.amount_cents > 0 THEN 1 ELSE -1 END) * COALESCE(m.cents, 0) AS rest
  FROM bank_transactions t
  LEFT JOIN (SELECT bank_txn_id, SUM(amount_cents) AS cents FROM pay GROUP BY bank_txn_id) m ON m.bank_txn_id = t.id),
rows AS (
  SELECT issue_date AS entry_date, 'invoice' AS source, id AS source_id, number AS memo, currency,
         CASE kind WHEN 'receivable' THEN '1100' ELSE '2000' END AS account_code,
         CASE kind WHEN 'receivable' THEN total_cents ELSE -total_cents END AS amount_cents FROM inv
  UNION ALL
  SELECT issue_date, 'invoice', id, number, currency,
         COALESCE(account_code, CASE kind WHEN 'receivable' THEN '4000' ELSE '5000' END),
         CASE kind WHEN 'receivable' THEN tax_cents - total_cents ELSE total_cents - tax_cents END FROM inv
  UNION ALL
  SELECT issue_date, 'invoice', id, number, currency,
         CASE kind WHEN 'receivable' THEN '2100' ELSE '1200' END,
         CASE kind WHEN 'receivable' THEN -tax_cents ELSE tax_cents END FROM inv
  UNION ALL
  SELECT paid_on, 'payment', id, number, currency,
         COALESCE('BANK-' || account_id, '1000'),
         CASE kind WHEN 'receivable' THEN amount_cents ELSE -amount_cents END FROM pay
  UNION ALL
  SELECT paid_on, 'payment', id, number, currency,
         CASE kind WHEN 'receivable' THEN '1100' ELSE '2000' END,
         CASE kind WHEN 'receivable' THEN -amount_cents ELSE amount_cents END FROM pay
  UNION ALL
  SELECT booked_on, 'bank', id, memo, currency, 'BANK-' || account_id, rest FROM bank_rest
  UNION ALL
  SELECT booked_on, 'bank', id, memo, currency, COALESCE(account_code, '1900'), -rest FROM bank_rest
  UNION ALL
  SELECT j.entry_date, 'journal', j.id, COALESCE(l.memo, j.memo), l.currency, l.account_code, l.amount_cents
  FROM journal_lines l JOIN journals j ON j.id = l.journal_id WHERE j.status = 'approved'
)
SELECT r.*, c.name AS account_name, c.type AS account_type
FROM rows r LEFT JOIN chart c ON c.code = r.account_code
WHERE r.amount_cents <> 0;
