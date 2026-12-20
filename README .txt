AMIRA ALDAHAB GIFTS FOR YOU — LIVE SERVER
=========================================

Requirements: Python 3.8+ (no pip packages needed)

START THE SITE
--------------
    python3 server.py

Then open:  http://localhost:8080

FILES
-----
  index.html   Public giveaway site. First page = Christmas landing
               ("Christmas gifts to all my dedicated friends and fans —
               sending out 1,000 gifts, don't rush, you must receive!")
               with 12 sealed gift boxes, 3 per line, holding random cash
               amounts of $10,000–$50,000 (shuffled across the boxes).
               Each customer selects only ONE gift: tap a box to open it,
               then Continue. Flow: open a gift → enter the delivery
               address → receive the gift + delivery-charge email → see
               the shipping fee → pay. Nothing about shipping or fees is
               shown before the address is done. (There is no account
               page: submitting the address emails the customer their
               gift and charge — see EMAIL below.)
  admin.html   Payments dashboard — password protected, NOT linked from the site
               (place it in this folder to enable it, then open /admin.html)
  server.py    Web server + API + authentication
  data/        SQLite database — created automatically on first run
               (users, orders/sessions live here)

ADMIN
-----
1. Put admin.html in this folder and start the server.
2. Open http://localhost:8080/admin.html
3. First visit creates your admin password.
4. All payments from every visitor appear in the dashboard.

PAYMENTS
--------
Bitcoin receiving address is configured inside index.html
(search for "bc1q" in the crypto payment section).

SUPPORT, VISITOR NOTIFICATIONS & TRANSLATION
--------------------------------------------
Customer support channels (footer + floating button + payment page):
  Telegram  https://t.me/amiragiftss
  WhatsApp  https://wa.me/2349161795303
  Call      tel:+447460033935
  Text/SMS  sms:+447460033935
(Telegram + WhatsApp are the support channels; call/text use
+44 7460 033935.)

Tawk.to stays connected in index.html so the owner still receives
notifications when customers enter the site — but the chat widget is
hidden for visitors (Telegram is the support channel they see).
Auto-translate (Google Translate) detects each visitor's language from
their browser/country and translates the page automatically. A language
selector in the header allows manual switching (40+ languages).

EMAIL TO THE CUSTOMER (gift + delivery charge)
----------------------------------------------
As soon as a customer submits their delivery address, the server emails
them a branded, standard HTML+plain-text message with:
  · THEIR GIFT        ($25,000 cash gift, or gold bars)
  · DELIVERY CHARGE   (USD + local-currency equivalent)
  · delivering-to address, a "Complete Payment" button, support links
The subject is: "Your gift details and delivery charge — Amira Aldahab
Gifts". The flow is never blocked if the email fails (it is sent
best-effort, max 5 emails per IP per 5 minutes).

Configure SMTP (one time) — either set environment variables...
  SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASS, MAIL_FROM,
  MAIL_FROM_NAME
...or create mail.json next to server.py:
  {"host":"smtp.gmail.com","port":587,"user":"you@gmail.com",
   "pass":"app-password","from":"you@gmail.com",
   "fromName":"Amira Aldahab Gifts"}

Gmail example: enable 2-Step Verification, then create an App Password
(myaccount.google.com → App Passwords) and use it as "pass".
Without SMTP configuration the site works normally and only the email
is skipped (the server logs a note).

TELEGRAM PAYMENT ALERTS
-----------------------
Every time a customer pays for delivery, the server sends a Telegram
message to the owner with the reference, gift, fee, payment method and
the full delivery address (recipient, phone, email, street, city, state,
ZIP, country, notes).

Setup (one time):
  1. In Telegram, open @BotFather and send /newbot (e.g. "Amira Payments").
  2. Copy the bot token BotFather gives you (looks like 123456789:ABC...).
  3. Open your new bot and send it any message (use the Telegram account
     linked to +44 74 6003 3935 so alerts reach that phone).
  4. Create a file named telegram.json next to server.py:

       {"token": "123456789:ABC-your-token-here", "chatId": "123456789"}

     To find chatId automatically, give me the token and I will fetch it.

  5. Restart the server (python3 server.py). Done — test it by placing
     an order; the alert arrives within seconds.

If telegram.json is missing, orders work normally and only the alert is
skipped (the server logs a note). Keep telegram.json private — never
share the token.

Account creation was removed from the customer flow (the details email
replaced it). The admin "Accounts Created" table and GET /api/admin/users
remain in place but will only show accounts if signups are re-enabled.
