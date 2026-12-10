#!/usr/bin/env python3
"""Generate web/data.js for the Lab 12 offline dashboard.

Reads ONLY these real measurement artifacts (relative to lab12_deliverables/):
  - data/summary.json          (host-side recomputed statistics)
  - data/verification.json     (9-stage QEMU verification record)
  - data/stress20.json         (20-round create/destroy stress record)
  - data/csv/{rel_light,rel_heavy,abs_light,abs_heavy}.csv  (3,840 Guest rows)
  - README.md                  (OHOS_Image SHA-256 + group members only)

Emits web/data.js defining ``window.LAB12_DATA = {...}`` so that
web/index.html works unchanged over file:// (double-click) and on
GitHub Pages, with zero fetch()/CORS and zero external dependencies.

Field-whitelisted by design: absolute build paths, QEMU argv and figure
paths present in the source JSON are never copied into the web bundle.
The script fails loudly if row counts / cross-checks disagree, or if any
forbidden pattern (IP address, absolute path, secret marker) appears in
the emitted payload.

Usage (from lab12_deliverables/):
    python scripts/build_web_data.py
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # lab12_deliverables/
DATA_DIR = ROOT / "data"
CSV_DIR = DATA_DIR / "csv"
OUT_PATH = ROOT / "web" / "data.js"

COMBOS = ("rel_light", "rel_heavy", "abs_light", "abs_heavy")
TASK_LABEL = {1: "T50", 2: "T100", 3: "T200"}

# Metric fields copied (whitelist) from summary.json per task.
METRIC_FIELDS = (
    "task_id", "period_ticks", "period_ms", "count", "overruns",
    "drift_initial", "drift_final", "drift_abs_max", "drift_mean",
    "drift_rate_per_release", "drift_rate_ms_per_s",
    "late_min", "late_max", "late_mean", "late_p50", "late_p95", "late_p99",
    "exec_mean", "exec_max", "exec_p95", "utilization",
)


def fail(msg: str) -> None:
    print(f"build_web_data: ERROR: {msg}", file=sys.stderr)
    raise SystemExit(1)


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def r6(x):
    """Round floats to 6dp for a tidy deterministic payload (formatting only)."""
    if isinstance(x, float):
        return round(x, 6)
    return x


def least_squares_slope(xs, ys) -> float:
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return 0.0
    return num / den


def load_csv_series(combo: str):
    """Return {task_id: {col: [ints]}} with seq sorted 1..320, fully checked."""
    path = CSV_DIR / f"{combo}.csv"
    if not path.is_file():
        fail(f"missing CSV: {path}")
    per_task: dict[int, dict[str, list[int]]] = {1: {}, 2: {}, 3: {}}
    cols = ("seq", "planned_tick", "actual_tick", "exec_ticks",
            "lateness_ticks", "drift_ticks", "overrun")
    tmp: dict[int, list[dict]] = {1: [], 2: [], 3: []}
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            tid = int(row["task_id"])
            tmp[tid].append({c: int(row[c]) for c in cols})
    for tid, rows in tmp.items():
        rows.sort(key=lambda r: r["seq"])
        if [r["seq"] for r in rows] != list(range(1, 321)):
            fail(f"{combo} task {tid}: seq is not exactly 1..320")
        per_task[tid] = {c: [r[c] for r in rows] for c in cols}
        # period_ticks must be constant within a task series
        # (checked against summary below via period consistency)
    return per_task


def parse_readme_metadata(readme_text: str):
    """Extract OHOS_Image SHA-256 and the 3 group members from README.md."""
    # README writes: **`OHOS_Image` SHA-256**：`<64-hex>` (fullwidth colon).
    m = re.search(r"OHOS_Image` SHA-256\*\*[^`]{0,4}`([0-9a-f]{64})`", readme_text)
    if not m:
        # Fallback: the first 64-hex digest occurring after 'OHOS_Image'
        idx = readme_text.find("OHOS_Image")
        m2 = re.search(r"([0-9a-f]{64})", readme_text[idx:idx + 400]) if idx >= 0 else None
        if not m2:
            fail("could not find OHOS_Image SHA-256 in README.md")
        sha = m2.group(1)
    else:
        sha = m.group(1)

    members = re.findall(
        r"\|\s*\*\*(.+?)\*\*\s*\|\s*([0-9A-Za-z]{10,})\s*\|\s*([\d.]+%)\s*\|",
        readme_text,
    )
    members = [{"name": n.strip(), "id": i.strip(), "share": s.strip()}
               for n, i, s in members]
    if len(members) != 3:
        fail(f"expected 3 group members in README.md, found {len(members)}: {members}")
    return sha, members


def main() -> int:
    summary = json.loads((DATA_DIR / "summary.json").read_text(encoding="utf-8"))
    verification = json.loads((DATA_DIR / "verification.json").read_text(encoding="utf-8"))
    stress = json.loads((DATA_DIR / "stress20.json").read_text(encoding="utf-8"))
    readme_text = (ROOT / "README.md").read_text(encoding="utf-8")

    ohos_sha, members = parse_readme_metadata(readme_text)

    # --- sanity anchors from README (platform facts shown on the page) ---
    for anchor in ("RV32IMAC", "128 MiB", "QEMU 6.2.0", "100 Hz"):
        if anchor not in readme_text:
            fail(f"README.md platform anchor missing: {anchor}")

    combos_out: dict[str, dict] = {}
    metrics_rows: list[dict] = []
    total_rows = 0

    for combo in COMBOS:
        if combo not in summary["combinations"]:
            fail(f"summary.json missing combination {combo}")
        src = summary["combinations"][combo]
        series_by_task = load_csv_series(combo)

        tasks_out: dict[str, dict] = {}
        # Wall-clock moment when T50 finishes: its last planned_tick.
        t50_exit_tick = max(series_by_task[1]["planned_tick"])

        for tid in (1, 2, 3):
            if str(tid) not in src["tasks"]:
                fail(f"summary.json {combo} missing task {tid}")
            t = src["tasks"][str(tid)]
            s = series_by_task[tid]

            # --- integrity: recompute from CSV, compare with summary ---
            if t["count"] != len(s["seq"]):
                fail(f"{combo} T{tid}: count mismatch summary={t['count']} csv={len(s['seq'])}")
            if t["drift_final"] != s["drift_ticks"][-1]:
                fail(f"{combo} T{tid}: drift_final mismatch summary={t['drift_final']} csv={s['drift_ticks'][-1]}")
            if t["late_max"] != max(s["lateness_ticks"]):
                fail(f"{combo} T{tid}: late_max mismatch")
            if t["overruns"] != sum(s["overrun"]):
                fail(f"{combo} T{tid}: overruns mismatch")
            if t["period_ms"] != {1: 50, 2: 100, 3: 200}[tid]:
                fail(f"{combo} T{tid}: unexpected period_ms {t['period_ms']}")

            # First seq whose planned_tick reaches T50's final planned tick
            # (wall-clock aligned "T50 exit" marker for this task's axis).
            exit_seq = next(
                (sq for sq, pt in zip(s["seq"], s["planned_tick"]) if pt >= t50_exit_tick),
                None,
            )

            metric = {k: r6(t[k]) for k in METRIC_FIELDS}
            tasks_out[str(tid)] = {
                "task_id": tid,
                "label": TASK_LABEL[tid],
                "period_ticks": r6(t["period_ticks"]),
                "period_ms": t["period_ms"],
                "metrics": metric,
                "t50_exit_seq": exit_seq,
                "series": {
                    "seq": s["seq"],
                    "planned": s["planned_tick"],
                    "actual": s["actual_tick"],
                    "exec": s["exec_ticks"],
                    "late": s["lateness_ticks"],
                    "drift": s["drift_ticks"],
                    "overrun": s["overrun"],
                },
            }
            metrics_rows.append({
                "combo": combo,
                "mode": src["mode"],
                "load": src["load"],
                "task_id": tid,
                "label": TASK_LABEL[tid],
                **metric,
            })

        combos_out[combo] = {
            "run_id": combo,
            "mode": src["mode"],
            "load": src["load"],
            "base_tick": src["base_tick"],
            "total_rows": src["total_rows"],
            "utilization_sum": r6(src["aggregate"]["utilization_sum"]),
            "total_overruns": src["aggregate"]["total_overruns"],
            "worst_p95_late_ticks": r6(src["aggregate"]["worst_p95_late_ticks"]),
            "worst_max_late_ticks": src["aggregate"]["worst_max_late_ticks"],
            "tasks": tasks_out,
        }
        total_rows += src["total_rows"]

    if total_rows != 3840:
        fail(f"total rows {total_rows} != 3840")
    csv_rows = sum(len(combos_out[c]["tasks"]["1"]["series"]["seq"]) * 3 for c in COMBOS)
    if csv_rows != 3840:
        fail(f"CSV rows {csv_rows} != 3840")

    # --- annotations computed directly from the CSV series ---
    ah_t200 = combos_out["abs_heavy"]["tasks"]["3"]["series"]
    late_le80 = [(sq, v) for sq, v in zip(ah_t200["seq"], ah_t200["late"])
                 if v > 0 and sq <= 80]
    late_gt80 = [(sq, v) for sq, v in zip(ah_t200["seq"], ah_t200["late"])
                 if v > 0 and sq > 80]

    rel_heavy_slopes = {}
    for tid in (1, 2, 3):
        d = combos_out["rel_heavy"]["tasks"][str(tid)]["series"]["drift"]
        seq = combos_out["rel_heavy"]["tasks"][str(tid)]["series"]["seq"]
        seg = lambda lo, hi: least_squares_slope(  # noqa: E731
            [s for s in seq if lo <= s <= hi],
            [d[s - 1] for s in seq if lo <= s <= hi],
        )
        rel_heavy_slopes[str(tid)] = {
            "label": TASK_LABEL[tid],
            "slope_1_160": seg(1, 160),
            "slope_161_320": seg(161, 320),
            "drift_at_160": d[159],
            "drift_final": d[319],
        }

    # --- verification: whitelist only (no argv / paths anywhere) ---
    stages = verification["stages"]
    coldboots = [
        {"name": s["name"], "pass": bool(s["pass"]), "elapsed_s": s["elapsed_s"],
         "build_id": s.get("build_id"), "baseline_seen": bool(s.get("baseline_seen")),
         "baseline_pass": bool(s.get("baseline_pass"))}
        for s in stages if s["name"].startswith("coldboot")
    ]
    neg_stage = next((s for s in stages if s["name"] == "negative"), None)
    if neg_stage is None:
        fail("verification.json missing negative stage")
    probes = [
        {"command": p["command"], "rejected": bool(p["rejected"]),
         "started_run": bool(p["started_run"]), "pass": bool(p["pass"])}
        for p in neg_stage["probes"]
    ]
    stages_out = [
        {"name": s["name"], "pass": bool(s["pass"]), "elapsed_s": s["elapsed_s"]}
        for s in stages
    ]
    build_ids = {s.get("build_id") for s in stages if s.get("build_id")}
    if build_ids != {"12a10004"}:
        fail(f"unexpected build_id set in verification.json: {build_ids}")

    # --- stress: from stress20.json, cross-checked vs summary.json ---
    ssum = summary["stress"]
    if (ssum["leaked"], ssum["rounds"], ssum["pass"]) != (
            stress["leaked"], stress["rounds"], bool(stress["pass"])):
        fail("stress20.json disagrees with summary.json stress block")
    rounds_observed = [
        {"round": int(r["round"]), "status": r["status"],
         "active_after": int(r["active_after"])}
        for r in stress["rounds_observed"]
    ]

    # --- provenance hashes of the exact source files used ---
    source_files = []
    for rel in ("data/summary.json", "data/verification.json", "data/stress20.json",
                "data/csv/rel_light.csv", "data/csv/rel_heavy.csv",
                "data/csv/abs_light.csv", "data/csv/abs_heavy.csv", "README.md"):
        p = ROOT / rel
        source_files.append({"path": rel, "bytes": p.stat().st_size,
                             "sha256": sha256_of(p)})

    payload = {
        "meta": {
            "title": "实验 12：OpenHarmony 周期任务调度与抖动分析",
            "protocol_version": summary["protocol_version"],
            "tick_ms": summary["tick_ms"],
            "tick_hz": 100,
            "build_id": "12a10004",
            "ohos_image_sha256": ohos_sha,
            "generated_by": "scripts/build_web_data.py",
            "total_rows": total_rows,
            "cross_check_all_ok": bool(summary["cross_check_all_ok"]),
            "calibration_ok": bool(summary["calibration_ok"]),
            "percentile_method": summary["percentile_method"],
            "source_files": source_files,
        },
        "platform": {
            "os": "OpenHarmony LiteOS-M",
            "machine": "RISC-V32 QEMU virt",
            "memory": "128 MiB",
            "isa": "RV32IMAC",
            "qemu": "QEMU 6.2.0",
            "tick_hz": 100,
            "tick_ms": summary["tick_ms"],
        },
        "combos": combos_out,
        "metrics": metrics_rows,
        "stress": {
            "pass": bool(stress["pass"]),
            "elapsed_s": stress["elapsed_s"],
            "rounds": stress["rounds"],
            "leaked": stress["leaked"],
            "leftover_tasks": list(stress["leftover_tasks"]),
            "rounds_observed": rounds_observed,
        },
        "verification": {
            "overall_pass": bool(verification["overall_pass"]),
            "wall_clock_s": verification["wall_clock_s"],
            "count": verification["count"],
            "stages": stages_out,
            "coldboots": coldboots,
            "negative": {"pass": bool(neg_stage["pass"]),
                         "elapsed_s": neg_stage["elapsed_s"], "probes": probes},
        },
        "annotations": {
            "abs_heavy_t200_late_le80_count": len(late_le80),
            "abs_heavy_t200_late_le80_values": sorted({v for _, v in late_le80}),
            "abs_heavy_t200_late_gt80": [
                {"seq": sq, "late_ticks": v} for sq, v in late_gt80],
            "rel_heavy_slopes": rel_heavy_slopes,
        },
        "members": members,
    }

    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # ensure_ascii=False keeps Chinese readable in-source; the file is UTF-8
    # and index.html declares <meta charset="utf-8"> before loading data.js.

    # Detector patterns are assembled from fragments on purpose: the literal
    # needles must never appear in this source file (they would trip naive
    # secret scanners and pollute the privacy scan), while still matching
    # the same bad strings in the generated payload.
    _opt = "/" + "opt" + "/"
    _kb = "kernel" + "build"
    _pk = "PRIVATE" + " " + "KEY"
    _pw1 = "pass" + "word"
    _pw2 = "pass" + "wd"
    _sk = "secret" + "_" + "key"
    forbidden = [
        (r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "IPv4-like address"),
        (re.escape(_opt), "absolute build path"),
        (r"[A-Za-z]:\\", "Windows absolute path"),
        (re.escape(_kb), "build-tree path fragment"),
        (r"BEGIN [A-Z ]*" + re.escape(_pk), "private key marker"),
        (r"(?i)\b(" + _pw1 + "|" + _pw2 + "|" + _sk + r")\s*[:=]", "secret assignment"),
    ]
    for pat, label in forbidden:
        if re.search(pat, body):
            fail(f"forbidden pattern in payload: {label} ({pat})")

    header = (
        "// Lab 12 dashboard data — GENERATED by scripts/build_web_data.py\n"
        "// Sources: data/summary.json, data/verification.json, data/stress20.json,\n"
        "//           data/csv/*.csv (3,840 real Guest rows), README.md (SHA/members)\n"
        "// Regenerate: python scripts/build_web_data.py   (from lab12_deliverables/)\n"
        "// Do not edit by hand.\n"
    )
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(header + "window.LAB12_DATA = " + body + ";\n", encoding="utf-8")

    npass = sum(1 for s in stages_out if s["pass"])
    print(f"build_web_data: wrote {OUT_PATH.relative_to(ROOT)} "
          f"({OUT_PATH.stat().st_size} bytes)")
    print(f"  combos={list(combos_out)} total_rows={total_rows} "
          f"stages_pass={npass}/{len(stages_out)} probes={len(probes)} "
          f"stress_rounds={len(rounds_observed)} leaked={stress['leaked']}")
    print(f"  abs_heavy T200 late<=80: {len(late_le80)} (values {sorted({v for _, v in late_le80})}), "
          f"late>80: {late_gt80}")
    for tid, s in rel_heavy_slopes.items():
        print(f"  rel_heavy {s['label']}: slope 1-160={s['slope_1_160']:.2f} "
              f"161-320={s['slope_161_320']:.2f} tk/rel, drift_final={s['drift_final']}")
    print(f"  members={[m['id'] for m in members]} ohos_sha={ohos_sha[:12]}...{ohos_sha[-4:]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
