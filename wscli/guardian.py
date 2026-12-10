"""Guardian — a lightweight personal SOC daemon and top-bar status source."""
from __future__ import annotations

import html
import json
import signal
import time
from pathlib import Path

from . import db
from .util import (
    CONF, DATA, STATE, DEFAULT_GUARDIAN, clock, confirm,
    ensure_dirs, file_sha1, is_private_ip, load_json, log, notify, run,
    save_json, split_hostport, ss_listeners, which,
)

CONFIG_PATH = CONF / "guardian.json"
BASELINE_PATH = STATE / "guardian-baseline.json"
TRUSTED_PATH = STATE / "guardian-trusted.json"
STATUS_PATH = STATE / "guardian-status.json"


def load_config() -> dict:
    cfg = dict(DEFAULT_GUARDIAN)
    cfg.update(load_json(CONFIG_PATH, {}))
    return cfg


def save_config(cfg: dict) -> None:
    save_json(CONFIG_PATH, cfg)


def _dns_servers() -> list[str]:
    out = run(["resolvectl", "status", "--no-pager"], timeout=5).stdout
    servers = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("DNS Servers:"):
            for token in line.split(":", 1)[1].split():
                if token not in servers and ":" not in token:
                    servers.append(token)
    if not servers:
        for line in (Path("/etc/resolv.conf").read_text(errors="replace") if
                     Path("/etc/resolv.conf").exists() else "").splitlines():
            if line.strip().startswith("nameserver"):
                value = line.split()[1]
                if value not in servers:
                    servers.append(value)
    return sorted(servers)


def _autostart() -> dict:
    items = {}
    for directory in (CONF.parent / "autostart",):
        if directory.exists():
            for path in sorted(directory.glob("*.desktop")):
                try:
                    items[str(path)] = f"{int(path.stat().st_mtime)}:{file_sha1(path)[:16]}"
                except OSError:
                    pass
    units = Path.home() / ".config/systemd/user"
    if units.exists():
        for path in sorted(units.glob("*.service")):
            items[str(path)] = f"{int(path.stat().st_mtime)}:{file_sha1(path)[:16]}"
    return items


def collect_state() -> dict:
    listeners = []
    for item in ss_listeners():
        listeners.append({
            "proto": item["proto"],
            "local": item["local"],
            "process": item["process"],
            "pid": item["pid"],
        })
    listeners.sort(key=lambda i: (i["local"], i["proto"], i["process"]))

    route = run(["ip", "route", "show", "default"], timeout=5).stdout.strip()
    usb = sorted(x for x in run(["lsusb"], timeout=5).stdout.splitlines() if x.strip())

    links = run(["ip", "-o", "link", "show"], timeout=5).stdout
    vpn = sorted(
        name for name in (
            line.split(":")[1].strip().split("@")[0]
            for line in links.splitlines() if ":" in line
        )
        if name.startswith(("tun", "tap", "wg", "tailscale", "zt", "ppp", "proton"))
    )

    authorized = Path.home() / ".ssh/authorized_keys"
    authorized_hash = file_sha1(authorized) if authorized.exists() else ""

    firewall = "unknown"
    if which("firewall-cmd"):
        firewall = run(["firewall-cmd", "--state"], timeout=5).stdout.strip() or "unknown"
    elif which("ufw"):
        firewall = run(["ufw", "status"], timeout=5).stdout.splitlines()[0] if \
            run(["ufw", "status"], timeout=5).stdout else "unknown"

    failed = -1
    if which("journalctl"):
        result = run([
            "journalctl", "-q", "--since", "1 hour ago", "--no-pager",
            "-g", "Failed password|authentication failure|FAILED SU|pam_unix.*failure",
        ], timeout=8)
        if result.returncode == 0:
            failed = len([ln for ln in result.stdout.splitlines() if ln.strip()])

    return {
        "ts": time.time(),
        "listeners": listeners,
        "default_route": route,
        "dns": _dns_servers(),
        "usb": usb,
        "vpn": vpn,
        "autostart": _autostart(),
        "authorized_keys": authorized_hash,
        "firewall": firewall,
        "failed_auth": failed,
    }


def _listener_key(item: dict) -> str:
    return f'{item.get("proto")}/{item.get("local")}/{item.get("process")}'


def _bind_key(item: dict) -> str:
    """Trust is per protocol+address (process names are often unreadable as user)."""
    return f'{item.get("proto")}/{item.get("local")}'


def load_trusted() -> set[str]:
    data = load_json(TRUSTED_PATH, {"binds": []})
    return set(data.get("binds", []))


def save_trusted(binds: set[str]) -> None:
    save_json(TRUSTED_PATH, {"binds": sorted(binds)})


def trust_current() -> list[dict]:
    current = collect_state()
    cfg = load_config()
    wildcard = [
        item for item in current.get("listeners", [])
        if _wildcard(item) and not _port_allowed(item, cfg)
    ]
    binds = load_trusted() | {_bind_key(item) for item in wildcard}
    save_trusted(binds)
    return wildcard


def _port_allowed(item: dict, cfg: dict) -> bool:
    host, port = split_hostport(item.get("local", ""))
    if item.get("process") in cfg.get("allow_processes", []):
        return True
    try:
        if int(port) in {int(p) for p in cfg.get("allow_ports", [])}:
            return True
    except (TypeError, ValueError):
        pass
    # Loopback listeners are low risk
    if host in ("127.0.0.1", "::1", "localhost"):
        return True
    return False


def _wildcard(item: dict) -> bool:
    host, _ = split_hostport(item.get("local", ""))
    return host in ("0.0.0.0", "::", "*")


def diff_state(previous: dict, current: dict, cfg: dict) -> list[dict]:
    events: list[dict] = []
    old = {_listener_key(i) for i in previous.get("listeners", [])}
    new = {_listener_key(i) for i in current.get("listeners", [])}

    for item in current.get("listeners", []):
        key = _listener_key(item)
        if key in old:
            continue
        host, port = split_hostport(item.get("local", ""))
        allowed = _port_allowed(item, cfg)
        severity = "info"
        if not allowed:
            severity = "critical" if _wildcard(item) and not item.get("process") else "warning"
        events.append({
            "severity": severity,
            "kind": "listener",
            "message": f'new listener {item.get("proto")}/{item.get("local")} '
                       f'({item.get("process") or "unknown"}, pid {item.get("pid") or "?"})',
            "data": item,
        })

    for item in previous.get("listeners", []):
        if _listener_key(item) not in new:
            events.append({
                "severity": "info",
                "kind": "listener",
                "message": f'listener closed {item.get("proto")}/{item.get("local")} '
                           f'({item.get("process") or "unknown"})',
                "data": item,
            })

    def changed(name: str, message: str, severity: str = "warning"):
        if previous.get(name) != current.get(name):
            events.append({
                "severity": severity, "kind": name, "message": message,
                "data": {"before": previous.get(name), "after": current.get(name)},
            })

    changed("dns", "DNS servers changed")
    changed("default_route", "default route changed")
    changed("usb", "USB devices changed")
    changed("autostart", "autostart entries changed")
    changed("authorized_keys", "authorized_keys changed", "critical")

    old_vpn = set(previous.get("vpn", []))
    new_vpn = set(current.get("vpn", []))
    for name in sorted(new_vpn - old_vpn):
        events.append({"severity": "info", "kind": "vpn",
                       "message": f"VPN interface up: {name}", "data": {}})
    for name in sorted(old_vpn - new_vpn):
        events.append({"severity": "warning", "kind": "vpn",
                       "message": f"VPN interface down: {name}", "data": {}})
    if cfg.get("expected_vpn") and not new_vpn:
        events.append({"severity": "critical", "kind": "vpn",
                       "message": "expected a VPN interface, none present", "data": {}})

    threshold = int(cfg.get("failed_auth_threshold", 10))
    if current.get("failed_auth", -1) >= threshold:
        events.append({
            "severity": "critical", "kind": "auth",
            "message": f'{current["failed_auth"]} failed authentication attempts in the last hour',
            "data": {"count": current["failed_auth"]},
        })
    return events


def risky_listeners(current: dict, cfg: dict) -> list[dict]:
    trusted = load_trusted()
    result = []
    for item in current.get("listeners", []):
        if _port_allowed(item, cfg):
            continue
        if _wildcard(item) and _bind_key(item) not in trusted:
            result.append(item)
    return result


def evaluate(write: bool = True) -> dict:
    cfg = load_config()
    ensure_dirs()
    previous = load_json(BASELINE_PATH, {})
    current = collect_state()
    events = diff_state(previous, current, cfg) if previous else []
    risky = risky_listeners(current, cfg)

    critical = [e for e in events if e["severity"] == "critical"]
    warnings = [e for e in events if e["severity"] == "warning"]
    score = 100
    score -= 20 * len(risky)
    score -= 30 * len(critical)
    score -= 10 * len(warnings)
    score = max(0, min(100, score))
    if critical or risky:
        level = "red"
    elif warnings:
        level = "amber"
    else:
        level = "green"

    if risky:
        summary = f"{len(risky)} unexpected wildcard listener(s)"
    elif critical or warnings:
        summary = f"{len(critical)} critical, {len(warnings)} warning change(s)"
    else:
        summary = "no changes"

    status = {
        "ts": current["ts"],
        "ts_human": clock(current["ts"]),
        "score": score,
        "level": level,
        "summary": summary,
        "events": events[-12:],
        "risky": risky,
        "failed_auth": current.get("failed_auth", -1),
        "firewall": current.get("firewall", "unknown"),
        "vpn": current.get("vpn", []),
        "listeners": len(current.get("listeners", [])),
    }

    for event in events:
        db.x(
            "INSERT INTO guardian_events(ts, severity, kind, message, data) VALUES (?,?,?,?,?)",
            (time.time(), event["severity"], event["kind"], event["message"], db.j(event.get("data", {}))),
        )
    if write:
        save_json(STATUS_PATH, status)
        db.x("INSERT INTO guardian_snapshots(ts, level, score, state) VALUES (?,?,?,?)",
             (current["ts"], level, score, db.j(current)))
    save_json(BASELINE_PATH, current)
    return status


def init() -> dict:
    cfg = load_config()
    save_config(cfg)
    current = collect_state()
    save_json(BASELINE_PATH, current)
    trusted = {
        _bind_key(item) for item in current.get("listeners", [])
        if _wildcard(item)
    }
    save_trusted(trusted)
    if trusted:
        print(f"trusted {len(trusted)} existing wildcard listener(s) at baseline:")
        for bind in sorted(trusted):
            print(f"  {bind}")
        print("new wildcard listeners will be flagged; "
              "use `ws guardian trust` to accept future ones.")
    status = evaluate(write=True)
    print_status(status)
    return status


def print_status(status: dict | None = None) -> None:
    status = status or load_json(STATUS_PATH, None)
    if not status:
        status = evaluate(write=True)
    icons = {"green": "🟢", "amber": "🟡", "red": "🔴"}
    print(f'{icons.get(status["level"], "⚪")} Guardian  score={status["score"]}  '
          f'({status["level"]})  {status["summary"]}')
    print(f'   updated: {status.get("ts_human", clock())}   firewall: {status.get("firewall")}   '
          f'vpn: {", ".join(status.get("vpn", [])) or "none"}   listeners: {status.get("listeners")}')
    if status.get("failed_auth", -1) >= 0:
        print(f'   failed auth (1h): {status["failed_auth"]}')
    for event in status.get("events", [])[-8:]:
        print(f'   [{event["severity"]:8}] {event["message"]}')
    if status.get("risky"):
        print("   risky wildcard listeners:")
        for item in status["risky"]:
            print(f'     • {item["proto"]}/{item["local"]}  {item["process"] or "unknown"}')


def daemon() -> int:
    from .util import Lock
    lock = Lock("guardian")
    if not lock.acquire():
        log("guardian already running")
        return 0
    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log("guardian daemon started")
    # Only capture/trust a new baseline when none exists. Restarting the
    # service must not silently accept listeners that appeared since the
    # last check.
    if not BASELINE_PATH.exists():
        init()
    else:
        try:
            print_status(evaluate(write=True))
        except Exception as exc:
            log(f"initial guardian check failed: {exc}")
    db.prune()
    last_prune = time.time()
    try:
        while not stop:
            cfg = load_config()
            try:
                evaluate(write=True)
            except Exception as exc:  # keep the daemon alive
                log(f"guardian check failed: {exc}")
            if time.time() - last_prune > 6 * 3600:
                try:
                    db.prune()
                except Exception as exc:
                    log(f"prune failed: {exc}")
                last_prune = time.time()
            for _ in range(max(5, int(cfg.get("interval", 30)))):
                if stop:
                    break
                time.sleep(1)
    finally:
        lock.release()
        log("guardian daemon stopped")
    return 0


def allow(target: str) -> None:
    cfg = load_config()
    if target.isdigit():
        ports = {str(p) for p in cfg.get("allow_ports", [])}
        ports.add(target)
        cfg["allow_ports"] = sorted(ports, key=lambda v: int(v) if v.isdigit() else 0)
        save_config(cfg)
        print(f"allowed port {target}")
    else:
        procs = set(cfg.get("allow_processes", []))
        procs.add(target)
        cfg["allow_processes"] = sorted(procs)
        save_config(cfg)
        print(f"allowed process {target}")


def report(html_mode: bool = False, open_after: bool = False) -> Path:
    status = load_json(STATUS_PATH, None) or evaluate(write=True)
    rows = db.q("SELECT * FROM guardian_events ORDER BY ts DESC LIMIT 300")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = DATA / "reports" / f"guardian-{stamp}.{'html' if html_mode else 'md'}"
    if html_mode:
        parts = [
            "<!doctype html><meta charset='utf-8'><title>Guardian report</title>",
            "<style>body{font-family:system-ui,sans-serif;max-width:1000px;margin:2rem auto;"
            "padding:0 1rem;background:#111;color:#eee}table{border-collapse:collapse;width:100%}"
            "td,th{border-bottom:1px solid #333;padding:.4rem;text-align:left;font-size:.9rem}"
            ".critical{color:#ff6b6b}.warning{color:#feca57}.info{color:#54a0ff}"
            "code{background:#222;padding:2px 4px;border-radius:3px}</style>",
            f"<h1>Guardian — {html.escape(status['ts_human'])}</h1>",
            f"<h2>Score {status['score']} / 100 — {html.escape(status['level'])}</h2>",
            f"<p>{html.escape(status['summary'])}</p>",
            "<h3>Current posture</h3><ul>",
            f"<li>Firewall: <b>{html.escape(str(status.get('firewall')))}</b></li>",
            f"<li>VPN: {html.escape(', '.join(status.get('vpn', [])) or 'none')}</li>",
            f"<li>Listeners: {status.get('listeners')}</li>",
            f"<li>Failed auth (1h): {status.get('failed_auth')}</li></ul>",
            "<h3>Recent events</h3><table><tr><th>time</th><th>severity</th>"
            "<th>kind</th><th>message</th></tr>",
        ]
        for row in rows:
            parts.append(
                f"<tr><td>{html.escape(clock(row['ts']))}</td>"
                f"<td class='{html.escape(row['severity'])}'>{html.escape(row['severity'])}</td>"
                f"<td>{html.escape(row['kind'])}</td>"
                f"<td>{html.escape(row['message'])}</td></tr>"
            )
        parts.append("</table>")
        path.write_text("\n".join(parts), encoding="utf-8")
    else:
        lines = [f"# Guardian report — {status['ts_human']}", "",
                 f"Score: **{status['score']}/100** ({status['level']})", "",
                 status["summary"], "",
                 "## Posture", "",
                 f"- firewall: `{status.get('firewall')}`",
                 f"- vpn: {', '.join(status.get('vpn', [])) or 'none'}",
                 f"- listeners: {status.get('listeners')}",
                 f"- failed auth (1h): {status.get('failed_auth')}", "",
                 "## Recent events", ""]
        for row in rows:
            lines.append(f"- `{clock(row['ts'])}` **{row['severity']}** "
                         f"{row['kind']}: {row['message']}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(path)
    if open_after:
        from .util import open_path
        open_path(path)
    return path


def panic(strict: bool = False) -> None:
    run(["loginctl", "lock-session"], timeout=5)
    run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SOURCE@", "1"], timeout=5)
    if which("wl-copy"):
        run(["wl-copy", "--clear"], timeout=5)
    run(["gsettings", "set", "org.gnome.desktop.notifications", "show-banners", "false"], timeout=5)
    if strict:
        if confirm("Enable firewall panic mode? (needs sudo; network will drop)", False):
            run(["sudo", "firewall-cmd", "--panic-on"], timeout=30)
    notify("🛡 Guardian panic", "Session locked, mic muted, clipboard cleared, notifications off.", "critical")


def normal() -> None:
    run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SOURCE@", "0"], timeout=5)
    run(["gsettings", "set", "org.gnome.desktop.notifications", "show-banners", "true"], timeout=5)
    if confirm("Disable firewall panic mode? (needs sudo)", False):
        run(["sudo", "firewall-cmd", "--panic-off"], timeout=30)
    print("guardian normal mode restored")


def events(limit: int = 30) -> None:
    rows = db.q("SELECT * FROM guardian_events ORDER BY ts DESC LIMIT ?", (limit,))
    for row in rows:
        print(f'{clock(row["ts"])}  {row["severity"]:8}  {row["kind"]:10}  {row["message"]}')


def cmd(args) -> int:
    action = getattr(args, "guardian_action", "status")
    if action == "init":
        init()
    elif action == "daemon":
        return daemon()
    elif action == "check":
        print_status(evaluate(write=True))
    elif action == "status":
        print_status()
    elif action == "events":
        events(getattr(args, "limit", 30))
    elif action == "allow":
        allow(args.target)
    elif action == "trust":
        wildcard = trust_current()
        if wildcard:
            print(f"trusted {len(wildcard)} wildcard listener(s):")
            for item in wildcard:
                print(f'  {item["proto"]}/{item["local"]}  {item["process"] or "unknown"}')
        else:
            print("nothing new to trust")
        print_status(evaluate(write=True))
    elif action == "report":
        report(getattr(args, "html", False), getattr(args, "open", False))
    elif action == "panic":
        panic(getattr(args, "strict", False))
    elif action == "normal":
        normal()
    else:
        print_status()
    return 0


def build_parser(sub):
    p = sub.add_parser("guardian", help="personal SOC: posture score, changes, panic mode")
    sp = p.add_subparsers(dest="guardian_action")
    sp.add_parser("init", help="capture a baseline")
    sp.add_parser("daemon", help="run the background monitor")
    sp.add_parser("check", help="run one check and print status")
    sp.add_parser("status", help="show the last status")
    p_events = sp.add_parser("events", help="show recent events")
    p_events.add_argument("--limit", type=int, default=30)
    p_allow = sp.add_parser("allow", help="allow a port or process")
    p_allow.add_argument("target")
    sp.add_parser("trust", help="trust current wildcard listeners (new ones stay flagged)")
    p_report = sp.add_parser("report", help="write a report")
    p_report.add_argument("--html", action="store_true")
    p_report.add_argument("--open", action="store_true")
    p_panic = sp.add_parser("panic", help="lock, mute mic, clear clipboard, DND")
    p_panic.add_argument("--strict", action="store_true")
    sp.add_parser("normal", help="undo panic mode")
    p.set_defaults(func=cmd)
    return p
