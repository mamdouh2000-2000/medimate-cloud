from __future__ import annotations
import requests
from app.config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, ALERTS_ENABLED


def send_device_status(message: str) -> bool:
    """Sends only technical device-status messages, never medical-risk alerts."""
    if not ALERTS_ENABLED or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    text = "NEXTRONIC CareBand — Device status\n" + message[:2500]
    r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=15)
    r.raise_for_status()
    return bool(r.json().get("ok"))
