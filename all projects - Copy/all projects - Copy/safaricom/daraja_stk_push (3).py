"""
Daraja API - M-PESA Express (STK Push) Sandbox Test Script
Now asks for phone number and amount
"""

import base64
import requests
from datetime import datetime

# ── Your credentials ───────────────
CONSUMER_KEY = "i4dI6P7fy67nyxpjg82RoQqHCmsK0koGZbjnWAedaqqZM55T"
CONSUMER_SECRET = "5e9HEZuISRkdAjkXlAsm4Km82UjZAfgo3MzhbAg9VXqAbI0MOE36U1bHl8SiGEAb"

# ── Sandbox constants ─────────
BUSINESS_SHORT_CODE = "174379"
PASSKEY = "bfb279f9aa9bdbcf158e97dd71a467cd2e0c893059b10f78e6b72ada1ed2c919"

BASE_URL = "https://sandbox.safaricom.co.ke"
# YOUR NGROK URL
CALLBACK_URL = "https://extenuate-scant-labored.ngrok-free.app/callback"

def get_access_token():
    url = f"{BASE_URL}/oauth/v1/generate?grant_type=client_credentials"
    response = requests.get(url, auth=(CONSUMER_KEY, CONSUMER_SECRET))
    response.raise_for_status()
    return response.json()["access_token"]

def stk_push(access_token, phone_number, amount):
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    password = base64.b64encode(
        (BUSINESS_SHORT_CODE + PASSKEY + timestamp).encode()
    ).decode()

    url = f"{BASE_URL}/mpesa/stkpush/v1/processrequest"
    headers = {"Authorization": f"Bearer {access_token}"}
    payload = {
        "BusinessShortCode": BUSINESS_SHORT_CODE,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": "CustomerPayBillOnline",
        "Amount": amount,
        "PartyA": phone_number,
        "PartyB": BUSINESS_SHORT_CODE,
        "PhoneNumber": phone_number,
        "CallBackURL": CALLBACK_URL,
        "AccountReference": "TestPayment",
        "TransactionDesc": "Sandbox test payment",
    }

    response = requests.post(url, json=payload, headers=headers)
    print("\nStatus code:", response.status_code)
    print("Response:", response.json())
    return response.json()

if __name__ == "__main__":
    print("=== Daraja STK Push Test ===\n")
    
    # Ask user for input
    phone = input("Enter phone number with 254 format e.g 2547XXXXXXXX: ")
    amount = input("Enter amount to send e.g 1: ")

    print("\nFetching access token...")
    token = get_access_token()
    print("Access token acquired.")

    print(f"\nSending STK Push of KES {amount} to {phone}...")
    stk_push(token, phone, amount)
    
    print("\nCheck your phone for M-PESA prompt. Then check the callback_server window for the result.")