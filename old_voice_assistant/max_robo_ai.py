import os
import io
import re
import sys
import csv
import json
import time
import wave
import queue
import threading
import datetime
from collections import deque
 
import numpy as np
import sounddevice as sd
import requests
from dotenv import load_dotenv
from openai import OpenAI
from piper import PiperVoice
 
try:
    from piper import SynthesisConfig     # piper-tts >= 1.3
except ImportError:
    SynthesisConfig = None
 
# ============================================================
# CONFIGURATION
# ============================================================
 
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(BASE_DIR)                     # ~/max-robo
MODELS_DIR = os.path.join(PROJECT_DIR, "models")           # shared with max_v2
load_dotenv(os.path.join(PROJECT_DIR, ".env"))
 
# === ROBOT CONTROL INTEGRATION ===
# Imported AFTER load_dotenv() on purpose: robot_control reads ROBOT_* settings
# (ROBOT_WIFI_IFACE, ROBOT_DEFAULT_SPEED, ...) from the environment at import
# time, so the .env values only apply if they are loaded first.
# Both files must sit next to this one in ~/maxrobo.
import robot_control
from voice_commands import handle_voice_command
# === END ROBOT CONTROL INTEGRATION ===
 
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY")
APINEX_API_KEY = os.getenv("APINEX_API_KEY")
APINEX_BASE_URL = os.getenv("APINEX_BASE_URL", "https://api.apinex.bond/v1")
APINEX_MODEL = os.getenv("APINEX_MODEL", "free/gpt-6-luna")
 
USER_NAME = os.getenv("USER_NAME", "Rinku")
GREETING = f"Hey {USER_NAME}, how can I help you?"
 
PIPER_MODEL = os.path.join(MODELS_DIR, "piper", "en_US-amy-medium.onnx")
VOSK_MODEL = os.path.join(MODELS_DIR, "vosk", "vosk-model-small-en-us-0.15")
 
# Devices, matched by name (IDs change between reboots). See `python -m sounddevice`.
MIC_DEVICE_ID = "USB PnP"
SPEAKER_DEVICE_ID = "default"      # follows the system default (JBL Bluetooth)
# SPEAKER_DEVICE_ID = "Headphones" # Pi 3.5 mm jack
 
SAMPLE_RATE = 16000
CHANNELS = 1
BLOCK_DURATION = 0.05
 
# Voice detection (auto-calibrated to your room at startup)
MIN_THRESHOLD = 300               # never go below this RMS
THRESHOLD_FACTOR = 3.0            # start-of-speech threshold = noise floor x this
FIXED_THRESHOLD = os.getenv("SILENCE_THRESHOLD")   # set in .env to force a value
 
# Recording. Set these in .env to tune without editing code.
SILENCE_DURATION = float(os.getenv("SILENCE_DURATION", "1.5"))  # pause that ends your command
MAX_RECORDING_DURATION = 20       # longest single command, in seconds
MIN_SPEECH_DURATION = 0.3
PRE_ROLL_BLOCKS = 6
TAIL_BLOCKS = 4
DEBUG_LEVELS = os.getenv("DEBUG_LEVELS") == "1"   # set DEBUG_LEVELS=1 in .env to print mic levels
 
# Siri-style behaviour
WAKE_RING_SECONDS = 2.0           # audio kept so the wake phrase isn't lost
COMMAND_TIMEOUT = 6.0             # after "Hey Max" alone, wait this long for the command
FOLLOWUP_SECONDS = 6.0            # after an answer, keep listening without the wake word
WAKE_GRAMMAR = ["hey max", "hey mac", "hi max", "hay max", "[unk]"]
 
MAX_HISTORY_TURNS = 10
MAX_TOKENS = 60                   # shorter answers finish sooner
MIN_CHUNK_CHARS = 12
EARLY_FLUSH_CHARS = 50            # speak at a comma once this many chars arrive
LENGTH_SCALE = 1.0                # speech speed: <1.0 faster, >1.0 slower
 
LOG_FILE = os.path.join(BASE_DIR, "max_robo_logs.csv")
 
if not DEEPGRAM_API_KEY or not APINEX_API_KEY:
    sys.exit("Missing DEEPGRAM_API_KEY or APINEX_API_KEY in .env")
 
 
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
 
 
MIC_RATE = int(sd.query_devices(MIC_DEVICE_ID, "input")["default_samplerate"])
 
# ============================================================
# CLIENTS
# ============================================================
 
client = OpenAI(api_key=APINEX_API_KEY, base_url=APINEX_BASE_URL,
                timeout=20, max_retries=0)   # no retries, so a slow call can't double the wait
 
dg_session = requests.Session()
dg_session.headers.update({
    "Authorization": f"Token {DEEPGRAM_API_KEY}",
    "Content-Type": "audio/wav",
})
DG_URL = "https://api.deepgram.com/v1/listen"
DG_PARAMS = {"model": "nova-3", "language": "en", "punctuate": "true"}
 
SYSTEM_PROMPT = (
    f"You are MAX ROBO, a friendly voice assistant robot talking to {USER_NAME}. "
    "Your replies are spoken aloud: answer in one or two short, natural sentences. "
    "No markdown, lists, emojis or special symbols. If you don't know, say so."
)
history = []
 
# ============================================================
# WAKE WORD (offline, Vosk) - nothing leaves the Pi until "Hey Max"
# ============================================================
 
try:
    from vosk import Model, KaldiRecognizer, SetLogLevel
except ImportError:
    sys.exit("Vosk not installed. Run: pip install vosk")
 
if not os.path.isdir(VOSK_MODEL):
    sys.exit(
        f"Wake-word model not found: {VOSK_MODEL}\n"
        "cd models && wget https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip "
        "&& unzip vosk-model-small-en-us-0.15.zip && rm vosk-model-small-en-us-0.15.zip"
    )
 
SetLogLevel(-1)
print("Loading wake-word model...")
wake_rec = KaldiRecognizer(Model(VOSK_MODEL), SAMPLE_RATE, json.dumps(WAKE_GRAMMAR))
 
WAKE_DETECT_RE = re.compile(r"\b(?:hey|hi|hay)\s+(?:max|mac|macs)\b")
NAME_RE = r"(?:max|mac|macs|maxx|marks|mags)"
HAS_WAKE_RE = re.compile(rf"\b{NAME_RE}\b", re.I)
STRIP_WAKE_RE = re.compile(rf"^\W*(?:(?:hey|hi|hay|okay|ok)\W+)?{NAME_RE}\b\W*", re.I)
 
 
def strip_wake(text):
    return STRIP_WAKE_RE.sub("", text, count=1).strip()
 
 
# ============================================================
# PIPER (loaded once) + SOUNDS
# ============================================================
 
if not os.path.exists(PIPER_MODEL):
    sys.exit(f"Piper model not found: {PIPER_MODEL}")
 
print("Loading voice model...")
voice = PiperVoice.load(PIPER_MODEL)
TTS_RATE = voice.config.sample_rate
 
 
def clean_for_speech(text):
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[*_`#>~|]", "", text)
    return re.sub(r"\s+", " ", text).strip()
 
 
def synth(text):
    text = clean_for_speech(text)
    if not text:
        return np.zeros(0, dtype=np.int16)
    if hasattr(voice, "synthesize_wav"):          # piper-tts >= 1.3
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            if SynthesisConfig:
                voice.synthesize_wav(text, wf,
                                     syn_config=SynthesisConfig(length_scale=LENGTH_SCALE))
            else:
                voice.synthesize_wav(text, wf)
        buf.seek(0)
        with wave.open(buf, "rb") as wf:
            return np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
    # piper-tts 1.2.x
    raw = b"".join(voice.synthesize_stream_raw(text, length_scale=LENGTH_SCALE))
    return np.frombuffer(raw, dtype=np.int16)
 
 
def make_murmur(sr, duration=0.45):
    """Soft low 'hmm': 'I'm done, you can talk again'."""
    t = np.linspace(0, duration, int(sr * duration), endpoint=False)
    freq = 150 + 10 * np.sin(2 * np.pi * 5 * t)
    phase = 2 * np.pi * np.cumsum(freq) / sr
    sig = np.sin(phase) + 0.5 * np.sin(2 * phase) + 0.25 * np.sin(3 * phase)
    sig *= np.sin(np.pi * t / duration) ** 2
    sig = sig / np.max(np.abs(sig)) * 0.22
    return (sig * 32767).astype(np.int16)
 
 
def make_chime(sr):
    """Two quick rising blips: 'I heard you, go ahead'."""
    def blip(f, d=0.09):
        t = np.linspace(0, d, int(sr * d), endpoint=False)
        return np.sin(2 * np.pi * f * t) * np.sin(np.pi * t / d)
    sig = np.concatenate([blip(660), blip(880)]) * 0.25
    return (sig * 32767).astype(np.int16)
 
 
MURMUR = make_murmur(TTS_RATE)
CHIME = make_chime(TTS_RATE)
 
# ============================================================
# PIPELINE: LLM text -> TTS thread -> playback thread
# ============================================================
 
tts_q = queue.Queue()
play_q = queue.Queue()
timing = {"first_audio": None}
last_audio_end = {"t": 0.0}
 
 
def tts_worker():
    while True:
        text = tts_q.get()
        try:
            if text is None:
                return
            audio = synth(text)
            if len(audio):
                play_q.put(audio)
        except Exception as e:
            print(f"[TTS ERROR] {e}")
        finally:
            tts_q.task_done()
 
 
def open_output():
    try:
        s = sd.OutputStream(samplerate=TTS_RATE, channels=1, dtype="int16",
                            device=SPEAKER_DEVICE_ID)
        return s, TTS_RATE
    except Exception:
        rate = int(sd.query_devices(SPEAKER_DEVICE_ID, "output")["default_samplerate"])
        print(f"[AUDIO] Speaker needs {rate} Hz, converting.")
        s = sd.OutputStream(samplerate=rate, channels=1, dtype="int16",
                            device=SPEAKER_DEVICE_ID)
        return s, rate
 
 
def playback_worker():
    stream, out_rate = open_output()
    with stream as out:
        while True:
            audio = play_q.get()
            try:
                if audio is None:
                    return
                if timing["first_audio"] is None:
                    timing["first_audio"] = time.perf_counter()
                audio = resample(audio, TTS_RATE, out_rate)
                # Bluetooth speakers sleep when idle and clip the first word:
                # add a short silent lead-in only after a quiet spell.
                if time.time() - last_audio_end["t"] > 4:
                    audio = np.concatenate(
                        [np.zeros(int(out_rate * 0.15), dtype=np.int16), audio])
                out.write(audio.reshape(-1, 1))
                last_audio_end["t"] = time.time()
            except Exception as e:
                print(f"[PLAYBACK ERROR] {e}")
            finally:
                play_q.task_done()
 
 
def wait_for_audio(tail=0.05):
    tts_q.join()
    play_q.join()
    time.sleep(tail)
 
 
def speak(text):
    timing["first_audio"] = None
    tts_q.put(text)
    wait_for_audio()
 
 
def play_sound(sound):
    play_q.put(sound)
    wait_for_audio()
 
 
# ============================================================
# CSV LOGGING
# ============================================================
 
LOG_COLUMNS = [
    "timestamp", "transcript", "stt_latency_seconds",
    "llm_first_token_seconds", "llm_total_seconds",
    "time_to_first_audio_seconds", "total_processing_seconds",
    "llm_response", "status", "error",
]
 
 
def initialize_log():
    if os.path.exists(LOG_FILE):
        with open(LOG_FILE, encoding="utf-8") as f:
            header = f.readline().strip().split(",")
        if header == LOG_COLUMNS:
            return
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        os.replace(LOG_FILE, LOG_FILE.replace(".csv", f"_old_{stamp}.csv"))
    with open(LOG_FILE, "w", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=LOG_COLUMNS).writeheader()
 
 
def save_log(data):
    row = {k: data.get(k, "") for k in LOG_COLUMNS}
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=LOG_COLUMNS).writerow(row)
 
 
# ============================================================
# MICROPHONE: calibration, wake word, command recording
# ============================================================
 
state = {"floor": 100.0, "threshold": float(MIN_THRESHOLD)}
 
 
def update_threshold():
    state["threshold"] = max(MIN_THRESHOLD, state["floor"] * THRESHOLD_FACTOR)
 
 
def read_block(mic, block_size):
    data, _ = mic.read(block_size)
    return resample(data[:, 0].copy(), MIC_RATE, SAMPLE_RATE)
 
 
def calibrate(mic, seconds=1.2):
    """Measure the room's background noise so the threshold fits this mic."""
    if FIXED_THRESHOLD:
        state["threshold"] = float(FIXED_THRESHOLD)
        print(f"[MIC] Using fixed threshold {state['threshold']:.0f}")
        return
    print("[MIC] Calibrating background noise - stay quiet for a second...")
    block_size = int(MIC_RATE * BLOCK_DURATION)
    mic.start()
    levels = [rms(read_block(mic, block_size))
              for _ in range(int(seconds / BLOCK_DURATION))]
    mic.stop()
    state["floor"] = float(np.median(levels))
    update_threshold()
    print(f"[MIC] Noise floor {state['floor']:.0f}, voice threshold {state['threshold']:.0f}")
 
 
def wait_for_wake_word(mic):
    """Idle: listen locally for 'Hey Max'. Returns audio containing the phrase."""
    block_size = int(MIC_RATE * BLOCK_DURATION)
    ring = deque(maxlen=int(WAKE_RING_SECONDS / BLOCK_DURATION))
    wake_rec.Reset()
 
    while True:
        chunk = read_block(mic, block_size)
        ring.append(chunk)
 
        level = rms(chunk)
        if level < state["threshold"] and not FIXED_THRESHOLD:   # track slow noise changes
            state["floor"] = 0.995 * state["floor"] + 0.005 * level
            update_threshold()
 
        if wake_rec.AcceptWaveform(chunk.tobytes()):
            text = json.loads(wake_rec.Result()).get("text", "")
        else:
            text = json.loads(wake_rec.PartialResult()).get("partial", "")
 
        if text and WAKE_DETECT_RE.search(text):
            chunks = list(ring)
            for i, c in enumerate(chunks):                       # drop leading silence
                if rms(c) > state["threshold"]:
                    return chunks[max(0, i - PRE_ROLL_BLOCKS):]
            return chunks[-PRE_ROLL_BLOCKS * 2:]
 
 
def record_audio(mic, initial_chunks=None, start_timeout=None):
    """Record one utterance. Returns int16 audio at 16 kHz, or None.
 
    Recording starts when the voice rises above the start threshold. It keeps
    going while the level stays above the keep threshold, which sits just above
    the room's noise floor, so soft words are not mistaken for silence. It stops
    only after SILENCE_DURATION seconds with no such sound.
    """
    block_size = int(MIC_RATE * BLOCK_DURATION)
    silence_limit = int(SILENCE_DURATION / BLOCK_DURATION)
    start_threshold = state["threshold"]
    keep_threshold = max(state["floor"] * 1.8, 80)
 
    pre_roll = deque(maxlen=PRE_ROLL_BLOCKS)
    chunks, speech_started = [], False
    silent_blocks, last_loud_idx = 0, 0
    wait_start = speech_start = time.perf_counter()
 
    if initial_chunks:
        chunks = list(initial_chunks)
        speech_started = True
        last_loud_idx = len(chunks) - 1
 
    try:
        while True:
            chunk = read_block(mic, block_size)
            level = rms(chunk)
            if DEBUG_LEVELS:
                print(f"  level={level:6.0f}  keep>{keep_threshold:4.0f}  "
                      f"start>{start_threshold:4.0f}")
 
            if not speech_started:
                pre_roll.append(chunk)
                if level > start_threshold:
                    speech_started = True
                    speech_start = time.perf_counter()
                    chunks = list(pre_roll)
                    last_loud_idx = len(chunks) - 1
                    silent_blocks = 0
                    print("[VOICE DETECTED]", end=" ", flush=True)
                elif start_timeout and time.perf_counter() - wait_start > start_timeout:
                    return None
                continue
 
            chunks.append(chunk)
            if level > keep_threshold:
                silent_blocks = 0
                last_loud_idx = len(chunks) - 1
            else:
                silent_blocks += 1
 
            if silent_blocks >= silence_limit:
                print("\n[RECORDING] Speech ended.")
                break
            if time.perf_counter() - speech_start >= MAX_RECORDING_DURATION:
                print("\n[RECORDING] Maximum recording time reached.")
                break
    except Exception as e:
        print(f"[MIC ERROR] {e}")
        time.sleep(1)
        return None
 
    audio = np.concatenate(chunks[: last_loud_idx + 1 + TAIL_BLOCKS])
    if len(audio) / SAMPLE_RATE < MIN_SPEECH_DURATION:
        print("[RECORDING] Too short, ignored.")
        return None
    return audio
 
 
# ============================================================
# DEEPGRAM STT
# ============================================================
 
def to_wav_bytes(audio):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(audio.astype("<i2").tobytes())
    return buf.getvalue()
 
 
def speech_to_text(audio):
    start = time.perf_counter()
    try:
        resp = dg_session.post(DG_URL, params=DG_PARAMS,
                               data=to_wav_bytes(audio), timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(f"Deepgram {resp.status_code}: {resp.text}")
        transcript = (
            resp.json()["results"]["channels"][0]["alternatives"][0]["transcript"]
        ).strip()
        elapsed = time.perf_counter() - start
        print(f"\nYou: {transcript}")
        print(f"[STT] Latency: {elapsed:.2f}s")
        return transcript, elapsed, None
    except Exception as e:
        print(f"[STT ERROR] {e}")
        return "", time.perf_counter() - start, str(e)
 
 
# ============================================================
# SIRI-STYLE LISTENING: wake word -> command (-> follow-ups)
# ============================================================
 
def listen_for_command(mic, wake_needed):
    """Return (command, stt_latency, speech_end_time, stt_error) or None."""
    stt_total = 0.0
    try:
        mic.start()
        if wake_needed:
            pre = wait_for_wake_word(mic)
            print("[WAKE] Hey Max detected")
            audio = record_audio(mic, initial_chunks=pre)
        else:
            print("\n[LISTENING] Go ahead... (follow-up)")
            audio = record_audio(mic, start_timeout=FOLLOWUP_SECONDS)
        speech_end = time.perf_counter()
        mic.stop()
        if audio is None:
            return None
 
        text, lat, err = speech_to_text(audio)
        stt_total += lat
        if not text:
            return None
 
        if wake_needed:
            if not HAS_WAKE_RE.search(text[:30]):
                print("[WAKE] False alarm, ignored.")
                return None
            command = strip_wake(text)
 
            if not command:                       # only "Hey Max" -> chime, then listen
                play_sound(CHIME)
                print("\n[LISTENING] Yes?")
                mic.start()
                audio = record_audio(mic, start_timeout=COMMAND_TIMEOUT)
                speech_end = time.perf_counter()
                mic.stop()
                if audio is None:
                    return None
                text, lat, err = speech_to_text(audio)
                stt_total += lat
                command = strip_wake(text)
        else:
            command = strip_wake(text)
 
        if not command:
            return None
        return command, stt_total, speech_end, err
    finally:
        try:
            mic.stop()
        except Exception:
            pass
 
 
# ============================================================
# EXIT COMMANDS
# ============================================================
 
EXIT_COMMANDS = {
    "exit", "quit", "exit now", "quit now", "stop program",
    "terminate program", "goodbye", "good bye", "bye", "shut down",
}
 
 
def is_exit_command(text):
    text = re.sub(r"[^\w\s]", "", text.lower()).strip()
    return text in EXIT_COMMANDS
 
 
# ============================================================
# LLM (streaming) -> sentences -> TTS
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
    """Speak the first clause early so the robot starts talking sooner."""
    if len(buf) >= EARLY_FLUSH_CHARS:
        cut = buf.rfind(", ", 0, EARLY_FLUSH_CHARS + 20)
        if cut > 0:
            return buf[:cut + 1].strip(), buf[cut + 2:]
    return None, buf
 
 
def respond(text):
    t0 = time.perf_counter()
    timing["first_audio"] = None
 
    history.append({"role": "user", "content": text})
    del history[:-MAX_HISTORY_TURNS * 2]
 
    answer, buf, first_token, error = "", "", None, None
    early_done = False
    print("\n[MAX ROBO] ", end="", flush=True)
 
    try:
        stream = client.chat.completions.create(
            model=APINEX_MODEL,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}] + history,
            max_tokens=MAX_TOKENS,
            stream=True,
        )
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content
            if not delta:
                continue
            if first_token is None:
                first_token = time.perf_counter() - t0
            print(delta, end="", flush=True)
            answer += delta
            buf += delta
 
            if not early_done:
                head, buf = early_flush(buf)
                if head:
                    tts_q.put(head)
                    early_done = True
 
            sentences, buf = split_sentences(buf)
            for s in sentences:
                tts_q.put(s)
        if buf.strip():
            tts_q.put(buf.strip())
    except Exception as e:
        error = str(e)
        print(f"\n[LLM ERROR] {e}")
        if not answer:
            answer = "Sorry, I ran into a problem. Please try again."
            tts_q.put(answer)
 
    llm_total = time.perf_counter() - t0
    print()
 
    if error and answer.startswith("Sorry, I ran into"):
        history.pop()
    else:
        history.append({"role": "assistant", "content": answer})
 
    wait_for_audio()
    return answer, first_token or 0.0, llm_total, error
 
 
# ============================================================
# MAIN LOOP
# ============================================================
 
def main():
    initialize_log()
 
    # === ROBOT CONTROL INTEGRATION ===
    # Join the ESP32's MAX_ROBOT Wi-Fi (on wlan1 by default) and check that
    # the motor controller answers. If it fails, Max still works as a voice
    # assistant; movement commands then reply "I can't reach my motors".
    print("[ROBOT] Connecting to ESP32 motor controller...")
    if robot_control.connect():
        print("[ROBOT] Motors online")
    else:
        print("[ROBOT] Motors offline - voice assistant will still work")
    # === END ROBOT CONTROL INTEGRATION ===
 
    print("=" * 50)
    print("MAX ROBO VOICE ASSISTANT")
    print("=" * 50)
    print("\nAvailable audio devices:")
    print(sd.query_devices())
    print("\nSay 'Hey Max' to wake me. Press Ctrl+C or say 'exit' to stop.")
 
    threading.Thread(target=tts_worker, daemon=True).start()
    threading.Thread(target=playback_worker, daemon=True).start()
    threading.Thread(
        target=lambda: dg_session.get(DG_URL, timeout=10), daemon=True
    ).start()
 
    mic = sd.InputStream(samplerate=MIC_RATE, channels=CHANNELS, dtype="int16",
                         device=MIC_DEVICE_ID,
                         blocksize=int(MIC_RATE * BLOCK_DURATION))
 
    calibrate(mic)
 
    print(f"\n[MAX ROBO] {GREETING}")
    speak(GREETING)
 
    conversation_open = False
    try:
        while True:
            if not conversation_open:
                print("\n[IDLE] Say 'Hey Max'...")
 
            result = listen_for_command(mic, wake_needed=not conversation_open)
            if result is None:
                conversation_open = False
                continue
 
            command, stt_latency, speech_end, stt_error = result
 
            if is_exit_command(command):
                # === ROBOT CONTROL INTEGRATION ===
                # Stop the motors first, before the goodbye is spoken.
                robot_control.stop()
                # === END ROBOT CONTROL INTEGRATION ===
                bye = f"Goodbye {USER_NAME}! Shutting down."
                print(f"\n[MAX ROBO] {bye}")
                speak(bye)
                save_log({
                    "timestamp": datetime.datetime.now().isoformat(),
                    "transcript": command,
                    "stt_latency_seconds": round(stt_latency, 3),
                    "llm_response": "Shutdown command",
                    "status": "EXIT",
                    "error": stt_error or "",
                })
                break
 
            # === ROBOT CONTROL INTEGRATION ===
            # Movement commands ("go forward", "turn left for 2 seconds",
            # "stop", "set speed to 40 percent") are matched on YOUR words and
            # run straight away. They skip the LLM entirely: Max just speaks a
            # short confirmation. Anything else returns None and falls through
            # to respond() below, exactly as before.
            robot_reply = handle_voice_command(command)
            if robot_reply:
                print(f"\n[ROBOT] {robot_reply}")
                speak(robot_reply)
                total = time.perf_counter() - speech_end
                ttfa = (timing["first_audio"] - speech_end) if timing["first_audio"] else 0.0
                save_log({
                    "timestamp": datetime.datetime.now().isoformat(),
                    "transcript": command,
                    "stt_latency_seconds": round(stt_latency, 3),
                    "time_to_first_audio_seconds": round(ttfa, 3),
                    "total_processing_seconds": round(total, 3),
                    "llm_response": f"[ROBOT] {robot_reply}",
                    "status": "ROBOT",
                    "error": stt_error or "",
                })
                play_sound(MURMUR)          # your turn: e.g. "stop" or "turn left"
                conversation_open = True    # follow-up moves need no wake word
                continue
            # === END ROBOT CONTROL INTEGRATION ===
 
            answer, first_token, llm_total, llm_error = respond(command)
 
            total = time.perf_counter() - speech_end
            ttfa = (timing["first_audio"] - speech_end) if timing["first_audio"] else 0.0
 
            save_log({
                "timestamp": datetime.datetime.now().isoformat(),
                "transcript": command,
                "stt_latency_seconds": round(stt_latency, 3),
                "llm_first_token_seconds": round(first_token, 3),
                "llm_total_seconds": round(llm_total, 3),
                "time_to_first_audio_seconds": round(ttfa, 3),
                "total_processing_seconds": round(total, 3),
                "llm_response": answer,
                "status": "ERROR" if (stt_error or llm_error) else "SUCCESS",
                "error": "; ".join(e for e in [stt_error, llm_error] if e),
            })
 
            print("\n" + "=" * 50)
            print(f"STT                 : {stt_latency:.2f}s")
            print(f"LLM first token     : {first_token:.2f}s")
            print(f"LLM total           : {llm_total:.2f}s")
            print(f"Speech end -> voice : {ttfa:.2f}s   <- the delay you feel")
            print("=" * 50)
 
            play_sound(MURMUR)          # soft 'hmm' = your turn
            conversation_open = True    # follow-ups need no wake word for a few seconds
    except KeyboardInterrupt:
        print("\n[MAX ROBO] Stopped by user.")
    finally:
        # === ROBOT CONTROL INTEGRATION ===
        # Runs on "exit", Ctrl+C or a crash: stop the motors and end the
        # heartbeat thread. (The ESP32 watchdog also stops them within 1 s
        # if the Pi dies without getting here.)
        try:
            robot_control.robot.close()
        except Exception:
            pass
        # === END ROBOT CONTROL INTEGRATION ===
        try:
            mic.close()
        except Exception:
            pass
 
    print("\nMAX ROBO terminated.")
    print(f"Logs saved to: {LOG_FILE}")
 
 
if __name__ == "__main__":
    main()
 