#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mock Guest for `run_lab12_tests.py` — a stand-in for QEMU.

It speaks the exact serial protocol of ``docs/protocol_spec.md`` so the host
driver and analyzer can be exercised end-to-end on a machine without
``qemu-system-riscv32`` (e.g. the Windows workstation). It is a *test fixture*,
not part of the deliverable and never used for reported data.

    python3 scripts/tests/mock_guest.py            # behaves like: QEMU -serial stdio

The host driver reaches it with:
    python3 scripts/run_lab12_tests.py --stage all \
        --qemu-cmd "python3 scripts/tests/mock_guest.py" --out /tmp/lab12_mock
"""

from __future__ import annotations

import os
import random
import sys

TICK_HZ = 100
TASKS = {1: (5, 4, "Peri50"), 2: (10, 5, "Peri100"), 3: (20, 6, "Peri200")}
BUILD_ID = "c0ffee12"


def out(s: str) -> None:
    sys.stdout.write(s + "\r\n")
    sys.stdout.flush()


def prompt() -> None:
    sys.stdout.write("OHOS # ")
    sys.stdout.flush()


def readline_blocking() -> str:
    """Read one CR-terminated command from a pipe, byte at a time.

    A text-mode ``for line in sys.stdin`` blocks until its buffer fills, which
    would deadlock on an interactive console; read raw bytes instead.
    """
    buf = bytearray()
    stdin = sys.stdin.buffer
    while True:
        b = stdin.read(1)
        if not b:
            return buf.decode("utf-8", "replace") if buf else ""
        if b in (b"\r", b"\n"):
            if buf:
                return buf.decode("utf-8", "replace")
            continue
        buf.extend(b)


def cmd_info() -> None:
    out(f"PERIODIC_INFO build_id={BUILD_ID} tick_hz=100 tick_ms=10 prio_dir=lower_is_higher")
    for tid, (p, prio, name) in sorted(TASKS.items()):
        out(f"PERIODIC_TASK task_id={tid} period_ms={p*10} period_ticks={p} prio={prio} name={name}")
    out("PERIODIC_INFO_END status=PASS")


def valid_id(value: str) -> bool:
    """Mirror PeriodicValidId() in course_periodic.c."""
    if not 1 <= len(value) <= 16:
        return False
    return all(c.isdigit() or c.isalpha() or c == "_" for c in value) and value.isascii()


def cmd_run(args: list[str]) -> None:
    if len(args) != 4:
        out("PERIODIC_ERROR stage=parse code=1 msg=bad_argc")
        return
    mode, load, count_s, run_id = args
    if mode not in ("rel", "abs") or load not in ("light", "heavy"):
        out("PERIODIC_ERROR stage=parse code=2 msg=bad_mode_or_load")
        return
    try:
        count = int(count_s)
    except ValueError:
        out("PERIODIC_ERROR stage=parse code=3 msg=bad_count")
        return
    if not 1 <= count <= 500:
        out("PERIODIC_ERROR stage=parse code=4 msg=count_out_of_range")
        return
    if not valid_id(run_id):
        out("PERIODIC_ERROR stage=parse code=5 msg=run_id")
        return

    base = 1000 + random.randint(0, 5000)
    out(f"PERIODIC_BEGIN run_id={run_id} mode={mode} load={load} count={count} "
        f"tick_hz=100 base_tick={base}")

    exec_lo, exec_hi = (0, 1) if load == "light" else (2, 3)
    # fault injection for testing the calibration gate: force a heavy body that
    # overruns the 50 ms task, which the driver must reject before a full run
    override = os.environ.get("LAB12_MOCK_HEAVY_EXEC") if load == "heavy" else None
    if override:
        exec_lo = exec_hi = int(override)
    # per-release jitter drawn once and shared across tasks so the three series
    # stay correlated, which is what a real single-core run looks like
    jitter = [max(0, int(round(random.gauss(0.35, 0.9)))) for _ in range(count + 2)]

    summaries = []
    for tid, (p, _prio, _name) in sorted(TASKS.items()):
        actual_prev = None
        exec_prev = 0
        lates = []
        overruns = 0
        final_drift = 0
        for k in range(1, count + 1):
            if mode == "abs":
                planned = base + k * p
            else:
                planned = base + p if k == 1 else actual_prev + exec_prev + p
            j = jitter[k] if load == "light" else jitter[k] + random.randint(0, 1)
            actual = planned + j
            if actual_prev is not None and actual < actual_prev:
                actual = actual_prev
            exec_t = random.randint(exec_lo, exec_hi)
            lat = actual - planned
            drift = actual - (base + k * p)
            out(f"PERIODIC_ROW,{tid},{p},{k},{planned},{actual},{exec_t},{lat},{drift},0")
            lates.append(lat)
            actual_prev = actual
            exec_prev = exec_t
            final_drift = drift
        summaries.append((tid, count, overruns, min(lates), max(lates), final_drift))
    for tid, n, ov, mn, mx, fd in summaries:
        out(f"PERIODIC_SUMMARY,{tid},{n},{ov},{mn},{mx},{fd}")
    out(f"PERIODIC_END run_id={run_id} tasks_active=0 status=PASS")


def cmd_stress(args: list[str]) -> None:
    if len(args) != 2:
        out("PERIODIC_ERROR stage=parse code=5 msg=bad_argc")
        return
    try:
        rounds = int(args[0])
    except ValueError:
        out("PERIODIC_ERROR stage=parse code=6 msg=bad_rounds")
        return
    run_id = args[1]
    if not 1 <= rounds <= 100:
        out("PERIODIC_ERROR stage=parse code=7 msg=rounds_out_of_range")
        return
    for r in range(1, rounds + 1):
        out(f"PERIODIC_STRESS_ROUND,{r},PASS,0")
    out(f"PERIODIC_STRESS_END run_id={run_id} rounds={rounds} leaked=0 status=PASS")


def cmd_task() -> None:
    out(" Task     Priority   State    Stack     WaterMark   Name")
    out(" -------- --------   -------  --------  ----------  --------")
    out(" 0x0        0      Running    4096        512        ShellTaskEntry")
    out(" 0x1        6      Suspend    4096        128        IdleTask")
    out("Total task number: 2")


def cmd_baseline() -> None:
    out("[BASELINE] START N=10")
    out("[BASELINE] PASS math valid=3 invalid=3 file_read_write=OK")
    out("[BASELINE] PASS tasks A=10 B=10 ticks=50,100 tick_hz=100")
    out("[BASELINE] PASS queue ordered=20 sum=210 empty_timeout=OK full=OK")
    out("[BASELINE] PASS timer notifications=5+3 stopped_quiet=8ticks callback=queue_only")
    out("[BASELINE] PASS mutex workers=2 increments=100 final=200")
    out("[BASELINE] ALL PASS N=10")


def main() -> int:
    if sys.stdin is None:
        return 1
    out("")
    out("[course_periodic] mock guest build=" + BUILD_ID)
    prompt()
    while True:
        raw = readline_blocking()
        if not raw:
            break
        line = raw.strip()
        if not line:
            continue
        parts = line.split()
        cmd, args = parts[0], parts[1:]
        if cmd == "periodic_info":
            cmd_info()
        elif cmd == "periodic_run":
            cmd_run(args)
        elif cmd == "periodic_stress":
            cmd_stress(args)
        elif cmd == "baseline":
            cmd_baseline()
        elif cmd == "task":
            cmd_task()
        elif cmd in ("help", "free", "pwd", "ls"):
            out("mock: no-op")
        else:
            out(f"sh: command not found: {cmd}")
        prompt()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
