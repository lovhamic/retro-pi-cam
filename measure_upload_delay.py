"""CLI tool to report per-stage and total capture-to-Google-Drive upload delays."""

from __future__ import annotations

import argparse
import json
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import config
from drive_uploader import _is_final_media_file


def _percentile(sorted_vals: List[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = (len(sorted_vals) - 1) * pct
    lo = int(idx)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = idx - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _summarize(label: str, vals: List[float]) -> None:
    if not vals:
        print(f"  {label:10s}: n=0")
        return
    sv = sorted(vals)
    print(
        f"  {label:10s}: n={len(sv):3d}  "
        f"min={sv[0]:6.2f}s  med={statistics.median(sv):6.2f}s  "
        f"avg={statistics.mean(sv):6.2f}s  p95={_percentile(sv, 0.95):6.2f}s  max={sv[-1]:6.2f}s"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure capture-to-Drive upload delays.")
    parser.add_argument("--captures", type=Path, default=config.CAPTURES_DIR)
    parser.add_argument("--state", type=Path, default=config.DRIVE_STATE_PATH)
    parser.add_argument("--latest", type=int, default=20, help="Number of most recent uploads to print.")
    args = parser.parse_args()

    if not args.state.exists():
        print(f"No state file at {args.state}")
        return

    with args.state.open("r", encoding="utf-8") as fh:
        state: Dict[str, object] = json.load(fh)
    uploaded: Dict[str, dict] = state.get("uploaded", {})  # type: ignore[assignment]

    captures: List[Path] = []
    if args.captures.exists():
        captures = sorted(
            (p for p in args.captures.iterdir() if _is_final_media_file(p) and p.stat().st_size > 0),
            key=lambda p: p.stat().st_mtime,
        )

    pending = [p for p in captures if p.name not in uploaded]
    rows = []
    cap_vals: List[float] = []
    q_vals: List[float] = []
    up_vals: List[float] = []
    tot_vals: List[float] = []
    legacy_tot_vals: List[float] = []

    for p in captures:
        info = uploaded.get(p.name)
        if not isinstance(info, dict):
            continue
        size = int(info.get("size", p.stat().st_size))
        cap_s: Optional[float] = info.get("capture_sec")
        q_s: Optional[float] = info.get("queue_sec")
        up_s: Optional[float] = info.get("upload_sec")
        tot_s: Optional[float] = info.get("total_sec")
        if tot_s is None and info.get("uploaded_at"):
            up_dt = datetime.fromisoformat(info["uploaded_at"])
            cap_dt = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
            tot_s = max(0.0, (up_dt - cap_dt).total_seconds())
            legacy_tot_vals.append(float(tot_s))
        else:
            if cap_s is not None:
                cap_vals.append(float(cap_s))
            if q_s is not None:
                q_vals.append(float(q_s))
            if up_s is not None:
                up_vals.append(float(up_s))
            if tot_s is not None:
                tot_vals.append(float(tot_s))
        up_at = str(info.get("uploaded_at", ""))
        rows.append((p.name, size, cap_s, q_s, up_s, tot_s, up_at))

    rows.sort(key=lambda r: r[6])
    print(f"Captures: total={len(captures)}, uploaded={len(rows)}, pending={len(pending)}")
    if rows:
        print(f"\nLatest {min(args.latest, len(rows))} uploaded captures (by upload time):")
        for name, size, cap_s, q_s, up_s, tot_s, _ in rows[-args.latest :]:
            kb = size / 1024.0
            if cap_s is not None and q_s is not None and up_s is not None and tot_s is not None:
                print(
                    f"  {name:44s} {kb:7.1f}KB  "
                    f"cap={cap_s:5.2f}s  q={q_s:5.2f}s  up={up_s:5.2f}s  total={tot_s:6.2f}s"
                )
            elif tot_s is not None:
                print(f"  {name:44s} {kb:7.1f}KB  total(wall-mtime)={tot_s:7.2f}s")

    print("\nSummary (instrumented uploads):")
    _summarize("capture", cap_vals)
    _summarize("queue", q_vals)
    _summarize("upload", up_vals)
    _summarize("total", tot_vals)
    if legacy_tot_vals:
        print("\nSummary (historical pre-instrumentation uploads):")
        _summarize("total", legacy_tot_vals)


if __name__ == "__main__":
    main()
