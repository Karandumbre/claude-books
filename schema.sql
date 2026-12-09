-- claude-books schema. Safe to run on every connect: tables are created once, views are rebuilt.
-- Money is stored as integer cents to avoid floating-point rounding.
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS parties (
  id      INTEGER PRIMARY KEY,
  name    TEXT NOT NULL UNIQUE COLLATE NOCASE,
  email   TEXT,
  tax_id  TEXT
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
  UNIQUE (kind, party_id, number)
);

CREATE TABLE IF NOT EXISTS line_items (
  id               INTEGER PRIMARY KEY,
  invoice_id       INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  description      TEXT NOT NULL,
  quantity         REAL,
  unit_price_cents INTEGER,
  amount_cents     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS payments (
  id           INTEGER PRIMARY KEY,
  invoice_id   INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  paid_on      TEXT NOT NULL,
  amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  method       TEXT,
  reference    TEXT,
  created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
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

-- One row per invoice with paid amount, balance, overdue days and review flags.
DROP VIEW IF EXISTS invoice_view;
CREATE VIEW invoice_view AS
SELECT
  i.id, i.kind, p.name AS party, i.number, i.issue_date, i.due_date, i.currency,
  i.subtotal_cents, i.tax_cents, i.total_cents,
  COALESCE(pay.paid, 0)                 AS paid_cents,
  i.total_cents - COALESCE(pay.paid, 0) AS balance_cents,
  i.status, i.source_file, i.notes, i.created_at,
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
    CASE WHEN i.total_cents <= 0 THEN 'total is zero or negative; ' ELSE '' END,
  '; ') AS flags
FROM invoices i
JOIN parties p ON p.id = i.party_id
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
