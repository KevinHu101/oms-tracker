import hmac
import hashlib
import json
import time
import requests
import os
import pathlib
import sys
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from dotenv import load_dotenv

load_dotenv()

APP_KEY = os.getenv("APP_KEY")
APP_SECRET = os.getenv("APP_SECRET")

SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASS = os.getenv("SMTP_PASS")
MAIL_TO = [x.strip() for x in os.getenv("MAIL_TO", "").split(",") if x.strip()]

NOTIFIED_FILE = pathlib.Path("notified.json")


# ---------- Lingxing API ----------

def sign(app_key, app_secret, data, req_time):
    data_str = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    plain = app_key + data_str + req_time
    return hmac.new(app_secret.encode(), plain.encode(), hashlib.sha256).hexdigest()


def call_page(page, page_size=20):
    req_time = str(int(time.time()))
    data = {"page": page, "pageSize": page_size}
    authcode = sign(APP_KEY, APP_SECRET, data, req_time)
    url = f"https://api.xlwms.com/openapi/v1/outboundOrder/pageList?authcode={authcode}"
    body = {"appKey": APP_KEY, "data": data, "reqTime": req_time}
    r = requests.post(url, json=body, headers={"Content-Type": "application/json"})
    r.raise_for_status()
    j = r.json()
    if j.get("code") != 200:
        raise RuntimeError(f"API error: {j}")
    return j["data"]


def fetch_all(page_size=20):
    first = call_page(1, page_size)
    total_pages = first.get("pages", 1)
    records = list(first.get("records", []))
    for p in range(2, total_pages + 1):
        d = call_page(p, page_size)
        records.extend(d.get("records", []))
        time.sleep(1)
    return records


# ---------- Local memory (dedup) ----------

def load_notified():
    if NOTIFIED_FILE.exists():
        return json.loads(NOTIFIED_FILE.read_text(encoding="utf-8"))
    return {}


def save_notified(store):
    NOTIFIED_FILE.write_text(
        json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def is_shipped(r):
    return r.get("status") == 3 and r.get("logisticsTrackNo")


# ---------- Tracking links ----------

def track_link(carrier, tracking):
    c = (carrier or "").lower()
    if c == "ups":
        return f"https://www.ups.com/track?tracknum={tracking}"
    if c == "usps":
        return f"https://tools.usps.com/go/TrackConfirmAction?tLabels={tracking}"
    if c == "fedex":
        return f"https://www.fedex.com/fedextrack/?trknbr={tracking}"
    return ""


# ---------- Email (HTML) ----------

def build_email_html(orders):
    rows = []
    for i, r in enumerate(orders, 1):
        carrier = (r.get("logisticsCarrier") or "").upper()
        link = track_link(r.get("logisticsCarrier"), r["logisticsTrackNo"])
        exc = r.get("exceptionTime")
        exc_html = (
            f'<div style="color:#c0392b;margin-top:4px;"><b>⚠ Exception:</b> {exc}</div>'
            if exc else ""
        )
        link_html = (
            f'<div style="margin-top:4px;"><a href="{link}" style="color:#1a73e8;">Track package →</a></div>'
            if link else ""
        )
        rows.append(f"""
        <div style="border:1px solid #e0e0e0;border-radius:8px;padding:14px 16px;margin-bottom:12px;">
          <div style="font-size:15px;margin-bottom:6px;">
            <b>#{i} &nbsp;Order {r['outboundOrderNo']}</b>
          </div>
          <div style="font-size:14px;line-height:1.6;">
            <div><b>Tracking:</b> <span style="font-family:monospace;font-size:14px;">{r['logisticsTrackNo']}</span></div>
            <div><b>Carrier:</b> {carrier}</div>
            <div><b>Outbound:</b> {r.get('outboundTime') or '-'}</div>
            {exc_html}
            {link_html}
          </div>
        </div>
        """)

    return f"""
    <div style="font-family:Arial,Helvetica,sans-serif;color:#222;max-width:640px;margin:0 auto;">
      <h2 style="font-size:18px;margin:0 0 4px 0;">New shipments</h2>
      <div style="color:#666;font-size:13px;margin-bottom:16px;">
        {len(orders)} new order{'s' if len(orders) != 1 else ''} · {time.strftime('%b %d, %Y %H:%M')}
      </div>
      {''.join(rows)}
    </div>
    """


def send_email(subject, html_body):
    msg = MIMEMultipart()
    msg["From"] = SMTP_USER
    msg["To"] = ", ".join(MAIL_TO)
    msg["Subject"] = subject
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(SMTP_USER, SMTP_PASS)
        server.sendmail(SMTP_USER, MAIL_TO, msg.as_string())


# ---------- Main ----------

def main():
    seed = "--seed" in sys.argv
    test_email = "--test-email" in sys.argv

    if test_email:
        fake = [{
            "outboundOrderNo": "OBTEST123456",
            "logisticsTrackNo": "1ZTEST000000000001",
            "logisticsCarrier": "ups",
            "outboundTime": time.strftime("%Y-%m-%d %H:%M:%S"),
            "exceptionTime": "",
        }]
        body = build_email_html(fake)
        send_email(f"[OMS TEST] {len(fake)} new shipment — {time.strftime('%b %d, %Y')}", body)
        print("Test email sent to:", MAIL_TO)
        return

    all_records = fetch_all(20)
    shipped = [r for r in all_records if is_shipped(r)]
    print(f"fetched {len(all_records)}, shipped {len(shipped)}")

    notified = load_notified()
    new_ones = [r for r in shipped if r["outboundOrderNo"] not in notified]

    if seed:
        print(f"SEED MODE: silently recording {len(shipped)} shipped orders")
        target = shipped
        to_email = []
    else:
        print(f"NORMAL MODE: {len(new_ones)} new since last run")
        for r in new_ones:
            print(
                r["outboundOrderNo"], "|", r["logisticsTrackNo"],
                "|", r.get("logisticsCarrier"),
                "| out:", r.get("outboundTime"),
            )
        target = new_ones
        to_email = new_ones

    for r in target:
        notified[r["outboundOrderNo"]] = {
            "tracking": r["logisticsTrackNo"],
            "carrier": r.get("logisticsCarrier"),
            "outboundTime": r.get("outboundTime"),
            "notifiedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    save_notified(notified)
    print(f"saved notified store: {len(notified)} entries")

    if to_email:
        subject = (
            f"[OMS] {len(to_email)} new shipment"
            f"{'s' if len(to_email) != 1 else ''} — {time.strftime('%b %d, %Y')}"
        )
        body = build_email_html(to_email)
        send_email(subject, body)
        print(f"email sent to: {MAIL_TO}")
    else:
        print("no new shipments, no email sent")


if __name__ == "__main__":
    main()