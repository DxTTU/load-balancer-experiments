#!/usr/bin/env python3
"""Run one experiment (or the whole matrix) and fill in its Table III row
from real measurements.

Usage:
  python3 experiments/run_experiment.py --exp 1 --scenario S1
  python3 experiments/run_experiment.py --exp 4 --scenario S3 --duration 900
  python3 experiments/run_experiment.py --matrix --duration 600

Each run: reset the controller to the experiment's mode, start Locust
with the scenario, poll Prometheus every 60 s for snapshots, then
compute the Table III row from the snapshots + the controller's cycle
log and append it to results/table3.csv (and results/table3.md).

Experiments (paper Section VI):
  1  baseline  Round Robin + threshold scaling (>70% CPU out, <30% in)
  2  arima     ARIMA forecasts + Round Robin
  3  xgboost   XGBoost forecasts + Round Robin
  4  auto      best forecaster by backtest sMAPE + capacity-score routing

Prerequisites (see README.md): the stack is up
(`docker compose up -d`, image lb-web:latest built) and this machine
has requests + pyyaml installed.
"""
import argparse
import json
import os
import subprocess
import sys
import threading
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import table3  # noqa: E402

CTRL = "http://localhost:9000"
PROM = "http://localhost:9090"
LOG_PATH = os.path.join(ROOT, "logs", "cycles.jsonl")
CSV_PATH = os.path.join(ROOT, "results", "table3.csv")
MD_PATH = os.path.join(ROOT, "results", "table3.md")

EXPS = {
    1: {"mode": "baseline", "forecaster": "none",
        "routing": "round_robin"},
    2: {"mode": "forecast", "forecaster": "arima",
        "routing": "round_robin"},
    3: {"mode": "forecast", "forecaster": "xgboost",
        "routing": "round_robin"},
    4: {"mode": "forecast", "forecaster": "auto",
        "routing": "capacity"},
}


def run(cmd, env=None, check=True):
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    print(f"$ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, env=full_env, cwd=ROOT,
                          check=check, capture_output=True, text=True)


def wait_for_nginx(timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = requests.get("http://localhost:8080/health", timeout=3)
            if r.status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(3)
    return False


def snapshot():
    """One Prometheus snapshot of the live metrics (or Nones)."""
    snap = {}
    snap["p95"] = table3.prom_instant(
        PROM, "histogram_quantile(0.95, "
        "sum(rate(http_request_duration_seconds_bucket[5m])) by (le))")
    mean_num = table3.prom_instant(
        PROM, "sum(rate(http_request_duration_seconds_sum[5m]))")
    mean_den = table3.prom_instant(
        PROM, "sum(rate(http_request_duration_seconds_count[5m]))")
    snap["mean_rt"] = (mean_num / mean_den
                       if mean_num and mean_den else None)
    snap["throughput"] = table3.prom_instant(
        PROM, "sum(rate(http_requests_total[1m]))")
    snap["cpu"] = table3.prom_instant(
        PROM, 'avg(rate(container_cpu_usage_seconds_total'
        '{name=~"/lb-web.*"}[1m])) * 100')
    total = table3.prom_instant(PROM, "sum(http_requests_total)")
    errs = table3.prom_instant(
        PROM, 'sum(http_requests_total{status=~"5.."})')
    snap["error_rate"] = (100.0 * errs / total
                          if total and errs is not None and total > 0
                          else None)
    return snap


def run_one(exp, scenario, duration):
    cfg = EXPS[exp]
    label = f"Exp. {exp} / {scenario}"
    print(f"\n=== {label} ({duration}s) ===", flush=True)

    # 1. Reset the controller to this experiment's mode.
    r = requests.post(f"{CTRL}/control", json={
        "mode": cfg["mode"], "forecaster": cfg["forecaster"],
        "routing": cfg["routing"]}, timeout=10)
    r.raise_for_status()
    r = requests.post(f"{CTRL}/control", json={"reset": True}, timeout=60)
    r.raise_for_status()
    print(f"controller reset: {cfg}", flush=True)

    # 2. Start Locust with the scenario.
    run(["docker", "compose", "--profile", "load", "up", "-d",
         "locust"],
        env={"SCENARIO": scenario,
             "LOCUST_RUN_TIME": str(duration)})
    start_ts = time.time()

    # 3. Poll snapshots while the load runs.
    snapshots, stop = [], threading.Event()

    def sampler():
        while not stop.wait(60):
            snapshots.append(snapshot())
            print(f"  snapshot: {snapshots[-1]}", flush=True)

    t = threading.Thread(target=sampler, daemon=True)
    t.start()
    try:
        subprocess.run(["docker", "wait", "lb-locust"], cwd=ROOT,
                       timeout=duration + 300, check=False,
                       capture_output=True, text=True)
    except subprocess.TimeoutExpired:
        print("locust did not stop on its own; stopping it", flush=True)
        run(["docker", "compose", "stop", "locust"], check=False)
    stop.set()
    t.join(timeout=10)
    time.sleep(30)  # let the controller log its final cycles
    end_ts = time.time()
    run(["docker", "compose", "stop", "locust"], check=False)

    # 4. Compute the Table III row from measurements.
    cycles = table3.cycles_in_window(LOG_PATH, start_ts, end_ts)
    row = table3.compute_row(PROM, start_ts, end_ts, cycles, snapshots,
                             is_baseline=(exp == 1))
    table = table3.load_table(CSV_PATH)
    for metric, value in row.items():
        table[metric][f"Exp. {exp}"] = value
    table3.save_table(CSV_PATH, MD_PATH, table)
    print(f"\n{label} row (measured):", flush=True)
    print(json.dumps(row, indent=2), flush=True)
    missing = [m for m in table3.TABLE3_METRICS if m not in row]
    if missing:
        print(f"WARNING: no data for {missing} — check Prometheus / "
              f"the cycle log before trusting this row", flush=True)
    print(f"saved to {CSV_PATH} and {MD_PATH}", flush=True)
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exp", type=int, choices=[1, 2, 3, 4])
    ap.add_argument("--scenario", default="S1",
                    choices=["S1", "S2", "S3", "S4", "S5"])
    ap.add_argument("--duration", type=int, default=600,
                    help="load run time in seconds (default 600)")
    ap.add_argument("--matrix", action="store_true",
                    help="run all 4 experiments x 5 scenarios")
    args = ap.parse_args()

    if not args.matrix and args.exp is None:
        ap.error("--exp is required unless --matrix is given")

    if not wait_for_nginx():
        print("ERROR: nginx is not answering on :8080. Start the stack "
              "first: docker compose up -d (see README.md)", flush=True)
        sys.exit(1)

    if args.matrix:
        for exp in (1, 2, 3, 4):
            for scenario in ("S1", "S2", "S3", "S4", "S5"):
                try:
                    run_one(exp, scenario, args.duration)
                except Exception as e:
                    print(f"FAILED Exp. {exp} / {scenario}: {e}",
                          flush=True)
                time.sleep(60)  # settle between runs
        print("\nMatrix done. See results/table3.md", flush=True)
    else:
        run_one(args.exp, args.scenario, args.duration)


if __name__ == "__main__":
    main()
