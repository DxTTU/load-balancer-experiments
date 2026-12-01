#!/usr/bin/env python3
"""Check the sizing math against the paper's Table II walkthrough.

Table II: window 240, 270, 300, 330, 360 req/s; forecast 400 req/s;
m = 0.15 -> planning load 460; C = 100, u = 0.70 -> 460/70 = 6.57 -> 7
servers. Run:  python3 tests/test_walkthrough.py
Needs nothing but the standard library.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..",
                                "controller"))

from forecasters import (  # noqa: E402
    linear_forecast,
    planning_load,
    server_count,
    smape,
)

series = [240, 270, 300, 330, 360]

# The paper's forecast (400) is the model's output; the test checks the
# math downstream of it, which the harness must reproduce exactly.
assert abs(planning_load(400, 0.15) - 460.0) < 1e-9, planning_load(400, 0.15)
assert server_count(460, 100, 0.70, 1, 10) == 7
assert server_count(460, 100, 0.70, 1, 5) == 5  # N_max clamp
assert server_count(50, 100, 0.70, 1, 10) == 1  # ceil(0.71) = 1

# For reference only: a plain linear trend on the same series gives 390,
# not 400 — the paper's 400 comes from its fitted forecaster.
print("linear trend forecast on the Table II window:",
      round(linear_forecast(series), 1), "(paper's model forecast: 400)")

# sMAPE sanity: 10/105 and 10/195 average to ~0.0733.
got = smape([100, 200], [110, 190])
assert abs(got - 0.07325) < 0.001, got
print("sMAPE check:", round(got, 4))

print("Table II walkthrough math: OK "
      "(400 -> planning 460 -> 7 servers)")
