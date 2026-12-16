# OMS Tracker

Automated outbound order monitoring and email notification pipeline built on **Lingxing OMS** (`api.xlwms.com`) and **Track123**, with deduplicated event state in `notified.json` and scheduled execution via **GitHub Actions**.

## Features

* **Multi-Event Order Tracking:** Detects and notifies once per order per milestone:
  * `shipped` — Outbound order with `status == 3` and a tracking number (`logisticsTrackNo`)
  * `arrived` — Carrier delivery/arrival confirmation via **Track123**
  * `exception` — Order exception timestamp (`exceptionTime`)
  * `canceled` — Canceled timestamp (`canceledTime`)
  * `intercepted` — Intercepted timestamp (`interceptTime`)
  * `stalled` — No pickup/outbound progression for at least `STALL_DAYS` (default: `5` days), excluding already-arrived, excepted, canceled, or intercepted shipments
* **Dynamic Recipient Routing:** Resolves sender (optional warehouse override via `WH_SENDER_MAP`, falling back to `SENDER_EMAIL` / `SMTP_USER`) and receiver (`email`), with optional `MAIL_TO` inclusion (`INCLUDE_MAIL_TO`) and automatic fallback to `MAIL_TO` when sender/receiver addresses are missing.
* **Track123 Integration & Monthly Quota Guard:** Registers eligible shipped tracking numbers (`/tk/v2.1/track/import`), polls delivery status (`/tk/v2.1/track/query`), tracks monthly usage (`YYYY-MM`) under `_track123_quota` in `notified.json`, pauses new registrations once the monthly cap is reached, and sends one-time warning and limit email alerts.
* **Faster Steady-State Runs:** Skips unnecessary `/detail` calls for already-settled or unchanged orders and uses a bounded thread pool (`DETAIL_WORKERS`, default `4`).

## Environment Variables (`.env` & GitHub Secrets)

### Required
* `APP_KEY` — Lingxing OMS API app key
* `APP_SECRET` — Lingxing OMS API app secret
* `SMTP_HOST` — SMTP server host (e.g., `smtp.gmail.com`)
* `SMTP_PORT` — SMTP port (e.g., `587`)
* `SMTP_USER` — SMTP login username / sender account
* `SMTP_PASS` — SMTP password or app password
* `MAIL_TO` — Comma-separated fallback/alert recipient email(s)

### Optional
* `SENDER_EMAIL` — Override the `From` email address (defaults to `SMTP_USER`)
* `INCLUDE_MAIL_TO` — `true` / `false` (default `false`); include `MAIL_TO` on every shipment email
* `STALL_DAYS` — Days without pickup/outbound update before flagging `stalled` (default `5`)
* `WH_SENDER_MAP` — JSON object mapping warehouse codes (`whCode`) to sender emails, e.g. `'{"91761":"wh91761@example.com"}'`
* `DETAIL_WORKERS` — Concurrent workers for `/detail` lookups, clamped to `1..8` (default `4`)
* `TRACK123_API_KEY` — Track123 API key (`Track123-Api-Secret`); leave blank to disable Track123 polling
* `TRACK123_MONTHLY_LIMIT` — Monthly shipment registration cap (default `50` for Free tier)
* `TRACK123_WARN_RATIO` — Fraction of monthly limit that triggers a warning email (default `0.8`, i.e., `80%`)
* `TRACK123_ALERT_TO` — Comma-separated recipient(s) for Track123 quota alerts (falls back to `MAIL_TO` / `SENDER_EMAIL` / `SMTP_USER`)

## Usage

```bash
# Install dependencies
pip install requests python-dotenv

# Seed current order states without sending emails
python oms_tracker.py --seed

# Run a live check and send notifications for newly triggered events
python oms_tracker.py

# Send a sample test email
python oms_tracker.py --test-email
```

## GitHub Actions Automation

`.github/workflows/oms-tracker.yml` runs on a schedule (`0 */4 * * *`, every 4 hours) and supports manual triggers (`workflow_dispatch`), committing any updated `notified.json` back to the repository.