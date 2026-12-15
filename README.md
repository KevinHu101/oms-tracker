# OMS Tracker

Pulls shipped outbound orders from Lingxing OMS (xlwms) and emails a formatted
summary of **new** shipments (tracking number, carrier, outbound time, tracking
link) so I can forward them to customers.

## Setup (one-time)

1. Python 3.10+ installed
2. Install dependencies:
   ```
   pip install requests python-dotenv
   ```
3. Create `.env` in this folder with:
   ```
   APP_KEY=...            # Lingxing OMS API Keys page
   APP_SECRET=...         # Lingxing OMS API Keys page
   SMTP_HOST=smtp.gmail.com
   SMTP_PORT=587
   SMTP_USER=you@gmail.com
   SMTP_PASS=...          # Gmail App Password (16 chars, no spaces)
   MAIL_TO=you@gmail.com  # comma-separated for multiple recipients
   ```
4. First time only — seed the baseline so existing shipments don't trigger alerts:
   ```
   python oms_tracker.py --seed
   ```

## Normal use

Run manually:
```
python oms_tracker.py
```

Or schedule with Windows Task Scheduler to run daily (see below).

## Modes

| Command | What it does |
| --- | --- |
| `python oms_tracker.py` | Fetch all shipped orders, email only those not already in `notified.json`, then update `notified.json` |
| `python oms_tracker.py --seed` | Mark ALL currently shipped orders as notified, send no email |
| `python oms_tracker.py --test-email` | Send a fake HTML test email to verify Gmail/SMTP settings |

## How it works

1. Signs each request with HMAC-SHA256 (`appKey + compact data json + reqTime`, keyed by `appSecret`) → `authcode` in URL query.
2. Pages through `POST /openapi/v1/outboundOrder/pageList` (20 per page).
3. Keeps records where `status == 3` and `logisticsTrackNo` is non-empty.
4. Diffs against `notified.json`; anything new gets emailed and added to the file.
5. Email is HTML with bold labels, monospace tracking number, carrier, outbound
   time, and a click-to-track link (UPS / USPS / FedEx).

## Files

- `oms_tracker.py` — the script
- `.env` — secrets (never commit)
- `notified.json` — local memory of already-notified orders (never commit)
- `.gitignore` — keeps the two above out of git

## Windows Task Scheduler (daily)

Create a Basic Task:
- Trigger: Daily, e.g. 9:00 AM
- Action: Start a program
  - Program: `python` (or full path, e.g. `C:\Users\kevin\AppData\Local\Microsoft\WindowsApps\python3.12.exe`)
  - Arguments: `oms_tracker.py`
  - Start in: `C:\Users\kevin\Desktop\!School\Coding\OMS_Tracker`

Check "Run only when user is logged on" is fine; if you want it to run
without being logged in, use "Run whether user is logged on or not" and
provide your Windows password.

## Credential rotation reminders

- Gmail App Password is revoked automatically if you change your Google
  password → generate a new one and update `.env`.
- Lingxing `APP_KEY` was exposed once in chat → rotate in OMS backend when
  convenient, then update `.env`.