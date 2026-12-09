#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run every Lab 12 host-side check that does not need QEMU.

    python3 scripts/tests/run_all_checks.py

Covers:
  1. driver self-test        (serial parser, validator, tamper detection)
  2. analysis self-test      (percentiles, drift model, tables, figures)
  3. protocol conformance    (Guest C format strings ⇄ host parsers)
  4. mock end-to-end         (driver → CSV → analysis, on a synthetic Guest)

Nothing is written under data/ or figures/; the mock run uses a temp directory.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable


def run(label: str, argv: list[str], cwd: Path = ROOT, env: dict | None = None) -> bool:
    print(f"\n=== {label} ===", flush=True)
    proc = subprocess.run(argv, cwd=str(cwd), text=True,
                          encoding="utf-8", errors="replace", env=env)
    ok = proc.returncode == 0
    print(f"--- {'PASS' if ok else 'FAIL'}: {label}", flush=True)
    return ok


def main() -> int:
    results: list[tuple[str, bool]] = []

    results.append(("driver self-test",
                    run("driver self-test", [PY, "scripts/run_lab12_tests.py", "--self-test"])))
    results.append(("analysis self-test",
                    run("analysis self-test", [PY, "scripts/analyze_lab12.py", "--self-test"])))
    results.append(("protocol conformance",
                    run("protocol conformance",
                        [PY, "scripts/tests/check_protocol_conformance.py"])))

    tmp = Path(tempfile.mkdtemp(prefix="lab12_e2e_"))
    try:
        mock = ROOT / "scripts" / "tests" / "mock_guest.py"
        ok = run(
            "mock end-to-end (driver)",
            [PY, "scripts/run_lab12_tests.py",
             "--stage", "all", "--count", "320", "--stress-rounds", "20",
             "--qemu-cmd", json.dumps([PY, str(mock)]),
             "--out", str(tmp), "--boot-timeout", "30"],
            cwd=ROOT,
        )
        results.append(("mock end-to-end (driver)", ok and (tmp / "csv").exists()))

        if ok:
            results.append((
                "mock end-to-end (analysis)",
                run("mock end-to-end (analysis)",
                    [PY, "scripts/analyze_lab12.py",
                     "--data", str(tmp), "--figures", str(tmp / "figures")]),
            ))

        # calibration gate must reject a load profile whose heavy body
        # overruns the 50 ms task, or a 4-hour run would be wasted
        calib_bad = run(
            "calibration gate (fault-injected)",
            [PY, "scripts/run_lab12_tests.py", "--stage", "calib", "--calib-count", "15",
             "--qemu-cmd", json.dumps([PY, str(mock)]),
             "--out", str(tmp / "calib_bad"), "--boot-timeout", "30"],
            cwd=ROOT, env={**os.environ, "LAB12_MOCK_HEAVY_EXEC": "6"},
        )
        results.append(("calibration gate rejects degenerate load", not calib_bad))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 60)
    for label, ok in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
    print("=" * 60)
    failed = [label for label, ok in results if not ok]
    print(f"{len(results) - len(failed)}/{len(results)} checks passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
