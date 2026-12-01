"""Locust load shapes for the five workload scenarios (paper Table IV).

  S1  Steady rate    — constant 50 users (capacity)
  S2  Diurnal cycle  — users rise and fall like a sine wave (lead time)
  S3  Flash crowd    — 10 users, spike to 200 mid-run (burst, margin)
  S4  Spike, decay   — spike to 150, then exponential decay (cool-down)
  S5  Mixed requests — 40 users hitting / , /api/data, /api/heavy
                       with different weights (routing, MAE)

Scenario and run time come from the environment (set by
experiments/run_experiment.py): SCENARIO, LOCUST_RUN_TIME (seconds).
The shape's tick() returns None when the run time is over, which ends
the test — no --run-time flag needed.
"""
import math
import os
import time

from locust import HttpUser, LoadTestShape, between, task

SCENARIO = os.environ.get("SCENARIO", "S1")
RUN_TIME = int(os.environ.get("LOCUST_RUN_TIME", "600"))
START = time.time()


class WebUser(HttpUser):
    wait_time = between(0.1, 0.5)

    @task(5)
    def index(self):
        self.client.get("/")

    @task(2)
    def api_data(self):
        self.client.get("/api/data")

    @task(1)
    def api_heavy(self):
        self.client.get("/api/heavy")


class Shape(LoadTestShape):
    def tick(self):
        elapsed = time.time() - START
        if elapsed > RUN_TIME:
            return None
        t = elapsed / RUN_TIME  # 0..1 across the run
        if SCENARIO == "S1":
            users = 50
        elif SCENARIO == "S2":
            users = int(20 + 30 * (0.5 + 0.5 * math.sin(2 * math.pi * t)))
        elif SCENARIO == "S3":
            users = 200 if 0.4 < t < 0.5 else 10
        elif SCENARIO == "S4":
            if t < 0.3:
                users = 20
            elif t < 0.4:
                users = 150
            else:
                users = int(150 * math.exp(-(t - 0.4) * 8)) + 20
        elif SCENARIO == "S5":
            users = 40
        else:
            users = 50
        return (users, 10)
