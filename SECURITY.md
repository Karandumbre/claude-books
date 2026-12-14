# Security

claude-books holds invoices and bank details, so please report security problems privately, not in a public issue.

Open the repository's **Security** tab and choose **Report a vulnerability**
(https://github.com/Karandumbre/claude-books/security/advisories/new). Say what you did, what happened and what
someone could do with it. Use made-up invoices, never real ones.

Good things to report: a document or web page that can change the books, approve a bill or verify a bank account; a
way for Claude to approve anything; reading files outside the `invoices/` folder.

Known and intended: the dashboard has no login and listens on this computer only. Do not put it on a network.

Fixes go to `main`, so please check that you have the latest version first.
