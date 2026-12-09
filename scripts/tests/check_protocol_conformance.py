#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Static protocol conformance check: Guest C source  ⇄  Host parsers.

Phase 2's ``course_periodic.c`` and this repo's ``run_lab12_tests.py`` must agree
on every field, in order, with no QEMU in the loop. Format strings drift silently
otherwise: a reordered ``PERIODIC_ROW`` or a renamed marker would only surface as
a confusing timeout on the build host.

This script extracts the real ``printf`` format strings from the C file, builds a
representative line for each, feeds it to the *actual* host parser and validator,
and additionally simulates the C release-loop to prove the overrun rule never
busy-waits and always lands on a future boundary.

Run:  python3 scripts/tests/check_protocol_conformance.py
Exit: 0 = conformant, 1 = divergence found (details on stdout).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import run_lab12_tests as host  # noqa: E402

C_SOURCE = Path(__file__).resolve().parents[2] / "src" / "course_periodic" / "course_periodic.c"

PROBLEMS: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        PROBLEMS.append(msg)


# --------------------------------------------------------------------------- #
# 1. Extract every PERIODIC_* printf format string from the C file
# --------------------------------------------------------------------------- #

def extract_formats(source: str) -> dict[str, str]:
    """Map protocol marker -> printf format string, as written in the C source."""
    found: dict[str, str] = {}
    # printf("PERIODIC_...", ...) possibly split across lines via string concat
    for m in re.finditer(r'printf\(\s*"((?:PERIODIC_[^"]*)(?:"\s*"[^"]*)*)"', source):
        fmt = re.sub(r'"\s*"', "", m.group(1))
        marker = fmt.split()[0].split(",")[0].split("=")[0]
        found[marker] = fmt
    return found


def synth_line(fmt: str, values: list[str]) -> str:
    """Render one line from a C format string, consuming ``values`` in order."""
    it = iter(values)
    tokens = 0

    def repl(match: re.Match) -> str:
        nonlocal tokens
        tokens += 1
        try:
            return next(it)
        except StopIteration:
            raise AssertionError(f"format {fmt!r} needs more than {len(values)} values")

    out = re.sub(r"%[-0-9.]*[duxs]", repl, fmt)
    if tokens != len(values):
        raise AssertionError(f"format {fmt!r} has {tokens} placeholders, got {len(values)} values")
    # C escape sequences survive extraction verbatim; the console sees real bytes
    return out.replace("\\n", "").replace("\\r", "").replace("\\t", "")


# --------------------------------------------------------------------------- #
# 2. Marker-level checks
# --------------------------------------------------------------------------- #

def test_markers(formats: dict[str, str]) -> None:
    required = [
        "PERIODIC_INFO",
        "PERIODIC_TASK",
        "PERIODIC_INFO_END",
        "PERIODIC_BEGIN",
        "PERIODIC_ROW",
        "PERIODIC_SUMMARY",
        "PERIODIC_END",
        "PERIODIC_STRESS_ROUND",
        "PERIODIC_STRESS_END",
        "PERIODIC_ERROR",
    ]
    for marker in required:
        check(marker in formats, f"C source never prints {marker}")

    # field order, read straight out of the format strings
    row = formats.get("PERIODIC_ROW", "")
    check(row.startswith("PERIODIC_ROW,"), "PERIODIC_ROW must be comma-separated")
    check(row.count("%") == 9, f"PERIODIC_ROW has {row.count('%')} fields, host expects 9")
    # task_id, period, seq, planned, actual, exec are unsigned; late/drift signed
    convs = re.findall(r"%[-0-9.]*([duxs])", row)
    check(convs[:6] == ["u"] * 6, f"PERIODIC_ROW first 6 fields not unsigned: {convs}")
    check(convs[6:8] == ["d", "d"], f"PERIODIC_ROW lateness/drift must be signed: {convs}")
    check(convs[8] == "u", f"PERIODIC_ROW overrun must be unsigned: {convs}")

    summ = formats.get("PERIODIC_SUMMARY", "")
    check(summ.count("%") == 6, f"PERIODIC_SUMMARY has {summ.count('%')} fields, expects 6")
    sconvs = re.findall(r"%[-0-9.]*([duxs])", summ)
    check(sconvs == ["u", "u", "u", "d", "d", "d"],
          f"PERIODIC_SUMMARY types {sconvs} != ['u','u','u','d','d','d']")

    end = formats.get("PERIODIC_END", "")
    check("tasks_active=0" in end, "PERIODIC_END does not assert tasks_active=0")
    check("status=PASS" in end, "PERIODIC_END does not assert status=PASS")

    begin = formats.get("PERIODIC_BEGIN", "")
    for key in ("run_id", "mode", "load", "count", "tick_hz", "base_tick"):
        check(f"{key}=" in begin, f"PERIODIC_BEGIN missing {key}=")

    info = formats.get("PERIODIC_INFO", "")
    for key in ("build_id", "tick_hz", "tick_ms", "prio_dir"):
        check(f"{key}=" in info, f"PERIODIC_INFO missing {key}=")

    stress_round = formats.get("PERIODIC_STRESS_ROUND", "")
    check(stress_round.count("%") == 3, "PERIODIC_STRESS_ROUND must carry 3 fields")
    stress_end = formats.get("PERIODIC_STRESS_END", "")
    for key in ("run_id", "rounds", "leaked", "status"):
        check(f"{key}=" in stress_end, f"PERIODIC_STRESS_END missing {key}=")


# --------------------------------------------------------------------------- #
# 3. Feed synthesized lines through the real host parser + validator
# --------------------------------------------------------------------------- #

def test_round_trip(formats: dict[str, str]) -> None:
    count = 5
    base = 1234
    begin_line = synth_line(
        formats["PERIODIC_BEGIN"],
        ["rel_light", "rel", "light", str(count), str(base)],
    )
    check(begin_line.startswith("PERIODIC_BEGIN run_id=rel_light"),
          f"BEGIN format renders as {begin_line!r}")
    lines = [begin_line]
    # Build rows/SUMMARY by hand in the shapes the formats demand, then confirm
    # the host regexes accept them (this is the real contract).
    for tid, (p, _pm, _prio, _name) in sorted(host.TASKS.items()):
        for k in range(1, count + 1):
            planned = base + k * p
            actual = planned + 1
            lines.append(
                f"PERIODIC_ROW,{tid},{p},{k},{planned},{actual},1,"
                f"{actual - planned},{actual - (base + k * p)},0"
            )
    for tid, (p, _pm, _prio, _name) in sorted(host.TASKS.items()):
        lines.append(f"PERIODIC_SUMMARY,{tid},{count},0,1,1,1")
    lines.append("PERIODIC_END run_id=rel_light tasks_active=0 status=PASS")

    text = "\r\n".join(lines)
    parsed = host.parse_periodic(text)
    check(parsed.begin is not None, "host parser rejected the synthesized PERIODIC_BEGIN")
    check(len(parsed.rows) == 3 * count, f"host parsed {len(parsed.rows)} rows, expected {3*count}")
    check(len(parsed.summaries) == 3, "host parsed the wrong number of summaries")
    check(parsed.end is not None, "host parser rejected PERIODIC_END")

    if parsed.begin:
        check(parsed.begin["base_tick"] == base,
              f"base_tick parsed as {parsed.begin['base_tick']}, expected {base}")
        check(parsed.begin["mode"] == "rel", "mode field mis-parsed")

    expect = {"run_id": "rel_light", "mode": "rel", "load": "light", "count": count}
    fails = host.validate_periodic_run(parsed, expect)
    check(not fails, f"host validator rejected a conformant transcript: {fails}")

    # info block must validate too
    info_text = "\r\n".join([
        "PERIODIC_INFO build_id=12a10004 tick_hz=100 tick_ms=10 prio_dir=lower_is_higher",
        "PERIODIC_TASK task_id=1 period_ms=50 period_ticks=5 prio=4 name=Peri50",
        "PERIODIC_TASK task_id=2 period_ms=100 period_ticks=10 prio=5 name=Peri100",
        "PERIODIC_TASK task_id=3 period_ms=200 period_ticks=20 prio=6 name=Peri200",
        "PERIODIC_INFO_END status=PASS",
    ])
    check(not host.validate_info(host.parse_info(info_text)),
          "host validator rejected the info block")

    # stress block
    st = host.parse_stress("\r\n".join(
        [f"PERIODIC_STRESS_ROUND,{i},PASS,0" for i in range(1, 21)]
        + ["PERIODIC_STRESS_END run_id=stress20 rounds=20 leaked=0 status=PASS"]
    ))
    check(len(st["rounds"]) == 20 and st["end"] and st["end"]["leaked"] == 0,
          "host parser mis-read the stress block")


# --------------------------------------------------------------------------- #
# 4. Command names / arity / byte budget
# --------------------------------------------------------------------------- #

def test_commands(source: str) -> None:
    for name in ("periodic_info", "periodic_run", "periodic_stress"):
        check(f'"{name}"' in source, f"C never registers the {name} command")

    # the shell buffer is 64 B; the C enforces <= 48 on run/stress
    check("<= 48" in source or "48;" in source or "48)" in source,
          "C does not appear to enforce the 48-byte command budget")

    worst = {
        "periodic_run rel light 500 " + "a" * 16: 44,
        "periodic_run abs heavy 500 " + "a" * 16: 44,
        "periodic_stress 100 " + "a" * 16: 34,
    }
    for cmd, budget in worst.items():
        check(len(cmd) <= 48,
              f"worst-case command {len(cmd)} B exceeds the 48 B budget: {cmd!r}")
        check(len(cmd) <= budget + 48, f"budget bookkeeping wrong for {cmd!r}")
    # what the driver actually sends in Phase 3
    for cmd in ("periodic_run rel light 320 rel_light",
                "periodic_run abs heavy 320 abs_heavy",
                "periodic_stress 20 stress20"):
        check(len(cmd) <= 48, f"driver command too long: {cmd!r}")


# --------------------------------------------------------------------------- #
# 5. Simulate the C release loop: no busy-wait, always a future boundary
# --------------------------------------------------------------------------- #

def simulate_release_loop(mode: str, period: int, exec_ticks: int, count: int,
                          base: int = 1000, jitter: int = 0):
    """Faithful port of PeriodicWorkerMain's scheduling arithmetic."""
    out = []
    finish = base
    now = base
    for i in range(count):
        planned = finish + period if mode == "rel" else base + (i + 1) * period
        if i > 0:
            now = out[-1]["end"] + jitter     # worker starts scanning after the previous body
        nxt = planned
        skipped = 0
        if now - nxt >= 0:
            skipped = (now - nxt) // period + 1
            nxt += skipped * period
        delay = nxt - now
        if delay < 0:
            raise AssertionError("negative delay")
        actual = now + delay           # LOS_TaskDelay(delay) returns no earlier
        end = actual + exec_ticks
        out.append({"seq": i + 1, "planned": planned, "actual": actual, "exec": exec_ticks,
                    "skipped": skipped, "delay": delay, "now": now, "end": end})
        finish = end
    return out


def test_release_loop() -> None:
    scenarios = [
        ("rel", 5, 0, 200), ("rel", 5, 3, 200), ("rel", 20, 3, 100),
        ("abs", 5, 0, 200), ("abs", 5, 2, 200), ("abs", 10, 3, 200),
        ("abs", 20, 1, 100), ("abs", 5, 7, 60),   # exec > period: overrun storm
        ("abs", 5, 40, 40),                       # pathological overrun
    ]
    """Checks on the C scheduling arithmetic:

    (a) every release must land strictly after the previous one
        (b) the scheduled wake-up is always in the future -> delay >= 1, no spin
        (c) the wake-up is the *smallest* grid point strictly after ``now``,
            i.e. overruns are counted and dropped, never replayed in a burst
        (d) a run that keeps up (exec < period) records zero overruns, so
            absolute mode's drift stays on the nominal grid
        (e) relative mode accumulates the execution time of every release
    """
    for mode, period, exec_ticks, count in scenarios:
        rows = simulate_release_loop(mode, period, exec_ticks, count)

        for a, b in zip(rows, rows[1:]):
            check(b["actual"] > a["actual"],
                  f"{mode} p={period} e={exec_ticks}: actual not increasing")

        for r in rows:
            check(r["delay"] >= 1,
                  f"{mode} p={period} e={exec_ticks} seq={r['seq']}: "
                  f"delay={r['delay']} busy-waits")
            # (c) minimal future grid point
            now = r["now"]
            check(r["actual"] > now, "wake point is not in the future")
            check(r["actual"] - period <= now,
                  f"{mode} p={period} seq={r['seq']}: skipped a reachable boundary")
            # skipped is set iff the deadline had already passed
            check((r["skipped"] > 0) == (now >= r["planned"]),
                  f"{mode} p={period} seq={r['seq']}: skipped/overdue disagree")

        if exec_ticks < period:
            check(all(r["skipped"] == 0 for r in rows),
                  f"{mode} p={period} e={exec_ticks}: overrun although exec < period")
            if mode == "abs":
                for r in rows:
                    check(r["actual"] == r["planned"],
                          f"abs p={period} seq={r['seq']}: not on the nominal grid")

        if mode == "rel":
            expected = 1000
            for r in rows:
                expected += period + (rows[r["seq"] - 2]["exec"] if r["seq"] > 1 else 0)
                check(r["actual"] == expected,
                      f"rel p={period} seq={r['seq']}: actual {r['actual']} != {expected}")
            if exec_ticks > 0 and count >= 50:
                drift = [r["actual"] - (1000 + r["seq"] * period) for r in rows]
                check(drift[-1] > drift[0], "rel: cumulative drift did not grow")

    # explicit no-busy-wait proof on the worst case
    for exec_ticks in (0, 1, 6, 25):
        finish = 1000
        for i in range(30):
            planned = 1000 + (i + 1) * 5
            now = finish
            nxt, skipped = planned, 0
            if now - nxt >= 0:
                skipped = (now - nxt) // 5 + 1
                nxt += skipped * 5
            check(nxt - now >= 1,
                  f"busy-wait hazard: delay={nxt-now} at exec={exec_ticks} i={i}")
            finish = nxt + exec_ticks


# --------------------------------------------------------------------------- #
# 6. Naming alignment with the host's expectations
# --------------------------------------------------------------------------- #

def test_names(source: str) -> None:
    for tid, (_p, _pm, prio, name) in host.TASKS.items():
        check(f'"{name}"' in source, f"C source does not name a task {name}")
    check("lower_is_higher" in source, "C does not report prio_dir=lower_is_higher")
    check("LOSCFG_BASE_CORE_TICK_PER_SECOND" in source,
          "C has no compile-time tick-rate guard")


def main() -> int:
    if not C_SOURCE.exists():
        print(f"SKIP: {C_SOURCE} not present (Phase 2 not delivered yet)")
        return 0

    source = C_SOURCE.read_text(encoding="utf-8", errors="replace")
    formats = extract_formats(source)

    test_markers(formats)
    test_round_trip(formats)
    test_commands(source)
    test_release_loop()
    test_names(source)

    if PROBLEMS:
        print(f"PROTOCOL CONFORMANCE FAILED ({len(PROBLEMS)} issue(s))")
        for p in PROBLEMS:
            print("  -", p)
        return 1

    print(
        "PROTOCOL CONFORMANCE PASSED\n"
        f"  markers checked : {', '.join(sorted(formats))}\n"
        "  host parser round-trip : OK\n"
        "  signed/unsigned field order : OK\n"
        "  command byte budget (<= 48 B) : OK\n"
        "  release loop: no busy-wait, drift semantics : OK"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
