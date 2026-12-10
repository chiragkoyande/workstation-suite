"""Network Flight Recorder: connection intervals, new-endpoint alerts, timelines."""
from __future__ import annotations

import re
import signal
import time
from datetime import datetime
from pathlib import Path

from . import db
from .util import (
    STATE, clock, ensure_dirs, human_bytes, is_private_ip, load_json, log,
    notify, run, save_json, ss_connections, split_hostport,
)

ALLOW_PROCESSES = {"systemd-resolved", "dnf", "packagekitd", "chrome", "firefox"}
NOTIFY_STATE = STATE / "netrec-notify.json"


def ss_bytes() -> dict[tuple[str, str], tuple[int, int]]:
    """Parse `ss -tinp` to get per-socket byte counters."""
    out = run(["ss", "-H", "-tinp"], timeout=8).stdout
    result: dict[tuple[str, str], tuple[int, int]] = {}
    current: tuple[str, str] | None = None
    for line in out.splitlines():
        parts = line.split()
        if parts and parts[0] in {
            "ESTAB", "LISTEN", "SYN-SENT", "SYN-RECV", "FIN-WAIT-1", "FIN-WAIT-2",
            "TIME-WAIT", "CLOSE-WAIT", "LAST-ACK", "CLOSING", "CLOSED",
        }:
            # state recv send local peer users...
            if len(parts) >= 5:
                current = (parts[3], parts[4])
        elif current and "bytes_sent:" in line:
            sent = re.search(r"bytes_sent:(\d+)", line)
            recv = re.search(r"bytes_received:(\d+)", line)
            if sent:
                result[current] = (
                    int(sent.group(1)), int(recv.group(1)) if recv else 0
                )
    return result


def _key(proto: str, local: str, peer: str, pid: int) -> str:
    return f"{proto}|{local}|{peer}|{pid}"


def _notify_new(peer: str, process: str, pid: int) -> None:
    now = time.time()
    state = load_json(NOTIFY_STATE, {"ts": 0})
    if now - float(state.get("ts", 0)) < 30:
        return
    save_json(NOTIFY_STATE, {"ts": now})
    notify("📡 New outbound endpoint",
           f'{process or "unknown"} (pid {pid or "?"}) → {peer}', "normal")


def sample() -> dict:
    ensure_dirs()
    now = time.time()
    conns = ss_connections()
    bytes_map = ss_bytes()

    open_rows = db.q("SELECT * FROM net_intervals WHERE end_ts IS NULL")
    open_map: dict[str, dict] = {}
    for row in open_rows:
        open_map[_key(row["proto"], row["local"], row["peer"], row["pid"])] = dict(row)

    seen_keys = set()
    new_count = 0
    for item in conns:
        if item["state"] not in ("ESTAB", "UNCONN", "LISTEN"):
            continue
        if item["state"] == "LISTEN":
            continue
        peer_host, peer_port = split_hostport(item["peer"])
        # Ignore unconnected UDP sockets and wildcard pseudo-peers.
        if not peer_port.isdigit() or peer_host in ("", "*", "0.0.0.0", "::", "[::]"):
            continue
        if item["proto"] == "udp" and item["state"] not in ("ESTAB", "UNCONN"):
            continue
        key = _key(item["proto"], item["local"], item["peer"], item["pid"])
        seen_keys.add(key)
        sent, recv = bytes_map.get((item["local"], item["peer"]), (0, 0))
        if key in open_map:
            db.x("UPDATE net_intervals SET last_ts=?, bytes_sent=?, bytes_recv=? WHERE id=?",
                 (now, sent, recv, open_map[key]["id"]))
        else:
            db.x(
                "INSERT INTO net_intervals(proto, local, peer, process, pid, start_ts, "
                "last_ts, bytes_sent, bytes_recv, start_sent, start_recv) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (item["proto"], item["local"], item["peer"], item["process"],
                 item["pid"], now, now, sent, recv, sent, recv),
            )
            new_count += 1
            host, _ = split_hostport(item["peer"])
            known = db.q("SELECT 1 FROM net_seen WHERE peer=? AND process=?",
                         (item["peer"], item["process"]))
            db.x(
                "INSERT INTO net_seen(peer, process, first_ts, last_ts, count) "
                "VALUES (?,?,?,?,1) ON CONFLICT(peer, process) DO "
                "UPDATE SET last_ts=excluded.last_ts, count=count+1",
                (item["peer"], item["process"], now, now),
            )
            if (not known and not is_private_ip(host) and item["state"] == "ESTAB"
                    and item["process"] not in ALLOW_PROCESSES):
                db.x(
                    "INSERT INTO net_events(ts, kind, message, peer, process, pid) "
                    "VALUES (?,?,?,?,?,?)",
                    (now, "new_endpoint",
                     f'{item["process"] or "unknown"} → {item["peer"]}',
                     item["peer"], item["process"], item["pid"]),
                )
                _notify_new(item["peer"], item["process"], item["pid"])

    for key, row in open_map.items():
        if key not in seen_keys:
            db.x("UPDATE net_intervals SET end_ts=? WHERE id=?", (now, row["id"]))

    return {"connections": len(conns), "new": new_count,
            "open": len([k for k in seen_keys if k in open_map])}


def daemon() -> int:
    from .util import Lock
    lock = Lock("netrec")
    if not lock.acquire():
        log("netrec already running")
        return 0
    stop = False

    def _stop(*_):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log("network flight recorder started")
    db.prune()
    last_prune = time.time()
    try:
        while not stop:
            try:
                sample()
            except Exception as exc:
                log(f"netrec sample failed: {exc}")
            if time.time() - last_prune > 6 * 3600:
                try:
                    db.prune()
                except Exception as exc:
                    log(f"prune failed: {exc}")
                last_prune = time.time()
            for _ in range(5):
                if stop:
                    break
                time.sleep(1)
    finally:
        lock.release()
        log("network flight recorder stopped")
    return 0


def _parse_time(value: str) -> float:
    now = datetime.now()
    if value.lower() == "now":
        return time.time()
    for fmt in ("%H:%M", "%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = datetime.strptime(value, fmt)
        except ValueError:
            continue
        if "%Y" not in fmt:
            parsed = parsed.replace(year=now.year, month=now.month, day=now.day)
        return parsed.timestamp()
    raise SystemExit(f"cannot parse time: {value}")


def around(when: str, window_min: int = 5) -> None:
    center = _parse_time(when)
    start, end = center - window_min * 60, center + window_min * 60
    rows = db.q(
        "SELECT * FROM net_intervals WHERE start_ts <= ? AND "
        "(end_ts IS NULL OR end_ts >= ?) ORDER BY start_ts",
        (end, start),
    )
    print(f"connections active around {clock(center)} (±{window_min}m): {len(rows)}")
    for row in rows:
        sent = max(0, row["bytes_sent"] - row["start_sent"])
        recv = max(0, row["bytes_recv"] - row["start_recv"])
        span = (row["end_ts"] or time.time()) - row["start_ts"]
        print(f'  {datetime.fromtimestamp(row["start_ts"]).strftime("%H:%M:%S")} '
              f'{row["process"] or "?":16} {row["local"]} → {row["peer"]} '
              f'{human_bytes(sent)}↑ {human_bytes(recv)}↓ {int(span)}s')
    dns = db.q("SELECT * FROM net_dns WHERE ts BETWEEN ? AND ? ORDER BY ts", (start, end))
    for row in dns:
        print(f'  DNS {datetime.fromtimestamp(row["ts"]).strftime("%H:%M:%S")} {row["query"]}')


def new_endpoints(hours: float = 24) -> None:
    cutoff = time.time() - hours * 3600
    rows = db.q("SELECT * FROM net_seen WHERE first_ts >= ? ORDER BY first_ts DESC", (cutoff,))
    if not rows:
        print("no new endpoints")
        return
    for row in rows:
        print(f'{clock(row["first_ts"])}  {row["process"] or "?":18} → {row["peer"]} '
              f'(x{row["count"]})')


def top(since: float = 3600) -> None:
    cutoff = time.time() - since
    rows = db.q(
        "SELECT process, peer, SUM(MAX(0, bytes_sent - start_sent)) AS sent, "
        "SUM(MAX(0, bytes_recv - start_recv)) AS recv, COUNT(*) AS n "
        "FROM net_intervals WHERE last_ts >= ? GROUP BY process, peer "
        "ORDER BY (sent + recv) DESC LIMIT 25", (cutoff,),
    )
    print(f"top network endpoints in the last {int(since / 60)} minutes:")
    for row in rows:
        print(f'  {row["process"] or "?":18} {row["peer"]:35} '
              f'{human_bytes(row["sent"])}↑ {human_bytes(row["recv"])}↓ ({row["n"]} sockets)')


def events(limit: int = 30) -> None:
    rows = db.q("SELECT * FROM net_events ORDER BY ts DESC LIMIT ?", (limit,))
    for row in rows:
        print(f'{clock(row["ts"])}  {row["kind"]:14}  {row["message"]}')


def status() -> None:
    total = db.q("SELECT COUNT(*) AS n FROM net_intervals")[0]["n"]
    active = db.q("SELECT COUNT(*) AS n FROM net_intervals WHERE end_ts IS NULL")[0]["n"]
    newest = db.q("SELECT MAX(last_ts) AS t FROM net_intervals")[0]["t"]
    print(f"flight recorder: {total} intervals ({active} active), "
          f"last sample: {clock(newest) if newest else 'never'}")
    if newest and time.time() - newest > 60:
        print("⚠ daemon does not appear to be running (stale samples)")


def cmd(args) -> int:
    action = getattr(args, "net_action", "status")
    if action == "daemon":
        return daemon()
    elif action == "sample":
        print(sample())
    elif action == "around":
        around(args.time, args.window)
    elif action == "new":
        new_endpoints(args.hours)
    elif action == "top":
        top(args.minutes * 60)
    elif action == "events":
        events(args.limit)
    elif action == "status":
        status()
    return 0


def build_parser(sub):
    p = sub.add_parser("netlog", help="network flight recorder (connections, endpoints)")
    sp = p.add_subparsers(dest="net_action")
    sp.add_parser("daemon")
    sp.add_parser("sample")
    pa = sp.add_parser("around")
    pa.add_argument("time")
    pa.add_argument("--window", type=int, default=5, help="minutes around")
    pn = sp.add_parser("new")
    pn.add_argument("--hours", type=float, default=24)
    pt = sp.add_parser("top")
    pt.add_argument("--minutes", type=int, default=60)
    pe = sp.add_parser("events")
    pe.add_argument("--limit", type=int, default=30)
    sp.add_parser("status")
    p.set_defaults(func=cmd)
    return p
