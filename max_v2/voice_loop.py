"""
voice_loop.py - MAX ROBO v2 voice assistant (evolved from old_voice_assistant/max_robo_ai.py).

    "Hey Max" (Vosk, offline) -> record -> Deepgram Nova-3 STT
      -> LLM (Apinex, OpenAI-compatible) with MCP tools -> Piper TTS -> speaker

Kept from v1: offline wake word, room-noise calibration, mic resampling,
WAV upload with Content-Type audio/wav, Piper loaded once, sentence-by-sentence
playback, Bluetooth speaker lead-in, chime + murmur, follow-up window, exit
words, CSV timing log.

New in v2:
* Robot control ONLY through MCP tools (mcp_server.py, started as a subprocess).
* Memory (memory.py): facts + rolling summary + recall, across restarts.
* LED states + face expressions: listening -> processing -> speaking -> idle.
* Safety events (obstacle / tipped / Wi-Fi lost) are spoken immediately and
  interrupt whatever Max is saying.
* Self-test gate: if the ESP32 self-test fails Max still chats, but says which
  part failed and that it can't move (with a sad face); it re-checks every
  SELFTEST_RETRY_S and announces when moving is possible again.
* "Stop" is fast - the ONE allowed shortcut outside the LLM (safety beats purity):
    - the transcript "stop" (alone) calls the MCP stop tool directly, and
    - WHILE A MOVE RUNS, an offline Vosk listener hears "stop"/"halt" without the
      wake word and calls the MCP stop tool at once (the main loop is busy
      waiting for the move, so it couldn't hear you otherwise).

Usage:
    .venv/bin/python max_v2/voice_loop.py            # normal (mic + speaker)
    .venv/bin/python max_v2/voice_loop.py --text     # type instead of speaking
    .venv/bin/python max_v2/voice_loop.py --text --mute   # no audio at all
robot_hub.py must be running (systemd: max-robo-hub.service).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import datetime
import io
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import wave
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np                    # noqa: E402
import requests                       # noqa: E402
from openai import OpenAI             # noqa: E402

import config                         # noqa: E402
from hub_client import HubClient      # noqa: E402
from memory import Memory             # noqa: E402

log = logging.getLogger("voice")

ARGS = None                           # parsed CLI args (set in main)

# ============================================================
# CONFIG (audio tunables kept from v1; the rest is in config.py / .env)
# ============================================================
SAMPLE_RATE = 16000
CHANNELS = 1
BLOCK_DURATION = 0.05
MIN_THRESHOLD = 300
THRESHOLD_FACTOR = 3.0
FIXED_THRESHOLD = os.getenv("SILENCE_THRESHOLD")
MAX_RECORDING_DURATION = 20
MIN_SPEECH_DURATION = 0.3
PRE_ROLL_BLOCKS = 6
TAIL_BLOCKS = 4
DEBUG_LEVELS = os.getenv("DEBUG_LEVELS") == "1"
WAKE_RING_SECONDS = 2.0
COMMAND_TIMEOUT = 6.0
WAKE_GRAMMAR = ["hey max", "hey mac", "hi max", "hay max", "[unk]"]
STOP_GRAMMAR = ["stop", "stop stop", "halt", "freeze", "max stop", "[unk]"]
MIN_CHUNK_CHARS = 12
EARLY_FLUSH_CHARS = 28            # speak the first clause early (was 50)
LENGTH_SCALE = 1.0

USER = config.USER_NAME
GREETING = f"Hey {USER}, how can I help you?"
SAFETY_PHRASES = {"obstacle": "Obstacle detected.",
                  "tipped": "I've tipped over!",
                  "wifi_lost": "I lost Wi-Fi, stopping."}
MOVE_TOOLS = {"move_forward", "move_backward", "turn_left", "turn_right"}
# Said the moment a slow tool starts (pre-made audio, so it plays instantly)
ACKS = {"move_forward": "Moving forward.", "move_backward": "Backing up.",
        "turn_left": "Turning left.", "turn_right": "Turning right.",
        "look": "Let me look."}
CHECK_NAMES = {"wifi": "Wi-Fi", "usb": "USB", "bt": "Bluetooth", "tilt": "tilt sensor",
               "ultrasonic_front": "front distance sensor",
               "ultrasonic_rear": "rear distance sensor"}

SYSTEM_PROMPT = (
    f"You are Max (MAX ROBO), a friendly little home robot with four wheels, a face "
    f"screen and a camera, talking to {USER}. Your replies are spoken aloud: answer in "
    "one or two short, natural sentences. No markdown, lists, emojis or special symbols. "
    "You have tools. When asked to move or turn, call the tool (default 1 metre or 90 "
    "degrees). Never say you moved unless a move tool returned result 'done' in this "
    "turn; afterwards say briefly what happened. If a tool returns ok=false, say "
    "the 'say' sentence or briefly explain. Use set_expression now and then to show "
    "feelings. When asked to remember something call remember_fact; 'forget that' -> "
    "forget_fact; 'what do you remember about me' -> what_do_you_remember. "
    "You CAN see: you have a camera. For any question about what you see, what is in "
    "front of you, objects, colours, text or people, call the look tool and answer from "
    "its description - never say you can't see unless look returns an error. "
    "If you don't know, say so."
)

EXIT_COMMANDS = {"exit", "quit", "exit now", "quit now", "stop program", "terminate program",
                 "goodbye", "good bye", "bye", "shut down", "shutdown"}
STOP_ONLY_RE = re.compile(r"^\W*(?:please\s+)?(?:stop|halt)(?:\s+(?:now|it|moving|please))?\W*$",
                          re.I)

hub = HubClient(config.HUB_URL)
mem: Memory = None                    # set in main
llm = OpenAI(api_key=config.APINEX_API_KEY or "missing", base_url=config.APINEX_BASE_URL,
             timeout=config.LLM_TIMEOUT_S, max_retries=0)


def hub_led(state: str) -> None:
    """LED + face state on the robot; fire-and-forget so it never adds latency."""
    hub.fire("/api/led_state", {"state": state})


def hub_chat(role: str, text: str) -> None:
    hub.fire("/api/speech", {"role": role, "text": text})


# ============================================================
# MCP BRIDGE - one MCP client session in a background asyncio loop
# ============================================================

class McpBridge:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.tools_openai: list[dict] = []
        self.tool_names: list[str] = []
        self.error: str | None = None
        self._client = None
        self._stop = None
        self.moving = threading.Event()       # a move tool is running

    def start(self, timeout: float = 30) -> bool:
        threading.Thread(target=self._run, name="mcp-client", daemon=True).start()
        self.ready.wait(timeout)
        return self._client is not None

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._main())

    async def _main(self) -> None:
        from mcp import Client
        from mcp.client.stdio import StdioServerParameters
        self._stop = asyncio.Event()
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).resolve().parent / "mcp_server.py")],
            env={"HUB_URL": config.HUB_URL, "MEMORY_DB": str(config.MEMORY_DB),
                 **({"MAX_LOGS_DIR": os.environ["MAX_LOGS_DIR"]}
                    if os.getenv("MAX_LOGS_DIR") else {})})
        try:
            async with Client(params) as client:
                tools = (await client.list_tools()).tools
                self.tool_names = [t.name for t in tools]
                self.tools_openai = [{
                    "type": "function",
                    "function": {"name": t.name, "description": (t.description or "")[:1000],
                                 "parameters": t.input_schema or {"type": "object",
                                                                  "properties": {}}}}
                    for t in tools]
                self._client = client
                self.ready.set()
                await self._stop.wait()
        except Exception as exc:              # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
            log.error("MCP server failed: %s", self.error)
        finally:
            self._client = None
            self.ready.set()

    async def _call(self, name: str, args: dict) -> dict:
        r = await self._client.call_tool(name, args)
        for block in r.content or []:
            text = getattr(block, "text", None)
            if text:
                try:
                    return json.loads(text)
                except ValueError:
                    return {"ok": not getattr(r, "is_error", False), "text": text}
        sc = getattr(r, "structured_content", None)
        return sc if isinstance(sc, dict) else {"ok": not getattr(r, "is_error", False)}

    def call(self, name: str, args: dict | None = None, timeout: float = 60) -> dict:
        """Call an MCP tool from any thread. Never raises."""
        if self._client is None:
            return {"ok": False, "error": "mcp_unavailable", "detail": self.error or "not started"}
        is_move = name in MOVE_TOOLS
        if is_move:
            self.moving.set()
        try:
            fut = asyncio.run_coroutine_threadsafe(self._call(name, args or {}), self.loop)
            return fut.result(timeout)
        except Exception as exc:              # noqa: BLE001
            log.error("tool %s failed: %s", name, exc)
            return {"ok": False, "error": "tool_failed", "detail": str(exc)[:200]}
        finally:
            if is_move:
                self.moving.clear()

    def close(self) -> None:
        if self._stop is not None:
            self.loop.call_soon_threadsafe(self._stop.set)


mcp = McpBridge()


# ============================================================
# AUDIO HELPERS
# ============================================================

def resample(x, src, dst):
    """Convert int16 audio from src Hz to dst Hz."""
    if src == dst or len(x) == 0:
        return x
    if src % dst == 0:
        k = src // dst
        n = len(x) // k * k
        return x[:n].reshape(-1, k).astype(np.float32).mean(axis=1).astype(np.int16)
    n_out = int(len(x) * dst / src)
    pos = np.linspace(0, len(x) - 1, n_out)
    return np.interp(pos, np.arange(len(x)), x.astype(np.float32)).astype(np.int16)


def rms(chunk):
    return float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2)))


def clean_for_speech(text):
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[*_`#>~|]", "", text)
    return re.sub(r"\s+", " ", text).strip()


# ============================================================
# SPEECH OUTPUT: text -> TTS thread -> playback thread (interruptible)
# ============================================================

class Speaker:
    """Piper TTS + playback. interrupt() drops everything queued or playing."""

    def __init__(self, mute: bool):
        self.mute = mute
        self.tts_q: queue.Queue = queue.Queue()
        self.play_q: queue.Queue = queue.Queue()
        self.gen = 0                          # bumps on interrupt
        self.first_audio = None
        self.last_audio_end = 0.0
        self.speaking_announced = False
        self.voice = None
        self.rate = 22050
        if not mute:
            from piper import PiperVoice
            if not config.PIPER_MODEL.exists():
                sys.exit(f"Piper model not found: {config.PIPER_MODEL}")
            print("Loading voice model...")
            self.voice = PiperVoice.load(str(config.PIPER_MODEL))
            self.rate = self.voice.config.sample_rate
            try:
                from piper import SynthesisConfig
                self.syn_cfg = SynthesisConfig(length_scale=LENGTH_SCALE)
            except ImportError:
                self.syn_cfg = None
        self.cache: dict[str, np.ndarray] = {}    # pre-made audio for common phrases
        self.reopen = threading.Event()           # set after a Bluetooth reconnect
        self.MURMUR = self._murmur()
        self.CHIME = self._chime()
        threading.Thread(target=self._tts_worker, daemon=True).start()
        threading.Thread(target=self._playback_worker, daemon=True).start()

    # ---- sounds ------------------------------------------------------------
    def _murmur(self, duration=0.45):
        sr = self.rate
        t = np.linspace(0, duration, int(sr * duration), endpoint=False)
        freq = 150 + 10 * np.sin(2 * np.pi * 5 * t)
        phase = 2 * np.pi * np.cumsum(freq) / sr
        sig = np.sin(phase) + 0.5 * np.sin(2 * phase) + 0.25 * np.sin(3 * phase)
        sig *= np.sin(np.pi * t / duration) ** 2
        return (sig / np.max(np.abs(sig)) * 0.22 * 32767).astype(np.int16)

    def _chime(self):
        sr = self.rate

        def blip(f, d=0.09):
            t = np.linspace(0, d, int(sr * d), endpoint=False)
            return np.sin(2 * np.pi * f * t) * np.sin(np.pi * t / d)
        return (np.concatenate([blip(660), blip(880)]) * 0.25 * 32767).astype(np.int16)

    # ---- synthesis -----------------------------------------------------------
    def synth(self, text):
        text = clean_for_speech(text)
        if not text or self.voice is None:
            return np.zeros(0, dtype=np.int16)
        if hasattr(self.voice, "synthesize_wav"):
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                if self.syn_cfg:
                    self.voice.synthesize_wav(text, wf, syn_config=self.syn_cfg)
                else:
                    self.voice.synthesize_wav(text, wf)
            buf.seek(0)
            with wave.open(buf, "rb") as wf:
                return np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
        raw = b"".join(self.voice.synthesize_stream_raw(text, length_scale=LENGTH_SCALE))
        return np.frombuffer(raw, dtype=np.int16)

    def _tts_worker(self):
        while True:
            gen, text = self.tts_q.get()
            try:
                if gen != self.gen:
                    continue
                if self.mute:
                    print(f"  🔊 {text}")
                    continue
                audio = self.cache.get(text)
                if audio is None:
                    audio = self.synth(text)
                if len(audio) and gen == self.gen:
                    self.play_q.put((gen, audio))
            except Exception as e:            # noqa: BLE001
                print(f"[TTS ERROR] {e}")
            finally:
                self.tts_q.task_done()

    def _open_output(self):
        import sounddevice as sd
        try:
            return sd.OutputStream(samplerate=self.rate, channels=1, dtype="int16",
                                   device=config.SPEAKER_DEVICE), self.rate
        except Exception:                     # noqa: BLE001
            rate = int(sd.query_devices(config.SPEAKER_DEVICE, "output")["default_samplerate"])
            print(f"[AUDIO] Speaker needs {rate} Hz, converting.")
            return sd.OutputStream(samplerate=rate, channels=1, dtype="int16",
                                   device=config.SPEAKER_DEVICE), rate

    def _playback_worker(self):
        """Plays queued audio. If the speaker disappears (Bluetooth dropped) the
        write fails: close the output and reopen it for the next sentence, so
        Max is never stuck silent until a restart. reopen.set() (from the
        Bluetooth watchdog) also forces a fresh output after a reconnect."""
        if self.mute:
            while True:
                self.play_q.get()
                self.play_q.task_done()
        out, out_rate = None, self.rate
        while True:
            gen, audio = self.play_q.get()
            try:
                if gen != self.gen:
                    continue
                if self.reopen.is_set() and out is not None:
                    self.reopen.clear()
                    out = self._close_output(out)
                if out is None:
                    out, out_rate = self._start_output()
                    if out is None:
                        continue                     # no output device right now: drop it
                if self.first_audio is None:
                    self.first_audio = time.perf_counter()
                if not self.speaking_announced:
                    self.speaking_announced = True
                    hub_led("speaking")
                audio = resample(audio, self.rate, out_rate)
                # Bluetooth speakers sleep when idle and clip the first word
                if time.time() - self.last_audio_end > 4:
                    audio = np.concatenate([np.zeros(int(out_rate * 0.15), np.int16), audio])
                step = int(out_rate * 0.1)           # 100 ms blocks so interrupt is quick
                for i in range(0, len(audio), step):
                    if gen != self.gen:
                        break
                    out.write(audio[i:i + step].reshape(-1, 1))
                self.last_audio_end = time.time()
            except Exception as e:            # noqa: BLE001
                print(f"[PLAYBACK ERROR] {e} - reopening the speaker")
                out = self._close_output(out)
            finally:
                self.play_q.task_done()

    def _start_output(self):
        try:
            stream, rate = self._open_output()
            stream.start()
            return stream, rate
        except Exception as e:                # noqa: BLE001
            print(f"[AUDIO] can't open the speaker: {e}")
            return None, self.rate

    @staticmethod
    def _close_output(out):
        try:
            if out is not None:
                out.close()
        except Exception:                     # noqa: BLE001
            pass
        return None

    # ---- public --------------------------------------------------------------
    def preload(self, phrases) -> None:
        """Synthesize common phrases once (background) so they play instantly."""
        def go():
            t0 = time.perf_counter()
            for p in phrases:
                if p not in self.cache:
                    try:
                        self.cache[p] = self.synth(p)
                    except Exception as e:     # noqa: BLE001
                        print(f"[TTS] preload failed for {p!r}: {e}")
            print(f"[TTS] {len(self.cache)} phrases ready ({time.perf_counter() - t0:.1f}s)")
        if not self.mute:
            threading.Thread(target=go, name="tts-preload", daemon=True).start()

    def say(self, text):
        """Queue text (returns at once)."""
        self.tts_q.put((self.gen, text))

    def wait(self, tail=0.05):
        self.tts_q.join()
        self.play_q.join()
        time.sleep(tail)

    def speak(self, text):
        self.first_audio = None
        self.say(text)
        self.wait()

    def play(self, sound):
        if not self.mute:
            self.play_q.put((self.gen, sound))
            self.wait()

    def interrupt(self):
        """Stop talking now (queued sentences are dropped)."""
        self.gen += 1
        for q in (self.tts_q, self.play_q):
            while True:
                try:
                    q.get_nowait()
                    q.task_done()
                except queue.Empty:
                    break

    def begin_turn(self):
        self.first_audio = None
        self.speaking_announced = False


speaker: Speaker = None               # set in main


# ============================================================
# CSV LOG
# ============================================================
LOG_COLUMNS = ["timestamp", "transcript", "stt_latency_seconds", "llm_first_token_seconds",
               "llm_total_seconds", "time_to_first_audio_seconds", "total_processing_seconds",
               "llm_response", "tool_calls", "move_results", "status", "error"]


def initialize_log():
    path = config.LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        with open(path, encoding="utf-8") as f:
            if f.readline().strip().split(",") == LOG_COLUMNS:
                return
        path.rename(path.with_name(f"{path.stem}_old_{time.strftime('%Y%m%d_%H%M%S')}.csv"))
    with open(path, "w", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=LOG_COLUMNS).writeheader()


def save_log(data):
    with open(config.LOG_FILE, "a", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=LOG_COLUMNS).writerow({k: data.get(k, "") for k in LOG_COLUMNS})


# ============================================================
# MICROPHONE: calibration, wake word, recording, Deepgram
# ============================================================

class Ears:
    def __init__(self):
        import sounddevice as sd
        from vosk import KaldiRecognizer, Model, SetLogLevel
        SetLogLevel(-1)
        if not config.VOSK_MODEL.is_dir():
            sys.exit(f"Wake-word model not found: {config.VOSK_MODEL}")
        print("Loading wake-word model...")
        model = Model(str(config.VOSK_MODEL))
        self.wake_rec = KaldiRecognizer(model, SAMPLE_RATE, json.dumps(WAKE_GRAMMAR))
        self.stop_rec = KaldiRecognizer(model, SAMPLE_RATE, json.dumps(STOP_GRAMMAR))
        self.mic_rate = int(sd.query_devices(config.MIC_DEVICE, "input")["default_samplerate"])
        self.mic = sd.InputStream(samplerate=self.mic_rate, channels=CHANNELS, dtype="int16",
                                  device=config.MIC_DEVICE,
                                  blocksize=int(self.mic_rate * BLOCK_DURATION))
        self.block = int(self.mic_rate * BLOCK_DURATION)
        self.floor, self.threshold = 100.0, float(MIN_THRESHOLD)
        self.mic_lock = threading.Lock()
        self.dg = requests.Session()
        self.dg.headers.update({"Authorization": f"Token {config.DEEPGRAM_API_KEY}",
                                "Content-Type": "audio/wav"})

    def update_threshold(self):
        self.threshold = max(MIN_THRESHOLD, self.floor * THRESHOLD_FACTOR)

    def read_block(self):
        data, _ = self.mic.read(self.block)
        return resample(data[:, 0].copy(), self.mic_rate, SAMPLE_RATE)

    def calibrate(self, seconds=1.2):
        if FIXED_THRESHOLD:
            self.threshold = float(FIXED_THRESHOLD)
            return
        print("[MIC] Calibrating background noise - stay quiet for a second...")
        self.mic.start()
        levels = [rms(self.read_block()) for _ in range(int(seconds / BLOCK_DURATION))]
        self.mic.stop()
        self.floor = float(np.median(levels))
        self.update_threshold()
        print(f"[MIC] Noise floor {self.floor:.0f}, voice threshold {self.threshold:.0f}")

    def wait_for_wake_word(self):
        ring = deque(maxlen=int(WAKE_RING_SECONDS / BLOCK_DURATION))
        self.wake_rec.Reset()
        wake_re = re.compile(r"\b(?:hey|hi|hay)\s+(?:max|mac|macs)\b")
        while True:
            chunk = self.read_block()
            ring.append(chunk)
            level = rms(chunk)
            if level < self.threshold and not FIXED_THRESHOLD:
                self.floor = 0.995 * self.floor + 0.005 * level
                self.update_threshold()
            if self.wake_rec.AcceptWaveform(chunk.tobytes()):
                text = json.loads(self.wake_rec.Result()).get("text", "")
            else:
                text = json.loads(self.wake_rec.PartialResult()).get("partial", "")
            if text and wake_re.search(text):
                chunks = list(ring)
                for i, c in enumerate(chunks):
                    if rms(c) > self.threshold:
                        return chunks[max(0, i - PRE_ROLL_BLOCKS):]
                return chunks[-PRE_ROLL_BLOCKS * 2:]

    def record(self, initial=None, start_timeout=None, on_chunk=None):
        """Record one utterance. on_chunk(block) is called for every block that
        belongs to it (pre-roll included), so it can be streamed live."""
        silence_limit = int(config.SILENCE_DURATION / BLOCK_DURATION)
        start_threshold = self.threshold
        keep_threshold = max(self.floor * 1.8, 80)
        pre_roll = deque(maxlen=PRE_ROLL_BLOCKS)
        chunks, started, silent, last_loud = [], False, 0, 0
        wait_start = speech_start = time.perf_counter()
        if initial:
            chunks, started, last_loud = list(initial), True, len(initial) - 1
            if on_chunk:
                for c in chunks:
                    on_chunk(c)
        try:
            while True:
                chunk = self.read_block()
                level = rms(chunk)
                if DEBUG_LEVELS:
                    print(f"  level={level:6.0f} keep>{keep_threshold:4.0f} start>{start_threshold:4.0f}")
                if not started:
                    pre_roll.append(chunk)
                    if level > start_threshold:
                        started, speech_start = True, time.perf_counter()
                        chunks, last_loud, silent = list(pre_roll), len(pre_roll) - 1, 0
                        print("[VOICE DETECTED]", end=" ", flush=True)
                        if on_chunk:
                            for c in chunks:
                                on_chunk(c)
                    elif start_timeout and time.perf_counter() - wait_start > start_timeout:
                        return None
                    continue
                chunks.append(chunk)
                if on_chunk:
                    on_chunk(chunk)
                if level > keep_threshold:
                    silent, last_loud = 0, len(chunks) - 1
                else:
                    silent += 1
                if silent >= silence_limit or \
                        time.perf_counter() - speech_start >= MAX_RECORDING_DURATION:
                    break
        except Exception as e:                # noqa: BLE001
            print(f"[MIC ERROR] {e}")
            time.sleep(1)
            return None
        audio = np.concatenate(chunks[: last_loud + 1 + TAIL_BLOCKS])
        if len(audio) / SAMPLE_RATE < MIN_SPEECH_DURATION:
            return None
        return audio

    def capture(self, initial=None, start_timeout=None):
        """Record one utterance and transcribe it.
        Returns (text, stt_seconds_after_speech_end, error, speech_end) or None.
        Streams to Deepgram while recording (STT_STREAMING=1); if the stream
        fails for any reason, uploads the recording the old way instead."""
        stream = None
        if config.STT_STREAMING:
            from stream_stt import DeepgramStream
            stream = DeepgramStream(config.DEEPGRAM_API_KEY, SAMPLE_RATE)
        audio = self.record(initial=initial, start_timeout=start_timeout,
                            on_chunk=stream.send if stream else None)
        speech_end = time.perf_counter()
        self.mic.stop()
        if audio is None:
            if stream:
                stream.abort()
            return None
        hub_led("processing")
        if stream:
            text, err = stream.finish(timeout=6)
            if text is not None:
                el = time.perf_counter() - speech_end
                print(f"\nYou: {text}\n[STT] {el:.2f}s after you stopped (streaming)")
                return text, el, None, speech_end
            print(f"[STT] streaming failed ({err}) - uploading instead")
        text, el, err = self.stt(audio)
        return text, time.perf_counter() - speech_end, err, speech_end

    def warm_up(self):
        """Open the Deepgram + LLM connections in the background while the user
        is still talking, so the TLS handshake (~1-2 s each on this link) is
        already done when the recording ends."""
        def go():
            try:
                self.dg.get("https://api.deepgram.com/v1/projects", timeout=5)
            except requests.RequestException:
                pass
            try:
                llm.models.list()
            except Exception:                 # noqa: BLE001
                pass
        threading.Thread(target=go, daemon=True).start()

    def stt(self, audio):
        start = time.perf_counter()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(audio.astype("<i2").tobytes())
        try:
            resp = self.dg.post("https://api.deepgram.com/v1/listen",
                                params={"model": "nova-3", "language": "en", "punctuate": "true"},
                                data=buf.getvalue(), timeout=30)
            if resp.status_code != 200:
                raise RuntimeError(f"Deepgram {resp.status_code}: {resp.text[:200]}")
            text = resp.json()["results"]["channels"][0]["alternatives"][0]["transcript"].strip()
            el = time.perf_counter() - start
            print(f"\nYou: {text}\n[STT] {el:.2f}s")
            return text, el, None
        except Exception as e:                # noqa: BLE001
            print(f"[STT ERROR] {e}")
            return "", time.perf_counter() - start, str(e)

    # ---- offline "stop" while a move runs --------------------------------------
    def stop_listener(self):
        """While a move tool runs, listen (offline) for 'stop' - no wake word."""
        while True:
            mcp.moving.wait()
            with self.mic_lock:
                try:
                    self.mic.start()
                    self.stop_rec.Reset()
                    while mcp.moving.is_set():
                        chunk = self.read_block()
                        if self.stop_rec.AcceptWaveform(chunk.tobytes()):
                            text = json.loads(self.stop_rec.Result()).get("text", "")
                        else:
                            text = json.loads(self.stop_rec.PartialResult()).get("partial", "")
                        if re.search(r"\b(stop|halt|freeze)\b", text):
                            print("\n[STOP] heard 'stop' during a move")
                            threading.Thread(target=mcp.call, args=("stop", {}, 5),
                                             daemon=True).start()
                            speaker.interrupt()
                            self.stop_rec.Reset()
                            time.sleep(0.5)
                finally:
                    try:
                        self.mic.stop()
                    except Exception:         # noqa: BLE001
                        pass


NAME_RE = r"(?:max|mac|macs|maxx|marks|mags)"
HAS_WAKE_RE = re.compile(rf"\b{NAME_RE}\b", re.I)
STRIP_WAKE_RE = re.compile(rf"^\W*(?:(?:hey|hi|hay|okay|ok)\W+)?{NAME_RE}\b\W*", re.I)


def strip_wake(text):
    return STRIP_WAKE_RE.sub("", text, count=1).strip()


def listen_for_command(ears: Ears, wake_needed: bool):
    """Return (command, stt_latency, speech_end, stt_error) or None."""
    with ears.mic_lock:
        stt_total = 0.0
        try:
            ears.mic.start()
            if wake_needed:
                pre = ears.wait_for_wake_word()
                print("[WAKE] Hey Max detected")
                ears.warm_up()
                hub_led("listening")
                got = ears.capture(initial=pre)
            else:
                ears.warm_up()
                hub_led("listening")
                print("\n[LISTENING] Go ahead... (follow-up)")
                got = ears.capture(start_timeout=config.FOLLOWUP_SECONDS)
            if got is None:
                return None
            text, lat, err, speech_end = got
            stt_total += lat
            if not text:
                return None
            if wake_needed:
                if not HAS_WAKE_RE.search(text[:30]):
                    print("[WAKE] False alarm, ignored.")
                    return None
                command = strip_wake(text)
                if not command:                       # only "Hey Max" -> chime, listen
                    hub_led("listening")
                    speaker.play(speaker.CHIME)
                    ears.mic.start()
                    got = ears.capture(start_timeout=COMMAND_TIMEOUT)
                    if got is None:
                        return None
                    text, lat, err, speech_end = got
                    stt_total += lat
                    command = strip_wake(text)
            else:
                command = strip_wake(text)
            return (command, stt_total, speech_end, err) if command else None
        finally:
            try:
                ears.mic.stop()
            except Exception:                 # noqa: BLE001
                pass


# ============================================================
# LLM with tools -> sentences -> TTS
# ============================================================
SENT_END = re.compile(r"(?<=[.!?])\s+|\n+")


def split_sentences(buf):
    parts = SENT_END.split(buf)
    if len(parts) == 1:
        return [], buf
    complete, rest = parts[:-1], parts[-1]
    out, carry = [], ""
    for p in complete:
        carry = f"{carry} {p}".strip()
        if len(carry) >= MIN_CHUNK_CHARS:
            out.append(carry)
            carry = ""
    return out, (f"{carry} {rest}".strip() if carry else rest)


def early_flush(buf):
    if len(buf) >= EARLY_FLUSH_CHARS:
        cut = buf.rfind(", ", 0, EARLY_FLUSH_CHARS + 20)
        if cut > 0:
            return buf[:cut + 1].strip(), buf[cut + 2:]
    return None, buf


def run_tool(name: str, args: dict, tool_log: list, move_log: list, ack: bool = True) -> dict:
    print(f"\n[TOOL] {name}({json.dumps(args)})")
    ack = ACKS.get(name) if ack else None
    if ack:                                    # instant, pre-made: no waiting in silence
        speaker.say(ack)
    if name in MOVE_TOOLS:
        hub_led("processing")
    res = mcp.call(name, args, timeout=60)
    print(f"[TOOL] -> {json.dumps(res)[:200]}")
    tool_log.append(f"{name}({json.dumps(args)})")
    if name in MOVE_TOOLS:
        move_log.append(f"{name}:{res.get('result', res.get('error'))}")
    return res


def respond_native(messages: list, t0: float, stats: dict, force_tool: bool = False):
    """OpenAI-style tool calling with streaming. Returns the spoken answer.
    force_tool: the user asked to move, so the first round must call a tool."""
    answer = ""
    for _round in range(config.LLM_MAX_TOOL_ROUNDS + 1):
        last_round = _round == config.LLM_MAX_TOOL_ROUNDS
        kwargs = dict(model=config.APINEX_MODEL, messages=messages,
                      max_tokens=config.MAX_TOKENS, stream=True)
        if not last_round and mcp.tools_openai:
            kwargs.update(tools=mcp.tools_openai,
                          tool_choice="required" if force_tool and _round == 0 else "auto")
        stream = llm.chat.completions.create(**kwargs)
        content, buf, early_done, calls = "", "", False, {}
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if getattr(delta, "tool_calls", None):
                if stats["first_token"] is None:
                    stats["first_token"] = time.perf_counter() - t0
                for tc in delta.tool_calls:
                    c = calls.setdefault(tc.index or 0, {"id": "", "name": "", "args": ""})
                    if tc.id:
                        c["id"] = tc.id
                    if tc.function:
                        c["name"] += tc.function.name or ""
                        c["args"] += tc.function.arguments or ""
            if delta.content:
                if stats["first_token"] is None:
                    stats["first_token"] = time.perf_counter() - t0
                print(delta.content, end="", flush=True)
                content += delta.content
                buf += delta.content
                if not early_done:
                    head, buf = early_flush(buf)
                    if head:
                        speaker.say(head)
                        early_done = True
                sentences, buf = split_sentences(buf)
                for s in sentences:
                    speaker.say(s)
        if buf.strip():
            speaker.say(buf.strip())
        answer += (" " if answer and content else "") + content
        if not calls:
            return answer.strip()
        call_list = [calls[i] for i in sorted(calls)]
        messages.append({"role": "assistant", "content": content or None,
                         "tool_calls": [{"id": c["id"] or f"call_{i}", "type": "function",
                                         "function": {"name": c["name"],
                                                      "arguments": c["args"] or "{}"}}
                                        for i, c in enumerate(call_list)]})
        results = []
        for i, c in enumerate(call_list):
            try:
                args = json.loads(c["args"] or "{}")
            except ValueError:
                args = {}
            res = run_tool(c["name"], args, stats["tools"], stats["moves"],
                           ack=not content and i == 0)
            results.append((c["name"], res))
            messages.append({"role": "tool", "tool_call_id": c["id"] or f"call_{i}",
                             "content": json.dumps(res)[:2000]})
        # Speed-up: `look` already returns a spoken answer. If that was the only
        # tool, say it directly instead of a second (slow) LLM round.
        if len(results) == 1 and results[0][0] == "look" and results[0][1].get("ok") \
                and results[0][1].get("description") and not content:
            desc = results[0][1]["description"]
            print(desc, end="", flush=True)
            speaker.say(desc)
            return desc
    return answer.strip()


JSON_RE = re.compile(r"\{.*\}", re.S)

# "move forward", "go back", "turn left", "back up", "reverse 2 metres"...
# On these the LLM must call a tool: the free model sometimes just *says* it moved.
MOVE_INTENT_RE = re.compile(
    r"\b(move|go|drive|turn|rotate|spin|come)\b.*\b(forwards?|backwards?|back|"
    r"left|right|around|straight)\b|\b(back up|reverse)\b", re.I)


def wants_move(text: str) -> bool:
    return bool(MOVE_INTENT_RE.search(text or ""))


def respond_json(messages: list, t0: float, stats: dict):
    """Fallback for models without tool calling: strict JSON replies."""
    tool_desc = "\n".join(f"- {t['function']['name']}: {t['function']['description'][:160]} "
                          f"args={json.dumps(t['function']['parameters'].get('properties', {}))}"
                          for t in mcp.tools_openai)
    messages[0]["content"] += (
        "\n\nReply ONLY with one JSON object: either {\"tool\": \"<name>\", \"args\": {...}} "
        "to use a tool, or {\"say\": \"<what to say aloud>\"}. Tools:\n" + tool_desc)
    for _ in range(config.LLM_MAX_TOOL_ROUNDS + 1):
        r = llm.chat.completions.create(model=config.APINEX_MODEL, messages=messages,
                                        max_tokens=max(config.MAX_TOKENS, 120))
        if stats["first_token"] is None:
            stats["first_token"] = time.perf_counter() - t0
        text = (r.choices[0].message.content or "").strip()
        m = JSON_RE.search(text)
        try:
            obj = json.loads(m.group(0)) if m else {"say": text}
        except ValueError:
            obj = {"say": text}
        if "tool" in obj:
            res = run_tool(str(obj["tool"]), obj.get("args") or {}, stats["tools"], stats["moves"])
            messages.append({"role": "assistant", "content": json.dumps(obj)})
            messages.append({"role": "user", "content": "TOOL RESULT: " + json.dumps(res)[:1500]})
            continue
        say = str(obj.get("say", text))
        print(say)
        speaker.say(say)
        return say
    return ""


def respond(text: str) -> tuple[str, dict]:
    t0 = time.perf_counter()
    speaker.begin_turn()
    stats = {"first_token": None, "tools": [], "moves": [], "error": None}
    messages = mem.build_messages(SYSTEM_PROMPT, text)
    print("\n[MAX] ", end="", flush=True)
    try:
        if config.LLM_TOOL_MODE == "json":
            answer = respond_json(messages, t0, stats)
        else:
            answer = respond_native(messages, t0, stats, force_tool=wants_move(text))
    except Exception as e:                    # noqa: BLE001
        stats["error"] = str(e)[:300]
        print(f"\n[LLM ERROR] {e}")
        answer = ""
    if not answer:
        answer = "Done." if stats["tools"] and not stats["error"] else \
            "Sorry, I ran into a problem. Please try again."
        speaker.say(answer)
    stats["llm_total"] = time.perf_counter() - t0
    print()
    speaker.wait()
    hub_chat("max", answer)
    if not stats["error"]:
        mem.add_message("user", text)
        mem.add_message("assistant", answer)
        threading.Thread(target=mem.maybe_summarise, args=(cheap_llm,), daemon=True).start()
    return answer, stats


def cheap_llm(prompt: str) -> str:
    """One non-streaming call for background jobs (memory summaries)."""
    r = llm.chat.completions.create(model=config.APINEX_MODEL,
                                    messages=[{"role": "user", "content": prompt}],
                                    max_tokens=300)
    return r.choices[0].message.content or ""


# ============================================================
# EVENTS from the robot -> speech (safety interrupts)
# ============================================================
state = {"busy": False, "conversation_open": False, "moves_allowed": None}


def event_thread():
    since, hub_id = None, None
    while True:
        time.sleep(0.3)
        res = hub.get("/api/events", timeout=2, since=since or 0)
        if not res.get("ok"):
            continue
        if res.get("hub_id") != hub_id:       # first contact or hub restarted:
            hub_id, since = res.get("hub_id"), res.get("latest", 0)   # skip history
            continue
        for ev in res.get("events", []):
            since = max(since, ev["id"])
            etype = ev.get("type")
            if etype in SAFETY_PHRASES and ev.get("source") == "esp32":
                print(f"\n[EVENT] {etype}")
                speaker.interrupt()
                speaker.say(SAFETY_PHRASES[etype])
                hub_chat("max", SAFETY_PHRASES[etype])
            elif etype == "face_seen" and not state["busy"] and not state["conversation_open"]:
                hello = f"Hi {ev.get('name')}!"
                speaker.say(hello)
                hub_chat("max", hello)


# ============================================================
# BLUETOOTH SPEAKER WATCHDOG
# ============================================================

def already_running_as_service() -> bool:
    """True if the systemd service is running Max and we are a second, manual copy."""
    if os.getenv("INVOCATION_ID"):            # we ARE the systemd service
        return False
    import subprocess
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", "max-robo-voice"],
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip() == "active"
    except Exception:                         # noqa: BLE001
        return False


def bt_speaker_connected(mac: str) -> bool:
    import subprocess
    try:
        return "Connected: yes" in subprocess.run(["bluetoothctl", "info", mac], capture_output=True,
                                                  text=True, timeout=5).stdout
    except Exception:                         # noqa: BLE001
        return False


def wait_for_bt_speaker(max_wait_s: float = 25.0) -> None:
    """At boot the JBL often connects a few seconds after Max is ready: wait
    (up to max_wait_s) and reconnect it, then reopen the audio output on it."""
    import subprocess
    mac = os.getenv("SPEAKER_BT_MAC", "").strip()
    script = config.PROJECT_DIR / "systemd" / "connect_speaker.sh"
    if not mac or bt_speaker_connected(mac):
        return
    print("[SPEAKER] Waiting for the Bluetooth speaker...")
    end = time.time() + max_wait_s
    while time.time() < end and not bt_speaker_connected(mac):
        if script.exists():
            subprocess.run([str(script)], capture_output=True, timeout=40)
        else:
            time.sleep(2)
    if bt_speaker_connected(mac):
        print("[SPEAKER] Bluetooth speaker connected")
        speaker.reopen.set()
    else:
        print("[SPEAKER] Speaker not connected - using the default output for now")


def speaker_watchdog(interval_s: float = 15.0) -> None:
    """If the Bluetooth speaker (SPEAKER_BT_MAC) drops - switched off, out of
    range, auto-off - keep trying to reconnect it, then make Max reopen its
    audio output on it. Uses systemd/connect_speaker.sh (same as at boot)."""
    import subprocess
    mac = os.getenv("SPEAKER_BT_MAC", "").strip()
    script = config.PROJECT_DIR / "systemd" / "connect_speaker.sh"
    if not mac or not script.exists():
        return
    was_connected = True
    while True:
        time.sleep(interval_s)
        try:
            info = subprocess.run(["bluetoothctl", "info", mac], capture_output=True,
                                  text=True, timeout=5).stdout
        except Exception:                     # noqa: BLE001
            continue
        connected = "Connected: yes" in info
        if not connected:
            if was_connected:
                print("[SPEAKER] Bluetooth speaker disconnected - trying to reconnect")
            subprocess.run([str(script)], capture_output=True, timeout=40)
            info = subprocess.run(["bluetoothctl", "info", mac], capture_output=True,
                                  text=True, timeout=5).stdout
            connected = "Connected: yes" in info
            if connected:
                print("[SPEAKER] Bluetooth speaker reconnected")
                speaker.reopen.set()
        was_connected = connected


# ============================================================
# STARTUP CHECKS + SELF-TEST GATE
# ============================================================

def describe_failed(failed: list[str]) -> str:
    names = [CHECK_NAMES.get(f, f) for f in failed]
    if not names:
        return "my body isn't answering"
    return "my " + " and ".join(names) + (" check failed" if len(names) == 1 else " checks failed")


def robot_selftest() -> tuple[bool, str]:
    st = mcp.call("get_robot_status", {}, timeout=10)
    if not st.get("ok"):
        return False, "I can't reach my robot hub"
    if not st.get("body_online"):
        return False, "my body isn't answering"
    if not st.get("selftest_passed") or st.get("moves_allowed") is False:
        return False, describe_failed(st.get("failed_checks") or [])
    return True, ""


def selftest_watch():
    """Background: re-check every SELFTEST_RETRY_S until moving is possible."""
    while True:
        time.sleep(config.SELFTEST_RETRY_S)
        ok, why = robot_selftest()
        if ok and state["moves_allowed"] is False:
            state["moves_allowed"] = True
            hub.post("/api/expression", {"name": "happy", "seconds": 3})
            msg = "Good news, my self-test passed. I can move now."
            speaker.say(msg)
            hub_chat("max", msg)
        elif not ok:
            state["moves_allowed"] = False


def startup_checks(ears) -> None:
    print("[CHECK] Running startup checks...")
    problems = []
    # Deepgram key
    if not ARGS.text:
        try:
            r = requests.get("https://api.deepgram.com/v1/projects", timeout=8,
                             headers={"Authorization": f"Token {config.DEEPGRAM_API_KEY}"})
            if r.status_code == 401:
                problems.append("my speech recognition key is not valid")
        except requests.RequestException:
            problems.append("I can't reach the speech recognition service")
    # LLM
    try:
        llm.chat.completions.create(model=config.APINEX_MODEL, max_tokens=1,
                                    messages=[{"role": "user", "content": "hi"}])
    except Exception as e:                    # noqa: BLE001
        print(f"[CHECK] LLM: {e}")
        problems.append("I can't reach my brain service")
    # camera (warning only)
    cam = (hub.get("/api/state").get("camera") or {})
    if not cam.get("connected"):
        print(f"[CHECK] Camera not connected (warning only): {cam.get('error')}")
    for p in problems:
        print(f"[CHECK] PROBLEM: {p}")
        speaker.speak(f"Warning: {p}.")
    # robot self-test gate: chat always works, moves only when it passes
    ok, why = robot_selftest()
    state["moves_allowed"] = ok
    if ok:
        print("[CHECK] Robot self-test passed")
    else:
        print(f"[CHECK] Robot self-test: {why}")
        hub.post("/api/expression", {"name": "sad", "seconds": 6})
        msg = f"Sorry, {why}, so I can't move right now. I can still chat with you."
        speaker.speak(msg)
        hub_chat("max", msg)
    threading.Thread(target=selftest_watch, daemon=True).start()


# ============================================================
# MAIN LOOP
# ============================================================

def is_exit(text):
    return re.sub(r"[^\w\s]", "", text.lower()).strip() in EXIT_COMMANDS


def handle(command: str, stt_latency: float, speech_end: float, stt_error) -> bool:
    """Process one command. Returns False to exit."""
    hub_chat("user", command)
    state["busy"] = True
    try:
        if is_exit(command):
            mcp.call("stop", {}, timeout=5)
            bye = f"Goodbye {USER}! Shutting down."
            hub.post("/api/expression", {"name": "sad", "seconds": 3})
            speaker.speak(bye)
            hub_chat("max", bye)
            save_log({"timestamp": datetime.datetime.now().isoformat(), "transcript": command,
                      "llm_response": bye, "tool_calls": "stop", "status": "EXIT"})
            return False

        if STOP_ONLY_RE.match(command):        # the one shortcut: safety first
            res = mcp.call("stop", {}, timeout=5)
            msg = "Stopping." if res.get("ok") else "I couldn't reach my motors."
            speaker.speak(msg)
            hub_chat("max", msg)
            save_log({"timestamp": datetime.datetime.now().isoformat(), "transcript": command,
                      "llm_response": msg, "tool_calls": "stop (shortcut)",
                      "status": "STOP" if res.get("ok") else "ERROR"})
            return True

        answer, st = respond(command)
        total = time.perf_counter() - speech_end
        ttfa = (speaker.first_audio - speech_end) if speaker.first_audio else 0.0
        save_log({"timestamp": datetime.datetime.now().isoformat(), "transcript": command,
                  "stt_latency_seconds": round(stt_latency, 3),
                  "llm_first_token_seconds": round(st["first_token"] or 0, 3),
                  "llm_total_seconds": round(st["llm_total"], 3),
                  "time_to_first_audio_seconds": round(ttfa, 3),
                  "total_processing_seconds": round(total, 3),
                  "llm_response": answer, "tool_calls": "; ".join(st["tools"]),
                  "move_results": "; ".join(st["moves"]),
                  "status": "ERROR" if (stt_error or st["error"]) else "SUCCESS",
                  "error": "; ".join(e for e in [stt_error, st["error"]] if e)})
        print(f"[TIMING] STT {stt_latency:.2f}s · LLM first token {st['first_token'] or 0:.2f}s"
              f" · total {st['llm_total']:.2f}s · speech end -> voice {ttfa:.2f}s")
        return True
    finally:
        state["busy"] = False
        hub_led("idle")


def main():
    global ARGS, speaker, mem
    ap = argparse.ArgumentParser(description="MAX ROBO voice assistant v2")
    ap.add_argument("--text", action="store_true", help="type commands instead of speaking")
    ap.add_argument("--mute", action="store_true", help="no audio output (print replies)")
    ap.add_argument("--wipe-memory", action="store_true", help="delete Max's memory and exit")
    ARGS = ap.parse_args()
    # Everything printed or logged also goes to data/logs/voice.log
    from logs import LOG_FILES, Tee
    sys.stdout = Tee(sys.stdout, LOG_FILES["voice"])
    sys.stderr = Tee(sys.stderr, LOG_FILES["voice"])
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr,
                        format="[%(name)s] %(levelname)s %(message)s")
    print(f"===== voice loop started (log: {LOG_FILES['voice']}) =====")

    if not ARGS.text and not ARGS.wipe_memory and already_running_as_service():
        sys.exit("Max is already running (auto-start service), and it is using the microphone.\n"
                 "  Talk to it: just say 'Hey Max'.\n"
                 "  To run it here instead: systemctl --user stop max-robo-voice   (then run again)")

    if not config.APINEX_API_KEY or (not ARGS.text and not config.DEEPGRAM_API_KEY):
        sys.exit("Missing APINEX_API_KEY / DEEPGRAM_API_KEY in ~/max-robo/.env")

    mem = Memory()
    if ARGS.wipe_memory:
        if input("Delete ALL of Max's memory? Type YES: ").strip() == "YES":
            mem.wipe()
            print("Memory wiped.")
        return

    initialize_log()
    backup = mem.auto_backup(config.DATA_DIR / "backups")
    if mem.store_conversations:
        print(f"[MEMORY] Keeping the last {mem.keep_conversations} conversations: "
              f"{len(mem.conversations())} saved ({mem.message_count()} messages), "
              f"{len(mem.facts())} facts")
    else:
        print(f"[MEMORY] Conversations are NOT saved (RAM only). {len(mem.facts())} saved facts.")
    speaker = Speaker(mute=ARGS.mute)
    speaker.preload(list(ACKS.values()) + list(SAFETY_PHRASES.values()) +
                    [GREETING, "Stopping.", "Done.", f"Goodbye {USER}! Shutting down.",
                     "Sorry, I ran into a problem. Please try again.",
                     "I couldn't reach my motors."])

    print("[MCP] Starting robot tools (mcp_server.py)...")
    if mcp.start():
        print(f"[MCP] {len(mcp.tool_names)} tools: {', '.join(mcp.tool_names)}")
        print(f"[MCP] LLM tool mode: {config.LLM_TOOL_MODE}")
    else:
        print(f"[MCP] Robot tools unavailable ({mcp.error}) - chat only")

    ears = None
    if not ARGS.text:
        try:
            ears = Ears()
        except ValueError as e:
            sys.exit(f"Microphone '{config.MIC_DEVICE}' not found or busy ({e}).\n"
                     "  Is it plugged in? Is another copy of Max running? Check: python -m sounddevice")
        threading.Thread(target=ears.stop_listener, daemon=True).start()
    threading.Thread(target=event_thread, daemon=True).start()
    if not ARGS.mute:
        threading.Thread(target=speaker_watchdog, name="bt-watchdog", daemon=True).start()

    print("=" * 50 + "\nMAX ROBO v2 VOICE ASSISTANT\n" + "=" * 50)
    startup_checks(ears)
    if ears:
        ears.calibrate()

    hub_led("idle")
    if not ARGS.mute:
        wait_for_bt_speaker()                  # so the greeting isn't lost at boot
    hub.post("/api/expression", {"name": "happy", "seconds": 3})
    print(f"\n[MAX] {GREETING}")
    speaker.speak(GREETING)
    hub_chat("max", GREETING)

    if ARGS.text:
        mem.start_conversation()               # one typing session = one conversation
    try:
        while True:
            if ARGS.text:
                try:
                    command = input("\nYou: ").strip()
                except EOFError:
                    break
                if not command:
                    continue
                if not handle(command, 0.0, time.perf_counter(), None):
                    break
                continue

            if not state["conversation_open"]:
                print("\n[IDLE] Say 'Hey Max'...")
            result = listen_for_command(ears, wake_needed=not state["conversation_open"])
            if result is None:
                state["conversation_open"] = False
                hub_led("idle")
                continue
            if not state["conversation_open"]:
                mem.start_conversation()       # "Hey Max" after idle = new conversation
            if not handle(*result):
                break
            speaker.play(speaker.MURMUR)
            state["conversation_open"] = True
    except KeyboardInterrupt:
        print("\n[MAX] Stopped by user.")
    finally:
        mcp.call("stop", {}, timeout=5)
        hub_led("idle")
        mcp.close()
        try:
            mem.auto_backup(config.DATA_DIR / "backups")
        except Exception:                     # noqa: BLE001
            pass
        if ears:
            try:
                ears.mic.close()
            except Exception:                 # noqa: BLE001
                pass
    print(f"\nMAX ROBO terminated. Log: {config.LOG_FILE}")


if __name__ == "__main__":
    main()
