"""Khonshu — always-listening local voice assistant and action router.

Audio stays strictly on this machine:
PipeWire (raw s16le) -> whisper-server / whisper-cli -> fast router / Ollama -> Piper (Indian English).
"""
from __future__ import annotations

import array
import contextlib
import difflib
import fcntl
import io
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import wave
from collections import deque
from pathlib import Path

from . import (
    ai, audio_ipc, dashboard, db, guardian, heal, honey, journal, netrec, shot,
    timemachine, tts, voice, workspaces,
)
from .util import (
    CONF, DATA, HOME, STATE, clock, ensure_dirs, load_json, notify, run,
    save_json, today, which,
)

CONFIG_PATH = CONF / "khonshu.json"
STATUS_PATH = STATE / "khonshu-status.json"
LOG_PATH = STATE / "khonshu-log.jsonl"
TRIGGER_PATH = STATE / "khonshu-trigger.json"
CONTROL_PATH = STATE / "khonshu-control.json"
TAP_STATE_PATH = STATE / "khonshu-headset-tap.json"
TAP_LOCK_PATH = STATE / "khonshu-headset-tap.lock"
HEADSET_DOUBLE_TAP_WINDOW_S = 0.55
WAKE_WORD = "khonshu"
BUILTIN_WAKE_WORDS = [
    "khonshu", "khonsu", "konshu", "konchu", "konshoo", "khanshu",
    "conshu", "khonshuu", "khonsoo", "qonshu",
]
RATE = 16000
FRAME_BYTES = 1024  # 32 ms (512 samples @ 16kHz), native Silero VAD window
FRAME_SECONDS = 0.032

DEFAULT = {
    "enabled": True,
    "always_listening": True,
    "require_wake_word": True,
    "wake_words": BUILTIN_WAKE_WORDS,
    "wake_model": "",
    "model": "qwen3:4b-instruct-2507-q4_K_M",
    "whisper_model": "",
    "stt_model": "small.en",
    "stt_device": "auto",
    "use_audio_worker": True,
    "vad_prob_threshold": 0.48,
    "audio_source": "auto",
    "sensitivity": "balanced",
    "vad_threshold": 0,
    "silence_ms": 550,
    "min_speech_ms": 300,
    "max_utterance_s": 12,
    "follow_up_s": 10,
    "use_whisper_server": True,
    "speak_replies": True,
    "tts_voice": "en_IN-spicor-medium",
    "tts_rate": 1.0,
    "auto_run_readonly": True,
    "show_command_output": False,
    "greet_on_start": True,
    "greeting": "Khonshu online. I am listening.",
    "pause_minutes": 5,
}

SENSITIVITY_MULT = {
    "high": (2.2, 0.68, 100.0),
    "balanced": (2.9, 0.72, 145.0),
    "noisy": (4.0, 0.78, 230.0),
}

_STOP = False
_STATUS_LOCK = threading.Lock()
_STATUS: dict = {}
_PAUSED_UNTIL = 0.0
_FOLLOW_UP_UNTIL = 0.0
_LAST_WAKE_ACK_TS = 0.0
_ACTIVE_CWD: str = ""
_LAST_LEVEL = -1
_LAST_LEVEL_TS = 0.0
_GREETED = False


# --------------------------------------------------------------------------
# config, status, logging
# --------------------------------------------------------------------------

def config() -> dict:
    cfg = dict(DEFAULT)
    cfg.update(load_json(CONFIG_PATH, {}))
    return cfg


def save_config(cfg: dict) -> None:
    save_json(CONFIG_PATH, cfg)


def ensure_config() -> None:
    ensure_dirs()
    if not CONFIG_PATH.exists():
        save_json(CONFIG_PATH, DEFAULT)


def _status_doc() -> dict:
    global _STATUS
    if not _STATUS:
        _STATUS = load_json(STATUS_PATH, {}) or {}
        _STATUS.setdefault("conversation", [])
    return _STATUS


def _set_status(state: str | None = None, *, source: str = "daemon", **fields) -> None:
    """Update the status file the GNOME extension and dashboard read."""
    if source != "daemon":
        return
    global _LAST_LEVEL, _LAST_LEVEL_TS
    now = time.time()
    with _STATUS_LOCK:
        doc = _status_doc()
        prev_state = doc.get("state")
        if state:
            doc["state"] = state
        doc.update(fields)
        doc["ts"] = now
        doc["ts_human"] = clock(now)
        cfg = config()
        doc["always_listening"] = bool(cfg.get("always_listening", True))
        doc["require_wake_word"] = bool(cfg.get("require_wake_word", True))
        doc["audio_source"] = str(cfg.get("audio_source") or "auto")
        doc["paused_until"] = _PAUSED_UNTIL
        doc["paused"] = _PAUSED_UNTIL > now
        doc["follow_up_active"] = _FOLLOW_UP_UNTIL > now
        if _ACTIVE_CWD:
            doc["cwd"] = _ACTIVE_CWD
        level = int(fields.get("level", doc.get("level", 0)) or 0)
        doc["level"] = max(0, min(100, level))
        if "level" in fields and (not state or state == prev_state):
            if abs(level - _LAST_LEVEL) < 3 and now - _LAST_LEVEL_TS < 0.25:
                return
            _LAST_LEVEL = level
            _LAST_LEVEL_TS = now
        save_json(STATUS_PATH, doc)


def _log_exchange(heard: str, reply: str, action: str, output: str = "",
                  source: str = "daemon") -> None:
    entry = {
        "ts": time.time(),
        "ts_human": clock(),
        "source": source,
        "heard": heard[:2000],
        "reply": reply[:2000],
        "action": action,
        "output": output[:4000],
    }
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass
    if source == "daemon":
        with _STATUS_LOCK:
            doc = _status_doc()
            convo = list(doc.get("conversation") or [])
            convo.append(entry)
            doc["conversation"] = convo[-10:]
            doc["last_heard"] = heard[:300]
            doc["last_reply"] = reply[:500]
            doc["last_action"] = action
            save_json(STATUS_PATH, doc)


def _level_from_rms(rms: float, noise: float = 0.0) -> int:
    """Convert speech-band RMS to a 0..100 visual meter reflecting voice over noise."""
    if rms <= 0.5:
        return 0
    if noise > 120.0:
        # Express SNR relative to ambient floor so high-gain laptop mics idle calmly.
        snr_db = 20.0 * math.log10(max(0.5, rms / noise))
        return int(max(4, min(100, 10.0 + snr_db * 6.5)))
    norm = max(1e-5, rms / 32768.0)
    db = 20.0 * math.log10(norm)
    return int(max(0, min(100, (db + 60.0) / 48.0 * 100.0)))


def _daemon_running() -> bool:
    lock_path = STATE / "khonshu.lock"
    if not lock_path.exists():
        return False
    try:
        with open(lock_path, "r+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh, fcntl.LOCK_UN)
                return False
            except OSError:
                return True
    except OSError:
        return False


# --------------------------------------------------------------------------
# wake word
# --------------------------------------------------------------------------

def _wake_variants(cfg: dict | None = None) -> list[str]:
    cfg = cfg or config()
    raw = list(BUILTIN_WAKE_WORDS) + list(cfg.get("wake_words") or [])
    out = []
    for item in raw:
        value = re.sub(r"[^a-z]", "", str(item).lower())
        if value and value not in out:
            out.append(value)
    return out


def _phonetic_wake(clean: str) -> str:
    """Normalize common Whisper phonetic spellings of 'Khonshu'."""
    s = re.sub(r"^(?:kh|qu|q|c|k|h)", "k", clean)
    s = re.sub(r"(?:oo|uu|ou|oe)+", "u", s)
    s = re.sub(r"(?:sh|ch|zh|s)+", "s", s)
    s = re.sub(r"[ao]+", "o", s)
    return s


_NON_WAKE_WORDS = {
    "console", "consult", "consume", "control", "continue", "confirm", "config",
    "consider", "connect", "content", "contact", "constant", "context",
    "honest", "issues", "issue",
}


def _wake_token(word: str, variants: list[str]) -> bool:
    clean = re.sub(r"[^a-z]", "", word.lower())
    if len(clean) < 5 or clean in _NON_WAKE_WORDS:
        return False
    if clean in variants:
        return True
    if len(clean) >= 6 and _phonetic_wake(clean) == "konsu":
        return True
    if clean.endswith(("le", "me", "lt", "nt", "st", "nd", "ed", "ing", "tion")):
        return False
    for variant in variants:
        if len(variant) < 6 or abs(len(clean) - len(variant)) > 2:
            continue
        if difflib.SequenceMatcher(None, clean, variant).ratio() >= 0.88:
            return True
    return False


def strip_wake(text: str, cfg: dict | None = None) -> tuple[str, bool]:
    """Return (request, wake_heard). Preserves words before or after the wake word."""
    cfg = cfg or config()
    variants = _wake_variants(cfg)
    words = text.strip().split()
    if not words:
        return "", False
    max_variant = max((len(item) for item in variants), default=len(WAKE_WORD))
    for idx in range(len(words) - 1):
        pair = re.sub(r"[^a-z]", "", (words[idx] + words[idx + 1]).lower())
        if 5 <= len(pair) <= max_variant and _wake_token(pair, variants):
            rest = " ".join(words[:idx] + words[idx + 2:]).strip(" ,.!?-")
            return rest, True
    for idx, word in enumerate(words):
        if _wake_token(word, variants):
            rest = " ".join(words[:idx] + words[idx + 1:]).strip(" ,.!?-")
            return rest, True
    return text.strip(), False


# --------------------------------------------------------------------------
# environment, paths, launching
# --------------------------------------------------------------------------

def _gui_env() -> dict:
    """Build an environment that can launch GUI apps from a user service."""
    env = os.environ.copy()
    keys = ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR",
            "DBUS_SESSION_BUS_ADDRESS", "XAUTHORITY")
    if not env.get("WAYLAND_DISPLAY") or not env.get("DISPLAY"):
        result = run(["systemctl", "--user", "show-environment"], timeout=4)
        for line in result.stdout.splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                if key in keys and value:
                    env[key] = value
    if not env.get("WAYLAND_DISPLAY") or not env.get("DISPLAY"):
        for proc in Path("/proc").iterdir():
            try:
                if not proc.name.isdigit():
                    continue
                comm = (proc / "comm").read_text(errors="replace").strip()
                if comm not in ("gnome-shell", "gnome-session-b", "gnome-session-c"):
                    continue
                raw = (proc / "environ").read_bytes()
                for item in raw.split(b"\0"):
                    if b"=" not in item:
                        continue
                    key, value = item.split(b"=", 1)
                    key_s = key.decode("utf-8", "replace")
                    if key_s in keys and key_s not in env:
                        env[key_s] = value.decode("utf-8", "replace")
                if env.get("WAYLAND_DISPLAY") and env.get("DISPLAY"):
                    break
            except (OSError, ValueError):
                continue
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        bus = Path(env["XDG_RUNTIME_DIR"]) / "bus"
        if bus.exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    return env


def _merge_gui_env() -> None:
    for key, value in _gui_env().items():
        if key in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR",
                   "DBUS_SESSION_BUS_ADDRESS", "XAUTHORITY") and value:
            os.environ[key] = value


def _spawn(command: list[str], cwd: str | Path | None = None) -> bool:
    try:
        subprocess.Popen(
            command, cwd=str(cwd) if cwd else None, env=_gui_env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
        return True
    except (OSError, ValueError):
        return False


def _ws_bin() -> str:
    candidate = HOME / ".local" / "bin" / "ws"
    if candidate.exists():
        return str(candidate)
    return "ws"


def _norm_name(text: str) -> str:
    return re.sub(r"[-_.\s]+", " ", (text or "").lower()).strip()


def _clean_dir_phrase(target: str) -> str:
    raw = (target or "").strip().strip("\"'.,!?")
    raw = re.sub(
        r"^(?:please\s+)?(?:open|go|cd|change|switch|navigate|move|take\s+me|"
        r"bring\s+me|launch|start|enter|show)\s+(?:a\s+|the\s+)?",
        "", raw, flags=re.I,
    ).strip()
    raw = re.sub(r"^(?:terminal|shell|console)\s+(?:in|at|to|into|inside|for|on)\s+",
                 "", raw, flags=re.I).strip()
    raw = re.sub(r"^(?:to|into|inside|in|at|for)\s+", "", raw, flags=re.I).strip()
    raw = re.sub(r"^(?:the|my|a|an)\s+", "", raw, flags=re.I).strip()
    raw = re.sub(
        r"\s+(?:project|folder|directory|directery|dirctery|dir|repo|repository|workspace)$",
        "", raw, flags=re.I,
    ).strip()
    return raw.strip("\"'.,!? ")


def _score_dir_name(name: str, query: str) -> float:
    n_raw = name.lower()
    q_raw = query.lower()
    n_norm = _norm_name(n_raw)
    q_norm = _norm_name(q_raw)
    if not q_norm:
        return 0.0
    if q_raw == n_raw or q_norm == n_norm:
        return 1.0
    if n_raw.startswith(q_raw) or n_norm.startswith(q_norm):
        return 0.96
    if re.search(rf"(^|\s){re.escape(q_norm)}(\s|$)", n_norm):
        return 0.92
    if q_norm in n_norm:
        return 0.85
    tokens = [token for token in n_norm.split() if token]
    if any(token.startswith(q_norm) for token in tokens if len(token) >= 3):
        return 0.78
    if len(q_norm) >= 4 and len(n_norm) >= 4:
        ratio = difflib.SequenceMatcher(None, q_norm, n_norm).ratio()
        if ratio >= 0.72:
            return 0.55 + ratio * 0.25
    return 0.0


def _resolve_dir(target: str, cwd: str | None = None, *,
                 allow_empty_cwd: bool = True, min_fuzzy: float = 0.72) -> Path | None:
    base_cwd = cwd or _ACTIVE_CWD
    raw = _clean_dir_phrase(target)
    if not raw or raw.lower() in ("terminal", "shell", "here", "this", "current"):
        if not allow_empty_cwd and raw.lower() not in ("here", "this", "current"):
            return None
        base = Path(base_cwd).expanduser() if base_cwd else HOME
        return base.resolve() if base.exists() else HOME

    # Nested description such as "wscli in workstation suite"
    nested = re.split(r"\s+(?:in|inside|under|of)\s+", raw, maxsplit=1, flags=re.I)
    if len(nested) == 2 and nested[0].strip() and nested[1].strip():
        parent = _resolve_dir(nested[1].strip(), base_cwd)
        if parent and parent.is_dir():
            sub = _resolve_dir(nested[0].strip(), str(parent))
            if sub:
                return sub

    aliases = {
        "home": HOME, "~": HOME, "desktop": HOME / "Desktop",
        "downloads": HOME / "Downloads", "download": HOME / "Downloads",
        "documents": HOME / "Documents", "document": HOME / "Documents",
        "docs": HOME / "Documents",
        "pictures": HOME / "Pictures", "screenshots": HOME / "Pictures" / "Screenshots",
        "music": HOME / "Music", "videos": HOME / "Videos",
        "projects": HOME / "Projects", "project": HOME / "Projects",
        "config": CONF, "workstation config": CONF,
        "tmp": Path("/tmp"), "temp": Path("/tmp"), "root": Path("/"),
    }
    low_norm = _norm_name(raw)
    if raw.lower() in aliases and aliases[raw.lower()].exists():
        return aliases[raw.lower()].resolve()
    if low_norm in aliases and aliases[low_norm].exists():
        return aliases[low_norm].resolve()

    expanded = Path(os.path.expanduser(raw))
    candidates = []
    if expanded.is_absolute():
        candidates.append(expanded)
    elif "/" in raw:
        if base_cwd:
            candidates.append(Path(base_cwd) / expanded)
        candidates.append(HOME / "Projects" / expanded)
        candidates.append(HOME / expanded)
    for candidate in candidates:
        try:
            if candidate.exists():
                return candidate.resolve()
        except OSError:
            pass
    if "/" in raw:
        parts = [p.strip() for p in raw.split("/") if p.strip()]
        if len(parts) >= 2:
            cur_dir = _resolve_dir(parts[0], cwd, allow_empty_cwd=False, min_fuzzy=0.84)
            for part in parts[1:]:
                if not cur_dir or not cur_dir.is_dir():
                    return None
                cur_dir = _resolve_dir(part, str(cur_dir), allow_empty_cwd=False, min_fuzzy=0.84)
            return cur_dir
        return None

    roots: list[tuple[Path, float]] = []
    if base_cwd:
        roots.append((Path(base_cwd), 0.08))
    if _ACTIVE_CWD and _ACTIVE_CWD != base_cwd:
        roots.append((Path(_ACTIVE_CWD), 0.06))
    roots += [(HOME / "Projects", 0.05), (HOME, 0.0), (Path("/tmp"), 0.01)]
    skip = {".git", "node_modules", "__pycache__", ".venv", "venv", ".cache"}
    allow_hidden = raw.startswith(".")
    scored: list[tuple[float, Path]] = []
    seen: set[Path] = set()

    def scan_dir(parent: Path, bonus: float, depth: int) -> None:
        try:
            entries = list(parent.iterdir())
        except OSError:
            return
        for path in entries:
            if not path.is_dir() or path in seen:
                continue
            name = path.name
            if name in skip or (name.startswith(".") and not allow_hidden):
                continue
            seen.add(path)
            score = _score_dir_name(name, raw)
            if score >= min_fuzzy:
                scored.append((score + bonus, path))
            if depth == 1 and parent in (HOME / "Projects", Path(base_cwd or "")):
                scan_dir(path, bonus - 0.04, 2)

    for root, bonus in roots:
        if root.exists() and root.is_dir():
            scan_dir(root, bonus, 1)

    # Also consider recent journal working directories.
    try:
        for row in reversed(journal.commands_for(today())[-60:]):
            p = Path(row.get("cwd") or "")
            if p.is_dir() and p not in seen:
                seen.add(p)
                sc = _score_dir_name(p.name, raw)
                if sc >= min_fuzzy:
                    scored.append((sc + 0.03, p))
    except Exception:
        pass

    if scored:
        scored.sort(key=lambda item: (-item[0], len(item[1].name)))
        return scored[0][1].resolve()
    return None


def _target_from_command(command: str) -> str:
    """Recover a directory from a launch command such as ``cd DIR && ptyxis``."""
    text = (command or "").strip()
    patterns = (
        r"\bcd\s+(['\"])(.+?)\1",
        r"\bcd\s+([^&;|]+)",
        r"--working-directory(?:=|\s+)(['\"]?)([^'\"\s]+)",
        r"--directory(?:=|\s+)(['\"]?)([^'\"\s]+)",
        r"--cwd(?:=|\s+)(['\"]?)([^'\"\s]+)",
        r"\b(?:ptyxis|kgx|gnome-terminal|konsole|kitty|alacritty|foot|xterm)\b.*?\s([~/][^\s'\"]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            groups = [group for group in match.groups() if group]
            value = groups[-1].strip() if groups else ""
            if value:
                return value
    return ""


_CLI_ALIASES = {
    "antigravity": "agy",
    "antigravity cli": "agy",
    "a g y": "agy",
    "a.g.y": "agy",
    "a.g.y.": "agy",
    "agy": "agy",
    "claude": "claude",
    "claude code": "claude",
    "codex": "codex",
    "opencode": "opencode",
    "htop": "htop",
    "btop": "btop",
    "nvim": "nvim",
    "neovim": "nvim",
    "vim": "vim",
    "lazygit": "lazygit",
}


def _resolve_cli_command(text: str) -> str | None:
    """Resolve a spoken CLI name or alias to an executable on PATH."""
    clean = re.sub(r"^(?:the|a|an)\s+", "", (text or "").strip().lower()).strip(" .!?\"'")
    if not clean:
        return None
    if clean in _CLI_ALIASES and which(_CLI_ALIASES[clean]):
        return _CLI_ALIASES[clean]
    stripped = re.sub(r"\s+cli$", "", clean).strip()
    if stripped in _CLI_ALIASES and which(_CLI_ALIASES[stripped]):
        return _CLI_ALIASES[stripped]
    head = clean.split()[0]
    if len(clean.split()) == 1 and re.match(r"^[a-zA-Z0-9._+-]+$", head) and which(head):
        return head
    return None


def _strip_terminal_wrapper(command: str) -> str:
    """Remove accidental `cd ... && ` or terminal launcher wrappers around a command."""
    cmd = voice._clean_command(command or "")
    cmd = re.sub(r"^\s*cd\s+(?:['\"][^'\"]+['\"]|\S+)\s*&&\s*", "", cmd)
    cmd = re.sub(r"^\s*(?:ptyxis|kgx|gnome-terminal|konsole|kitty|alacritty)\b.*?--\s*", "", cmd)
    cmd = re.sub(r"\bnpm\s+rundev\b", "npm run dev", cmd, flags=re.I)
    return cmd.strip()


_UNSAFE_STARTUP_CMDS = {
    "sudo", "su", "doas", "pkexec", "rm", "mv", "cp", "dd", "mkfs", "shred",
    "shutdown", "reboot", "poweroff", "chmod", "chown", "kill", "pkill",
    "killall", "dnf", "systemctl", "bash", "sh", "zsh",
}


def _safe_terminal_startup(command: str) -> bool:
    """True when a command meant to run inside a terminal is safe without extra prompt."""
    cmd = _strip_terminal_wrapper(command)
    if not cmd or timemachine.is_risky(cmd):
        return False
    if _read_only(cmd):
        return True
    padded = f" {cmd} "
    if any(tok in padded for tok in BLOCKED_TOKENS):
        return False
    try:
        import shlex
        parts = shlex.split(cmd)
    except ValueError:
        return False
    if not parts:
        return False
    head = Path(parts[0]).name
    if head in _UNSAFE_STARTUP_CMDS:
        return False
    return bool(which(parts[0]))


TMUX_SESSION = "khonshu"


def _tmux(*args: str, timeout: float = 4.0):
    return run(["tmux", *args], timeout=timeout)


def _tmux_has_session() -> bool:
    return bool(which("tmux")) and _tmux("has-session", "-t", TMUX_SESSION).returncode == 0


def _tmux_attached() -> bool:
    if not _tmux_has_session():
        return False
    res = _tmux("list-clients", "-t", TMUX_SESSION)
    return res.returncode == 0 and bool((res.stdout or "").strip())


def _tmux_pane_cwd() -> str:
    if not _tmux_has_session():
        return ""
    res = _tmux("display-message", "-p", "-t", TMUX_SESSION, "#{pane_current_path}")
    return (res.stdout or "").strip() if res.returncode == 0 else ""


def _wait_tmux_ready(timeout: float = 2.5) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _tmux_has_session():
            res = _tmux("display-message", "-p", "-t", TMUX_SESSION, "#{pane_current_command}")
            if res.returncode == 0 and (res.stdout or "").strip():
                return True
        time.sleep(0.12)
    return False


def _send_tmux_command(cmd: str, *, press_enter: bool = True, raw_key: str = "") -> bool:
    if not _tmux_has_session():
        return False
    if raw_key:
        return _tmux("send-keys", "-t", TMUX_SESSION, raw_key).returncode == 0
    res = _tmux("send-keys", "-t", TMUX_SESSION, "-l", "--", cmd)
    if res.returncode != 0:
        return False
    if press_enter:
        return _tmux("send-keys", "-t", TMUX_SESSION, "Enter").returncode == 0
    return True


def _open_live_terminal(path: Path, run_cmd: str = "", new_window: bool = False) -> bool:
    """Open or reuse a live tmux-backed terminal window so Khonshu can type & read."""
    if not which("tmux"):
        cmd_line = _terminal_command(path, run_cmd=run_cmd)
        return bool(cmd_line and _spawn(cmd_line))

    if not _tmux_has_session():
        term_cmd = _terminal_command(path)
        if not term_cmd:
            return False
        # Replace bare terminal invocation with one attached to our controlled tmux session.
        base = term_cmd[:3] if term_cmd[0] == "ptyxis" else [term_cmd[0]]
        if term_cmd[0] == "ptyxis":
            launch = ["ptyxis", "--new-window", "-d", str(path), "--",
                      "tmux", "new-session", "-s", TMUX_SESSION, "-c", str(path)]
        else:
            launch = [*term_cmd, "--", "tmux", "new-session", "-s", TMUX_SESSION, "-c", str(path)]
        if not _spawn(launch):
            return False
        if _wait_tmux_ready(2.8) and run_cmd:
            time.sleep(0.35)
            _send_tmux_command(run_cmd, press_enter=True)
        return True

    if _tmux_attached():
        cur_cwd = _tmux_pane_cwd()
        if new_window or (cur_cwd and Path(cur_cwd).resolve() != path.resolve()):
            _tmux("new-window", "-t", TMUX_SESSION, "-c", str(path))
            time.sleep(0.3)
        if run_cmd:
            return _send_tmux_command(run_cmd, press_enter=True)
        return True

    # Session exists without a visible window: open a fresh window and re-attach ptyxis.
    _tmux("new-window", "-t", TMUX_SESSION, "-c", str(path))
    if which("ptyxis"):
        launch = ["ptyxis", "--new-window", "-d", str(path), "--",
                  "tmux", "attach-session", "-t", TMUX_SESSION]
    else:
        term_cmd = _terminal_command(path)
        if not term_cmd:
            return False
        launch = [*term_cmd, "--", "tmux", "attach-session", "-t", TMUX_SESSION]
    if not _spawn(launch):
        return False
    if run_cmd:
        time.sleep(0.45)
        _send_tmux_command(run_cmd, press_enter=True)
    return True


def _read_terminal(lines: int = 50) -> str:
    if not _tmux_has_session():
        return ""
    res = _tmux("capture-pane", "-p", "-t", TMUX_SESSION, "-S", f"-{max(10, lines)}")
    return (res.stdout or "").strip() if res.returncode == 0 else ""


def _detect_project_command(path: Path, mode: str = "dev") -> tuple[str, str]:
    """Detect the command to run/build/test a project directory."""
    pkg = path / "package.json"
    if pkg.exists():
        data = load_json(pkg, {}) or {}
        scripts = data.get("scripts") or {}
        mgr = "npm"
        if (path / "pnpm-lock.yaml").exists() and which("pnpm"):
            mgr = "pnpm"
        elif (path / "yarn.lock").exists() and which("yarn"):
            mgr = "yarn"
        elif (path / "bun.lockb").exists() and which("bun") and not (path / "package-lock.json").exists():
            mgr = "bun"
        order = {
            "test": ("test", "test:backend", "lint"),
            "build": ("build", "build:all", "typecheck"),
        }.get(mode, ("dev", "start", "serve", "dev:all", "preview"))
        for key in order:
            if key in scripts:
                if mgr == "npm":
                    cmd = "npm test" if key == "test" else f"npm run {key}"
                elif mgr == "yarn":
                    cmd = f"yarn {key}"
                else:
                    cmd = f"{mgr} run {key}" if key != "test" else f"{mgr} test"
                return cmd, f"package.json ({key})"

    if (path / "manage.py").exists():
        py = str(path / ".venv/bin/python") if (path / ".venv/bin/python").exists() else "python3"
        return (f"{py} manage.py test" if mode == "test" else f"{py} manage.py runserver"), "Django manage.py"

    if (path / "Cargo.toml").exists():
        return ("cargo test" if mode == "test" else "cargo run"), "Cargo.toml"

    if (path / "go.mod").exists():
        return ("go test ./..." if mode == "test" else "go run ."), "go.mod"

    if (path / "pyproject.toml").exists():
        if mode == "test" or (path / "tests").is_dir():
            return "pytest", "pyproject.toml"
        for entry in ("main.py", "app.py", "server.py"):
            if (path / entry).exists():
                py = str(path / ".venv/bin/python") if (path / ".venv/bin/python").exists() else "python3"
                return f"{py} {entry}", entry

    if (path / "Makefile").exists():
        try:
            mk = (path / "Makefile").read_text(encoding="utf-8", errors="replace")
            for target_name in (("test",) if mode == "test" else ("dev", "run", "start", "serve")):
                if re.search(rf"^{target_name}\s*:", mk, flags=re.M):
                    return f"make {target_name}", f"Makefile ({target_name})"
        except OSError:
            pass
        return "make", "Makefile"

    if (path / "compose.yml").exists() or (path / "compose.yaml").exists() or (path / "docker-compose.yml").exists():
        return "docker compose up", "Docker Compose"

    return "", ""


def _media_volume(action_name: str) -> tuple[bool, str]:
    """Handle volume and media playback controls cleanly."""
    if action_name == "volume_up":
        if which("wpctl"):
            run(["wpctl", "set-volume", "-l", "1.2", "@DEFAULT_AUDIO_SINK@", "10%+"], timeout=3)
            return True, "Volume up."
    elif action_name == "volume_down":
        if which("wpctl"):
            run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "10%-"], timeout=3)
            return True, "Volume down."
    elif action_name == "mute":
        if which("wpctl"):
            run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"], timeout=3)
            return True, "Muted."
    elif action_name == "unmute":
        if which("wpctl"):
            run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"], timeout=3)
            return True, "Unmuted."
    elif action_name in ("play_pause", "pause_media", "play_media"):
        ok = _forward_mpris_media_key("pause" if action_name == "pause_media" else "play")
        return ok, ("Done." if ok else "No media player is active.")
    elif action_name == "next_track":
        ok = _forward_mpris_media_key("next")
        return ok, ("Next track." if ok else "No media player is active.")
    elif action_name == "prev_track":
        ok = _forward_mpris_media_key("previous")
        return ok, ("Previous track." if ok else "No media player is active.")
    return False, "Audio control unavailable."


def _terminal_command(path: Path, run_cmd: str = "") -> list[str] | None:
    shell_args = ["zsh", "-ic", f"{run_cmd}; exec zsh"] if run_cmd else []
    if which("ptyxis"):
        base = ["ptyxis", "--new-window", "-d", str(path)]
        return [*base, "--", *shell_args] if shell_args else base
    if which("kgx"):
        base = ["kgx", "--working-directory", str(path)]
        return [*base, "-e", *shell_args] if shell_args else base
    if which("gnome-terminal"):
        base = ["gnome-terminal", f"--working-directory={path}"]
        return [*base, "--", *shell_args] if shell_args else base
    if which("konsole"):
        base = ["konsole", "--workdir", str(path)]
        return [*base, "-e", *shell_args] if shell_args else base
    if which("kitty"):
        base = ["kitty", "--directory", str(path)]
        return [*base, *shell_args] if shell_args else base
    if which("alacritty"):
        base = ["alacritty", "--working-directory", str(path)]
        return [*base, "-e", *shell_args] if shell_args else base
    if which("foot"):
        base = ["foot", "--working-directory", str(path)]
        return [*base, *shell_args] if shell_args else base
    if which("wezterm"):
        base = ["wezterm", "start", "--cwd", str(path)]
        return [*base, "--", *shell_args] if shell_args else base
    if which("xterm"):
        return ["xterm", "-cd", str(path)]
    return None


def _terminal_name() -> str:
    for name in ("ptyxis", "kgx", "gnome-terminal", "konsole", "kitty",
                 "alacritty", "foot", "wezterm", "xterm"):
        if which(name):
            return name
    return "terminal"


READ_ONLY_COMMANDS = {
    "uname", "uptime", "df", "du", "free", "ls", "pwd", "date", "whoami",
    "hostname", "hostnamectl", "lscpu", "nproc", "ip", "ss", "ps", "pgrep",
    "journalctl", "systemctl", "git", "which", "stat", "file", "locale",
    "timedatectl", "lsblk", "sensors", "wmctrl", "xrandr",
}
BLOCKED_TOKENS = (
    ";", "&&", "||", "|", ">", ">>", "`", "$(", "\n",
    " rm ", " mv ", " cp ", " dd ", " mkfs", " shutdown ", " reboot ",
    " chmod ", " chown ", " kill ", " pkill ", " sudo ",
)


def _read_only(command: str) -> bool:
    """True only for a single, well-known read-only query."""
    line = (command or "").strip()
    if not line or any(token in line for token in BLOCKED_TOKENS):
        return False
    try:
        import shlex
        parts = shlex.split(line)
    except ValueError:
        return False
    if not parts:
        return False
    head = Path(parts[0]).name
    if head not in READ_ONLY_COMMANDS:
        return False
    if head == "systemctl":
        if len(parts) < 2 or parts[1] not in (
                "status", "show", "is-active", "is-enabled", "list-units",
                "list-unit-files", "list-timers", "cat"):
            return False
    if head == "git":
        if len(parts) < 2 or parts[1] not in (
                "status", "log", "diff", "show", "branch", "remote", "rev-parse",
                "describe", "tag"):
            return False
    if head == "ip" and len(parts) >= 2 and parts[1] not in (
            "addr", "a", "link", "route", "r", "neigh"):
        return False
    return True


def _app_binaries(target: str) -> list[str]:
    t = target.strip().lower()
    t = re.sub(r"\s+(app|application)$", "", t)
    mapping = {
        "files": ["nautilus", "nemo", "thunar", "dolphin"],
        "file manager": ["nautilus", "nemo", "thunar", "dolphin"],
        "folder": ["nautilus", "nemo", "thunar", "dolphin"],
        "browser": ["firefox", "chromium", "google-chrome", "brave-browser"],
        "web": ["firefox", "chromium", "google-chrome", "brave-browser"],
        "firefox": ["firefox"],
        "chrome": ["google-chrome", "chromium", "brave-browser"],
        "chromium": ["chromium", "chromium-browser"],
        "code": ["code", "codium", "zed", "cursor"],
        "vscode": ["code", "codium"],
        "vs code": ["code", "codium"],
        "editor": ["gnome-text-editor", "gedit", "kate"],
        "text editor": ["gnome-text-editor", "gedit", "kate"],
        "settings": ["gnome-control-center", "systemsettings"],
        "control center": ["gnome-control-center"],
        "monitor": ["gnome-system-monitor", "plasma-systemmonitor"],
        "system monitor": ["gnome-system-monitor"],
        "calculator": ["gnome-calculator", "kcalc"],
        "music": ["gnome-music", "rhythmbox", "spotify"],
        "video": ["totem", "vlc", "mpv"],
        "slack": ["slack"],
        "discord": ["discord"],
        "thunderbird": ["thunderbird"],
        "mail": ["thunderbird", "geary"],
        "obsidian": ["obsidian"],
        "wireshark": ["wireshark"],
        "virt-manager": ["virt-manager"],
        "virtual machines": ["virt-manager"],
        "docker": ["docker-desktop"],
        "terminal": ["terminal"],
        "shell": ["terminal"],
        "console": ["terminal"],
        "ptyxis": ["ptyxis"],
        "nautilus": ["nautilus"],
        "zed": ["zed"],
        "cursor": ["cursor"],
        "spotify": ["spotify"],
    }
    for alias, names in mapping.items():
        if t == alias:
            return names
    for alias, names in mapping.items():
        if alias in t or t in alias:
            return names
    return [target.strip()]


def _open_app(target: str, cwd: str | None = None) -> tuple[bool, str]:
    t = (target or "").strip()
    if not t:
        return False, "Which application should I open?"
    # Handle "code in workstation suite"
    in_match = re.match(r"^(.+?)\s+(?:in|at|with)\s+(.+)$", t, flags=re.I)
    open_dir: Path | None = None
    if in_match:
        app_part, dir_part = in_match.group(1).strip(), in_match.group(2).strip()
        resolved = _resolve_dir(dir_part, cwd)
        if resolved:
            t = app_part
            open_dir = resolved

    low = t.lower()
    web_apps = {
        "youtube": "https://www.youtube.com",
        "github": "https://github.com",
        "gmail": "https://mail.google.com",
        "google": "https://www.google.com",
        "chatgpt": "https://chatgpt.com",
        "claude": "https://claude.ai",
        "calendar": "https://calendar.google.com",
        "drive": "https://drive.google.com",
    }
    if low in web_apps:
        if _spawn(["xdg-open", web_apps[low]]):
            return True, f"Opening {t}."
        return False, f"I could not open {t}."
    if low in ("terminal", "shell", "console", "command line", "ptyxis"):
        rc = open_terminal(str(open_dir or ""), cwd=cwd)
        return rc == 0, (f"Opening a terminal in {open_dir}." if open_dir else "Opening a terminal.")
    if re.match(r"^(?:localhost|127\.0\.0\.1)(?::\d+)?(?:/.*)?$", low):
        if _spawn(["xdg-open", f"http://{t}"]):
            return True, f"Opening {t}."
        return False, f"Could not open {t}."
    if low.startswith(("http://", "https://")):
        if _spawn(["xdg-open", t]):
            return True, "Opening the link."
        return False, "I could not open that link."
    if low in ("files", "file manager", "folder window"):
        rc = open_directory(str(open_dir or ""), cwd=cwd)
        return rc == 0, "Opening the file manager."
    for name in _app_binaries(t):
        found = which(name)
        if found:
            cmd = [found, str(open_dir)] if open_dir else [found]
            if _spawn(cmd):
                return True, (f"Opening {name} in {open_dir.name}." if open_dir else f"Opening {name}.")
    if which("gtk-launch") and re.match(r"^[A-Za-z0-9_.-]+$", t):
        # Only launch if a matching .desktop entry actually exists
        desk_dirs = [
            HOME / ".local/share/applications",
            Path("/usr/share/applications"),
            Path("/var/lib/flatpak/exports/share/applications"),
            HOME / ".local/share/flatpak/exports/share/applications",
        ]
        if any((d / f"{t}.desktop").exists() for d in desk_dirs):
            if _spawn(["gtk-launch", t]):
                return True, f"Opening {t}."
    if which("xdg-open") and ("://" in t or Path(os.path.expanduser(t)).exists()):
        if _spawn(["xdg-open", os.path.expanduser(t)]):
            return True, f"Opening {t}."
    return False, f"I could not find an application called “{t}”."


def open_terminal(target: str = "", *, cwd: str | None = None,
                  dry_run: bool = False) -> int:
    global _ACTIVE_CWD
    path = _resolve_dir(target, cwd)
    if not path:
        reply = f"I could not find a directory matching “{target}”."
        _say(reply, source="cli")
        return 1
    if path.is_file():
        path = path.parent
    command = _terminal_command(path)
    if not command:
        reply = "I could not find a terminal application."
        _say(reply, source="cli")
        return 1
    if dry_run:
        print("$", " ".join(command))
        return 0
    if not _spawn(command):
        _say("The terminal failed to start.", source="cli")
        return 1
    _ACTIVE_CWD = str(path)
    _say(f"Opening a terminal in {path}.", source="cli")
    return 0


def open_directory(target: str = "", *, cwd: str | None = None,
                   dry_run: bool = False) -> int:
    global _ACTIVE_CWD
    path = _resolve_dir(target, cwd)
    if not path:
        _say(f"I could not find a directory matching “{target}”.", source="cli")
        return 1
    command = ["nautilus", "--new-window", str(path)] if which("nautilus") else ["xdg-open", str(path)]
    if dry_run:
        print("$", " ".join(command))
        return 0
    if not _spawn(command):
        _say("The file manager failed to start.", source="cli")
        return 1
    _ACTIVE_CWD = str(path)
    _say(f"Opening {path}.", source="cli")
    return 0


def open_dashboard(page: str = "overview", *, dry_run: bool = False) -> int:
    command = [_ws_bin(), "dashboard", "--page", page or "overview"]
    if dry_run:
        print("$", " ".join(command))
        return 0
    if not _spawn(command):
        _say("I could not open the dashboard.", source="cli")
        return 1
    _say("Dashboard open.", source="cli")
    return 0


# --------------------------------------------------------------------------
# responses
# --------------------------------------------------------------------------

def _say(reply: str, *, source: str, speak: bool | None = None,
         output: str = "") -> None:
    reply = (reply or "").strip()
    if not reply:
        return
    print(f"🤖 {reply}")
    cfg = config()
    should = cfg.get("speak_replies", True) if speak is None else speak
    if should and not voice.NO_UI:
        if source == "daemon":
            tts.speak_async(reply[:800], voice=str(cfg.get("tts_voice") or ""),
                            rate=float(cfg.get("tts_rate") or 1.0))
        else:
            tts.speak(reply[:800], voice=str(cfg.get("tts_voice") or ""),
                      rate=float(cfg.get("tts_rate") or 1.0))
    if source == "daemon":
        _set_status(last_reply=reply[:500])
    doc = _status_doc()
    _log_exchange(doc.get("last_heard", ""), reply, doc.get("last_action", ""),
                  output, source=source)


# --------------------------------------------------------------------------
# context + fast deterministic intent router
# --------------------------------------------------------------------------

def _context(cwd: str | None = None) -> str:
    projects = []
    root = HOME / "Projects"
    try:
        projects = sorted(p.name for p in root.iterdir()
                          if p.is_dir() and not p.name.startswith("."))[:80]
    except OSError:
        pass
    try:
        names = workspaces.load().get("names", {})
        ws_text = ", ".join(f"{key} {value}" for key, value in sorted(names.items()))
    except Exception:
        ws_text = ""
    last_cwd = cwd or _ACTIVE_CWD
    if not last_cwd:
        try:
            rows = journal.commands_for(today())
            if rows:
                last_cwd = rows[-1].get("cwd", "")
        except Exception:
            pass
    return (
        f"Current directory: {last_cwd or HOME}\n"
        f"Project directories in ~/Projects: {', '.join(projects) or '(none)'}\n"
        f"Workspaces: {ws_text or '(default)'}\n"
        f"Terminal application: {_terminal_name()}\n"
        f"Current local time: {clock()}\n"
    )


def _extract_dir_target(text: str) -> str:
    """Pull a directory name out of natural phrasing when an LLM omits target."""
    t = text.strip().strip(".,!?")
    patterns = (
        r"(?:open|launch|start|new)\s+(?:a\s+)?(?:terminal|shell|console)\s+"
        r"(?:in|at|to|into|inside|for|on)\s+(.+)$",
        r"(?:terminal|shell|console)\s+(?:in|at|to|into|inside|for)\s+(.+)$",
        r"(?:go|cd|navigate|switch|move|take\s+me|bring\s+me)\s+(?:to|into|inside)?\s*(.+)$",
        r"(?:open|show)\s+(?:the\s+)?(?:directory|folder|file\s+manager)\s+(?:at|in|for|of)?\s*(.+)$",
        r"(?:open|show)\s+(.+?)\s+(?:directory|folder)$",
    )
    for pat in patterns:
        m = re.search(pat, t, flags=re.I)
        if m:
            candidate = _clean_dir_phrase(m.group(1))
            if candidate:
                return candidate
    return ""


def _fast_intent(text: str, cwd: str | None = None) -> dict | None:
    """Deterministic instant intent parser for direct desktop/voice commands."""
    raw = text.strip()
    clean = raw.strip(".,!? ").lower()
    if not clean:
        return None

    # Greetings / quick checks (avoid bare "yes" triggering false replies)
    if clean in ("hi", "hello", "hey", "wake up", "are you there", "are you listening"):
        return {"action": "answer", "reply": "Yes, I am listening.", "command": "", "target": ""}
    if clean in ("stop", "cancel", "never mind", "nevermind", "quiet", "silence",
                 "be quiet", "shut up", "sleep", "pause", "pause listening"):
        return {"action": "stop", "reply": "Okay. Pausing for a few minutes.", "command": "", "target": ""}
    if re.match(r"^(?:what(?:'s| is)\s+(?:the\s+)?time|current time|time now)$", clean):
        return {"action": "answer", "reply": f"It is {time.strftime('%I:%M %p').lstrip('0')}.", "command": "", "target": ""}
    if re.match(r"^(?:what(?:'s| is)\s+(?:today(?:'s)?\s+|the\s+)?date|today'?s\s+date)$", clean):
        return {"action": "answer", "reply": f"Today is {time.strftime('%A, %B %d, %Y')}.", "command": "", "target": ""}
    if re.search(r"\bkernel(?:\s+version)?\b", clean):
        return {"action": "run_command", "reply": "Checking kernel version.", "command": "uname -r", "target": ""}
    if re.search(r"\b(?:disk\s+(?:space|usage)|free\s+space|storage\s+left)\b", clean):
        return {"action": "run_command", "reply": "Checking disk usage.", "command": "df -h / /home", "target": ""}
    if re.search(r"\b(?:ram|memory)\s+(?:usage|status|free|left)\b", clean):
        return {"action": "run_command", "reply": "Checking memory usage.", "command": "free -h", "target": ""}
    if re.match(r"^(?:what(?:'s| is)\s+(?:my\s+|the\s+)?)?(?:system\s+)?uptime$", clean):
        return {"action": "run_command", "reply": "Checking uptime.", "command": "uptime -p", "target": ""}

    # Terminal opening + command ("in terminal of Projects type agy", "open terminal and run agy")
    m = re.match(
        r"^(?:please\s+)?(?:in\s+)?(?:a\s+|the\s+)?(?:terminal|shell|console)"
        r"(?:\s+(?:of|in|at|for)\s+(?:the\s+)?(.+?))?\s+"
        r"(?:and\s+)?(?:type|run|start|launch|execute)\s+(.+)$",
        raw, flags=re.I,
    )
    if m:
        dir_raw = _clean_dir_phrase(m.group(1) or "")
        cmd_raw = m.group(2).strip().strip("\"'.,!?")
        cli_cmd = _resolve_cli_command(cmd_raw) or cmd_raw
        return {
            "action": "open_terminal",
            "reply": f"Starting {cli_cmd} in {dir_raw}." if dir_raw else f"Starting {cli_cmd} in a terminal.",
            "command": cli_cmd,
            "target": dir_raw,
        }
    m = re.match(
        r"^(?:please\s+)?(?:open|launch|start|new)\s+(?:a\s+|an\s+|new\s+)?"
        r"(?:terminal|shell|console|ptyxis)(?:[,\s]+(?:window|here|now))?"
        r"(?:[,\s]+(?:in|at|to|into|inside|for|on|with)\s+(.+?))?"
        r"\s+(?:and\s+)?(?:type|run|start|launch|execute)\s+(.+)$",
        raw, flags=re.I,
    )
    if m:
        dir_raw = _clean_dir_phrase(m.group(1) or "")
        cmd_raw = m.group(2).strip().strip("\"'.,!?")
        cli_cmd = _resolve_cli_command(cmd_raw) or cmd_raw
        return {
            "action": "open_terminal",
            "reply": f"Starting {cli_cmd} in {dir_raw}." if dir_raw else f"Starting {cli_cmd} in a terminal.",
            "command": cli_cmd,
            "target": dir_raw,
        }

    # Terminal opening (with optional directory)
    m = re.match(
        r"^(?:please\s+)?(?:open|launch|start|new)\s+(?:a\s+|an\s+|new\s+)?"
        r"(?:terminal|shell|console|ptyxis)(?:[,\s]+(?:window|here|now))?"
        r"(?:[,\s]+(?:in|at|to|into|inside|for|on|with)\s+(.+))?$",
        raw, flags=re.I,
    )
    if m:
        tgt = _clean_dir_phrase(m.group(1) or "")
        return {
            "action": "open_terminal",
            "reply": f"Opening a terminal in {tgt}." if tgt else "Opening a terminal.",
            "command": "",
            "target": tgt,
        }
    m = re.match(r"^(?:please\s+)?(?:terminal|shell|console)\s+(?:in|at|to|inside)\s+(.+)$",
                 raw, flags=re.I)
    if m:
        tgt = _clean_dir_phrase(m.group(1))
        return {"action": "open_terminal", "reply": f"Opening a terminal in {tgt}.", "command": "", "target": tgt}
    m = re.match(r"^(?:please\s+)?open\s+(.+?)\s+in\s+(?:a\s+)?(?:terminal|shell|console)$",
                 raw, flags=re.I)
    if m:
        tgt = _clean_dir_phrase(m.group(1))
        return {"action": "open_terminal", "reply": f"Opening a terminal in {tgt}.", "command": "", "target": tgt}

    # Explicit bare "open the folder" / "open directory" without naming one -> ask instead of guessing
    if re.match(r"^(?:please\s+)?(?:open|show)\s+(?:the\s+|a\s+)?(?:folder|directory)$", clean):
        return {"action": "answer", "reply": "Which folder would you like me to open?", "command": "", "target": ""}

    # Explicit folder / file manager opening
    m = re.match(
        r"^(?:please\s+)?(?:open|show)\s+(?:the\s+)?"
        r"(?:(?:file\s*manager|files|folder)\s+(?:at|in|for|of)?\s*(.+)|(.+?)\s+(?:folder|in\s+files))$",
        raw, flags=re.I,
    )
    if m:
        tgt = _clean_dir_phrase((m.group(1) or m.group(2) or ""))
        if tgt:
            return {"action": "open_directory", "reply": f"Opening {tgt}.", "command": "", "target": tgt}

    # Directory navigation ("go to <dir>", "cd <dir>", "open directory <dir>")
    m = re.match(
        r"^(?:please\s+)?(?:go\s+to|go\s+into|go\s+inside|cd(?:\s+to|\s+into)?|"
        r"change\s+directory\s+(?:to\s+)?|switch\s+(?:to\s+)?directory\s+|"
        r"take\s+me\s+to|bring\s+me\s+to|work\s+in)\s+(.+)$",
        raw, flags=re.I,
    )
    if m:
        candidate = m.group(1).strip()
        if re.search(r"\bworkspace\b", candidate, flags=re.I):
            ws_tgt = re.sub(r"\bworkspace\b", "", candidate, flags=re.I).strip()
            return {"action": "workspace", "reply": "", "command": "", "target": ws_tgt}
        if re.search(r"\b(?:files|file\s+manager|folder)\b", candidate, flags=re.I):
            tgt = _clean_dir_phrase(candidate)
            return {"action": "open_directory", "reply": f"Opening {tgt}.", "command": "", "target": tgt}
        tgt = _clean_dir_phrase(candidate)
        return {"action": "open_terminal", "reply": f"Opening a terminal in {tgt}.", "command": "", "target": tgt}

    m = re.match(r"^(?:please\s+)?(?:open|show)\s+(?:the\s+)?directory\s+(.+)$", raw, flags=re.I)
    if m:
        tgt = _clean_dir_phrase(m.group(1))
        return {"action": "open_directory", "reply": f"Opening {tgt}.", "command": "", "target": tgt}
    m = re.match(r"^(?:please\s+)?open\s+(.+?)\s+directory$", raw, flags=re.I)
    if m:
        tgt = _clean_dir_phrase(m.group(1))
        return {"action": "open_directory", "reply": f"Opening {tgt}.", "command": "", "target": tgt}

    # Dashboard pages
    dash_pages = {p[0] for p in dashboard.PAGES}
    if re.match(r"^(?:please\s+)?(?:open|show|launch)\s+(?:the\s+)?(?:khonshu\s+)?dashboard\b", clean):
        page = "overview"
        for p in dash_pages:
            if p in clean:
                page = p
                break
        return {"action": "open_dashboard", "reply": "Opening the dashboard.", "command": "", "target": page}
    m = re.match(r"^(?:please\s+)?(?:open|show)\s+(?:the\s+)?([a-z ]+?)\s+(?:page|tab|view)$", clean)
    if m:
        p = m.group(1).strip().replace(" ", "")
        if p in dash_pages:
            return {"action": "open_dashboard", "reply": f"Opening {m.group(1).strip()}.", "command": "", "target": p}

    # Workspaces
    m = re.match(r"^(?:please\s+)?(?:switch\s+to\s+|go\s+to\s+|open\s+)?workspace\s+(.+)$", raw, flags=re.I)
    if m:
        return {"action": "workspace", "reply": "", "command": "", "target": m.group(1).strip()}

    # Suite tools
    if re.search(r"\b(?:run|do|start)\s+(?:a\s+)?(?:security|guardian)\s+(?:check|scan)\b", clean) or clean in ("guardian check", "security check"):
        return {"action": "guardian_check", "reply": "", "command": "", "target": ""}
    if re.search(r"\b(?:guardian|security)\s+(?:status|score|posture|health)\b|\b(?:is\s+guardian|guardian\s+is)\s+(?:ok|okay|healthy|fine|green|good)\b", clean) or clean in ("am i safe", "guardian"):
        return {"action": "guardian_status", "reply": "", "command": "", "target": ""}
    if re.search(r"\b(?:top\s+talkers|network\s+top|using\s+(?:the\s+)?network|network\s+status|network\s+activity)\b", clean):
        return {"action": "network_top", "reply": "", "command": "", "target": ""}
    if re.search(r"\b(?:journal\s+report|daily\s+report|today'?s\s+report|build\s+report)\b", clean):
        return {"action": "journal_report", "reply": "", "command": "", "target": ""}
    if re.search(r"\b(?:time\s*machine|snapshots?|rewind\s+points?)\b", clean):
        return {"action": "time_machine_list", "reply": "", "command": "", "target": ""}
    if re.search(r"\b(?:health\s+(?:scan|check)|heal(?:\s+devbox)?|system\s+health)\b", clean):
        return {"action": "heal", "reply": "", "command": "", "target": ""}
    if re.match(r"^(?:please\s+)?(?:take\s+(?:a\s+)?)?screenshot$", clean):
        return {"action": "screenshot", "reply": "Taking a screenshot.", "command": "", "target": ""}

    # Notes
    m = re.match(r"^(?:please\s+)?(?:take\s+(?:a\s+)?note|note\s+that|remember(?:\s+that)?|add\s+note)\s*[:,-]?\s*(.+)$",
                 raw, flags=re.I)
    if m:
        return {"action": "note", "reply": "Noted.", "command": "", "target": m.group(1).strip()}

    # Media & volume controls
    if re.search(r"\b(?:volume\s+up|louder|increase\s+volume|turn\s+up\s+(?:the\s+)?volume)\b", clean):
        return {"action": "media_volume", "reply": "", "command": "volume_up", "target": ""}
    if re.search(r"\b(?:volume\s+down|quieter|lower\s+volume|decrease\s+volume|turn\s+down\s+(?:the\s+)?volume)\b", clean):
        return {"action": "media_volume", "reply": "", "command": "volume_down", "target": ""}
    if clean in ("mute", "mute audio", "mute sound", "mute volume"):
        return {"action": "media_volume", "reply": "", "command": "mute", "target": ""}
    if clean in ("unmute", "unmute audio", "unmute sound", "unmute volume"):
        return {"action": "media_volume", "reply": "", "command": "unmute", "target": ""}
    if re.match(r"^(?:pause|play|resume)\s+(?:music|media|audio|song|video|playback)$", clean):
        cmd_k = "pause_media" if clean.startswith("pause") else "play_media"
        return {"action": "media_volume", "reply": "", "command": cmd_k, "target": ""}
    if re.match(r"^(?:next|skip)\s+(?:song|track|music|video)$", clean):
        return {"action": "media_volume", "reply": "", "command": "next_track", "target": ""}
    if re.match(r"^(?:previous|prev|last)\s+(?:song|track|music|video)$", clean):
        return {"action": "media_volume", "reply": "", "command": "prev_track", "target": ""}

    # Clipboard reading
    if re.search(r"\b(?:read\s+clipboard|what\s+did\s+i\s+copy|clipboard\s+contents?)\b", clean):
        return {"action": "read_clipboard", "reply": "", "command": "", "target": ""}

    # Web search ("search youtube for ...", "search google for ...")
    m_search = re.match(
        r"^(?:please\s+)?search\s+(youtube|google|github)\s+(?:for\s+)?(.+)$",
        raw, flags=re.I,
    )
    if m_search:
        engine = m_search.group(1).lower()
        q_enc = urllib.parse.quote_plus(m_search.group(2).strip())
        urls = {
            "youtube": f"https://www.youtube.com/results?search_query={q_enc}",
            "google": f"https://www.google.com/search?q={q_enc}",
            "github": f"https://github.com/search?q={q_enc}",
        }
        return {"action": "open_app", "reply": f"Searching {engine}.", "command": "", "target": urls[engine]}

    # Live terminal reading / error fixing / Ctrl+C / clear
    if re.search(r"\b(?:read|show|check|what(?:'s| is)\s+in)\s+(?:the\s+)?terminal\b", clean):
        return {"action": "read_terminal", "reply": "", "command": "", "target": ""}
    if re.search(r"\bfix\s+(?:the\s+)?(?:terminal\s+error|last\s+error|error\s+in\s+terminal)\b", clean):
        return {"action": "read_terminal", "reply": "", "command": "fix", "target": ""}
    if re.search(r"\b(?:press\s+ctrl\s*c|control\s+c|ctrl\s+c|stop\s+(?:the\s+)?(?:server|dev\s+server|process))\b", clean):
        return {"action": "type_terminal", "reply": "Stopping.", "command": "__CTRL_C__", "target": ""}
    if clean in ("clear terminal", "type clear", "clear"):
        return {"action": "type_terminal", "reply": "Cleared.", "command": "clear", "target": ""}

    # Run/start/build/test project ("run the project", "run opportune", "start dev server")
    m_proj = re.match(
        r"^(?:please\s+)?(?:run|start|build|test)\s+(?:the\s+|this\s+)?(?:(dev\s+server|server|project)|(.+?)\s+project)$",
        raw, flags=re.I,
    )
    if m_proj:
        verb = raw.split()[0].lower()
        mode = "test" if verb == "test" else ("build" if verb == "build" else "dev")
        proj_tgt = _clean_dir_phrase(m_proj.group(2) or "")
        return {"action": "run_project", "reply": "", "command": mode, "target": proj_tgt}

    # "type <cmd> in <dir> folder"
    m_type_dir = re.match(
        r"^(?:please\s+)?(?:can\s+you\s+)?type\s+(.+?)\s+in\s+(?:the\s+)?(.+?)(?:\s+(?:folder|directory|project|terminal)s?)?$",
        raw, flags=re.I,
    )
    if m_type_dir:
        cmd_part = _strip_terminal_wrapper(m_type_dir.group(1).strip().strip("\"'.,!?"))
        dir_part = _clean_dir_phrase(m_type_dir.group(2))
        if dir_part.lower() in ("terminal", "shell", "console"):
            dir_part = ""
        cli_hit = _resolve_cli_command(cmd_part)
        return {
            "action": "open_terminal",
            "reply": "",
            "command": cli_hit or cmd_part,
            "target": dir_part,
        }

    # Bare "type <cmd>" -> type directly into live Khonshu terminal window!
    m_type = re.match(r"^(?:please\s+)?(?:can\s+you\s+)?type\s+(.+)$", raw, flags=re.I)
    if m_type:
        typed_cmd = _strip_terminal_wrapper(m_type.group(1).strip().strip("\"'.,!?"))
        if typed_cmd:
            cli_hit = _resolve_cli_command(typed_cmd)
            return {
                "action": "type_terminal",
                "reply": "",
                "command": cli_hit or typed_cmd,
                "target": "",
            }

    # Open known apps / web apps / CLI tools directly (before fuzzy directory guessing)
    m = re.match(r"^(?:please\s+)?(?:open|launch|start)\s+(?:the\s+)?(.+)$", raw, flags=re.I)
    if m:
        candidate = m.group(1).strip()
        cli_hit = _resolve_cli_command(candidate)
        if cli_hit:
            return {
                "action": "open_terminal",
                "reply": f"Starting {cli_hit} in a terminal.",
                "command": cli_hit,
                "target": "",
            }
        # Support "<dir> open <cli>" or "<cli> in <dir>"
        in_cli = re.match(r"^(.+?)\s+(?:in|inside|at)\s+(.+)$", candidate, flags=re.I)
        if in_cli:
            c_left = _resolve_cli_command(in_cli.group(1))
            d_right = _clean_dir_phrase(in_cli.group(2))
            if c_left and d_right:
                return {
                    "action": "open_terminal",
                    "reply": f"Starting {c_left} in {d_right}.",
                    "command": c_left,
                    "target": d_right,
                }
        head = candidate.lower().split()[0]
        known = {
            "firefox", "chrome", "chromium", "code", "vscode", "vs", "zed", "cursor",
            "files", "nautilus", "settings", "calculator", "monitor", "wireshark",
            "slack", "discord", "thunderbird", "spotify", "obsidian", "vlc", "browser",
            "youtube", "github", "gmail", "google", "chatgpt", "claude", "calendar", "drive",
        }
        if head in known:
            return {"action": "open_app", "reply": "", "command": "", "target": candidate}
        # Only open a matching directory when the match is strong and it's not a CLI/command phrase
        if not re.search(r"\b(?:cli|terminal|command|type|run|folder|directory|app|application)\b",
                         candidate, flags=re.I):
            resolved = _resolve_dir(candidate, cwd, allow_empty_cwd=False, min_fuzzy=0.85)
            if resolved:
                return {
                    "action": "open_terminal",
                    "reply": f"Opening a terminal in {resolved.name}.",
                    "command": "",
                    "target": str(resolved),
                }

    return None


def _post_fix_intent(text: str, result: dict) -> dict:
    """Recover missing target or fix common LLM misclassifications."""
    action = str(result.get("action") or "answer").strip().lower()
    target = str(result.get("target") or "").strip()
    command = str(result.get("command") or "").strip()
    if action in ("open_terminal", "open_directory") and not target:
        recovered = _target_from_command(command) or _extract_dir_target(text)
        if recovered:
            result["target"] = recovered
    if action == "open_terminal" and command:
        cleaned_cmd = _strip_terminal_wrapper(command)
        cli = _resolve_cli_command(cleaned_cmd)
        result["command"] = cli or cleaned_cmd
    if action == "run_command" and not command and target:
        if re.search(r"\b(terminal|shell|directory|folder)\b", text, flags=re.I):
            result["action"] = "open_terminal"
    return result


_KHONSHU_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_projects",
            "description": "List project folders in ~/Projects and standard directories.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_directory",
            "description": "Check if a directory name resolves to an actual local path.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Directory name or path"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "which_program",
            "description": "Check if a CLI or GUI executable exists on this workstation.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "Program or CLI alias"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_terminal",
            "description": "Open a terminal window, optionally in a directory and/or running a command inside it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "directory": {"type": "string", "description": "Directory name or path (optional)"},
                    "command": {"type": "string", "description": "Command or CLI tool to start inside the terminal (optional)"},
                    "reply": {"type": "string", "description": "Short spoken confirmation"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_directory",
            "description": "Open an explicitly named folder in the file manager.",
            "parameters": {
                "type": "object",
                "properties": {
                    "directory": {"type": "string", "description": "Exact folder name or path"},
                    "reply": {"type": "string"},
                },
                "required": ["directory"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_app",
            "description": "Launch a GUI application or supported web app (youtube, github, gmail, google, chatgpt, claude) by name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "directory": {"type": "string"},
                    "reply": {"type": "string"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a Fedora/zsh command (for machine queries, status, processes, disk, git, etc.).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "reply": {"type": "string"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_dashboard",
            "description": "Open the Khonshu Workstation dashboard or a specific page.",
            "parameters": {
                "type": "object",
                "properties": {
                    "page": {"type": "string", "description": "overview, guardian, network, journal, timemachine, heal, khonshu"},
                    "reply": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_terminal",
            "description": "Type and execute a command or control key inside the live Khonshu terminal window.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Command to type (or __CTRL_C__ for Ctrl+C)"},
                    "reply": {"type": "string"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_project",
            "description": "Detect and run/start/build/test a project in the live terminal.",
            "parameters": {
                "type": "object",
                "properties": {
                    "directory": {"type": "string", "description": "Project name/path (empty for active project)"},
                    "mode": {"type": "string", "enum": ["dev", "build", "test"]},
                    "reply": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_terminal",
            "description": "Read recent output from the live Khonshu terminal or diagnose errors.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fix_errors": {"type": "boolean"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "media_volume",
            "description": "Control system volume or active media playback.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "enum": ["volume_up", "volume_down", "mute", "unmute", "play_pause", "next_track", "prev_track"],
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_clipboard",
            "description": "Read the current Wayland clipboard text.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "suite_tool",
            "description": "Invoke a built-in workstation action or workspace switch.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "workspace", "guardian_status", "guardian_check",
                            "network_top", "journal_report", "time_machine_list",
                            "heal", "screenshot", "note", "stop",
                        ],
                    },
                    "target": {"type": "string", "description": "Workspace name/number or note text"},
                    "reply": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
]


def _route_intent(text: str, cwd: str | None = None, cfg: dict | None = None) -> dict:
    """Route a user phrase deterministically first, then via Ollama tool-calling."""
    fast = _fast_intent(text, cwd)
    if fast is not None:
        return fast
    cfg = cfg or config()
    model = cfg.get("model") or None

    def inspect_fn(name: str, args: dict) -> str | None:
        if name == "list_projects":
            root = HOME / "Projects"
            items = []
            try:
                items = sorted(p.name for p in root.iterdir()
                               if p.is_dir() and not p.name.startswith("."))[:50]
            except OSError:
                pass
            return json.dumps({"projects": items, "standard": ["Desktop", "Documents", "Downloads"]})
        if name == "find_directory":
            q = str(args.get("query") or "").strip()
            found = _resolve_dir(q, cwd, allow_empty_cwd=False) if q else None
            return str(found) if found else "not found"
        if name == "which_program":
            prog = str(args.get("name") or "").strip()
            cli = _resolve_cli_command(prog)
            if cli:
                return f"CLI binary: {cli} -> {which(cli)}"
            for candidate in _app_binaries(prog):
                resolved = which(candidate)
                if resolved:
                    return f"App binary: {candidate} -> {resolved}"
            return "not found"
        return None

    def map_action(name: str, args: dict, content: str) -> dict | None:
        reply = str(args.get("reply") or content or "").strip()
        if name == "open_terminal":
            return {
                "action": "open_terminal",
                "reply": reply,
                "target": str(args.get("directory") or "").strip(),
                "command": str(args.get("command") or "").strip(),
            }
        if name == "open_directory":
            return {
                "action": "open_directory",
                "reply": reply,
                "target": str(args.get("directory") or "").strip(),
                "command": "",
            }
        if name == "open_app":
            app_name = str(args.get("name") or "").strip()
            dir_name = str(args.get("directory") or "").strip()
            target = f"{app_name} in {dir_name}" if (app_name and dir_name) else app_name
            return {"action": "open_app", "reply": reply, "target": target, "command": ""}
        if name == "run_command":
            return {
                "action": "run_command",
                "reply": reply,
                "command": str(args.get("command") or "").strip(),
                "target": "",
            }
        if name == "open_dashboard":
            return {
                "action": "open_dashboard",
                "reply": reply,
                "target": str(args.get("page") or "overview").strip(),
                "command": "",
            }
        if name == "type_terminal":
            return {
                "action": "type_terminal",
                "reply": reply,
                "command": str(args.get("text") or "").strip(),
                "target": "",
            }
        if name == "run_project":
            return {
                "action": "run_project",
                "reply": reply,
                "command": str(args.get("mode") or "dev").strip(),
                "target": str(args.get("directory") or "").strip(),
            }
        if name == "read_terminal":
            return {
                "action": "read_terminal",
                "reply": reply,
                "command": "fix" if args.get("fix_errors") else "",
                "target": "",
            }
        if name == "media_volume":
            return {
                "action": "media_volume",
                "reply": reply,
                "command": str(args.get("command") or "").strip(),
                "target": "",
            }
        if name == "read_clipboard":
            return {"action": "read_clipboard", "reply": reply, "command": "", "target": ""}
        if name == "suite_tool":
            return {
                "action": str(args.get("action") or "answer").strip(),
                "reply": reply,
                "target": str(args.get("target") or "").strip(),
                "command": "",
            }
        return None

    routed = ai.route_with_tools(
        text, _KHONSHU_TOOLS, inspect_fn, map_action,
        model=model, context=_context(cwd),
    )
    return _post_fix_intent(text, routed)


def dispatch(text: str, source: str = "voice", cwd: str | None = None,
             dry_run: bool = False, require_wake: bool = False) -> int:
    """Route one request. Single entry point for all voice and text actions."""
    global _PAUSED_UNTIL, _ACTIVE_CWD
    ensure_config()
    text = (text or "").strip()
    if not text:
        return 0

    cfg = config()
    if require_wake:
        text, heard = strip_wake(text, cfg)
        if not heard:
            return 0
        if not text:
            _say("Yes?", source=source)
            return 0

    print(f"🗣  {text}")
    _status_doc()["last_heard"] = text[:300]
    _status_doc()["last_action"] = "thinking"
    if source == "daemon":
        _set_status("thinking", last_heard=text[:300], last_action="thinking")

    result = _route_intent(text, cwd, cfg)

    action = str(result.get("action") or "answer").strip().lower()
    reply = str(result.get("reply") or "").strip()
    target = str(result.get("target") or "").strip()
    command = voice._clean_command(str(result.get("command") or ""))

    _status_doc()["last_action"] = action
    if source == "daemon":
        _set_status(last_action=action)
    if dry_run:
        print(json.dumps({"text": text, "intent": result}, indent=2))
        return 0

    if action == "run_command":
        if reply:
            _say(reply, source=source)
        if not command:
            _say("I could not build a safe command for that.", source=source)
            return 1
        if source == "daemon":
            _set_status("acting", last_action="run_command")
        safe = bool(cfg.get("auto_run_readonly", True)) and _read_only(command)
        run_cwd = cwd or _ACTIVE_CWD or os.getcwd()
        if run_cwd and Path(run_cwd).is_dir():
            prev_cwd = os.getcwd()
            try:
                os.chdir(run_cwd)
                rc, output = voice.execute_capture(
                    command, show_window=bool(cfg.get("show_command_output", False)),
                    confirm=not safe)
            finally:
                os.chdir(prev_cwd)
        else:
            rc, output = voice.execute_capture(
                command, show_window=bool(cfg.get("show_command_output", False)),
                confirm=not safe)
        if rc == 0:
            spoken = output if output and len(output) <= 500 else (
                "Command finished." if not output else output.splitlines()[-1][:300])
            _say(spoken, source=source, output=output)
        else:
            first = output.splitlines()[0] if output else "no output"
            _say(f"Command failed. {first[:240]}", source=source, output=output)
        if source == "daemon":
            _set_status("listening")
        return rc

    if action == "open_terminal":
        path = _resolve_dir(target, cwd, allow_empty_cwd=True)
        if not path and command:
            hint = _target_from_command(command)
            if hint:
                path = _resolve_dir(hint, cwd, allow_empty_cwd=False)
        if not path:
            _say(f"I could not find a directory matching “{target}”.", source=source)
            if source == "daemon":
                _set_status("listening")
            return 1
        final_path = path if not path.is_file() else path.parent
        run_cmd = _strip_terminal_wrapper(command)
        if run_cmd:
            if not _safe_terminal_startup(run_cmd):
                if not voice._confirm_command(run_cmd):
                    _say("Cancelled.", source=source)
                    if source == "daemon":
                        _set_status("listening")
                    return 0
        if not _open_live_terminal(final_path, run_cmd=run_cmd):
            _say("I could not find a terminal application.", source=source)
            if source == "daemon":
                _set_status("listening")
            return 1
        _ACTIVE_CWD = str(final_path)
        if run_cmd:
            _say(reply or f"Starting {run_cmd} in {final_path.name}.", source=source)
        else:
            _say(f"Opening terminal in {final_path.name}.", source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "type_terminal":
        typed = _strip_terminal_wrapper(command or target)
        if not typed:
            _say("What should I type?", source=source)
            if source == "daemon":
                _set_status("listening")
            return 1
        base_dir = _resolve_dir("", cwd, allow_empty_cwd=True) or HOME
        if not _tmux_has_session() or not _tmux_attached():
            if not _open_live_terminal(base_dir):
                _say("Could not open terminal.", source=source)
                if source == "daemon":
                    _set_status("listening")
                return 1
            time.sleep(0.45)
        if typed == "__CTRL_C__":
            _send_tmux_command("", raw_key="C-c")
            _say(reply or "Sent Control C.", source=source)
            if source == "daemon":
                _set_status("listening")
            return 0
        if not _safe_terminal_startup(typed):
            if not voice._confirm_command(typed):
                _say("Cancelled.", source=source)
                if source == "daemon":
                    _set_status("listening")
                return 0
        ok = _send_tmux_command(typed, press_enter=True)
        _say(reply or (f"Typed {typed}." if ok else "Could not type into terminal."), source=source)
        if source == "daemon":
            _set_status("listening")
        return 0 if ok else 1

    if action == "run_project":
        mode = command if command in ("dev", "build", "test") else "dev"
        path = _resolve_dir(target, cwd, allow_empty_cwd=True)
        if not path:
            _say(f"I could not find project {target}.", source=source)
            if source == "daemon":
                _set_status("listening")
            return 1
        proj_cmd, origin = _detect_project_command(path, mode=mode)
        if not proj_cmd:
            _say(f"No runnable project script found in {path.name}.", source=source)
            if source == "daemon":
                _set_status("listening")
            return 1
        if not _safe_terminal_startup(proj_cmd):
            if not voice._confirm_command(proj_cmd):
                _say("Cancelled.", source=source)
                if source == "daemon":
                    _set_status("listening")
                return 0
        if not _open_live_terminal(path, run_cmd=proj_cmd):
            _say("Could not launch terminal.", source=source)
            if source == "daemon":
                _set_status("listening")
            return 1
        _ACTIVE_CWD = str(path)
        _say(reply or f"Running {proj_cmd} in {path.name}.", source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "read_terminal":
        captured = _read_terminal(55)
        if not captured:
            _say("No active Khonshu terminal output yet.", source=source)
            if source == "daemon":
                _set_status("listening")
            return 0
        if command == "fix":
            advice = ai.fix(error=captured[-2500:], cwd=_ACTIVE_CWD or str(HOME))
            short = " ".join(advice.splitlines()[:3])[:300] if advice else "Could not analyze error."
            _say(short, source=source, output=captured)
        else:
            tail_lines = [ln.strip() for ln in captured.splitlines() if ln.strip()][-4:]
            _say(" ; ".join(tail_lines)[:260] or "Terminal is blank.", source=source, output=captured)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "media_volume":
        ok, msg = _media_volume(command)
        _say(reply or msg, source=source)
        if source == "daemon":
            _set_status("listening")
        return 0 if ok else 1

    if action == "read_clipboard":
        res = run(["wl-paste", "-n"], timeout=3) if which("wl-paste") else None
        clip = (res.stdout or "").strip() if (res and res.returncode == 0) else ""
        _say((f"Clipboard has: {clip[:220]}" if clip else "Clipboard is empty."), source=source, output=clip)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "open_directory":
        if not target or _clean_dir_phrase(target).lower() in ("", "folder", "directory", "the folder"):
            _say("Which folder would you like me to open?", source=source)
            if source == "daemon":
                _set_status("listening")
            return 0
        path = _resolve_dir(target, cwd, allow_empty_cwd=False)
        if not path and command:
            hint = _target_from_command(command)
            if hint:
                path = _resolve_dir(hint, cwd, allow_empty_cwd=False)
        if not path:
            _say(f"I could not find a directory matching “{target}”.", source=source)
            if source == "daemon":
                _set_status("listening")
            return 1
        cmd = ["nautilus", "--new-window", str(path)] if which("nautilus") else ["xdg-open", str(path)]
        _spawn(cmd)
        _ACTIVE_CWD = str(path)
        _say(f"Opening {path}.", source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "open_app":
        ok, message = _open_app(target or text.rsplit(" ", 1)[-1], cwd)
        _say(reply if ok and reply else message, source=source)
        if source == "daemon":
            _set_status("listening")
        return 0 if ok else 1

    if action == "open_dashboard":
        _spawn([_ws_bin(), "dashboard", "--page", target or "overview"])
        _say(reply or "Opening the dashboard.", source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "workspace":
        names = workspaces.load().get("names", {})
        wanted = target.lower().strip()
        index = None
        if wanted.isdigit():
            index = int(wanted)
        else:
            for key, name in names.items():
                if wanted == str(name).lower() or wanted in str(name).lower():
                    index = int(key)
                    break
        if not index:
            _say(reply or "Which workspace number or name?", source=source)
            if source == "daemon":
                _set_status("listening")
            return 1
        workspaces.go(index)
        _say(reply or f"Switching to workspace {index}.", source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "guardian_status":
        st = load_json(guardian.STATUS_PATH, None) or guardian.evaluate(write=True)
        risky = st.get("risky") or []
        message = (f"Guardian is {st.get('level', 'green')} at "
                   f"{st.get('score', 100)} out of 100. "
                   f"{st.get('summary', 'no changes')}.")
        if risky:
            message += f" {len(risky)} unexpected wildcard listener(s)."
        _say(reply or message, source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "guardian_check":
        st = guardian.evaluate(write=True)
        message = (f"Check complete. Guardian is {st.get('level', 'green')} at "
                   f"{st.get('score', 100)} out of 100. "
                   f"{st.get('summary', 'no changes')}.")
        _say(reply or message, source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "network_top":
        cutoff = time.time() - 3600
        rows = db.q(
            "SELECT process, peer, SUM(MAX(0, bytes_sent - start_sent) + "
            "MAX(0, bytes_recv - start_recv)) AS total "
            "FROM net_intervals WHERE last_ts >= ? GROUP BY process, peer "
            "ORDER BY total DESC LIMIT 5", (cutoff,),
        )
        if not rows:
            message = "No network activity recorded in the last hour."
        else:
            top = rows[0]
            message = (f"The top endpoint in the last hour is "
                       f"{top['process'] or 'an unknown process'} talking to {top['peer']} "
                       f"with {top['total'] or 0} bytes.")
            others = ", ".join(f"{r['process'] or '?'} to {r['peer']}" for r in rows[1:3])
            if others:
                message += f" Also {others}."
        _say(reply or message, source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "journal_report":
        path = journal.report(use_ai=True)
        if path and str(path):
            message = reply or f"Today's report is ready at {path}."
        else:
            message = reply or "There are no journal entries for today yet."
        _say(message, source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "time_machine_list":
        rows = db.q("SELECT COUNT(*) AS n FROM tm_events")[0]["n"]
        latest = db.q("SELECT * FROM tm_events ORDER BY ts DESC LIMIT 1")
        if not rows:
            message = "There are no Time Machine snapshots yet."
        elif latest:
            item = latest[0]
            message = (f"There are {rows} snapshots. The newest is in "
                       f"{Path(item['cwd']).name} from {clock(item['ts'])}.")
        else:
            message = f"There are {rows} snapshots."
        _say(reply or message, source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "heal":
        results = heal.run_checks(False, Path(cwd or _ACTIVE_CWD or HOME))
        failed = sum(1 for item in results if item.get("status") == "fail")
        warned = sum(1 for item in results if item.get("status") == "warn")
        message = (f"Health scan finished. {failed} failures, {warned} warnings. "
                   + ("Run ws heal --fix to repair the safe items."
                      if failed else "Everything important looks healthy."))
        _say(reply or message, source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "screenshot":
        path = shot.capture()
        if path:
            journal.log_extra("shot", str(path), str(path))
            _say(f"Screenshot saved to {path.name}.", source=source)
        else:
            _say("Screenshot cancelled or failed.", source=source)
        if source == "daemon":
            _set_status("listening")
        return 0 if path else 1

    if action == "note":
        note_text = target or text
        journal.log_extra("note", note_text)
        _say(reply or "Noted.", source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    if action == "stop":
        tts.stop()
        _PAUSED_UNTIL = time.time() + max(1, int(cfg.get("pause_minutes", 5))) * 60
        _say(reply or "Okay. I will be quiet for a few minutes.", source=source)
        if source == "daemon":
            _set_status("paused", paused=True, paused_until=_PAUSED_UNTIL)
        return 0

    if action in ("answer", "none"):
        message = reply or ("Okay." if action == "none" else "I did not catch that.")
        _say(message, source=source)
        if source == "daemon":
            _set_status("listening")
        return 0

    _say(reply or f"I heard “{text}” but I am not sure what to do.", source=source)
    if source == "daemon":
        _set_status("listening")
    return 0


# --------------------------------------------------------------------------
# audio sources + recording + voice activity detection
# --------------------------------------------------------------------------

def list_audio_sources() -> list[dict]:
    """List available PipeWire/PulseAudio input sources (excluding monitors)."""
    sources = []
    if which("pactl"):
        out = run(["pactl", "list", "short", "sources"], timeout=4).stdout
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            name = parts[1].strip()
            if ".monitor" in name:
                continue
            kind = "builtin" if "alsa_input" in name else (
                "bluetooth" if "bluez" in name else "input")
            label = "Built-in Microphone" if "alsa_input" in name else (
                "Bluetooth Headset Mic" if "bluez" in name else name)
            sources.append({"name": name, "kind": kind, "label": label})
    return sources


def _source_by_kind(sources: list[dict], kind: str) -> str | None:
    """Return the first PipeWire source name matching *kind*, if present."""
    for src in sources:
        if src["kind"] == kind:
            return src["name"]
    return None


def resolve_audio_source(setting: str = "auto") -> str | None:
    """Resolve config audio_source ('auto', 'bluetooth', 'default', 'builtin', or node name)."""
    choice = (setting or "auto").strip()
    if choice in ("", "default"):
        return None
    sources = list_audio_sources()
    if choice in ("auto", "builtin"):
        return _source_by_kind(sources, "builtin")
    if choice == "bluetooth":
        return _source_by_kind(sources, "bluetooth") or _source_by_kind(sources, "builtin")
    for src in sources:
        if src["name"] == choice:
            return choice
    # Fall back to built-in mic when a saved external/Bluetooth source is absent.
    return _source_by_kind(sources, "builtin")


def _make_speech_filter():
    try:
        import numpy as np
        from scipy.signal import butter, sosfilt
        sos = butter(4, [220, 3800], btype="bandpass", fs=RATE, output="sos")
        zi = np.zeros((sos.shape[0], 2), dtype=np.float64)
        return np, sos, sosfilt, zi
    except Exception:
        return None


def _rms(chunk: bytes, filt_state=None) -> tuple[float, object]:
    if filt_state is not None:
        np, sos, sosfilt, zi = filt_state
        arr = np.frombuffer(chunk, dtype=np.int16).astype(np.float64)
        if not arr.size:
            return 0.0, filt_state
        arr = arr - arr.mean()
        y, next_zi = sosfilt(sos, arr, zi=zi)
        return float(np.sqrt(np.mean(y * y))), (np, sos, sosfilt, next_zi)
    samples = array.array("h")
    samples.frombytes(chunk)
    if sys.byteorder == "big":
        samples.byteswap()
    n = len(samples)
    if not n:
        return 0.0, None
    mean = sum(samples) / n
    return math.sqrt(sum((value - mean) * (value - mean) for value in samples) / n), None


def _read_exact(stream, size: int) -> bytes:
    """Read exactly *size* bytes from a stream unless EOF is reached."""
    if not stream:
        return b""
    buf = bytearray()
    while len(buf) < size:
        part = stream.read(size - len(buf))
        if not part:
            break
        buf.extend(part)
    return bytes(buf)


def _write_wav(path: Path, frames: list[bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        for frame in frames:
            wav.writeframes(frame)


def _start_recorder(target: str | None = None) -> subprocess.Popen | None:
    if which("pw-record"):
        cmd = ["pw-record", "--raw", "--rate", str(RATE), "--channels", "1",
               "--format", "s16"]
        if target:
            cmd += ["--target", target]
        cmd.append("-")
        try:
            return subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass
    if which("parec"):
        cmd = ["parec", "--raw", f"--rate={RATE}", "--channels=1", "--format=s16le"]
        if target:
            cmd += ["-d", target]
        try:
            return subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass
    return None


_CONTROL_MTIME = 0.0


def _sync_control() -> None:
    global _PAUSED_UNTIL, _CONTROL_MTIME
    try:
        st = CONTROL_PATH.stat()
    except OSError:
        return
    if st.st_mtime == _CONTROL_MTIME:
        return
    _CONTROL_MTIME = st.st_mtime
    data = load_json(CONTROL_PATH, {}) or {}
    if "paused_until" in data:
        _PAUSED_UNTIL = float(data.get("paused_until") or 0.0)


def _consume_trigger() -> bool:
    if not TRIGGER_PATH.exists():
        return False
    try:
        data = load_json(TRIGGER_PATH, {}) or {}
        TRIGGER_PATH.unlink()
        return (time.time() - float(data.get("ts", 0))) < 20
    except OSError:
        return False


def _compute_threshold(noise: float, sens_key: str, min_thresh: float,
                       start_mult: float) -> float:
    """Compute speech-onset threshold cleanly across both quiet and high-gain mics."""
    if noise <= 400.0:
        return max(min_thresh, noise * start_mult)
    high_table = {
        "high": (1.38, 450.0),
        "balanced": (1.62, 700.0),
        "noisy": (2.00, 1100.0),
    }
    hi_mult, hi_add = high_table.get(sens_key, (1.62, 700.0))
    return max(min_thresh, min(14000.0, max(noise * hi_mult, noise + hi_add)))


class _VadSession:
    """Unified Silero+openWakeWord neural VAD with seamless RMS energy fallback."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.sock: socket.socket | None = None
        self.wake_active = False
        self.need_reset = False
        self._last_probe = 0.0
        self.calibration: list[float] = []
        self.noise = 60.0
        self.threshold = float(cfg.get("vad_threshold") or 0) or 145.0
        self._sync_cfg(cfg)

    def _sync_cfg(self, cfg: dict) -> None:
        self.cfg = cfg
        self.sens_key = str(cfg.get("sensitivity") or "balanced").lower()
        self.start_mult, self.keep_mult, self.min_thresh = SENSITIVITY_MULT.get(
            self.sens_key, SENSITIVITY_MULT["balanced"])
        self.fixed_threshold = float(cfg.get("vad_threshold") or 0)
        if self.fixed_threshold:
            self.threshold = self.fixed_threshold
        base_prob = float(cfg.get("vad_prob_threshold", 0.48))
        prob_adj = {"high": -0.10, "balanced": 0.0, "noisy": 0.14}.get(self.sens_key, 0.0)
        self.prob_start = max(0.25, min(0.85, base_prob + prob_adj))
        self.prob_keep = max(0.18, self.prob_start * 0.68)

    def _ensure_socket(self) -> bool:
        if not self.cfg.get("use_audio_worker", True) or not voice.audio_worker_available():
            return False
        if self.sock is not None:
            return True
        now = time.time()
        if now - self._last_probe < 1.5:
            return False
        self._last_probe = now
        if not voice.AUDIO_SOCK.exists():
            return False
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(0.8)
            sock.connect(str(voice.AUDIO_SOCK))
            audio_ipc.send_msg(sock, {"cmd": "ping"})
            resp, _ = audio_ipc.recv_msg(sock)
            if resp.get("ok"):
                self.sock = sock
                self.wake_active = bool(resp.get("wake"))
                return True
            sock.close()
        except (OSError, ValueError, EOFError):
            pass
        return False

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def reset(self) -> None:
        self.need_reset = True

    def step(self, chunk: bytes, rms: float) -> tuple[bool, bool, bool, bool]:
        """Return (ready, speech_start, speech_keep, wake_hit)."""
        # Maintain noise estimate for UI level meter and RMS fallback.
        if not self.fixed_threshold and len(self.calibration) < 25:
            if rms > 0.5 or len(self.calibration) > 0:
                self.calibration.append(rms)
            if len(self.calibration) == 25:
                ordered = sorted(self.calibration)
                self.noise = max(20.0, ordered[max(0, len(ordered) // 3)])
                self.threshold = _compute_threshold(
                    self.noise, self.sens_key, self.min_thresh, self.start_mult)
                _set_status("listening", threshold=int(self.threshold))

        if self._ensure_socket() and self.sock is not None:
            try:
                audio_ipc.send_msg(
                    self.sock,
                    {"cmd": "vad_chunk", "reset": self.need_reset},
                    chunk,
                )
                self.need_reset = False
                resp, _ = audio_ipc.recv_msg(self.sock)
                prob = float(resp.get("prob") or 0.0)
                wake_hit = bool(resp.get("wake"))
                if not self.fixed_threshold and prob < 0.2 and rms > 0.5:
                    self.noise = self.noise * 0.992 + min(rms, self.noise * 2.2) * 0.008
                return True, (prob >= self.prob_start or wake_hit), (prob >= self.prob_keep), wake_hit
            except (OSError, ValueError, EOFError):
                self.close()

        if not self.fixed_threshold and len(self.calibration) < 25:
            return False, False, False, False
        start = rms > self.threshold
        keep_thresh = max(self.noise * 1.25, self.threshold * self.keep_mult) if self.noise > 400.0 else (self.threshold * self.keep_mult)
        keep = rms > keep_thresh
        if not start and not self.fixed_threshold and rms > 0.5:
            self.noise = self.noise * 0.992 + min(rms, self.noise * 2.2) * 0.008
            self.threshold = _compute_threshold(
                self.noise, self.sens_key, self.min_thresh, self.start_mult)
        return True, start, keep, False


def _listen_for_utterance(proc: subprocess.Popen, cfg: dict,
                          source_setting: str,
                          target_node: str | None = None) -> tuple[Path | None, bool, bool]:
    """Read continuously until one utterance completes.

    Returns (wav_path, stream_broken, wake_or_ptt_triggered).
    """
    global _PAUSED_UNTIL
    pre: deque[bytes] = deque(maxlen=16)  # ~512 ms pre-roll
    frames: list[bytes] = []
    above = 0
    in_speech = False
    silence_frames = 0
    voiced_frames = 0
    silence_limit = max(1, int(float(cfg.get("silence_ms", 750)) / 1000 / FRAME_SECONDS))
    min_voiced = max(1, int(float(cfg.get("min_speech_ms", 320)) / 1000 / FRAME_SECONDS))
    max_frames = max(1, int(float(cfg.get("max_utterance_s", 12)) / FRAME_SECONDS))
    ptt_triggered = False
    wake_triggered = False
    last_cfg_check = time.time()
    filt_state = _make_speech_filter()
    vad = _VadSession(cfg)

    try:
        while not _STOP:
            now = time.time()
            _sync_control()
            if now - last_cfg_check > 1.5:
                last_cfg_check = now
                fresh_cfg = config()
                fresh_setting = str(fresh_cfg.get("audio_source") or "auto")
                if fresh_setting != source_setting or \
                        (resolve_audio_source(fresh_setting) or "") != (target_node or ""):
                    return None, True, False
                cfg = fresh_cfg
                vad._sync_cfg(cfg)
                silence_limit = max(1, int(float(cfg.get("silence_ms", 750)) / 1000 / FRAME_SECONDS))
                min_voiced = max(1, int(float(cfg.get("min_speech_ms", 320)) / 1000 / FRAME_SECONDS))
                max_frames = max(1, int(float(cfg.get("max_utterance_s", 12)) / FRAME_SECONDS))

            if _consume_trigger():
                _PAUSED_UNTIL = 0.0
                ptt_triggered = True
                _set_status("hearing", paused=False, paused_until=0,
                            last_action="push-to-talk")

            if _PAUSED_UNTIL and now < _PAUSED_UNTIL:
                _set_status("paused", paused=True, paused_until=_PAUSED_UNTIL, level=0)
                time.sleep(0.25)
                continue
            if _PAUSED_UNTIL and now >= _PAUSED_UNTIL:
                _PAUSED_UNTIL = 0.0
                _set_status("listening", paused=False, paused_until=0)

            chunk = _read_exact(proc.stdout, FRAME_BYTES)
            if len(chunk) < FRAME_BYTES:
                return None, True, ptt_triggered or wake_triggered

            # Always drain PipeWire frames while speaking + 350ms acoustic echo guard.
            if tts.is_speaking() or tts.last_spoke_age() < 0.35:
                pre.clear()
                frames.clear()
                in_speech = False
                silence_frames = 0
                above = 0
                wake_triggered = False
                vad.reset()
                continue

            rms, filt_state = _rms(chunk, filt_state)
            level = _level_from_rms(rms, vad.noise if (len(vad.calibration) >= 25 and not vad.fixed_threshold) else 0.0)
            _set_status("hearing" if (in_speech or ptt_triggered or wake_triggered) else "listening",
                        level=level)

            ready, speech_start, speech_keep, wake_hit = vad.step(chunk, rms)
            if wake_hit:
                wake_triggered = True
            if not ready:
                pre.append(chunk)
                continue

            if not in_speech:
                pre.append(chunk)
                if speech_start:
                    above += 1
                    if above >= 2 or wake_hit:
                        in_speech = True
                        frames = list(pre)
                        pre.clear()
                        voiced_frames = above
                        silence_frames = 0
                        _set_status("hearing", last_heard="")
                else:
                    above = 0
            else:
                frames.append(chunk)
                if speech_keep:
                    voiced_frames += 1
                    silence_frames = 0
                else:
                    silence_frames += 1
                # Give tiny single-word wake phrases extra grace without slowing normal commands.
                short_grace = 12 if (not wake_triggered and voiced_frames < 12 and not (time.time() < _FOLLOW_UP_UNTIL)) else 0
                eff_silence = silence_limit + short_grace + (8 if wake_triggered and voiced_frames < 12 else 0)
                if (silence_frames >= eff_silence and voiced_frames >= min_voiced) or \
                        len(frames) >= max_frames:
                    if voiced_frames < min_voiced:
                        in_speech = False
                        frames.clear()
                        silence_frames = 0
                        above = 0
                        wake_triggered = False
                        vad.reset()
                        continue
                    # If openWakeWord is active and wake is required outside follow-up, drop non-wake chatter without calling STT.
                    in_followup = time.time() < _FOLLOW_UP_UNTIL
                    need_oww = vad.wake_active and bool(cfg.get("require_wake_word", True)) and not ptt_triggered and not in_followup
                    if need_oww and not wake_triggered:
                        in_speech = False
                        frames.clear()
                        silence_frames = 0
                        above = 0
                        vad.reset()
                        continue
                    path = STATE / "voice" / time.strftime("khonshu-%Y%m%d-%H%M%S.wav")
                    _write_wav(path, frames)
                    print(f"🎧 heard {len(frames) * FRAME_SECONDS:.1f}s of speech", flush=True)
                    vad.reset()
                    return path, False, (ptt_triggered or wake_triggered)
        return None, False, (ptt_triggered or wake_triggered)
    finally:
        vad.close()


def _stop_recorder(proc: subprocess.Popen | None) -> None:
    if not proc:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass
    try:
        if proc.stdout:
            proc.stdout.close()
    except OSError:
        pass


def _status_writer() -> None:
    while not _STOP:
        try:
            dashboard.write_status()
        except Exception:
            pass
        time.sleep(5)


# --------------------------------------------------------------------------
# daemon
# --------------------------------------------------------------------------

def daemon() -> int:
    global _STOP, _GREETED, _FOLLOW_UP_UNTIL, _LAST_WAKE_ACK_TS
    ensure_config()
    _merge_gui_env()
    from .util import Lock
    lock = Lock("khonshu")
    if not lock.acquire():
        print("khonshu: another listener is already running")
        return 0
    cfg = config()
    if not cfg.get("enabled", True) or not cfg.get("always_listening", True):
        _set_status("off", last_error="always listening is disabled")
        print("khonshu: always listening is disabled in khonshu.json")
        lock.release()
        return 0

    def _stop(_signum=None, _frame=None):
        global _STOP
        _STOP = True
        tts.stop()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    db.prune()
    _set_status("starting", last_error="", conversation=[], level=0)
    print("Khonshu: listening. Wake word: "
          f"{' / '.join(_wake_variants(cfg))}", flush=True)
    if cfg.get("greet_on_start", True) and not _GREETED:
        _GREETED = True
        tts.speak_async(str(cfg.get("greeting") or "Khonshu online."),
                        voice=str(cfg.get("tts_voice") or ""),
                        rate=float(cfg.get("tts_rate") or 1.0))

    threading.Thread(target=_status_writer, daemon=True).start()
    if cfg.get("use_audio_worker", True) and voice.audio_worker_available():
        def _boot_audio():
            ok = voice.start_audio_worker(
                model=str(cfg.get("stt_model") or "base.en"),
                device=str(cfg.get("stt_device") or "auto"),
                wake_model=str(cfg.get("wake_model") or ""),
            )
            if not ok and cfg.get("use_whisper_server", True):
                voice.start_whisper_server(voice.build_whisper_prompt())
        threading.Thread(target=_boot_audio, daemon=True).start()
    elif cfg.get("use_whisper_server", True):
        threading.Thread(
            target=lambda: voice.start_whisper_server(voice.build_whisper_prompt()),
            daemon=True,
        ).start()

    def _warm_llm():
        if ai.ensure_server(wait=8.0):
            ai.warm_model(str(cfg.get("model") or ""))
    threading.Thread(target=_warm_llm, daemon=True).start()

    proc: subprocess.Popen | None = None
    active_source_setting = ""
    target_node: str | None = None
    try:
        while not _STOP:
            cfg = config()
            _sync_control()
            if _PAUSED_UNTIL and time.time() < _PAUSED_UNTIL:
                _stop_recorder(proc)
                proc = None
                _set_status("paused", paused=True, paused_until=_PAUSED_UNTIL, level=0)
                if _consume_trigger():
                    pass
                time.sleep(0.4)
                continue

            desired_setting = str(cfg.get("audio_source") or "auto")
            desired_target = resolve_audio_source(desired_setting)
            if proc is None or proc.poll() is not None or \
                    desired_setting != active_source_setting or \
                    (desired_target or "") != (target_node or ""):
                _stop_recorder(proc)
                active_source_setting = desired_setting
                target_node = desired_target
                proc = _start_recorder(target_node)
                if not proc:
                    _set_status("error", last_error="pw-record / parec is not available", level=0)
                    print("khonshu: pw-record is required for always listening", flush=True)
                    time.sleep(5)
                    continue

            wav, broken, ptt_triggered = _listen_for_utterance(
                proc, cfg, active_source_setting, target_node)
            if broken:
                _stop_recorder(proc)
                proc = None
            if _STOP:
                break
            if not wav:
                time.sleep(0.2)
                continue

            _set_status("thinking", level=0)
            try:
                heard = voice.transcribe(wav, prompt=voice.build_whisper_prompt())
            except Exception as exc:
                _set_status("error", last_error=str(exc)[:300])
                print(f"khonshu: transcription failed: {exc}", flush=True)
                continue
            finally:
                try:
                    wav.unlink()
                except OSError:
                    pass

            if not heard:
                _set_status("listening", level=0)
                continue

            cfg = config()
            in_followup = time.time() < _FOLLOW_UP_UNTIL
            need_wake = bool(cfg.get("require_wake_word", True)) and not ptt_triggered and not in_followup
            request, wake_heard = strip_wake(heard, cfg)
            if need_wake and not wake_heard:
                _set_status("listening", level=0)
                continue
            if wake_heard and not request:
                now_ts = time.time()
                _FOLLOW_UP_UNTIL = now_ts + max(4, int(cfg.get("follow_up_s", 10)))
                _status_doc()["last_heard"] = heard[:300]
                _status_doc()["last_action"] = "wake"
                _set_status("listening", last_heard=heard[:300], last_action="wake", level=0)
                if now_ts - _LAST_WAKE_ACK_TS >= 8.0:
                    _LAST_WAKE_ACK_TS = now_ts
                    _say("Yes?", source="daemon")
                continue
            if not wake_heard and (in_followup or ptt_triggered or not cfg.get("require_wake_word", True)):
                request = heard

            _set_status("acting", last_heard=request[:300])
            try:
                dispatch(request, source="daemon", cwd=_ACTIVE_CWD or None)
                if _PAUSED_UNTIL <= time.time():
                    _FOLLOW_UP_UNTIL = time.time() + max(0, int(cfg.get("follow_up_s", 10)))
            except Exception as exc:
                _set_status("error", last_error=str(exc)[:300])
                print(f"khonshu: dispatch failed: {exc}", flush=True)
            if _PAUSED_UNTIL <= time.time():
                _set_status("listening", level=0)
    finally:
        _stop_recorder(proc)
        voice.stop_audio_worker()
        voice.stop_whisper_server()
        _set_status("off", level=0)
        lock.release()
        print("Khonshu: stopped", flush=True)
    return 0


# --------------------------------------------------------------------------
# setup, pause, status, CLI
# --------------------------------------------------------------------------

def setup() -> int:
    """Download the local Indian English Piper voice and small.en whisper model."""
    ensure_dirs()
    piper_root = DATA / "piper"
    piper_dir = piper_root / "piper"
    voices_dir = piper_root / "voices"
    voices_dir.mkdir(parents=True, exist_ok=True)
    piper_dir.mkdir(parents=True, exist_ok=True)

    def fetch(url: str, dest: Path) -> bool:
        if dest.exists() and dest.stat().st_size > 1000:
            print(f"✓ {dest.name}")
            return True
        print(f"↓ {dest.name} ({url})")
        result = subprocess.run(["curl", "-fL", "--retry", "3", "--progress-bar",
                                 url, "-o", str(dest) + ".part"])
        if result.returncode != 0:
            try:
                Path(str(dest) + ".part").unlink()
            except OSError:
                pass
            print(f"! download failed: {url}")
            return False
        os.replace(str(dest) + ".part", dest)
        return True

    ok = True
    binary = piper_dir / "piper"
    if not binary.exists():
        archive = Path("/tmp/khonshu-piper.tar.gz")
        ok &= fetch("https://github.com/rhasspy/piper/releases/download/"
                    "2023.11.14-2/piper_linux_x86_64.tar.gz", archive)
        if ok:
            subprocess.run(["tar", "-xzf", str(archive), "-C", str(piper_root)],
                           check=False)
            try:
                archive.unlink()
            except OSError:
                pass
    for name in ("piper", "espeak-ng"):
        path = piper_dir / name
        if path.exists():
            path.chmod(path.stat().st_mode | 0o111)
    voice_base = "en_IN-dataset=spicor-english-base=ljspeech-epochs=1089"
    v_path = voices_dir / "en_IN-spicor-medium.onnx"
    if not v_path.exists():
        ok &= fetch(
            "https://huggingface.co/navgurukul-ai-labs/text-to-speech-en-IN-piper/"
            f"resolve/main/{voice_base}.onnx", v_path)
    config_path = v_path.with_suffix(v_path.suffix + ".json")
    if not config_path.exists():
        ok &= fetch(
            "https://huggingface.co/navgurukul-ai-labs/text-to-speech-en-IN-piper/"
            f"resolve/main/{voice_base}.onnx.json", config_path)
    model_dir = HOME / ".local" / "share" / "whisper.cpp" / "models"
    model_dir.mkdir(parents=True, exist_ok=True)
    small = model_dir / "ggml-small.en.bin"
    if not small.exists():
        ok &= fetch("https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"
                    "ggml-small.en.bin", small)
    cfg = config()
    cfg["tts_voice"] = "en_IN-spicor-medium"
    save_config(cfg)
    print("\nKhonshu setup:", "ready" if ok else "incomplete")
    print("  voice :", tts.status()["voice"] or "missing")
    print("  model :", small if small.exists() else "missing")
    return 0 if ok else 1


def pause(minutes: int | None = None) -> int:
    global _PAUSED_UNTIL
    cfg = config()
    minutes = int(minutes or cfg.get("pause_minutes", 5))
    _PAUSED_UNTIL = time.time() + max(1, minutes) * 60
    ensure_dirs()
    save_json(CONTROL_PATH, {"paused_until": _PAUSED_UNTIL, "ts": time.time()})
    doc = load_json(STATUS_PATH, {}) or {}
    doc.update({"paused": True, "paused_until": _PAUSED_UNTIL,
                "state": "paused", "ts": time.time(), "ts_human": clock()})
    save_json(STATUS_PATH, doc)
    print(f"Khonshu paused for {minutes} minute(s).")
    return 0


def resume() -> int:
    global _PAUSED_UNTIL
    _PAUSED_UNTIL = 0.0
    ensure_dirs()
    save_json(CONTROL_PATH, {"paused_until": 0.0, "ts": time.time()})
    doc = load_json(STATUS_PATH, {}) or {}
    doc.update({"paused": False, "paused_until": 0, "state": "listening",
                "ts": time.time(), "ts_human": clock()})
    save_json(STATUS_PATH, doc)
    print("Khonshu resumed.")
    return 0


def trigger_listen() -> int:
    """Ask the running daemon to listen immediately without wake word."""
    ensure_dirs()
    save_json(CONTROL_PATH, {"paused_until": 0.0, "ts": time.time()})
    save_json(TRIGGER_PATH, {"ts": time.time(), "action": "listen"})
    print("Khonshu is listening now.")
    return 0


def _forward_mpris_media_key(key: str = "play") -> bool:
    """Forward a single-tap Play/Pause press to the active MPRIS media player."""
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except Exception:
        return False

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        names = bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
            "ListNames", None, GLib.VariantType("(as)"), Gio.DBusCallFlags.NONE,
            1000, None,
        ).unpack()[0]
    except Exception:
        return False

    players = [name for name in names if name.startswith("org.mpris.MediaPlayer2.")]
    if not players:
        return False

    chosen = players[0]
    chosen_status = ""
    for player in players:
        try:
            st = bus.call_sync(
                player, "/org/mpris/MediaPlayer2", "org.freedesktop.DBus.Properties",
                "Get", GLib.Variant("(ss)", ("org.mpris.MediaPlayer2.Player", "PlaybackStatus")),
                GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, 600, None,
            ).unpack()[0]
            if st == "Playing":
                chosen = player
                chosen_status = st
                break
            if not chosen_status:
                chosen_status = st
        except Exception:
            continue

    method_map = {
        "pause": "Pause" if chosen_status == "Playing" else "PlayPause",
        "next": "Next",
        "previous": "Previous",
    }
    method = method_map.get(key, "PlayPause")
    try:
        bus.call_sync(
            chosen, "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player",
            method, None, None, Gio.DBusCallFlags.NONE, 1000, None,
        )
        return True
    except Exception:
        return False


def _with_tap_lock(fn):
    ensure_dirs()
    with open(TAP_LOCK_PATH, "w", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        try:
            return fn()
        finally:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)


def headset_tap(key: str = "play", window: float = HEADSET_DOUBLE_TAP_WINDOW_S) -> int:
    """Single-tap forwards Play/Pause to MPRIS; double-tap triggers Khonshu listen."""
    window = max(0.15, min(2.0, float(window)))

    def _register():
        now_ts = time.time()
        state = load_json(TAP_STATE_PATH, {}) or {}
        seq = int(state.get("seq", 0))
        pending = bool(state.get("pending", False))
        prev_ts = float(state.get("ts", 0.0))
        if pending and 0.0 <= (now_ts - prev_ts) < window:
            save_json(TAP_STATE_PATH, {"pending": False, "seq": seq + 1, "ts": now_ts})
            return "double", seq + 1
        new_seq = seq + 1
        save_json(TAP_STATE_PATH, {"pending": True, "seq": new_seq, "ts": now_ts, "key": key})
        return "single_wait", new_seq

    mode, my_seq = _with_tap_lock(_register)
    if mode == "double":
        notify("☾ Khonshu", "Listening…", "low")
        if _daemon_running():
            return trigger_listen()
        return voice.listen_once()

    time.sleep(window)

    def _claim_single():
        state = load_json(TAP_STATE_PATH, {}) or {}
        if bool(state.get("pending", False)) and int(state.get("seq", 0)) == my_seq:
            save_json(TAP_STATE_PATH, {"pending": False, "seq": my_seq, "ts": time.time()})
            return True
        return False

    if _with_tap_lock(_claim_single):
        _forward_mpris_media_key(key)
    return 0


def status(as_json: bool = False) -> int:
    ensure_config()
    cfg = config()
    doc = load_json(STATUS_PATH, {}) or {}
    stt = voice.stt_backend()
    voice_status = tts.status()
    srv_info = load_json(voice.WHISPER_SERVER_INFO, {}) or {}
    srv_up = bool(srv_info.get("url") and voice._server_alive(srv_info["url"], 0.4))
    service_state = run(["systemctl", "--user", "is-active", "workstation-khonshu.service"],
                        timeout=4).stdout.strip() or "unknown"
    resolved_src = resolve_audio_source(str(cfg.get("audio_source") or "auto"))
    payload = {
        "state": doc.get("state", "off"),
        "service": service_state,
        "always_listening": cfg.get("always_listening", True),
        "wake_word": (cfg.get("wake_words") or [WAKE_WORD])[0],
        "require_wake_word": cfg.get("require_wake_word", True),
        "follow_up_s": cfg.get("follow_up_s", 10),
        "audio_source": cfg.get("audio_source", "auto"),
        "resolved_source": resolved_src or "default",
        "sensitivity": cfg.get("sensitivity", "balanced"),
        "model": cfg.get("model"),
        "ollama_up": ai.server_alive(0.6),
        "whisper": stt.get("model") and str(stt["model"]) or "",
        "whisper_server": srv_up,
        "tts": voice_status,
        "last_heard": doc.get("last_heard", ""),
        "last_reply": doc.get("last_reply", ""),
        "last_action": doc.get("last_action", ""),
        "last_error": doc.get("last_error", ""),
        "level": doc.get("level", 0),
        "paused": doc.get("paused", False),
        "paused_until": doc.get("paused_until", 0),
        "cwd": doc.get("cwd", ""),
        "conversation": doc.get("conversation", []),
        "config": str(CONFIG_PATH),
        "status_file": str(STATUS_PATH),
    }
    if as_json:
        print(json.dumps(payload, indent=2))
        return 0
    print("Khonshu — local voice assistant")
    print(f"  state       : {payload['state']}   service: {service_state}")
    print(f"  wake word   : {payload['wake_word']}"
          f" ({'required' if payload['require_wake_word'] else 'not required'})"
          f" · follow-up {payload['follow_up_s']}s")
    print(f"  listening   : {'always' if cfg.get('always_listening') else 'push-to-talk'}"
          f" · mic {payload['audio_source']} ({payload['resolved_source']})")
    live_dev = srv_info.get("device", "")
    if srv_up and str(srv_info.get("url", "")).startswith("unix://"):
        try:
            ping, _ = audio_ipc.rpc(str(voice.AUDIO_SOCK), {"cmd": "ping"}, timeout=0.5)
            live_dev = str(ping.get("device") or live_dev)
        except (OSError, ValueError, EOFError):
            pass
    dev_tag = f" · {live_dev}" if (srv_up and live_dev) else ""
    vad_tag = "silero" if (srv_up and str(srv_info.get("url", "")).startswith("unix://")) else "rms"
    print(f"  STT         : {stt.get('kind')} · "
          f"{Path(str(stt.get('model'))).name if stt.get('model') else '—'}"
          f"{dev_tag} · vad {vad_tag}"
          + (" [warm server]" if srv_up else ""))
    active_llm = ai.resolve_model(str(payload["model"] or "")) if payload["ollama_up"] else str(payload["model"] or "")
    llm_note = f"{payload['model']} -> {active_llm}" if (active_llm and active_llm != payload["model"]) else str(payload["model"])
    print(f"  LLM         : {llm_note} ({'up' if payload['ollama_up'] else 'on-demand'})")
    print(f"  TTS         : {voice_status['backend']} · {voice_status['voice'] or '—'}"
          f" · {'Indian English' if voice_status['indian_voice'] else 'fallback voice'}")
    print(f"  level       : {payload['level']}%")
    if payload["last_heard"]:
        print(f"  last heard  : {payload['last_heard']}")
    if payload["last_reply"]:
        print(f"  last reply  : {payload['last_reply']}")
    if payload["last_error"]:
        print(f"  error       : {payload['last_error']}")
    if payload["paused"]:
        print(f"  paused until: {clock(payload['paused_until'])}")
    print(f"  config      : {CONFIG_PATH}")
    if stt.get("kind") == "none":
        print("  ! install whisper.cpp or set stt_command in voice.json")
    if voice_status["backend"] == "none":
        print("  ! install spd-say or espeak-ng for speech")
    return 0


def log(limit: int = 20) -> int:
    if not LOG_PATH.exists():
        print("no Khonshu conversation yet")
        return 0
    try:
        lines = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        print("no Khonshu conversation yet")
        return 0
    for line in lines[-limit:]:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        print(f"{entry.get('ts_human', '')}  [{entry.get('action', '')}]")
        print(f"  heard: {entry.get('heard', '')}")
        print(f"  reply: {entry.get('reply', '')}")
        if entry.get("output"):
            print(f"  output: {entry['output'][:400]}")
    return 0


def service(action: str) -> int:
    if action not in ("start", "stop", "restart", "status"):
        print("usage: ws khonshu service start|stop|restart|status")
        return 2
    if action == "status":
        return status()
    result = run(["systemctl", "--user", action, "workstation-khonshu.service"],
                 timeout=20)
    print((result.stdout or "").strip() or (result.stderr or "").strip())
    return result.returncode


def cmd(args) -> int:
    action = getattr(args, "khonshu_action", "status") or "status"
    if action == "daemon":
        return daemon()
    if action == "listen":
        text = getattr(args, "text", "") or ""
        seconds = getattr(args, "seconds", None)
        if not text and seconds is None and _daemon_running() and not getattr(args, "direct", False):
            return trigger_listen()
        return voice.listen_once(seconds, text)
    if action == "headset-tap":
        return headset_tap(
            getattr(args, "key", "play"),
            getattr(args, "window", HEADSET_DOUBLE_TAP_WINDOW_S),
        )
    if action == "say":
        text = " ".join(getattr(args, "text", []) or [])
        return dispatch(text, source="cli", cwd=os.getcwd(),
                        dry_run=bool(getattr(args, "dry_run", False)))
    if action == "intent":
        text = " ".join(getattr(args, "text", []) or [])
        result = _route_intent(text, os.getcwd())
        print(json.dumps(result, indent=2))
        return 0
    if action == "sources":
        print(json.dumps(list_audio_sources(), indent=2))
        return 0
    if action == "status":
        return status(bool(getattr(args, "json", False)))
    if action == "log":
        return log(int(getattr(args, "limit", 20)))
    if action == "pause":
        return pause(getattr(args, "minutes", None))
    if action == "resume":
        return resume()
    if action == "setup":
        return setup()
    if action == "service":
        return service(getattr(args, "service_action", "status"))
    if action == "test-tts":
        text = " ".join(getattr(args, "text", []) or []) or \
            "Hello Chirag. I am Khonshu. I am listening for your command."
        ok = tts.speak(text, voice=str(config().get("tts_voice") or ""),
                       rate=float(config().get("tts_rate") or 1.0))
        print("spoken" if ok else "no speech backend available")
        return 0 if ok else 1
    return status()


def build_parser(sub):
    p = sub.add_parser(
        "khonshu",
        help="Khonshu: always-listening local voice assistant (dashboard + actions)")
    sp = p.add_subparsers(dest="khonshu_action")
    sp.add_parser("daemon", help="run the always-listening microphone loop")
    pl = sp.add_parser("listen", help="push-to-talk: record once, then act")
    pl.add_argument("--seconds", type=int, default=None)
    pl.add_argument("--text", default="", help="skip recording and use this text")
    pl.add_argument("--direct", action="store_true", help="record directly even if daemon runs")
    pht = sp.add_parser("headset-tap", help="handle headset Play/Pause (double-tap -> listen)")
    pht.add_argument("--key", choices=["play", "pause"], default="play")
    pht.add_argument("--window", type=float, default=HEADSET_DOUBLE_TAP_WINDOW_S)
    ps = sp.add_parser("say", help="send typed text through the action router")
    ps.add_argument("--dry-run", action="store_true", help="show intent, do nothing")
    ps.add_argument("text", nargs="+")
    pi = sp.add_parser("intent", help="show the raw intent JSON")
    pi.add_argument("text", nargs="+")
    sp.add_parser("sources", help="list PipeWire microphone inputs")
    pst = sp.add_parser("status", help="state, wake word, models, TTS, last exchange")
    pst.add_argument("--json", action="store_true")
    plog = sp.add_parser("log", help="recent conversations")
    plog.add_argument("--limit", type=int, default=20)
    pp = sp.add_parser("pause", help="pause always-listening for a while")
    pp.add_argument("--minutes", type=int, default=None)
    sp.add_parser("resume", help="resume always-listening")
    sp.add_parser("setup", help="download the local Indian English voice + small.en model")
    psvc = sp.add_parser("service", help="start/stop/restart the listener service")
    psvc.add_argument("service_action", choices=["start", "stop", "restart", "status"])
    ptts = sp.add_parser("test-tts", help="speak a test sentence")
    ptts.add_argument("text", nargs="*")
    p.set_defaults(func=cmd)
    return p
