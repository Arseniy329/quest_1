# Farma Inc. — Case FI-709: Order Queue Analytics Pipeline

Streams pharmacy-chain order CSV logs in bounded chunks (`CHUNK_SIZE = 2000`), quarantines invalid rows without crashing, computes exact global `mean`/`std` (Welford, explicit `ddof=1` across NumPy and pandas) plus chunk-level `np.median`, persists cumulative results atomically to `output/results.json`, and generates `output/order_chart.png`.

## Install & Run

```bash
pip install -r requirements.txt

# Run on batch 1, then batch 2 (persists and accumulates across runs)
python3 main.py data/farma_orders_batch1.csv
python3 main.py data/farma_orders_batch2.csv
```

Outputs in `output/`:
- `results.json` — per-run summaries + cumulative totals (written atomically via temp file + `os.replace`)
- `rejected_<input_stem>.jsonl` — quarantined invalid rows with line number and reason code
- `order_chart.png` — cumulative average order amount per pharmacy chain

## Add a New Pipeline Step

Write a plain `df -> df` function and append it to `STEPS` in `main.py` (no edits to `pipeline.py`):

```python
def apply_discount(df):
    df = df.copy()
    df["order_amount"] = df["order_amount"] * 0.95
    return df

STEPS = [add_order_size_tag, apply_discount]
```
