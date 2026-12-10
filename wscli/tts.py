"""Khonshu's voice: local neural TTS (Piper) with natural Indian English delivery.

The preferred voice is an Indian English Piper model, ``en_IN-spicor-medium``.
Long responses are normalized for spoken delivery and pipelined sentence by
sentence so the first sentence starts playing quickly. Everything stays local.
"""
from __future__ import annotations

import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path

from .util import DATA, HOME, STATE, ensure_dirs, run, which

PIPER_ROOT = DATA / "piper" / "piper"
PIPER_BIN = PIPER_ROOT / "piper"
VOICE_DIR = DATA / "piper" / "voices"
DEFAULT_VOICE = "en_IN-spicor-medium"
SPEAK_DIR = STATE / "tts"

_lock = threading.Lock()
_speaking = threading.Event()
_stop_event = threading.Event()
_current: subprocess.Popen | None = None
_last_spoke_end = 0.0

_SYMBOL_CHARS = re.compile(r"[\U00010000-\U0010ffff☾🛡🤖⚠✅❌📡🍯🔒📓⚙🌐⏳●○•·→←↑↓▣]+")


def voices() -> list[dict]:
    """Return every installed Piper voice, preferred Indian English first."""
    ensure_dirs()
    found = []
    if VOICE_DIR.exists():
        for path in sorted(VOICE_DIR.glob("*.onnx")):
            config = path.with_suffix(path.suffix + ".json")
            found.append({
                "name": path.stem,
                "path": str(path),
                "config": str(config) if config.exists() else "",
                "indian": path.stem.startswith("en_IN"),
            })
    found.sort(key=lambda item: (not item["indian"], item["name"]))
    return found


def _voice_path(name: str = "") -> Path | None:
    wanted = (name or DEFAULT_VOICE).strip()
    candidates = voices()
    for item in candidates:
        if item["name"] == wanted:
            return Path(item["path"])
    for item in candidates:
        if wanted and wanted in item["name"]:
            return Path(item["path"])
    return Path(candidates[0]["path"]) if candidates else None


def _piper_env() -> dict:
    env = os.environ.copy()
    libs = str(PIPER_BIN.parent)
    old = env.get("LD_LIBRARY_PATH", "")
    env["LD_LIBRARY_PATH"] = f"{libs}:{old}" if old else libs
    env.setdefault("ESPEAK_DATA_PATH", str(PIPER_BIN.parent / "espeak-ng-data"))
    return env


def backend() -> str:
    """Best available local speech backend."""
    if PIPER_BIN.exists() and _voice_path():
        return "piper"
    if which("spd-say"):
        return "spd-say"
    if which("espeak-ng"):
        return "espeak-ng"
    return "none"


def _player() -> str | None:
    for name in ("pw-play", "paplay", "aplay"):
        if which(name):
            return name
    return None


def _simplify_path(match: re.Match) -> str:
    raw = match.group(0).rstrip(".,;:!?)")
    trail = match.group(0)[len(raw):]
    home_str = str(HOME)
    if raw == home_str or raw == "~":
        return f"home folder{trail}"
    if raw.startswith(home_str + "/"):
        rel = raw[len(home_str) + 1:]
    elif raw.startswith("~/"):
        rel = raw[2:]
    else:
        parts = [p for p in raw.split("/") if p]
        rel = "/".join(parts[-2:]) if len(parts) > 2 else "/".join(parts)
    if rel.startswith("Projects/"):
        rest = rel[len("Projects/"):].replace("/", " ")
        return f"{rest} in Projects{trail}"
    return rel.replace("/", " ") + trail


def prepare_speech_text(text: str) -> str:
    """Normalize CLI/markdown/path text into clean, natural spoken English."""
    clean = (text or "").strip()
    if not clean:
        return ""
    clean = re.sub(r"```[a-zA-Z0-9_-]*\n?", " ", clean)
    clean = clean.replace("`", "").replace("**", "").replace("__", "")
    clean = _SYMBOL_CHARS.sub(" ", clean)
    # Shorten URLs to domain names so Piper doesn't spell query strings.
    clean = re.sub(r"https?://([^\s/]+)(?:/[^\s]*)?", r"\1", clean)
    # Convert filesystem paths into natural folder phrases.
    home_esc = re.escape(str(HOME))
    clean = re.sub(rf"(?:{home_esc}|~)(?:/[A-Za-z0-9._-]+)+", _simplify_path, clean)
    clean = re.sub(r"(?<!\w)/(?:tmp|var|etc|usr|opt|home)(?:/[A-Za-z0-9._-]+)+",
                   _simplify_path, clean)
    # Naturalize scores and short time units.
    clean = re.sub(r"\b(\d+)\s*/\s*(\d+)\b", r"\1 out of \2", clean)
    clean = re.sub(r"\b(\d+)\s*%", r"\1 percent", clean)
    clean = re.sub(r"\b(\d+)h\b", r"\1 hours", clean)
    clean = re.sub(r"\b(\d+)m\b", r"\1 minutes", clean)
    clean = re.sub(r"\b(\d+)s\b", r"\1 seconds", clean)
    clean = clean.replace("&", " and ")
    clean = re.sub(r"([A-Za-z])-([A-Za-z])", r"\1 \2", clean)
    clean = clean.replace("_", " ")
    clean = " ".join(clean.split())
    if clean and clean[-1] not in ".!?":
        clean += "."
    return clean


def _split_sentences(text: str, max_chars: int = 210) -> list[str]:
    """Split text into sentence-sized chunks for responsive streaming speech."""
    parts = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    chunks: list[str] = []
    for part in parts:
        if len(part) <= max_chars:
            chunks.append(part)
            continue
        words = part.split()
        cur: list[str] = []
        cur_len = 0
        for word in words:
            if cur and cur_len + len(word) + 1 > max_chars:
                chunks.append(" ".join(cur))
                cur = [word]
                cur_len = len(word)
            else:
                cur.append(word)
                cur_len += len(word) + (1 if cur_len else 0)
        if cur:
            chunks.append(" ".join(cur))
    return chunks or ([text] if text else [])


def _play(path: Path, timeout: float = 60) -> None:
    global _current
    player = _player()
    if not player or _stop_event.is_set():
        return
    _current = subprocess.Popen(
        [player, str(path)], stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        _current.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _current.terminate()
        try:
            _current.wait(timeout=3)
        except subprocess.TimeoutExpired:
            _current.kill()
    finally:
        _current = None


def _synth_piper(text: str, model: Path, rate: float, out: Path) -> bool:
    try:
        length_scale = max(0.6, min(1.6, 1.0 / max(0.4, float(rate or 1.0))))
    except (TypeError, ValueError):
        length_scale = 1.0
    result = run(
        [
            str(PIPER_BIN),
            "--model", str(model),
            "--output_file", str(out),
            "--length_scale", f"{length_scale:.3f}",
            "--noise_scale", "0.667",
            "--noise_w", "0.80",
            "--sentence_silence", "0.22",
        ],
        input_text=text, timeout=120, env=_piper_env(),
    )
    return result.returncode == 0 and out.exists() and out.stat().st_size >= 200


def _unlink_quiet(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


def _speak_piper(text: str, voice: str, rate: float) -> bool:
    model = _voice_path(voice)
    if not model or not PIPER_BIN.exists():
        return False
    ensure_dirs()
    SPEAK_DIR.mkdir(parents=True, exist_ok=True)
    chunks = _split_sentences(text)
    if not chunks:
        return False

    if len(chunks) == 1:
        out = SPEAK_DIR / f"say-{os.getpid()}-{int(time.time() * 1000)}.wav"
        try:
            if not _synth_piper(chunks[0], model, rate, out):
                return False
            _play(out)
            return True
        finally:
            _unlink_quiet(out)

    # Pipeline synthesis ahead of playback so multi-sentence replies have no gaps.
    ready: queue.Queue[Path | None] = queue.Queue(maxsize=2)
    any_ok = [False]

    def producer() -> None:
        try:
            for idx, chunk in enumerate(chunks):
                if _stop_event.is_set():
                    break
                out = SPEAK_DIR / f"say-{os.getpid()}-{int(time.time() * 1000)}-{idx}.wav"
                if _synth_piper(chunk, model, rate, out):
                    any_ok[0] = True
                    ready.put(out)
                else:
                    _unlink_quiet(out)
        finally:
            ready.put(None)

    worker = threading.Thread(target=producer, daemon=True)
    worker.start()
    while True:
        wav = ready.get()
        if wav is None:
            break
        try:
            if not _stop_event.is_set():
                _play(wav)
        finally:
            _unlink_quiet(wav)
    worker.join(timeout=2)
    return any_ok[0]


def _speak_spd(text: str, rate: float) -> bool:
    if not which("spd-say"):
        return False
    try:
        speed = int((float(rate or 1.0) - 1.0) * 100)
    except (TypeError, ValueError):
        speed = 0
    result = run([
        "spd-say", "-w", "-l", "en", "-t", "male1",
        "-r", str(max(-50, min(50, speed))), text[:800],
    ], timeout=90)
    return result.returncode == 0


def _speak_espeak(text: str, rate: float) -> bool:
    if not which("espeak-ng"):
        return False
    try:
        speed = int(165 * max(0.6, min(1.6, float(rate or 1.0))))
    except (TypeError, ValueError):
        speed = 165
    result = run([
        "espeak-ng", "-v", "en-gb", "-s", str(speed), "-p", "42", text[:800],
    ], timeout=90)
    return result.returncode == 0


def speak(text: str, voice: str = "", rate: float = 1.0) -> bool:
    """Speak *text* synchronously. Returns True when audio was produced."""
    global _last_spoke_end
    spoken = prepare_speech_text(text)
    if not spoken:
        return False
    _stop_event.clear()
    _speaking.set()
    try:
        with _lock:
            kind = backend()
            if kind == "piper":
                if _speak_piper(spoken, voice, rate):
                    return True
                kind = "spd-say"
            if kind == "spd-say" and _speak_spd(spoken, rate):
                return True
            if _speak_espeak(spoken, rate):
                return True
            return False
    finally:
        _last_spoke_end = time.time()
        _speaking.clear()


def speak_async(text: str, voice: str = "", rate: float = 1.0) -> threading.Thread:
    """Speak without blocking the microphone loop."""
    thread = threading.Thread(target=speak, args=(text, voice, rate), daemon=True)
    thread.start()
    return thread


def is_speaking() -> bool:
    return _speaking.is_set()


def last_spoke_age() -> float:
    """Seconds elapsed since speech playback last ended."""
    if _speaking.is_set():
        return 0.0
    if not _last_spoke_end:
        return 9999.0
    return max(0.0, time.time() - _last_spoke_end)


def stop() -> None:
    global _current
    _stop_event.set()
    if _current and _current.poll() is None:
        try:
            _current.terminate()
        except OSError:
            pass


def status() -> dict:
    model = _voice_path()
    player = _player()
    return {
        "backend": backend(),
        "piper": str(PIPER_BIN) if PIPER_BIN.exists() else "",
        "voice": model.stem if model else "",
        "voice_path": str(model) if model else "",
        "player": player or "",
        "voices": voices(),
        "indian_voice": bool(model and model.stem.startswith("en_IN")),
    }
