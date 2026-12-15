# OMS Tracker

Pulls shipped outbound orders from Lingxing OMS (xlwms) and emails a formatted
summary of new shipments (tracking number, carrier, outbound time, tracking
link) so I can forward them to customers.

Runs automatically every day on GitHub Actions — no local machine required.

## Setup (one-time, already done)

1. Python 3.10+ installed locally (only needed for local testing)
2. Local dependencies:
   pip install requests python-dotenv
3. Local .env (for local testing only — never committed):
   APP_KEY=...            # Lingxing OMS API Keys page
   APP_SECRET=...         # Lingxing OMS API Keys page
   SMTP_HOST=smtp.gmail.com
   SMTP_PORT=587
   SMTP_USER=you@gmail.com
   SMTP_PASS=...          # Gmail App Password (16 chars, no spaces)
   MAIL_TO=you@gmail.com  # comma-separated for multiple recipients
4. GitHub repository secrets (used by Actions):
   APP_KEY, APP_SECRET, SMTP_USER, SMTP_PASS, MAIL_TO
   — set at Settings -> Secrets and variables -> Actions
5. Baseline seeded once with "python oms_tracker.py --seed" so existing
   shipments don't trigger alerts.

## How it runs

Online (normal operation)
- GitHub Actions runs .github/workflows/oms-tracker.yml daily at
  17:00 UTC = 9:00 AM Pacific (winter) (cron: '0 17 * * *').
- Manual trigger: repo -> Actions tab -> OMS Tracker Daily -> Run workflow.
- After each run, the workflow commits the updated notified.json back to the repo.

Local (for testing)

  Command                              What it does
  -----------------------------------  ------------------------------------------------------------
  python oms_tracker.py                Fetch all shipped orders, email only those not already in
                                       notified.json, then update notified.json
  python oms_tracker.py --seed         Mark ALL currently shipped orders as notified, send no email
  python oms_tracker.py --test-email   Send a fake HTML test email (does not touch notified.json
                                       or call the API)

## How it works

1. Signs each request with HMAC-SHA256 (appKey + compact data json + reqTime,
   keyed by appSecret) -> authcode in URL query.
2. Pages through POST /openapi/v1/outboundOrder/pageList (20 per page).
3. Keeps records where status == 3 and logisticsTrackNo is non-empty.
4. Diffs against notified.json; anything new gets emailed and added to the file.
5. Email is HTML with bold labels, monospace tracking number, carrier, outbound
   time, and a click-to-track link (UPS / USPS / FedEx). Exceptions are flagged
   in red.

## Files

- oms_tracker.py — the script
- .github/workflows/oms-tracker.yml — GitHub Actions schedule + steps
- .env — local secrets (never commit)
- notified.json — memory of already-notified orders (committed so Actions persists it)
- .gitignore — keeps .env out of git
- README.md — this file

## Scheduling details

- Cron is in UTC. '0 17 * * *' = 09:00 Pacific during PST (winter).
  During PDT (summer), it fires at 10:00 Pacific unless changed to '0 16 * * *'.
- GitHub scheduled runs can be delayed 5-15 minutes.
- Private repos pause scheduled workflows after 60 days with no activity; a
  manual run or small commit re-enables them.
- A Node.js 20 deprecation warning on actions/checkout@v4 /
  actions/setup-python@v5 is harmless; bump to v5/v6 when convenient.

## Credential rotation reminders

- Gmail App Password is revoked automatically if you change your Google
  password -> generate a new one and update both .env and the GitHub Secret.
- Lingxing APP_KEY was exposed once in chat -> reset in Lingxing ERP
  (Settings -> Business Configuration -> Global -> Open Interface) if you ever
  get super-admin access, then update .env and GitHub Secrets.