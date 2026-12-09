#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lab 12 independent statistical recomputation, tabulation and plotting.

Reads ``data/csv/<run_id>.csv`` (columns per ``docs/protocol_spec.md`` §6),
recomputes every metric from primary columns only, and emits:

  data/summary.json                  machine-readable results
  data/tables/summary_<combo>.csv    per-task table, one file per combination
  data/tables/summary_all.csv        flat table across all combinations
  data/tables/tables.md              report-ready markdown tables
  data/tables/comparison.md          identical copy under a stable alias
  figures/fig1_drift.png|svg         cumulative drift vs release sequence
  figures/fig2_jitter.png|svg        lateness / jitter comparison
  figures/fig3_overrun_stress.png|svg overrun + exec profile + stress summary

Design notes
------------
* Percentiles use the **linear interpolation** definition from the course guide
  Ch. 7:  pos = 1 + (n - 1) * p, with 1-based positions. This is the same as
  numpy's default ``method="linear"`` / Excel ``PERCENTILE.INC``.
* Nothing from the Guest's own SUMMARY lines is used as an input; those live in
  ``*.meta.json`` and are only compared against, never trusted.
* ``--self-test`` fabricates a temporary synthetic dataset in a scratch
  directory and deletes it afterwards, so ``data/`` stays clean for real runs.

Usage:
    python3 scripts/analyze_lab12.py                       # analyse data/
    python3 scripts/analyze_lab12.py --data data --figures figures
    python3 scripts/analyze_lab12.py --self-test
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

TICK_MS = 10.0
TASKS: Dict[int, Tuple[int, str]] = {1: (5, "50 ms"), 2: (10, "100 ms"), 3: (20, "200 ms")}
TASK_SHORT = {1: "T50", 2: "T100", 3: "T200"}
COMBOS: Tuple[Tuple[str, str], ...] = (
    ("rel", "light"),
    ("rel", "heavy"),
    ("abs", "light"),
    ("abs", "heavy"),
)
COMBO_LABEL = {
    ("rel", "light"): "Relative / Light",
    ("rel", "heavy"): "Relative / Heavy",
    ("abs", "light"): "Absolute / Light",
    ("abs", "heavy"): "Absolute / Heavy",
}
CSV_FIELDS = (
    "task_id",
    "period_ticks",
    "seq",
    "planned_tick",
    "actual_tick",
    "exec_ticks",
    "lateness_ticks",
    "drift_ticks",
    "overrun",
)

# --- matplotlib is optional at import time so --self-test works anywhere -----
_MPL = None


def _mpl():
    global _MPL
    if _MPL is None:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        plt.rcParams.update(
            {
                "figure.dpi": 130,
                "savefig.dpi": 200,
                "font.size": 9,
                "axes.titlesize": 10,
                "axes.labelsize": 9,
                "axes.grid": True,
                "grid.alpha": 0.35,
                "grid.linewidth": 0.6,
                "axes.spines.top": False,
                "axes.spines.right": False,
                "legend.frameon": False,
                "legend.fontsize": 8,
                "figure.autolayout": False,
            }
        )
        _MPL = plt
    return _MPL


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #

@dataclass
class TaskSeries:
    task_id: int
    period_ticks: int
    seq: List[int] = field(default_factory=list)
    planned: List[int] = field(default_factory=list)
    actual: List[int] = field(default_factory=list)
    exec_: List[int] = field(default_factory=list)
    overrun: List[int] = field(default_factory=list)

    def lateness(self) -> List[int]:
        return [a - p for a, p in zip(self.actual, self.planned)]

    def drift(self, base_tick: int) -> List[int]:
        return [a - (base_tick + s * self.period_ticks) for a, s in zip(self.actual, self.seq)]


@dataclass
class Combo:
    run_id: str
    mode: str
    load: str
    base_tick: int
    tasks: Dict[int, TaskSeries] = field(default_factory=dict)
    meta: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Statistics primitives
# --------------------------------------------------------------------------- #

def mean(xs: Sequence[float]) -> Optional[float]:
    return sum(xs) / len(xs) if xs else None


def percentile_linear(values: Sequence[float], p: float) -> Optional[float]:
    """Percentile with linear interpolation on 1-based positions.

    pos = 1 + (n - 1) * p  (p in [0, 1]); value = v[i] + frac * (v[i+1] - v[i])
    Identical to numpy default / Excel PERCENTILE.INC.
    """
    if not values:
        return None
    if not 0.0 <= p <= 1.0:
        raise ValueError("p must be in [0, 1]")
    data = sorted(values)
    n = len(data)
    if n == 1:
        return float(data[0])
    pos = 1.0 + (n - 1) * p
    lo = int(math.floor(pos))
    frac = pos - lo
    if lo >= n:
        return float(data[-1])
    if frac == 0.0:
        return float(data[lo - 1])
    a, b = data[lo - 1], data[lo]
    return float(a + frac * (b - a))


def linear_fit(xs: Sequence[float], ys: Sequence[float]) -> Tuple[float, float]:
    """Least-squares slope/intercept; used for drift rate (ticks per release)."""
    n = len(xs)
    if n < 2:
        return 0.0, float(ys[0]) if ys else 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return 0.0, my
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    return slope, my - slope * mx


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #

def load_combo(csv_path: Path, meta_path: Optional[Path] = None) -> Optional[Combo]:
    mode, _, load = csv_path.stem.partition("_")
    meta: dict = {}
    base_tick = 0
    if meta_path and meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            base_tick = int(meta.get("base_tick") or 0)
            mode = meta.get("mode", mode) or mode
            load = meta.get("load", load) or load
        except (json.JSONDecodeError, ValueError, TypeError):
            meta = {}

    tasks: Dict[int, TaskSeries] = {}
    with csv_path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = [f for f in CSV_FIELDS if f not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"{csv_path.name}: missing columns {missing}")
        for rec in reader:
            tid = int(rec["task_id"])
            ts = tasks.setdefault(
                tid, TaskSeries(task_id=tid, period_ticks=int(rec["period_ticks"]))
            )
            ts.seq.append(int(rec["seq"]))
            ts.planned.append(int(rec["planned_tick"]))
            ts.actual.append(int(rec["actual_tick"]))
            ts.exec_.append(int(rec["exec_ticks"]))
            ts.overrun.append(int(rec["overrun"]))
    if not tasks:
        return None
    for ts in tasks.values():
        order = sorted(range(len(ts.seq)), key=lambda i: ts.seq[i])
        for name in ("seq", "planned", "actual", "exec_", "overrun"):
            seq_list = getattr(ts, name)
            setattr(ts, name, [seq_list[i] for i in order])
    return Combo(run_id=csv_path.stem, mode=mode, load=load, base_tick=base_tick,
                 tasks=tasks, meta=meta)


def discover_combos(data_dir: Path) -> List[Combo]:
    csv_dir = data_dir / "csv"
    if not csv_dir.is_dir():
        return []
    combos: List[Combo] = []
    for csv_path in sorted(csv_dir.glob("*.csv")):
        stem = csv_path.stem
        if stem.startswith(("summary", "comparison")):
            continue
        if not any(stem == f"{m}_{l}" for m, l in COMBOS) and "_" not in stem:
            continue
        combo = load_combo(csv_path, csv_dir / f"{stem}.meta.json")
        if combo:
            combos.append(combo)
    return combos


# --------------------------------------------------------------------------- #
# Metric computation
# --------------------------------------------------------------------------- #

def compute_task_metrics(combo: Combo, ts: TaskSeries) -> dict:
    late = ts.lateness()
    drift = ts.drift(combo.base_tick)
    n = len(ts.seq)
    slope, _intercept = linear_fit([float(s) for s in ts.seq], [float(d) for d in drift])
    span_ticks = ts.seq[-1] * ts.period_ticks if ts.seq else 0
    return {
        "task_id": ts.task_id,
        "period_ticks": ts.period_ticks,
        "period_ms": ts.period_ticks * int(TICK_MS),
        "count": n,
        "overruns": sum(ts.overrun),
        "overrun_rate": (sum(ts.overrun) / n) if n else None,
        # --- drift (ticks; also ms) ---
        "drift_initial": drift[0] if drift else None,
        "drift_final": drift[-1] if drift else None,
        "drift_abs_max": max((abs(d) for d in drift), default=None),
        "drift_mean": mean(drift),
        "drift_rate_per_release": slope,
        "drift_rate_ms_per_s": (
            (slope / (ts.period_ticks * TICK_MS) * 1000.0) if ts.period_ticks else None
        ),
        "drift_span_ticks": span_ticks,
        "drift_final_ms": (drift[-1] * TICK_MS) if drift else None,
        # --- lateness / jitter (ticks) ---
        "late_min": min(late) if late else None,
        "late_max": max(late) if late else None,
        "late_mean": mean(late),
        "late_p50": percentile_linear(late, 0.50),
        "late_p95": percentile_linear(late, 0.95),
        "late_p99": percentile_linear(late, 0.99),
        "late_span": (max(late) - min(late)) if late else None,
        "late_mean_ms": (mean(late) * TICK_MS) if late else None,
        "late_p95_ms": (
            percentile_linear(late, 0.95) * TICK_MS if late else None
        ),
        "late_max_ms": (max(late) * TICK_MS) if late else None,
        # --- execution profile ---
        "exec_mean": mean(ts.exec_),
        "exec_max": max(ts.exec_) if ts.exec_ else None,
        "exec_p95": percentile_linear(ts.exec_, 0.95),
        "utilization": (
            mean(ts.exec_) / ts.period_ticks if ts.exec_ and ts.period_ticks else None
        ),
    }


def compute_combo_metrics(combo: Combo) -> dict:
    per_task = {
        tid: compute_task_metrics(combo, ts) for tid, ts in sorted(combo.tasks.items())
    }
    util = [m["utilization"] for m in per_task.values() if m["utilization"] is not None]
    return {
        "run_id": combo.run_id,
        "mode": combo.mode,
        "load": combo.load,
        "base_tick": combo.base_tick,
        "total_rows": sum(m["count"] for m in per_task.values()),
        "tasks": per_task,
        "aggregate": {
            "utilization_sum": sum(util) if util else None,
            "total_overruns": sum(m["overruns"] for m in per_task.values()),
            "worst_p95_late_ticks": max(
                (m["late_p95"] for m in per_task.values() if m["late_p95"] is not None),
                default=None,
            ),
            "worst_max_late_ticks": max(
                (m["late_max"] for m in per_task.values() if m["late_max"] is not None),
                default=None,
            ),
        },
        "calibration": check_calibration(combo, per_task),
        "cross_check": cross_check_guest_summary(combo, per_task),
    }


def check_calibration(combo: Combo, per_task: dict) -> dict:
    """Is the load profile usable for a fair comparison?

    A task whose body runs longer than its own period makes every release
    overdue; that masks the strategy difference the experiment exists to show.
    These are *warnings* (the data is still valid as an overrun benchmark) but
    they must be visible in the report, not buried.
    """
    issues: List[str] = []
    for tid, m in sorted(per_task.items()):
        exec_mean = m.get("exec_mean")
        p_ticks = m.get("period_ticks")
        if exec_mean is None or not p_ticks:
            continue
        if exec_mean >= p_ticks:
            issues.append(
                f"task {tid} ({TASK_SHORT.get(tid, tid)}): mean exec {exec_mean:.2f} tk "
                f">= period {p_ticks} tk — always overdue, comparison is degenerate"
            )
        elif exec_mean >= 0.8 * p_ticks:
            issues.append(
                f"task {tid} ({TASK_SHORT.get(tid, tid)}): mean exec {exec_mean:.2f} tk "
                f"is >=80% of period {p_ticks} tk — little headroom"
            )
    total_u = sum(
        (m["utilization"] or 0.0) for m in per_task.values() if m["utilization"] is not None
    )
    if total_u > 1.0:
        issues.append(f"total utilization {total_u:.2f} > 1.0 — task set not schedulable")

    # heavy must actually be heavier than light, or there is nothing to compare
    load = combo.load
    if load == "heavy" and total_u < 0.25:
        issues.append(f"heavy load is only U={total_u:.2f}; expected a materially loaded run")
    if load == "light" and total_u > 0.35:
        issues.append(f"light load is U={total_u:.2f}; expected a lightly loaded run")

    return {
        "ok": not issues,
        "utilization_sum": total_u,
        "issues": issues,
    }


def cross_check_guest_summary(combo: Combo, per_task: dict) -> dict:
    """Compare recomputed values against the Guest's own SUMMARY (never trust it)."""
    guest = {s.get("task_id"): s for s in (combo.meta.get("guest_summary") or [])}
    if not guest:
        return {"available": False}
    mismatches: List[str] = []
    for tid, m in per_task.items():
        g = guest.get(tid)
        if not g:
            mismatches.append(f"task {tid}: no guest summary")
            continue
        pairs = {
            "count": (m["count"], g.get("count")),
            "overruns": (m["overruns"], g.get("overruns")),
            "min_late": (m["late_min"], g.get("min_late")),
            "max_late": (m["late_max"], g.get("max_late")),
            "final_drift": (m["drift_final"], g.get("final_drift")),
        }
        for key, (recomputed, reported) in pairs.items():
            if reported is not None and recomputed != reported:
                mismatches.append(f"task {tid} {key}: recomputed {recomputed} != guest {reported}")
    return {"available": True, "ok": not mismatches, "mismatches": mismatches}


# --------------------------------------------------------------------------- #
# Tables
# --------------------------------------------------------------------------- #

TASK_TABLE_COLUMNS = [
    ("task_id", "Task"),
    ("period_ms", "Period ms"),
    ("count", "Releases"),
    ("overruns", "Overruns"),
    ("drift_initial", "Drift init (tk)"),
    ("drift_final", "Drift final (tk)"),
    ("drift_rate_per_release", "Drift rate (tk/rel)"),
    ("late_mean", "Late mean (tk)"),
    ("late_p50", "P50"),
    ("late_p95", "P95"),
    ("late_p99", "P99"),
    ("late_max", "Max"),
    ("exec_mean", "Exec mean (tk)"),
    ("utilization", "U"),
]


def _fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        if abs(v) >= 100:
            return f"{v:.1f}"
        if abs(v) >= 1:
            return f"{v:.2f}"
        return f"{v:.3f}"
    return str(v)


def write_task_table(path: Path, combo_metrics: dict) -> None:
    rows = [combo_metrics["tasks"][tid] for tid in sorted(combo_metrics["tasks"])]
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow([hdr for _k, hdr in TASK_TABLE_COLUMNS])
        for r in rows:
            w.writerow([_fmt(r.get(k)) for k, _h in TASK_TABLE_COLUMNS])


def write_flat_table(path: Path, all_metrics: Dict[str, dict]) -> None:
    cols = ["combo", "mode", "load"] + [k for k, _h in TASK_TABLE_COLUMNS]
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for rid, cm in all_metrics.items():
            for tid in sorted(cm["tasks"]):
                r = cm["tasks"][tid]
                row = [rid, cm["mode"], cm["load"]]
                row += [_fmt(r.get(k)) for k, _h in TASK_TABLE_COLUMNS]
                w.writerow(row)


def _md_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    out = ["| " + " | ".join(headers) + " |",
           "| " + " | ".join("---" for _ in headers) + " |"]
    for r in rows:
        out.append("| " + " | ".join(str(c) for c in r) + " |")
    return "\n".join(out)


def write_markdown(path: Path, all_metrics: Dict[str, dict], stress: Optional[dict]) -> None:
    parts: List[str] = ["# Lab 12 统计结果（脚本独立重算）", ""]
    parts.append("单位：`tk` = tick（10 ms）。P50/P95/P99 采用线性插值 "
                 "`pos = 1 + (n-1)p`。所有数值由 `analyze_lab12.py` 从原始 CSV "
                 "主列重算，未使用 Guest 自报的派生列。")
    parts.append("")

    parts.append("## 1. 各组合主指标")
    parts.append("")
    headers = ["组合", "任务", "周期 ms", "释放", "overrun", "漂移初", "漂移终",
               "漂移速率 tk/rel", "迟到均值", "P95", "P99", "最大", "U"]
    rows = []
    for rid, cm in all_metrics.items():
        for tid in sorted(cm["tasks"]):
            r = cm["tasks"][tid]
            rows.append([
                rid, TASK_SHORT.get(tid, tid), _fmt(r["period_ms"]), r["count"],
                r["overruns"], _fmt(r["drift_initial"]), _fmt(r["drift_final"]),
                _fmt(r["drift_rate_per_release"]), _fmt(r["late_mean"]),
                _fmt(r["late_p95"]), _fmt(r["late_p99"]), _fmt(r["late_max"]),
                _fmt(r["utilization"]),
            ])
    parts.append(_md_table(headers, rows))
    parts.append("")

    parts.append("## 2. 策略对比（同负载）")
    parts.append("")
    for load in ("light", "heavy"):
        sub = {k: v for k, v in all_metrics.items() if v["load"] == load}
        # all_metrics is keyed by run_id strings ("rel_light"), not tuples
        if f"rel_{load}" not in sub or f"abs_{load}" not in sub:
            continue
        parts.append(f"### {load}")
        parts.append("")
        h = ["任务", "策略", "漂移终 tk", "漂移速率 tk/rel", "迟到均值", "P95", "最大值"]
        rr = []
        for tid in sorted(sub[f"rel_{load}"]["tasks"]):
            for mode in ("rel", "abs"):
                r = sub[f"{mode}_{load}"]["tasks"][tid]
                rr.append([TASK_SHORT.get(tid, tid), mode, _fmt(r["drift_final"]),
                           _fmt(r["drift_rate_per_release"]), _fmt(r["late_mean"]),
                           _fmt(r["late_p95"]), _fmt(r["late_max"])])
        parts.append(_md_table(h, rr))
        parts.append("")

    if stress:
        parts.append("## 3. 20 轮启停压力测试")
        parts.append("")
        rounds = stress.get("rounds_observed") or stress.get("rounds") or []
        bad = [r for r in rounds if r.get("status") != "PASS" or r.get("active_after") != 0]
        parts.append(f"- 轮数：{stress.get('rounds')}")
        parts.append(f"- 通过：{len(rounds) - len(bad)} / {len(rounds)}")
        parts.append(f"- 泄漏任务累计：{stress.get('leaked')}")
        parts.append(f"- 结束时 `task` 表中残留周期任务：{stress.get('leftover_tasks')}")
        parts.append(f"- 结论：{'PASS' if stress.get('pass') else 'FAIL'}")
        parts.append("")

    parts.append("## 4. 重算与 Guest 自报的交叉校验")
    parts.append("")
    cc_rows = []
    for rid, cm in all_metrics.items():
        cc = cm.get("cross_check") or {}
        if not cc.get("available"):
            cc_rows.append([rid, "n/a", "-"])
        else:
            cc_rows.append([rid, "OK" if cc.get("ok") else "MISMATCH",
                            "; ".join(cc.get("mismatches", [])[:3]) or "-"])
    parts.append(_md_table(["组合", "一致", "差异"], cc_rows))
    parts.append("")

    parts.append("## 5. 负载标定检查")
    parts.append("")
    issues = [
        f"- `{rid}`: {i}"
        for rid, cm in all_metrics.items()
        for i in (cm.get("calibration") or {}).get("issues", [])
    ]
    if issues:
        parts.append("以下情况会削弱「策略对比」的说服力，报告中必须说明：")
        parts.append("")
        parts.extend(issues)
    else:
        parts.append("全部组合的负载标定合理：单任务执行时间 < 其周期，总利用率区分度足够。")
    parts.append("")

    path.write_text("\n".join(parts), encoding="utf-8")


# --------------------------------------------------------------------------- #
# Figures
# --------------------------------------------------------------------------- #

COLORS = {1: "#1f6feb", 2: "#d97706", 3: "#059669"}
# run_id keys everywhere ("rel_light"), matching the CSV/meta file stems
COMBO_IDS: Tuple[str, ...] = tuple(f"{m}_{l}" for m, l in COMBOS)


def _combo_parts(rid: str) -> Tuple[str, str]:
    mode, _, load = rid.partition("_")
    return mode, load


def _xticklabels(ids: Sequence[str]) -> List[str]:
    return [f"{m}\n{l}" for m, l in (_combo_parts(r) for r in ids)]


def _panel_title(rid: str, cm: dict) -> str:
    """Title plus the numbers a reader should take away from the panel.

    Both the terminal drift and the peak |drift| are reported: absolute mode's
    final value is 0 by construction, so quoting only that would hide the
    start-up transient spikes.
    """
    final_max = max(
        (abs(m["drift_final"]) for m in cm["tasks"].values() if m["drift_final"] is not None),
        default=0,
    )
    peak = max(
        (m["drift_abs_max"] or 0 for m in cm["tasks"].values()),
        default=0,
    )
    util = cm["aggregate"].get("utilization_sum")
    util_s = f"{util:.0%}" if util is not None else "-"
    return (
        f"{COMBO_LABEL.get(_combo_parts(rid), rid)}\n"
        f"drift final {final_max:.0f} / peak {peak:.0f} tk · U {util_s}"
    )


def fig_drift(all_metrics: Dict[str, dict], combos: Dict[str, Combo], out: Path) -> bool:
    plt = _mpl()
    present = [c for c in COMBO_IDS if c in all_metrics and c in combos]
    if not present:
        return False
    fig, axes = plt.subplots(2, 2, figsize=(9.2, 6.2), sharex=True)
    for ax, key in zip(axes.ravel(), COMBO_IDS):
        if key not in all_metrics or key not in combos:
            ax.set_visible(False)
            continue
        combo = combos[key]
        # absolute mode stays inside a few ticks, so draw discrete markers there:
        # it reads as "quantised, bounded" instead of a solid noisy band
        span = max(
            (abs(d) for ts in combo.tasks.values() for d in ts.drift(combo.base_tick)),
            default=0,
        )
        discrete = span <= 20
        for tid, ts in sorted(combo.tasks.items()):
            drift = ts.drift(combo.base_tick)
            ax.plot(
                ts.seq, drift,
                lw=1.3 if not discrete else 0.9,
                marker="." if discrete else None,
                ms=3.0 if discrete else None,
                alpha=0.95 if not discrete else 0.7,
                color=COLORS.get(tid, "#555"),
                label=f"{TASK_SHORT.get(tid, tid)} ({ts.period_ticks*10} ms)",
            )
        ax.set_title(_panel_title(key, all_metrics[key]))
        ax.set_xlabel("release #")
        ax.set_ylabel("cumulative drift (ticks)")
        ax.axhline(0, color="#888", lw=0.6, ls=":")
        # absolute panels have spikes across the full y-range, so a corner
        # legend would sit on top of them; put it under the axes instead
        if discrete:
            ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.28),
                      ncol=3, fontsize=7)
        else:
            ax.legend(loc="upper left", ncol=1)
    fig.suptitle("Cumulative drift vs release sequence (Relative vs Absolute)", fontsize=11)
    fig.tight_layout(rect=(0, 0.03, 1, 0.96))
    fig.savefig(out)
    plt.close(fig)
    return True


def fig_jitter(all_metrics: Dict[str, dict], out: Path) -> bool:
    plt = _mpl()
    present = [c for c in COMBO_IDS if c in all_metrics]
    if not present:
        return False
    import numpy as np  # local: matplotlib pulls numpy in anyway

    fig, axes = plt.subplots(1, 3, figsize=(11.0, 3.9))
    metrics = [("late_mean", "Mean lateness"), ("late_p95", "P95 lateness"), ("late_max", "Max lateness")]
    x = np.arange(len(present))
    width = 0.26
    for ax, (key, title) in zip(axes, metrics):
        for i, tid in enumerate(sorted(TASKS)):
            vals = []
            for combo_key in present:
                m = all_metrics[combo_key]["tasks"].get(tid, {})
                vals.append(m.get(key) if m.get(key) is not None else 0.0)
            ax.bar(x + (i - 1) * width, vals, width, label=TASK_SHORT.get(tid, str(tid)),
                   color=COLORS.get(tid, "#555"), alpha=0.88)
        ax.set_xticks(x)
        ax.set_xticklabels(_xticklabels(present), fontsize=7.5)
        ax.set_title(title)
        ax.set_ylabel("ticks (10 ms)")
        ax.axhline(0, color="#666", lw=0.6)
    axes[0].legend(title="task", loc="upper left")
    fig.suptitle("Lateness / jitter comparison across strategies and loads", fontsize=11)
    fig.tight_layout(rect=(0, 0, 1, 0.94))
    fig.savefig(out)
    plt.close(fig)
    return True


def fig_overrun_stress(
    all_metrics: Dict[str, dict], combos: Dict[str, Combo], stress: Optional[dict], out: Path
) -> bool:
    plt = _mpl()
    present = [c for c in COMBO_IDS if c in all_metrics and c in combos]
    if not present and not stress:
        return False
    import numpy as np

    fig, axes = plt.subplots(1, 3, figsize=(11.2, 3.9))

    # (a) overrun counts
    ax = axes[0]
    x = np.arange(len(present))
    width = 0.26
    for i, tid in enumerate(sorted(TASKS)):
        vals = [all_metrics[c]["tasks"].get(tid, {}).get("overruns") or 0 for c in present]
        ax.bar(x + (i - 1) * width, vals, width, label=TASK_SHORT.get(tid, str(tid)),
               color=COLORS.get(tid, "#555"), alpha=0.88)
    ax.set_xticks(x)
    ax.set_xticklabels(_xticklabels(present), fontsize=7.5)
    ax.set_title("Overruns per combination")
    ax.set_ylabel("overrun releases")
    top = max(
        [all_metrics[c]["tasks"].get(t, {}).get("overruns") or 0
         for c in present for t in TASKS] or [0]
    )
    ax.set_ylim(0, max(1.0, top * 1.25))
    if top == 0:
        ax.text(0.5, 0.72, "no overruns in any combination",
                ha="center", va="center", transform=ax.transAxes,
                color="#059669", fontsize=8.5)
    ax.legend(loc="upper left")

    # (b) execution profile vs period
    ax = axes[1]
    for i, tid in enumerate(sorted(TASKS)):
        vals = [all_metrics[c]["tasks"].get(tid, {}).get("exec_mean") or 0 for c in present]
        ax.bar(x + (i - 1) * width, vals, width, label=TASK_SHORT.get(tid, str(tid)),
               color=COLORS.get(tid, "#555"), alpha=0.88)
    periods = [TASKS[t][0] for t in sorted(TASKS)]
    for i, p in enumerate(periods):
        ax.axhline(p, color=COLORS.get(sorted(TASKS)[i], "#555"), lw=0.8, ls="--", alpha=0.7)
    ax.set_xticks(x)
    ax.set_xticklabels(_xticklabels(present), fontsize=7.5)
    ax.set_title("Mean execution time vs period (dashed)")
    ax.set_ylabel("ticks (10 ms)")

    # (c) stress timeline
    ax = axes[2]
    if stress:
        rounds = stress.get("rounds_observed") or []
        if rounds:
            rn = [r["round"] for r in rounds]
            act = [r["active_after"] for r in rounds]
            ok = [r["status"] == "PASS" and r["active_after"] == 0 for r in rounds]
            ax.bar(rn, [1.0] * len(rn), color="#059669", alpha=0.16, width=0.78,
                   label="round executed")
            ax.scatter(rn, act, s=26, color=["#059669" if o else "#b91c1c" for o in ok],
                       zorder=3, label="tasks left alive after round")
            ax.axhline(0, color="#444", lw=0.8)
            ax.set_ylim(-0.25, 1.25)
            ax.set_yticks([0, 1])
            ax.set_yticklabels(["0\n(clean)", "1\n(leaked)"])
            ax.set_xlabel("round")
            ax.set_ylabel("tasks left alive")
            n_ok = sum(1 for o in ok if o)
            ax.set_title(
                f"20-round start/stop\n{n_ok}/{len(ok)} clean · leaked={stress.get('leaked')}",
                fontsize=9,
            )
            ax.legend(loc="center right", fontsize=7)
        else:
            ax.set_visible(False)
    else:
        ax.text(0.5, 0.5, "stress data\nnot available", ha="center", va="center",
                transform=ax.transAxes, color="#777")
        ax.set_title("20-round start/stop")
        ax.set_axis_off()

    fig.suptitle("Overrun, execution profile and lifecycle verification", fontsize=11)
    fig.tight_layout(rect=(0, 0, 1, 0.94))
    fig.savefig(out)
    plt.close(fig)
    return True


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def analyse(data_dir: Path, fig_dir: Path, make_figures: bool = True) -> dict:
    combos_list = discover_combos(data_dir)
    if not combos_list:
        return {"ok": False, "reason": f"no CSV combinations found under {data_dir / 'csv'}"}

    combos = {f"{c.mode}_{c.load}": c for c in combos_list}
    all_metrics = {rid: compute_combo_metrics(c) for rid, c in combos.items()}

    stress = None
    stress_path = data_dir / "stress20.json"
    if stress_path.exists():
        try:
            stress = json.loads(stress_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            stress = None

    tables = data_dir / "tables"
    tables.mkdir(parents=True, exist_ok=True)
    for rid, cm in all_metrics.items():
        write_task_table(tables / f"summary_{rid}.csv", cm)
    write_flat_table(tables / "summary_all.csv", all_metrics)
    write_markdown(tables / "tables.md", all_metrics, stress)
    write_markdown(tables / "comparison.md", all_metrics, stress)  # stable alias

    summary = {
        "ok": True,
        "generated_by": "analyze_lab12.py",
        "protocol_version": "1.0",
        "tick_ms": TICK_MS,
        "percentile_method": "linear interpolation, pos = 1 + (n - 1) * p",
        "combinations": all_metrics,
        "cross_check_all_ok": all(
            (cm.get("cross_check") or {}).get("ok", True) for cm in all_metrics.values()
        ),
        "calibration_ok": all(
            (cm.get("calibration") or {}).get("ok", True) for cm in all_metrics.values()
        ),
        "calibration_issues": [
            f"{rid}: {issue}"
            for rid, cm in all_metrics.items()
            for issue in (cm.get("calibration") or {}).get("issues", [])
        ],
        "stress": stress,
        "figures": {},
    }

    if make_figures:
        fig_dir.mkdir(parents=True, exist_ok=True)
        made = {}
        for stem, fn, kwargs in (
            ("fig1_drift", fig_drift, (all_metrics, combos)),
            ("fig2_jitter", fig_jitter, (all_metrics,)),
            ("fig3_overrun_stress", fig_overrun_stress, (all_metrics, combos, stress)),
        ):
            for ext in ("png", "svg"):
                target = fig_dir / f"{stem}.{ext}"
                try:
                    if fn(*kwargs, target):
                        made.setdefault(stem, []).append(str(target))
                except Exception as exc:  # keep analysis usable even if a plot fails
                    made.setdefault(stem, []).append(f"ERROR: {exc}")
        summary["figures"] = made

    (data_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return summary


# --------------------------------------------------------------------------- #
# Self-test (synthetic data, fully cleaned up)
# --------------------------------------------------------------------------- #

def _synthetic_rows(mode: str, load: str, count: int, base: int, exec_ticks: int) -> List[str]:
    lines = []
    for tid, (p, _lbl) in sorted(TASKS.items()):
        planned_abs = base
        actual_prev = None
        for k in range(1, count + 1):
            if mode == "abs":
                planned = base + k * p
            else:
                planned = base + p if k == 1 else actual_prev + exec_ticks + p
            jitter = (k * 7 + tid) % 3
            actual = planned + jitter
            lat = actual - planned
            drift = actual - (base + k * p)
            lines.append(f"{tid},{p},{k},{planned},{actual},{exec_ticks},{lat},{drift},0")
            actual_prev = actual
    return lines


def self_test() -> int:
    problems: List[str] = []

    def check(cond: bool, msg: str) -> None:
        if not cond:
            problems.append(msg)

    # 1) percentile definition against hand-computed values (1-based, linear)
    data = [0, 1, 2, 3, 4]                     # n = 5
    check(percentile_linear(data, 0.5) == 2.0, "P50 of 0..4 should be 2")
    check(abs(percentile_linear(data, 0.25) - 1.0) < 1e-9, "P25 of 0..4 should be 1")
    check(abs(percentile_linear(data, 0.95) - 3.8) < 1e-9, "P95 of 0..4 should be 3.8")
    check(percentile_linear([7], 0.95) == 7.0, "single sample percentile")
    check(
        abs(percentile_linear([0, 10], 0.95) - 9.5) < 1e-9,
        "P95 of two samples should interpolate to 9.5",
    )

    # 2) drift rate of a synthetic relative run ~ exec per release
    slope, _ = linear_fit(list(range(1, 101)), [2 * k for k in range(1, 101)])
    check(abs(slope - 2.0) < 1e-9, f"linear_fit slope {slope} != 2")

    # 3) full pipeline on a temporary synthetic dataset
    tmp = Path(tempfile.mkdtemp(prefix="lab12_selftest_"))
    try:
        csv_dir = tmp / "data" / "csv"
        csv_dir.mkdir(parents=True)
        base = 5000
        for mode, load in COMBOS:
            count = 40
            exec_ticks = 1 if load == "light" else 2
            run_id = f"{mode}_{load}"
            rows = _synthetic_rows(mode, load, count, base, exec_ticks)
            with (csv_dir / f"{run_id}.csv").open("w", encoding="utf-8", newline="") as fh:
                fh.write(",".join(CSV_FIELDS) + "\n")
                fh.write("\n".join(rows) + "\n")
            meta = {
                "run_id": run_id, "mode": mode, "load": load, "count": count,
                "tick_hz": 100, "base_tick": base, "rows": len(rows),
                "guest_summary": [], "guest_end": None,
            }
            (csv_dir / f"{run_id}.meta.json").write_text(json.dumps(meta), encoding="utf-8")

        result = analyse(tmp / "data", tmp / "figures", make_figures=True)
        check(result.get("ok") is True, f"analyse failed: {result.get('reason')}")
        combos = result.get("combinations", {})
        check(set(combos) == {f"{m}_{l}" for m, l in COMBOS}, f"combos {sorted(combos)}")
        for rid, cm in combos.items():
            for tid, m in cm["tasks"].items():
                check(m["count"] == 40, f"{rid} task {tid} count {m['count']} != 40")
                check(m["late_min"] is not None and m["late_max"] is not None,
                      f"{rid} task {tid} lateness missing")
        # absolute drift must stay bounded, relative must grow with exec per release
        rel = combos["rel_light"]["tasks"][1]
        absv = combos["abs_light"]["tasks"][1]
        check(rel["drift_final"] > absv["drift_final"],
              f"relative drift {rel['drift_final']} should exceed absolute {absv['drift_final']}")
        check(absv["drift_abs_max"] <= 3, f"absolute drift not bounded: {absv['drift_abs_max']}")
        check(rel["drift_rate_per_release"] > 0.5,
              f"relative drift slope {rel['drift_rate_per_release']} not positive")

        # outputs exist
        for rel_path in (
            "data/summary.json",
            "data/tables/summary_all.csv",
            "data/tables/tables.md",
            "data/tables/comparison.md",
            "figures/fig1_drift.png",
            "figures/fig2_jitter.png",
            "figures/fig3_overrun_stress.png",
        ):
            check((tmp / rel_path).exists(), f"missing output {rel_path}")

        # table content sanity
        text = (tmp / "data" / "tables" / "tables.md").read_text(encoding="utf-8")
        check("## 1." in text and "## 2." in text, "tables.md sections missing")
        # section 2 must actually contain both strategies for each load; an
        # empty section silently passed here once when the key type was wrong
        for load in ("light", "heavy"):
            check(f"### {load}" in text, f"tables.md has no strategy table for {load}")
        check(text.count("| rel |") >= 3, "strategy table missing relative rows")
        check(text.count("| abs |") >= 3, "strategy table missing absolute rows")

        # a chart that silently fails must surface as ERROR, never as missing
        figs = result.get("figures") or {}
        for stem in ("fig1_drift", "fig2_jitter", "fig3_overrun_stress"):
            entries = figs.get(stem, [])
            check(entries, f"{stem} produced no file")
            check(not any(str(e).startswith("ERROR") for e in entries),
                  f"{stem} raised: {entries}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    check(not tmp.exists(), f"temporary self-test dir not removed: {tmp}")

    if problems:
        print("ANALYZE SELF-TEST FAILED")
        for p in problems:
            print("  -", p)
        return 1
    print("ANALYZE SELF-TEST PASSED: percentile definition, drift model, full pipeline, "
          "tables, figures, cleanup")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Lab 12 independent recomputation, tables and charts",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--data", default=None, help="data root (default: <repo>/data)")
    p.add_argument("--figures", default=None, help="figures root (default: <repo>/figures)")
    p.add_argument("--no-figures", action="store_true", help="skip plotting")
    p.add_argument("--self-test", action="store_true")
    args = p.parse_args(argv)

    if args.self_test:
        return self_test()

    repo = Path(__file__).resolve().parent.parent
    data_dir = Path(args.data) if args.data else repo / "data"
    if not data_dir.is_absolute():
        data_dir = repo / data_dir
    fig_dir = Path(args.figures) if args.figures else repo / "figures"
    if not fig_dir.is_absolute():
        fig_dir = repo / fig_dir

    result = analyse(data_dir, fig_dir, make_figures=not args.no_figures)
    if not result.get("ok"):
        print(f"ERROR: {result.get('reason')}", file=sys.stderr)
        return 1

    print(json.dumps(
        {
            "combinations": list(result["combinations"]),
            "cross_check_all_ok": result["cross_check_all_ok"],
            "figures": result.get("figures"),
            "summary": str(data_dir / "summary.json"),
            "tables": str(data_dir / "tables"),
        },
        indent=2,
        ensure_ascii=False,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
