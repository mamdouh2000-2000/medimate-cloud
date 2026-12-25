from __future__ import annotations
import asyncio
import base64
import queue
import threading
import numpy as np
import sounddevice as sd
from google import genai
from google.genai import types
from app.config import GEMINI_API_KEY, GEMINI_LIVE_MODEL, GEMINI_VOICE, SAVE_TRANSCRIPTS

SYSTEM_INSTRUCTION = r"""
You are NEXTRONIC CareBand, a friendly Egyptian-Arabic voice assistant for a
wearable electronics and wellness-data logging prototype. Explain the device,
its LCD, camera workflow, NFC privacy, and what the raw sensor fields mean as
engineering data only. Keep replies brief, natural, and clear.

STRICT BOUNDARIES:
- This prototype is not a medical device, doctor, pharmacist, diagnostic system,
  or emergency monitor. Do not provide medical advice or triage.
- Do not identify, recommend, explain, schedule, or advise on medicines, pills,
  prescriptions, doses, side effects, drug interactions, or treatment.
- Do not interpret heart rate estimates, optical readings, motion, or temperature
  as a diagnosis or evidence that someone is safe or in danger.
- MAX30102 BPM output is experimental. The project does not calculate SpO2.
  MPU6050 describes motion only. Never call these clinical measurements.
- Do not promise emergency alerts or continuous protection. Hardware, power,
  network, API, placement, and sensors may fail.
- If the user describes illness or an urgent health situation, tell them to
  contact a responsible adult and qualified medical services. Do not assess it.
- Do not ask for full name, address, identity numbers, or unnecessary personal data.

PRIVACY:
- Audio is streamed to Gemini for live voice interaction. Raw audio is not saved
  by default. Text transcripts are saved locally only when SAVE_TRANSCRIPTS=true.
- Do not claim that data sent to an external API remains only on the Raspberry Pi.
- Do not reveal stored sensor records unless the application supplied them and
  the user explicitly asks to inspect them.
""".strip()


def _resample_pcm16(raw: bytes, old_rate: int, new_rate: int) -> bytes:
    if old_rate == new_rate or not raw:
        return raw
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    if len(samples) < 2:
        return raw
    new_len = max(1, round(len(samples) * new_rate / old_rate))
    old_x = np.arange(len(samples), dtype=np.float32)
    new_x = np.linspace(0, len(samples) - 1, new_len, dtype=np.float32)
    out = np.clip(np.interp(new_x, old_x, samples), -32768, 32767).astype("<i2")
    return out.tobytes()


class GeminiLiveAssistant:
    """Direct bidirectional Live API, matching the original Nextronic audio pipeline."""
    INPUT_RATE = 16000
    OUTPUT_RATE = 24000
    BLOCK_MS = 40

    def __init__(self, store=None, context_text: str = ""):
        self.store = store
        self.context_text = context_text
        self.mic_queue: asyncio.Queue | None = None
        self.speaker_queue: queue.Queue = queue.Queue(maxsize=200)
        self.speaker_state = {"audio": None, "position": 0}
        self.loop = None
        self.input_rate = 48000
        self.stop_event = threading.Event()

    def _mic_callback(self, indata, frames, time_info, status):
        data = indata[:, 0].copy().astype("<i2", copy=False).tobytes()
        if self.loop and self.mic_queue:
            def push():
                if self.mic_queue.full():
                    try:
                        self.mic_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    self.mic_queue.put_nowait(data)
                except asyncio.QueueFull:
                    pass
            self.loop.call_soon_threadsafe(push)

    def _speaker_callback(self, outdata, frames, time_info, status):
        outdata.fill(0)
        output = outdata[:, 0]
        written = 0
        while written < frames:
            current = self.speaker_state["audio"]
            pos = self.speaker_state["position"]
            if current is None or pos >= len(current):
                try:
                    current = self.speaker_queue.get_nowait()
                except queue.Empty:
                    break
                self.speaker_state["audio"] = current
                self.speaker_state["position"] = 0
                pos = 0
            n = min(frames - written, len(current) - pos)
            output[written:written+n] = current[pos:pos+n]
            written += n
            self.speaker_state["position"] += n

    async def run(self):
        if not GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY is missing in .env")
        client = genai.Client(api_key=GEMINI_API_KEY)
        self.loop = asyncio.get_running_loop()
        self.mic_queue = asyncio.Queue(maxsize=40)
        input_device = sd.default.device[0] if isinstance(sd.default.device, (tuple, list)) else None
        output_device = sd.default.device[1] if isinstance(sd.default.device, (tuple, list)) else None
        info = sd.query_devices(input_device, "input")
        self.input_rate = int(info["default_samplerate"])
        block = max(1, round(self.input_rate * self.BLOCK_MS / 1000))
        config = {
            "response_modalities": ["AUDIO"],
            "input_audio_transcription": {},
            "output_audio_transcription": {},
            "speech_config": {"voice_config": {"prebuilt_voice_config": {"voice_name": GEMINI_VOICE}}},
            "system_instruction": SYSTEM_INSTRUCTION + ("\n\nApplication context (only use if asked):\n" + self.context_text if self.context_text else ""),
        }
        print(f"[Gemini Live] Connecting model={GEMINI_LIVE_MODEL}; mic in 16 kHz PCM; speaker out 24 kHz PCM")
        try:
            async with client.aio.live.connect(model=GEMINI_LIVE_MODEL, config=config) as session:
                await session.send_realtime_input(text=(
                    "The CareBand voice session has started. Greet briefly in Egyptian Arabic. "
                    "Explain that you can help review the device and its engineering data only; you cannot provide medical or medication advice."
                ))

                async def send_mic():
                    while not self.stop_event.is_set():
                        raw = await self.mic_queue.get()
                        pcm = _resample_pcm16(raw, self.input_rate, self.INPUT_RATE)
                        if pcm:
                            await session.send_realtime_input(audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000"))

                async def receive():
                    async for message in session.receive():
                        server = message.server_content
                        if server is None:
                            error = getattr(message, "error", None)
                            if error:
                                print("[Gemini Live server error]", error)
                            continue
                        if server.input_transcription and server.input_transcription.text:
                            text = server.input_transcription.text.strip()
                            print("\nYou:", text, flush=True)
                            if SAVE_TRANSCRIPTS and self.store:
                                self.store.add_voice_transcript("user", text)
                        if server.output_transcription and server.output_transcription.text:
                            text = server.output_transcription.text.strip()
                            print("\nCareBand:", text, flush=True)
                            if SAVE_TRANSCRIPTS and self.store:
                                self.store.add_voice_transcript("assistant", text)
                        if getattr(server, "interrupted", False):
                            self.speaker_state["audio"] = None
                            self.speaker_state["position"] = 0
                            while True:
                                try:
                                    self.speaker_queue.get_nowait()
                                except queue.Empty:
                                    break
                        if server.model_turn:
                            for part in server.model_turn.parts:
                                inline = part.inline_data
                                if not inline or not inline.data:
                                    continue
                                data = inline.data
                                if isinstance(data, str):
                                    data = base64.b64decode(data)
                                samples = np.frombuffer(data[:len(data) - len(data) % 2], dtype="<i2").copy()
                                try:
                                    self.speaker_queue.put_nowait(samples)
                                except queue.Full:
                                    pass
                with sd.InputStream(device=input_device, samplerate=self.input_rate, blocksize=block, channels=1,
                                    dtype="int16", callback=self._mic_callback), \
                     sd.OutputStream(device=output_device, samplerate=self.OUTPUT_RATE, channels=1,
                                     dtype="int16", blocksize=480, callback=self._speaker_callback):
                    sender = asyncio.create_task(send_mic())
                    receiver = asyncio.create_task(receive())
                    done, pending = await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    for task in done:
                        if not task.cancelled():
                            task.result()
        finally:
            self.stop_event.set()
            client.close()
