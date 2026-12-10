"""Honeytoken Tripwire: decoy credentials + canary files watched by inotify."""
from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

from . import db
from .util import (
    CONF, DATA, STATE, clock, confirm, ensure_dirs, load_json, log, notify,
    save_json, which,
)

CONFIG_PATH = CONF / "honey.json"
FAKE_AWS = """# decoy credential - do not use
[default]
aws_access_key_id = AKIAFAKEDECOY000000
aws_secret_access_key = wJalrFAKE/decoy/KEY/0000000000000000000000
region = us-east-1
"""
FAKE_ENV = """# decoy environment - do not use
AWS_ACCESS_KEY_ID=AKIAFAKEDECOY000000
AWS_SECRET_ACCESS_KEY=wJalrFAKE/decoy/KEY/0000000000000000000000
DATABASE_URL=postgres://admin:decoy-password@db.internal:5432/prod
STRIPE_SECRET_KEY=sk_live_FAKEDECOY000000000000
"""
FAKE_NOTES = """# decoy passwords - do not use
admin / decoy-password-1
root / decoy-password-2
vpn / decoy-password-3
"""
FAKE_SSH = """-----BEGIN OPENSSH PRIVATE KEY-----
b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtz
c2gtZWQyNTUxOQAAACDECOYkZXlub3RyZWFsbHlwYXNzd29yZGF0YWFsbA==
-----END OPENSSH PRIVATE KEY-----
"""


def config() -> dict:
    cfg = {
        "decoys": [],
        "canary_dir": str(DATA / "canary"),
        "threshold": 10,
        "window": 10,
    }
    cfg.update(load_json(CONFIG_PATH, {}))
    return cfg


def init(force: bool = False, include_home: bool = False) -> None:
    ensure_dirs()
    honey_dir = DATA / "honey"
    honey_dir.mkdir(parents=True, exist_ok=True)
    canary = DATA / "canary"
    canary.mkdir(parents=True, exist_ok=True)

    files = {
        honey_dir / "credentials": FAKE_AWS,
        honey_dir / "prod.env": FAKE_ENV,
        honey_dir / "passwords.txt": FAKE_NOTES,
        honey_dir / "id_rsa": FAKE_SSH,
    }
    if include_home:
        projects = Path.home() / "Projects"
        if projects.exists():
            files[projects / ".env.decoy"] = FAKE_ENV
        aws = Path.home() / ".aws"
        if aws.exists():
            files[aws / "credentials.decoy"] = FAKE_AWS
        ssh = Path.home() / ".ssh"
        if ssh.exists():
            files[ssh / "id_rsa.decoy"] = FAKE_SSH

    decoys = []
    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and not force:
            decoys.append(str(path))
            continue
        path.write_text(content, encoding="utf-8")
        os.chmod(path, 0o600)
        decoys.append(str(path))

    for i in range(1, 41):
        path = canary / f"invoice-2026-{i:02d}.txt"
        if force or not path.exists():
            path.write_text(f"canary document {i}\n", encoding="utf-8")

    cfg = config()
    cfg["decoys"] = sorted(set(cfg.get("decoys", []) + decoys))
    cfg["canary_dir"] = str(canary)
    save_json(CONFIG_PATH, cfg)
    print(f"honeytokens ready: {len(cfg['decoys'])} decoy file(s), "
          f"40 canary files in {canary}")


def _watch_paths(cfg: dict) -> list[str]:
    canary_dir = str(cfg.get("canary_dir", ""))
    candidates = list(cfg.get("decoys", []))
    if canary_dir:
        candidates.append(canary_dir)
    candidates.append(str(DATA / "honey"))
    paths = []
    for raw in sorted(set(candidates)):
        path = Path(raw)
        if not path.exists():
            continue
        # A directory watch already covers its children; avoid duplicate events.
        if any(str(path).startswith(parent + os.sep) for parent in paths if Path(parent).is_dir()):
            continue
        paths.append(str(path))
    return paths


def _handle(path: str, action: str, cfg: dict, state: dict) -> None:
    canary_dir = Path(cfg["canary_dir"])
    is_canary = False
    try:
        Path(path).resolve().relative_to(canary_dir.resolve())
        is_canary = True
    except (ValueError, OSError):
        pass

    if is_canary:
        now = time.time()
        destructive = any(tag in action for tag in ("DELETE", "MOVED_FROM"))
        if destructive and now - float(state.get("last_canary_alert", 0)) > 5:
            state["last_canary_alert"] = now
            message = f"canary file removed/moved: {path}"
            db.x("INSERT INTO honey_events(ts, decoy, action, detail, severity) "
                 "VALUES (?,?,?,?,?)",
                 (now, path, action, message, "critical"))
            notify("🚨 Honeytoken canary deleted", f"{Path(path).name}: {action}", "critical")
        window = float(cfg.get("window", 10))
        hits = [t for t in state.get("hits", []) if now - t <= window]
        hits.append(now)
        state["hits"] = hits
        if len(hits) >= int(cfg.get("threshold", 10)):
            last = float(state.get("last_alert", 0))
            if now - last > window:
                state["last_alert"] = now
                message = f"possible ransomware: {len(hits)} canary events in {int(window)}s"
                db.x("INSERT INTO honey_events(ts, decoy, action, detail, severity) "
                     "VALUES (?,?,?,?,?)",
                     (now, path, action, message, "critical"))
                notify("🚨 Honeytoken canaries mass-modified", message, "critical")
        return

    now = time.time()
    if now - float(state.get("last_decoy_alert", 0)) < 2:
        return
    state["last_decoy_alert"] = now
    db.x("INSERT INTO honey_events(ts, decoy, action, detail, severity) VALUES (?,?,?,?,?)",
         (now, path, action, "decoy file touched (pid unavailable without auditd)", "warning"))
    notify("🚨 Honeytoken touched", f"{Path(path).name}: {action}", "critical")


def daemon() -> int:
    from .util import Lock
    if not which("inotifywait"):
        log("inotifywait is required (package inotify-tools)")
        return 1
    cfg = config()
    if not cfg.get("decoys"):
        init(force=False)
        cfg = config()
    lock = Lock("honey")
    if not lock.acquire():
        log("honeytoken daemon already running")
        return 0

    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    state: dict = {}
    log("honeytoken tripwire started")

    while not stop:
        cfg = config()
        paths = _watch_paths(cfg)
        cmd = ["inotifywait", "-m", "-r", "-e",
               "access,modify,attrib,delete,move,create,open",
               "--format", "%w%f|%e"] + paths
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    text=True, bufsize=1)
        except OSError as exc:
            log(f"cannot start inotifywait: {exc}")
            time.sleep(5)
            continue
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if stop:
                    break
                if "|" not in line:
                    continue
                path, action = line.strip().rsplit("|", 1)
                _handle(path, action, cfg, state)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        if not stop:
            time.sleep(2)
    lock.release()
    log("honeytoken tripwire stopped")
    return 0


def test() -> None:
    cfg = config()
    decoys = cfg.get("decoys", [])
    if not decoys:
        print("no honeytokens configured; run: ws honey init")
        return
    target = Path(decoys[0])
    try:
        target.read_text(encoding="utf-8", errors="replace")
        print(f"opened {target}; if the daemon is running an alert should appear")
    except OSError as exc:
        print(f"cannot read {target}: {exc}")
    print("check with: ws honey events")


def events(limit: int = 30) -> None:
    rows = db.q("SELECT * FROM honey_events ORDER BY ts DESC LIMIT ?", (limit,))
    if not rows:
        print("no honeytoken events")
        return
    for row in rows:
        print(f'{clock(row["ts"])}  {row["severity"]:8}  {row["decoy"]}  ({row["action"]})  '
              f'{row["detail"]}')


def status() -> None:
    cfg = config()
    rows = db.q("SELECT COUNT(*) AS n FROM honey_events WHERE ts > ?", (time.time() - 86400,))
    print(f"honeytokens: {len(cfg.get('decoys', []))} decoy file(s), "
          f"canary dir {cfg.get('canary_dir')}")
    print(f"events in last 24h: {rows[0]['n']}")
    if not cfg.get("decoys"):
        print("⚠ run: ws honey init")


def cmd(args) -> int:
    action = getattr(args, "honey_action", "status")
    if action == "init":
        init(getattr(args, "force", False), getattr(args, "home", False))
    elif action == "daemon":
        return daemon()
    elif action == "test":
        test()
    elif action == "events":
        events(getattr(args, "limit", 30))
    else:
        status()
    return 0


def build_parser(sub):
    p = sub.add_parser("honey", help="honeytoken tripwire / canary alerts")
    sp = p.add_subparsers(dest="honey_action")
    pi = sp.add_parser("init")
    pi.add_argument("--force", action="store_true")
    pi.add_argument("--home", action="store_true", help="also place decoys in ~/Projects, ~/.aws, ~/.ssh")
    sp.add_parser("daemon")
    sp.add_parser("test")
    pe = sp.add_parser("events")
    pe.add_argument("--limit", type=int, default=30)
    sp.add_parser("status")
    p.set_defaults(func=cmd)
    return p
