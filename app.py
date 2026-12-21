"""Amira Aldahab Gifts for You — Vercel backend.

Flask app that serves the static pages plus the exact same JSON API as
server.py, but persists to Upstash Redis (added automatically by the Vercel
Marketplace integration) so it works on serverless. Falls back to local
files when Redis credentials are not configured.

Business logic (fee formula, validation, password hashing, Telegram
messages) is kept byte-for-byte identical to server.py — the two files are
tested against the same vectors.
"""
import hashlib
import json
import os
import re
import secrets
import smtplib
import threading
import time
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime, timezone

from flask import Response, request

from store import get_store

ROOT = os.path.dirname(os.path.abspath(__file__))

FEE_MIN_USD, FEE_MAX_USD = 70, 1000  # shipping fee scales with the gift (all countries)


# ------------------------------------------------- copied from server.py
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


def tg_escape(s):
    return str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def telegram_config():
    """(token, chat_id) from Vercel env vars. Never read from a file in the repo."""
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("Telegram_Bot_Token") or "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if token and chat_id:
        return token, chat_id
    return None, None


def send_telegram(text):
    """Push a message to the owner's Telegram chat. Never raises, never blocks.

    Sent synchronously (short timeout): on serverless the process may be
    paused right after the response, so background threads are unreliable.
    """
    token, chat_id = telegram_config()
    if not token:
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
        with urllib.request.urlopen(req, timeout=6) as resp:
            if 200 <= resp.status < 300:
                return True
    except Exception:
        return False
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
        "🗓 {}".format(tg_escape(now_iso())),
    ]
    return send_telegram("\n".join(lines))


def notify_quote(q, ref):
    """Telegram alert: a customer submitted their details at Next (same data as the owner email)."""
    if q["giftType"] == "money":
        gift = "Money gift — ${:,.0f}".format(q["moneyAmount"])
    else:
        gift = "Gold — {} bar(s)".format(q["goldBars"])
    lines = [
        "📨 <b>New gift request</b>",
        "",
        "Ref: <b>{}</b>".format(tg_escape(ref)),
        "Gift: {}".format(tg_escape(gift)),
        "Delivery charge: ${:,.0f} USD".format(q["fee"]),
        "",
        "Name: {}".format(tg_escape(q["name"])),
        "Email: {}".format(tg_escape(q["email"])),
        "Phone: {}".format(tg_escape(q["phone"])),
        "Destination: {}".format(tg_escape(q["country"])),
        "Address: {}".format(tg_escape(q["address"])),
        "",
        "🗓 {}".format(tg_escape(now_iso())),
    ]
    return send_telegram("\n".join(lines))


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
        "ownerFrom": os.environ.get("MAIL_FROM_OWNER", "").strip(),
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


def send_resend(cfg, to_addr, subject, text_body, html_body, from_addr=None):
    """Send one email through the Resend REST API (https://resend.com). True on success."""
    payload = json.dumps({
        "from": "%s <%s>" % (cfg["fromName"], from_addr or cfg["from"]),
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


def send_mail(to_addr, subject, text_body, html_body, from_addr=None):
    """Send one multipart email (plain + HTML). Resend API first, SMTP fallback.
    from_addr (Resend only) picks the sender address; SMTP always uses MAIL_FROM.
    Returns True on success, never raises."""
    cfg = mail_config()
    if cfg.get("resendKey"):
        if send_resend(cfg, to_addr, subject, text_body, html_body, from_addr):
            return True
    if not cfg["host"] or not cfg["from"]:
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
    except Exception:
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
    subject = "Your gift request confirmation — Ref " + ref
    if q["giftType"] == "money":
        gift_line = "${:,.0f} gift amount".format(q["moneyAmount"])
        gift_big = "${:,.0f}".format(q["moneyAmount"])
        gift_sub = "Gift amount, delivered to the recipient"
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

Thank you for your gift request. We have received your details. Here is a summary:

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
Continue on our website to confirm the delivery charge:
https://www.amiragifts.shop/

Questions? Reply to this email, message us on Telegram: https://t.me/amiragiftss
or WhatsApp: +234 916 1795 303

You received this email because you submitted a gift request at amiragifts.shop.

Amira Aldahab Gifts for You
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
      <p style="color:#b9b1a3;font-size:14px;line-height:1.65;margin:0 0 24px;">Thank you for your gift request. We have received your details. Here is a summary for your destination:</p>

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
        <a href="https://www.amiragifts.shop/" style="display:inline-block;padding:14px 30px;color:#14100a;font-weight:bold;font-size:15px;text-decoration:none;">Continue on our website &rarr;</a>
       </td></tr>
      </table>
      <p style="color:#8d8577;font-size:13px;line-height:1.6;margin:0;">Your reference number above stays the same for the whole order. Keep it for your records.</p>
    </td></tr>
    <tr><td style="padding:22px 32px;border-top:1px solid #2a2317;">
      <p style="font-size:13px;color:#9a8f7a;margin:0 0 6px;">Need help? Message us on Telegram: <a href="https://t.me/amiragiftss" style="color:#d4af37;text-decoration:none;">t.me/amiragiftss</a> · WhatsApp: <a href="https://wa.me/2349161795303" style="color:#d4af37;text-decoration:none;">+234 916 1795 303</a></p>
      <p style="font-size:11px;color:#6f675b;margin:0;">You received this email because you submitted a gift request at amiragifts.shop &middot; Sent to {email}</p>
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


# ------------------------------------------------------- sessions & admin
TRACK_STATUSES = [
    "Awaiting payment",
    "Payment received",
    "Being prepared",
    "Dispatched",
    "In transit",
    "Out for delivery",
    "Delivered",
]


def load_track(ref):
    raw = get_store().get("track:" + ref)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def save_track(track):
    get_store().set("track:" + track["ref"], json.dumps(track))


def index_track(email, ref):
    """Add a reference to the customer's list and to the admin list (once)."""
    store = get_store()
    if ref not in store.lrange("tracks:" + email):
        store.rpush("tracks:" + email, ref)
    if ref not in store.lrange("trackall"):
        store.rpush("trackall", ref)


def add_history(track, status, note="", location=""):
    track["status"] = status
    track["location"] = location
    track.setdefault("history", []).append(
        {"status": status, "note": note, "location": location, "at": now_iso()}
    )


def ensure_account(name, email, password):
    """Create the account on first use; otherwise check the password.
    Returns (token, error_message)."""
    store = get_store()
    raw = store.get("user:" + email)
    if raw:
        try:
            user = json.loads(raw)
        except Exception:
            user = None
        if not user or hash_pw(password, user.get("salt", "")) != user.get("pw"):
            return None, ("This email already has an account. Enter its password, "
                          "or use a different email address.")
        return create_session("user", email), None
    pw_hash, salt = make_password(password)
    created = now_iso()
    if not store.set(
        "user:" + email,
        json.dumps({"name": name, "email": email, "pw": pw_hash, "salt": salt, "created": created}),
        nx=True,
    ):
        return None, "This email already has an account. Please log in."
    store.rpush("userlist", json.dumps({"name": name, "email": email, "created": created}))
    notify_account(name, email)
    return create_session("user", email), None


def track_update_bodies(track):
    from html import escape as esc
    ref = track["ref"]
    status = track["status"]
    loc = track.get("location") or ""
    subject = "Update on your gift — " + status + " — Ref " + ref
    text_b = (
        "Hello " + track.get("name", "") + ",\n\n"
        "Your gift (Ref " + ref + ") has a new update.\n\n"
        "Status: " + status + "\n"
        + ("Location: " + loc + "\n" if loc else "")
        + "\nYou can see every update by logging in at https://www.amiragifts.shop/my-gifts.html\n\n"
        "Questions? Reply to this email, or message us on Telegram: https://t.me/amiragiftss\n\n"
        "Amira Aldahab Gifts for You\n"
    )
    html_b = (
        '<div style="font-family:Arial,sans-serif;color:#222;line-height:1.6;max-width:560px">'
        "<p>Hello " + esc(track.get("name", "")) + ",</p>"
        "<p>Your gift (Ref <b>" + esc(ref) + "</b>) has a new update.</p>"
        "<p><b>Status:</b> " + esc(status) + "<br>"
        + ("<b>Location:</b> " + esc(loc) + "<br>" if loc else "") + "</p>"
        '<p><a href="https://www.amiragifts.shop/my-gifts.html">See every update in your account</a></p>'
        '<p style="color:#777;font-size:12px">Amira Aldahab Gifts for You</p></div>'
    )
    return subject, text_b, html_b


def track_public(track):
    return {
        "ref": track.get("ref"),
        "name": track.get("name"),
        "email": track.get("email"),
        "phone": track.get("phone"),
        "country": track.get("country"),
        "address": track.get("address"),
        "giftType": track.get("giftType"),
        "moneyAmount": track.get("moneyAmount"),
        "goldBars": track.get("goldBars"),
        "fee": track.get("fee"),
        "feeLocal": track.get("feeLocal"),
        "currency": track.get("currency"),
        "status": track.get("status"),
        "location": track.get("location", ""),
        "history": track.get("history", []),
        "created": track.get("created"),
    }


def create_session(kind, ident):
    token = secrets.token_hex(32)
    get_store().set(
        "session:" + sha(token),
        json.dumps({"kind": kind, "ident": ident, "created": now_iso()}),
    )
    return token


def get_session(token, kind=None):
    if not token:
        return None
    raw = get_store().get("session:" + sha(token))
    if not raw:
        return None
    try:
        row = json.loads(raw)
    except Exception:
        return None
    if kind and row.get("kind") != kind:
        return None
    return row


def drop_session(token):
    if token:
        get_store().delete("session:" + sha(token))


def _client_ip():
    real = (request.headers.get("X-Real-IP") or "").strip()
    if real:
        return real
    fwd = request.headers.get("X-Forwarded-For") or ""
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"


def admin_locked(ip):
    raw = get_store().get("adminfail:" + ip)
    if not raw:
        return False
    try:
        rec = json.loads(raw)
        count, last = int(rec.get("count") or 0), float(rec.get("last") or 0)
    except Exception:
        return False
    if time.time() - last > 300:
        return False
    return count >= 5


def admin_record_fail(ip):
    store = get_store()
    raw = store.get("adminfail:" + ip)
    count = 0
    last = 0.0
    if raw:
        try:
            rec = json.loads(raw)
            count, last = int(rec.get("count") or 0), float(rec.get("last") or 0)
        except Exception:
            pass
    if time.time() - last > 300:
        count = 0
    store.set("adminfail:" + ip, json.dumps({"count": count + 1, "last": time.time()}))


def admin_clear(ip):
    get_store().delete("adminfail:" + ip)


def ensure_admin():
    """Admin row is pre-created from the ADMIN_PASSWORD env var when it is set.

    Without the env var, the first visitor creates the password on the setup page.
    """
    store = get_store()
    if store.exists("admin"):
        return
    pw = os.environ.get("ADMIN_PASSWORD", "")
    if pw:
        pw_hash, salt = make_password(pw)
        store.set("admin", json.dumps({"pw": pw_hash, "salt": salt}), nx=True)


# ------------------------------------------------------------- http helpers
def send_json(code, obj):
    body = json.dumps(obj).encode("utf-8")
    return Response(
        body,
        status=code,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def bearer():
    header = request.headers.get("Authorization") or ""
    return header[7:] if header.startswith("Bearer ") else None


def read_json():
    if not request.data:
        return {}
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None
    return data


def serve_file(fname):
    full = os.path.join(ROOT, fname)
    if not os.path.isfile(full):
        return send_json(404, {"error": "Not found"})
    with open(full, "rb") as f:
        blob = f.read()
    return Response(
        blob,
        status=200,
        headers={
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ------------------------------------------------------------------- app
from flask import Flask  # noqa: E402  (kept below helpers for readability)

app = Flask(__name__)


# ---------------- GET ----------------
@app.route("/api/health")
def api_health():
    return send_json(200, {"ok": True, "service": "amira-gifts"})


@app.route("/api/admin/status")
def api_admin_status():
    ensure_admin()
    return send_json(200, {"exists": get_store().exists("admin")})


@app.route("/api/auth/me")
def api_auth_me():
    session = get_session(bearer(), "user")
    if not session:
        return send_json(401, {"error": "Not signed in"})
    raw = get_store().get("user:" + session.get("ident", ""))
    if not raw:
        return send_json(401, {"error": "Account not found"})
    try:
        user = json.loads(raw)
    except Exception:
        return send_json(401, {"error": "Account not found"})
    return send_json(200, {"user": {"name": user.get("name"), "email": user.get("email")}})


@app.route("/api/orders", methods=["GET"])
def api_orders_list():
    session = get_session(bearer(), "admin")
    if not session:
        return send_json(403, {"error": "Admin access required"})
    rows = get_store().lrange("orders")
    orders = []
    for raw in reversed(rows):  # newest first (mirrors ORDER BY id DESC)
        try:
            orders.append(json.loads(raw))
        except Exception:
            continue
    return send_json(200, {"orders": orders})


@app.route("/api/admin/users")
def api_admin_users():
    session = get_session(bearer(), "admin")
    if not session:
        return send_json(403, {"error": "Admin access required"})
    rows = get_store().lrange("userlist")
    users = []
    for raw in reversed(rows):  # newest first
        try:
            users.append(json.loads(raw))
        except Exception:
            continue
    return send_json(200, {"users": users})


@app.route("/api/track/mine")
def api_track_mine():
    session = get_session(bearer(), "user")
    if not session:
        return send_json(401, {"error": "Please log in to see your gifts."})
    out = []
    for ref in reversed(get_store().lrange("tracks:" + session["ident"])):
        track = load_track(ref)
        if track:
            out.append(track_public(track))
    return send_json(200, {"tracks": out})


@app.route("/api/admin/tracks")
def api_admin_tracks():
    session = get_session(bearer(), "admin")
    if not session:
        return send_json(403, {"error": "Admin access required"})
    out = []
    for ref in reversed(get_store().lrange("trackall")):
        track = load_track(ref)
        if track:
            out.append(track_public(track))
    return send_json(200, {"tracks": out, "statuses": TRACK_STATUSES})


# ---------------- POST ----------------
@app.route("/api/admin/track/status", methods=["POST"])
def api_admin_track_status():
    session = get_session(bearer(), "admin")
    if not session:
        return send_json(403, {"error": "Admin access required"})
    data = read_json()
    if data is None:
        return send_json(400, {"error": "Invalid JSON"})
    ref = str(data.get("ref") or "").strip().upper()
    status = str(data.get("status") or "").strip()
    location = str(data.get("location") or "").strip()[:120]
    note = str(data.get("note") or "").strip()[:300]
    if status not in TRACK_STATUSES:
        return send_json(400, {"error": "Choose a valid status."})
    track = load_track(ref)
    if not track:
        return send_json(404, {"error": "Gift not found."})
    add_history(track, status, note, location)
    save_track(track)
    subject, text_b, html_b = track_update_bodies(track)
    sent = send_mail(track["email"], subject, text_b, html_b)
    return send_json(200, {"ok": True, "emailed": bool(sent), "track": track_public(track)})

@app.route("/api/auth/signup", methods=["POST"])
def api_signup():
    data = read_json()
    if data is None:
        return send_json(400, {"error": "Invalid JSON"})
    name = str(data.get("name") or "").strip()
    email = str(data.get("email") or "").strip().lower()
    password = str(data.get("password") or "")
    if not name:
        return send_json(400, {"error": "Please enter your full name."})
    if not valid_email(email):
        return send_json(400, {"error": "Please enter a valid email address."})
    if len(password) < 6:
        return send_json(400, {"error": "Password must be at least 6 characters."})
    pw_hash, salt = make_password(password)
    created = now_iso()
    store = get_store()
    if not store.set(
        "user:" + email,
        json.dumps({"name": name, "email": email, "pw": pw_hash, "salt": salt, "created": created}),
        nx=True,
    ):
        return send_json(409, {"error": "An account with this email already exists. Please log in."})
    store.rpush("userlist", json.dumps({"name": name, "email": email, "created": created}))
    notify_account(name, email)  # sync: serverless cannot rely on background threads
    token = create_session("user", email)
    return send_json(201, {"token": token, "user": {"name": name, "email": email}})


@app.route("/api/auth/login", methods=["POST"])
def api_login():
    data = read_json()
    if data is None:
        return send_json(400, {"error": "Invalid JSON"})
    email = str(data.get("email") or "").strip().lower()
    password = str(data.get("password") or "")
    if not valid_email(email):
        return send_json(400, {"error": "Please enter a valid email address."})
    if not password:
        return send_json(400, {"error": "Please enter your password."})
    raw = get_store().get("user:" + email)
    user = None
    if raw:
        try:
            user = json.loads(raw)
        except Exception:
            user = None
    if not user or hash_pw(password, user.get("salt", "")) != user.get("pw"):
        return send_json(
            401,
            {"error": "Incorrect email or password. Try again or create an account."},
        )
    token = create_session("user", email)
    return send_json(200, {"token": token, "user": {"name": user.get("name"), "email": user.get("email")}})


@app.route("/api/auth/logout", methods=["POST"])
def api_logout():
    drop_session(bearer())
    return send_json(200, {"ok": True})


@app.route("/api/orders", methods=["POST"])
def api_orders_create():
    data = read_json()
    if data is None:
        return send_json(400, {"error": "Invalid JSON"})
    # Guests check out without an account; signed-in users are recognised by token.
    session = get_session(bearer(), "user")
    error, order = validate_order(data)
    if error:
        return send_json(400, {"error": error})
    user_email = session["ident"] if session else str(order["shipping"].get("email") or "").lower()
    store = get_store()
    hint = str(data.get("quoteRef") or "").strip().upper()
    for attempt in range(5):
        if attempt == 0 and re.fullmatch(r"AMR-[0-9A-F]{6}", hint):
            ref = hint  # reuse the reference already emailed to the customer
        else:
            ref = new_ref()
        if store.sadd("refs", ref):
            record = dict(order)
            record["ref"] = ref
            record["user"] = user_email
            store.rpush("orders", json.dumps(record))
            track = load_track(ref)
            if track is None:
                track = {
                    "ref": ref,
                    "name": order["shipping"].get("name", ""),
                    "email": user_email,
                    "phone": order["shipping"].get("phone", ""),
                    "country": order["shipping"].get("country", ""),
                    "address": order["shipping"].get("address", ""),
                    "giftType": order.get("giftType"),
                    "moneyAmount": order.get("moneyAmount"),
                    "goldBars": order.get("goldBars"),
                    "fee": order.get("fee"),
                    "feeLocal": order.get("feeLocal"),
                    "currency": order.get("currency"),
                    "created": record["created"],
                    "history": [],
                }
                index_track(user_email, ref)
            track["paid"] = True
            add_history(track, "Payment received", "Payment submitted at checkout")
            save_track(track)
            notify_order(record, ref)  # sync: serverless cannot rely on background threads
            return send_json(201, {"ref": ref, "created": record["created"]})
    return send_json(500, {"error": "Could not allocate a reference. Try again."})


@app.route("/api/admin/setup", methods=["POST"])
def api_admin_setup():
    ensure_admin()
    store = get_store()
    if store.exists("admin"):
        return send_json(409, {"error": "Admin is already set up. Please log in."})
    data = read_json()
    if data is None:
        return send_json(400, {"error": "Invalid JSON"})
    password = str(data.get("password") or "")
    if len(password) < 6:
        return send_json(400, {"error": "Password must be at least 6 characters."})
    pw_hash, salt = make_password(password)
    store.set("admin", json.dumps({"pw": pw_hash, "salt": salt}), nx=True)
    return send_json(201, {"token": create_session("admin", "admin")})


@app.route("/api/admin/login", methods=["POST"])
def api_admin_login():
    ensure_admin()
    ip = _client_ip()
    if admin_locked(ip):
        return send_json(429, {"error": "Too many attempts. Try again in a few minutes."})
    data = read_json()
    if data is None:
        return send_json(400, {"error": "Invalid JSON"})
    password = str(data.get("password") or "")
    raw = get_store().get("admin")
    admin = None
    if raw:
        try:
            admin = json.loads(raw)
        except Exception:
            admin = None
    if not admin or hash_pw(password, admin.get("salt", "")) != admin.get("pw"):
        admin_record_fail(ip)
        time.sleep(0.5)
        return send_json(401, {"error": "Incorrect password. Try again."})
    admin_clear(ip)
    return send_json(200, {"token": create_session("admin", "admin")})


@app.route("/api/admin/logout", methods=["POST"])
def api_admin_logout():
    drop_session(bearer())
    return send_json(200, {"ok": True})


# ---------------- DELETE ----------------
@app.route("/api/orders", methods=["DELETE"])
def api_orders_clear():
    session = get_session(bearer(), "admin")
    if not session:
        return send_json(403, {"error": "Admin access required"})
    get_store().delete("orders")
    return send_json(200, {"ok": True})


# ---------------- gift quote email ----------------
@app.route("/api/gift-quote", methods=["POST"])
def api_gift_quote():
    data = read_json()
    if data is None:
        return send_json(400, {"error": "Invalid JSON"})
    ip = _client_ip()
    if quote_limited(ip):
        return send_json(429, {"error": "Too many requests. Try again in a few minutes."})
    error, quote = validate_quote(data)
    if error:
        return send_json(400, {"error": error})
    token = None
    password = str(data.get("password") or "")
    if password:
        if len(password) < 6:
            return send_json(400, {"error": "Password must be at least 6 characters."})
        token, err = ensure_account(quote["name"], quote["email"], password)
        if err:
            return send_json(401, {"error": err})
    ref = "AMR-" + secrets.token_hex(3).upper()
    created = now_iso()
    track = {
        "ref": ref,
        "name": quote["name"],
        "email": quote["email"],
        "phone": quote["phone"],
        "country": quote["country"],
        "address": quote["address"],
        "giftType": quote["giftType"],
        "moneyAmount": quote["moneyAmount"],
        "goldBars": quote["goldBars"],
        "fee": quote["fee"],
        "feeLocal": quote["feeLocal"],
        "currency": quote["currency"],
        "created": created,
        "history": [],
    }
    add_history(track, "Awaiting payment", "Gift request received")
    save_track(track)
    index_track(quote["email"], ref)
    cfg = mail_config()
    owner = (cfg.get("owner") or cfg.get("from") or "").strip()
    owner_ok = False
    if owner:
        osubj, otxt, ohtml = owner_quote_bodies(quote, ref)
        owner_ok = send_mail(owner, osubj, otxt, ohtml, from_addr=cfg.get("ownerFrom") or None)
    notify_quote(quote, ref)  # Telegram alert to the owner
    subject, text_b, html_b = gift_quote_bodies(quote, ref)
    sent = send_mail(quote["email"], subject, text_b, html_b)
    if sent:
        quote_hit(ip)
    out = {"ok": True, "sent": bool(sent), "ref": ref, "ownerSent": bool(owner_ok)}
    if token:
        out["token"] = token
        out["user"] = {"name": quote["name"], "email": quote["email"]}
    return send_json(200, out)


# ---------------- static + catch-all ----------------
@app.route("/", defaults={"path": ""})
@app.route("/<path:path>")
def static_or_404(path):
    if path in ("", "index.html"):
        return serve_file("index.html")
    if path == "admin.html":
        return serve_file("admin.html")
    if path in ("my-gifts.html", "tracking-admin.html"):
        return serve_file(path)
    return send_json(404, {"error": "Not found"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8081")))
