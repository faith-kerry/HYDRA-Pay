"""
M-PESA Currency Converter + SMS Receipt + Invoice App
------------------------------------------------------
Flask app: STK Push -> Daraja callback -> currency conversion ->
SMS receipt (Africa's Talking) -> PDF invoice email -> dashboard.
"""

import os
import re
import time
import uuid
import hmac
import hashlib
import sqlite3
import base64
import smtplib
from functools import wraps
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication

import json
import urllib.request
import urllib.parse

import requests
from fpdf import FPDF
from flask import Flask, request, jsonify, render_template, redirect, url_for, flash, session, send_from_directory
from werkzeug.security import check_password_hash, generate_password_hash
from dotenv import load_dotenv

import agent

load_dotenv()

# ── Config ────────────────────────────────────────────────
DARAJA_CONSUMER_KEY = os.environ["DARAJA_CONSUMER_KEY"]
DARAJA_CONSUMER_SECRET = os.environ["DARAJA_CONSUMER_SECRET"]
DARAJA_PASSKEY = os.environ["DARAJA_PASSKEY"]
DARAJA_SHORTCODE = os.environ["DARAJA_SHORTCODE"]
DARAJA_BASE_URL = os.environ.get("DARAJA_BASE_URL", "https://sandbox.safaricom.co.ke")
CALLBACK_BASE_URL = os.environ["CALLBACK_BASE_URL"]  # e.g. https://xxxx.ngrok-free.app

AT_API_KEY = os.environ["AT_API_KEY"]
AT_USERNAME = os.environ.get("AT_USERNAME", "sandbox")
AT_SENDER_ID = os.environ.get("AT_SENDER_ID") or None

EXCHANGE_API_KEY = os.environ["EXCHANGE_API_KEY"]

EMAIL_USER = os.environ["EMAIL_USER"]
EMAIL_PASS = os.environ["EMAIL_PASS"]
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))

FLW_SECRET_KEY = os.environ["FLW_SECRET_KEY"]
FLW_BASE_URL = "https://api.flutterwave.com/v3"
FLW_WEBHOOK_SECRET_HASH = os.environ.get("FLW_WEBHOOK_SECRET_HASH", "")
FLW_CURRENCIES = ["USD", "EUR", "GBP", "KES"]

NOWPAYMENTS_API_KEY = os.environ["NOWPAYMENTS_API_KEY"]
NOWPAYMENTS_BASE_URL = os.environ.get("NOWPAYMENTS_BASE_URL", "https://api.nowpayments.io/v1")
NOWPAYMENTS_IPN_SECRET = os.environ.get("NOWPAYMENTS_IPN_SECRET", "")
CRYPTO_CURRENCIES = ["USD", "EUR", "GBP", "KES"]

ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD_HASH = generate_password_hash(os.environ.get("ADMIN_PASSWORD", "changeme"))

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemma-4-31b-it")
ELEVENLABS_API_KEY = os.environ["ELEVENLABS_API_KEY"]
DEFAULT_VOICE_ID = "Xb7hH8MSUJpSbSDYk0k2"  # Alice - Clear, Engaging Educator
AGENT_MAX_STK_AMOUNT_KES = float(os.environ.get("AGENT_MAX_STK_AMOUNT_KES", "10000"))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "transactions.db")
INVOICE_DIR = os.path.join(BASE_DIR, "invoices")
LEDGER_DIR = os.path.join(BASE_DIR, "ledger_photos")
os.makedirs(INVOICE_DIR, exist_ok=True)
os.makedirs(LEDGER_DIR, exist_ok=True)

SUPPORTED_CURRENCIES = ["USD", "EUR", "GBP"]
# Sources where the customer pays directly in their chosen currency (paid_amount/
# paid_currency), as opposed to STK/C2B where they always pay in KES.
DIRECT_PAY_SOURCES = ("FLW", "CRYPTO")

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", os.urandom(24))

AT_SMS_URL = (
    "https://api.sandbox.africastalking.com/version1/messaging"
    if AT_USERNAME == "sandbox"
    else "https://api.africastalking.com/version1/messaging"
)


# ── Database ──────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,                 -- STK, C2B, or FLW
            checkout_request_id TEXT,
            merchant_request_id TEXT,
            phone TEXT NOT NULL,
            email TEXT,
            amount_kes REAL,
            target_currency TEXT,
            converted_amount REAL,
            exchange_rate REAL,
            mpesa_receipt TEXT,
            status TEXT NOT NULL DEFAULT 'PENDING', -- PENDING, SUCCESS, FAILED
            result_desc TEXT,
            created_at TEXT NOT NULL,
            completed_at TEXT
        )
    """)
    # Backfill columns added for the card/bank (Flutterwave) payment flow, so
    # existing databases from before that feature keep working.
    existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(transactions)")}
    for col, ddl in [
        ("tx_ref", "TEXT"),
        ("payment_method", "TEXT"),
        ("paid_amount", "REAL"),
        ("paid_currency", "TEXT"),
    ]:
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE transactions ADD COLUMN {col} {ddl}")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS ledger_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_name TEXT,
            qty REAL,
            amount REAL,
            entry_date TEXT,
            image_path TEXT,
            created_at TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()


# ── Helpers ───────────────────────────────────────────────
def normalize_phone(phone):
    """Return phone as 2547XXXXXXXX (Daraja format)."""
    phone = re.sub(r"\D", "", phone or "")
    if phone.startswith("0") and len(phone) == 10:
        phone = "254" + phone[1:]
    elif phone.startswith("7") and len(phone) == 9:
        phone = "254" + phone
    elif phone.startswith("254") and len(phone) == 12:
        pass
    else:
        raise ValueError("Invalid phone number. Use format 07XXXXXXXX or 2547XXXXXXXX.")
    return phone


def to_e164(phone_254):
    return "+" + phone_254


# ── Daraja ────────────────────────────────────────────────
def get_access_token():
    url = f"{DARAJA_BASE_URL}/oauth/v1/generate?grant_type=client_credentials"
    resp = requests.get(url, auth=(DARAJA_CONSUMER_KEY, DARAJA_CONSUMER_SECRET), timeout=30)
    resp.raise_for_status()
    return resp.json()["access_token"]


def initiate_stk_push(phone, amount):
    token = get_access_token()
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    password = base64.b64encode(
        (DARAJA_SHORTCODE + DARAJA_PASSKEY + timestamp).encode()
    ).decode()

    url = f"{DARAJA_BASE_URL}/mpesa/stkpush/v1/processrequest"
    headers = {"Authorization": f"Bearer {token}"}
    payload = {
        "BusinessShortCode": DARAJA_SHORTCODE,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": "CustomerPayBillOnline",
        "Amount": int(float(amount)),
        "PartyA": phone,
        "PartyB": DARAJA_SHORTCODE,
        "PhoneNumber": phone,
        "CallBackURL": f"{CALLBACK_BASE_URL}/callback",
        "AccountReference": "CurrencyConverter",
        "TransactionDesc": "M-PESA currency conversion payment",
    }
    resp = requests.post(url, json=payload, headers=headers, timeout=30)
    resp.raise_for_status()
    return resp.json()


# ── Currency conversion ──────────────────────────────────
def convert(amount, from_currency, to_currency):
    url = f"https://v6.exchangerate-api.com/v6/{EXCHANGE_API_KEY}/pair/{from_currency}/{to_currency}/{amount}"
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if data.get("result") != "success":
        raise RuntimeError(f"Exchange rate lookup failed: {data}")
    return {
        "rate": data["conversion_rate"],
        "converted_amount": data["conversion_result"],
    }


def convert_currency(amount_kes, target_currency):
    return convert(amount_kes, "KES", target_currency)


# ── SMS ───────────────────────────────────────────────────
def send_sms(phone_254, message):
    # Uses urllib directly instead of the africastalking SDK (which wraps `requests`) —
    # `requests`/urllib3 fails TLS against this host in some local environments while
    # stdlib urllib and raw sockets connect fine.
    fields = {"username": AT_USERNAME, "to": to_e164(phone_254), "message": message}
    if AT_SENDER_ID:
        fields["from"] = AT_SENDER_ID
    data = urllib.parse.urlencode(fields).encode()

    req = urllib.request.Request(
        AT_SMS_URL,
        data=data,
        headers={
            "apiKey": AT_API_KEY,
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read())
        recipients = body.get("SMSMessageData", {}).get("Recipients", [])
        if not recipients or recipients[0].get("statusCode") != 101:
            app.logger.error(f"SMS to {phone_254} not accepted: {body}")
    except Exception as e:
        app.logger.error(f"SMS send failed for {phone_254}: {e}")


# ── Flutterwave (cards + bank transfers) ─────────────────
def flw_headers():
    return {"Authorization": f"Bearer {FLW_SECRET_KEY}", "Content-Type": "application/json"}


def initiate_flw_payment(tx_ref, amount, currency, email, name, phone):
    payload = {
        "tx_ref": tx_ref,
        "amount": amount,
        "currency": currency,
        "redirect_url": f"{CALLBACK_BASE_URL}/flw/redirect",
        "customer": {"email": email, "name": name, "phonenumber": phone},
        "customizations": {
            "title": "M-PESA Currency Converter",
            "description": "Card / bank transfer payment",
        },
    }
    resp = requests.post(f"{FLW_BASE_URL}/payments", json=payload, headers=flw_headers(), timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "success":
        raise RuntimeError(f"Flutterwave payment initiation failed: {data}")
    return data["data"]["link"]


def verify_flw_transaction(transaction_id):
    resp = requests.get(
        f"{FLW_BASE_URL}/transactions/{transaction_id}/verify", headers=flw_headers(), timeout=30
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "success":
        raise RuntimeError(f"Flutterwave verify failed: {data}")
    return data["data"]


# ── Crypto (NOWPayments) ──────────────────────────────────
def nowpayments_headers():
    return {"Content-Type": "application/json", "x-api-key": NOWPAYMENTS_API_KEY}


def create_crypto_invoice(tx_ref, amount, currency):
    payload = {
        "price_amount": amount,
        "price_currency": currency.lower(),
        "order_id": tx_ref,
        "order_description": "M-PESA Currency Converter Payment",
        "ipn_callback_url": f"{CALLBACK_BASE_URL}/crypto/webhook",
        "success_url": f"{CALLBACK_BASE_URL}/crypto/redirect?tx_ref={tx_ref}",
        "cancel_url": f"{CALLBACK_BASE_URL}/pay-crypto",
    }
    resp = requests.post(f"{NOWPAYMENTS_BASE_URL}/invoice", json=payload, headers=nowpayments_headers(), timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if "invoice_url" not in data:
        raise RuntimeError(f"NOWPayments invoice creation failed: {data}")
    return data


def verify_nowpayments_signature(raw_body, signature):
    if not NOWPAYMENTS_IPN_SECRET or not signature:
        return False
    try:
        parsed = json.loads(raw_body)
    except ValueError:
        return False
    canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"))
    computed = hmac.new(NOWPAYMENTS_IPN_SECRET.encode(), canonical.encode(), hashlib.sha512).hexdigest()
    return hmac.compare_digest(computed, signature)


# ── PDF invoice ───────────────────────────────────────────
def generate_invoice_pdf(txn):
    pdf = FPDF()
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 18)
    pdf.cell(0, 12, "Payment Invoice", ln=True)

    pdf.set_font("Helvetica", "", 11)
    pdf.set_text_color(90, 90, 90)
    pdf.cell(0, 8, f"Invoice #{txn['id']}", ln=True)
    pdf.cell(0, 8, f"Date: {txn['completed_at'] or txn['created_at']}", ln=True)
    pdf.ln(6)

    pdf.set_text_color(0, 0, 0)
    pdf.set_font("Helvetica", "", 12)
    if txn["source"] in DIRECT_PAY_SOURCES:
        amount_paid_label = f"{txn['paid_amount']:.2f} {txn['paid_currency']}"
    else:
        amount_paid_label = f"KES {txn['amount_kes']:.2f}" if txn["amount_kes"] is not None else "-"
    rate_label = (
        f"1 KES = {txn['exchange_rate']:.6f} {txn['target_currency']}"
        if txn["exchange_rate"] is not None
        else "-"
    )
    rows = [
        ("Phone Number", txn["phone"]),
        ("Payment Method", txn["payment_method"] or txn["source"]),
        ("Amount Paid", amount_paid_label),
        ("Converted Amount", f"{txn['converted_amount']:.2f} {txn['target_currency']}"),
        ("Exchange Rate", rate_label),
        ("Receipt / Reference", txn["mpesa_receipt"] or "-"),
        ("Status", txn["status"]),
    ]
    for label, value in rows:
        pdf.set_font("Helvetica", "B", 12)
        pdf.cell(50, 9, label, border=0)
        pdf.set_font("Helvetica", "", 12)
        pdf.cell(0, 9, str(value), ln=True)

    pdf.ln(10)
    pdf.set_font("Helvetica", "I", 9)
    pdf.set_text_color(130, 130, 130)
    pdf.cell(0, 8, "Thank you for your payment.", ln=True)

    path = os.path.join(INVOICE_DIR, f"invoice_{txn['id']}.pdf")
    pdf.output(path)
    return path


# ── Email ─────────────────────────────────────────────────
def send_email_invoice(to_email, pdf_path, txn):
    msg = MIMEMultipart()
    msg["From"] = EMAIL_USER
    msg["To"] = to_email
    msg["Subject"] = f"Your M-PESA Payment Invoice #{txn['id']}"

    if txn["source"] in DIRECT_PAY_SOURCES:
        paid_label = f"{txn['paid_amount']:.2f} {txn['paid_currency']}"
    else:
        paid_label = f"KES {txn['amount_kes']:.2f}"
    body = (
        f"Hi,\n\nThanks for your payment of {paid_label} "
        f"(≈ {txn['converted_amount']:.2f} {txn['target_currency']}).\n"
        f"Receipt / Reference: {txn['mpesa_receipt']}\n\n"
        f"Your invoice is attached.\n"
    )
    msg.attach(MIMEText(body, "plain"))

    with open(pdf_path, "rb") as f:
        part = MIMEApplication(f.read(), _subtype="pdf")
        part.add_header("Content-Disposition", "attachment", filename=os.path.basename(pdf_path))
        msg.attach(part)

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(EMAIL_USER, EMAIL_PASS)
            server.send_message(msg)
    except Exception as e:
        app.logger.error(f"Email send failed for {to_email}: {e}")


# ── Shared post-success pipeline ────────────────────────────
def notify_customer(txn_id):
    """Send SMS + email invoice for a fully-finalized SUCCESS transaction."""
    conn = get_db()
    txn = conn.execute("SELECT * FROM transactions WHERE id = ?", (txn_id,)).fetchone()
    conn.close()

    if txn is None or txn["converted_amount"] is None:
        return

    if txn["source"] in DIRECT_PAY_SOURCES:
        paid_label = f"{txn['paid_amount']:.2f} {txn['paid_currency']}"
    else:
        paid_label = f"KES {txn['amount_kes']:.2f}"

    sms_text = (
        f"You paid {paid_label}. You received "
        f"{txn['converted_amount']:.2f} {txn['target_currency']}. "
        f"Ref: {txn['mpesa_receipt']}"
    )
    if txn["phone"]:
        send_sms(txn["phone"], sms_text)

    if txn["email"]:
        pdf_path = generate_invoice_pdf(txn)
        send_email_invoice(txn["email"], pdf_path, txn)


def process_successful_payment(txn_id):
    """M-PESA (STK/C2B) flow: convert KES -> target currency, then notify."""
    conn = get_db()
    txn = conn.execute("SELECT * FROM transactions WHERE id = ?", (txn_id,)).fetchone()

    try:
        conv = convert_currency(txn["amount_kes"], txn["target_currency"])
    except Exception as e:
        app.logger.error(f"Currency conversion failed for txn {txn_id}: {e}")
        conn.close()
        return

    conn.execute(
        "UPDATE transactions SET converted_amount = ?, exchange_rate = ? WHERE id = ?",
        (conv["converted_amount"], conv["rate"], txn_id),
    )
    conn.commit()
    conn.close()

    notify_customer(txn_id)


def finalize_flw_transaction(tx_ref, provider_transaction_id):
    """Card/bank (Flutterwave) flow: verify with Flutterwave, compute the KES
    equivalent for the dashboard, then notify. Idempotent — safe to call from
    both the redirect handler and the webhook for the same payment."""
    conn = get_db()
    txn = conn.execute("SELECT * FROM transactions WHERE tx_ref = ?", (tx_ref,)).fetchone()
    if txn is None:
        conn.close()
        return
    if txn["status"] == "SUCCESS":
        conn.close()
        return

    try:
        verified = verify_flw_transaction(provider_transaction_id)
    except Exception as e:
        app.logger.error(f"Flutterwave verify failed for {tx_ref}: {e}")
        conn.close()
        return

    now = datetime.now().isoformat(timespec="seconds")
    ok = (
        verified.get("status") == "successful"
        and verified.get("tx_ref") == tx_ref
        and verified.get("currency") == txn["paid_currency"]
        and float(verified.get("amount", 0)) >= float(txn["paid_amount"]) - 0.01
    )

    if not ok:
        conn.execute(
            "UPDATE transactions SET status = 'FAILED', result_desc = ?, completed_at = ? WHERE id = ?",
            (f"Verification failed (status={verified.get('status')})", now, txn["id"]),
        )
        conn.commit()
        conn.close()
        return

    exchange_rate = None
    kes_amount = None
    try:
        rate_info = convert(1, "KES", txn["paid_currency"])
        exchange_rate = rate_info["rate"]
        kes_amount = txn["paid_amount"] / exchange_rate
    except Exception as e:
        app.logger.error(f"KES-equivalent conversion failed for txn {txn['id']}: {e}")

    conn.execute(
        """UPDATE transactions
           SET status = 'SUCCESS', result_desc = ?, payment_method = ?, mpesa_receipt = ?,
               amount_kes = ?, converted_amount = ?, exchange_rate = ?, completed_at = ?
           WHERE id = ?""",
        (
            "Flutterwave payment successful",
            verified.get("payment_type"),
            verified.get("flw_ref") or str(provider_transaction_id),
            kes_amount,
            txn["paid_amount"],
            exchange_rate,
            now,
            txn["id"],
        ),
    )
    conn.commit()
    conn.close()

    notify_customer(txn["id"])


CRYPTO_SUCCESS_STATUSES = ("finished", "confirmed")
CRYPTO_FAILURE_STATUSES = ("failed", "expired", "refunded")

def finalize_crypto_transaction(tx_ref, payment_status, payload):
    """NOWPayments flow: called from the IPN webhook on each status update.
    Confirmation is purely event-driven — there's no synchronous verify step,
    since blockchain confirmation is async. Ignores intermediate statuses
    (waiting/confirming/sending/partially_paid) and waits for a terminal one."""
    conn = get_db()
    txn = conn.execute("SELECT * FROM transactions WHERE tx_ref = ?", (tx_ref,)).fetchone()
    if txn is None:
        conn.close()
        return
    if txn["status"] == "SUCCESS":
        conn.close()
        return

    now = datetime.now().isoformat(timespec="seconds")

    if payment_status in CRYPTO_FAILURE_STATUSES:
        conn.execute(
            "UPDATE transactions SET status = 'FAILED', result_desc = ?, completed_at = ? WHERE id = ?",
            (f"Crypto payment {payment_status}", now, txn["id"]),
        )
        conn.commit()
        conn.close()
        return

    if payment_status not in CRYPTO_SUCCESS_STATUSES:
        conn.close()
        return

    network = payload.get("pay_currency")
    tx_hash = payload.get("payin_hash") or payload.get("payment_id")

    exchange_rate = None
    kes_amount = None
    try:
        rate_info = convert(1, "KES", txn["paid_currency"])
        exchange_rate = rate_info["rate"]
        kes_amount = txn["paid_amount"] / exchange_rate
    except Exception as e:
        app.logger.error(f"KES-equivalent conversion failed for txn {txn['id']}: {e}")

    conn.execute(
        """UPDATE transactions
           SET status = 'SUCCESS', result_desc = ?, payment_method = ?, mpesa_receipt = ?,
               amount_kes = ?, converted_amount = ?, exchange_rate = ?, completed_at = ?
           WHERE id = ?""",
        (
            "Crypto payment confirmed",
            (network or "crypto").upper(),
            str(tx_hash) if tx_hash else (txn["merchant_request_id"] or tx_ref),
            kes_amount,
            txn["paid_amount"],
            exchange_rate,
            now,
            txn["id"],
        ),
    )
    conn.commit()
    conn.close()

    notify_customer(txn["id"])


# ── Auth (protects the dashboard) ────────────────────────
def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("is_admin"):
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if username == ADMIN_USERNAME and check_password_hash(ADMIN_PASSWORD_HASH, password):
            session["is_admin"] = True
            return redirect(request.args.get("next") or url_for("dashboard"))
        flash("Invalid username or password.")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("is_admin", None)
    return redirect(url_for("index"))


# ── Routes ────────────────────────────────────────────────
@app.route("/")
def index():
    return render_template("index.html", currencies=SUPPORTED_CURRENCIES)


def create_stk_transaction(phone, amount, currency="USD", email=None):
    """Shared by the /stkpush form route and the AI agent's stk_push tool.
    Raises ValueError on rejection, otherwise returns the checkout_request_id."""
    if amount <= 0:
        raise ValueError("Amount must be greater than zero.")

    result = initiate_stk_push(phone, amount)
    if str(result.get("ResponseCode")) != "0":
        raise ValueError(result.get("ResponseDescription", "STK push was rejected."))

    conn = get_db()
    conn.execute(
        """INSERT INTO transactions
           (source, checkout_request_id, merchant_request_id, phone, email,
            amount_kes, target_currency, status, created_at)
           VALUES ('STK', ?, ?, ?, ?, ?, ?, 'PENDING', ?)""",
        (
            result["CheckoutRequestID"],
            result["MerchantRequestID"],
            phone,
            email,
            amount,
            currency,
            datetime.now().isoformat(timespec="seconds"),
        ),
    )
    conn.commit()
    conn.close()
    return result["CheckoutRequestID"]


@app.route("/stkpush", methods=["POST"])
def stkpush():
    phone_raw = request.form.get("phone", "")
    email = request.form.get("email", "").strip() or None
    amount = request.form.get("amount", "")
    currency = request.form.get("currency", "USD")

    if currency not in SUPPORTED_CURRENCIES:
        flash("Unsupported currency selected.")
        return redirect(url_for("index"))

    try:
        phone = normalize_phone(phone_raw)
        amount = float(amount)
    except ValueError as e:
        flash(str(e))
        return redirect(url_for("index"))

    try:
        checkout_request_id = create_stk_transaction(phone, amount, currency, email)
    except Exception as e:
        flash(f"Failed to initiate payment: {e}")
        return redirect(url_for("index"))

    return redirect(url_for("waiting", checkout_request_id=checkout_request_id))


@app.route("/waiting/<checkout_request_id>")
def waiting(checkout_request_id):
    return render_template("waiting.html", checkout_request_id=checkout_request_id)


@app.route("/status/<checkout_request_id>")
def status(checkout_request_id):
    conn = get_db()
    txn = conn.execute(
        "SELECT * FROM transactions WHERE checkout_request_id = ?", (checkout_request_id,)
    ).fetchone()
    conn.close()
    if not txn:
        return jsonify({"status": "NOT_FOUND"}), 404
    return jsonify({
        "status": txn["status"],
        "result_desc": txn["result_desc"],
        "converted_amount": txn["converted_amount"],
        "target_currency": txn["target_currency"],
        "mpesa_receipt": txn["mpesa_receipt"],
    })


@app.route("/callback", methods=["POST"])
def daraja_callback():
    data = request.get_json(force=True, silent=True) or {}
    stk_callback = data.get("Body", {}).get("stkCallback", {})
    checkout_request_id = stk_callback.get("CheckoutRequestID")
    result_code = stk_callback.get("ResultCode")
    result_desc = stk_callback.get("ResultDesc", "")

    conn = get_db()
    txn = conn.execute(
        "SELECT * FROM transactions WHERE checkout_request_id = ?", (checkout_request_id,)
    ).fetchone()

    if txn is None:
        conn.close()
        return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})

    now = datetime.now().isoformat(timespec="seconds")

    if result_code == 0:
        items = stk_callback.get("CallbackMetadata", {}).get("Item", [])
        details = {item["Name"]: item.get("Value") for item in items}
        conn.execute(
            """UPDATE transactions
               SET status = 'SUCCESS', result_desc = ?, mpesa_receipt = ?,
                   amount_kes = ?, completed_at = ?
               WHERE id = ?""",
            (
                result_desc,
                details.get("MpesaReceiptNumber"),
                details.get("Amount", txn["amount_kes"]),
                now,
                txn["id"],
            ),
        )
        conn.commit()
        conn.close()
        process_successful_payment(txn["id"])
    else:
        conn.execute(
            "UPDATE transactions SET status = 'FAILED', result_desc = ?, completed_at = ? WHERE id = ?",
            (result_desc, now, txn["id"]),
        )
        conn.commit()
        conn.close()

    return jsonify({"ResultCode": 0, "ResultDesc": "Callback received successfully"})


@app.route("/c2b_validation", methods=["POST"])
def c2b_validation():
    # Auto-accept all validation requests (customize with business rules if needed)
    return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})


@app.route("/c2b_callback", methods=["POST"])
def c2b_callback():
    data = request.get_json(force=True, silent=True) or {}

    phone = data.get("MSISDN", "")
    amount = data.get("TransAmount")
    trans_id = data.get("TransID")

    try:
        phone = normalize_phone(phone)
        amount = float(amount)
    except (ValueError, TypeError) as e:
        app.logger.error(f"C2B callback with bad data: {e} | payload={data}")
        return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})

    conn = get_db()
    cur = conn.execute(
        """INSERT INTO transactions
           (source, phone, amount_kes, target_currency, mpesa_receipt,
            status, result_desc, created_at, completed_at)
           VALUES ('C2B', ?, ?, 'USD', ?, 'SUCCESS', 'C2B payment received', ?, ?)""",
        (phone, amount, trans_id, datetime.now().isoformat(timespec="seconds"),
         datetime.now().isoformat(timespec="seconds")),
    )
    txn_id = cur.lastrowid
    conn.commit()
    conn.close()

    process_successful_payment(txn_id)

    return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})


@app.route("/pay-card")
def pay_card():
    return render_template("pay_card.html", currencies=FLW_CURRENCIES)


@app.route("/flw/initiate", methods=["POST"])
def flw_initiate():
    phone_raw = request.form.get("phone", "")
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip()
    amount = request.form.get("amount", "")
    currency = request.form.get("currency", "USD")

    if currency not in FLW_CURRENCIES:
        flash("Unsupported currency selected.")
        return redirect(url_for("pay_card"))
    if not email or not name:
        flash("Name and email are required.")
        return redirect(url_for("pay_card"))

    try:
        phone = normalize_phone(phone_raw)
        amount = float(amount)
        if amount <= 0:
            raise ValueError("Amount must be greater than zero.")
    except ValueError as e:
        flash(str(e))
        return redirect(url_for("pay_card"))

    tx_ref = f"txn-{uuid.uuid4().hex[:16]}"

    try:
        link = initiate_flw_payment(tx_ref, amount, currency, email, name, phone)
    except Exception as e:
        flash(f"Failed to initiate payment: {e}")
        return redirect(url_for("pay_card"))

    conn = get_db()
    conn.execute(
        """INSERT INTO transactions
           (source, tx_ref, phone, email, target_currency, converted_amount,
            paid_amount, paid_currency, status, created_at)
           VALUES ('FLW', ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)""",
        (tx_ref, phone, email, currency, amount, amount, currency,
         datetime.now().isoformat(timespec="seconds")),
    )
    conn.commit()
    conn.close()

    return redirect(link)


@app.route("/flw/redirect")
def flw_redirect():
    tx_ref = request.args.get("tx_ref")
    transaction_id = request.args.get("transaction_id")
    status_param = request.args.get("status")

    if not tx_ref or not transaction_id:
        flash("Invalid payment redirect.")
        return redirect(url_for("pay_card"))

    if status_param == "successful":
        finalize_flw_transaction(tx_ref, transaction_id)

    conn = get_db()
    txn = conn.execute("SELECT * FROM transactions WHERE tx_ref = ?", (tx_ref,)).fetchone()
    conn.close()

    if txn is None:
        flash("Transaction not found.")
        return redirect(url_for("pay_card"))

    if txn["status"] == "PENDING":
        conn = get_db()
        conn.execute(
            "UPDATE transactions SET status = 'FAILED', result_desc = ?, completed_at = ? WHERE id = ?",
            (f"Payment not completed (status={status_param})", datetime.now().isoformat(timespec="seconds"), txn["id"]),
        )
        conn.commit()
        txn = conn.execute("SELECT * FROM transactions WHERE tx_ref = ?", (tx_ref,)).fetchone()
        conn.close()

    return render_template("flw_result.html", txn=txn)


@app.route("/flw/webhook", methods=["POST"])
def flw_webhook():
    if FLW_WEBHOOK_SECRET_HASH and request.headers.get("verif-hash") != FLW_WEBHOOK_SECRET_HASH:
        return jsonify({"status": "ignored"}), 401

    data = request.get_json(force=True, silent=True) or {}
    payload = data.get("data", {})
    tx_ref = payload.get("tx_ref")
    transaction_id = payload.get("id")
    tx_status = payload.get("status")

    if tx_ref and transaction_id and tx_status == "successful":
        finalize_flw_transaction(tx_ref, transaction_id)

    return jsonify({"status": "received"})


@app.route("/pay-crypto")
def pay_crypto():
    return render_template("pay_crypto.html", currencies=CRYPTO_CURRENCIES)


@app.route("/crypto/initiate", methods=["POST"])
def crypto_initiate():
    phone_raw = request.form.get("phone", "")
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip()
    amount = request.form.get("amount", "")
    currency = request.form.get("currency", "USD")

    if currency not in CRYPTO_CURRENCIES:
        flash("Unsupported currency selected.")
        return redirect(url_for("pay_crypto"))
    if not email or not name:
        flash("Name and email are required.")
        return redirect(url_for("pay_crypto"))

    try:
        phone = normalize_phone(phone_raw)
        amount = float(amount)
        if amount <= 0:
            raise ValueError("Amount must be greater than zero.")
    except ValueError as e:
        flash(str(e))
        return redirect(url_for("pay_crypto"))

    tx_ref = f"crypto-{uuid.uuid4().hex[:16]}"

    try:
        invoice = create_crypto_invoice(tx_ref, amount, currency)
    except Exception as e:
        flash(f"Failed to initiate crypto payment: {e}")
        return redirect(url_for("pay_crypto"))

    conn = get_db()
    conn.execute(
        """INSERT INTO transactions
           (source, tx_ref, merchant_request_id, phone, email, target_currency,
            converted_amount, paid_amount, paid_currency, status, created_at)
           VALUES ('CRYPTO', ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)""",
        (tx_ref, str(invoice.get("id", "")), phone, email, currency, amount, amount, currency,
         datetime.now().isoformat(timespec="seconds")),
    )
    conn.commit()
    conn.close()

    return redirect(invoice["invoice_url"])


@app.route("/crypto/redirect")
def crypto_redirect():
    tx_ref = request.args.get("tx_ref")
    if not tx_ref:
        flash("Invalid payment redirect.")
        return redirect(url_for("pay_crypto"))

    conn = get_db()
    txn = conn.execute("SELECT * FROM transactions WHERE tx_ref = ?", (tx_ref,)).fetchone()
    conn.close()
    if txn is None:
        flash("Transaction not found.")
        return redirect(url_for("pay_crypto"))

    return render_template("crypto_waiting.html", tx_ref=tx_ref)


@app.route("/crypto/status/<tx_ref>")
def crypto_status(tx_ref):
    conn = get_db()
    txn = conn.execute("SELECT * FROM transactions WHERE tx_ref = ?", (tx_ref,)).fetchone()
    conn.close()
    if not txn:
        return jsonify({"status": "NOT_FOUND"}), 404
    return jsonify({
        "status": txn["status"],
        "result_desc": txn["result_desc"],
        "converted_amount": txn["converted_amount"],
        "target_currency": txn["target_currency"],
        "payment_method": txn["payment_method"],
        "mpesa_receipt": txn["mpesa_receipt"],
    })


@app.route("/crypto/webhook", methods=["POST"])
def crypto_webhook():
    raw_body = request.get_data()
    signature = request.headers.get("x-nowpayments-sig", "")

    if not verify_nowpayments_signature(raw_body, signature):
        return jsonify({"error": "invalid signature"}), 401

    payload = request.get_json(silent=True) or {}
    tx_ref = payload.get("order_id")
    payment_status = payload.get("payment_status")

    if tx_ref and payment_status:
        finalize_crypto_transaction(tx_ref, payment_status, payload)

    return jsonify({"status": "received"})


@app.route("/generate_invoice/<int:txn_id>", methods=["POST"])
@login_required
def generate_invoice(txn_id):
    conn = get_db()
    txn = conn.execute("SELECT * FROM transactions WHERE id = ?", (txn_id,)).fetchone()
    conn.close()

    if txn is None or txn["status"] != "SUCCESS":
        flash("Transaction not found or not successful yet.")
        return redirect(url_for("dashboard"))

    pdf_path = generate_invoice_pdf(txn)
    if txn["email"]:
        send_email_invoice(txn["email"], pdf_path, txn)
        flash(f"Invoice resent to {txn['email']}.")
    else:
        flash("Invoice regenerated (no email on file to send to).")
    return redirect(url_for("dashboard"))


def send_ledger_summary_email(to_email, extracted, image_path):
    msg = MIMEMultipart()
    msg["From"] = EMAIL_USER
    msg["To"] = to_email
    msg["Subject"] = "Your scanned sales ledger"

    lines = [
        f"- {i.get('name')}: qty {i.get('qty')}, KES {i.get('amount')}"
        for i in extracted.get("items", [])
    ]
    body = "Here's what I read from your ledger photo:\n\n" + "\n".join(lines)
    if extracted.get("total") is not None:
        body += f"\n\nTotal: KES {extracted['total']}"
    msg.attach(MIMEText(body, "plain"))

    with open(image_path, "rb") as f:
        subtype = os.path.splitext(image_path)[1].lstrip(".") or "jpeg"
        part = MIMEApplication(f.read(), _subtype=subtype)
        part.add_header("Content-Disposition", "attachment", filename=os.path.basename(image_path))
        msg.attach(part)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(EMAIL_USER, EMAIL_PASS)
        server.send_message(msg)


def send_plain_email(to_email, subject, body):
    msg = MIMEMultipart()
    msg["From"] = EMAIL_USER
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(EMAIL_USER, EMAIL_PASS)
        server.send_message(msg)


def execute_agent_action(action):
    """Dispatch a structured action (from agent.interpret_command) to a real
    app function, and return a dict always containing at least 'reply'."""
    kind = action.get("action")

    if kind == "stk_push":
        try:
            phone = normalize_phone(str(action.get("phone", "")))
            amount = float(action.get("amount"))
            if amount > AGENT_MAX_STK_AMOUNT_KES:
                return {
                    "reply": (
                        f"That's KES {amount:.0f} - more than the agent's KES "
                        f"{AGENT_MAX_STK_AMOUNT_KES:.0f} limit per request. Please use the "
                        "dashboard directly for larger payments."
                    ),
                    "action": "error",
                }
            checkout_request_id = create_stk_transaction(phone, amount, "USD")
            return {
                "reply": action.get("reply") or f"Sending a payment request of KES {amount:.0f} to {phone}.",
                "action": "stk_push",
                "checkout_request_id": checkout_request_id,
            }
        except Exception as e:
            return {"reply": f"Sorry, I couldn't send that payment request: {e}", "action": "error"}

    if kind == "get_earnings":
        # Always report the real computed numbers - the model's own "reply" is
        # written before these figures are known, so it can only guess at them.
        summary = get_earnings_summary()
        reply = (
            f"Today you've made KES {summary['today_earnings']:.2f}. "
            f"This week: KES {summary['weekly_earnings']:.2f}. Total: KES {summary['total_earnings']:.2f}."
        )
        return {"reply": reply, "action": "get_earnings", "summary": summary}

    if kind == "send_invoice":
        email = (action.get("email") or "").strip()
        if not email or "@" not in email:
            return {"reply": "I need a valid email address to send the invoice to.", "action": "error"}
        try:
            conn = get_db()
            phone = action.get("phone")
            if phone:
                phone_norm = normalize_phone(str(phone))
                txn = conn.execute(
                    "SELECT * FROM transactions WHERE phone = ? AND status = 'SUCCESS' ORDER BY id DESC LIMIT 1",
                    (phone_norm,),
                ).fetchone()
            else:
                txn = conn.execute(
                    "SELECT * FROM transactions WHERE status = 'SUCCESS' ORDER BY id DESC LIMIT 1"
                ).fetchone()
            conn.close()
            if txn is None:
                return {"reply": "I couldn't find a matching successful payment to invoice.", "action": "error"}
            pdf_path = generate_invoice_pdf(txn)
            send_email_invoice(email, pdf_path, txn)
            return {
                "reply": action.get("reply") or f"Invoice for transaction #{txn['id']} sent to {email}.",
                "action": "send_invoice",
            }
        except Exception as e:
            return {"reply": f"Sorry, I couldn't send that invoice: {e}", "action": "error"}

    if kind == "send_email":
        to = (action.get("to") or "").strip()
        if not to or "@" not in to:
            return {"reply": "I need a valid email address to send that.", "action": "error"}
        try:
            subject = action.get("subject") or "Message from your shop"
            body = action.get("body") or ""
            send_plain_email(to, subject, body)
            return {"reply": action.get("reply") or f"Email sent to {to}.", "action": "send_email"}
        except Exception as e:
            return {"reply": f"Sorry, I couldn't send that email: {e}", "action": "error"}

    return {"reply": action.get("reply") or "Sorry, I didn't understand that.", "action": "none"}


_voices_cache = {"data": None, "fetched_at": 0}
VOICES_CACHE_TTL_SECONDS = 3600


def get_cached_voices():
    """The /agent page used to fetch the full ElevenLabs voice list on every
    load, which meant a blocking external API call before the page could
    render at all. Voices change rarely, so cache them for an hour."""
    now = time.time()
    if _voices_cache["data"] is None or (now - _voices_cache["fetched_at"]) > VOICES_CACHE_TTL_SECONDS:
        try:
            _voices_cache["data"] = agent.list_voices(ELEVENLABS_API_KEY)
            _voices_cache["fetched_at"] = now
        except Exception as e:
            app.logger.error(f"Failed to list ElevenLabs voices: {e}")
            if _voices_cache["data"] is None:
                _voices_cache["data"] = []
    return _voices_cache["data"]


@app.route("/agent")
@login_required
def agent_page():
    return render_template("agent.html", voices=get_cached_voices(), default_voice_id=DEFAULT_VOICE_ID)


@app.route("/agent/message", methods=["POST"])
@login_required
def agent_message():
    body = request.get_json(silent=True) or {}
    text = body.get("text", "").strip()
    voice_id = body.get("voice_id") or DEFAULT_VOICE_ID
    if not text:
        return jsonify({"reply": "Say something first."}), 400

    try:
        parsed_action = agent.interpret_command(GEMINI_API_KEY, GEMINI_MODEL, text)
    except Exception as e:
        app.logger.error(f"Agent interpret failed: {e}")
        return jsonify({"reply": "Sorry, I had trouble understanding that. Try again?"})

    result = execute_agent_action(parsed_action)

    try:
        audio_reply = agent.text_to_speech(ELEVENLABS_API_KEY, voice_id, result["reply"])
        result["audio_b64"] = base64.b64encode(audio_reply).decode()
    except Exception as e:
        app.logger.error(f"Text-to-speech failed: {e}")

    return jsonify(result)


@app.route("/agent/voice", methods=["POST"])
@login_required
def agent_voice():
    audio_file = request.files.get("audio")
    voice_id = request.form.get("voice_id") or DEFAULT_VOICE_ID
    if not audio_file:
        return jsonify({"reply": "No audio received."}), 400

    audio_bytes = audio_file.read()
    try:
        heard_text = agent.speech_to_text(ELEVENLABS_API_KEY, audio_bytes, filename=audio_file.filename or "audio.webm")
    except Exception as e:
        app.logger.error(f"Speech-to-text failed: {e}")
        return jsonify({"reply": "Sorry, I couldn't hear that clearly."})

    try:
        parsed_action = agent.interpret_command(GEMINI_API_KEY, GEMINI_MODEL, heard_text)
    except Exception as e:
        app.logger.error(f"Agent interpret failed: {e}")
        parsed_action = {"action": "none", "reply": "Sorry, I had trouble understanding that."}

    result = execute_agent_action(parsed_action)
    result["heard"] = heard_text

    try:
        audio_reply = agent.text_to_speech(ELEVENLABS_API_KEY, voice_id, result["reply"])
        result["audio_b64"] = base64.b64encode(audio_reply).decode()
    except Exception as e:
        app.logger.error(f"Text-to-speech failed: {e}")

    return jsonify(result)


@app.route("/agent/scan-ledger", methods=["POST"])
@login_required
def agent_scan_ledger():
    image_file = request.files.get("image")
    if not image_file:
        return jsonify({"error": "No image received."}), 400

    image_bytes = image_file.read()
    mime_type = image_file.mimetype or "image/jpeg"
    ext = os.path.splitext(image_file.filename or "ledger.jpg")[1] or ".jpg"
    filename = f"ledger_{uuid.uuid4().hex[:12]}{ext}"
    path = os.path.join(LEDGER_DIR, filename)
    with open(path, "wb") as f:
        f.write(image_bytes)

    try:
        extracted = agent.extract_ledger(GEMINI_API_KEY, GEMINI_MODEL, image_bytes, mime_type)
    except Exception as e:
        app.logger.error(f"Ledger extraction failed: {e}")
        return jsonify({"error": f"Couldn't read that photo: {e}"})

    items = extracted.get("items") or []
    conn = get_db()
    for item in items:
        conn.execute(
            """INSERT INTO ledger_entries (item_name, qty, amount, entry_date, image_path, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                item.get("name"),
                item.get("qty"),
                item.get("amount"),
                extracted.get("date"),
                filename,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
    conn.commit()
    conn.close()

    try:
        send_ledger_summary_email(EMAIL_USER, extracted, path)
    except Exception as e:
        app.logger.error(f"Ledger summary email failed: {e}")

    return jsonify(extracted)


def get_earnings_summary():
    """Shared by the /dashboard route and the AI agent's get_earnings tool."""
    conn = get_db()

    today = datetime.now().date().isoformat()
    week_ago = (datetime.now() - timedelta(days=7)).isoformat(timespec="seconds")

    today_earnings = conn.execute(
        "SELECT COALESCE(SUM(amount_kes), 0) AS total FROM transactions "
        "WHERE status = 'SUCCESS' AND date(completed_at) = ?",
        (today,),
    ).fetchone()["total"]

    weekly_earnings = conn.execute(
        "SELECT COALESCE(SUM(amount_kes), 0) AS total FROM transactions "
        "WHERE status = 'SUCCESS' AND completed_at >= ?",
        (week_ago,),
    ).fetchone()["total"]

    total_earnings = conn.execute(
        "SELECT COALESCE(SUM(amount_kes), 0) AS total FROM transactions WHERE status = 'SUCCESS'"
    ).fetchone()["total"]

    total_count = conn.execute(
        "SELECT COUNT(*) AS n FROM transactions WHERE status = 'SUCCESS'"
    ).fetchone()["n"]

    conn.close()
    return {
        "today_earnings": today_earnings,
        "weekly_earnings": weekly_earnings,
        "total_earnings": total_earnings,
        "total_count": total_count,
    }


@app.route("/ledger_photos/<path:filename>")
@login_required
def ledger_photo(filename):
    return send_from_directory(LEDGER_DIR, filename)


@app.route("/dashboard")
@login_required
def dashboard():
    summary = get_earnings_summary()

    conn = get_db()
    recent = conn.execute(
        "SELECT * FROM transactions ORDER BY id DESC LIMIT 25"
    ).fetchall()
    ledger_entries = conn.execute(
        "SELECT * FROM ledger_entries ORDER BY id DESC LIMIT 25"
    ).fetchall()
    conn.close()

    return render_template(
        "dashboard.html",
        today_earnings=summary["today_earnings"],
        weekly_earnings=summary["weekly_earnings"],
        total_earnings=summary["total_earnings"],
        total_count=summary["total_count"],
        transactions=recent,
        ledger_entries=ledger_entries,
    )


if __name__ == "__main__":
    init_db()
    app.run(port=5000, debug=True)




from flask import render_template

@app.route("/")
def home():
    return render_template("index.html")