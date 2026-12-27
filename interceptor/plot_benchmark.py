#!/usr/bin/env python3
"""Plot 3D trajectories and quantitative comparison metrics from intercept CSV logs."""
import argparse
import csv
import pathlib
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


def load_run(csv_path: pathlib.Path) -> dict[str, np.ndarray]:
    cols: dict[str, list[float]] = {}
    with csv_path.open() as f:
        reader = csv.DictReader(f)
        for row in reader:
            for k, v in row.items():
                cols.setdefault(k, []).append(float(v) if v != "" else float("nan"))
    return {k: np.array(v, dtype=float) for k, v in cols.items()}


def path_length(n: np.ndarray, e: np.ndarray, d: np.ndarray) -> float:
    pts = np.column_stack([n, e, d])
    if len(pts) < 2:
        return 0.0
    return float(np.sum(np.linalg.norm(np.diff(pts, axis=0), axis=1)))


def main() -> int:
    parser = argparse.ArgumentParser(description="Plot 3D benchmark comparison of guidance modes.")
    parser.add_argument("runs", nargs="+", help="label=path/to/telemetry.csv entries")
    parser.add_argument("--out", default="logs/benchmark_comparison.png", help="Output PNG path")
    parser.add_argument("--title", default="Drone Interceptor Guidance Benchmark")
    args = parser.parse_args()

    parsed = []
    for item in args.runs:
        if "=" not in item:
            print(f"ERROR: Expected label=csv_path, got '{item}'", file=sys.stderr)
            return 1
        label, path_str = item.split("=", 1)
        p = pathlib.Path(path_str)
        if not p.exists():
            print(f"ERROR: Missing CSV {p}", file=sys.stderr)
            return 1
        parsed.append((label, load_run(p)))

    colors = {
        "pure_pursuit": "#d62728",
        "pn": "#1f77b4",
        "lead_intercept": "#111111",
        "vision_pn": "#2ca02c",
        "vision_kf_pn": "#ff7f0e",
        "vision_kf_lead": "#9467bd",
    }
    fallback_colors = ["#9467bd", "#8c564b", "#e377c2", "#17becf"]

    fig = plt.figure(figsize=(14, 10))
    fig.suptitle(args.title, fontsize=14, fontweight="bold")

    ax3d = fig.add_subplot(2, 2, 1, projection="3d")
    ax_ne = fig.add_subplot(2, 2, 2)
    ax_dist = fig.add_subplot(2, 2, 3)
    ax_los = fig.add_subplot(2, 2, 4)

    print(f"{'Mode':<16} {'Time(s)':>8} {'MinDist(m)':>11} {'Path(m)':>9} {'Straight':>9} {'AvgClosing':>11} {'CamLock%':>9}")
    print("-" * 79)

    ref_tgt_plotted = False
    for idx, (label, d) in enumerate(parsed):
        c = colors.get(label, fallback_colors[idx % len(fallback_colors)])
        t = d["t_s"]
        dist = d["dist_m"]
        in_, ie, id_ = d["int_n"], d["int_e"], d["int_d"]
        tn, te, td = d["tgt_n"], d["tgt_e"], d["tgt_d"]
        alt = -id_
        talt = -td
        w_los = d["los_rate_rad_s"]
        lock_pct = 100.0 * float(np.mean(d["cam_found"] > 0.5))
        plen = path_length(in_, ie, id_)
        chord = float(np.linalg.norm([in_[-1] - in_[0], ie[-1] - ie[0], id_[-1] - id_[0]])) if len(in_) > 1 else 0.0
        straightness = plen / max(chord, 1e-3)
        dur = float(t[-1] - t[0]) if len(t) > 1 else 0.0
        min_d = float(np.nanmin(dist))
        avg_vc = float((dist[0] - dist[-1]) / max(dur, 1e-3))

        print(f"{label:<16} {dur:8.2f} {min_d:11.2f} {plen:9.1f} {straightness:9.3f} {avg_vc:9.2f}m/s {lock_pct:8.1f}%")

        # Plot reference target path once
        if not ref_tgt_plotted:
            ax3d.plot(te, tn, talt, "k--", linewidth=1.6, alpha=0.75, label="target (ref)")
            ax3d.scatter([te[0]], [tn[0]], [talt[0]], c="k", marker="s", s=40)
            ax_ne.plot(te, tn, "k--", linewidth=1.6, alpha=0.75, label="target (ref)")
            ax_ne.scatter([te[0]], [tn[0]], c="k", marker="s", s=45, zorder=5)
            ref_tgt_plotted = True

        # 3D trajectory (East, North, Altitude)
        ax3d.plot(ie, in_, alt, color=c, linewidth=2.0, label=label)
        ax3d.scatter([ie[-1]], [in_[-1]], [alt[-1]], color=c, marker="*", s=95, zorder=6)

        # Top-down (East vs North)
        ax_ne.plot(ie, in_, color=c, linewidth=2.0, label=label)
        ax_ne.scatter([ie[-1]], [in_[-1]], color=c, marker="*", s=110, zorder=6)

        # Distance to target
        ax_dist.plot(t, dist, color=c, linewidth=2.0, label=f"{label} (min={min_d:.2f}m)")

        # LOS angular rate
        ax_los.plot(t, w_los, color=c, linewidth=1.8, label=label)

    ax3d.set_xlabel("East (m)")
    ax3d.set_ylabel("North (m)")
    ax3d.set_zlabel("Alt (m)")
    ax3d.set_title("3D Trajectories (★ = Intercept)")
    ax3d.legend(fontsize=8, loc="upper left")

    ax_ne.set_xlabel("East (m)")
    ax_ne.set_ylabel("North (m)")
    ax_ne.set_title("Top-Down Intercept Geometry")
    ax_ne.set_aspect("equal", adjustable="datalim")
    ax_ne.grid(True, alpha=0.3)
    ax_ne.legend(fontsize=8)

    ax_dist.set_xlabel("Time (s)")
    ax_dist.set_ylabel("Distance to Target (m)")
    ax_dist.set_title("Range-to-Target vs Time")
    ax_dist.axhline(2.5, color="gray", linestyle=":", linewidth=1.2, label="intercept radius (2.5m)")
    ax_dist.grid(True, alpha=0.3)
    ax_dist.legend(fontsize=8)

    ax_los.set_xlabel("Time (s)")
    ax_los.set_ylabel("LOS Angular Rate |Ω| (rad/s)")
    ax_los.set_title("Line-of-Sight Rate vs Time")
    ax_los.set_ylim(bottom=0.0, top=min(2.0, max(0.8, ax_los.get_ylim()[1])))
    ax_los.grid(True, alpha=0.3)
    ax_los.legend(fontsize=8)

    out_path = pathlib.Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout(rect=[0, 0, 1, 0.96])
    fig.savefig(out_path, dpi=150)
    print(f"\nSaved plot: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
