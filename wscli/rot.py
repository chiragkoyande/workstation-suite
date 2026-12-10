"""Rot Radar: unused functions, deps, env vars and orphaned feature flags."""
from __future__ import annotations

import ast
import json
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

from .util import DATA, clock

SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "env", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "dist", "build", "target", ".cache", ".next",
    ".nuxt", "coverage", ".tox", ".eggs", "vendor",
}

PY_DEPS_MAP = {
    "yaml": "PyYAML", "PIL": "Pillow", "cv2": "opencv-python", "bs4": "beautifulsoup4",
    "dotenv": "python-dotenv", "gi": "PyGObject", "sklearn": "scikit-learn",
    "dateutil": "python-dateutil", "requests": "requests", "jwt": "PyJWT",
}

JS_EXTS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
PY_EXTS = {".py"}
CODE_EXTS = PY_EXTS | JS_EXTS

ENV_RE = re.compile(
    r'(?:os\.environ(?:\.get)?\(\s*|os\.getenv\(\s*|process\.env\.|process\.env\[\s*)'
    r'["\']([A-Z][A-Z0-9_]{2,})["\']'
)
JS_ENV_RE = re.compile(r"process\.env\.([A-Z][A-Z0-9_]{2,})")
FLAG_RE = re.compile(r"^[A-Z0-9_]*(FEATURE|ENABLE|FLAG|TOGGLE|EXPERIMENT)[A-Z0-9_]*$")


def iter_files(root: Path, exts: set[str]):
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in exts:
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        try:
            if path.stat().st_size > 2_000_000:
                continue
        except OSError:
            continue
        yield path


def _rel(root: Path, path: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def analyze_python(root: Path, files: list[Path]) -> dict:
    defs: list[dict] = []
    refs: Counter[str] = Counter()
    imports: dict[str, set[str]] = defaultdict(set)
    all_top_imports: set[str] = set()

    for path in files:
        rel = _rel(root, path)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (SyntaxError, ValueError):
            continue
        is_test = "/tests/" in f"/{rel}" or Path(rel).name.startswith("test_")
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                refs[node.id] += 1
            elif isinstance(node, ast.Attribute):
                refs[node.attr] += 1
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name.startswith("__"):
                    continue
                if is_test:
                    continue
                defs.append({"name": node.name, "file": rel, "line": node.lineno,
                             "kind": type(node).__name__})
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    all_top_imports.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                all_top_imports.add(node.module.split(".")[0])

    def unused_defs():
        result = []
        for item in defs:
            if refs.get(item["name"], 0) == 0:
                result.append(item)
        return result

    return {
        "defs": defs,
        "unused_defs": unused_defs(),
        "imports": sorted(all_top_imports),
    }


def _declared_python_deps(root: Path) -> set[str]:
    declared: set[str] = set()
    pyproject = root / "pyproject.toml"
    if pyproject.exists():
        try:
            import tomllib
            data = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="replace"))
            project = data.get("project", {})
            for dep in project.get("dependencies", []) or []:
                declared.add(re.split(r"[<>=!~\[\s]", dep.strip())[0])
            for group in (project.get("optional-dependencies") or {}).values():
                for dep in group or []:
                    declared.add(re.split(r"[<>=!~\[\s]", dep.strip())[0])
        except (ValueError, OSError):
            pass
    for name in ("requirements.txt", "requirements-dev.txt", "requirements_dev.txt"):
        path = root / name
        if path.exists():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith(("#", "-")):
                    continue
                declared.add(re.split(r"[<>=!~\[\s;]", line)[0])
    return {d for d in declared if d}


def _js_defs_and_refs(root: Path, files: list[Path]) -> dict:
    def_re = re.compile(
        r"(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("
    )
    class_re = re.compile(r"(?:export\s+)?class\s+([A-Za-z_$][\w$]*)")
    arrow_re = re.compile(
        r"(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*"
        r"(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
    )
    defs: list[dict] = []
    refs: Counter[str] = Counter()
    imports: set[str] = set()

    for path in files:
        rel = _rel(root, path)
        text = path.read_text(encoding="utf-8", errors="replace")
        for regex in (def_re, class_re, arrow_re):
            for m in regex.finditer(text):
                name = m.group(1)
                if name.startswith("_"):
                    continue
                exported = "export " in text[max(0, m.start() - 24):m.start()]
                defs.append({"name": name, "file": rel,
                             "line": text[:m.start()].count("\n") + 1,
                             "kind": "js", "exported": exported})
        for m in re.finditer(r"[A-Za-z_$][\w$]*", text):
            refs[m.group(0)] += 1
        for m in re.finditer(r"""(?:from\s+|require\()\s*['"]([^'"]+)['"]""", text):
            spec = m.group(1)
            imports.add(spec)

    packages = set()
    for spec in imports:
        if spec.startswith((".", "/")):
            continue
        parts = spec.split("/")
        packages.add("/".join(parts[:2]) if spec.startswith("@") else parts[0])

    unused = [d for d in defs if refs.get(d["name"], 0) <= 1 and not d.get("exported")]
    return {"unused_defs": unused, "imports": packages}


def _declared_js_deps(root: Path) -> set[str]:
    path = root / "package.json"
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        return set()
    deps = set()
    for key in ("dependencies", "devDependencies", "peerDependencies"):
        deps.update((data.get(key) or {}).keys())
    return deps


def env_vars(root: Path) -> dict:
    used: Counter[str] = Counter()
    defined: dict[str, str] = {}
    for path in iter_files(root, CODE_EXTS):
        text = path.read_text(encoding="utf-8", errors="replace")
        for m in ENV_RE.finditer(text):
            used[m.group(1)] += 1
        for m in JS_ENV_RE.finditer(text):
            used[m.group(1)] += 1
    for path in list(root.glob(".env*")) + list(root.glob("*/env.example")) + list(root.glob("*.env.example")):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key = line.split("=", 1)[0].strip()
            if re.match(r"^[A-Z][A-Z0-9_]+$", key):
                defined[key] = str(path.relative_to(root))
    unused_defined = sorted(k for k in defined if used.get(k, 0) == 0)
    flags = sorted(k for k in used if FLAG_RE.match(k) and used[k] == 1)
    return {
        "used": dict(used),
        "defined": defined,
        "unused_defined": unused_defined,
        "orphan_flags": flags,
    }


def analyze(root: Path) -> dict:
    root = root.resolve()
    py_files = list(iter_files(root, PY_EXTS))
    js_files = list(iter_files(root, JS_EXTS))
    py = analyze_python(root, py_files) if py_files else {"unused_defs": [], "imports": []}
    js = _js_defs_and_refs(root, js_files) if js_files else {"unused_defs": [], "imports": set()}

    py_declared = _declared_python_deps(root)
    py_used = set(py["imports"])
    py_unused = sorted(
        d for d in py_declared
        if d.lower().replace("_", "-") not in
        {PY_DEPS_MAP.get(u, u).lower().replace("_", "-") for u in py_used}
        and d not in py_used
    )

    js_declared = _declared_js_deps(root)
    js_unused = sorted(js_declared - js["imports"])

    env = env_vars(root)
    result = {
        "root": str(root),
        "ts": time.time(),
        "python_files": len(py_files),
        "js_files": len(js_files),
        "unused_python": py["unused_defs"],
        "unused_js": js["unused_defs"],
        "unused_python_deps": py_unused,
        "unused_js_deps": js_unused,
        "env_unused": env["unused_defined"],
        "orphan_flags": env["orphan_flags"],
    }
    return result


def _write_report(result: dict) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = DATA / "reports" / f"rot-{stamp}.md"
    lines = [f"# Rot Radar — {result['root']}", "",
             f"scanned {result['python_files']} python / {result['js_files']} js files", ""]
    sections = [
        ("Unused Python functions/classes", result["unused_python"]),
        ("Unused JS/TS functions/classes", result["unused_js"]),
    ]
    for title, items in sections:
        lines.append(f"## {title} ({len(items)})")
        for item in items[:200]:
            lines.append(f'- `{item["file"]}:{item["line"]}` {item["name"]}')
        lines.append("")
    for title, key in (("Unused Python deps", "unused_python_deps"),
                       ("Unused JS deps", "unused_js_deps"),
                       ("Unused .env keys", "env_unused"),
                       ("Orphaned feature flags", "orphan_flags")):
        lines.append(f"## {title} ({len(result[key])})")
        for item in result[key]:
            lines.append(f"- `{item}`")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def run_scan(root: Path, full: bool = False, save: bool = True) -> dict:
    result = analyze(root)
    print(f"Rot Radar — {result['root']}")
    print(f"  unused python defs: {len(result['unused_python'])}")
    print(f"  unused js defs:     {len(result['unused_js'])}")
    print(f"  unused py deps:     {len(result['unused_python_deps'])}: "
          f'{", ".join(result["unused_python_deps"][:12]) or "—"}')
    print(f"  unused js deps:     {len(result['unused_js_deps'])}: "
          f'{", ".join(result["unused_js_deps"][:12]) or "—"}')
    print(f"  unused env keys:    {len(result['env_unused'])}: "
          f'{", ".join(result["env_unused"][:12]) or "—"}')
    print(f"  orphan flags:       {len(result['orphan_flags'])}: "
          f'{", ".join(result["orphan_flags"][:12]) or "—"}')
    if full:
        for item in result["unused_python"] + result["unused_js"]:
            print(f'  dead: {item["file"]}:{item["line"]} {item["name"]}')
    if save:
        path = _write_report(result)
        print(f"report: {path}")
    return result


def cmd(args) -> int:
    root = Path(getattr(args, "path", "") or Path.cwd()).resolve()
    if not root.exists():
        print(f"path not found: {root}")
        return 1
    if getattr(args, "json", False):
        print(json.dumps(analyze(root), indent=2))
        return 0
    run_scan(root, getattr(args, "full", False))
    return 0


def build_parser(sub):
    p = sub.add_parser("rot", help="find dead code, unused deps/env vars, orphan flags")
    p.add_argument("--path", default="")
    p.add_argument("--full", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd)
    return p
