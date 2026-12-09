#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lab 12 host-side QEMU automated test driver (Phase 1B).

Drives a fresh QEMU instance per test case over the serial console, executes the
Guest ``course_periodic`` commands defined in ``docs/protocol_spec.md``, captures
the raw byte stream, and extracts a clean CSV per experiment combination.

Design constraints (see protocol_spec.md):
  * every CLI line is <= 48 bytes and terminated by a single CR (0x0D);
  * each test gets its OWN QEMU child process, which is the ONLY process this
    driver is allowed to terminate;
  * record buffers are dumped after the measurement window, so printing does
    not perturb the measured jitter;
  * nothing here trusts the Guest's derived columns: they are recomputed and
    cross-checked before a run can be marked PASS.

Usage (on the Linux build host):
    python3 scripts/run_lab12_tests.py --stage calib        # ~1 min: is the load right?
    python3 scripts/run_lab12_tests.py --stage all
    python3 scripts/run_lab12_tests.py --stage runs --count 320
    python3 scripts/run_lab12_tests.py --self-test          # no QEMU needed
    python3 scripts/run_lab12_tests.py --dry-run            # print argv only

Remote (from the Windows workstation, whole run delegated to the build host):
    python3 scripts/run_lab12_tests.py --ssh root@host --remote-dir /opt/kb/lab12
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Protocol constants (must match docs/protocol_spec.md §3)
# --------------------------------------------------------------------------- #

TICK_HZ = 100
TICK_MS = 10
MIN_RELEASES = 300
DEFAULT_COUNT = 320
DEFAULT_STRESS_ROUNDS = 20
DEFAULT_COLD_BOOTS = 3

# task_id -> (period_ticks, period_ms, prio, task name)
TASKS: Dict[int, Tuple[int, int, int, str]] = {
    1: (5, 50, 4, "Peri50"),
    2: (10, 100, 5, "Peri100"),
    3: (20, 200, 6, "Peri200"),
}
COMBOS: Tuple[Tuple[str, str], ...] = (
    ("rel", "light"),
    ("rel", "heavy"),
    ("abs", "light"),
    ("abs", "heavy"),
)
PROMPT = b"OHOS # "
MAX_CMD_BYTES = 48
CSV_HEADER = (
    "task_id,period_ticks,seq,planned_tick,actual_tick,"
    "exec_ticks,lateness_ticks,drift_ticks,overrun"
)

# --------------------------------------------------------------------------- #
# Line parsers
# --------------------------------------------------------------------------- #

RE_BEGIN = re.compile(
    r"^PERIODIC_BEGIN\s+run_id=(\S+)\s+mode=(\w+)\s+load=(\w+)\s+"
    r"count=(\d+)\s+tick_hz=(\d+)\s+base_tick=(\d+)\s*$"
)
RE_ROW = re.compile(
    r"^PERIODIC_ROW,\s*(-?\d+),\s*(-?\d+),\s*(-?\d+),\s*(-?\d+),\s*"
    r"(-?\d+),\s*(-?\d+),\s*(-?\d+),\s*(-?\d+),\s*(-?\d+)\s*$"
)
RE_SUMMARY = re.compile(
    r"^PERIODIC_SUMMARY,\s*(-?\d+),\s*(-?\d+),\s*(-?\d+),\s*"
    r"(-?\d+),\s*(-?\d+),\s*(-?\d+)\s*$"
)
RE_END = re.compile(r"^PERIODIC_END\s+run_id=(\S+)\s+tasks_active=(\d+)\s+status=(\w+)\s*$")
RE_ERROR = re.compile(r"^PERIODIC_ERROR\s+stage=(\S+)\s+code=(\S+)\s+msg=(\S+)\s*$")
RE_STRESS_ROUND = re.compile(r"^PERIODIC_STRESS_ROUND,\s*(-?\d+),\s*(\w+),\s*(-?\d+)\s*$")
RE_STRESS_END = re.compile(
    r"^PERIODIC_STRESS_END\s+run_id=(\S+)\s+rounds=(\d+)\s+leaked=(\d+)\s+status=(\w+)\s*$"
)
RE_INFO_HEAD = re.compile(
    r"^PERIODIC_INFO\s+build_id=([0-9a-fA-F]+)\s+tick_hz=(\d+)\s+"
    r"tick_ms=(\d+)\s+prio_dir=(\S+)\s*$"
)
RE_INFO_TASK = re.compile(
    r"^PERIODIC_TASK\s+task_id=(\d+)\s+period_ms=(\d+)\s+"
    r"period_ticks=(\d+)\s+prio=(\d+)\s+name=(\S+)\s*$"
)
RE_INFO_END = re.compile(r"^PERIODIC_INFO_END\s+status=(\w+)\s*$")


@dataclass
class Row:
    task_id: int
    period_ticks: int
    seq: int
    planned_tick: int
    actual_tick: int
    exec_ticks: int
    lateness_ticks: int
    drift_ticks: int
    overrun: int

    def as_csv(self) -> str:
        return (
            f"{self.task_id},{self.period_ticks},{self.seq},{self.planned_tick},"
            f"{self.actual_tick},{self.exec_ticks},{self.lateness_ticks},"
            f"{self.drift_ticks},{self.overrun}"
        )


@dataclass
class Summary:
    task_id: int
    count: int
    overruns: int
    min_late: int
    max_late: int
    final_drift: int


@dataclass
class PeriodicRun:
    begin: Optional[dict] = None
    rows: List[Row] = field(default_factory=list)
    summaries: List[Summary] = field(default_factory=list)
    end: Optional[dict] = None
    errors: List[dict] = field(default_factory=list)


@dataclass
class InfoReport:
    header: Optional[dict] = None
    tasks: List[dict] = field(default_factory=list)
    status: Optional[str] = None


PROMPT_TEXT = "OHOS # "


def split_lines(text: str) -> List[str]:
    """Normalise serial output into lines safe for anchored protocol regexes.

    The shell prompt carries no trailing newline, so the next thing written to
    the console lands on the same physical line as ``OHOS # ``. Strip that
    prefix wherever it appears so ``PERIODIC_*`` markers always start a line.
    """
    clean = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for raw in clean.split("\n"):
        line = raw.strip()
        while line.startswith(PROMPT_TEXT):
            line = line[len(PROMPT_TEXT):].lstrip()
        if line:
            lines.append(line)
    return lines


def parse_periodic(text: str) -> PeriodicRun:
    run = PeriodicRun()
    for line in split_lines(text):
        m = RE_ERROR.match(line)
        if m:
            run.errors.append({"stage": m.group(1), "code": m.group(2), "msg": m.group(3)})
            continue
        m = RE_BEGIN.match(line)
        if m:
            run.begin = {
                "run_id": m.group(1),
                "mode": m.group(2),
                "load": m.group(3),
                "count": int(m.group(4)),
                "tick_hz": int(m.group(5)),
                "base_tick": int(m.group(6)),
            }
            continue
        m = RE_ROW.match(line)
        if m:
            v = [int(x) for x in m.groups()]
            run.rows.append(
                Row(
                    task_id=v[0],
                    period_ticks=v[1],
                    seq=v[2],
                    planned_tick=v[3],
                    actual_tick=v[4],
                    exec_ticks=v[5],
                    lateness_ticks=v[6],
                    drift_ticks=v[7],
                    overrun=v[8],
                )
            )
            continue
        m = RE_SUMMARY.match(line)
        if m:
            v = [int(x) for x in m.groups()]
            run.summaries.append(Summary(*v))
            continue
        m = RE_END.match(line)
        if m:
            run.end = {
                "run_id": m.group(1),
                "tasks_active": int(m.group(2)),
                "status": m.group(3),
            }
    return run


def parse_info(text: str) -> InfoReport:
    rep = InfoReport()
    for line in split_lines(text):
        m = RE_INFO_HEAD.match(line)
        if m:
            rep.header = {
                "build_id": m.group(1).lower(),
                "tick_hz": int(m.group(2)),
                "tick_ms": int(m.group(3)),
                "prio_dir": m.group(4),
            }
            continue
        m = RE_INFO_TASK.match(line)
        if m:
            rep.tasks.append(
                {
                    "task_id": int(m.group(1)),
                    "period_ms": int(m.group(2)),
                    "period_ticks": int(m.group(3)),
                    "prio": int(m.group(4)),
                    "name": m.group(5),
                }
            )
            continue
        m = RE_INFO_END.match(line)
        if m:
            rep.status = m.group(1)
    return rep


def parse_stress(text: str) -> dict:
    rounds: List[dict] = []
    end: Optional[dict] = None
    for line in split_lines(text):
        m = RE_STRESS_ROUND.match(line)
        if m:
            rounds.append(
                {"round": int(m.group(1)), "status": m.group(2), "active_after": int(m.group(3))}
            )
            continue
        m = RE_STRESS_END.match(line)
        if m:
            end = {
                "run_id": m.group(1),
                "rounds": int(m.group(2)),
                "leaked": int(m.group(3)),
                "status": m.group(4),
            }
    return {"rounds": rounds, "end": end}


# --------------------------------------------------------------------------- #
# Validation (spec §7) — recompute everything, trust nothing
# --------------------------------------------------------------------------- #

def validate_periodic_run(run: PeriodicRun, expect: dict) -> List[str]:
    fails: List[str] = []
    if run.errors:
        fails.append(f"guest reported PERIODIC_ERROR(s): {run.errors}")
        return fails
    if run.begin is None:
        fails.append("missing PERIODIC_BEGIN marker")
        return fails
    b = run.begin
    if b["run_id"] != expect["run_id"]:
        fails.append(f"BEGIN run_id {b['run_id']!r} != {expect['run_id']!r}")
    if b["mode"] != expect["mode"] or b["load"] != expect["load"]:
        fails.append(f"BEGIN mode/load {b['mode']}/{b['load']} != {expect['mode']}/{expect['load']}")
    if b["count"] != expect["count"]:
        fails.append(f"BEGIN count {b['count']} != {expect['count']}")
    if b["tick_hz"] != TICK_HZ:
        fails.append(f"tick_hz {b['tick_hz']} != {TICK_HZ}")
    if run.end is None:
        fails.append("missing PERIODIC_END marker (timeout or crash)")
        return fails
    if run.end["run_id"] != expect["run_id"]:
        fails.append(f"END run_id {run.end['run_id']!r} != {expect['run_id']!r}")
    if run.end["tasks_active"] != 0:
        fails.append(f"END tasks_active={run.end['tasks_active']} (leaked tasks)")
    if run.end["status"] != "PASS":
        fails.append(f"END status={run.end['status']}")

    # --- task coverage -----------------------------------------------------
    by_task: Dict[int, List[Row]] = {}
    for r in run.rows:
        by_task.setdefault(r.task_id, []).append(r)
    if set(by_task) != set(TASKS):
        fails.append(f"task set {sorted(by_task)} != {sorted(TASKS)}")
        return fails

    n = b["count"]
    base = b["base_tick"]
    for tid, rows in sorted(by_task.items()):
        p_ticks, _p_ms, _prio, _name = TASKS[tid]
        if len(rows) != n:
            fails.append(f"task {tid}: {len(rows)} rows, expected {n}")
        seqs = [r.seq for r in rows]
        if seqs != list(range(1, len(rows) + 1)):
            fails.append(f"task {tid}: seq not 1..N strictly increasing")
        prev_actual = None
        for r in rows:
            if r.period_ticks != p_ticks:
                fails.append(f"task {tid}: period_ticks {r.period_ticks} != {p_ticks}")
                break
            if prev_actual is not None and r.actual_tick < prev_actual:
                fails.append(f"task {tid}: actual_tick decreased at seq {r.seq}")
                break
            prev_actual = r.actual_tick
        # derived-column cross-check (spec §7 item 5)
        bad = [
            r.seq
            for r in rows
            if r.lateness_ticks != r.actual_tick - r.planned_tick
            or r.drift_ticks != r.actual_tick - (base + r.seq * p_ticks)
        ]
        if bad:
            fails.append(f"task {tid}: guest derived columns wrong on seq {bad[:5]}")

    # --- summary cross-check (spec §7 item 6) ------------------------------
    summ = {s.task_id: s for s in run.summaries}
    if set(summ) != set(TASKS):
        fails.append(f"summary task set {sorted(summ)} != {sorted(TASKS)}")
    for tid, rows in sorted(by_task.items()):
        s = summ.get(tid)
        if s is None or not rows:
            continue
        p_ticks = TASKS[tid][0]
        exp = {
            "count": len(rows),
            "overruns": sum(r.overrun for r in rows),
            "min_late": min(r.lateness_ticks for r in rows),
            "max_late": max(r.lateness_ticks for r in rows),
            "final_drift": rows[-1].actual_tick - (base + rows[-1].seq * p_ticks),
        }
        got = {
            "count": s.count,
            "overruns": s.overruns,
            "min_late": s.min_late,
            "max_late": s.max_late,
            "final_drift": s.final_drift,
        }
        for k, v in exp.items():
            if got[k] != v:
                fails.append(f"task {tid}: SUMMARY {k}={got[k]} != recomputed {v}")
    return fails


def validate_info(rep: InfoReport) -> List[str]:
    fails: List[str] = []
    if rep.header is None:
        return ["missing PERIODIC_INFO header"]
    if rep.header["tick_hz"] != TICK_HZ:
        fails.append(f"tick_hz {rep.header['tick_hz']} != {TICK_HZ}")
    if rep.header["tick_ms"] != TICK_MS:
        fails.append(f"tick_ms {rep.header['tick_ms']} != {TICK_MS}")
    if rep.header["prio_dir"] != "lower_is_higher":
        fails.append(f"prio_dir {rep.header['prio_dir']!r} unexpected")
    got = {t["task_id"]: t for t in rep.tasks}
    if set(got) != set(TASKS):
        fails.append(f"info task set {sorted(got)} != {sorted(TASKS)}")
    else:
        for tid, t in got.items():
            p_ticks, p_ms, prio, name = TASKS[tid]
            if (t["period_ticks"], t["period_ms"]) != (p_ticks, p_ms):
                fails.append(f"task {tid}: period {t['period_ms']}ms/{t['period_ticks']}tick wrong")
            if t["prio"] != prio:
                fails.append(f"task {tid}: prio {t['prio']} != {prio}")
            if t["name"] != name:
                fails.append(f"task {tid}: name {t['name']!r} != {name!r}")
        prios = [got[t]["prio"] for t in sorted(got)]
        if prios != sorted(prios):
            fails.append(f"RMS priority order not monotonic: {prios}")
    if rep.status != "PASS":
        fails.append(f"INFO_END status={rep.status}")
    return fails


# --------------------------------------------------------------------------- #
# Serial session — exactly one QEMU child, always reaped
# --------------------------------------------------------------------------- #

class SerialSession:
    """Owns one child process and the pipes to its serial console."""

    def __init__(self, argv: Sequence[str], cwd: Optional[str] = None):
        self.argv = list(argv)
        self.cwd = cwd
        self.proc: Optional[subprocess.Popen] = None
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._reader: Optional[threading.Thread] = None
        self._eof = threading.Event()

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        kwargs: dict = dict(
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            cwd=self.cwd,
        )
        if os.name == "posix":
            # own process group so cleanup cannot touch anybody else's QEMU
            kwargs["start_new_session"] = True
        else:  # pragma: no cover - driver target is Linux
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        self.proc = subprocess.Popen(self.argv, **kwargs)
        self._reader = threading.Thread(target=self._pump, name="serial-reader", daemon=True)
        self._reader.start()

    def _pump(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        while True:
            try:
                chunk = self.proc.stdout.read(4096)
            except (ValueError, OSError):
                break
            if not chunk:
                break
            with self._lock:
                self._buf.extend(chunk)
        self._eof.set()

    def close(self) -> None:
        """Terminate only our own child (and, on POSIX, only its own group)."""
        proc = self.proc
        if proc is None:
            return
        try:
            if proc.stdin:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if os.name == "posix":
                    try:
                        os.killpg(os.getpgid(proc.pid), 9)
                    except (ProcessLookupError, PermissionError):
                        proc.kill()
                else:  # pragma: no cover
                    proc.kill()
                proc.wait(timeout=5)
        except (ProcessLookupError, OSError):
            pass
        finally:
            for stream in (proc.stdin, proc.stdout):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass
            if self._reader:
                self._reader.join(timeout=2)

    def __enter__(self) -> "SerialSession":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- io ----------------------------------------------------------------
    @property
    def data(self) -> bytes:
        with self._lock:
            return bytes(self._buf)

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")

    def mark(self) -> int:
        return len(self.data)

    def since(self, offset: int) -> str:
        return self.data[offset:].decode("utf-8", errors="replace")

    def read_until(
        self,
        markers: Iterable[bytes],
        timeout: float,
        start: int = 0,
    ) -> Optional[bytes]:
        """Block until any marker appears at/after ``start``; return it."""
        marks = list(markers)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            blob = self.data[start:]
            for mk in marks:
                if mk in blob:
                    return mk
            if self._eof.is_set() and self.proc is not None and self.proc.poll() is not None:
                # give the reader thread a beat to drain the last bytes
                time.sleep(0.05)
                blob = self.data[start:]
                for mk in marks:
                    if mk in blob:
                        return mk
                return None
            time.sleep(0.02)
        return None

    def send(self, command: str, check_len: bool = True) -> None:
        if check_len and len(command) > MAX_CMD_BYTES:
            raise ValueError(f"command exceeds {MAX_CMD_BYTES} bytes: {command!r}")
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write(command.encode("ascii") + b"\r")
        self.proc.stdin.flush()

    def boot(self, timeout: float) -> bool:
        return self.read_until([PROMPT], timeout) is not None

    def run_command(self, command: str, timeout: float, settle: float = 0.0) -> Tuple[int, str]:
        """Send one command, wait for the next prompt, return (offset, raw text)."""
        start = self.mark()
        self.send(command)
        if settle:
            time.sleep(settle)
        self.read_until([PROMPT], timeout, start=start)
        return start, self.since(start)

    def run_until_marker(
        self, command: str, markers: Sequence[bytes], timeout: float
    ) -> Tuple[int, str, Optional[bytes]]:
        start = self.mark()
        self.send(command)
        hit = self.read_until(markers, timeout, start=start)
        # drain the trailing prompt so the next command starts from a clean point
        self.read_until([PROMPT], min(10.0, timeout), start=start)
        return start, self.since(start), hit


# --------------------------------------------------------------------------- #
# QEMU argv construction
# --------------------------------------------------------------------------- #

def build_qemu_argv(args: argparse.Namespace) -> List[str]:
    if args.qemu_cmd:
        text = args.qemu_cmd.strip()
        if text.startswith("["):        # JSON array: unambiguous paths with spaces
            return [str(a) for a in json.loads(text)]
        # posix=False keeps Windows backslashes intact (local escape hatch for
        # mocks/alt emulators; the real driver runs on Linux)
        return shlex.split(text, posix=(os.name == "posix"))
    kernel = args.kernel
    fs = args.fs_storage
    argv = [
        args.qemu,
        "-M", "virt",
        "-m", args.memory,
        "-bios", "none",
        "-kernel", kernel,
        "-global", "virtio-mmio.force-legacy=false",
        "-device", "virtio-gpu-device,xres=800,yres=480",
        "-device", "virtio-tablet-device",
        "-netdev", "user,id=net0",
        "-device", "virtio-net-device,netdev=net0,mac=12:22:33:44:55:66",
    ]
    if fs and Path(fs).exists():
        argv += ["-drive", f"if=pflash,file={fs},format=raw,index=1", "-snapshot"]
    argv += [
        "-display", "none",
        "-serial", "stdio",
        "-monitor", "none",
        "-append", "root=/dev/vda or console=ttyS0",
    ]
    return argv


def resolve_qemu_defaults(args: argparse.Namespace) -> None:
    """Fill in kernel/fs paths from the course build tree if not given."""
    root = Path(args.build_root)
    img_dir = root / "out/riscv32_virt/qemu_riscv_mini_system_demo"
    if not args.kernel:
        args.kernel = str(img_dir / "OHOS_Image")
    if not args.fs_storage:
        args.fs_storage = str(img_dir / "fs-storage.img")


# --------------------------------------------------------------------------- #
# Test stages
# --------------------------------------------------------------------------- #

@dataclass
class CaseResult:
    name: str
    passed: bool
    elapsed_s: float
    failures: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "pass": self.passed,
            "elapsed_s": round(self.elapsed_s, 3),
            "failures": self.failures,
            "warnings": self.warnings,
            **self.detail,
        }


def _run_timeout(args: argparse.Namespace, seconds: float) -> float:
    return max(args.boot_timeout, seconds * args.timeout_scale)


def cold_boot_case(
    args: argparse.Namespace, index: int, argv: Sequence[str], out_dir: Path
) -> CaseResult:
    t0 = time.monotonic()
    name = f"coldboot{index}"
    log_path = out_dir / f"{name}.log"
    failures: List[str] = []
    warnings: List[str] = []
    detail: dict = {"build_id": None, "baseline_seen": False, "baseline_pass": None}

    with SerialSession(argv, cwd=args.cwd) as s:
        if not s.boot(args.boot_timeout):
            failures.append("no shell prompt after boot")
        else:
            if b"panic" in s.data.lower():
                failures.append("panic string on serial during boot")
            _, info_text = s.run_command("periodic_info", 20.0)
            rep = parse_info(info_text)
            failures += validate_info(rep)
            if rep.header:
                detail["build_id"] = rep.header["build_id"]

            # baseline is the course self-check, not our deliverable: informational
            _, base_text = s.run_command("baseline", 90.0)
            detail["baseline_seen"] = "[BASELINE] START" in base_text
            if detail["baseline_seen"]:
                detail["baseline_pass"] = "[BASELINE] ALL PASS" in base_text
                if not detail["baseline_pass"]:
                    warnings.append("baseline self-check did not report ALL PASS")
            else:
                warnings.append("baseline command not present in this image (informational only)")
        log_bytes = s.data

    log_path.write_bytes(log_bytes)
    elapsed = time.monotonic() - t0
    return CaseResult(name, not failures, elapsed, failures, warnings, detail)


def calibration_case(args: argparse.Namespace, argv: Sequence[str], out_dir: Path) -> CaseResult:
    """Short abs/light + abs/heavy probe: is the load profile usable?

    Absolute mode is used so the load factor is isolated from the relative
    strategy's own drift. Full runs are expensive (~4 h on the build host), so
    catching "heavy body exceeds the 50 ms period" here saves a wasted cycle.
    With exec and period in ticks we can linearly extrapolate the iteration
    counts that would hit a target utilization.
    """
    t0 = time.monotonic()
    name = "calibration"
    failures: List[str] = []
    warnings: List[str] = []
    detail: dict = {"probe_count": args.calib_count, "combos": {}}
    count = args.calib_count

    with SerialSession(argv, cwd=args.cwd) as s:
        if not s.boot(args.boot_timeout):
            failures.append("no shell prompt after boot")
            log_bytes = s.data
        else:
            for load in ("light", "heavy"):
                run_id = f"calib_{load}"
                horizon = count * 0.2 * 1.6 + 30
                _, text, hit = s.run_until_marker(
                    f"periodic_run abs {load} {count} {run_id}",
                    markers=[f"PERIODIC_END run_id={run_id}".encode(), b"PERIODIC_ERROR"],
                    timeout=_run_timeout(args, horizon),
                )
                parsed = parse_periodic(text)
                fails = validate_periodic_run(
                    parsed,
                    {"run_id": run_id, "mode": "abs", "load": load, "count": count},
                )
                failures += [f"{load}: {f}" for f in fails]
                if hit is None:
                    failures.append(f"{load}: timeout waiting for PERIODIC_END")
                per_task = {}
                for tid in sorted(TASKS):
                    rows = [r for r in parsed.rows if r.task_id == tid]
                    if not rows:
                        continue
                    execs = [r.exec_ticks for r in rows]
                    p_ticks = TASKS[tid][0]
                    per_task[tid] = {
                        "period_ticks": p_ticks,
                        "exec_mean_ticks": sum(execs) / len(execs),
                        "exec_max_ticks": max(execs),
                        "utilization": (sum(execs) / len(execs)) / p_ticks,
                        "overruns": sum(r.overrun for r in rows),
                    }
                detail["combos"][load] = per_task
            log_bytes = s.data

    (out_dir / f"{name}.log").write_bytes(log_bytes)

    # --- judgement: does the profile allow a meaningful comparison? --------
    light = detail["combos"].get("light", {})
    heavy = detail["combos"].get("heavy", {})
    if light and heavy:
        u_light = sum(m["utilization"] for m in light.values())
        u_heavy = sum(m["utilization"] for m in heavy.values())
        detail["utilization_light"] = u_light
        detail["utilization_heavy"] = u_heavy

        # the 50 ms task is the tightest deadline in the set
        t50_h = heavy.get(1, {}).get("exec_max_ticks")
        t50_p = TASKS[1][0]
        if t50_h is not None and t50_h >= t50_p:
            failures.append(
                f"heavy exec_max {t50_h} tk >= 50 ms task period {t50_p} tk: "
                f"that task is always overdue; recalibrate PERIODIC_LOAD_HEAVY_ITERS"
            )
        if u_heavy < 0.25:
            warnings.append(
                f"heavy utilization only {u_heavy:.2f}; strategy differences may be hidden "
                f"by tick quantisation (consider scaling HEAVY_ITERS up)"
            )
        if u_light > 0.35:
            warnings.append(f"light utilization {u_light:.2f} is high for a 'light' profile")
        overruns = sum(m["overruns"] for m in heavy.values())
        if overruns:
            warnings.append(f"heavy probe recorded {overruns} overrun(s) at count={count}")

        # linear extrapolation: iters -> target utilization per task
        suggestions = {}
        n_light, n_heavy = 430000, 6900000   # current C constants
        for label, iters, per_task in (("light", n_light, light), ("heavy", n_heavy, heavy)):
            target_u = 0.04 if label == "light" else 0.28
            mean_exec = (sum(m["exec_mean_ticks"] for m in per_task.values())
                         / max(1, len(per_task)))
            if mean_exec > 0:
                period_mean = (sum(m["period_ticks"] for m in per_task.values())
                               / max(1, len(per_task)))
                want_ticks = target_u * period_mean
                suggestions[label] = {
                    "target_utilization": target_u,
                    "current_iters": iters,
                    "measured_mean_exec_ticks": round(mean_exec, 3),
                    "suggested_iters": int(round(iters * want_ticks / mean_exec)),
                }
        detail["suggestions"] = suggestions

    detail["pass"] = not failures
    elapsed = time.monotonic() - t0
    return CaseResult(f"calibration", not failures, elapsed, failures, warnings, detail)


def periodic_case(
    args: argparse.Namespace,
    mode: str,
    load: str,
    count: int,
    argv: Sequence[str],
    out_dir: Path,
) -> CaseResult:
    run_id = f"{mode}_{load}"
    t0 = time.monotonic()
    expect = {"run_id": run_id, "mode": mode, "load": load, "count": count}
    failures: List[str] = []
    warnings: List[str] = []

    # 200 ms task x count is the dominant term; add 1.6x headroom for load
    horizon = count * (max(p[1] for p in TASKS.values()) / 1000.0) * 1.6 + 30
    timeout = _run_timeout(args, horizon)

    with SerialSession(argv, cwd=args.cwd) as s:
        parsed = PeriodicRun()
        if not s.boot(args.boot_timeout):
            failures.append("no shell prompt after boot")
            log_bytes = s.data
        else:
            _, _info_text = s.run_command("periodic_info", 20.0)
            cmd = f"periodic_run {mode} {load} {count} {run_id}"
            _start, run_text, hit = s.run_until_marker(
                cmd,
                markers=[
                    f"PERIODIC_END run_id={run_id}".encode(),
                    b"PERIODIC_ERROR",
                ],
                timeout=timeout,
            )
            if hit is None:
                failures.append(f"timeout after {timeout:.0f}s waiting for PERIODIC_END")
            parsed = parse_periodic(run_text)
            failures += validate_periodic_run(parsed, expect)
            log_bytes = s.data

    log_path = out_dir / f"{run_id}.log"
    log_path.write_bytes(log_bytes)

    # --- write CSV + meta -------------------------------------------------
    csv_dir = out_dir.parent.parent / "csv"   # out_dir is data/raw/<tag>
    csv_path = csv_dir / f"{run_id}.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        fh.write(CSV_HEADER + "\n")
        for row in parsed.rows:      # same parse that was validated above
            fh.write(row.as_csv() + "\n")

    meta = {
        "run_id": run_id,
        "mode": mode,
        "load": load,
        "count": count,
        "tick_hz": TICK_HZ,
        "base_tick": parsed.begin["base_tick"] if parsed.begin else None,
        "rows": len(parsed.rows),
        "source_log": str(log_path.name),
        "csv": str(csv_path.name),
        "guest_summary": [s.__dict__ for s in parsed.summaries],
        "guest_end": parsed.end,
    }
    (csv_dir / f"{run_id}.meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    if count < MIN_RELEASES:
        warnings.append(f"count {count} below the course minimum of {MIN_RELEASES}")
    elapsed = time.monotonic() - t0
    detail = {
        "run_id": run_id,
        "mode": mode,
        "load": load,
        "count": count,
        "rows": len(parsed.rows),
        "base_tick": meta["base_tick"],
        "csv": str(csv_path),
        "log": str(log_path),
    }
    return CaseResult(f"run:{run_id}", not failures, elapsed, failures, warnings, detail)


def negative_case(args: argparse.Namespace, argv: Sequence[str], out_dir: Path) -> CaseResult:
    """Invalid inputs must be rejected without side effects (spec §5.4).

    Each probe expects PERIODIC_ERROR and *no* PERIODIC_BEGIN. After the probes
    the driver confirms the shell is still healthy, i.e. a rejected command left
    no half-built task behind.
    """
    t0 = time.monotonic()
    name = "negative"
    failures: List[str] = []
    warnings: List[str] = []
    probes = [
        # (command, expected error token)
        ("periodic_run badmode light 10 neg1", "stage=parse"),
        ("periodic_run rel badload 10 neg2", "stage=parse"),
        ("periodic_run rel light 0 neg3", "stage=parse"),
        ("periodic_run rel light 999 neg4", "stage=parse"),
        ("periodic_run rel light 10 bad-id!", "stage=parse"),
        ("periodic_stress 0 neg5", "stage=parse"),
        ("periodic_run rel", "stage=parse"),
    ]
    observed: List[dict] = []

    with SerialSession(argv, cwd=args.cwd) as s:
        if not s.boot(args.boot_timeout):
            failures.append("no shell prompt after boot")
            log_bytes = s.data
        else:
            for cmd, expect_token in probes:
                _, text = s.run_command(cmd, _run_timeout(args, 30))
                clean = "\n".join(split_lines(text))
                rejected = "PERIODIC_ERROR" in clean or "command not found" in clean
                started = "PERIODIC_BEGIN" in clean
                ok = rejected and not started and (expect_token in clean or "not found" in clean)
                observed.append({"command": cmd, "rejected": rejected,
                                 "started_run": started, "pass": ok})
                if not ok:
                    failures.append(f"{cmd!r}: rejected={rejected} started={started}")
                if len(cmd) > MAX_CMD_BYTES:
                    failures.append(f"probe {cmd!r} exceeds the {MAX_CMD_BYTES} B budget")

            # the shell must still work after all those rejections
            _, info_text = s.run_command("periodic_info", 20.0)
            if "PERIODIC_INFO_END status=PASS" not in "\n".join(split_lines(info_text)):
                failures.append("shell unhealthy after rejected commands (periodic_info failed)")
            # and a valid run must still succeed, proving no leaked state
            _, run_text, hit = s.run_until_marker(
                "periodic_run abs light 5 negok",
                markers=[b"PERIODIC_END run_id=negok", b"PERIODIC_ERROR"],
                timeout=_run_timeout(args, 30),
            )
            parsed = parse_periodic(run_text)
            failures += [f"post-negative run: {f}" for f in validate_periodic_run(
                parsed,
                {"run_id": "negok", "mode": "abs", "load": "light", "count": 5},
            )]
            log_bytes = s.data

    (out_dir / f"{name}.log").write_bytes(log_bytes)
    elapsed = time.monotonic() - t0
    return CaseResult(name, not failures, elapsed, failures, warnings, {"probes": observed})


def stress_case(
    args: argparse.Namespace, rounds: int, argv: Sequence[str], out_dir: Path
) -> CaseResult:
    run_id = "stress20" if rounds == 20 else f"stress{rounds}"
    t0 = time.monotonic()
    failures: List[str] = []
    warnings: List[str] = []
    detail: dict = {"rounds": rounds, "leaked": None, "round_failures": [], "leftover_tasks": None}

    with SerialSession(argv, cwd=args.cwd) as s:
        if not s.boot(args.boot_timeout):
            failures.append("no shell prompt after boot")
            log_bytes = s.data
        else:
            # each round needs >=2 releases of the 200 ms task (~0.6 s)
            timeout = _run_timeout(args, rounds * 1.2 + 30)
            _st, text, hit = s.run_until_marker(
                f"periodic_stress {rounds} {run_id}",
                markers=[f"PERIODIC_STRESS_END run_id={run_id}".encode(), b"PERIODIC_ERROR"],
                timeout=timeout,
            )
            if hit is None:
                failures.append(f"timeout after {timeout:.0f}s waiting for PERIODIC_STRESS_END")
            st = parse_stress(text)
            detail["leaked"] = st["end"]["leaked"] if st["end"] else None
            if st["end"] is None:
                failures.append("missing PERIODIC_STRESS_END")
            else:
                if st["end"]["rounds"] != rounds:
                    failures.append(f"STRESS_END rounds={st['end']['rounds']} != {rounds}")
                if st["end"]["leaked"] != 0:
                    failures.append(f"STRESS_END leaked={st['end']['leaked']} (must be 0)")
                if st["end"]["status"] != "PASS":
                    failures.append(f"STRESS_END status={st['end']['status']}")
            bad_rounds = [r for r in st["rounds"] if r["status"] != "PASS" or r["active_after"] != 0]
            detail["round_failures"] = bad_rounds
            if len(st["rounds"]) != rounds:
                failures.append(f"{len(st['rounds'])} round lines, expected {rounds}")
            if bad_rounds:
                failures.append(f"{len(bad_rounds)} round(s) failed or left tasks alive: {bad_rounds[:5]}")
            detail["rounds_observed"] = st["rounds"]

            # independent proof of cleanup: ask the kernel for its task table
            _, task_text = s.run_command("task", 30.0)
            leftovers = [n for n in ("Peri50", "Peri100", "Peri200") if n in task_text]
            detail["leftover_tasks"] = leftovers
            if leftovers:
                failures.append(f"kernel task table still lists {leftovers} after stress")
            log_bytes = s.data
            (out_dir / f"{run_id}_task_table.txt").write_text(task_text, encoding="utf-8")

    (out_dir / f"{run_id}.log").write_bytes(log_bytes)
    elapsed = time.monotonic() - t0
    return CaseResult(f"stress:{run_id}", not failures, elapsed, failures, warnings, detail)


# --------------------------------------------------------------------------- #
# Self-test: exercise parsers/validators without a Guest
# --------------------------------------------------------------------------- #

def _synthetic_transcript(mode: str = "abs", n: int = 6, base: int = 1000) -> str:
    lines = [f"OHOS # periodic_run {mode} light {n} selftest"]
    lines.append(
        f"PERIODIC_BEGIN run_id=selftest mode={mode} load=light count={n} tick_hz=100 base_tick={base}"
    )
    for tid, (p, _ms, _pr, _nm) in sorted(TASKS.items()):
        for k in range(1, n + 1):
            planned = base + k * p
            actual = planned + (k % 3)
            lat = actual - planned
            drift = actual - (base + k * p)
            lines.append(f"PERIODIC_ROW,{tid},{p},{k},{planned},{actual},0,{lat},{drift},0")
    for tid, (p, _ms, _pr, _nm) in sorted(TASKS.items()):
        lates = [(k % 3) for k in range(1, n + 1)]
        lines.append(
            f"PERIODIC_SUMMARY,{tid},{n},0,{min(lates)},{max(lates)},{(n % 3)}"
        )
    lines.append("PERIODIC_END run_id=selftest tasks_active=0 status=PASS")
    lines.append("OHOS # ")
    return "\r\n".join(lines)


def self_test() -> int:
    """Parser + validator unit tests. Returns process exit code."""
    problems: List[str] = []

    def check(cond: bool, msg: str) -> None:
        if not cond:
            problems.append(msg)

    text = _synthetic_transcript()
    parsed = parse_periodic(text)
    fails = validate_periodic_run(
        parsed, {"run_id": "selftest", "mode": "abs", "load": "light", "count": 6}
    )
    check(len(parsed.rows) == 18, f"expected 18 rows, got {len(parsed.rows)}")
    check(parsed.begin is not None and parsed.begin["base_tick"] == 1000, "begin not parsed")
    check(parsed.end is not None and parsed.end["status"] == "PASS", "end not parsed")
    check(not fails, f"clean transcript should validate, got {fails}")

    # 1) a wrong derived column must be caught
    bad = text.replace("PERIODIC_ROW,1,5,1,1005,1006,0,1,1,0", "PERIODIC_ROW,1,5,1,1005,1006,0,99,1,0")
    f2 = validate_periodic_run(
        parse_periodic(bad), {"run_id": "selftest", "mode": "abs", "load": "light", "count": 6}
    )
    check(any("derived columns" in f for f in f2), "did not catch tampered lateness")

    # 2) a tampered summary must be caught
    bad2 = text.replace("PERIODIC_SUMMARY,1,6,0,0,2,0", "PERIODIC_SUMMARY,1,6,0,0,99,0")
    f3 = validate_periodic_run(
        parse_periodic(bad2), {"run_id": "selftest", "mode": "abs", "load": "light", "count": 6}
    )
    check(any("SUMMARY max_late" in f for f in f3), "did not catch tampered summary")

    # 3) missing rows must be caught (drop one seq)
    drop_line = [ln for ln in text.split("\r\n") if ln.startswith("PERIODIC_ROW,2,10,3,")][0]
    bad3 = text.replace(drop_line + "\r\n", "")
    f4 = validate_periodic_run(
        parse_periodic(bad3), {"run_id": "selftest", "mode": "abs", "load": "light", "count": 6}
    )
    check(any("seq not 1..N" in f or "rows, expected" in f for f in f4), "did not catch gap")

    # 4) leaked task at END must be caught
    f5 = validate_periodic_run(
        parse_periodic(text.replace("tasks_active=0", "tasks_active=1")),
        {"run_id": "selftest", "mode": "abs", "load": "light", "count": 6},
    )
    check(any("leaked tasks" in f for f in f5), "did not catch leaked task")

    # 5) periodic_info parsing
    info_text = "\n".join(
        [
            "PERIODIC_INFO build_id=deadbeef tick_hz=100 tick_ms=10 prio_dir=lower_is_higher",
            "PERIODIC_TASK task_id=1 period_ms=50 period_ticks=5 prio=4 name=Peri50",
            "PERIODIC_TASK task_id=2 period_ms=100 period_ticks=10 prio=5 name=Peri100",
            "PERIODIC_TASK task_id=3 period_ms=200 period_ticks=20 prio=6 name=Peri200",
            "PERIODIC_INFO_END status=PASS",
        ]
    )
    rep = parse_info(info_text)
    check(not validate_info(rep), f"clean info should validate: {validate_info(rep)}")
    check(validate_info(parse_info(info_text.replace("prio=6", "prio=1"))), "bad prio not caught")

    # 6) stress parsing
    st_text = "\n".join(
        [f"PERIODIC_STRESS_ROUND,{i},PASS,0" for i in range(1, 21)]
        + ["PERIODIC_STRESS_END run_id=stress20 rounds=20 leaked=0 status=PASS"]
    )
    st = parse_stress(st_text)
    check(len(st["rounds"]) == 20, "stress rounds not parsed")
    check(st["end"]["leaked"] == 0, "stress end not parsed")

    # 7) command length budget
    for cmd in (
        "periodic_info",
        "periodic_run rel light 320 rel_light",
        "periodic_run abs heavy 320 abs_heavy",
        "periodic_stress 20 stress20",
    ):
        check(len(cmd) <= MAX_CMD_BYTES, f"command too long: {cmd!r} ({len(cmd)} B)")

    # 8) prompt glued to the first output line must not hide BEGIN
    glued = text.replace(
        "OHOS # periodic_run abs light 6 selftest\r\n",
        "OHOS # periodic_run abs light 6 selftest\r\nOHOS # ",
    )
    g = parse_periodic(glued)
    check(g.begin is not None, "prompt prefix hid PERIODIC_BEGIN")
    if g.begin:
        check(g.begin["base_tick"] == 1000, "glued BEGIN parsed wrong base_tick")

    if problems:
        print("SELF-TEST FAILED")
        for p in problems:
            print("  -", p)
        return 1
    print("SELF-TEST PASSED: parser, validator, cross-checks, stress parser, cmd length")
    return 0


# --------------------------------------------------------------------------- #
# Remote delegation (whole run on the build host)
# --------------------------------------------------------------------------- #

def run_remote(args: argparse.Namespace) -> int:
    host = args.ssh
    remote_dir = args.remote_dir
    here = Path(__file__).resolve().parent
    root = here.parent

    print(f"[remote] preparing {remote_dir} on {host}")
    subprocess.run(["ssh", "-o", "BatchMode=yes", host, f"mkdir -p {shlex.quote(remote_dir)}/scripts"], check=True)
    for local in (root / "scripts" / "run_lab12_tests.py", root / "scripts" / "analyze_lab12.py"):
        subprocess.run(
            ["scp", "-q", str(local), f"{host}:{remote_dir}/scripts/"], check=True
        )
    if (root / "docs").is_dir():
        subprocess.run(
            ["ssh", "-o", "BatchMode=yes", host, f"mkdir -p {shlex.quote(remote_dir)}/docs"], check=True
        )
        subprocess.run(
            ["scp", "-q", "-r", str(root / "docs" / "protocol_spec.md"), f"{host}:{remote_dir}/docs/"],
            check=True,
        )

    forwarded = [
        "python3", "scripts/run_lab12_tests.py",
        "--local",
        "--stage", args.stage,
        "--count", str(args.count),
        "--stress-rounds", str(args.stress_rounds),
        "--cold-boots", str(args.cold_boots),
        "--build-root", args.build_root,
        "--out", "data",
        "--timeout-scale", str(args.timeout_scale),
        "--boot-timeout", str(args.boot_timeout),
    ]
    if args.kernel:
        forwarded += ["--kernel", args.kernel]
    if args.fs_storage:
        forwarded += ["--fs-storage", args.fs_storage]
    if args.qemu_cmd:
        forwarded += ["--qemu-cmd", args.qemu_cmd]
    remote_cmd = f"cd {shlex.quote(remote_dir)} && " + " ".join(shlex.quote(a) for a in forwarded)
    print("[remote]", remote_cmd)
    rc = subprocess.run(["ssh", "-o", "BatchMode=yes", host, remote_cmd]).returncode
    print(f"[remote] driver exit={rc}; fetching artifacts")
    subprocess.run(
        ["scp", "-q", "-r", f"{host}:{remote_dir}/data/.", str(root / "data") + "/"], check=False
    )
    subprocess.run(
        ["scp", "-q", "-r", f"{host}:{remote_dir}/figures/.", str(root / "figures") + "/"], check=False
    )
    return rc


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Lab 12 QEMU automated test driver (protocol v1.0)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--stage",
                   choices=["all", "cold", "calib", "runs", "stress", "negative"],
                   default="all")
    p.add_argument("--count", type=int, default=DEFAULT_COUNT,
                   help="releases per task (course minimum 300)")
    p.add_argument("--stress-rounds", type=int, default=DEFAULT_STRESS_ROUNDS)
    p.add_argument("--cold-boots", type=int, default=DEFAULT_COLD_BOOTS)
    p.add_argument("--calib-count", type=int, default=20,
                   help="releases per task for the fast load calibration probe")
    p.add_argument("--out", default=None, help="output root (default: <repo>/data)")
    p.add_argument("--build-root", default="/opt/kernelbuild_riscv64_device_qemu")
    p.add_argument("--kernel", default=None, help="path to OHOS_Image")
    p.add_argument("--fs-storage", default=None, help="path to fs-storage.img")
    p.add_argument("--qemu", default="qemu-system-riscv32")
    p.add_argument("--qemu-cmd", default=None,
                   help="full QEMU command line to use instead of the built-in template")
    p.add_argument("--memory", default="128M")
    p.add_argument("--cwd", default=None, help="working directory for the QEMU child")
    p.add_argument("--boot-timeout", type=float, default=60.0)
    p.add_argument("--timeout-scale", type=float, default=1.0,
                   help="multiplier on computed per-stage timeouts")
    p.add_argument("--tag", default=None, help="sub-directory tag under data/raw")
    p.add_argument("--self-test", action="store_true", help="run parser/validator unit tests")
    p.add_argument("--dry-run", action="store_true", help="print the QEMU argv and exit")
    p.add_argument("--local", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--ssh", default=None, help="delegate the whole run to this host")
    p.add_argument("--remote-dir", default="/opt/kernelbuild_riscv64_device_qemu/lab12")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    if args.self_test:
        return self_test()
    if args.count < 1 or args.count > 500:
        print(f"--count must be in 1..500 (RAM buffer bound), got {args.count}", file=sys.stderr)
        return 2

    if args.ssh and not args.local:
        return run_remote(args)

    resolve_qemu_defaults(args)
    qemu_argv = build_qemu_argv(args)

    if args.dry_run:
        print(json.dumps({"qemu_argv": qemu_argv, "build_root": args.build_root}, indent=2))
        return 0

    here = Path(__file__).resolve().parent
    repo = here.parent
    out_root = Path(args.out) if args.out else repo / "data"
    if not out_root.is_absolute():
        out_root = repo / out_root
    tag = args.tag or datetime.now().strftime("%Y%m%dT%H%M%SZ")
    raw_dir = out_root / "raw" / tag
    raw_dir.mkdir(parents=True, exist_ok=True)
    (out_root / "csv").mkdir(parents=True, exist_ok=True)

    if not args.qemu_cmd and not Path(args.kernel).exists():
        print(f"kernel image not found: {args.kernel}", file=sys.stderr)
        print("pass --kernel/--fs-storage or --build-root; use --dry-run to inspect.", file=sys.stderr)
        return 2

    results: List[CaseResult] = []
    started = time.monotonic()

    if args.stage == "calib":
        print(f"[calib] probing abs/light + abs/heavy at count={args.calib_count} ...", flush=True)
        r = calibration_case(args, qemu_argv, raw_dir)
        print(f"[calib] {'PASS' if r.passed else 'FAIL'} ({r.elapsed_s:.1f}s)", flush=True)
        for w in r.warnings:
            print(f"[calib] WARN  {w}", flush=True)
        for f in r.failures:
            print(f"[calib] FAIL  {f}", flush=True)
        print(json.dumps(r.detail, indent=2, ensure_ascii=False))
        (out_root / "calibration.json").write_text(
            json.dumps(r.as_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return 0 if r.passed else 1

    if args.stage in ("all", "cold"):
        for i in range(1, args.cold_boots + 1):
            print(f"[cold] boot {i}/{args.cold_boots} ...", flush=True)
            r = cold_boot_case(args, i, qemu_argv, raw_dir)
            print(f"[cold] {r.name}: {'PASS' if r.passed else 'FAIL'} "
                  f"({r.elapsed_s:.1f}s){'' if r.passed else ' ' + '; '.join(r.failures)}", flush=True)
            results.append(r)

    if args.stage in ("all", "runs"):
        for mode, load in COMBOS:
            print(f"[run] {mode}/{load} count={args.count} ...", flush=True)
            r = periodic_case(args, mode, load, args.count, qemu_argv, raw_dir)
            print(f"[run] {r.name}: {'PASS' if r.passed else 'FAIL'} "
                  f"({r.elapsed_s:.1f}s){'' if r.passed else ' ' + '; '.join(r.failures)}", flush=True)
            results.append(r)

    if args.stage in ("all", "negative"):
        print("[negative] invalid-parameter rejection ...", flush=True)
        r = negative_case(args, qemu_argv, raw_dir)
        print(f"[negative] {r.name}: {'PASS' if r.passed else 'FAIL'} "
              f"({r.elapsed_s:.1f}s){'' if r.passed else ' ' + '; '.join(r.failures)}", flush=True)
        results.append(r)

    if args.stage in ("all", "stress"):
        print(f"[stress] {args.stress_rounds} rounds ...", flush=True)
        r = stress_case(args, args.stress_rounds, qemu_argv, raw_dir)
        print(f"[stress] {r.name}: {'PASS' if r.passed else 'FAIL'} "
              f"({r.elapsed_s:.1f}s){'' if r.passed else ' ' + '; '.join(r.failures)}", flush=True)
        results.append(r)
        (out_root / "stress20.json").write_text(
            json.dumps(r.as_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
        )

    overall = bool(results) and all(r.passed for r in results)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "protocol_version": "1.0",
        "tag": tag,
        "qemu_argv": qemu_argv,
        "kernel": args.kernel,
        "count": args.count,
        "stages": [r.as_dict() for r in results],
        "overall_pass": overall,
        "wall_clock_s": round(time.monotonic() - started, 2),
    }
    (out_root / "verification.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    # keep a stable pointer for the analysis stage
    if overall:
        (out_root / "latest_tag.txt").write_text(tag, encoding="utf-8")

    print(json.dumps({"overall_pass": overall, "tag": tag,
                      "cases": {r.name: r.passed for r in results}}, indent=2))
    return 0 if overall else 1


if __name__ == "__main__":
    raise SystemExit(main())
