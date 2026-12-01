#!/usr/bin/env python3
"""Predictive scaling controller — the paper's Section V control loop,
running for real against the Docker testbed.

Every control interval it runs the 7 steps:
  1. Telemetry retrieval & window update (Prometheus request rate)
  2. Forecasting (ARIMA / XGBoost / LSTM / auto, or none for Exp. 1)
  3. Safety margin            L = forecast * (1 + m)
  4. Server-count calculation  N = clamp(ceil(L / (C * u)), N_min, N_max)
  5. Cool-down check           (defer if a scaling action was recent;
                                scale-in at most 1 server per cycle)
  6. Actuation & routing update (start/drain containers via the Docker
                                API, rewrite nginx upstream.conf with
                                Round Robin or capacity-score weights,
                                reload nginx)
  7. Logging                   (one JSON line per cycle in /logs)

Experiment modes (set via the control API, see README):
  baseline  Exp. 1 — Round Robin + threshold scaling (out >70% CPU,
            in <30% CPU). No forecasting, sMAPE N/A.
  arima     Exp. 2 — ARIMA forecasts + Round Robin.
  xgboost   Exp. 3 — XGBoost forecasts + Round Robin.
  auto      Exp. 4 — best forecaster by backtest sMAPE + adaptive
            capacity-score routing weights.

Control API (port 9000):
  GET  /status   -> current mode, servers, cycle count
  POST /control  {"mode": ..., "forecaster": ..., "routing": ...}
                 {"reset": true}  -> tear down the pool, clear logs,
                                     recreate the initial servers
"""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
import yaml

import forecasters

CONFIG_PATH = os.environ.get("CONFIG_PATH", "/app/config.yaml")
PROM_URL = os.environ.get("PROMETHEUS_URL", "http://lb-prometheus:9090")
NETWORK = os.environ.get("NETWORK", "lbnet")
WEB_IMAGE = os.environ.get("WEB_IMAGE", "lb-web:latest")
UPSTREAM_CONF = os.environ.get("UPSTREAM_CONF", "/lb/upstream.conf")
TARGETS_FILE = os.environ.get("TARGETS_FILE", "/targets/web.json")
LOG_PATH = os.environ.get("LOG_PATH", "/logs/cycles.jsonl")

RATE_QUERY = 'sum(rate(http_requests_total[1m]))'
CPU_QUERY = ('avg(rate(container_cpu_usage_seconds_total'
             '{name=~"/lb-web.*"}[1m]))')


def load_config():
    defaults = {
        "interval_seconds": 30, "margin": 0.15,
        "capacity_per_server": 100, "target_utilization": 0.70,
        "n_min": 1, "n_max": 10, "initial_servers": 3,
        "cooldown_seconds": 300, "window_size": 12,
        "work_ms": 20,
    }
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            defaults.update(yaml.safe_load(f) or {})
    return defaults


class Controller:
    def __init__(self, docker_client, cfg):
        self.docker = docker_client
        self.cfg = cfg
        self.mode = "baseline"        # baseline | forecast
        self.forecaster = "none"      # none | arima | xgboost | auto
        self.routing = "round_robin"  # round_robin | capacity
        self.servers = []             # container names, creation order
        self.run_id = 0
        self.window = []              # recent request-rate samples
        self.prev_forecast = None     # (value, ts) for sMAPE
        self.smapes = []
        self.last_action_ts = 0
        self.cycle = 0
        self.lock = threading.Lock()
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        self._active_servers_gauge = None

    # ------------------------------------------------------------ prometheus
    def prom_query(self, query):
        try:
            r = requests.get(f"{PROM_URL}/api/v1/query",
                             params={"query": query}, timeout=10)
            res = r.json()["data"]["result"]
            return float(res[0]["value"][1]) if res else None
        except Exception as e:
            print(f"[ctrl] prometheus query failed: {e}", flush=True)
            return None

    # ------------------------------------------------------------- actuation
    def _next_name(self):
        return f"lb-web-{self.run_id}-{len(self.servers) + 1}"

    def _health_ok(self, name, timeout=120):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                r = requests.get(f"http://{name}:8000/health", timeout=2)
                if r.status_code == 200:
                    return True
            except Exception:
                pass
            time.sleep(2)
        return False

    def _write_upstream(self):
        """Rewrite nginx upstream.conf (atomically) + Prometheus targets."""
        lines = ["upstream web_pool {"]
        for name in self.servers:
            weight = ""
            if self.routing == "capacity":
                weight = f" weight={self._weight_for(name)}"
            lines.append(f"    server {name}:8000{weight};")
        if not self.servers:  # dead placeholder so nginx still starts
            lines.append("    server 127.0.0.1:9;")
        lines.append("}")
        tmp = UPSTREAM_CONF + ".tmp"
        with open(tmp, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, UPSTREAM_CONF)

        targets = [{"targets": [f"{n}:8000"],
                    "labels": {"job": "web"}} for n in self.servers]
        tmp = TARGETS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(targets, f)
        os.replace(tmp, TARGETS_FILE)

        try:
            nginx = self.docker.containers.get("lb-nginx")
            res = nginx.exec_run("nginx -s reload")
            if res.exit_code != 0:
                print(f"[ctrl] nginx reload failed: {res.output!r}",
                      flush=True)
        except Exception as e:
            print(f"[ctrl] nginx reload error: {e}", flush=True)

    def _weight_for(self, name):
        """Capacity score -> nginx weight 1..10 (Exp. 4 routing).

        Score = spare capacity of the server: (1 - cpu_fraction) * C,
        normalised against the pool. A server that just started (no
        CPU data yet) gets a neutral weight of 5.
        """
        cpu = self.prom_query(
            'rate(container_cpu_usage_seconds_total'
            f'{{name=~"/{name}.*"}}[1m])')
        if cpu is None:
            return 5
        spare = max(0.0, 1.0 - min(cpu, 1.0))
        return max(1, min(10, round(1 + 9 * spare)))

    def _scale_to(self, target):
        """Create/remove containers to reach `target` servers.

        Returns (action, scaling_delay_s): action is e.g. 'scale_out 2',
        'scale_in 1' or 'none'; delay is measured only for scale-out.
        """
        now = time.time()
        if target > len(self.servers):
            added, t0 = [], now
            for _ in range(target - len(self.servers)):
                name = self._next_name()
                self.docker.containers.run(
                    WEB_IMAGE, name=name, detach=True, network=NETWORK,
                    environment={"WORK_MS": str(self.cfg["work_ms"])},
                    mem_limit="512m")
                self.servers.append(name)
                added.append(name)
            self._write_upstream()
            healthy = all(self._health_ok(n) for n in added)
            delay = (time.time() - t0) if healthy else None
            self.last_action_ts = now
            return f"scale_out {len(added)}", delay
        if target < len(self.servers):
            removed = self.servers[target:]
            for name in removed:
                try:
                    c = self.docker.containers.get(name)
                    c.stop(timeout=10)
                    c.remove(force=True)
                except Exception as e:
                    print(f"[ctrl] remove {name} failed: {e}", flush=True)
            self.servers = self.servers[:target]
            self._write_upstream()
            self.last_action_ts = now
            return f"scale_in {len(removed)}", None
        return "none", None

    def reset(self):
        """Tear the pool down, clear state, recreate initial servers."""
        with self.lock:
            self.run_id += 1
            for name in list(self.servers):
                try:
                    c = self.docker.containers.get(name)
                    c.stop(timeout=5)
                    c.remove(force=True)
                except Exception:
                    pass
            self.servers = []
            self.window = []
            self.prev_forecast = None
            self.smapes = []
            self.cycle = 0
            self.last_action_ts = 0
            open(LOG_PATH, "w").close()
            self._scale_to(self.cfg["initial_servers"])
            print(f"[ctrl] reset: pool recreated at "
                  f"{self.cfg['initial_servers']} servers", flush=True)

    # -------------------------------------------------------------- the loop
    def _log(self, entry):
        with open(LOG_PATH, "a") as f:
            f.write(json.dumps(entry) + "\n")

    def run_cycle(self):
        with self.lock:
            self.cycle += 1
            now = time.time()
            rate = self.prom_query(RATE_QUERY)
            entry = {"ts": now, "cycle": self.cycle, "mode": self.mode,
                     "forecaster": self.forecaster,
                     "routing": self.routing,
                     "active_servers": len(self.servers)}
            if rate is None:
                entry["note"] = "no metrics yet"
                self._log(entry)
                return
            self.window.append(rate)
            self.window = self.window[-self.cfg["window_size"]:]
            entry["rate"] = round(rate, 2)

            # Forecast error of the previous cycle's prediction.
            if self.prev_forecast is not None:
                pv, _ = self.prev_forecast
                err = forecasters.smape([rate], [pv])
                self.smapes.append(err)
                entry["forecast_smape"] = round(err, 4)
            self.prev_forecast = None

            if self.mode == "baseline":
                cpu = self.prom_query(CPU_QUERY)
                entry["cpu_pct"] = (round(cpu * 100, 1)
                                    if cpu is not None else None)
                target = len(self.servers)
                if (cpu is not None and cpu > 0.70
                        and now - self.last_action_ts
                        >= self.cfg["cooldown_seconds"]):
                    target = min(len(self.servers) + 1,
                                 self.cfg["n_max"])
                elif (cpu is not None and cpu < 0.30
                        and now - self.last_action_ts
                        >= self.cfg["cooldown_seconds"]):
                    target = max(len(self.servers) - 1,
                                 self.cfg["n_min"])
                entry["required_servers"] = target
            else:
                try:
                    if self.forecaster == "auto":
                        value, used = forecasters.auto_forecast(self.window)
                    else:
                        value = forecasters.forecast(self.window,
                                                     self.forecaster)
                        used = self.forecaster
                except ImportError as e:
                    print(f"[ctrl] {self.forecaster} unavailable "
                          f"({e}); falling back to linear", flush=True)
                    value, used = forecasters.linear_forecast(self.window), \
                        "linear(fallback)"
                except Exception as e:
                    print(f"[ctrl] forecast failed ({e}); "
                          f"falling back to linear", flush=True)
                    value, used = forecasters.linear_forecast(self.window), \
                        "linear(fallback)"
                self.prev_forecast = (value, now)
                planning = forecasters.planning_load(
                    value, self.cfg["margin"])
                target = forecasters.server_count(
                    planning, self.cfg["capacity_per_server"],
                    self.cfg["target_utilization"],
                    self.cfg["n_min"], self.cfg["n_max"])
                entry.update({"forecast": round(value, 2),
                              "forecaster_used": used,
                              "planning_load": round(planning, 2),
                              "required_servers": target})
                # Step 5: cool-down — defer, and scale-in at most 1/cycle.
                if (now - self.last_action_ts
                        < self.cfg["cooldown_seconds"]):
                    entry["cooldown"] = "deferred"
                    target = len(self.servers)
                elif target < len(self.servers):
                    target = max(target, len(self.servers) - 1)

            entry["under_provisioned"] = bool(
                entry.get("required_servers", len(self.servers))
                > len(self.servers))
            action, delay = self._scale_to(target)
            entry["action"] = action
            if delay is not None:
                entry["scaling_delay_s"] = round(delay, 2)
            entry["active_servers"] = len(self.servers)
            if self._active_servers_gauge is not None:
                self._active_servers_gauge.set(len(self.servers))
            self._log(entry)
            print(f"[ctrl] cycle {self.cycle}: rate={rate:.1f} "
                  f"req/s target={target} action={action}", flush=True)

    def loop(self):
        while True:
            try:
                self.run_cycle()
            except Exception as e:
                print(f"[ctrl] cycle failed: {e}", flush=True)
            time.sleep(self.cfg["interval_seconds"])


# -------------------------------------------------------------- control API
class ControlHandler(BaseHTTPRequestHandler):
    ctrl = None  # set in main()

    def log_message(self, *args):
        pass

    def _json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/status":
            c = self.ctrl
            self._json(200, {"mode": c.mode, "forecaster": c.forecaster,
                             "routing": c.routing,
                             "active_servers": len(c.servers),
                             "servers": list(c.servers),
                             "cycles": c.cycle})
        else:
            self._json(404, {"error": "unknown endpoint"})

    def do_POST(self):
        if self.path != "/control":
            self._json(404, {"error": "unknown endpoint"})
            return
        try:
            body = json.loads(self.rfile.read(
                int(self.headers.get("Content-Length", 0)) or 0))
        except Exception:
            body = {}
        c = self.ctrl
        if body.get("reset"):
            c.reset()
            self._json(200, {"ok": True, "reset": True})
            return
        with c.lock:
            for key in ("mode", "forecaster", "routing"):
                if key in body:
                    setattr(c, key, body[key])
        self._json(200, {"ok": True, "mode": c.mode,
                         "forecaster": c.forecaster,
                         "routing": c.routing})


def main():
    import docker
    from prometheus_client import Gauge, start_http_server

    cfg = load_config()
    client = docker.from_env()
    ctrl = Controller(client, cfg)
    ctrl._active_servers_gauge = Gauge(
        "lb_active_servers", "Web servers currently in the pool")
    ctrl._active_servers_gauge.set(0)

    # Start from a clean pool.
    ctrl.reset()

    ControlHandler.ctrl = ctrl
    api = ThreadingHTTPServer(("0.0.0.0", 9000), ControlHandler)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    start_http_server(9100)  # controller's own /metrics
    print("[ctrl] control API on :9000, metrics on :9100", flush=True)
    print(f"[ctrl] mode={ctrl.mode} forecaster={ctrl.forecaster} "
          f"routing={ctrl.routing}", flush=True)
    ctrl.loop()


if __name__ == "__main__":
    main()
