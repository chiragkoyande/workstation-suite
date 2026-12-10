"""Shared utilities for workstation-suite."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

HOME = Path.home()
STATE = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "workstation-suite"
DATA = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local/share")) / "workstation-suite"
CONF = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "workstation-suite"

DEFAULT_GUARDIAN = {
    "interval": 30,
    "allow_ports": [],
    "allow_processes": [
        "systemd-resolved", "avahi-daemon", "cupsd", "sshd", "dhclient",
        "NetworkManager", "pipewire", "wireplumber", "gnome-shell",
    ],
    "expected_vpn": False,
    "failed_auth_threshold": 10,
    "max_events_in_panel": 8,
}

DEFAULT_VOICE = {
    "duration": 6,
    "model": "mistral",
    "stt_command": "",
}


def ensure_dirs() -> None:
    for p in (STATE, DATA, CONF):
        p.mkdir(parents=True, exist_ok=True)
    (DATA / "reports").mkdir(exist_ok=True)
    (DATA / "timemachine").mkdir(exist_ok=True)
    (STATE / "journal").mkdir(exist_ok=True)


def clock(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time()).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def now() -> float:
    return time.time()


def today() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def load_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def save_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def run(args, *, timeout: float = 10, input_text: str | None = None,
        check: bool = False, env: dict | None = None, shell: bool = False,
        cwd: str | Path | None = None):
    """Run a command, never raise unless check=True. Returns CompletedProcess."""
    try:
        return subprocess.run(
            args, input=input_text, capture_output=True, text=True,
            timeout=timeout, check=check, env=env, shell=shell, cwd=cwd,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(args, 124, exc.stdout or "", "timeout")
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(args, 127, "", str(exc))


def which(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    extra_dirs = (
        str(HOME / ".local" / "bin"),
        "/usr/local/bin",
        "/usr/bin",
    )
    extra_path = os.pathsep.join(extra_dirs)
    current = os.environ.get("PATH", "")
    search = f"{current}{os.pathsep}{extra_path}" if current else extra_path
    return shutil.which(name, path=search)


def notify(title: str, body: str = "", urgency: str = "normal") -> None:
    if not which("notify-send"):
        return
    run(["notify-send", "-a", "Workstation Suite", "-u", urgency, title, body], timeout=5)


def human_bytes(n: float) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()


def file_sha1(path: Path) -> str:
    try:
        h = hashlib.sha1()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def log(msg: str) -> None:
    print(f"[{clock()}] {msg}", file=sys.stderr, flush=True)


class Lock:
    """Simple non-blocking lock so only one daemon runs."""
    def __init__(self, name: str):
        self.path = STATE / f"{name}.lock"
        self.fh = None

    def acquire(self) -> bool:
        ensure_dirs()
        self.fh = open(self.path, "w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.fh.write(str(os.getpid()))
            self.fh.flush()
            return True
        except OSError:
            self.fh.close()
            self.fh = None
            return False

    def release(self) -> None:
        if self.fh:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None


PRIVATE_PREFIXES = (
    "127.", "10.", "192.168.", "169.254.", "0.0.0.0", "::1", "fe80:", "::",
)

# Common dev ports used by self-healing and guardian hints
DEV_PORTS = {3000, 3001, 4200, 5000, 5173, 8000, 8008, 8080, 8081, 8888,
             5432, 6379, 27017, 9229, 11434}


def is_private_ip(ip: str) -> bool:
    if not ip:
        return True
    ip = ip.strip("[]")
    if ip.startswith(PRIVATE_PREFIXES):
        return True
    if ip.startswith("172."):
        try:
            second = int(ip.split(".")[1])
            return 16 <= second <= 31
        except (ValueError, IndexError):
            return False
    return False


def split_hostport(text: str) -> tuple[str, str]:
    """'127.0.0.1:8080' -> ('127.0.0.1', '8080'); '[::1]:80' -> ('::1', '80')."""
    text = text.strip()
    if text.startswith("["):
        host, _, port = text[1:].partition("]:")
        return host, port
    if ":" in text:
        host, _, port = text.rpartition(":")
        return host, port
    return text, ""


def parse_ss(line: str) -> dict | None:
    """Parse a single `ss -H -tunap` line into a connection dict."""
    parts = line.split()
    if len(parts) < 5:
        return None
    proto = parts[0].lower()
    if proto not in ("tcp", "udp", "raw", "sctp"):
        return None
    state = parts[1]
    # proto state recv-q send-q local peer process...
    local = parts[4]
    peer = parts[5]
    rest = " ".join(parts[6:])
    m = re.search(r'users:\(\("([^"]+)",pid=(\d+)', rest)
    name, pid = (m.group(1), int(m.group(2))) if m else ("", 0)
    return {
        "proto": proto,
        "state": state,
        "local": local,
        "peer": peer,
        "process": name,
        "pid": pid,
    }


def ss_connections() -> list[dict]:
    out = run(["ss", "-H", "-tunap"], timeout=8).stdout
    result = []
    for line in out.splitlines():
        item = parse_ss(line)
        if item:
            result.append(item)
    return result


def ss_listeners() -> list[dict]:
    return [c for c in ss_connections() if c["state"] == "LISTEN"]


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def confirm(prompt: str, default: bool = False) -> bool:
    suffix = " [Y/n] " if default else " [y/N] "
    try:
        answer = input(prompt + suffix).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if not answer:
        return default
    return answer in ("y", "yes")


def open_path(path: Path) -> None:
    if which("xdg-open"):
        run(["xdg-open", str(path)], timeout=5)


def temp_file(prefix: str, suffix: str = "") -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix)
    os.close(fd)
    return Path(name)
