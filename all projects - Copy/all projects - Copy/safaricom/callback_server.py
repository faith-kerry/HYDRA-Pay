"""
Daraja Callback Receiver
-------------------------
A tiny local server that listens for Safaricom's STK Push callback
and prints the transaction result in a readable format.

Requirements:
  pip install flask

Usage:
  1. Run this script:  python callback_server.py
     (it starts a server on http://localhost:5000)

  2. In a SEPARATE terminal, run ngrok to expose it publicly:
     ngrok http 5000

  3. Ngrok will print a public URL like:
     https://abcd-1234.ngrok-free.app

  4. Use  https://abcd-1234.ngrok-free.app/callback  as your CallBackURL
     in daraja_stk_push.py

  5. Run daraja_stk_push.py as usual — when the transaction completes,
     the result will print here automatically.
"""

from flask import Flask, request, jsonify

app = Flask(__name__)


@app.route("/callback", methods=["POST"])
def mpesa_callback():
    data = request.get_json()
    print("\n" + "=" * 50)
    print("CALLBACK RECEIVED")
    print("=" * 50)

    try:
        stk_callback = data["Body"]["stkCallback"]
        result_code = stk_callback["ResultCode"]
        result_desc = stk_callback["ResultDesc"]

        print(f"Result Code: {result_code}")
        print(f"Result Desc: {result_desc}")

        if result_code == 0:
            # Successful payment — extract metadata
            items = stk_callback["CallbackMetadata"]["Item"]
            details = {item["Name"]: item.get("Value") for item in items}

            print("\n✅ PAYMENT SUCCESSFUL")
            print(f"  Amount:          Ksh {details.get('Amount')}")
            print(f"  Receipt Number:  {details.get('MpesaReceiptNumber')}")
            print(f"  Transaction Date:{details.get('TransactionDate')}")
            print(f"  Phone Number:    {details.get('PhoneNumber')}")
        else:
            print(f"\n❌ PAYMENT FAILED OR CANCELLED: {result_desc}")

    except (KeyError, TypeError) as e:
        print("Could not parse expected fields. Raw payload:")
        print(data)

    print("=" * 50 + "\n")

    # Safaricom expects a JSON acknowledgment response
    return jsonify({"ResultCode": 0, "ResultDesc": "Callback received successfully"})


if __name__ == "__main__":
    print("Callback server starting on http://localhost:5000")
    print("Waiting for Daraja callbacks at /callback ...\n")
    app.run(port=5000)
