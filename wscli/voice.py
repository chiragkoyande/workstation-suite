"""Khonshu voice mode: VAD capture + warm whisper.cpp STT -> local intent."""
from __future__ import annotations

import array
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import wave
from collections import deque
from pathlib import Path

from . import ai, audio_ipc, journal, timemachine, tts
from .util import (
    CONF, DATA, HOME, STATE, clock, confirm, ensure_dirs, load_json, notify,
    run, save_json, temp_file, which,
)

CONFIG_PATH = CONF / "voice.json"
WHISPER_SERVER_INFO = STATE / "whisper-server.json"
AUDIO_VENV_PYTHON = DATA / "audio-venv" / "bin" / "python"
AUDIO_SOCK = STATE / "khonshu-audio.sock"
AUDIO_WORKER_INFO = STATE / "audio-worker.json"
DEFAULT = {
    "duration": 6,
    "model": "qwen3:4b-instruct-2507-q4_K_M",
    "stt_command": "",
    "whisper_model": "",
    "stt_model": "small.en",
    "stt_device": "auto",
    "use_audio_worker": True,
    "speak_replies": True,
    "tts_voice": "en_IN-spicor-medium",
    "tts_rate": 1.0,
}
RECORD_DIR = STATE / "voice"
NO_UI = False

_SERVER_PROC: subprocess.Popen | None = None
_SERVER_META: dict = {}
_AUDIO_PROC: subprocess.Popen | None = None
_AUDIO_META: dict = {}

_HALLUCINATIONS = {
    "you", "you.", "thank you", "thank you.", "thanks for watching",
    "thanks for watching.", "thank you for watching",
    "thank you for watching.", "bye", "bye.", "goodbye", "goodbye.",
    "subscribe", "silence", "music", "applause",
    "hmm", "hm", "uh", "um", "ew", "ew.", "ah", "ah.", "oh", "oh.", "er", "mm",
}


def config() -> dict:
    cfg = dict(DEFAULT)
    kh = load_json(CONF / "khonshu.json", {}) or {}
    for key in ("stt_model", "stt_device", "use_audio_worker", "wake_model"):
        if key in kh and kh[key] != "":
            cfg[key] = kh[key]
    cfg.update(load_json(CONFIG_PATH, {}))
    return cfg


def save_config(cfg: dict) -> None:
    save_json(CONFIG_PATH, cfg)


def _zenity(args: list[str], timeout: float = 120):
    if not which("zenity"):
        return None
    return run(["zenity", *args], timeout=timeout)


def _ask_text(prompt: str) -> str:
    if NO_UI:
        try:
            return input(prompt + " ")
        except (EOFError, KeyboardInterrupt):
            return ""
    result = _zenity(["--entry", "--title=Khonshu", "--width=620", "--text", prompt])
    if result is None:
        try:
            return input(prompt + " ")
        except (EOFError, KeyboardInterrupt):
            return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _ask_yes_no(prompt: str) -> bool:
    if NO_UI:
        return confirm(prompt, False)
    result = _zenity(["--question", "--title=Khonshu", "--width=620", "--text", prompt])
    if result is None:
        return confirm(prompt, False)
    return result.returncode == 0


def _show_text(title: str, text: str) -> None:
    print(text)
    if NO_UI or not which("zenity") or not text.strip():
        return
    path = temp_file("khonshu-", ".txt")
    try:
        path.write_text(text[:20000], encoding="utf-8")
        _zenity(["--text-info", f"--title={title}", "--width=820", "--height=520",
                 "--filename", str(path)], timeout=300)
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def speak(text: str) -> None:
    if NO_UI or not text.strip() or not config().get("speak_replies", True):
        return
    tts.speak(
        text[:800],
        voice=str(config().get("tts_voice") or ""),
        rate=float(config().get("tts_rate") or 1.0),
    )


def _find_model() -> Path | None:
    cfg = config()
    explicit = cfg.get("whisper_model") or ""
    if explicit:
        path = Path(os.path.expanduser(explicit))
        return path if path.exists() else None
    candidates = [
        Path.home() / ".local/share/whisper.cpp/models",
        Path.home() / "whisper.cpp/models",
        Path.home() / ".cache/whisper",
        Path("/usr/share/whisper.cpp/models"),
    ]
    found: list[Path] = []
    for folder in candidates:
        if folder.exists():
            found += sorted(folder.glob("ggml-*.bin"))
    if not found:
        return None
    for needle in ("small.en", "small", "base.en", "base", "tiny.en", "tiny"):
        for path in found:
            if needle in path.name:
                return path
    return found[0]


def audio_worker_available() -> bool:
    """True when the isolated audio ML virtualenv is installed."""
    return AUDIO_VENV_PYTHON.exists()


def _use_audio_worker(cfg: dict | None = None) -> bool:
    cfg = cfg or config()
    if cfg.get("stt_command") or cfg.get("whisper_model"):
        return False
    return bool(cfg.get("use_audio_worker", True)) and audio_worker_available()


def stt_backend() -> dict:
    cfg = config()
    if cfg.get("stt_command"):
        return {"kind": "custom", "command": cfg["stt_command"], "model": None}
    if _use_audio_worker(cfg):
        return {
            "kind": "faster-whisper",
            "command": str(AUDIO_VENV_PYTHON),
            "model": str(cfg.get("stt_model") or "large-v3-turbo"),
        }
    for name in ("whisper-cli", "whisper-cpp"):
        resolved = which(name)
        if resolved:
            model = _find_model()
            if model:
                return {"kind": "whisper.cpp", "command": resolved, "model": model}
            return {"kind": "whisper.cpp-missing-model", "command": resolved, "model": None}
    whisper_bin = which("whisper")
    if whisper_bin:
        return {"kind": "openai-whisper", "command": whisper_bin, "model": None}
    return {"kind": "none", "command": "", "model": None}


def build_whisper_prompt() -> str:
    """Build a short natural-English prompt for accurate command STT without slug leakage."""
    return (
        "Khonshu, open terminal, open folder, open YouTube, open Chrome, "
        "check security status, start agy, type ls, npm run dev, Projects, Downloads."
    )


def clean_transcript(text: str) -> str:
    """Strip whisper timestamp/noise tags and drop common silence hallucinations."""
    cleaned = re.sub(r"\[[\d:.\s\-→]+\]", " ", text or "")
    cleaned = re.sub(r"\[(?:BLANK_AUDIO|SILENCE|MUSIC|NOISE|INAUDIBLE|APPLAUSE|LAUGHTER)\]",
                     " ", cleaned, flags=re.I)
    cleaned = re.sub(r"\((?:music|silence|sighs|clears throat|coughing|clicking|applause)\)",
                     " ", cleaned, flags=re.I)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return ""
    if cleaned.lower() in _HALLUCINATIONS:
        return ""
    # Drop pure punctuation, tiny noise interjections, or drawn-out character noise.
    if re.search(r"([a-zA-Z])\1{4,}", cleaned):
        return ""
    alpha = re.sub(r"[^a-zA-Z0-9]", "", cleaned)
    if len(alpha) < 2:
        return ""
    return cleaned


def _pick_free_port(preferred: int = 18787) -> int:
    for port in (preferred, 18788, 18789, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return sock.getsockname()[1]
            except OSError:
                continue
    return preferred


def audio_worker_alive(timeout: float = 0.5) -> bool:
    if not AUDIO_SOCK.exists():
        return False
    try:
        resp, _ = audio_ipc.rpc(str(AUDIO_SOCK), {"cmd": "ping"}, timeout=timeout)
        return bool(resp.get("ok"))
    except (OSError, ValueError, EOFError):
        return False


def _audio_worker_env() -> dict:
    env = os.environ.copy()
    venv_root = AUDIO_VENV_PYTHON.parent.parent
    lib_dirs: list[str] = []
    for base in venv_root.glob("lib/python*/site-packages/nvidia/*/lib"):
        if base.is_dir():
            lib_dirs.append(str(base))
    ct2_libs = next(venv_root.glob("lib/python*/site-packages/ctranslate2.libs"), None)
    if ct2_libs and ct2_libs.is_dir():
        lib_dirs.append(str(ct2_libs))
    for sys_cuda in (
        Path("/usr/local/lib/ollama/cuda_v12"),
        Path("/usr/local/lib/ollama/mlx_cuda_v13"),
    ):
        if sys_cuda.is_dir():
            lib_dirs.append(str(sys_cuda))
    if lib_dirs:
        old = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = ":".join(lib_dirs + ([old] if old else []))
    env.setdefault("HF_HUB_DISABLE_XET", "1")
    return env


def start_audio_worker(model: str = "", device: str = "", wake_model: str = "",
                       timeout: float = 120.0) -> bool:
    """Ensure the isolated faster-whisper + Silero VAD + openWakeWord server is running."""
    global _AUDIO_PROC, _AUDIO_META
    if not audio_worker_available():
        return False
    cfg = config()
    chosen_model = model or str(cfg.get("stt_model") or "large-v3-turbo")
    chosen_device = device or str(cfg.get("stt_device") or "auto")
    if audio_worker_alive(0.4):
        meta = load_json(AUDIO_WORKER_INFO, {}) or {}
        if meta.get("model") == chosen_model and meta.get("wake_model", "") == wake_model:
            _AUDIO_META = meta
            return True
    stop_audio_worker()
    ensure_dirs()
    repo_root = str(Path(__file__).resolve().parent.parent)
    cmd = [
        str(AUDIO_VENV_PYTHON), "-m", "wscli.audio_worker",
        "--sock", str(AUDIO_SOCK),
        "--model", chosen_model,
        "--device", chosen_device,
    ]
    if wake_model:
        cmd += ["--wake-model", wake_model]
    env = _audio_worker_env()
    old_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_root}:{old_pp}" if old_pp else repo_root
    logpath = STATE / "audio-worker.log"
    with open(logpath, "ab") as logf:
        _AUDIO_PROC = subprocess.Popen(
            cmd, cwd=repo_root, env=env, stdin=subprocess.DEVNULL,
            stdout=logf, stderr=logf, start_new_session=True,
        )
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _AUDIO_PROC.poll() is not None:
            _AUDIO_PROC = None
            return False
        if audio_worker_alive(0.5):
            resp, _ = audio_ipc.rpc(str(AUDIO_SOCK), {"cmd": "ping"}, timeout=1.0)
            _AUDIO_META = {
                "url": f"unix://{AUDIO_SOCK}",
                "pid": _AUDIO_PROC.pid,
                "model": chosen_model,
                "device": resp.get("device", chosen_device),
                "wake_model": wake_model,
                "wake_active": bool(resp.get("wake")),
            }
            save_json(AUDIO_WORKER_INFO, _AUDIO_META)
            save_json(WHISPER_SERVER_INFO, _AUDIO_META)
            return True
        time.sleep(0.25)
    stop_audio_worker()
    return False


def stop_audio_worker() -> None:
    global _AUDIO_PROC, _AUDIO_META
    if audio_worker_alive(0.3):
        try:
            audio_ipc.rpc(str(AUDIO_SOCK), {"cmd": "shutdown"}, timeout=1.5)
        except (OSError, ValueError, EOFError):
            pass
    if _AUDIO_PROC and _AUDIO_PROC.poll() is None:
        try:
            _AUDIO_PROC.terminate()
            _AUDIO_PROC.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            try:
                _AUDIO_PROC.kill()
            except OSError:
                pass
    _AUDIO_PROC = None
    _AUDIO_META = {}
    for p in (AUDIO_SOCK, AUDIO_WORKER_INFO):
        try:
            p.unlink()
        except OSError:
            pass


def _transcribe_via_audio_worker(path: Path, prompt: str = "") -> str | None:
    if not start_audio_worker():
        return None
    try:
        resp, _ = audio_ipc.rpc(
            str(AUDIO_SOCK),
            {"cmd": "transcribe_wav", "path": str(path), "prompt": prompt, "language": "en"},
            timeout=120.0,
        )
        if resp.get("ok"):
            return clean_transcript(str(resp.get("text") or ""))
    except (OSError, ValueError, EOFError):
        pass
    return None


def _server_alive(url: str, timeout: float = 0.8) -> bool:
    if (url or "").startswith("unix://"):
        return audio_worker_alive(timeout)
    try:
        with urllib.request.urlopen(url + "/", timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def start_whisper_server(prompt: str = "") -> str | None:
    """Keep whisper-server warm on 127.0.0.1 so speech transcription is fast."""
    global _SERVER_PROC, _SERVER_META
    srv_bin = which("whisper-server")
    model = _find_model()
    if not srv_bin or not model:
        return None
    if _SERVER_PROC and _SERVER_PROC.poll() is None and _SERVER_META.get("model") == str(model):
        url = _SERVER_META.get("url", "")
        if url and _server_alive(url, 0.5):
            return url
    stop_whisper_server()
    port = _pick_free_port()
    url = f"http://127.0.0.1:{port}"
    threads = str(max(2, min(8, os.cpu_count() or 4)))
    cmd = [
        srv_bin, "--host", "127.0.0.1", "--port", str(port),
        "-m", str(model), "-l", "en", "-nt", "-sns",
        "-t", threads, "-bo", "2", "-bs", "2", "-nth", "0.60",
    ]
    if prompt:
        cmd += ["--prompt", prompt]
    logpath = STATE / "whisper-server.log"
    logpath.parent.mkdir(parents=True, exist_ok=True)
    with open(logpath, "ab") as logf:
        _SERVER_PROC = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
            start_new_session=True,
        )
    deadline = time.time() + 12.0
    while time.time() < deadline:
        if _SERVER_PROC.poll() is not None:
            _SERVER_PROC = None
            return None
        if _server_alive(url, 0.5):
            _SERVER_META = {"url": url, "pid": _SERVER_PROC.pid, "model": str(model)}
            save_json(WHISPER_SERVER_INFO, _SERVER_META)
            return url
        time.sleep(0.15)
    stop_whisper_server()
    return None


def stop_whisper_server() -> None:
    global _SERVER_PROC, _SERVER_META
    if _SERVER_PROC and _SERVER_PROC.poll() is None:
        try:
            _SERVER_PROC.terminate()
            _SERVER_PROC.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            try:
                _SERVER_PROC.kill()
            except OSError:
                pass
    _SERVER_PROC = None
    _SERVER_META = {}
    try:
        WHISPER_SERVER_INFO.unlink()
    except OSError:
        pass


def _transcribe_via_server(path: Path, model_path: Path, prompt: str = "") -> str | None:
    url = ""
    if _SERVER_PROC and _SERVER_PROC.poll() is None and _SERVER_META.get("model") == str(model_path):
        url = _SERVER_META.get("url", "")
    else:
        meta = load_json(WHISPER_SERVER_INFO, {}) or {}
        if meta.get("model") == str(model_path) and meta.get("url"):
            if _server_alive(meta["url"], 0.4):
                url = meta["url"]
    if not url:
        return None
    boundary = "----KhonshuAudio" + uuid.uuid4().hex
    raw = path.read_bytes()
    parts = [
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        f"Content-Type: audio/wav\r\n\r\n".encode("utf-8"),
        raw,
        f"\r\n--{boundary}\r\n"
        f'Content-Disposition: form-data; name="response_format"\r\n\r\njson\r\n'.encode("utf-8"),
    ]
    if prompt:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="prompt"\r\n\r\n{prompt}\r\n'.encode("utf-8")
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    req = urllib.request.Request(
        url + "/inference", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        return clean_transcript(str(payload.get("text") or ""))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _pcm_rms(chunk: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(chunk)
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        return 0.0
    mean = sum(samples) / len(samples)
    return math.sqrt(sum((v - mean) * (v - mean) for v in samples) / len(samples))


def _write_wav_frames(path: Path, frames: list[bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        for frame in frames:
            wav.writeframes(frame)


def _read_exact(stream, size: int) -> bytes:
    """Read exactly *size* bytes unless EOF is reached."""
    if not stream:
        return b""
    buf = bytearray()
    while len(buf) < size:
        part = stream.read(size - len(buf))
        if not part:
            break
        buf.extend(part)
    return bytes(buf)


def _record_pw_smart(path: Path, max_seconds: int, target: str = "") -> bool:
    """Record raw s16le via pw-record and stop early after end-of-speech silence."""
    cmd = ["pw-record", "--raw", "--rate", "16000", "--channels", "1", "--format", "s16"]
    if target:
        cmd += ["--target", target]
    cmd.append("-")
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    frame_bytes = 1600  # 50ms
    pre: deque[bytes] = deque(maxlen=8)
    frames: list[bytes] = []
    calib: list[float] = []
    threshold = 180.0
    in_speech = False
    above = 0
    silence = 0
    voiced = 0
    max_frames = max(20, int(max_seconds / 0.05))
    try:
        for idx in range(max_frames):
            chunk = _read_exact(proc.stdout, frame_bytes)
            if len(chunk) < frame_bytes:
                break
            rms = _pcm_rms(chunk)
            if idx < 12:
                if rms > 0.5:
                    calib.append(rms)
                pre.append(chunk)
                if len(calib) >= 8 and idx == 11:
                    noise = sorted(calib)[len(calib) // 3]
                    threshold = max(140.0, noise * 2.6)
                continue
            if not in_speech:
                pre.append(chunk)
                if rms > threshold:
                    above += 1
                    if above >= 2:
                        in_speech = True
                        frames = list(pre)
                        voiced = above
                        silence = 0
                else:
                    above = 0
            else:
                frames.append(chunk)
                if rms > threshold * 0.72:
                    voiced += 1
                    silence = 0
                else:
                    silence += 1
                if silence >= 18 and voiced >= 6:
                    break
        if not frames:
            frames = list(pre)
        if not frames:
            return False
        _write_wav_frames(path, frames)
        return path.exists() and path.stat().st_size > 1000
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
        if proc.stdout:
            try:
                proc.stdout.close()
            except OSError:
                pass


def _record_pw(path: Path, duration: int, target: str = "") -> bool:
    """Record with pw-record for `duration` seconds."""
    cmd = ["pw-record", "--rate", "16000", "--channels", "1", "--format", "s16"]
    if target:
        cmd += ["--target", target]
    cmd.append(str(path))
    with open(os.devnull, "wb") as sink:
        proc = subprocess.Popen(cmd, stdout=sink, stderr=sink)
        try:
            proc.wait(timeout=duration)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
    return path.exists() and path.stat().st_size > 1000


def record(seconds: int | None = None, target: str = "") -> Path | None:
    ensure_dirs()
    RECORD_DIR.mkdir(parents=True, exist_ok=True)
    duration = max(1, min(60, int(seconds or config().get("duration", 8))))
    path = RECORD_DIR / time.strftime("voice-%Y%m%d-%H%M%S.wav")
    print(f"🎙 listening (up to {duration}s)…", flush=True)
    if which("pw-record"):
        if seconds is None:
            if _record_pw_smart(path, max(8, duration), target=target):
                return path
        elif _record_pw(path, duration, target=target):
            return path
    if which("arecord"):
        result = run([
            "arecord", "-q", "-f", "S16_LE", "-r", "16000", "-c", "1",
            "-d", str(duration), str(path),
        ], timeout=duration + 12)
        if result.returncode == 0 and path.exists() and path.stat().st_size > 1000:
            return path
    print("could not record audio (pw-record/arecord failed)")
    return None


def transcribe(path: Path, prompt: str = "") -> str:
    backend = stt_backend()
    kind = backend["kind"]
    if kind == "none":
        raise RuntimeError(
            "no speech-to-text engine. Install whisper.cpp (whisper-cli) or set "
            f'{{"stt_command": "my-stt {{file}}"}} in {CONFIG_PATH}'
        )
    if kind == "whisper.cpp-missing-model":
        raise RuntimeError(
            "whisper.cpp found but no ggml model. Download one, e.g.\n"
            "  mkdir -p ~/.local/share/whisper.cpp/models && cd ~/.local/share/whisper.cpp/models\n"
            "  curl -LO https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin\n"
            f'or set "whisper_model" in {CONFIG_PATH}'
        )
    if kind == "custom":
        command = backend["command"].replace("{file}", str(path))
        result = run(command, shell=True, timeout=180)
        if result.returncode != 0:
            raise RuntimeError(f"stt_command failed: {result.stderr.strip()[:300]}")
        return clean_transcript(result.stdout)
    prompt_text = prompt or build_whisper_prompt()
    if kind == "faster-whisper":
        aw_text = _transcribe_via_audio_worker(path, prompt_text)
        if aw_text is not None:
            return aw_text
        # Fall back to whisper-server / whisper-cli if audio_worker fails.
        for name in ("whisper-cli", "whisper-cpp"):
            resolved = which(name)
            model = _find_model()
            if resolved and model:
                backend = {"kind": "whisper.cpp", "command": resolved, "model": model}
                kind = "whisper.cpp"
                break
        else:
            raise RuntimeError("faster-whisper worker failed and no whisper.cpp fallback found")
    if kind == "whisper.cpp":
        srv_text = _transcribe_via_server(path, Path(backend["model"]), prompt_text)
        if srv_text is not None:
            return srv_text
        threads = str(max(2, min(8, os.cpu_count() or 4)))
        command = [
            backend["command"], "-m", str(backend["model"]), "-f", str(path),
            "-l", "en", "-nt", "--no-prints", "-t", threads,
            "-bs", "2", "-bo", "2", "-sns", "-nth", "0.60",
            "--prompt", prompt_text,
        ]
        result = run(command, timeout=240)
        if result.returncode != 0:
            result = run([
                backend["command"], "-m", str(backend["model"]), "-f", str(path),
                "-l", "en", "-nt", "--no-prints",
            ], timeout=240)
        return clean_transcript(result.stdout)
    # openai-whisper CLI
    outdir = Path(tempfile.mkdtemp(prefix="whisper-"))
    try:
        result = run([
            backend["command"], str(path), "--model", "base", "--language", "en",
            "--output_format", "txt", "--output_dir", str(outdir),
            "--fp16", "False", "--verbose", "False",
        ], timeout=600)
        if result.returncode != 0:
            raise RuntimeError(f"whisper failed: {result.stderr.strip()[:300]}")
        files = list(outdir.glob("*.txt"))
        if not files:
            return ""
        text = files[0].read_text(encoding="utf-8", errors="replace")
        return clean_transcript(text)
    finally:
        shutil.rmtree(outdir, ignore_errors=True)


def listen_once(seconds: int | None = None, typed: str = "") -> int:
    text = typed.strip()
    if not text:
        backend = stt_backend()
        if backend["kind"] == "none":
            notify("Khonshu voice", "No STT engine. Type the command instead.")
            text = _ask_text("Speech-to-text is not installed.\n\n"
                             "Type what you would have said (or install whisper.cpp):")
            if not text:
                print("voice: no STT engine and no typed input")
                print("install whisper.cpp (whisper-cli) or set stt_command in", CONFIG_PATH)
                return 1
        else:
            target = ""
            try:
                from . import khonshu
                setting = str(khonshu.config().get("audio_source") or "auto")
                target = khonshu.resolve_audio_source(setting) or ""
            except Exception:
                target = ""
            path = record(seconds, target=target)
            if not path:
                return 1
            try:
                text = transcribe(path)
            except RuntimeError as exc:
                notify("Khonshu voice", str(exc).splitlines()[0])
                print(str(exc))
                fallback = _ask_text(f"{exc}\n\nType your request instead:")
                text = fallback
            finally:
                try:
                    path.unlink()
                except OSError:
                    pass
            if not text:
                print("voice: heard nothing")
                notify("Khonshu", "Heard nothing — try again closer to the mic.")
                return 1
    return handle(text)


def _clean_command(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        lines = [ln for ln in text.splitlines() if not ln.strip().lower().startswith(("bash", "sh", "zsh"))]
        return "\n".join(lines).strip()
    return text.strip()


def _confirm_command(command: str) -> bool:
    if timemachine.is_risky(command):
        if NO_UI or not which("zenity"):
            try:
                return input(f"Risky command:\n{command}\nType RUN to execute: ").strip() == "RUN"
            except (EOFError, KeyboardInterrupt):
                return False
        result = run([
            "zenity", "--entry", "--title=Khonshu — risky command", "--width=720",
            "--text", f"Risky command detected:\n\n{command}\n\nType RUN to execute:",
        ], timeout=180)
        return result.returncode == 0 and result.stdout.strip() == "RUN"
    return _ask_yes_no(f"Run this command?\n\n{command}")


def _execute(command: str) -> int:
    rc, _output = execute_capture(command)
    return rc


def execute_capture(command: str, show_window: bool = True,
                    confirm: bool = True) -> tuple[int, str]:
    """Run a command, returning (exit code, combined output).

    ``confirm=False`` is only used by Khonshu for read-only queries; risky
    commands always go through ``_confirm_command``.
    """
    if confirm and not _confirm_command(command):
        print("cancelled")
        notify("Khonshu", "Command cancelled")
        return 0, ""
    journal.log_extra("voice-command", command)
    notify("Khonshu", f"Running: {command[:120]}")
    result = run(["bash", "-lc", command], cwd=os.getcwd(), timeout=180)
    output = ((result.stdout or "") + (result.stderr or "")).strip()
    if result.returncode == 0:
        if show_window:
            _show_text("Khonshu — done", output or "Command finished with no output.")
        notify("Khonshu", "Command finished")
    else:
        if show_window:
            _show_text(f"Khonshu — exit {result.returncode}", output[:20000])
        notify("Khonshu", f"Command failed (exit {result.returncode})", "critical")
    return result.returncode, output


def _open_project(target: str) -> int:
    from . import khonshu
    return khonshu.open_terminal(target)


def handle(text: str) -> int:
    """Route a spoken/typed request through Khonshu's full action set."""
    from . import khonshu
    return khonshu.dispatch(text, source="voice", cwd=os.getcwd())


def status() -> None:
    backend = stt_backend()
    cfg = config()
    voice_status = tts.status()
    srv_meta = load_json(WHISPER_SERVER_INFO, {}) or {}
    srv_up = bool(srv_meta.get("url") and _server_alive(srv_meta["url"], 0.4))
    live_dev = srv_meta.get("device", "")
    if srv_up and str(srv_meta.get("url", "")).startswith("unix://"):
        try:
            ping, _ = audio_ipc.rpc(str(AUDIO_SOCK), {"cmd": "ping"}, timeout=0.5)
            live_dev = str(ping.get("device") or live_dev)
        except (OSError, ValueError, EOFError):
            pass
    dev_tag = f" · {live_dev}" if (srv_up and live_dev) else ""
    print("Khonshu voice")
    print(f"  STT backend : {backend['kind']}"
          + (f" ({Path(backend['command']).name})" if backend["command"] else "")
          + dev_tag
          + (" [warm server]" if srv_up else ""))
    print(f"  model file  : {backend['model'] or cfg.get('whisper_model') or '—'}")
    print(f"  duration    : {cfg.get('duration')}s")
    print(f"  ollama      : {'up' if ai.server_alive(1.0) else 'down'} ({ai.config()['url']})")
    print(f"  TTS         : {voice_status['backend']} · {voice_status['voice'] or '—'}"
          f" · player {voice_status['player'] or 'none'}")
    print(f"  speak       : {'yes' if cfg.get('speak_replies', True) else 'disabled'}")
    print(f"  config      : {CONFIG_PATH}")
    if backend["kind"] == "none":
        print("\n  Typed fallback works now: ws voice listen")
        print("  Install whisper.cpp for speech, or set stt_command in the config.")


def cmd(args) -> int:
    global NO_UI
    NO_UI = bool(getattr(args, "no_ui", False))
    action = getattr(args, "voice_action", "listen") or "listen"
    if action == "listen":
        text = getattr(args, "spoken", "") or " ".join(getattr(args, "text", []) or [])
        return listen_once(getattr(args, "seconds", None), text)
    if action == "say":
        return handle(" ".join(args.text))
    if action == "transcribe":
        try:
            print(transcribe(Path(os.path.expanduser(args.file))))
            return 0
        except RuntimeError as exc:
            print(str(exc))
            return 1
    if action == "status":
        status()
    return 0


def build_parser(sub):
    p = sub.add_parser("voice", help="Khonshu push-to-talk with local STT + Ollama")
    sp = p.add_subparsers(dest="voice_action")
    pl = sp.add_parser("listen", help="record, transcribe and act")
    pl.add_argument("--seconds", type=int, default=None)
    pl.add_argument("--no-ui", action="store_true", help="terminal only; no zenity/tts")
    pl.add_argument("--text", dest="spoken", default="", help="skip recording and use this text")
    pl.add_argument("text", nargs="*", help="skip recording and use these words")
    ps = sp.add_parser("say", help="send text through the intent router")
    ps.add_argument("--no-ui", action="store_true")
    ps.add_argument("text", nargs="+")
    pt = sp.add_parser("transcribe", help="transcribe a wav file")
    pt.add_argument("file")
    sp.add_parser("status")
    p.set_defaults(func=cmd)
    return p
