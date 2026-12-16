from concurrent.futures import ThreadPoolExecutor, as_completed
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

# Track123 configuration & monthly quota alerts
TRACK123_API_KEY = (os.getenv("TRACK123_API_KEY") or "").strip()
TRACK123_MONTHLY_LIMIT = max(1, int(os.getenv("TRACK123_MONTHLY_LIMIT", "50")))
TRACK123_WARN_RATIO = float(os.getenv("TRACK123_WARN_RATIO", "0.8"))
TRACK123_ALERT_TO = [
    x.strip() for x in os.getenv("TRACK123_ALERT_TO", "").split(",") if x.strip()
]
TRACK123_BASE_URL = "https://api.track123.com/gateway/open-api"

DETAIL_WORKERS = max(1, min(8, int(os.getenv("DETAIL_WORKERS", "4"))))

COURIER_MAP = {
    "ups": "ups",
    "fedex": "fedex",
    "usps": "usps",
    "dhl": "dhl",
}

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
        time.sleep(0.25)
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


# ---------- Track123 & Quota Guard ----------

def _current_month_key():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def get_track123_quota_state(store):
    month_key = _current_month_key()
    quota = store.get("_track123_quota")
    if not isinstance(quota, dict) or quota.get("month") != month_key:
        quota = {
            "month": month_key,
            "registered": 0,
            "warn_sent": False,
            "limit_sent": False,
            "registered_tracks": [],
        }
        store["_track123_quota"] = quota
    quota.setdefault("registered_tracks", [])
    return quota


def _quota_alert_recipients():
    candidates = []
    candidates.extend(TRACK123_ALERT_TO)
    candidates.extend(MAIL_TO)
    if SENDER_EMAIL:
        candidates.append(SENDER_EMAIL)
    if SMTP_USER:
        candidates.append(SMTP_USER)

    recipients = []
    seen = set()
    for addr in candidates:
        clean = addr.strip()
        low = clean.lower()
        if clean and "@" in clean and low not in seen:
            seen.add(low)
            recipients.append(clean)
    return recipients


def send_quota_alert_email(stage, quota, seed=False):
    if seed:
        return
    used = quota.get("registered", 0)
    limit = TRACK123_MONTHLY_LIMIT
    pct = int((used / limit) * 100) if limit else 0
    month = quota.get("month") or _current_month_key()

    if stage == "limit":
        subject = f"[OMS] Track123 Quota Reached ({used}/{limit}) — {month}"
        status_msg = (
            f"Track123 shipment registrations for <b>{month}</b> have reached the configured "
            f"monthly limit (<b>{used}/{limit}</b>). New tracking numbers will pause until next "
            f"month; already-registered shipments and Lingxing OMS alerts continue."
        )
        plain_msg = (
            f"Track123 registrations for {month} reached {used}/{limit}. "
            f"New tracking registrations are paused until next month."
        )
    else:
        subject = f"[OMS] Track123 Quota Warning ({used}/{limit}, {pct}%) — {month}"
        status_msg = (
            f"Track123 shipment registrations for <b>{month}</b> are approaching the monthly "
            f"limit at <b>{used}/{limit} ({pct}%)</b> (warning threshold: "
            f"{int(TRACK123_WARN_RATIO * 100)}%)."
        )
        plain_msg = (
            f"Track123 registrations for {month} are at {used}/{limit} ({pct}%)."
        )

    recipients = _quota_alert_recipients()
    if not recipients:
        print(f"Warning: {plain_msg} (no alert recipient configured)")
        return

    html_body = f"""
    <div style="font-family:Arial,Helvetica,sans-serif;color:#222;max-width:640px;margin:0 auto;">
      <h2 style="font-size:18px;margin:0 0 8px 0;">{subject}</h2>
      <div style="border:1px solid #e0e0e0;border-radius:8px;padding:14px 16px;font-size:14px;line-height:1.6;">
        <p style="margin:0 0 8px 0;">{status_msg}</p>
        <div style="color:#555;font-size:13px;">
          <div><b>Month (UTC):</b> {month}</div>
          <div><b>Registered This Month:</b> {used} / {limit}</div>
          <div><b>Warning Threshold:</b> {int(TRACK123_WARN_RATIO * 100)}%</div>
        </div>
      </div>
    </div>
    """
    send_email(recipients, subject, html_body)
    print(f"Sent Track123 quota {stage} email to {recipients} ({used}/{limit})")


def check_and_notify_quota(quota, seed=False):
    used = quota.get("registered", 0)
    limit = TRACK123_MONTHLY_LIMIT
    warn_threshold = int(limit * TRACK123_WARN_RATIO)

    if used >= limit and not quota.get("limit_sent"):
        send_quota_alert_email("limit", quota, seed=seed)
        quota["limit_sent"] = True
    elif used >= warn_threshold and not quota.get("warn_sent"):
        send_quota_alert_email("warning", quota, seed=seed)
        quota["warn_sent"] = True


def _track123_headers():
    return {
        "Track123-Api-Secret": TRACK123_API_KEY,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _map_courier(raw_carrier):
    if not raw_carrier:
        return None
    key = str(raw_carrier).strip().lower()
    return COURIER_MAP.get(key, key)


def register_new_track123_orders(orders_with_events, quota, seed=False):
    if not TRACK123_API_KEY:
        return

    check_and_notify_quota(quota, seed=seed)
    remaining = max(0, TRACK123_MONTHLY_LIMIT - quota.get("registered", 0))
    if remaining <= 0:
        return

    known_tracks = set(quota.get("registered_tracks", []))
    to_register = []
    seen_batch = set()

    for order, events_sent in orders_with_events:
        if events_sent.get("arrived"):
            continue
        tno = str(order.get("logisticsTrackNo") or "").strip()
        if not tno or tno in known_tracks or tno in seen_batch:
            continue
        if order.get("status") != 3 and not order.get("outboundTime"):
            continue
        seen_batch.add(tno)
        payload_item = {"trackNo": tno}
        courier = _map_courier(order.get("logisticsCarrier"))
        if courier:
            payload_item["courierCode"] = courier
        to_register.append(payload_item)

    if not to_register:
        return

    batch = to_register[:remaining]
    for i in range(0, len(batch), 100):
        chunk = batch[i : i + 100]
        resp = requests.post(
            f"{TRACK123_BASE_URL}/tk/v2.1/track/import",
            headers=_track123_headers(),
            json=chunk,
            timeout=30,
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("code") not in (None, 0, 200, "00000"):
            raise RuntimeError(f"Track123 import error: {body}")

        data = body.get("data") if isinstance(body, dict) else {}
        accepted = data.get("accepted") if isinstance(data, dict) else None
        added_count = len(accepted) if isinstance(accepted, list) else len(chunk)

        quota["registered"] = quota.get("registered", 0) + added_count
        for row in chunk:
            tno = row["trackNo"]
            if tno not in known_tracks:
                quota["registered_tracks"].append(tno)
                known_tracks.add(tno)

        check_and_notify_quota(quota, seed=seed)
        time.sleep(0.25)


def query_track123_arrivals(track_nos):
    """Returns dict mapping trackNo -> {"arrived": True, "arrived_at": "..."}."""
    arrivals = {}
    if not TRACK123_API_KEY or not track_nos:
        return arrivals

    unique_tracks = list(dict.fromkeys(str(t).strip() for t in track_nos if str(t).strip()))
    for i in range(0, len(unique_tracks), 100):
        chunk = unique_tracks[i : i + 100]
        resp = requests.post(
            f"{TRACK123_BASE_URL}/tk/v2.1/track/query",
            headers=_track123_headers(),
            json={"trackNos": chunk},
            timeout=30,
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("code") not in (None, 0, 200, "00000"):
            raise RuntimeError(f"Track123 query error: {body}")

        data = body.get("data") if isinstance(body, dict) else {}
        records = []
        if isinstance(data, list):
            records = data
        elif isinstance(data, dict):
            for key in ("accepted", "list", "records", "trackList", "items"):
                if isinstance(data.get(key), list):
                    records = data[key]
                    break
            if not records and "trackNo" in data:
                records = [data]

        for rec in records:
            if not isinstance(rec, dict):
                continue
            tno = str(rec.get("trackNo") or rec.get("track_no") or "").strip()
            status_str = " ".join(
                str(rec.get(k) or "")
                for k in ("status", "deliveryStatus", "mainStatus", "subStatus", "transitStatus")
            ).lower()
            if tno and any(tok in status_str for tok in ("delivered", "arrival", "arrived")):
                arrived_at = (
                    rec.get("deliveredTime")
                    or rec.get("arrivalTime")
                    or rec.get("updateTime")
                    or time.strftime("%Y-%m-%d %H:%M:%S")
                )
                arrivals[tno] = {"arrived": True, "arrived_at": arrived_at}

        time.sleep(0.25)

    return arrivals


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


def should_fetch_detail(base_order, entry, events_sent):
    """Fetch /detail only when needed so steady-state runs stay fast without missing events."""
    if not entry:
        return True
    if events_sent.get("arrived"):
        return False
    if base_order.get("exceptionTime") and not events_sent.get("exception"):
        return True
    if base_order.get("canceledTime") and not events_sent.get("canceled"):
        return True
    if base_order.get("interceptTime") and not events_sent.get("intercepted"):
        return True
    if is_shipped(base_order) and not events_sent.get("shipped"):
        return True
    if "receiverEmail" not in entry:
        return True
    return False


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

    t0 = time.monotonic()
    all_records = fetch_all(20)
    candidates = [r for r in all_records if r.get("logisticsTrackNo") or r.get("status") == 3]
    print(f"fetched {len(all_records)}, candidate orders {len(candidates)}")

    notified = load_notified()
    quota = get_track123_quota_state(notified)

    prepared = []
    to_fetch = []
    for idx, base_order in enumerate(candidates):
        order_no = base_order["outboundOrderNo"]
        entry = notified.get(order_no, {})
        events_sent = {**default_events_map(), **entry.get("events_sent", {})}
        cached_email = entry.get("receiverEmail") or ""
        needs_detail = should_fetch_detail(base_order, entry, events_sent)
        prepared.append((idx, base_order, entry, events_sent, cached_email, needs_detail))
        if needs_detail:
            to_fetch.append((idx, order_no))

    details_by_idx = {}
    if to_fetch:
        with ThreadPoolExecutor(max_workers=DETAIL_WORKERS) as pool:
            future_map = {
                pool.submit(fetch_order_detail, order_no): idx
                for idx, order_no in to_fetch
            }
            for fut in as_completed(future_map):
                idx = future_map[fut]
                order_no = candidates[idx]["outboundOrderNo"]
                try:
                    details_by_idx[idx] = fut.result() or {}
                except Exception as exc:
                    print(f"Warning: failed detail lookup for {order_no}: {exc}")
                    details_by_idx[idx] = {}

    merged_orders = []
    for idx, base_order, entry, events_sent, cached_email, needs_detail in prepared:
        detail = details_by_idx.get(idx, {})
        merged = {**base_order, **{k: v for k, v in detail.items() if v not in (None, "", [])}}
        if not needs_detail and cached_email and not merged.get("email"):
            merged["email"] = cached_email
        merged_orders.append((merged, events_sent))

    arrivals_by_track = {}
    if TRACK123_API_KEY:
        try:
            register_new_track123_orders(merged_orders, quota, seed=seed)
            active_tracks = [
                m.get("logisticsTrackNo")
                for m, ev in merged_orders
                if m.get("logisticsTrackNo") and not ev.get("arrived")
            ]
            arrivals_by_track = query_track123_arrivals(active_tracks)
        except Exception as exc:
            print(f"Warning: Track123 check failed: {exc}")

    for merged, events_sent in merged_orders:
        order_no = merged["outboundOrderNo"]
        tno = str(merged.get("logisticsTrackNo") or "").strip()
        arrival_info = arrivals_by_track.get(tno) if tno else None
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

    notified["_track123_quota"] = quota
    save_notified(notified)
    elapsed = time.monotonic() - t0
    print(f"saved notified store: {len(notified)} entries ({elapsed:.1f}s)")


if __name__ == "__main__":
    main()