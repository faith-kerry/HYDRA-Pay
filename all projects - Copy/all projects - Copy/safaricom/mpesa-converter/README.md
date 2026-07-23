# M-PESA Currency Converter + AI Agent

A Flask app that accepts payments via M-PESA, card/bank, and crypto, converts
them to the customer's chosen currency, sends SMS + email invoices, and gives
the shop owner a voice/text AI agent (built on Gemma) that can check earnings,
send payments, email invoices, and read handwritten sales ledgers from a photo.

Built for the Kaggle "Build with Gemma" competition (Fintech + Multimodal niches).

## Features

- **M-PESA (Daraja)** - STK Push (customer pays via prompt on their phone) and
  C2B (manual Paybill payments) as backup
- **Cards & bank transfers** - via Flutterwave, hosted checkout
- **Crypto** - via NOWPayments, hosted checkout, any coin they support
- **Currency conversion** - KES <-> USD/EUR/GBP, displayed to the customer
- **SMS receipts** - via Africa's Talking
- **Email invoices** - PDF generated with fpdf2, emailed via Gmail SMTP
- **Earnings dashboard** - today/week/total, unified across all payment
  sources, password-protected
- **AI agent** (`/agent`) - text or voice chat (English/Swahili), can:
  - Check earnings and answer in plain language
  - Trigger a real STK push payment request ("pay 0740445180 50 for sukuma")
  - Resend/send an invoice by email for a past payment
  - Send a plain email on the shop owner's behalf
  - All voices from ElevenLabs are selectable; speech-to-text and
    text-to-speech both go through ElevenLabs
- **Ledger photo scanning** - snap a photo of a handwritten sales page,
  Gemma's vision reads it, logs each item to the dashboard, and emails a
  summary with the photo attached

## Tech stack

- **Backend**: Python + Flask, SQLite
- **Payments**: Safaricom Daraja, Flutterwave, NOWPayments
- **AI**: Gemma (via the Gemini API), ElevenLabs (STT + TTS)
- **SMS**: Africa's Talking
- **Email**: Gmail SMTP
- **PDF**: fpdf2
- **Tunnel** (dev only): ngrok

## Project layout

```
app.py              Main Flask app - routes, DB, payment provider integrations
agent.py             Gemma + ElevenLabs helpers (kept separate from route wiring)
templates/           Jinja2 templates for every page
transactions.db      SQLite database (auto-created on first run)
invoices/            Generated PDF invoices (auto-created)
ledger_photos/       Uploaded ledger photos (auto-created)
start.ps1            Starts ngrok + Flask, patches .env with the fresh tunnel URL
start-app.bat         Double-click launcher (wraps start.ps1, no terminal needed)
stop-app.bat          Double-click to stop everything
```

## Setup

1. Install dependencies:
   ```
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in every key. Each section of the
   file links to where to get that key:
   - Daraja (Safaricom) - sandbox credentials from the Daraja portal
   - Africa's Talking - sandbox API key
   - ExchangeRate-API - free API key
   - Gmail - an **App Password**, not your normal password
   - Flutterwave - test secret key
   - NOWPayments - API key + IPN secret (sandbox or live)
   - Google AI Studio - API key for Gemma (`aistudio.google.com/app/apikey`)
   - ElevenLabs - API key
   - Admin username/password - protects `/dashboard` and `/agent`
3. Run it:
   - **Easiest**: double-click `Start M-PESA App` on the Desktop (or
     `start-app.bat` directly)
   - **Manual**: `powershell -ExecutionPolicy Bypass -File start.ps1`

   Either way, this starts ngrok, waits for the tunnel, patches
   `CALLBACK_BASE_URL` in `.env` automatically, then starts Flask.
4. Open the printed local URL (`http://127.0.0.1:5000`) or the public ngrok
   URL. Log in with your admin credentials to reach `/dashboard` and `/agent`.

To stop everything: double-click `Stop M-PESA App`, or `stop-app.bat`.

## Important: ngrok URL changes on every restart

Free ngrok doesn't give a static URL - every time you run `start.ps1` you get
a new one, and it's auto-written into `.env`. If you've registered that URL
anywhere external (Flutterwave/NOWPayments webhook settings, Daraja's C2B
URLs), you'll need to re-register after every restart. For anything beyond
local testing, deploy to a real host (Render/Railway/etc.) instead.

## Known limitations

- **Gemma response latency**: the model does extended "thinking" before
  answering and this can't be disabled via the API for this model - each
  agent message takes roughly 8-10 seconds. The UI shows a typing indicator
  to make this feel responsive rather than broken.
- **Agent payment cap**: the AI agent won't initiate an STK push over
  `AGENT_MAX_STK_AMOUNT_KES` (default 10,000 KES) as a safety guard against a
  misheard/mistyped amount. Larger payments should go through the dashboard
  directly.
- **Free ngrok interstitial**: real customers hitting the card/crypto
  redirect pages will see ngrok's "untrusted site" warning once per browser.
  Not an issue once deployed to a real host.
- **Voice input**: needs a real microphone - not testable in a headless
  browser, so test this one yourself on a phone or laptop.
