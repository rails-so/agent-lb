#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import json
import os
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.lint import _changed_files, _find_python, _find_ruff, _venv_roots

BASELINE_REL = "scripts/check/complexity-ratchet.json"
BASELINE_PATH = ROOT / BASELINE_REL
OXLINT_CONFIG_REL = "scripts/check/complexity-oxlint.json"
OXLINT_CONFIG = ROOT / OXLINT_CONFIG_REL
SCRIPT_REL = "scripts/check_complexity_ratchet.py"
PYTHON_ROOTS = ("app", "clients", "config", "scripts")
TS_ROOT = "frontend/src"
FRONTEND_DIR = ROOT / "frontend"
RUFF_RULES = (
    "C901,PLR1702,PLR0912,PLR0913,PLR0915,PLR0916,PLR0917,"
    "PLR0124,PLR0133,PLR0206,PLR1704,PLR1711,PLR1714,PLR1716,PLR1722,PLR1733,PLR1736,PLR5501,"
    "ANN401,FBT,PGH003,"
    "BLE001,SIM105,TRY002,TRY201,TRY203,TRY401,"
    "RET501,RET502,RET503,RET505,RET506,RET507,RET508,"
    "PIE,"
    "C400,C401,C402,C403,C404,C405,C406,C409,C410,C411,C413,C414,C415,C416,C417,C418,C419,C420,"
    "UP006,UP007,UP012,UP017,UP022,UP033,UP034,UP035,UP040,UP041,UP042,UP043,UP045,UP046,UP047"
)
Baseline = dict[str, dict[str, int]]
Row = tuple[str, str, int, str]


def _find_oxlint() -> str | None:
    paths = [r / "frontend" / "node_modules" / ".bin" / "oxlint" for r in _venv_roots()]
    return next((str(p) for p in paths if p.is_file() and os.access(p, os.X_OK)), shutil.which("oxlint"))


def _find_pyrefly() -> str | None:
    paths = [r / ".venv" / "bin" / "pyrefly" for r in _venv_roots()]
    return next((str(p) for p in paths if p.is_file() and os.access(p, os.X_OK)), shutil.which("pyrefly"))


def _git_text(spec: str) -> str | None:
    res = subprocess.run(["git", "-C", str(ROOT), "show", spec], capture_output=True, text=True, check=False)
    return res.stdout if res.returncode == 0 else None


def _git_json(spec: str) -> Baseline | None:
    text = _git_text(spec)
    return json.loads(text) if text is not None else None


def _git_tracked_files(ref: str) -> set[str]:
    res = subprocess.run(
        ["git", "-C", str(ROOT), "ls-tree", "-r", "--name-only", ref],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return set()
    return {line.strip() for line in res.stdout.splitlines() if line.strip()}


def _load_baselines(mode: str, base: str) -> tuple[Baseline, Baseline | None, str | None]:
    disk: Baseline = json.loads(BASELINE_PATH.read_text("utf-8")) if BASELINE_PATH.is_file() else {}
    if mode == "staged":
        staged = _git_json(f":{BASELINE_REL}")
        prior = _git_json(f"HEAD:{BASELINE_REL}")
        return (disk if staged is None else staged), prior, ("HEAD" if prior is not None else None)
    prior = _git_json(f"{base}:{BASELINE_REL}")
    if prior is not None:
        return disk, prior, base
    head = _git_json(f"HEAD:{BASELINE_REL}")
    return disk, head, ("HEAD" if head is not None else None)


def _extract_ruff_rules(script_src: str) -> set[str]:
    tree = ast.parse(script_src)
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            if any(isinstance(t, ast.Name) and t.id == "RUFF_RULES" for t in node.targets):
                return {code.strip() for code in node.value.value.split(",") if code.strip()}
    return set()


def _prior_rule_universe(ref: str | None, prior: Baseline) -> tuple[set[str], set[str], bool]:
    exact_rules: set[str] = {rule for rules in prior.values() for rule in rules}
    ruff_prefixes: set[str] = set()
    has_pyrefly = False
    if ref is None:
        return exact_rules, ruff_prefixes, has_pyrefly
    if script_src := _git_text(f"{ref}:{SCRIPT_REL}"):
        ruff_prefixes.update(_extract_ruff_rules(script_src))
        has_pyrefly = '"pyrefly:"' in script_src or 'f"pyrefly:' in script_src
    if oxlint_src := _git_text(f"{ref}:{OXLINT_CONFIG_REL}"):
        cfg = json.loads(oxlint_src)
        for key in cfg.get("rules", {}):
            if "/" in key:
                plugin, name = key.split("/", 1)
                exact_rules.add(f"{plugin}({name})")
            else:
                exact_rules.add(key)
    return exact_rules, ruff_prefixes, has_pyrefly


def _is_known_rule(rule: str, exact_rules: set[str], ruff_prefixes: set[str], *, has_pyrefly: bool) -> bool:
    if rule in exact_rules:
        return True
    if rule.startswith("pyrefly:"):
        return has_pyrefly
    return any(rule.startswith(prefix) for prefix in ruff_prefixes)


def _check_monotonic(current: Baseline, prior: Baseline | None, prior_ref: str | None) -> tuple[list[str], set[str]]:
    if prior is None:
        return [], set()
    exact_rules, ruff_prefixes, has_pyrefly = _prior_rule_universe(prior_ref, prior)
    prior_files: set[str] | None = None
    errors: list[str] = []
    lowered: set[str] = set()
    pairs = (
        (path, rule, prior.get(path, {}).get(rule, 0), current.get(path, {}).get(rule, 0))
        for path in sorted(set(current) | set(prior))
        for rule in sorted(set(current.get(path, {})) | set(prior.get(path, {})))
    )
    for path, rule, old_n, new_n in pairs:
        if new_n < old_n:
            lowered.add(path)
            continue
        if new_n == old_n:
            continue
        known = _is_known_rule(rule, exact_rules, ruff_prefixes, has_pyrefly=has_pyrefly)
        if not known and prior_ref is not None:
            prior_files = _git_tracked_files(prior_ref) if prior_files is None else prior_files
            if path in prior_files:
                continue
        errors.append(f"{path} [{rule}]: ratchet ceiling raised ({old_n} -> {new_n})")
    return errors, lowered


def _run_json(cmd: list[str], empty: str, *, cwd: Path = ROOT, env: dict[str, str] | None = None) -> str:
    res = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, check=False)
    if res.returncode not in (0, 1):
        raise RuntimeError(res.stderr.strip() or f"{cmd[0]} failed (exit {res.returncode})")
    return res.stdout or empty


def _scan_ruff(py_targets: list[str]) -> list[Row]:
    if not py_targets:
        return []
    cmd = [
        *_find_ruff(),
        "check",
        "--preview",
        "--no-fix",
        "--output-format",
        "json",
        "--select",
        RUFF_RULES,
        *py_targets,
    ]
    rows: list[Row] = []
    for d in json.loads(_run_json(cmd, "[]")):
        if code := d.get("code"):
            rel = Path(d["filename"]).resolve().relative_to(ROOT).as_posix()
            rows.append((rel, code, int(d["location"]["row"]), str(d["message"])))
    return rows


def _in_targets(rel: str, targets: list[str]) -> bool:
    return any(rel == t or rel.startswith(f"{t}/") for t in targets)


def _scan_pyrefly(py_targets: list[str], *, require: bool) -> list[Row]:
    if not py_targets:
        return []
    pyrefly = _find_pyrefly()
    if pyrefly is None:
        if require:
            raise RuntimeError("pyrefly not found (expected .venv/bin/pyrefly or pyrefly on PATH)")
        return []
    cmd = [
        pyrefly,
        "check",
        "--python-interpreter-path",
        _find_python(),
        "--output-format",
        "json",
        "--summary=none",
        *py_targets,
    ]
    rows: list[Row] = []
    for err in json.loads(_run_json(cmd, "{}")).get("errors", []):
        if name := err.get("name"):
            raw = Path(err["path"])
            rel = (raw.resolve().relative_to(ROOT) if raw.is_absolute() else raw).as_posix()
            if _in_targets(rel, py_targets):
                msg = str(err.get("concise_description") or err.get("description") or "")
                rows.append((rel, f"pyrefly:{name}", int(err.get("line", 0)), msg))
    return rows


def _scan_oxlint(ts_targets: list[str], *, require: bool) -> list[Row]:
    if not ts_targets or not OXLINT_CONFIG.is_file():
        return []
    oxlint = _find_oxlint()
    if oxlint is None:
        if require:
            raise RuntimeError("oxlint not found (expected frontend/node_modules/.bin/oxlint or oxlint on PATH)")
        return []
    rel_targets = [Path(t).relative_to("frontend").as_posix() if t.startswith("frontend/") else t for t in ts_targets]
    env = dict(os.environ)
    bin_dir = str(Path(oxlint).parent)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    cmd = [oxlint, "--type-aware", "-c", str(OXLINT_CONFIG), "-f", "json", *rel_targets]
    rows: list[Row] = []
    for d in json.loads(_run_json(cmd, "{}", cwd=FRONTEND_DIR, env=env)).get("diagnostics", []):
        if code := d.get("code"):
            raw = Path(d["filename"])
            resolved = raw.resolve() if raw.is_absolute() else (FRONTEND_DIR / raw).resolve()
            rel = resolved.relative_to(ROOT).as_posix()
            if _in_targets(rel, ts_targets):
                line = int(d["labels"][0]["span"]["line"]) if d.get("labels") else 0
                rows.append((rel, code, line, str(d["message"])))
    return rows


def _scan(py_targets: list[str], ts_targets: list[str], *, only: str) -> list[Row]:
    run_py = only in ("all", "python") and bool(py_targets)
    run_ts = only in ("all", "ts") and bool(ts_targets)
    rows: list[Row] = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = []
        if run_py:
            futures.append(pool.submit(_scan_ruff, py_targets))
            futures.append(pool.submit(_scan_pyrefly, py_targets, require=(only == "python")))
        if run_ts:
            futures.append(pool.submit(_scan_oxlint, ts_targets, require=(only == "ts")))
        for future in futures:
            rows.extend(future.result())
    return rows


def _targets(mode: str, base: str, extra: set[str], *, only: str) -> tuple[list[str], list[str]]:
    if mode == "all":
        py_roots = [r for r in PYTHON_ROOTS if (ROOT / r).exists() and any((ROOT / r).rglob("*.py"))]
        ts_roots = [TS_ROOT] if (ROOT / TS_ROOT).exists() else []
        return (py_roots if only != "ts" else []), (ts_roots if only != "python" else [])
    paths = set(_changed_files(mode, base)) | extra
    py = (
        sorted(p for p in paths if p.endswith(".py") and p.split("/", 1)[0] in PYTHON_ROOTS and (ROOT / p).is_file())
        if only != "ts"
        else []
    )
    ts = (
        sorted(p for p in paths if p.startswith(f"{TS_ROOT}/") and p.endswith((".ts", ".tsx")) and (ROOT / p).is_file())
        if only != "python"
        else []
    )
    return py, ts


def _compare(rows: list[Row], current: Baseline) -> list[str]:
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    samples: dict[tuple[str, str], list[str]] = defaultdict(list)
    for rel, code, line, msg in rows:
        counts[rel][code] += 1
        if len(samples[(rel, code)]) < 3:
            samples[(rel, code)].append(f"L{line}:{msg}")
    return [
        f"{p} [{r}]: {n} > {current.get(p, {}).get(r, 0)} ({'; '.join(samples[(p, r)])})"
        for p, rc in sorted(counts.items())
        for r, n in sorted(rc.items())
        if n > current.get(p, {}).get(r, 0)
    ]


def _tighten(*, init_new_rules: bool) -> int:
    py_roots, ts_roots = _targets("all", "origin/main", set(), only="all")
    existing: Baseline | None = json.loads(BASELINE_PATH.read_text("utf-8")) if BASELINE_PATH.is_file() else None
    existing_rules = {r for rc in existing.values() for r in rc} if existing else set()
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for rel, code, _, _ in _scan(py_roots, ts_roots, only="all"):
        counts[rel][code] += 1
    out: Baseline = {}
    keep_ts = _find_oxlint() is None and existing is not None
    for p in sorted(set(counts) | (set(existing) if existing else set())):
        if keep_ts and existing and p.startswith(f"{TS_ROOT}/") and p in existing:
            out[p] = existing[p]
            continue
        cur: Mapping[str, int] = counts.get(p) or {}
        old: Mapping[str, int] = cur if existing is None else existing.get(p, {})
        kept: dict[str, int] = {}
        for r in sorted(cur):
            limit = cur[r] if (init_new_rules and r not in existing_rules) else min(old.get(r, 0), cur[r])
            if limit > 0:
                kept[r] = limit
        if kept:
            out[p] = kept
    BASELINE_PATH.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        f"complexity-ratchet: wrote {sum(sum(v.values()) for v in out.values())} violation(s) across {len(out)} file(s)"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enforce per-file complexity and typing ratchets.")
    group = parser.add_mutually_exclusive_group()
    for flag in ("--changed", "--staged", "--all", "--tighten", "--baseline-only"):
        group.add_argument(flag, action="store_true")
    parser.add_argument("--init-new-rules", action="store_true")
    parser.add_argument("--only", choices=("all", "python", "ts"), default="all")
    parser.add_argument("--base", default="origin/main")
    args = parser.parse_args(argv)
    if args.tighten:
        return _tighten(init_new_rules=args.init_new_rules)
    mode = "staged" if args.staged else "all" if args.all else "changed"
    current, prior, prior_ref = _load_baselines(mode, args.base)
    errors, lowered = _check_monotonic(current, prior, prior_ref)
    if args.baseline_only:
        for line in errors:
            print(f"complexity-ratchet: {line}", file=sys.stderr)
        print(f"complexity-ratchet: baseline check, {len(errors)} violation(s)")
        return 1 if errors else 0
    py_targets, ts_targets = _targets(mode, args.base, lowered, only=args.only)
    errors.extend(_compare(_scan(py_targets, ts_targets, only=args.only), current))
    for line in errors:
        print(f"complexity-ratchet: {line}", file=sys.stderr)
    print(
        f"complexity-ratchet: checked {len(py_targets)} py + {len(ts_targets)} ts target(s), {len(errors)} violation(s)"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
