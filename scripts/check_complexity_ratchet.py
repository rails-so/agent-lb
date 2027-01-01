#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

from lint import _changed_files, _find_ruff, _venv_roots

ROOT = Path(__file__).resolve().parents[1]
BASELINE_REL = "scripts/check/complexity-ratchet.json"
BASELINE_PATH = ROOT / BASELINE_REL
OXLINT_CONFIG = ROOT / "scripts" / "check" / "complexity-oxlint.json"
PYTHON_ROOTS = ("app", "clients", "config", "scripts")
TS_ROOT = "frontend/src"
RUFF_RULES = "C901,PLR1702,PLR0912,PLR0913,PLR0915,ANN401,FBT,PGH003"
Baseline = dict[str, dict[str, int]]
Row = tuple[str, str, int, str]


def _find_oxlint() -> str | None:
    paths = [r / "frontend" / "node_modules" / ".bin" / "oxlint" for r in _venv_roots()]
    return next((str(p) for p in paths if p.is_file() and os.access(p, os.X_OK)), shutil.which("oxlint"))


def _git_json(spec: str) -> Baseline | None:
    res = subprocess.run(["git", "-C", str(ROOT), "show", spec], capture_output=True, text=True, check=False)
    return json.loads(res.stdout) if res.returncode == 0 else None


def _load_baselines(mode: str, base: str) -> tuple[Baseline, Baseline | None]:
    disk: Baseline = json.loads(BASELINE_PATH.read_text("utf-8")) if BASELINE_PATH.is_file() else {}
    if mode == "staged":
        staged = _git_json(f":{BASELINE_REL}")
        return (disk if staged is None else staged), _git_json(f"HEAD:{BASELINE_REL}")
    prior = _git_json(f"{base}:{BASELINE_REL}")
    return disk, (_git_json(f"HEAD:{BASELINE_REL}") if prior is None else prior)


def _check_monotonic(current: Baseline, prior: Baseline | None) -> tuple[list[str], set[str]]:
    if prior is None:
        return [], set()
    errors, lowered = [], set()
    for path in sorted(set(current) | set(prior)):
        cur_r, old_r = current.get(path, {}), prior.get(path, {})
        for rule in sorted(set(cur_r) | set(old_r)):
            old_n, new_n = old_r.get(rule, 0), cur_r.get(rule, 0)
            if new_n > old_n:
                errors.append(f"{path} [{rule}]: ratchet ceiling raised ({old_n} -> {new_n})")
            elif new_n < old_n:
                lowered.add(path)
    return errors, lowered


def _run_json(cmd: list[str], empty: str) -> str:
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    if res.returncode not in (0, 1):
        raise RuntimeError(res.stderr.strip() or f"{cmd[0]} failed (exit {res.returncode})")
    return res.stdout or empty


def _scan(py_targets: list[str], ts_targets: list[str]) -> list[Row]:
    rows: list[Row] = []
    if py_targets:
        cmd = [*_find_ruff(), "check", "--preview", "--no-fix", "--output-format", "json", "--select", RUFF_RULES, *py_targets]
        for d in json.loads(_run_json(cmd, "[]")):
            if code := d.get("code"):
                rows.append((Path(d["filename"]).resolve().relative_to(ROOT).as_posix(), code, int(d["location"]["row"]), str(d["message"])))
    if (oxlint := _find_oxlint()) and ts_targets and OXLINT_CONFIG.is_file():
        for d in json.loads(_run_json([oxlint, "-c", str(OXLINT_CONFIG), "-f", "json", *ts_targets], "{}")).get("diagnostics", []):
            if code := d.get("code"):
                raw = Path(d["filename"])
                rel = (raw.resolve().relative_to(ROOT) if raw.is_absolute() else raw).as_posix()
                rows.append((rel, code, int(d["labels"][0]["span"]["line"]) if d.get("labels") else 0, str(d["message"])))
    return rows


def _targets(mode: str, base: str, extra: set[str]) -> tuple[list[str], list[str]]:
    if mode == "all":
        return [r for r in PYTHON_ROOTS if (ROOT / r).exists()], ([TS_ROOT] if (ROOT / TS_ROOT).exists() else [])
    paths = set(_changed_files(mode, base)) | extra
    py = sorted(p for p in paths if p.endswith(".py") and p.split("/", 1)[0] in PYTHON_ROOTS and (ROOT / p).is_file())
    ts = sorted(p for p in paths if p.startswith(f"{TS_ROOT}/") and p.endswith((".ts", ".tsx")) and (ROOT / p).is_file())
    return py, ts


def _compare(rows: list[Row], current: Baseline) -> list[str]:
    counts, samples = defaultdict(Counter), defaultdict(list)
    for rel, code, line, msg in rows:
        counts[rel][code] += 1
        if len(samples[(rel, code)]) < 3:
            samples[(rel, code)].append(f"L{line}:{msg}")
    return [
        f"{p} [{r}]: {n} > {current.get(p, {}).get(r, 0)} ({'; '.join(samples[(p, r)])})"
        for p, rc in sorted(counts.items()) for r, n in sorted(rc.items()) if n > current.get(p, {}).get(r, 0)
    ]


def _tighten() -> int:
    py_roots, ts_roots = _targets("all", "origin/main", set())
    existing: Baseline | None = json.loads(BASELINE_PATH.read_text("utf-8")) if BASELINE_PATH.is_file() else None
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for rel, code, _, _ in _scan(py_roots, ts_roots):
        counts[rel][code] += 1
    out: Baseline = {}
    keep_ts = _find_oxlint() is None and existing is not None
    for p in sorted(set(counts) | (set(existing) if existing else set())):
        if keep_ts and existing and p.startswith(f"{TS_ROOT}/") and p in existing:
            out[p] = existing[p]
            continue
        cur, old = counts.get(p, {}), (counts.get(p, {}) if existing is None else existing.get(p, {}))
        if kept := {r: min(old.get(r, 0), cur.get(r, 0)) for r in sorted(cur) if min(old.get(r, 0), cur.get(r, 0)) > 0}:
            out[p] = kept
    BASELINE_PATH.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"complexity-ratchet: wrote {sum(sum(v.values()) for v in out.values())} violation(s) across {len(out)} file(s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Enforce per-file complexity and typing ratchets.")
    group = parser.add_mutually_exclusive_group()
    for flag in ("--changed", "--staged", "--all", "--tighten"):
        group.add_argument(flag, action="store_true")
    parser.add_argument("--base", default="origin/main")
    args = parser.parse_args(argv)
    if args.tighten:
        return _tighten()
    mode = "staged" if args.staged else "all" if args.all else "changed"
    current, prior = _load_baselines(mode, args.base)
    errors, lowered = _check_monotonic(current, prior)
    py_targets, ts_targets = _targets(mode, args.base, lowered)
    errors.extend(_compare(_scan(py_targets, ts_targets), current))
    for line in errors:
        print(f"complexity-ratchet: {line}", file=sys.stderr)
    print(f"complexity-ratchet: checked {len(py_targets)} py + {len(ts_targets)} ts target(s), {len(errors)} violation(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
