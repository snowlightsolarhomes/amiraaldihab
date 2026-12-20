#!/usr/bin/env python3
"""Amira Aldahab Gifts for You — live server.

Static site + JSON API + SQLite database. No third-party packages required.

Run:  python3 server.py
Then open http://localhost:8080
"""
import hashlib
import json
import os
import re
import secrets
import smtplib
import sqlite3
import threading
import time
import urllib.request
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PORT = int(os.environ.get("PORT", "8080"))
ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
DB_PATH = os.path.join(DATA_DIR, "amira.db")
os.makedirs(DATA_DIR, exist_ok=True)

FEE_MIN_USD, FEE_MAX_USD = 70, 1000  # shipping fee scales with the gift (all countries)


def compute_fee(gift_type, money_amount, gold_bars):
    """Shipping fee in USD: $70 for the smallest gift, $1,000 for the largest.

    Money: linear from ($10,000 -> $70) to ($50,000 -> $1,000).
    Gold:  linear from (5 bars -> $70) to (20 bars -> $1,000).
    Rounding matches JavaScript's Math.round (half up for positives).
    """
    if gift_type == "money":
        raw = 70 + (money_amount - 10000) * 930 / 40000
        return int(raw + 0.5)
    return 70 + (gold_bars - 5) * 62

# ---------------------------------------------------------------- database

def connect():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with connect() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                pw TEXT NOT NULL,
                salt TEXT NOT NULL,
                created TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS orders(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ref TEXT NOT NULL UNIQUE,
                user_email TEXT NOT NULL,
                gift_type TEXT NOT NULL,
                money_amount INTEGER,
                gold_bars INTEGER,
                shipping TEXT NOT NULL,
                fee INTEGER NOT NULL,
                pay_method TEXT NOT NULL,
                pay_detail TEXT NOT NULL,
                pay_status TEXT NOT NULL DEFAULT 'Paid',
                currency TEXT NOT NULL DEFAULT 'USD',
                fee_local INTEGER NOT NULL DEFAULT 250,
                created TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS admin(
                id INTEGER PRIMARY KEY CHECK(id = 1),
                pw TEXT NOT NULL,
                salt TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions(
                token_hash TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                ident TEXT NOT NULL,
                created TEXT NOT NULL
            );
            """
        )


# ---------------------------------------------------------------- auth utils

def hash_pw(password, salt_hex):
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 200000
    ).hex()


def make_password(password):
    salt = secrets.token_hex(16)
    return hash_pw(password, salt), salt


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_ref():
    stamp = format(int(time.time() * 1000), "X").upper()[-6:]
    return "AA-" + stamp + str(secrets.randbelow(90) + 10)


# ---------- Telegram payment alerts ----------
TG_PATH = os.path.join(ROOT, "telegram.json")


def tg_escape(s):
    return str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def telegram_config():
    """(token, chat_id) from telegram.json next to server.py, or (None, None)."""
    try:
        with open(TG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        token = str(cfg.get("token") or "").strip()
        chat_id = str(cfg.get("chatId") or cfg.get("chat_id") or "").strip()
        if token and chat_id:
            return token, chat_id
    except Exception:
        pass
    return None, None


def send_telegram(text):
    """Push a message to the owner's Telegram chat. Never raises, never blocks orders."""
    token, chat_id = telegram_config()
    if not token:
        print("[telegram] not configured — create %s to enable alerts" % TG_PATH, flush=True)
        return False
    url = "https://api.telegram.org/bot%s/sendMessage" % token
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")
    try:
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            if 200 <= resp.status < 300:
                return True
            print("[telegram] sendMessage HTTP %s" % resp.status, flush=True)
    except Exception as exc:
        print("[telegram] send failed: %s" % exc, flush=True)
    return False


def notify_order(order, ref):
    """Alert the owner that a delivery was paid: gift, fee, payment and full address."""
    s = order.get("shipping") or {}
    if order.get("giftType") == "money":
        gift = "Money gift — ${:,.0f}".format(order.get("moneyAmount") or 0)
    else:
        gift = "Gold — {} bar(s)".format(order.get("goldBars") or 0)
    fee_usd = order.get("fee") or 0
    fee_line = "${:,.0f} USD".format(fee_usd)
    cur = str(order.get("currency") or "USD").upper()
    if cur != "USD":
        fee_line += " (≈ {:,.0f} {})".format(order.get("feeLocal") or fee_usd, cur)
    pay = order.get("payment") or {}
    addr = ", ".join(
        str(p)
        for p in [s.get("address"), s.get("city"), s.get("state"), s.get("zip"), s.get("country")]
        if p
    )
    lines = [
        "💰 <b>New delivery payment</b>",
        "",
        "Ref: <b>{}</b>".format(tg_escape(ref)),
        "Gift: {}".format(tg_escape(gift)),
        "Shipping fee: {}".format(tg_escape(fee_line)),
        "Payment: {} · {} · {}".format(
            tg_escape(pay.get("method", "")),
            tg_escape(pay.get("detail", "")),
            tg_escape(pay.get("status", "")),
        ),
        "",
        "📦 <b>Delivery address</b>",
        "Recipient: {}".format(tg_escape(s.get("name"))),
        "Phone: {}".format(tg_escape(s.get("phone"))),
        "Email: {}".format(tg_escape(s.get("email"))),
        "Address: {}".format(tg_escape(addr)),
    ]
    if s.get("notes"):
        lines.append("Notes: {}".format(tg_escape(s.get("notes"))))
    lines += ["", "🗓 {}".format(tg_escape(order.get("created", "")))]
    return send_telegram("\n".join(lines))


def notify_account(name, email):
    """Telegram alert: a customer created an account (details also visible in admin)."""
    lines = [
        "👤 <b>New account created</b>",
        "",
        "Name: {}".format(tg_escape(name)),
        "Email: {}".format(tg_escape(email)),
        "",
        "🗓 {}".format(now_iso()),
    ]
    return send_telegram("\n".join(lines))


# ---------- email (SMTP: env vars first, mail.json fallback) ----------
def mail_config():
    cfg = {
        "host": os.environ.get("SMTP_HOST", "").strip(),
        "port": int(os.environ.get("SMTP_PORT", "587") or 587),
        "user": os.environ.get("SMTP_USER", "").strip(),
        "pass": os.environ.get("SMTP_PASS", "").strip(),
        "from": os.environ.get("MAIL_FROM", "").strip(),
        "fromName": os.environ.get("MAIL_FROM_NAME", "Amira Aldahab Gifts").strip(),
        "resendKey": os.environ.get("RESEND_API_KEY", "").strip(),
        "owner": os.environ.get("OWNER_EMAIL", "").strip() or "aldahabigiftshop@gmail.com",
    }
    if not cfg["host"]:
        try:
            with open(os.path.join(ROOT, "mail.json"), "r", encoding="utf-8") as f:
                m = json.load(f)
            cfg["host"] = str(m.get("host") or "").strip()
            cfg["port"] = int(m.get("port") or 587)
            cfg["user"] = str(m.get("user") or "").strip()
            cfg["pass"] = str(m.get("pass") or "").strip()
            cfg["from"] = str(m.get("from") or "").strip()
            cfg["fromName"] = str(m.get("fromName") or cfg["fromName"]).strip()
            cfg["resendKey"] = str(m.get("resendKey") or cfg["resendKey"]).strip()
            cfg["owner"] = str(m.get("owner") or cfg["owner"]).strip()
        except Exception:
            pass
    return cfg


def send_resend(cfg, to_addr, subject, text_body, html_body):
    """Send one email through the Resend REST API (https://resend.com). True on success."""
    payload = json.dumps({
        "from": "%s <%s>" % (cfg["fromName"], cfg["from"]),
        "to": [to_addr],
        "subject": subject,
        "text": text_body,
        "html": html_body,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        method="POST",
        headers={
            "Authorization": "Bearer " + cfg["resendKey"],
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return getattr(resp, "status", 200) in (200, 201)
    except Exception as exc:
        print("[resend] send failed: %s" % exc, flush=True)
        return False


def send_mail(to_addr, subject, text_body, html_body):
    """Send one multipart email (plain + HTML). Resend API first, SMTP fallback.
    Returns True on success, never raises."""
    cfg = mail_config()
    if cfg.get("resendKey"):
        if send_resend(cfg, to_addr, subject, text_body, html_body):
            return True
    if not cfg["host"] or not cfg["from"]:
        print("[mail] not configured — set RESEND_API_KEY or SMTP_* env vars", flush=True)
        return False
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = "%s <%s>" % (cfg["fromName"], cfg["from"])
    msg["To"] = to_addr
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    try:
        if cfg["port"] == 465:
            with smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=12) as s:
                if cfg["user"]:
                    s.login(cfg["user"], cfg["pass"])
                s.sendmail(cfg["from"], [to_addr], msg.as_string())
        else:
            with smtplib.SMTP(cfg["host"], cfg["port"], timeout=12) as s:
                s.ehlo()
                try:
                    s.starttls()
                    s.ehlo()
                except smtplib.SMTPNotSupportedError:
                    pass
                if cfg["user"]:
                    s.login(cfg["user"], cfg["pass"])
                s.sendmail(cfg["from"], [to_addr], msg.as_string())
        return True
    except Exception as exc:
        print("[mail] send failed: %s" % exc, flush=True)
        return False


def validate_quote(data):
    """Same checks as an order, minus payment — used for the details email."""
    ship = data.get("shipping") or {}
    gift = data.get("giftType")
    fee = data.get("fee")
    for field in ("name", "email", "phone", "country", "address", "city", "state", "zip"):
        if not str(ship.get(field) or "").strip():
            return "Please complete all required shipping fields.", None
    email = str(ship.get("email") or "").strip().lower()
    if not valid_email(email):
        return "Please enter a valid email address.", None
    if not re.fullmatch(r"[A-Z]{2}", str(ship.get("country") or "")):
        return "Please select a valid destination country.", None
    if gift not in ("money", "gold"):
        return "Invalid gift type.", None
    money_amount = None
    gold_bars = None
    if gift == "money":
        amount = data.get("moneyAmount")
        if not isinstance(amount, int) or isinstance(amount, bool) or not (10000 <= amount <= 50000):
            return "Money amount must be between $10,000 and $50,000.", None
        money_amount = amount
    else:
        bars = data.get("goldBars")
        if not isinstance(bars, int) or isinstance(bars, bool) or not (5 <= bars <= 20):
            return "Gold bars must be between 5 and 20.", None
        gold_bars = bars
    expected = compute_fee(gift, money_amount, gold_bars)
    if fee != expected:
        return "Delivery fee does not match the gift amount.", None
    currency = str(data.get("currency") or "USD").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        currency = "USD"
    fee_local = data.get("feeLocal")
    if not isinstance(fee_local, int) or isinstance(fee_local, bool) or fee_local <= 0:
        fee_local = expected
    clean = {
        k: str(ship.get(k) or "").strip()
        for k in ("name", "email", "phone", "country", "address", "city", "state", "zip")
    }
    quote = {
        "name": clean["name"],
        "email": email,
        "phone": clean["phone"],
        "country": str(data.get("countryName") or "").strip() or clean["country"],
        "address": ", ".join(
            str(p) for p in [clean["address"], clean["city"], clean["state"], clean["zip"]] if p
        ),
        "giftType": gift,
        "moneyAmount": money_amount,
        "goldBars": gold_bars,
        "fee": int(expected),
        "currency": currency,
        "feeLocal": fee_local,
    }
    return None, quote


def gift_quote_bodies(q, ref):
    """(subject, plain, html) — the standard gift + delivery-charge email."""
    subject = "Your gift details and delivery charge — Amira Aldahab Gifts"
    if q["giftType"] == "money":
        gift_line = "${:,.0f} cash gift".format(q["moneyAmount"])
        gift_big = "${:,.0f}".format(q["moneyAmount"])
        gift_sub = "Cash gift, payable to the recipient"
    else:
        gift_line = "{} gold bar(s) delivery".format(q["goldBars"])
        gift_big = "{} gold bar(s)".format(q["goldBars"])
        gift_sub = "Gold bars, delivered to the address below"
    fee_line = "${:,.0f} USD".format(q["fee"])
    if q["currency"] != "USD":
        fee_line += "  (≈ {:,.0f} {})".format(q["feeLocal"], q["currency"])
    fee_note = "Delivery charge to " + q["country"] + (
        "" if q["currency"] == "USD" else " · local rate applied"
    )

    text = """Hello {name},

Your gift request has been received. Here are your gift details and the delivery charge:

YOUR GIFT
{gift_line}

DELIVERY CHARGE
{fee_line}
{fee_note}

DELIVERING TO
Recipient: {name}
Address: {address}

DELIVERY TIME
Your gift will be received within 10 working days.

TRACKING REFERENCE
{ref}
Keep this reference — quote it to us any time to track the details and the
location of where your gift is (Telegram https://t.me/amiragiftss ·
WhatsApp +234 916 1795 303).

NEXT STEP
Complete your payment using Gift Card or Cryptocurrency on our site — your unique
reference number is issued at checkout:
https://www.amiragifts.shop/

Need help? Message us on Telegram: https://t.me/amiragiftss — or WhatsApp: +234 916 1795 303

© 2026 Amira Aldahab Gifts for You
""".format(name=q["name"], gift_line=gift_line, fee_line=fee_line,
           fee_note=fee_note, address=q["address"], ref=ref)

    html = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f4f1ea;font-family:Arial,Helvetica,sans-serif;">
 <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f1ea;padding:24px 0;">
  <tr><td align="center">
   <table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#14100a;border:1px solid #2a2317;border-radius:14px;overflow:hidden;">
    <tr><td style="background:#1d1810;padding:26px 32px;text-align:center;border-bottom:2px solid #d4af37;">
      <div style="font-size:22px;font-weight:bold;letter-spacing:3px;color:#d4af37;">AMIRA ALDAHAB</div>
      <div style="font-size:11px;letter-spacing:6px;color:#9a8f7a;margin-top:4px;">GIFTS FOR YOU</div>
    </td></tr>
    <tr><td style="padding:30px 32px 10px;">
      <p style="color:#e8e2d5;font-size:15px;margin:0 0 14px;">Hello {name},</p>
      <p style="color:#b9b1a3;font-size:14px;line-height:1.65;margin:0 0 24px;">Your gift request has been received. Here are your gift details and the delivery charge for your destination:</p>

      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#1a150d;border:1px solid #3a3020;border-radius:10px;margin-bottom:14px;">
       <tr><td style="padding:20px 22px;">
        <div style="font-size:11px;letter-spacing:2px;color:#9a8f7a;">YOUR GIFT</div>
        <div style="font-size:30px;font-weight:bold;color:#7ef2a8;margin-top:7px;">{gift_big}</div>
        <div style="font-size:13px;color:#b9b1a3;margin-top:5px;">{gift_sub}</div>
       </td></tr>
      </table>

      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#1a150d;border:1px solid #5a4a20;border-radius:10px;margin-bottom:22px;">
       <tr><td style="padding:20px 22px;">
        <div style="font-size:11px;letter-spacing:2px;color:#9a8f7a;">DELIVERY CHARGE</div>
        <div style="font-size:30px;font-weight:bold;color:#ffd700;margin-top:7px;">{fee_line}</div>
        <div style="font-size:13px;color:#b9b1a3;margin-top:5px;">{fee_note}</div>
       </td></tr>
      </table>

      <div style="font-size:11px;letter-spacing:2px;color:#9a8f7a;margin-bottom:8px;">DELIVERING TO</div>
      <p style="color:#e8e2d5;font-size:14px;line-height:1.6;margin:0 0 22px;">
        {name}<br>{address}
      </p>

      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#101a24;border:1px solid #274b6b;border-radius:10px;margin-bottom:14px;">
       <tr><td style="padding:18px 22px;">
        <div style="font-size:11px;letter-spacing:2px;color:#7fc4f7;">DELIVERY TIME</div>
        <div style="font-size:17px;font-weight:bold;color:#e8e2d5;margin-top:7px;">&#128230; Received within 10 working days</div>
        <div style="font-size:13px;color:#b9b1a3;margin-top:8px;line-height:1.6;">&#128205; Track your gift with reference <b style="color:#ffd700;">{ref}</b> — quote it to us on Telegram or WhatsApp any time to see the details and the location of where your gift is.</div>
       </td></tr>
      </table>

      <table role="presentation" cellpadding="0" cellspacing="0" style="margin-bottom:22px;">
       <tr><td style="background:#d4af37;border-radius:8px;">
        <a href="https://www.amiragifts.shop/" style="display:inline-block;padding:14px 30px;color:#14100a;font-weight:bold;font-size:15px;text-decoration:none;">Complete Payment &rarr;</a>
       </td></tr>
      </table>
      <p style="color:#8d8577;font-size:13px;line-height:1.6;margin:0;">Pay with Gift Card or Cryptocurrency. Your unique reference number is issued at checkout.</p>
    </td></tr>
    <tr><td style="padding:22px 32px;border-top:1px solid #2a2317;">
      <p style="font-size:13px;color:#9a8f7a;margin:0 0 6px;">Need help? Message us on Telegram: <a href="https://t.me/amiragiftss" style="color:#d4af37;text-decoration:none;">t.me/amiragiftss</a> · WhatsApp: <a href="https://wa.me/2349161795303" style="color:#d4af37;text-decoration:none;">+234 916 1795 303</a></p>
      <p style="font-size:11px;color:#6f675b;margin:0;">&copy; 2026 Amira Aldahab Gifts for You &middot; Sent to {email}</p>
    </td></tr>
   </table>
  </td></tr>
 </table>
</body></html>""".format(name=q["name"], gift_big=gift_big, gift_sub=gift_sub,
                        fee_line=fee_line, fee_note=fee_note, address=q["address"],
                        email=q["email"], ref=ref)
    return subject, text, html


def owner_quote_bodies(q, ref):
    """(subject, plain, html) — copy of every detail the customer filled, sent to the owner."""
    if q["giftType"] == "money":
        gift_line = "${:,.0f} cash gift".format(q["moneyAmount"])
    else:
        gift_line = "{} gold bar(s)".format(q["goldBars"])
    fee_line = "${:,.0f} USD".format(q["fee"])
    if q["currency"] != "USD":
        fee_line += "  (≈ {:,.0f} {})".format(q["feeLocal"], q["currency"])
    subject = "New gift request — {} — {}".format(q["name"], ref)
    text = """NEW GIFT REQUEST — details exactly as the customer filled them.

Name: {name}
Email: {email}
Phone: {phone}
Destination: {country}
Address: {address}

GIFT
{gift_line}

DELIVERY CHARGE
{fee_line}

TRACKING REFERENCE
{ref}

The customer has already been emailed these details (gift, delivery charge,
shipping address, delivery within 10 working days, and this tracking
reference). This copy reaches you automatically for fulfilment.

© 2026 Amira Aldahab Gifts for You
""".format(name=q["name"], email=q["email"], phone=q["phone"], country=q["country"],
           address=q["address"], gift_line=gift_line, fee_line=fee_line, ref=ref)
    html = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f4f1ea;font-family:Arial,Helvetica,sans-serif;">
 <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f1ea;padding:24px 0;">
  <tr><td align="center">
   <table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#14100a;border:1px solid #2a2317;border-radius:14px;overflow:hidden;">
    <tr><td style="background:#1d1810;padding:22px 32px;text-align:center;border-bottom:2px solid #d4af37;">
      <div style="font-size:20px;font-weight:bold;letter-spacing:3px;color:#d4af37;">NEW GIFT REQUEST</div>
      <div style="font-size:11px;letter-spacing:5px;color:#9a8f7a;margin-top:4px;">AMIRA ALDAHAB GIFTS FOR YOU</div>
    </td></tr>
    <tr><td style="padding:26px 32px;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#1a150d;border:1px solid #3a3020;border-radius:10px;margin-bottom:14px;">
       <tr><td style="padding:18px 22px;">
        <div style="font-size:11px;letter-spacing:2px;color:#9a8f7a;">CUSTOMER DETAILS (AS FILLED)</div>
        <div style="font-size:15px;color:#e8e2d5;line-height:1.85;margin-top:8px;">
          <b style="color:#f4e3a1;">{name}</b><br>
          {email}<br>
          {phone}<br>
          {address}<br>
          {country}
        </div>
       </td></tr>
      </table>
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#1a150d;border:1px solid #3a3020;border-radius:10px;margin-bottom:14px;">
       <tr><td style="padding:18px 22px;">
        <div style="font-size:11px;letter-spacing:2px;color:#9a8f7a;">GIFT &amp; DELIVERY CHARGE</div>
        <div style="font-size:22px;font-weight:bold;color:#7ef2a8;margin-top:7px;">{gift_line}</div>
        <div style="font-size:18px;font-weight:bold;color:#ffd700;margin-top:6px;">{fee_line}</div>
       </td></tr>
      </table>
      <p style="font-size:13px;color:#b9b1a3;margin:0 0 4px;">Tracking reference: <b style="color:#ffd700;">{ref}</b></p>
      <p style="font-size:13px;color:#8d8577;margin:0;">Customer email already sent — gift, charge, shipping address, delivery within 10 working days, and this tracking reference.</p>
    </td></tr>
    <tr><td style="padding:18px 32px;border-top:1px solid #2a2317;">
      <p style="font-size:11px;color:#6f675b;margin:0;">&copy; 2026 Amira Aldahab Gifts for You &middot; Automatic owner notification</p>
    </td></tr>
   </table>
  </td></tr>
 </table>
</body></html>""".format(name=q["name"], email=q["email"], phone=q["phone"],
                        address=q["address"], country=q["country"],
                        gift_line=gift_line, fee_line=fee_line, ref=ref)
    return subject, text, html


# rate limit for gift-quote emails: 5 sends / 5 minutes per IP
_quote_hits = {}
_quote_lock = threading.Lock()


def quote_limited(ip):
    with _quote_lock:
        rec = _quote_hits.get(ip)
        if not rec:
            return False
        count, last = rec
        if time.time() - last > 300:
            _quote_hits.pop(ip, None)
            return False
        return count >= 5


def quote_hit(ip):
    with _quote_lock:
        count, last = _quote_hits.get(ip, (0, 0.0))
        if time.time() - last > 300:
            count = 0
        _quote_hits[ip] = (count + 1, time.time())


def create_session(kind, ident):
    token = secrets.token_hex(32)
    with connect() as c:
        c.execute(
            "INSERT INTO sessions(token_hash,kind,ident,created) VALUES(?,?,?,?)",
            (sha(token), kind, ident, now_iso()),
        )
    return token


def get_session(token, kind=None):
    if not token:
        return None
    with connect() as c:
        row = c.execute(
            "SELECT * FROM sessions WHERE token_hash=?", (sha(token),)
        ).fetchone()
    if not row:
        return None
    if kind and row["kind"] != kind:
        return None
    return dict(row)


def drop_session(token):
    if not token:
        return
    with connect() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?", (sha(token),))


# ------------------------------------------------------- admin brute-force guard
_fail_lock = threading.Lock()
_admin_fails = {}


def admin_locked(ip):
    with _fail_lock:
        rec = _admin_fails.get(ip)
        if not rec:
            return False
        count, last = rec
        if time.time() - last > 300:
            _admin_fails.pop(ip, None)
            return False
        return count >= 5


def admin_record_fail(ip):
    with _fail_lock:
        count, last = _admin_fails.get(ip, (0, 0.0))
        if time.time() - last > 300:
            count = 0
        _admin_fails[ip] = (count + 1, time.time())


def admin_clear(ip):
    with _fail_lock:
        _admin_fails.pop(ip, None)


# ---------------------------------------------------------------- validation

def valid_email(addr):
    return bool(re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", addr))


def validate_order(data):
    gift = data.get("giftType")
    ship = data.get("shipping") or {}
    fee = data.get("fee")
    payment = data.get("payment") or {}

    if gift not in ("money", "gold"):
        return "Invalid gift type.", None

    for field in ("name", "email", "phone", "country", "address", "city", "state", "zip"):
        if not str(ship.get(field) or "").strip():
            return "Please complete all required shipping fields.", None

    country = ship["country"]
    if not re.fullmatch(r"[A-Z]{2}", str(country)):
        return "Please select a valid destination country.", None

    currency = str(data.get("currency") or "USD").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        currency = "USD"

    money_amount = None
    gold_bars = None
    if gift == "money":
        amount = data.get("moneyAmount")
        if not isinstance(amount, int) or isinstance(amount, bool) or not (10000 <= amount <= 50000):
            return "Money amount must be between $10,000 and $50,000.", None
        money_amount = amount
    else:
        bars = data.get("goldBars")
        if not isinstance(bars, int) or isinstance(bars, bool) or not (5 <= bars <= 20):
            return "Gold bars must be between 5 and 20.", None
        gold_bars = bars

    expected_fee = compute_fee(gift, money_amount, gold_bars)
    if fee != expected_fee:
        return "Delivery fee does not match the gift amount.", None
    fee_local = data.get("feeLocal")
    if not isinstance(fee_local, int) or isinstance(fee_local, bool) or fee_local <= 0:
        fee_local = expected_fee

    method = str(payment.get("method") or "")
    detail = str(payment.get("detail") or "").strip()
    if method not in ("Gift Card", "Cryptocurrency"):
        return "Please select a valid payment method.", None
    if not detail:
        return "Payment details are required.", None

    clean_ship = {
        k: str(ship.get(k) or "").strip()
        for k in ("name", "email", "phone", "country", "address", "city", "state", "zip", "notes")
    }
    order = {
        "giftType": gift,
        "moneyAmount": money_amount,
        "goldBars": gold_bars,
        "shipping": clean_ship,
        "fee": int(fee),
        "currency": currency,
        "feeLocal": fee_local,
        "payment": {"method": method, "detail": detail, "status": "Paid"},
        "created": now_iso(),
    }
    return None, order


# ---------------------------------------------------------------- handler

class Handler(BaseHTTPRequestHandler):
    server_version = "AmiraGifts/1.0"

    def log_message(self, fmt, *args):
        pass  # quiet logs

    # ---------- helpers ----------
    def send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    def bearer(self):
        header = self.headers.get("Authorization") or ""
        return header[7:] if header.startswith("Bearer ") else None

    def serve_static(self, path):
        if path in ("/", "/index.html"):
            fname = "index.html"
        elif path == "/admin.html":
            fname = "admin.html"
        else:
            return self.send_json(404, {"error": "Not found"})
        full = os.path.join(ROOT, fname)
        if not os.path.isfile(full):
            return self.send_json(404, {"error": "Not found"})
        with open(full, "rb") as f:
            blob = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(blob)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(blob)

    # ---------- GET ----------
    def do_GET(self):
        path = urlparse(self.path).path

        if path == "/api/health":
            return self.send_json(200, {"ok": True, "service": "amira-gifts"})

        if path == "/api/admin/status":
            with connect() as c:
                exists = c.execute("SELECT 1 FROM admin LIMIT 1").fetchone() is not None
            return self.send_json(200, {"exists": exists})

        if path == "/api/auth/me":
            session = get_session(self.bearer(), "user")
            if not session:
                return self.send_json(401, {"error": "Not signed in"})
            with connect() as c:
                user = c.execute(
                    "SELECT name,email FROM users WHERE email=?", (session["ident"],)
                ).fetchone()
            if not user:
                return self.send_json(401, {"error": "Account not found"})
            return self.send_json(200, {"user": {"name": user["name"], "email": user["email"]}})

        if path == "/api/orders":
            session = get_session(self.bearer(), "admin")
            if not session:
                return self.send_json(403, {"error": "Admin access required"})
            with connect() as c:
                rows = c.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()
            orders = []
            for r in rows:
                try:
                    shipping = json.loads(r["shipping"])
                except Exception:
                    shipping = {}
                orders.append(
                    {
                        "ref": r["ref"],
                        "user": r["user_email"],
                        "giftType": r["gift_type"],
                        "moneyAmount": r["money_amount"],
                        "goldBars": r["gold_bars"],
                        "shipping": shipping,
                        "fee": r["fee"],
                        "currency": r["currency"],
                        "feeLocal": r["fee_local"],
                        "payment": {
                            "method": r["pay_method"],
                            "detail": r["pay_detail"],
                            "status": r["pay_status"],
                        },
                        "created": r["created"],
                    }
                )
            return self.send_json(200, {"orders": orders})

        if path == "/api/admin/users":
            session = get_session(self.bearer(), "admin")
            if not session:
                return self.send_json(403, {"error": "Admin access required"})
            with connect() as c:
                rows = c.execute(
                    "SELECT name,email,created FROM users ORDER BY id DESC"
                ).fetchall()
            users = [
                {"name": r["name"], "email": r["email"], "created": r["created"]}
                for r in rows
            ]
            return self.send_json(200, {"users": users})

        return self.serve_static(path)

    # ---------- POST ----------
    def do_POST(self):
        path = urlparse(self.path).path
        data = self.read_json()
        if data is None:
            return self.send_json(400, {"error": "Invalid JSON"})

        # ---- user auth ----
        if path == "/api/auth/signup":
            name = str(data.get("name") or "").strip()
            email = str(data.get("email") or "").strip().lower()
            password = str(data.get("password") or "")
            if not name:
                return self.send_json(400, {"error": "Please enter your full name."})
            if not valid_email(email):
                return self.send_json(400, {"error": "Please enter a valid email address."})
            if len(password) < 6:
                return self.send_json(400, {"error": "Password must be at least 6 characters."})
            pw_hash, salt = make_password(password)
            try:
                with connect() as c:
                    c.execute(
                        "INSERT INTO users(name,email,pw,salt,created) VALUES(?,?,?,?,?)",
                        (name, email, pw_hash, salt, now_iso()),
                    )
            except sqlite3.IntegrityError:
                return self.send_json(
                    409, {"error": "An account with this email already exists. Please log in."}
                )
            threading.Thread(target=notify_account, args=(name, email), daemon=True).start()
            token = create_session("user", email)
            return self.send_json(201, {"token": token, "user": {"name": name, "email": email}})

        if path == "/api/auth/login":
            email = str(data.get("email") or "").strip().lower()
            password = str(data.get("password") or "")
            if not valid_email(email):
                return self.send_json(400, {"error": "Please enter a valid email address."})
            if not password:
                return self.send_json(400, {"error": "Please enter your password."})
            with connect() as c:
                user = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            if not user or hash_pw(password, user["salt"]) != user["pw"]:
                return self.send_json(
                    401,
                    {"error": "Incorrect email or password. Try again or create an account."},
                )
            token = create_session("user", email)
            return self.send_json(
                200, {"token": token, "user": {"name": user["name"], "email": user["email"]}}
            )

        if path == "/api/auth/logout":
            drop_session(self.bearer())
            return self.send_json(200, {"ok": True})

        # ---- gift quote email (sent when the customer submits their details) ----
        if path == "/api/gift-quote":
            ip = self.client_address[0]
            if quote_limited(ip):
                return self.send_json(429, {"error": "Too many requests. Try again in a few minutes."})
            error, quote = validate_quote(data)
            if error:
                return self.send_json(400, {"error": error})
            ref = "AMR-" + secrets.token_hex(3).upper()
            cfg = mail_config()
            owner = (cfg.get("owner") or cfg.get("from") or "").strip()
            owner_ok = False
            if owner:
                osubj, otxt, ohtml = owner_quote_bodies(quote, ref)
                owner_ok = send_mail(owner, osubj, otxt, ohtml)
            subject, text_b, html_b = gift_quote_bodies(quote, ref)
            sent = send_mail(quote["email"], subject, text_b, html_b)
            if sent:
                quote_hit(ip)
            return self.send_json(200, {"ok": True, "sent": bool(sent), "ref": ref, "ownerSent": bool(owner_ok)})

        # ---- orders ----
        if path == "/api/orders":
            # Guests check out without an account; signed-in users are recognised by token.
            session = get_session(self.bearer(), "user")
            error, order = validate_order(data)
            if error:
                return self.send_json(400, {"error": error})
            user_email = session["ident"] if session else str(order["shipping"].get("email") or "").lower()
            for _ in range(5):
                ref = new_ref()
                try:
                    with connect() as c:
                        c.execute(
                            """INSERT INTO orders(
                                ref,user_email,gift_type,money_amount,gold_bars,
                                shipping,fee,pay_method,pay_detail,pay_status,
                                currency,fee_local,created)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                ref,
                                user_email,
                                order["giftType"],
                                order["moneyAmount"],
                                order["goldBars"],
                                json.dumps(order["shipping"]),
                                order["fee"],
                                order["payment"]["method"],
                                order["payment"]["detail"],
                                order["payment"]["status"],
                                order["currency"],
                                order["feeLocal"],
                                order["created"],
                            ),
                        )
                    threading.Thread(
                        target=notify_order, args=(order, ref), daemon=True
                    ).start()
                    return self.send_json(201, {"ref": ref, "created": order["created"]})
                except sqlite3.IntegrityError:
                    continue
            return self.send_json(500, {"error": "Could not allocate a reference. Try again."})

        # ---- admin ----
        if path == "/api/admin/setup":
            password = str(data.get("password") or "")
            if len(password) < 6:
                return self.send_json(400, {"error": "Password must be at least 6 characters."})
            pw_hash, salt = make_password(password)
            try:
                with connect() as c:
                    c.execute("INSERT INTO admin(id,pw,salt) VALUES(1,?,?)", (pw_hash, salt))
            except sqlite3.IntegrityError:
                return self.send_json(409, {"error": "Admin is already set up. Please log in."})
            return self.send_json(201, {"token": create_session("admin", "admin")})

        if path == "/api/admin/login":
            ip = self.client_address[0]
            if admin_locked(ip):
                return self.send_json(
                    429, {"error": "Too many attempts. Try again in a few minutes."}
                )
            password = str(data.get("password") or "")
            with connect() as c:
                admin = c.execute("SELECT * FROM admin WHERE id=1").fetchone()
            if not admin or hash_pw(password, admin["salt"]) != admin["pw"]:
                admin_record_fail(ip)
                time.sleep(0.5)
                return self.send_json(401, {"error": "Incorrect password. Try again."})
            admin_clear(ip)
            return self.send_json(200, {"token": create_session("admin", "admin")})

        if path == "/api/admin/logout":
            drop_session(self.bearer())
            return self.send_json(200, {"ok": True})

        return self.send_json(404, {"error": "Not found"})

    # ---------- DELETE ----------
    def do_DELETE(self):
        path = urlparse(self.path).path
        if path == "/api/orders":
            session = get_session(self.bearer(), "admin")
            if not session:
                return self.send_json(403, {"error": "Admin access required"})
            with connect() as c:
                c.execute("DELETE FROM orders")
            return self.send_json(200, {"ok": True})
        return self.send_json(404, {"error": "Not found"})


# ---------------------------------------------------------------- main

def main():
    init_db()
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("Amira Aldahab Gifts for You — live server")
    print("Site:   http://0.0.0.0:%d/" % PORT)
    print("Admin:  http://0.0.0.0:%d/admin.html" % PORT)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        httpd.shutdown()


if __name__ == "__main__":
    main()
