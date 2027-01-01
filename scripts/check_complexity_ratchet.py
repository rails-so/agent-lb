#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.lint import _changed_files, _find_oxlint, _find_python, _find_ruff

BASELINE_REL = "scripts/check/complexity-ratchet.json"
BASELINE_PATH = ROOT / BASELINE_REL
OXLINT_CONFIG = ROOT / "scripts" / "check" / "complexity-oxlint.json"
PYTHON_ROOTS = ("app", "clients", "config", "scripts")
TS_ROOT = "frontend/src"
FRONTEND_DIR = ROOT / "frontend"
PYREFLY_SPEC = "pyrefly@1.5.3"
RUFF_RULES = "C901,PLR1702,PLR0912,PLR0913,PLR0915,PLR0916,PLR0917,ANN401,FBT,BLE001,SIM105"
RUFF_ARGS = ("check", "--preview", "--no-fix", "--output-format=json", f"--select={RUFF_RULES}")
PYREFLY_ARGS = ("check", "--output-format=json", "--python-platform=linux", "--python-interpreter-path")
SUPPRESSION = re.compile(
    r"#\s*(?:type|pyrefly|pyright|ty):\s*ignore|#\s*noqa|no_type[_]check"
    r"|(?:eslint|oxlint)-disable|@ts-(?:ignore|expect-error|nocheck)",
    re.IGNORECASE,
)
Baseline = dict[str, dict[str, int]]
Row = tuple[str, str, int, str]
_EMPTY: dict[str, int] = {}


def _find_pyrefly() -> list[str]:
    if uvx := shutil.which("uvx"):
        return [uvx, PYREFLY_SPEC]
    if uv := shutil.which("uv"):
        return [uv, "tool", "run", PYREFLY_SPEC]
    raise RuntimeError(f"uvx/uv not found to run {PYREFLY_SPEC}")


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout


def _baseline_at(ref: str) -> Baseline | None:
    return json.loads(_git("show", f"{ref}:{BASELINE_REL}")) if _git("ls-tree", ref, BASELINE_REL) else None


def _load_baselines(mode: str, base: str) -> tuple[Baseline, Baseline | None]:
    if mode == "staged":
        return json.loads(_git("show", f":{BASELINE_REL}")), _baseline_at("HEAD")
    return json.loads(BASELINE_PATH.read_text("utf-8")), _baseline_at(base) or _baseline_at("HEAD")


def _family(rule: str) -> str:
    return rule.split(":", 1)[0]


def _families(baseline: Baseline) -> set[str]:
    return {_family(rule) for rules in baseline.values() for rule in rules}


def _check_monotonic(current: Baseline, prior: Baseline | None) -> tuple[list[str], set[str]]:
    if prior is None:
        return [], set()
    known = _families(prior)
    errors: list[str] = []
    lowered: set[str] = set()
    for path in sorted(set(current) | set(prior)):
        cur_r, old_r = current.get(path, _EMPTY), prior.get(path, _EMPTY)
        for rule in sorted(set(cur_r) | set(old_r)):
            old_n, new_n = old_r.get(rule, 0), cur_r.get(rule, 0)
            if new_n > old_n and _family(rule) in known:
                errors.append(f"{path} [{rule}]: ratchet ceiling raised ({old_n} -> {new_n})")
            elif new_n < old_n:
                lowered.add(path)
    return errors, lowered


def _run_json(cmd: list[str], *, cwd: Path = ROOT) -> str:
    res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    if res.returncode not in (0, 1) or not res.stdout.lstrip().startswith(("{", "[")):
        raise RuntimeError(res.stderr.strip() or res.stdout.strip() or f"{cmd[0]} failed (exit {res.returncode})")
    return res.stdout


def _rel(raw: str, base: Path = ROOT) -> str:
    p = Path(raw)
    return (p.resolve() if p.is_absolute() else (base / p).resolve()).relative_to(ROOT).as_posix()


def _scan_ruff(targets: list[str]) -> list[Row]:
    cmd = [*_find_ruff(), *RUFF_ARGS, *targets]
    return [
        (_rel(d["filename"]), code, int(d["location"]["row"]), str(d["message"]))
        for d in json.loads(_run_json(cmd))
        if (code := d.get("code"))
    ]


def _scan_pyrefly(targets: list[str]) -> list[Row]:
    cmd = [*_find_pyrefly(), *PYREFLY_ARGS, _find_python(), *targets]
    selected = {p for p in targets if p.endswith(".py")}
    return [
        (rel, f"pyrefly:{name}", int(d.get("line", 0)), str(d.get("concise_description") or ""))
        for d in json.loads(_run_json(cmd)).get("errors", [])
        if (name := d.get("name"))
        and (raw := d.get("path"))
        and (rel := _rel(raw)).split("/", 1)[0] in PYTHON_ROOTS
        and (not selected or rel in selected)
    ]


def _scan_oxlint(targets: list[str]) -> list[Row]:
    if not OXLINT_CONFIG.is_file():
        raise RuntimeError(f"missing oxlint config: {OXLINT_CONFIG}")
    rel_targets = [Path(t).relative_to("frontend").as_posix() for t in targets]
    cmd = [_find_oxlint(), "--type-aware", "-c", str(OXLINT_CONFIG), "-f", "json", *rel_targets]
    return [
        (
            _rel(d["filename"], FRONTEND_DIR),
            code,
            int(d["labels"][0]["span"]["line"]) if d.get("labels") else 0,
            str(d["message"]),
        )
        for d in json.loads(_run_json(cmd, cwd=FRONTEND_DIR)).get("diagnostics", [])
        if (code := d.get("code"))
    ]


def _scan_suppressions(targets: list[str]) -> list[Row]:
    files = (f for t in targets for f in ([ROOT / t] if (ROOT / t).is_file() else (ROOT / t).rglob("*.[pt][ys]*")))
    return [
        (path.relative_to(ROOT).as_posix(), "suppression", number, line.strip())
        for path in files
        if path.suffix in {".py", ".ts", ".tsx"}
        for number, line in enumerate(path.read_text("utf-8").splitlines(), 1)
        if SUPPRESSION.search(line)
    ]


def _scan(py_targets: list[str], ts_targets: list[str]) -> list[Row]:
    tasks: list[tuple[Callable[[list[str]], list[Row]], list[str]]] = [
        *([(_scan_ruff, py_targets), (_scan_pyrefly, py_targets)] if py_targets else []),
        *([(_scan_oxlint, ts_targets)] if ts_targets else []),
        *([(_scan_suppressions, [*py_targets, *ts_targets])] if py_targets or ts_targets else []),
    ]
    if not tasks:
        return []
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        return [row for future in [pool.submit(fn, t) for fn, t in tasks] for row in future.result()]


def _targets(mode: str, base: str, extra: set[str], only: str) -> tuple[list[str], list[str]]:
    if mode == "all":
        py = [r for r in PYTHON_ROOTS if (ROOT / r).exists()]
        ts = [TS_ROOT] if (ROOT / TS_ROOT).exists() else []
    else:
        files = [p for p in sorted(set(_changed_files(mode, base)) | extra) if (ROOT / p).is_file()]
        py = [p for p in files if p.endswith(".py") and p.split("/", 1)[0] in PYTHON_ROOTS]
        ts = [p for p in files if p.startswith(f"{TS_ROOT}/") and p.endswith((".ts", ".tsx"))]
    return (py if only != "ts" else []), (ts if only != "python" else [])


def _compare(rows: list[Row], current: Baseline) -> list[str]:
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    samples: dict[tuple[str, str], list[str]] = defaultdict(list)
    for rel, code, line, msg in rows:
        counts[rel][code] += 1
        if len(samples[(rel, code)]) < 3:
            samples[(rel, code)].append(f"L{line}:{msg}")
    return [
        f"{p} [{r}]: {n} > {current.get(p, _EMPTY).get(r, 0)} ({'; '.join(samples[(p, r)])})"
        for p, rc in sorted(counts.items())
        for r, n in sorted(rc.items())
        if n > current.get(p, _EMPTY).get(r, 0)
    ]


def _tighten() -> int:
    py_roots, ts_roots = _targets("all", "origin/main", set(), "all")
    existing: Baseline | None = json.loads(BASELINE_PATH.read_text("utf-8")) if BASELINE_PATH.is_file() else None
    known = _families(existing or {})
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for rel, code, _, _ in _scan(py_roots, ts_roots):
        counts[rel][code] += 1
    out: Baseline = {}
    for p in sorted(counts):
        cur, old = counts[p], (existing.get(p, _EMPTY) if existing is not None else counts[p])
        if kept := {
            r: n for r in sorted(cur) if (n := cur[r] if _family(r) not in known else min(old.get(r, 0), cur[r]))
        }:
            out[p] = kept
    BASELINE_PATH.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    total = sum(sum(v.values()) for v in out.values())
    print(f"complexity-ratchet: wrote {total} violation(s) across {len(out)} file(s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enforce per-file complexity and typing ratchets.")
    group = parser.add_mutually_exclusive_group()
    for flag in ("--changed", "--staged", "--all", "--tighten"):
        group.add_argument(flag, action="store_true")
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--only", choices=("all", "python", "ts"), default="all")
    args = parser.parse_args(argv)
    if args.tighten:
        return _tighten()
    mode = "staged" if args.staged else "all" if args.all else "changed"
    current, prior = _load_baselines(mode, args.base)
    errors, lowered = _check_monotonic(current, prior)
    py_targets, ts_targets = _targets(mode, args.base, lowered, args.only)
    errors.extend(_compare(_scan(py_targets, ts_targets), current))
    for line in errors:
        print(f"complexity-ratchet: {line}", file=sys.stderr)
    print(f"complexity-ratchet: checked {len(py_targets)} py + {len(ts_targets)} ts, {len(errors)} violation(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
