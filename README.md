# Load-Balancer Experiments — run the paper's Experiments 1–4 for real

This is the runnable version of the final-year project paper
("Adaptive Web Server Load Balancing with Machine Learning-Based
Auto-Scaling"). It runs the four experiments from Section VI against
the five workload scenarios from Table IV, and writes the measured
numbers into Table III — the table that currently says **Pending**
everywhere in the paper.

**Nothing is pre-filled.** Table III fills in only after an experiment
has actually run. The numbers in it will be yours, measured on your
machine, which is exactly what your guide will ask about.

## What is in here

| Piece | What it does |
|---|---|
| `app/` | Tiny web server (the pool). Burns CPU per request, sheds load with 503s when overloaded, exposes Prometheus metrics. |
| `controller/` | The paper's 7-step control loop, running for real: Prometheus telemetry → forecast → margin → server count → cool-down → Docker scale-out/in + nginx reload → JSON cycle log. |
| `lb/` | Nginx load balancer. The controller rewrites its upstream on every scaling action. |
| `prometheus/` + `grafana/` | Metrics + live dashboard (request rate, p95 latency, active servers, CPU). |
| `cadvisor` | Container CPU metrics (in `docker-compose.yml`). |
| `locust/` | The five workload scenarios S1–S5 (Table IV). |
| `experiments/` | The runner: executes an experiment and computes its Table III row from the measurements. |
| `config.yaml` | Every tunable from the paper (m = 0.15, C = 100, u = 0.70, cool-down 5 min, interval 30 s, …). |

## Prerequisites

- Docker + Docker Compose (Docker Desktop works)
- Python 3.10+ on your machine, with `pip install requests pyyaml`
- Optional, for the LSTM forecaster: the controller installs it from
  `controller/requirements-ml.txt` (CPU-only PyTorch). Without it,
  Experiment 4 uses the best available forecaster and says so in the log.

## Quickstart

```bash
cd load-balancer-experiments

# 1. Build the web-server image the controller scales
docker build -t lb-web:latest ./app

# 2. Sanity-check the sizing math against the paper's Table II walkthrough
python3 tests/test_walkthrough.py
# -> 400 -> planning 460 -> 7 servers

# 3. Start the stack (nginx :8080, Prometheus :9090, Grafana :3000 admin/admin)
docker compose up -d --build

# 4. Smoke test: Experiment 1, steady load, 5 minutes
python3 experiments/run_experiment.py --exp 1 --scenario S1 --duration 300

# 5. See the row it measured
cat results/table3.md
```

## Running the full matrix

```bash
# All 4 experiments x 5 scenarios, 10 minutes of load each.
# That is 20 runs — about 4 hours plus settle time. Run it in the
# evening and let it finish overnight.
python3 experiments/run_experiment.py --matrix --duration 600
```

One experiment at a time is fine too:

```bash
python3 experiments/run_experiment.py --exp 2 --scenario S3 --duration 900
python3 experiments/run_experiment.py --exp 4 --scenario S5
```

## Where to watch it live

- Grafana: http://localhost:3000 (admin / admin) — "Load Balancer Experiments"
- Prometheus: http://localhost:9090
- Load balancer: http://localhost:8080
- Controller status: http://localhost:9000/status
- Cycle log: `logs/cycles.jsonl` (one JSON line per control cycle)

## How each Table III metric is measured

| Metric | Source |
|---|---|
| Mean / p95 RT | Prometheus latency histogram, sampled every 60 s during the run |
| Throughput | Request counter increase ÷ run duration |
| Error rate | 5xx counter ÷ total requests |
| CPU (%) | cAdvisor container CPU, sampled during the run |
| Servers min/avg/max | Controller cycle log |
| Server-hours | Time-integral of active servers from the cycle log |
| Scaling delay (s) | Decision timestamp → new server passing its health check |
| Scaling actions | Counted from the cycle log |
| Under-provisioned % | Share of cycles where required servers > active servers |
| Forecast sMAPE | Forecast vs actual request rate, per cycle (N/A for Exp. 1 — no forecaster) |

## Experiments (paper Section VI)

| # | Mode | Forecaster | Routing |
|---|---|---|---|
| 1 | baseline | none (threshold: out >70% CPU, in <30%) | Round Robin |
| 2 | forecast | ARIMA | Round Robin |
| 3 | forecast | XGBoost | Round Robin |
| 4 | forecast | auto — best by backtest sMAPE (expected LSTM) | capacity-score weights |

## Config

Everything is in `config.yaml`: control interval, margin, per-server
capacity, target utilisation, pool bounds (N_min/N_max), initial
servers, cool-down, window size, per-request CPU work. Change a value,
restart the controller (`docker compose restart controller`), re-run.

If the pool never saturates, raise `work_ms`; if it saturates instantly
with 1 server, lower it.

## Troubleshooting

- **nginx 502s for the first ~30 s**: normal — the controller is still
  creating the first 3 web servers. Wait for the first reload.
- **Locust shows 0 users**: check `docker compose logs locust`, and
  that `SCENARIO` is one of S1–S5.
- **A forecaster falls back to linear**: its library is missing in the
  controller image (see the cycle log — it says which). Rebuild the
  controller after installing the missing requirement.
- **Table III row has gaps**: the run had no data for that metric —
  check Prometheus targets (http://localhost:9090/targets) and
  `logs/cycles.jsonl` before trusting the row.
- **Docker Desktop on Windows/Mac**: the controller talks to Docker
  through `/var/run/docker.sock`, which Docker Desktop provides — it
  works the same as on Linux.

## What to put in the paper

When the matrix is done, `results/table3.md` is Table III with measured
values. Copy it into the paper (and keep `results/table3.csv` as your
evidence if your guide asks how a number was produced). The cycle logs
in `logs/` are the raw record behind every cell.
