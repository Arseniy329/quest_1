"""Entry point for Farma Inc. (Case FI-709) Order Queue Analytics Pipeline."""

import sys
from pathlib import Path

from pipeline import add_order_size_tag, run_pipeline

# Core pipeline constants (single source of truth)
BASE_DIR = Path(__file__).resolve().parent
DDOF = 1  # Sample std (N - 1), passed explicitly to both NumPy and pandas
CHUNK_SIZE = 2000
DEFAULT_INPUT = BASE_DIR / "data" / "farma_orders_batch1.csv"
OUTPUT_FILE = BASE_DIR / "output" / "results.json"
CHART_FILE = BASE_DIR / "output" / "order_chart.png"

# Plain list of transformation functions applied to each validated DataFrame chunk.
# To extend the pipeline, append any `df -> df` function here.
STEPS = [
    add_order_size_tag,
]


def main():
    if len(sys.argv) > 1:
        arg_path = Path(sys.argv[1])
        input_path = arg_path if arg_path.exists() else BASE_DIR / arg_path
    else:
        input_path = DEFAULT_INPUT

    run_summary, state = run_pipeline(
        csv_path=input_path,
        output_file=OUTPUT_FILE,
        chart_file=CHART_FILE,
        steps=STEPS,
        chunk_size=CHUNK_SIZE,
        ddof=DDOF,
    )

    print(f"Input:      {run_summary['input_file']}")
    print(
        f"Rows:       total={run_summary['total_rows']:,} | "
        f"valid={run_summary['valid_rows']:,} | "
        f"rejected={run_summary['rejected_rows']:,}"
    )
    print(f"Rejects:    {run_summary['rejection_counts']}")
    print(
        f"Order USD:  exact mean=${run_summary['global_exact_mean_usd']:.2f} | "
        f"exact std(ddof={DDOF})=${run_summary['global_exact_std_usd']:.2f} | "
        f"chunk median≈${run_summary['chunk_level_median_summary_usd']['median_of_chunk_medians']:.2f}"
    )
    print(f"NumPy vs pandas std max diff: {run_summary['max_numpy_pandas_std_diff']}")
    print(
        f"Persisted:  {len(state['runs'])} run(s) in {OUTPUT_FILE} | "
        f"cumulative valid={state['cumulative']['valid_rows']:,} | "
        f"chart={CHART_FILE}"
    )


if __name__ == "__main__":
    main()
