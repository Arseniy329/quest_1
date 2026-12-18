"""Minimal, crash-safe, memory-bounded order analytics pipeline (Farma Inc. FI-709)."""

import csv
import json
import math
import os
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

if "MPLCONFIGDIR" not in os.environ:
    _mpl_dir = Path(tempfile.gettempdir()) / "farma_mpl_cache"
    _mpl_dir.mkdir(parents=True, exist_ok=True)
    os.environ["MPLCONFIGDIR"] = str(_mpl_dir)

import matplotlib

matplotlib.use("Agg")  # Non-interactive backend so chart generation never blocks
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

EXPECTED_COLUMNS = [
    "order_id", "pharmacy_chain", "store_id", "created_at",
    "status", "item_count", "order_amount", "queue_wait_sec",
]
ALLOWED_STATUSES = {"queued", "processing", "fulfilled", "cancelled"}


def atomic_write_json(path, data):
    """Write JSON to a same-dir temp file, fsync, and swap via os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
    )
    tmp_path = Path(tmp.name)
    try:
        with tmp as f:
            json.dump(data, f, indent=2, allow_nan=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)  # Atomic rename on the same filesystem
    except Exception:
        if tmp_path.exists():
            os.unlink(tmp_path)
        raise


def iter_csv_chunks(csv_path, chunk_size):
    """Generator: yield bounded lists of (line_no, raw_line) without loading the file."""
    with open(csv_path, mode="r", encoding="utf-8", newline="") as f:
        header = next(csv.reader([f.readline().rstrip("\r\n")]))
        if [c.strip() for c in header] != EXPECTED_COLUMNS:
            raise ValueError(f"Unexpected CSV header: {header}")
        chunk = []
        for line_no, raw_line in enumerate(f, start=2):
            chunk.append((line_no, raw_line.rstrip("\r\n")))
            if len(chunk) >= chunk_size:
                yield chunk  # Pause here; only one chunk lives in RAM
                chunk = []
        if chunk:
            yield chunk


def _parse_valid_row(raw):
    """Validate one CSV line; return (clean_row, None) or (None, reason_code)."""
    try:
        parsed = list(csv.reader([raw], strict=True))
    except csv.Error:
        return None, "malformed_row"
    if len(parsed) != 1 or raw.count('"') % 2 != 0 or len(parsed[0]) != len(EXPECTED_COLUMNS):
        return None, "malformed_row"

    fields = [v.strip() for v in parsed[0]]
    if any(v == "" for v in fields):
        return None, "missing_field"

    order_id, chain, store_id, created_at, status, items_s, amount_s, wait_s = fields
    try:
        datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return None, "invalid_timestamp"

    status_clean = status.lower()
    if status_clean not in ALLOWED_STATUSES:
        return None, "invalid_status"

    try:
        items, amount, wait = float(items_s), float(amount_s), float(wait_s)
    except ValueError:
        return None, "non_numeric_or_non_finite"
    if not (math.isfinite(items) and math.isfinite(amount) and math.isfinite(wait)):
        return None, "non_numeric_or_non_finite"
    if items <= 0 or not items.is_integer() or amount <= 0 or wait < 0:
        return None, "invalid_range"

    return [order_id, chain, store_id, created_at, status_clean, int(items), amount, wait], None


def validate_and_split_chunk(raw_chunk):
    """Split one raw chunk into a validated DataFrame and a list of rejected records."""
    valid_rows, rejected = [], []
    for line_no, raw in raw_chunk:
        row, reason = _parse_valid_row(raw)
        if reason is None:
            valid_rows.append(row)
        else:
            rejected.append({"line": line_no, "reason": reason, "raw": raw})
    return pd.DataFrame(valid_rows, columns=EXPECTED_COLUMNS), rejected


def add_order_size_tag(df):
    """Example step: tag each order as small (<$60), medium (<$150), or large (>=$150)."""
    df = df.copy()
    df["order_size"] = np.where(
        df["order_amount"] >= 150.0, "large",
        np.where(df["order_amount"] >= 60.0, "medium", "small"),
    )
    return df


class WelfordStats:
    """O(1)-memory exact running mean and standard deviation (Welford's algorithm)."""

    def __init__(self):
        self.count, self.mean, self.m2 = 0, 0.0, 0.0

    def update(self, value):
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        self.m2 += delta * (value - self.mean)

    def final_mean(self):
        return round(self.mean, 4) if self.count > 0 else None

    def final_std(self, ddof):
        return round(math.sqrt(self.m2 / (self.count - ddof)), 4) if self.count > ddof else None


def run_pipeline(csv_path, output_file, chart_file, steps, chunk_size=2000, ddof=1):
    """Stream CSV chunks, validate, transform, aggregate, persist atomically, and plot."""
    csv_path, output_file = Path(csv_path), Path(output_file)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    reject_file = output_file.parent / f"rejected_{csv_path.stem}.jsonl"

    total_rows = valid_rows = rejected_rows = 0
    total_amount = max_np_pd_std_diff = 0.0
    rejection_counts, chain_totals, chunk_medians = Counter(), {}, []
    welford = WelfordStats()

    # Stream rejected rows to a temp file, then swap atomically with os.replace
    tmp_rej = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=reject_file.parent, suffix=".tmp", delete=False
    )
    tmp_rej_path = Path(tmp_rej.name)
    try:
        with tmp_rej as rej_out:
            for raw_chunk in iter_csv_chunks(csv_path, chunk_size):
                valid_df, rejected = validate_and_split_chunk(raw_chunk)
                total_rows += len(raw_chunk)
                valid_rows += len(valid_df)
                rejected_rows += len(rejected)

                for item in rejected:
                    rejection_counts[item["reason"]] += 1
                    rej_out.write(json.dumps(item) + "\n")
                if valid_df.empty:
                    continue

                for step in steps:  # Extensible transformation hook
                    valid_df = step(valid_df)

                amounts = valid_df["order_amount"].to_numpy(dtype=float)
                total_amount += float(np.sum(amounts))
                _chunk_mean = float(np.mean(amounts))
                chunk_medians.append(float(np.median(amounts)))  # Chunk-level median only

                if len(amounts) > ddof:  # Enforce identical explicit ddof across NumPy & pandas
                    np_std = float(np.std(amounts, ddof=ddof))
                    pd_std = float(valid_df["order_amount"].std(ddof=ddof))
                    max_np_pd_std_diff = max(max_np_pd_std_diff, abs(np_std - pd_std))

                for val in amounts:
                    welford.update(float(val))

                grouped = valid_df.groupby("pharmacy_chain")["order_amount"].agg(["count", "sum"])
                for chain, row in grouped.iterrows():
                    entry = chain_totals.setdefault(chain, {"count": 0, "sum": 0.0})
                    entry["count"] += int(row["count"])
                    entry["sum"] += float(row["sum"])

            rej_out.flush()
            os.fsync(rej_out.fileno())
        os.replace(tmp_rej_path, reject_file)
    except Exception:
        if tmp_rej_path.exists():
            os.unlink(tmp_rej_path)
        raise

    assert total_rows == valid_rows + rejected_rows, "Row reconciliation failed!"

    run_summary = {
        "input_file": str(csv_path),
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ddof": ddof, "chunk_size": chunk_size, "steps": [s.__name__ for s in steps],
        "total_rows": total_rows, "valid_rows": valid_rows, "rejected_rows": rejected_rows,
        "rejection_counts": dict(sorted(rejection_counts.items())),
        "reject_log": str(reject_file),
        "total_amount_usd": round(total_amount, 2),
        "global_exact_mean_usd": welford.final_mean(),
        "global_exact_std_usd": welford.final_std(ddof),
        "chunk_level_median_summary_usd": {
            "basis": "chunk_level_approximate",
            "chunks_counted": len(chunk_medians),
            "median_of_chunk_medians": round(float(np.median(chunk_medians)), 4) if chunk_medians else None,
        },
        "max_numpy_pandas_std_diff": round(max_np_pd_std_diff, 12),
        "by_chain": {
            c: {"count": info["count"], "sum_usd": round(info["sum"], 2), "mean_usd": round(info["sum"] / info["count"], 4)}
            for c, info in sorted(chain_totals.items())
        },
    }

    if output_file.exists():
        with open(output_file, mode="r", encoding="utf-8") as f:
            state = json.load(f)
    else:
        state = {"ddof": ddof, "runs": [], "cumulative": {
            "total_rows": 0, "valid_rows": 0, "rejected_rows": 0,
            "total_amount_usd": 0.0, "mean_order_amount_usd": None, "by_chain": {},
        }}

    state["ddof"] = ddof
    state["runs"].append(run_summary)
    cum = state["cumulative"]
    cum["total_rows"] += total_rows
    cum["valid_rows"] += valid_rows
    cum["rejected_rows"] += rejected_rows
    cum["total_amount_usd"] = round(cum["total_amount_usd"] + total_amount, 2)
    cum["mean_order_amount_usd"] = round(cum["total_amount_usd"] / cum["valid_rows"], 4) if cum["valid_rows"] > 0 else None
    for chain, info in chain_totals.items():
        c = cum["by_chain"].setdefault(chain, {"count": 0, "sum_usd": 0.0, "mean_usd": 0.0})
        c["count"] += info["count"]
        c["sum_usd"] = round(c["sum_usd"] + info["sum"], 2)
        c["mean_usd"] = round(c["sum_usd"] / c["count"], 4)
    cum["by_chain"] = dict(sorted(cum["by_chain"].items()))

    atomic_write_json(output_file, state)
    save_chart(state, chart_file, ddof=ddof)
    return run_summary, state


def save_chart(state, chart_path, ddof=1):
    """Save a single-panel bar chart of cumulative average order amount per chain atomically."""
    chart_path = Path(chart_path)
    chart_path.parent.mkdir(parents=True, exist_ok=True)
    by_chain = state["cumulative"]["by_chain"]
    chains = sorted(by_chain.keys())
    means = [by_chain[c]["mean_usd"] for c in chains]

    fig, ax = plt.subplots(figsize=(8.5, 5.0), dpi=150)
    bars = ax.bar(chains, means, color="#2B6CB0", edgecolor="#1A365D", width=0.58)
    for bar, val in zip(bars, means):
        ax.text(bar.get_x() + bar.get_width() / 2, val + 2.0, f"${val:.2f}", ha="center", va="bottom", fontsize=9, fontweight="bold")

    ax.set_title(
        f"Farma Inc. (FI-709) — Average Order Amount by Pharmacy Chain\n"
        f"Cumulative across {len(state['runs'])} run(s) | {state['cumulative']['valid_rows']:,} valid orders | std convention: ddof={ddof}",
        fontsize=11, fontweight="bold",
    )
    ax.set_xlabel("Pharmacy Chain", fontsize=10)
    ax.set_ylabel("Average Order Amount (USD)", fontsize=10)
    ax.set_ylim(0, max(means, default=10.0) * 1.18)
    ax.grid(axis="y", linestyle="--", alpha=0.4)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    fig.tight_layout()

    fd, tmp_name = tempfile.mkstemp(dir=chart_path.parent, suffix=".tmp")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        fig.savefig(tmp_path, format="png", dpi=150, bbox_inches="tight")
        with open(tmp_path, "rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp_path, chart_path)
    except Exception:
        if tmp_path.exists():
            os.unlink(tmp_path)
        raise
    finally:
        plt.close(fig)
