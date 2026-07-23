"""
AI agent for the M-PESA converter app.

Gemma (via the Gemini API) handles natural-language command parsing and
ledger-photo extraction. ElevenLabs handles speech-to-text and text-to-speech.
Kept separate from app.py so the Flask routes stay focused on wiring, not
on prompt/response plumbing.
"""

import json
import base64
import requests

GEMINI_URL_TMPL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
ELEVENLABS_TTS_URL_TMPL = "https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
ELEVENLABS_STT_URL = "https://api.elevenlabs.io/v1/speech-to-text"
ELEVENLABS_VOICES_URL = "https://api.elevenlabs.io/v1/voices"

AGENT_SYSTEM_PROMPT = """You are a friendly financial assistant for a Kenyan shopkeeper who uses an M-PESA payment app. \
You understand English and Swahili (Sheng included). Given the shopkeeper's message, decide which ONE action fits \
and reply with ONLY strict JSON, no markdown, no extra text, in one of these exact shapes:

1. Send a payment request (STK push) to a customer's phone number:
{"action":"stk_push","phone":"2547XXXXXXXX","amount":number,"note":string,"reply":string}

2. Check earnings:
{"action":"get_earnings","period":"today","reply":string}

3. Send/resend a payment invoice (PDF receipt) by email for a past payment, optionally scoped to a customer's phone:
{"action":"send_invoice","phone":"2547XXXXXXXX"|null,"email":"someone@example.com","reply":string}

4. Send a plain email (not an invoice) on the shopkeeper's behalf:
{"action":"send_email","to":"someone@example.com","subject":string,"body":string,"reply":string}

5. Anything else, or if a required detail (phone number, amount, or email) is missing:
{"action":"none","reply":string}

Rules:
- Normalize phone numbers to 2547XXXXXXXX format (from 07..., 7..., or 254... input).
- "amount" is always in KES, as a plain number.
- Only use send_invoice/send_email if the shopkeeper gave a real email address. Never invent one.
- "reply" is a short, natural, spoken-style reply to the shopkeeper in the SAME language they used \
(English or Swahili), confirming the action you're taking or asking for the one missing detail.
- Never invent a phone number, amount, or email that wasn't given — ask for it instead via "action":"none".
"""

LEDGER_PROMPT = """This is a photo of a shopkeeper's handwritten sales ledger or receipt, possibly in English \
or Swahili. Extract every line item you can read. Respond with ONLY strict JSON, no markdown, no explanation, \
in this exact shape: {"items":[{"name":string,"qty":number,"amount":number}],"total":number,"date":string|null}. \
If a field isn't legible or present, use null for that field. Amounts are in KES."""


class AgentError(Exception):
    pass


def _extract_final_text(gemini_response):
    """Gemma responses include 'thought' parts (chain-of-thought reasoning)
    before the real answer — skip those and return the last real text part."""
    candidates = gemini_response.get("candidates") or []
    if not candidates:
        raise AgentError(f"No candidates in Gemini response: {gemini_response}")
    parts = candidates[0].get("content", {}).get("parts", [])
    for part in reversed(parts):
        if not part.get("thought") and "text" in part:
            return part["text"]
    raise AgentError(f"No usable text part in Gemini response: {gemini_response}")


def _parse_json_response(text):
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    try:
        return json.loads(text.strip())
    except ValueError as e:
        raise AgentError(f"Model did not return valid JSON: {text!r}") from e


def _call_gemma(api_key, model, contents):
    url = GEMINI_URL_TMPL.format(model=model, key=api_key)
    resp = requests.post(url, json={"contents": contents}, timeout=45)
    resp.raise_for_status()
    return resp.json()


def interpret_command(api_key, model, user_text):
    """Turn a shopkeeper's natural-language message into a structured action dict."""
    contents = [{"role": "user", "parts": [{"text": AGENT_SYSTEM_PROMPT + "\n\nShopkeeper said: " + user_text}]}]
    data = _call_gemma(api_key, model, contents)
    return _parse_json_response(_extract_final_text(data))


def extract_ledger(api_key, model, image_bytes, mime_type="image/jpeg"):
    """Read a photo of a handwritten sales ledger/receipt into structured line items."""
    b64 = base64.b64encode(image_bytes).decode()
    contents = [{
        "role": "user",
        "parts": [
            {"text": LEDGER_PROMPT},
            {"inline_data": {"mime_type": mime_type, "data": b64}},
        ],
    }]
    data = _call_gemma(api_key, model, contents)
    return _parse_json_response(_extract_final_text(data))


# ── ElevenLabs ────────────────────────────────────────────
def list_voices(api_key):
    resp = requests.get(ELEVENLABS_VOICES_URL, headers={"xi-api-key": api_key}, timeout=15)
    resp.raise_for_status()
    return resp.json().get("voices", [])


def text_to_speech(api_key, voice_id, text, model_id="eleven_flash_v2_5"):
    """Returns MP3 audio bytes."""
    url = ELEVENLABS_TTS_URL_TMPL.format(voice_id=voice_id)
    resp = requests.post(
        url,
        headers={"xi-api-key": api_key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
        json={"text": text, "model_id": model_id},
        timeout=45,
    )
    resp.raise_for_status()
    return resp.content


def speech_to_text(api_key, audio_bytes, filename="audio.webm", model_id="scribe_v1"):
    resp = requests.post(
        ELEVENLABS_STT_URL,
        headers={"xi-api-key": api_key, "Accept": "application/json"},
        files={"file": (filename, audio_bytes)},
        data={"model_id": model_id},
        timeout=45,
    )
    resp.raise_for_status()
    return resp.json().get("text", "")
