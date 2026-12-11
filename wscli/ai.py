"""Local AI (Ollama) helpers for the suite. No cloud, no API keys."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import db
from .util import CONF, STATE, log, load_json, run, save_json, which

CONFIG_PATH = CONF / "ai.json"
DEFAULT = {"model": "qwen3:4b-instruct-2507-q4_K_M", "url": "http://127.0.0.1:11434", "keep_alive": "10m"}
_started_by_us = False


def config() -> dict:
    cfg = dict(DEFAULT)
    cfg.update(load_json(CONFIG_PATH, {}))
    return cfg


_STARTED_MODELS_CACHE: tuple[float, list[str]] = (0.0, [])


def _installed_models() -> list[str]:
    global _STARTED_MODELS_CACHE
    ts, cached = _STARTED_MODELS_CACHE
    if time.time() - ts < 15.0 and cached:
        return cached
    cfg = config()
    try:
        with urllib.request.urlopen(cfg["url"].rstrip("/") + "/api/tags", timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        names = [str(item.get("name") or "") for item in (data.get("models") or []) if item.get("name")]
        _STARTED_MODELS_CACHE = (time.time(), names)
        return names
    except (urllib.error.URLError, OSError, ValueError):
        return cached


def resolve_model(preferred: str | None = None) -> str:
    """Return *preferred* if installed in Ollama, else best available installed model."""
    wanted = (preferred or config()["model"]).strip()
    installed = _installed_models()
    if not installed:
        return wanted
    if wanted in installed or f"{wanted}:latest" in installed:
        return wanted
    for pref in ("qwen3:4b-instruct-2507-q4_K_M", "qwen3:4b-instruct", "qwen2.5:3b",
                 "qwen2.5", "qwen3.5:4b", "llama3.2", "mistral"):
        for name in installed:
            if name == pref or name.startswith(pref + ":"):
                return name
    return installed[0]


def _apply_model_options(payload: dict, model: str, *, num_ctx: int = 4096) -> dict:
    """Apply latency-friendly defaults (disable hidden thinking on thinking models)."""
    opts = dict(payload.get("options") or {})
    opts.setdefault("temperature", 0.15)
    opts.setdefault("num_ctx", num_ctx)
    payload["options"] = opts
    low = (model or "").lower()
    if "instruct" not in low and any(tag in low for tag in ("qwen3", "deepseek-r1", "qwq")):
        payload.setdefault("think", False)
    return payload


def _post_json(endpoint: str, payload: dict, timeout: float = 180) -> tuple[int, dict, str]:
    cfg = config()
    url = cfg["url"].rstrip("/") + endpoint
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8")), ""
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", "replace")[:400]
        if exc.code == 400 and "think" in payload and "think" in err.lower():
            retry = dict(payload)
            retry.pop("think", None)
            return _post_json(endpoint, retry, timeout=timeout)
        return exc.code, {}, f"AI error: HTTP {exc.code}: {err}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return 0, {}, f"AI error: {exc}"


def server_alive(timeout: float = 1.5) -> bool:
    cfg = config()
    try:
        with urllib.request.urlopen(cfg["url"] + "/api/tags", timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def ensure_server(wait: float = 15.0) -> bool:
    global _started_by_us
    if server_alive(0.7):
        return True

    # Spawning the binary avoids a polkit prompt for the system service.
    binary = which("ollama")
    if binary:
        logpath = STATE / "ollama.log"
        logpath.parent.mkdir(parents=True, exist_ok=True)
        with open(logpath, "ab") as logfile:
            import subprocess
            subprocess.Popen([binary, "serve"], stdout=logfile, stderr=logfile,
                             start_new_session=True)
        _started_by_us = True
    else:
        # Fall back to a unit if the CLI is not on PATH.
        run(["systemctl", "--user", "start", "ollama"], timeout=10)
        if not server_alive(0.5):
            run(["systemctl", "start", "ollama"], timeout=10)

    deadline = time.time() + wait
    while time.time() < deadline:
        if server_alive(0.5):
            return True
        time.sleep(0.5)
    return False


def warm_model(model: str | None = None) -> bool:
    """Pre-load *model* into GPU VRAM so the first voice request has zero cold-start lag."""
    cfg = config()
    chosen = resolve_model(model or cfg["model"])
    payload = {
        "model": chosen,
        "keep_alive": cfg.get("keep_alive", "10m"),
    }
    status, _body, err = _post_json("/api/generate", payload, timeout=45)
    return status == 200 and not err


def _request(prompt: str, system: str = "", model: str | None = None,
             json_mode: bool = False, timeout: float = 180) -> str:
    cfg = config()
    chosen = resolve_model(model or cfg["model"])
    payload = _apply_model_options({
        "model": chosen,
        "prompt": prompt,
        "stream": False,
        "keep_alive": cfg.get("keep_alive", "10m"),
    }, chosen)
    if system:
        payload["system"] = system
    if json_mode:
        payload["format"] = "json"
    _status, body, err = _post_json("/api/generate", payload, timeout=timeout)
    if err:
        return err
    return (body.get("response") or "").strip()


def generate(prompt: str, system: str = "", json_mode: bool = False,
             mode: str = "ask", model: str | None = None,
             timeout: float = 180) -> str:
    if not ensure_server():
        return ("AI error: Ollama is not reachable and could not be started.\n"
                "Install/start it with: sudo systemctl enable --now ollama")
    result = _request(prompt, system, model=model, json_mode=json_mode, timeout=timeout)
    db.x("INSERT INTO ai_log(ts, mode, prompt, response) VALUES (?,?,?,?)",
         (time.time(), mode, prompt[:4000], result[:8000]))
    return result


SHELL_SYSTEM = """You are a Fedora Linux zsh assistant. Answer for current Fedora, GNOME, Wayland.
Use dnf (never apt/apt-get), systemctl, firewall-cmd, and Fedora paths. Do not suggest
Ubuntu/Debian commands. For command requests: output exactly one fenced bash block with
the command, then at most two short lines of explanation. Prefer safe, non-destructive
commands. If the request is ambiguous, ask one short clarifying question instead of
guessing. Never invent flags."""

EXPLAIN_SYSTEM = """You explain shell commands to a developer in plain English.
List what it does, then flag any risky parts (deletion, network, privileges, data loss).
Keep it under 8 lines."""

FIX_SYSTEM = """You fix failed shell commands on Fedora Linux (GNOME, Wayland, zsh).
Given the command, error, cwd and exit code, return a short explanation and a corrected
command in a bash code block. Use dnf, never apt/apt-get; use Fedora package names.
If the error is unclear, list the 2 most likely causes and diagnostic commands.
Do not invent output."""


def ask(question: str) -> str:
    result = generate(question, system=SHELL_SYSTEM, mode="ask")
    print(result)
    return result


def explain(command: str) -> str:
    result = generate(f"Command: {command}", system=EXPLAIN_SYSTEM, mode="explain")
    print(result)
    return result


def _last_command() -> tuple[str, str, str, str]:
    path = STATE / "last_command.tsv"
    try:
        line = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1]
        parts = line.split("\t", 4)
        if len(parts) < 5:
            return "", "", "", ""
        ts, code, duration, cwd, cmd = parts
        return cmd, code, cwd, duration
    except (OSError, IndexError):
        return "", "", "", ""


def fix(error: str = "", command: str = "", cwd: str = "", exit_code: str = "") -> str:
    if not command:
        last_cmd, last_code, last_cwd, _ = _last_command()
        command = command or last_cmd
        cwd = cwd or last_cwd
        exit_code = exit_code or last_code
    if not error:
        # clipboard often holds the error text after a copy
        res = run(["wl-paste", "-n"], timeout=3) if which("wl-paste") else None
        if res and res.returncode == 0 and res.stdout.strip():
            error = res.stdout.strip()[:3000]
    if not command and not error:
        print("usage: fix \"<error text>\"   (or run a failing command first)")
        return ""
    prompt = (f"Command: {command or '(unknown)'}\n"
              f"Exit code: {exit_code or '(unknown)'}\n"
              f"Directory: {cwd or '(unknown)'}\n"
              f"Error output:\n{error or '(none captured)'}")
    result = generate(prompt, system=FIX_SYSTEM, mode="fix")
    print(result)
    return result


INTENT_SYSTEM = """You are Khonshu, the intent router for a local Linux voice assistant on THIS Fedora machine.
Return strict JSON only, no markdown:
{"action":"answer|run_command|open_terminal|open_directory|open_app|open_dashboard|workspace|guardian_status|guardian_check|network_top|journal_report|time_machine_list|heal|screenshot|note|stop|none","reply":"short sentence","command":"shell command if action=run_command","target":"directory name, app name, workspace, or note text"}

Actions:
- open_terminal: user wants a terminal, shell, console, or to work/cd in a directory/project.
  CRITICAL: Always put the directory name or path in "target" when the user names one!
  Examples:
  "open terminal" -> {"action":"open_terminal","reply":"Opening a terminal.","command":"","target":""}
  "open terminal in workstation suite" -> {"action":"open_terminal","reply":"Opening terminal in workstation suite.","command":"","target":"workstation suite"}
  "go to downloads directory" -> {"action":"open_terminal","reply":"Opening terminal in Downloads.","command":"","target":"downloads"}
  Do NOT put cd/ptyxis in "command".
- open_directory: user explicitly wants the file manager / folder window (e.g. "open downloads folder", "open files in Projects"). Put the directory name in "target".
- open_app: user wants an application by name (firefox, files, settings, code, wireshark, slack, calculator, monitor). Put app name in "target".
- open_dashboard: user wants the workstation dashboard, overview, or a dashboard page. Put page name in "target" if mentioned.
- workspace: user wants to switch desktop/workspace. target is a number or workspace name.
- guardian_status: asks about security posture, firewall, suspicious changes, listeners, "am I safe".
- guardian_check: asks to run a security check/scan now.
- network_top: asks what is using the network, top talkers, connections, bandwidth.
- journal_report: asks for today's report, standup, what they did today.
- time_machine_list: asks about snapshots, rewind points, recent risky changes.
- heal: asks to check/repair the dev environment, ports, services, tools.
- screenshot: asks to take a screenshot.
- run_command: the user asks to run something, OR asks a machine question that a safe read-only
  command can answer (kernel, disk, memory, ports, processes, uptime, git status, services).
  Put the exact Fedora/zsh command in "command".
- answer: general knowledge or conversation only. Never invent machine-specific facts.
- note: user asks to remember something. target is the note text.
- stop: user says stop, cancel, never mind, quiet, or sleep.
- none: no action.
- Prefer open_terminal/open_directory/open_app over run_command for launching GUI things.
- Use dnf, never apt/apt-get. If unsure, use answer with a short clarifying reply.
- "reply" is what Khonshu says aloud, one short natural sentence."""


def intent(text: str, model: str | None = None, context: str = "") -> dict:
    prompt = f"User said: {text}"
    if context:
        prompt += f"\n\nMachine context:\n{context}"
    raw = generate(prompt, system=INTENT_SYSTEM, json_mode=True,
                   mode="intent", model=model, timeout=45)
    if raw.startswith("AI error:"):
        return {
            "action": "answer",
            "reply": "Local AI model is currently unavailable. Direct commands still work.",
            "command": "",
            "target": "",
        }
    try:
        clean = raw.strip()
        if clean.startswith("```"):
            clean = clean.strip("`")
            clean = clean[clean.find("{"):]
        start, end = clean.find("{"), clean.rfind("}")
        data = json.loads(clean[start:end + 1])
        if not isinstance(data, dict):
            raise ValueError
        data.setdefault("action", "answer")
        data.setdefault("reply", "")
        data.setdefault("command", "")
        data.setdefault("target", "")
        return data
    except (ValueError, TypeError):
        return {"action": "answer", "reply": raw[:500], "command": "", "target": ""}


def summarize(markdown: str, instruction: str = "") -> str:
    prompt = (instruction or "Summarize this developer work log into 3-6 concise bullets, "
              "grouped by project, mentioning failures and results.") + "\n\n" + markdown[:12000]
    return generate(prompt, mode="summarize")


def cmd(args) -> int:
    action = getattr(args, "ai_action", "ask")
    if action == "ask":
        ask(" ".join(args.text))
    elif action == "explain":
        explain(" ".join(args.text))
    elif action == "fix":
        fix(" ".join(args.text) if args.text else "",
            getattr(args, "command", "") or "",
            getattr(args, "cwd", "") or "",
            getattr(args, "exit_code", "") or "")
    elif action == "intent":
        print(json.dumps(intent(" ".join(args.text)), indent=2))
    elif action == "status":
        print("ollama:", "up" if server_alive() else "down")
        print("model:", config()["model"])
    return 0


def build_parser(sub):
    p = sub.add_parser("ai", help="local AI helpers (Ollama)")
    sp = p.add_subparsers(dest="ai_action")
    pa = sp.add_parser("ask")
    pa.add_argument("text", nargs="+")
    pe = sp.add_parser("explain")
    pe.add_argument("text", nargs="+")
    pf = sp.add_parser("fix")
    pf.add_argument("text", nargs="*")
    pf.add_argument("--command", default="")
    pf.add_argument("--cwd", default="")
    pf.add_argument("--exit-code", default="")
    pi = sp.add_parser("intent")
    pi.add_argument("text", nargs="+")
    sp.add_parser("status")
    p.set_defaults(func=cmd)
    return p
