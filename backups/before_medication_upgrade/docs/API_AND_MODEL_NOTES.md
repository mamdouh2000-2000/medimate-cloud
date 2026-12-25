# API notes for maintainers

## Gemini Live
- Uses the same project approach as the original `nextronic_hand_coach_final.py`.
- Python SDK: `google-genai`.
- Model default: `gemini-3.8-live`.
- Connection: `client.aio.live.connect(model=..., config=...)`.
- Input audio: PCM 16 kHz; output playback: PCM 24 kHz; input/output transcription enabled; voice default `Puck`.

## CodeCraft Vision
- Base URL: `https://codecraftapi.com/v1`.
- Uses OpenAI-compatible `POST /chat/completions` with Bearer key and `image_url` data URL.
- Default model ID follows the previous Coach config: `gpt-5.6-luna`.
- Model list is account-dependent. Run `python main.py --list-vision-models` and choose an ID that advertises `vision`.
- Current system prompt restricts the vision request to non-medical device/electronics description.

## NFC
- PN532 I²C implementation via Adafruit CircuitPython driver.
- UID is transformed to a keyed pseudonym before persistence.
- No NDEF URL writer is implemented in this hardware reader module.
