"""Terminal Time Machine: shadow-git snapshots before risky commands."""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from . import db
from .util import DATA, confirm, ensure_dirs, load_json, run, save_json, sha1, which

RISK_PATTERN = re.compile(
    r"(^|[|;&]\s*)(rm\s+-[a-zA-Z]*[rf]|rm\s+.*\*|dd\s+.*of=|mkfs(\.|\s)|shred\s|"
    r"truncate\s+-s\s*0|git\s+reset\s+--hard|git\s+clean\s+-[a-zA-Z]*[fd]|"
    r"git\s+push\s+.*--force|git\s+push\s+.*-f\b|DROP\s+(TABLE|DATABASE)|"
    r"chmod\s+-R\s+777|chown\s+-R\s+|mv\s+.*\s+/dev/null)",
    re.IGNORECASE,
)

EXCLUDES = """\
.git/
node_modules/
.venv/
venv/
env/
__pycache__/
*.pyc
.pytest_cache/
.mypy_cache/
.ruff_cache/
dist/
build/
target/
.cache/
.next/
.nuxt/
.out/
coverage/
*.log
*.tmp
*.swp
.DS_Store
"""


def is_risky(command: str) -> bool:
    return bool(RISK_PATTERN.search(command or ""))


def _git_env(repo: Path, worktree: Path) -> dict:
    env = os.environ.copy()
    env.update({
        "GIT_DIR": str(repo),
        "GIT_WORK_TREE": str(worktree),
        "GIT_AUTHOR_NAME": "Workstation Time Machine",
        "GIT_AUTHOR_EMAIL": "timemachine@localhost",
        "GIT_COMMITTER_NAME": "Workstation Time Machine",
        "GIT_COMMITTER_EMAIL": "timemachine@localhost",
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    return env


def _repo_for(cwd: Path) -> Path:
    return DATA / "timemachine" / sha1(str(cwd))[:16]


MAX_FILES = 4000
_PRUNE = {
    ".git", "node_modules", ".venv", "venv", "env", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "dist", "build", "target", ".cache", ".next",
    ".nuxt", "coverage", ".tox", ".eggs", "vendor",
}


def _count_files(worktree: Path) -> int:
    count = 0
    try:
        for _dirpath, dirnames, filenames in os.walk(worktree):
            dirnames[:] = [d for d in dirnames if d not in _PRUNE]
            count += len(filenames)
            if count > MAX_FILES:
                return count
    except OSError:
        return MAX_FILES + 1
    return count


def _ensure_repo(repo: Path) -> None:
    if not (repo / "HEAD").exists():
        # Earlier versions accidentally created a non-bare repo here; migrate it.
        if (repo / ".git").exists():
            import shutil
            shutil.rmtree(repo / ".git", ignore_errors=True)
        repo.mkdir(parents=True, exist_ok=True)
        run(["git", "init", "--quiet", "--bare", str(repo)], timeout=15)
    info = repo / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "exclude").write_text(EXCLUDES, encoding="utf-8")


def snapshot(cwd: str, command: str, reason: str = "") -> dict:
    ensure_dirs()
    worktree = Path(cwd).resolve()
    if worktree == Path.home() or worktree == Path("/"):
        print("time-machine: refusing to snapshot home/root; run inside a project")
        return {"status": "skipped"}
    total_files = _count_files(worktree)
    if total_files > MAX_FILES:
        print(f"time-machine: {worktree} has {total_files}+ files; skipping snapshot "
              f"(limit {MAX_FILES})")
        return {"status": "too large"}

    repo = _repo_for(worktree)
    _ensure_repo(repo)
    env = _git_env(repo, worktree)

    # only create a commit when something changed
    run(["git", "add", "-A"], cwd=str(worktree), env=env, timeout=120)
    staged = run(["git", "diff", "--cached", "--quiet"], cwd=str(worktree), env=env, timeout=30)
    if staged.returncode == 0:
        status = "no changes"
        commit = ""
    else:
        message = f'{time.strftime("%Y-%m-%d %H:%M:%S")} | {reason or command or "manual"}'
        result = run(["git", "commit", "--quiet", "--no-gpg-sign", "-m", message],
                     cwd=str(worktree), env=env, timeout=120)
        commit = run(["git", "rev-parse", "HEAD"], cwd=str(worktree), env=env,
                     timeout=10).stdout.strip()
        status = "ok" if result.returncode == 0 else f"git error: {result.stderr.strip()}"

    event_id = db.x(
        "INSERT INTO tm_events(ts, cwd, command, reason, snapshot, status) VALUES (?,?,?,?,?,?)",
        (time.time(), str(worktree), command or "", reason or "", commit, status),
    )
    return {"id": event_id, "status": status, "commit": commit, "cwd": str(worktree)}


def list_events(cwd: str | None = None, limit: int = 20) -> None:
    if cwd:
        rows = db.q("SELECT * FROM tm_events WHERE cwd=? ORDER BY ts DESC LIMIT ?",
                    (str(Path(cwd).resolve()), limit))
    else:
        rows = db.q("SELECT * FROM tm_events ORDER BY ts DESC LIMIT ?", (limit,))
    if not rows:
        print("no snapshots yet")
        return
    for row in rows:
        marker = "🔒" if row["status"] == "ok" else "·"
        print(f'{marker} [{row["id"]}] {row["snapshot"][:10] or "-":10}  '
              f'{time.strftime("%m-%d %H:%M:%S", time.localtime(row["ts"]))}  '
              f'{Path(row["cwd"]).name}: {row["command"][:80]}')


def _event(event_id: int):
    rows = db.q("SELECT * FROM tm_events WHERE id=?", (event_id,))
    return rows[0] if rows else None


def show(event_id: int) -> None:
    row = _event(event_id)
    if not row:
        print("snapshot not found")
        return
    worktree = Path(row["cwd"])
    repo = _repo_for(worktree)
    env = _git_env(repo, worktree)
    print(f'snapshot {event_id}: {row["command"]}')
    print(f'cwd: {worktree}   status: {row["status"]}   commit: {row["snapshot"] or "-"}')
    if not row["snapshot"]:
        return
    stat = run(["git", "show", "--stat", "--oneline", row["snapshot"]],
               cwd=str(worktree), env=env, timeout=30).stdout
    print(stat)


def restore(event_id: int, paths: list[str] | None = None, all_files: bool = False,
            assume_yes: bool = False) -> None:
    row = _event(event_id)
    if not row or not row["snapshot"]:
        print("snapshot not found or empty")
        return
    worktree = Path(row["cwd"])
    repo = _repo_for(worktree)
    env = _git_env(repo, worktree)

    changed = run(["git", "diff", "--name-only", row["snapshot"]],
                  cwd=str(worktree), env=env, timeout=60).stdout.splitlines()
    if paths:
        wanted = [p for p in changed if any(p == w or p.startswith(w.rstrip("/") + "/") for w in paths)]
    elif all_files:
        wanted = changed
    else:
        wanted = changed

    if not wanted:
        print("nothing to restore")
        return
    print(f'{len(wanted)} file(s) differ from snapshot:')
    for path in wanted[:40]:
        print(f'  {path}')
    if len(wanted) > 40:
        print(f'  ... and {len(wanted) - 40} more')
    if not assume_yes and not confirm("Restore these files to the snapshot state?", False):
        print("cancelled")
        return
    result = run(["git", "checkout", row["snapshot"], "--"] + wanted,
                 cwd=str(worktree), env=env, timeout=120)
    if result.returncode == 0:
        print(f'✅ restored {len(wanted)} file(s) from snapshot {event_id}')
    else:
        print(f'restore failed: {result.stderr.strip()}')


def oops(cwd: str, assume_yes: bool = False) -> None:
    rows = db.q("SELECT * FROM tm_events WHERE cwd=? AND snapshot != '' ORDER BY ts DESC LIMIT 1",
                (str(Path(cwd).resolve()),))
    if not rows:
        print("no snapshot for this directory")
        return
    restore(int(rows[0]["id"]), assume_yes=assume_yes)


def status(cwd: str | None = None) -> None:
    worktree = Path(cwd or os.getcwd()).resolve()
    rows = db.q("SELECT COUNT(*) AS n FROM tm_events WHERE cwd=?", (str(worktree),))
    print(f'time machine: {rows[0]["n"]} snapshot(s) for {worktree}')
    latest = db.q("SELECT * FROM tm_events WHERE cwd=? ORDER BY ts DESC LIMIT 1", (str(worktree),))
    if latest:
        row = latest[0]
        print(f'latest: {time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["ts"]))}  '
              f'{row["command"][:100]}')


def cmd(args) -> int:
    action = getattr(args, "tm_action", "status")
    if action == "snapshot":
        result = snapshot(args.cwd or os.getcwd(), args.command or "", args.reason or "")
        if result.get("status") == "ok":
            print(f'🔒 snapshot {result["id"]} created for {result["cwd"]}')
        elif result.get("status") == "no changes":
            print("nothing changed; no snapshot created")
        else:
            print(f'time machine: {result.get("status")}')
    elif action == "check":
        print("risky" if is_risky(args.command or "") else "safe")
    elif action == "list":
        list_events(args.cwd, args.limit)
    elif action == "show":
        show(args.id)
    elif action == "restore":
        restore(args.id, args.paths, args.all, args.yes)
    elif action == "oops":
        oops(args.cwd or os.getcwd(), args.yes)
    elif action == "status":
        status(args.cwd)
    return 0


def build_parser(sub):
    p = sub.add_parser("tm", help="terminal time machine (snapshots + restore)")
    sp = p.add_subparsers(dest="tm_action")
    ps = sp.add_parser("snapshot")
    ps.add_argument("--cwd", default="")
    ps.add_argument("--command", default="")
    ps.add_argument("--reason", default="")
    pc = sp.add_parser("check")
    pc.add_argument("--command", required=True)
    pl = sp.add_parser("list")
    pl.add_argument("--cwd", default=None)
    pl.add_argument("--limit", type=int, default=20)
    psh = sp.add_parser("show")
    psh.add_argument("id", type=int)
    pr = sp.add_parser("restore")
    pr.add_argument("id", type=int)
    pr.add_argument("paths", nargs="*")
    pr.add_argument("--all", action="store_true")
    pr.add_argument("--yes", action="store_true")
    po = sp.add_parser("oops")
    po.add_argument("--cwd", default="")
    po.add_argument("--yes", action="store_true")
    pst = sp.add_parser("status")
    pst.add_argument("--cwd", default="")
    p.set_defaults(func=cmd)
    return p
