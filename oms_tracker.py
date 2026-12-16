import hashlib
import hmac
import json
import os
import pathlib
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests
from dotenv import load_dotenv

load_dotenv()

APP_KEY = os.getenv("APP_KEY")
APP_SECRET = os.getenv("APP_SECRET")

SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASS = os.getenv("SMTP_PASS")
SENDER_EMAIL = os.getenv("SENDER_EMAIL") or SMTP_USER
INCLUDE_MAIL_TO = os.getenv("INCLUDE_MAIL_TO", "false").lower() in ("1", "true", "yes")
MAIL_TO = [x.strip() for x in os.getenv("MAIL_TO", "").split(",") if x.strip()]
STALL_DAYS = int(os.getenv("STALL_DAYS", "5"))

# Optional warehouse -> sender email map, e.g. '{"91761":"wh91761@example.com"}'
try:
    WH_SENDER_MAP = json.loads(os.getenv("WH_SENDER_MAP", "{}"))
except json.JSONDecodeError:
    WH_SENDER_MAP = {}

NOTIFIED_FILE = pathlib.Path("notified.json")

EVENT_LABELS = {
    "shipped": "Shipment Out",
    "arrived": "Shipment Arrived",
    "exception": "Shipment Exception",
    "canceled": "Shipment Canceled",
    "intercepted": "Shipment Intercepted",
    "stalled": "Shipment Delayed / No Recent Update",
}


# ---------- Lingxing API ----------

def sign(app_key, app_secret, data, req_time):
    data_str = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    plain = app_key + data_str + req_time
    return hmac.new(app_secret.encode(), plain.encode(), hashlib.sha256).hexdigest()


def post_oms(path, data):
    req_time = str(int(time.time()))
    authcode = sign(APP_KEY, APP_SECRET, data, req_time)
    url = f"https://api.xlwms.com{path}?authcode={authcode}"
    body = {"appKey": APP_KEY, "data": data, "reqTime": req_time}
    r = requests.post(url, json=body, headers={"Content-Type": "application/json"}, timeout=30)
    r.raise_for_status()
    j = r.json()
    if j.get("code") not in (0, 200):
        raise RuntimeError(f"API error on {path}: {j}")
    return j.get("data")


def call_page(page, page_size=20):
    return post_oms("/openapi/v1/outboundOrder/pageList", {"page": page, "pageSize": page_size})


def fetch_all(page_size=20):
    first = call_page(1, page_size)
    total_pages = first.get("pages", 1)
    records = list(first.get("records", []))
    for p in range(2, total_pages + 1):
        d = call_page(p, page_size)
        records.extend(d.get("records", []))
        time.sleep(1)
    return records


def fetch_order_detail(outbound_order_no):
    data = post_oms(
        "/openapi/v1/outboundOrder/detail",
        {"outboundOrderNoList": [outbound_order_no]},
    )
    if isinstance(data, list):
        return data[0] if data else {}
    if isinstance(data, dict):
        if isinstance(data.get("records"), list) and data["records"]:
            return data["records"][0]
        return data
    return {}


# ---------- Optional Tracking Hook (e.g. Track123) ----------

def check_carrier_arrival(order):
    """
    Hook for external tracking API (such as Track123).
    Return a dict like {"arrived": True, "arrived_at": "..."} when delivered,
    or None if not yet wired up / not delivered.
    """
    return None


# ---------- Local memory (dedup per event) ----------

def load_notified():
    if NOTIFIED_FILE.exists():
        return json.loads(NOTIFIED_FILE.read_text(encoding="utf-8"))
    return {}


def save_notified(store):
    NOTIFIED_FILE.write_text(
        json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def default_events_map():
    return {
        "shipped": False,
        "arrived": False,
        "exception": False,
        "canceled": False,
        "intercepted": False,
        "stalled": False,
    }


def parse_timestamp(val):
    if not val:
        return None
    s = str(val).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            if fmt is None:
                dt = datetime.fromisoformat(s)
            else:
                dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            continue
    return None


def is_shipped(r):
    return r.get("status") == 3 and bool(r.get("logisticsTrackNo"))


def is_stalled(r, already_arrived):
    if already_arrived or r.get("exceptionTime") or r.get("canceledTime") or r.get("interceptTime"):
        return False
    ref_time = parse_timestamp(r.get("pickupStatusTime") or r.get("outboundTime"))
    if not ref_time:
        return False
    age_days = (datetime.now(timezone.utc) - ref_time).total_seconds() / 86400
    return age_days >= STALL_DAYS


def track_link(carrier, tracking):
    c = (carrier or "").lower()
    if c == "ups":
        return f"https://www.ups.com/track?tracknum={tracking}"
    if c == "usps":
        return f"https://tools.usps.com/go/TrackConfirmAction?tLabels={tracking}"
    if c == "fedex":
        return f"https://www.fedex.com/fedextrack/?trknbr={tracking}"
    return ""


def resolve_recipients(order):
    wh_code = str(order.get("whCode") or "").strip()
    sender = (WH_SENDER_MAP.get(wh_code) or SENDER_EMAIL or "").strip()
    receiver = str(order.get("email") or "").strip()

    candidates = [sender, receiver]
    if INCLUDE_MAIL_TO:
        candidates.extend(MAIL_TO)

    # Fallback so an alert isn't silently lost if both sender & receiver emails are blank
    if not any("@" in c for c in candidates):
        candidates.extend(MAIL_TO)

    recipients = []
    seen = set()
    for addr in candidates:
        clean = addr.strip()
        low = clean.lower()
        if clean and "@" in clean and low not in seen:
            seen.add(low)
            recipients.append(clean)
    return recipients


# ---------- Email (HTML) ----------

def build_event_email_html(event_key, order, arrival_info=None):
    label = EVENT_LABELS.get(event_key, event_key)
    tracking = order.get("logisticsTrackNo") or "-"
    carrier = (order.get("logisticsCarrier") or "").upper()
    link = track_link(order.get("logisticsCarrier"), tracking) if tracking != "-" else ""
    receiver_name = order.get("receiver") or "-"
    receiver_email = order.get("email") or "-"
    exc_desc = order.get("exceptionDesc") or ""
    exc_time = order.get("exceptionTime") or ""
    arrived_at = (arrival_info or {}).get("arrived_at") or time.strftime("%Y-%m-%d %H:%M:%S")

    extra_rows = []
    if event_key == "arrived":
        extra_rows.append(f"<div><b>Arrived / Delivered:</b> {arrived_at}</div>")
    if event_key == "exception" or exc_desc or exc_time:
        extra_rows.append(
            f'<div style="color:#c0392b;margin-top:4px;"><b>⚠ Exception:</b> {exc_time} {exc_desc}</div>'
        )
    if order.get("canceledTime"):
        extra_rows.append(f"<div><b>Canceled:</b> {order['canceledTime']}</div>")
    if order.get("interceptTime"):
        extra_rows.append(f"<div><b>Intercepted:</b> {order['interceptTime']}</div>")

    link_html = (
        f'<div style="margin-top:8px;"><a href="{link}" style="color:#1a73e8;">Track package →</a></div>'
        if link else ""
    )

    return f"""
    <div style="font-family:Arial,Helvetica,sans-serif;color:#222;max-width:640px;margin:0 auto;">
      <h2 style="font-size:18px;margin:0 0 4px 0;">{label}</h2>
      <div style="color:#666;font-size:13px;margin-bottom:16px;">
        Order {order.get('outboundOrderNo')} · {time.strftime('%b %d, %Y %H:%M')}
      </div>
      <div style="border:1px solid #e0e0e0;border-radius:8px;padding:14px 16px;">
        <div style="font-size:14px;line-height:1.65;">
          <div><b>Order No:</b> {order.get('outboundOrderNo')}</div>
          <div><b>Receiver:</b> {receiver_name} ({receiver_email})</div>
          <div><b>Tracking:</b> <span style="font-family:monospace;">{tracking}</span></div>
          <div><b>Carrier:</b> {carrier}</div>
          <div><b>Outbound Time:</b> {order.get('outboundTime') or '-'}</div>
          <div><b>Pickup Status Time:</b> {order.get('pickupStatusTime') or '-'}</div>
          {''.join(extra_rows)}
          {link_html}
        </div>
      </div>
    </div>
    """


def send_email(recipients, subject, html_body):
    if not recipients:
        raise ValueError("No valid recipient email addresses found")

    msg = MIMEMultipart()
    msg["From"] = SENDER_EMAIL or SMTP_USER
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(SMTP_USER, SMTP_PASS)
        server.sendmail(SMTP_USER, recipients, msg.as_string())


# ---------- Main ----------

def main():
    seed = "--seed" in sys.argv
    test_email = "--test-email" in sys.argv

    if test_email:
        fake = {
            "outboundOrderNo": "OBTEST123456",
            "whCode": "91761",
            "receiver": "Sample Buyer",
            "email": SMTP_USER,
            "logisticsTrackNo": "1ZTEST000000000001",
            "logisticsCarrier": "ups",
            "outboundTime": time.strftime("%Y-%m-%d %H:%M:%S"),
            "pickupStatusTime": time.strftime("%Y-%m-%d %H:%M:%S"),
            "exceptionTime": "",
            "exceptionDesc": "",
        }
        recips = resolve_recipients(fake)
        body = build_event_email_html("shipped", fake)
        send_email(recips, f"[OMS TEST] Shipment Out — {fake['outboundOrderNo']}", body)
        print("Test email sent to:", recips)
        return

    all_records = fetch_all(20)
    candidates = [r for r in all_records if r.get("logisticsTrackNo") or r.get("status") == 3]
    print(f"fetched {len(all_records)}, candidate orders {len(candidates)}")

    notified = load_notified()

    for base_order in candidates:
        order_no = base_order["outboundOrderNo"]
        entry = notified.get(order_no, {})
        events_sent = {**default_events_map(), **entry.get("events_sent", {})}

        # Fetch detail to get receiver email & exception details
        try:
            detail = fetch_order_detail(order_no)
            time.sleep(0.3)
        except Exception as exc:
            print(f"Warning: failed detail lookup for {order_no}: {exc}")
            detail = {}

        merged = {**base_order, **{k: v for k, v in detail.items() if v not in (None, "", [])}}
        arrival_info = check_carrier_arrival(merged)
        arrived_now = bool(arrival_info and arrival_info.get("arrived"))

        triggered = []
        if is_shipped(merged) and not events_sent["shipped"]:
            triggered.append("shipped")
        if arrived_now and not events_sent["arrived"]:
            triggered.append("arrived")
        if merged.get("exceptionTime") and not events_sent["exception"]:
            triggered.append("exception")
        if merged.get("canceledTime") and not events_sent["canceled"]:
            triggered.append("canceled")
        if merged.get("interceptTime") and not events_sent["intercepted"]:
            triggered.append("intercepted")
        if is_stalled(merged, events_sent["arrived"] or arrived_now) and not events_sent["stalled"]:
            triggered.append("stalled")

        if seed:
            # In seed mode, mark currently present conditions as already handled without emailing
            for ev in triggered:
                events_sent[ev] = True
        else:
            recipients = resolve_recipients(merged)
            for ev in triggered:
                label = EVENT_LABELS.get(ev, ev)
                subject = f"[OMS] {label} — Order {order_no}"
                html_body = build_event_email_html(ev, merged, arrival_info=arrival_info)
                send_email(recipients, subject, html_body)
                events_sent[ev] = True
                print(f"Sent '{ev}' for {order_no} to {recipients}")

        notified[order_no] = {
            "tracking": merged.get("logisticsTrackNo"),
            "carrier": merged.get("logisticsCarrier"),
            "receiverEmail": merged.get("email"),
            "outboundTime": merged.get("outboundTime"),
            "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "events_sent": events_sent,
        }

    save_notified(notified)
    print(f"saved notified store: {len(notified)} entries")


if __name__ == "__main__":
    main()