"""Auto Lab Journal: command history, notes, screenshots, daily reports."""
from __future__ import annotations

import csv
import os
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from . import ai, db, shot
from .util import DATA, STATE, clock, confirm, ensure_dirs, load_json, open_path, run, save_json, today

JOURNAL_DIR = STATE / "journal"
DOCS_DIR = Path.home() / "Documents" / "journal"
EXTRA = "extra-{date}.jsonl"


def log_extra(kind: str, text: str = "", path: str = "") -> None:
    ensure_dirs()
    entry = {"ts": time.time(), "kind": kind, "text": text, "path": path}
    target = JOURNAL_DIR / EXTRA.format(date=today())
    import json
    with open(target, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    db.x("INSERT INTO journal_extra(ts, kind, text, path) VALUES (?,?,?,?)",
         (time.time(), kind, text, path))


def note(text: str) -> None:
    if not text.strip():
        print("usage: ws journal note \"text\"")
        return
    log_extra("note", text.strip())
    print("note saved")


def commands_for(date: str) -> list[dict]:
    path = JOURNAL_DIR / f"{date}.tsv"
    rows = []
    if not path.exists():
        return rows
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parts = line.rstrip("\n").split("\t", 4)
            if len(parts) < 5:
                continue
            try:
                ts = float(parts[0])
                code = int(float(parts[1]))
                duration = float(parts[2])
            except ValueError:
                continue
            rows.append({"ts": ts, "exit": code, "duration": duration,
                         "cwd": parts[3], "command": parts[4]})
    return rows


def extras_for(date: str) -> list[dict]:
    import json
    path = JOURNAL_DIR / EXTRA.format(date=date)
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    return rows


def _md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def report(date: str | None = None, use_ai: bool = True, standup: bool = False) -> Path:
    date = date or today()
    commands = commands_for(date)
    extras = extras_for(date)
    if not commands and not extras:
        print(f"no journal entries for {date}")
        if not standup:
            return Path("")

    if standup:
        return _standup(commands, extras, use_ai)

    projects = Counter(Path(c["cwd"]).name or c["cwd"] for c in commands)
    failed = [c for c in commands if c["exit"] != 0]
    duration = sum(c["duration"] for c in commands)

    lines = [
        f"# Lab Journal — {date}", "",
        f"- commands: **{len(commands)}**",
        f"- failed: **{len(failed)}**",
        f"- terminal time: **{timedelta(seconds=int(duration))}**",
        f"- projects: " + (", ".join(f"{name} ({n})" for name, n in projects.most_common()) or "—"),
        "",
    ]

    summary = ""
    if use_ai and commands:
        prompt = "\n".join(
            f'- {datetime.fromtimestamp(c["ts"]).strftime("%H:%M")} '
            f'[{c["cwd"]}] $ {c["command"]} (exit {c["exit"]})'
            for c in commands[-300:]
        )
        if ai.server_alive(1.0):
            print("asking local AI for a summary…")
            summary = ai.summarize(prompt)
    if summary and not summary.startswith("AI error"):
        lines += ["## Summary", "", summary, ""]

    if commands:
        lines += ["## Timeline", "", "| time | project | command | exit |", "|---|---|---|---|"]
        for c in commands[-300:]:
            mark = "✅" if c["exit"] == 0 else "❌"
            lines.append(
                f'| {datetime.fromtimestamp(c["ts"]).strftime("%H:%M:%S")} '
                f'| {_md_escape(Path(c["cwd"]).name or c["cwd"])} '
                f'| `{_md_escape(c["command"])[:220]}` | {mark} {c["exit"]} |'
            )
        lines.append("")

    notes = [e for e in extras if e.get("kind") == "note"]
    shots = [e for e in extras if e.get("kind") == "screenshot"]
    if notes:
        lines += ["## Notes", ""]
        for e in notes:
            lines.append(f'- {datetime.fromtimestamp(e["ts"]).strftime("%H:%M")} {e["text"]}')
        lines.append("")
    if shots:
        lines += ["## Screenshots", ""]
        for e in shots:
            lines.append(f'- {datetime.fromtimestamp(e["ts"]).strftime("%H:%M")}: '
                         f'[{Path(e["path"]).name}]({e["path"]})')
        lines.append("")

    out = DOCS_DIR / f"{date}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    machine = DATA / "reports" / f"journal-{date}.md"
    machine.write_text("\n".join(lines), encoding="utf-8")
    print(out)
    return out


def _standup(commands: list[dict], extras: list[dict], use_ai: bool) -> Path:
    cutoff = time.time() - 24 * 3600
    recent = [c for c in commands if c["ts"] >= cutoff] or commands
    lines = ["# Standup", ""]
    if recent:
        prompt = "\n".join(
            f'- {datetime.fromtimestamp(c["ts"]).strftime("%H:%M")} [{c["cwd"]}] '
            f'$ {c["command"]} (exit {c["exit"]})'
            for c in recent[-200:]
        )
        if use_ai and ai.server_alive(1.0):
            text = ai.summarize(
                prompt,
                "Create a daily standup with three sections: Yesterday, Today, Blockers. "
                "Be concise, 3-5 bullets total. Infer today's work from unfinished/recent items.",
            )
            if not text.startswith("AI error"):
                lines += [text, ""]
    if len(lines) == 2:
        lines += ["## Yesterday", ""]
        lines += [f'- {Path(c["cwd"]).name}: {c["command"]}' for c in recent[-8:]]
        lines += ["", "## Today", "", "- (add your plan)", "", "## Blockers", "", "- none", ""]
    text = "\n".join(lines)
    print(text)
    return Path("")


def timeline(limit: int = 20, date: str | None = None) -> None:
    commands = commands_for(date or today())
    for c in commands[-limit:]:
        mark = "✅" if c["exit"] == 0 else "❌"
        print(f'{datetime.fromtimestamp(c["ts"]).strftime("%H:%M:%S")} {mark} '
              f'{Path(c["cwd"]).name}: {c["command"][:160]}')


def snap(text: str = "", use_ai: bool = False) -> None:
    path = shot.capture()
    if not path:
        return
    note_text = text.strip()
    if not note_text and use_ai:
        note_text = "screenshot"
    log_extra("screenshot", note_text, str(path))
    print(f'screenshot saved: {path}')
    if use_ai and ai.server_alive(1.0) and shot.tesseract_available():
        ocr = shot.ocr(path)
        if ocr:
            print(ocr[:2000])


def cmd(args) -> int:
    action = getattr(args, "journal_action", "timeline")
    if action == "note":
        note(" ".join(args.text))
    elif action == "report":
        report(args.date, not args.no_ai, False)
    elif action == "standup":
        report(args.date, not args.no_ai, True)
    elif action == "timeline":
        timeline(args.limit, args.date)
    elif action == "shot":
        snap(" ".join(args.text) if args.text else "", args.ai)
    return 0


def build_parser(sub):
    p = sub.add_parser("journal", help="auto lab journal, notes, screenshots, reports")
    sp = p.add_subparsers(dest="journal_action")
    pn = sp.add_parser("note")
    pn.add_argument("text", nargs="+")
    pr = sp.add_parser("report")
    pr.add_argument("--date", default=None)
    pr.add_argument("--no-ai", action="store_true")
    ps = sp.add_parser("standup")
    ps.add_argument("--date", default=None)
    ps.add_argument("--no-ai", action="store_true")
    pt = sp.add_parser("timeline")
    pt.add_argument("--limit", type=int, default=20)
    pt.add_argument("--date", default=None)
    psh = sp.add_parser("shot")
    psh.add_argument("text", nargs="*")
    psh.add_argument("--ai", action="store_true")
    p.set_defaults(func=cmd)
    return p
