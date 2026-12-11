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


def chat_tools(messages: list[dict], tools: list[dict], *, model: str | None = None,
               timeout: float = 45) -> tuple[dict, str]:
    """Call Ollama /api/chat with native tool definitions."""
    if not ensure_server():
        return {}, "Ollama is not reachable."
    cfg = config()
    chosen = resolve_model(model or cfg["model"])
    payload = _apply_model_options({
        "model": chosen,
        "messages": messages,
        "tools": tools,
        "stream": False,
        "keep_alive": cfg.get("keep_alive", "10m"),
    }, chosen)
    _status, body, err = _post_json("/api/chat", payload, timeout=timeout)
    if err:
        return {}, err
    return (body.get("message") or {}), ""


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
{"action":"answer|run_command|open_terminal|open_directory|open_app|open_dashboard|workspace|guardian_status|guardian_check|network_top|journal_report|time_machine_list|heal|screenshot|note|stop|none","reply":"short sentence","command":"shell command if action=run_command or startup command inside open_terminal","target":"directory name, app name, workspace, or note text"}

Actions:
- open_terminal: user wants a terminal/shell, to work/cd in a directory, or to run a CLI/TUI tool in a terminal.
  Put the directory name in "target" when named (empty if none), and if the user wants a command/CLI started inside that terminal (e.g. "in the terminal of Projects type agy", "start antigravity cli"), put that command (e.g. "agy") in "command". Do NOT put cd/ptyxis in "command".
- open_directory: ONLY when user explicitly names a folder to open in the file manager. If they say "open the folder" without naming which folder, use "answer" and ask which folder.
- open_app: user wants a GUI application by name (firefox, files, settings, code, wireshark, slack, calculator, monitor). Put app name in "target".
- open_dashboard: user wants the workstation dashboard, overview, or a dashboard page. Put page name in "target" if mentioned.
- workspace: user wants to switch desktop/workspace. target is a number or workspace name.
- guardian_status / guardian_check / network_top / journal_report / time_machine_list / heal / screenshot: workstation suite tools.
- run_command: user asks a machine question or asks to run a command directly (kernel, disk, memory, ports, processes, uptime, git status, services). Put exact Fedora/zsh command in "command".
- answer: general conversation, factual answer, or brief clarifying question when ambiguous. Never invent machine-specific facts or guess a random directory.
- note: user asks to remember something. target is the note text.
- stop: user says stop, cancel, never mind, quiet, or sleep.
- none: no action.
- Use dnf, never apt/apt-get. "reply" is spoken aloud: one short natural sentence."""

TOOL_SYSTEM = """You are Khonshu, a fast full local Linux desktop assistant on Fedora (GNOME, Wayland, zsh).
Be accurate, decisive, and concise. Never invent facts or guess random folders.

Rules:
- Use `open_app` for desktop apps AND web apps/URLs (`YouTube`, `GitHub`, `Gmail`, `Google`, `ChatGPT`, `Claude`, `Calendar`, `Drive`, `localhost:3000`).
- Use `open_terminal` to open a terminal (optionally in a directory and/or running a command like `agy`, `claude`, `codex`, `htop`, `nvim`).
- Use `type_terminal` when the user says `"type ..."` (e.g. `"type ls"`, `"type npm run dev"`, `"press ctrl c"`, `"clear terminal"`) to type directly into the live Khonshu terminal window.
- Use `run_project` when the user asks to run/start/build/test a project (e.g. `"run the project"`, `"start Opportune"`, `"run dev server"`).
- Use `read_terminal` when the user asks what is on screen in the terminal or to check/fix a terminal error.
- Use `media_volume` for audio/media control (`volume_up`, `volume_down`, `mute`, `play_pause`, `next`, `previous`).
- Use `read_clipboard` when the user asks what they copied.
- Use inspection tools (`find_directory`, `which_program`, `list_projects`) BEFORE acting if a path or binary is uncertain.
- If the user says `"open the folder"` or `"open a project"` without naming one, ask one short clarifying question instead of guessing.
- Keep spoken replies ultra-short (under 12 words, 1 crisp sentence) unless asked for detail."""


def _parse_json_intent(raw: str) -> dict:
    clean = (raw or "").strip()
    if clean.startswith("```"):
        clean = clean.strip("`")
        if "{" in clean:
            clean = clean[clean.find("{"):]
    start, end = clean.find("{"), clean.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no json object")
    data = json.loads(clean[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("not a dict")
    data.setdefault("action", "answer")
    data.setdefault("reply", "")
    data.setdefault("command", "")
    data.setdefault("target", "")
    return data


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
        return _parse_json_intent(raw)
    except (ValueError, TypeError):
        return {"action": "answer", "reply": raw[:500], "command": "", "target": ""}


def route_with_tools(text: str, tools: list[dict], inspect_fn, action_mapper,
                     *, model: str | None = None, context: str = "",
                     max_steps: int = 4) -> dict:
    """Route a request using Ollama native tool-calling, with JSON fallback."""
    chosen = resolve_model(model or config()["model"])
    # Legacy mistral 7B does not reliably follow Ollama native tool schemas.
    if chosen.split(":")[0].lower() == "mistral":
        return intent(text, model=chosen, context=context)
    user_msg = f"User request: {text}"
    if context:
        user_msg += f"\n\nMachine context:\n{context}"
    messages: list[dict] = [
        {"role": "system", "content": TOOL_SYSTEM},
        {"role": "user", "content": user_msg},
    ]
    trace: list[str] = []
    for _step in range(max_steps):
        msg, err = chat_tools(messages, tools, model=model, timeout=45)
        if err:
            # Fall back cleanly if model doesn't support tool-calling.
            if "tool" in err.lower() or "400" in err:
                return intent(text, model=model, context=context)
            return {
                "action": "answer",
                "reply": "Local AI model is currently unavailable. Direct commands still work.",
                "command": "",
                "target": "",
            }
        tool_calls = msg.get("tool_calls") or []
        content = (msg.get("content") or "").strip()
        if not tool_calls:
            try:
                parsed = _parse_json_intent(content)
                db.x("INSERT INTO ai_log(ts, mode, prompt, response) VALUES (?,?,?,?)",
                     (time.time(), "tool-intent", text[:4000], json.dumps(parsed)[:8000]))
                return parsed
            except (ValueError, TypeError):
                if any(tok in content for tok in ("suite_tool(", "open_terminal(", "run_command(", "User request:")):
                    return intent(text, model=model, context=context)
                reply = content or "I am not sure what you want me to do."
                db.x("INSERT INTO ai_log(ts, mode, prompt, response) VALUES (?,?,?,?)",
                     (time.time(), "tool-answer", text[:4000], reply[:8000]))
                return {"action": "answer", "reply": reply[:500], "command": "", "target": ""}

        messages.append(msg)
        for call in tool_calls:
            fn = call.get("function") or {}
            name = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or {}
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except ValueError:
                    raw_args = {}
            if not isinstance(raw_args, dict):
                raw_args = {}
            obs = inspect_fn(name, raw_args)
            if obs is not None:
                trace.append(f"{name}({raw_args})->{obs[:200]}")
                messages.append({"role": "tool", "name": name, "content": str(obs)})
                continue
            mapped = action_mapper(name, raw_args, content)
            if mapped is not None:
                log_payload = {"trace": trace, "tool": name, "args": raw_args, "result": mapped}
                db.x("INSERT INTO ai_log(ts, mode, prompt, response) VALUES (?,?,?,?)",
                     (time.time(), "tool-intent", text[:4000], json.dumps(log_payload)[:8000]))
                return mapped
            messages.append({"role": "tool", "name": name, "content": f"Unknown tool: {name}"})

    return intent(text, model=model, context=context)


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
