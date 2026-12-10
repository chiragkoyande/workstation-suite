"""CLI wiring for workstation-suite."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from . import (
    __version__, ai, dashboard, db, guardian, heal, honey, journal, khonshu,
    netrec, rot, shot, timemachine, voice, workspaces,
)
from .util import (
    CONF, DATA, STATE, clock, ensure_dirs, load_json, run, save_json, today,
)


def cmd_init(args) -> int:
    ensure_dirs()
    guardian.save_config(guardian.load_config())
    if not ai.CONFIG_PATH.exists():
        save_json(ai.CONFIG_PATH, ai.DEFAULT)
    if not voice.CONFIG_PATH.exists():
        save_json(voice.CONFIG_PATH, voice.DEFAULT)
    khonshu.ensure_config()
    workspaces.ensure_config()
    honey.init()
    print()
    guardian.init()
    try:
        netrec.sample()
    except Exception as exc:  # a missing socket table should not break init
        print(f"netrec sample skipped: {exc}")
    print()
    print("initialized. next: bash install.sh   (installs services, extensions, shell hooks)")
    print("then log out and back in to load the GNOME extensions.")
    return 0


def _services() -> dict[str, str]:
    result = {}
    for unit in heal.UNITS:
        state = run(["systemctl", "--user", "is-active", unit], timeout=4).stdout.strip()
        result[unit] = state or "unknown"
    return result


def cmd_status(args) -> int:
    ensure_dirs()
    status = load_json(guardian.STATUS_PATH, None)
    if not status:
        status = guardian.evaluate(write=True)

    active_net = db.q("SELECT COUNT(*) AS n FROM net_intervals WHERE end_ts IS NULL")[0]["n"]
    total_net = db.q("SELECT COUNT(*) AS n FROM net_intervals")[0]["n"]
    newest = db.q("SELECT MAX(last_ts) AS t FROM net_intervals")[0]["t"]
    honey_events = db.q(
        "SELECT COUNT(*) AS n FROM honey_events WHERE ts > ?", (time.time() - 86400,)
    )[0]["n"]
    tm_today = db.q(
        "SELECT COUNT(*) AS n FROM tm_events WHERE ts > ?", (time.time() - 86400,)
    )[0]["n"]
    commands = journal.commands_for(today())
    services = _services()

    if getattr(args, "json", False):
        print(json.dumps({
            "guardian": {
                "score": status.get("score"),
                "level": status.get("level"),
                "summary": status.get("summary"),
                "ts": status.get("ts"),
                "failed_auth": status.get("failed_auth"),
                "firewall": status.get("firewall"),
                "vpn": status.get("vpn", []),
            },
            "netrec": {"intervals": total_net, "active": active_net,
                        "last_sample": newest},
            "honey": {"events_24h": honey_events},
            "timemachine": {"snapshots_24h": tm_today},
            "journal": {"commands_today": len(commands)},
            "services": services,
        }, indent=2))
        return 0

    icons = {"green": "🟢", "amber": "🟡", "red": "🔴"}
    print(f"Workstation Suite {__version__}")
    print(f'  {icons.get(status.get("level"), "⚪")} guardian   '
          f'{status.get("score")}/100  {status.get("summary")}')
    failed = status.get("failed_auth", -1)
    failed_text = str(failed) if failed is not None and failed >= 0 else "n/a"
    print(f'               firewall {status.get("firewall")}  '
          f'vpn {", ".join(status.get("vpn", [])) or "none"}  '
          f'failed-auth {failed_text}')
    sample = clock(newest) if newest else "never"
    print(f"  📡 netlog     {total_net} intervals, {active_net} active, last {sample}")
    print(f"  🍯 honey      {honey_events} event(s) in 24h")
    print(f"  🔒 time machine  {tm_today} snapshot(s) in 24h")
    print(f"  📓 journal    {len(commands)} command(s) today")
    service_text = ", ".join(
        f"{unit.replace('workstation-', '').replace('.service', '')}"
        f"={'on' if state == 'active' else state}"
        for unit, state in services.items()
    )
    print(f"  ⚙️  services   {service_text}")
    if not any(state == "active" for state in services.values()):
        print("     run: bash install.sh  (or systemctl --user start workstation-{guardian,netrec,honey})")
    print(f"\n  config {CONF}\n  state  {STATE}\n  data   {DATA}")
    return 0


def cmd_config(args) -> int:
    ensure_dirs()
    print(f"config: {CONF}")
    for name in ("guardian.json", "ai.json", "voice.json", "workspaces.json",
                 "honey.json"):
        path = CONF / name
        print(f"  {'✓' if path.exists() else '·'} {path}")
    print(f"state:  {STATE}\n  ws.db, guardian-status.json, journal/, voice/")
    print(f"data:   {DATA}\n  reports/, timemachine/, honey/, canary/")
    return 0


def cmd_paths(args) -> int:
    for name, path in (("config", CONF), ("state", STATE), ("data", DATA)):
        print(f"{name}\t{path}")
    return 0


def cmd_prune(args) -> int:
    removed = db.prune()
    print(f"pruned {removed} old row(s)")
    return 0


def cmd_manual(args) -> int:
    path = Path(__file__).resolve().parent.parent / "MANUAL.md"
    if not path.exists():
        print(f"manual not found: {path}")
        return 1
    if getattr(args, "path_only", False):
        print(path)
        return 0
    text = path.read_text(encoding="utf-8", errors="replace")
    if getattr(args, "print_manual", False) or not os.isatty(1):
        print(text)
        return 0
    pager = os.environ.get("PAGER") or "less"
    if shutil.which(pager.split()[0]):
        return subprocess.run([*pager.split(), str(path)]).returncode
    print(text)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ws",
        description="Workstation Suite — local-first dev/security tools "
                    "(guardian, netlog, time machine, journal, honey, heal, rot, voice, workspaces).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "quick start:\n"
            "  ws init            create config, baseline, honeytokens\n"
            "  ws status          dashboard for everything\n"
            "  ws heal --fix      diagnose + repair the safe stuff\n"
            "  ws guardian status personal SOC posture and changes\n"
            "  ws netlog around 14:30   what was this machine talking to?\n"
            "  ws tm list         snapshots taken before risky commands\n"
            "  ws journal report  today's auto lab journal\n"
            "  ws workspace list  named desktops and window rules\n"
            "  ws dashboard       modern GTK4 dashboard for every tool\n"
            "  ws khonshu status  always-listening local voice assistant\n"
            "  ws voice status    push-to-talk speech-to-text status\n"
        ),
    )
    parser.add_argument("--version", action="version", version=f"workstation-suite {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    guardian.build_parser(sub)
    netrec.build_parser(sub)
    timemachine.build_parser(sub)
    journal.build_parser(sub)
    ai.build_parser(sub)
    honey.build_parser(sub)
    heal.build_parser(sub)
    rot.build_parser(sub)
    voice.build_parser(sub)
    khonshu.build_parser(sub)
    workspaces.build_parser(sub)
    shot.build_parser(sub)

    p_dash = sub.add_parser("dashboard", help="open the modern Khonshu dashboard (GTK4)")
    p_dash.add_argument("--page", default="overview",
                        choices=[page[0] for page in dashboard.PAGES],
                        help="page to open (default: overview)")
    p_dash.set_defaults(func=lambda args: dashboard.run(args.page))

    p_status = sub.add_parser("status", help="one-line dashboard for all tools")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_init = sub.add_parser("init", help="create config, baseline, honeytokens, workspace defaults")
    p_init.set_defaults(func=cmd_init)

    p_conf = sub.add_parser("config", help="show config/state/data locations")
    p_conf.set_defaults(func=cmd_config)

    p_paths = sub.add_parser("paths", help="machine-readable paths")
    p_paths.set_defaults(func=cmd_paths)

    p_prune = sub.add_parser("prune", help="delete old network/snapshot/event rows")
    p_prune.set_defaults(func=cmd_prune)

    p_manual = sub.add_parser("manual", help="read the complete suite manual")
    p_manual.add_argument("--print", dest="print_manual", action="store_true",
                          help="print instead of opening a pager")
    p_manual.add_argument("--path", dest="path_only", action="store_true",
                          help="print the manual file path")
    p_manual.set_defaults(func=cmd_manual)

    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        import signal
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    except (ImportError, AttributeError, ValueError, OSError):
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130
    except BrokenPipeError:
        return 0
    except Exception as exc:
        if getattr(args, "debug", False):
            raise
        print(f"ws: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
