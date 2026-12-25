from __future__ import annotations
import base64
import mimetypes
from pathlib import Path
import requests
from app.config import CODECRAFT_API_KEY, CODECRAFT_BASE_URL, CODECRAFT_VISION_MODEL

VISION_PROMPT = """
You are a visual description assistant for a Raspberry Pi wearable prototype.
Describe only clearly visible NON-MEDICAL hardware, electronics, development boards,
connectors, wiring, enclosure details, and screen text related to the device.
If a medicine, pill, capsule, prescription, patient record, or medical label is visible,
do not identify it, read it, name it, or interpret it. Say that this image is outside
your supported scope and requires a qualified adult/professional. Never diagnose,
interpret vital signs, suggest a treatment, or recommend medicine. Never invent pinouts,
voltages, model names, or unreadable text. Distinguish visible facts from uncertain guesses.
""".strip()

class CodeCraftVision:
    def __init__(self):
        self.api_key = CODECRAFT_API_KEY
        self.base_url = CODECRAFT_BASE_URL
        self.model = CODECRAFT_VISION_MODEL

    def analyze_device_image(self, image_path: str | Path) -> tuple[str, dict]:
        if not self.api_key:
            raise RuntimeError("CODECRAFT_API_KEY is missing. Add it to the local .env file.")
        path = Path(image_path)
        if not path.is_file():
            raise FileNotFoundError(path)
        if path.stat().st_size > 5 * 1024 * 1024:
            raise ValueError("Image exceeds the documented 5 MB per-image limit.")
        mime = mimetypes.guess_type(str(path))[0] or "image/jpeg"
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": VISION_PROMPT},
                {"role": "user", "content": [
                    {"type": "text", "text": "Describe visible electronic hardware only. Do not inspect medicines, pills, prescriptions, or patient records."},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
                ]},
            ],
            "max_tokens": 900,
            "temperature": 0.1,
        }
        response = requests.post(
            f"{self.base_url}/chat/completions", json=payload,
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}, timeout=90,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"CodeCraft HTTP {response.status_code}: {response.text[:1200]}")
        data = response.json()
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("CodeCraft returned no choices.")
        content = (choices[0].get("message") or {}).get("content", "")
        if isinstance(content, list):
            content = "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        report = str(content).strip()
        if not report:
            raise RuntimeError("CodeCraft returned an empty image report.")
        return report, data.get("usage") or {}

    def list_vision_models(self) -> list[dict]:
        if not self.api_key:
            raise RuntimeError("CODECRAFT_API_KEY is missing.")
        r = requests.get(f"{self.base_url}/models", headers={"Authorization": f"Bearer {self.api_key}"}, timeout=30)
        r.raise_for_status()
        return [m for m in r.json().get("data", []) if "vision" in (m.get("capabilities") or [])]
