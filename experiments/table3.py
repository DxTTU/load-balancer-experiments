"""Turn one experiment run into one row of the paper's Table III.

Every value is computed from measurements taken during the run:
  * snapshots polled from Prometheus while the load runs (p95 / mean
    response time, throughput, error rate, CPU), and
  * the controller's cycle log (server counts, scaling actions and
    delays, under-provisioning, forecast sMAPE).

No value is invented: if a source is missing, the cell stays empty and
the reason is printed. Exp. 1 (baseline) has no forecaster, so its
Forecast sMAPE cell is N/A by definition.
"""
import csv
import json
import os

import requests

TABLE3_COLUMNS = [
    "Metric", "Exp. 1", "Exp. 2", "Exp. 3", "Exp. 4",
]
TABLE3_METRICS = [
    "Mean / p95 RT",
    "Throughput",
    "Error rate",
    "CPU (%)",
    "Servers min/avg/max",
    "Server-hours",
    "Scaling delay (s)",
    "Scaling actions",
    "Under-provisioned %",
    "Forecast sMAPE",
]


def prom_instant(base, query):
    """Single Prometheus instant query -> float or None."""
    try:
        r = requests.get(f"{base}/api/v1/query",
                         params={"query": query}, timeout=10)
        res = r.json()["data"]["result"]
        return float(res[0]["value"][1]) if res else None
    except Exception:
        return None


def prom_counter_delta(base, query, start_ts, end_ts):
    """Counter increase over [start_ts, end_ts] via increase()."""
    q = f"increase(({query})[{int(end_ts - start_ts)}s])"
    try:
        r = requests.get(f"{base}/api/v1/query",
                         params={"query": q, "time": end_ts}, timeout=15)
        res = r.json()["data"]["result"]
        return float(res[0]["value"][1]) if res else None
    except Exception:
        return None


def compute_row(base, start_ts, end_ts, cycles, snapshots, is_baseline):
    """Build one experiment's Table III values.

    snapshots: list of dicts polled during the run, each with
      p95, mean_rt, throughput, error_rate, cpu keys (or None values).
    cycles: controller cycle-log entries inside the run window.
    """
    def snap_avg(key):
        vals = [s[key] for s in snapshots if s.get(key) is not None]
        return sum(vals) / len(vals) if vals else None

    row = {}
    mean_rt = snap_avg("mean_rt")
    p95 = snap_avg("p95")
    if mean_rt is not None and p95 is not None:
        row["Mean / p95 RT"] = f"{mean_rt:.3f} / {p95:.3f} s"
    elif mean_rt is not None:
        row["Mean / p95 RT"] = f"{mean_rt:.3f} / — s"

    total = prom_counter_delta(
        base, "sum(http_requests_total)", start_ts, end_ts)
    duration = end_ts - start_ts
    if total is not None and duration > 0:
        row["Throughput"] = f"{total / duration:.1f} req/s"
    errs = prom_counter_delta(
        base, 'sum(http_requests_total{status=~"5.."})',
        start_ts, end_ts)
    if total is not None and errs is not None and total > 0:
        row["Error rate"] = f"{100.0 * errs / total:.2f} %"

    cpu = snap_avg("cpu")
    if cpu is not None:
        row["CPU (%)"] = f"{cpu:.1f}"

    if cycles:
        counts = [c["active_servers"] for c in cycles
                  if "active_servers" in c]
        if counts:
            row["Servers min/avg/max"] = (
                f"{min(counts)} / {sum(counts) / len(counts):.1f} / "
                f"{max(counts)}")
            # Server-hours: step integral of active servers over time.
            hours, prev_ts, prev_n = 0.0, None, None
            for c in cycles:
                if prev_ts is not None:
                    hours += prev_n * (c["ts"] - prev_ts) / 3600.0
                prev_ts, prev_n = c["ts"], c["active_servers"]
            hours += prev_n * (end_ts - prev_ts) / 3600.0
            row["Server-hours"] = f"{hours:.2f}"
        delays = [c["scaling_delay_s"] for c in cycles
                  if c.get("scaling_delay_s") is not None]
        row["Scaling delay (s)"] = (
            f"{sum(delays) / len(delays):.1f}" if delays else "—")
        actions = sum(1 for c in cycles
                      if c.get("action") not in (None, "none"))
        row["Scaling actions"] = str(actions)
        flagged = [c for c in cycles if "under_provisioned" in c]
        if flagged:
            under = sum(1 for c in flagged if c["under_provisioned"])
            row["Under-provisioned %"] = (
                f"{100.0 * under / len(flagged):.1f}")
        smapes = [c["forecast_smape"] for c in cycles
                  if c.get("forecast_smape") is not None]
        if is_baseline:
            row["Forecast sMAPE"] = "N/A"
        elif smapes:
            row["Forecast sMAPE"] = f"{sum(smapes) / len(smapes):.3f}"
    return row


def load_table(csv_path):
    """Read results/table3.csv into {metric: {exp: value}}."""
    table = {m: {} for m in TABLE3_METRICS}
    if os.path.exists(csv_path):
        with open(csv_path, newline="") as f:
            for rec in csv.DictReader(f):
                if rec["Metric"] in table:
                    for exp in ("Exp. 1", "Exp. 2", "Exp. 3", "Exp. 4"):
                        if rec.get(exp):
                            table[rec["Metric"]][exp] = rec[exp]
    return table


def save_table(csv_path, md_path, table):
    os.makedirs(os.path.dirname(csv_path), exist_ok=True)
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=TABLE3_COLUMNS)
        w.writeheader()
        for metric in TABLE3_METRICS:
            w.writerow({"Metric": metric,
                        **{e: table[metric].get(e, "")
                           for e in TABLE3_COLUMNS[1:]}})
    lines = ["# Table III — Master Evaluation Template (measured)\n",
             "| Metric | Exp. 1 | Exp. 2 | Exp. 3 | Exp. 4 |",
             "|---|---|---|---|---|"]
    for metric in TABLE3_METRICS:
        cells = [table[metric].get(e, "Pending")
                 for e in TABLE3_COLUMNS[1:]]
        lines.append("| " + " | ".join([metric] + cells) + " |")
    lines.append("")
    lines.append("_Cells still say Pending until that experiment has "
                 "been run. Nothing here is estimated or invented._")
    with open(md_path, "w") as f:
        f.write("\n".join(lines) + "\n")


def cycles_in_window(log_path, start_ts, end_ts):
    cycles = []
    if os.path.exists(log_path):
        with open(log_path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    c = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if start_ts <= c["ts"] <= end_ts:
                    cycles.append(c)
    return cycles
