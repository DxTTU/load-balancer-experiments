#!/usr/bin/env python3
"""Tiny web server for the load-balancer experiment testbed.

Serves three endpoints with different costs so the Locust workloads can
mix them (scenario S5), burns a configurable amount of CPU per request so
the pool genuinely saturates under load, and sheds load with 503s when
overloaded so error rate is a meaningful metric.

Metrics (Prometheus, on /metrics):
  http_requests_total{method,endpoint,status}
  http_request_duration_seconds{endpoint}  (histogram)
  http_requests_in_flight

Health: GET /health returns 200 immediately (the controller uses it to
measure scaling delay).
"""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

PORT = int(os.environ.get("PORT", "8000"))
WORK_MS = float(os.environ.get("WORK_MS", "20"))
HEAVY_MULT = float(os.environ.get("HEAVY_MULT", "3"))
SERVER_ID = os.environ.get("HOSTNAME", "web-?")
# Shed load once this many requests are in flight at once.
OVERLOAD_IN_FLIGHT = int(os.environ.get("OVERLOAD_IN_FLIGHT", "100"))

REQUESTS = Counter(
    "http_requests_total", "Total HTTP requests",
    ["method", "endpoint", "status"])
LATENCY = Histogram(
    "http_request_duration_seconds", "Request latency in seconds",
    ["endpoint"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10))
IN_FLIGHT = Gauge("http_requests_in_flight", "Requests currently served")

_in_flight = 0
_in_flight_lock = threading.Lock()


def burn_cpu(ms):
    """Busy-loop for ms milliseconds (real CPU, not a sleep)."""
    end = time.perf_counter() + ms / 1000.0
    while time.perf_counter() < end:
        pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep stdout clean
        pass

    def do_GET(self):
        if self.path == "/metrics":
            body = generate_latest()
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE_LATEST)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/health":
            self._reply(200, {"status": "ok", "server": SERVER_ID})
            return

        if self.path == "/":
            endpoint, work = "index", WORK_MS
        elif self.path == "/api/data":
            endpoint, work = "api_data", WORK_MS * 2
        elif self.path == "/api/heavy":
            endpoint, work = "api_heavy", WORK_MS * HEAVY_MULT
        else:
            self._reply(404, {"error": "not found"})
            REQUESTS.labels("GET", "unknown", "404").inc()
            return

        start = time.time()
        global _in_flight
        with _in_flight_lock:
            _in_flight += 1
            overloaded = _in_flight > OVERLOAD_IN_FLIGHT
        IN_FLIGHT.set(_in_flight)
        try:
            if overloaded:
                status = 503
                self._reply(status, {"error": "overloaded",
                                     "server": SERVER_ID})
            else:
                burn_cpu(work)
                status = 200
                self._reply(status, {"server": SERVER_ID,
                                     "endpoint": endpoint})
        finally:
            with _in_flight_lock:
                _in_flight -= 1
            IN_FLIGHT.set(_in_flight)
        REQUESTS.labels("GET", endpoint, str(status)).inc()
        LATENCY.labels(endpoint).observe(time.time() - start)

    def _reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    print(f"web server {SERVER_ID} on :{PORT} "
          f"(work {WORK_MS} ms, heavy x{HEAVY_MULT})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
