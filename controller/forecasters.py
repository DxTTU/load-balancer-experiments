"""Forecasters and sizing math for the load-balancer controller.

Implements the paper's Section V formulas:
  (2)  L(t+1) = forecast * (1 + m)            planning load
  (3)  N(t+1) = clamp(ceil(L / (C * u)), N_min, N_max)

Forecasters (lazy imports — a missing optional library only disables
that method, it never breaks the module):
  linear   least-squares trend (always available, fallback)
  naive    last value (always available)
  arima    statsmodels ARIMA(1,1,1)
  xgboost  XGBoost on lag features
  lstm     tiny PyTorch LSTM trained on the sliding window
  auto     backtests every available method on recent history and picks
           the lowest sMAPE — this is Experiment 4's "best forecaster".
"""
import math

try:
    import numpy as _np
except ImportError:  # numpy ships with statsmodels/xgboost/torch anyway
    _np = None


# ---------------------------------------------------------------- forecasts
def linear_forecast(series):
    """Least-squares trend, next point. Needs no libraries."""
    n = len(series)
    if n == 0:
        return 0.0
    if n == 1:
        return float(series[0])
    mx = (n - 1) / 2.0
    my = sum(series) / n
    den = sum((x - mx) ** 2 for x in range(n))
    slope = (sum((x - mx) * (y - my) for x, y in enumerate(series)) / den
             if den else 0.0)
    return (my - slope * mx) + slope * n


def naive_forecast(series):
    return float(series[-1]) if series else 0.0


def arima_forecast(series):
    from statsmodels.tsa.arima.model import ARIMA
    model = ARIMA(series, order=(1, 1, 1)).fit()
    return float(model.forecast(steps=1)[0])


def xgboost_forecast(series, lags=5):
    import numpy as np
    from xgboost import XGBRegressor
    if len(series) <= lags:
        return linear_forecast(series)
    X = np.array([series[i:i + lags]
                  for i in range(len(series) - lags)])
    y = np.array(series[lags:])
    model = XGBRegressor(n_estimators=100, max_depth=3)
    model.fit(X, y)
    return float(model.predict(np.array([series[-lags:]]))[0])


def lstm_forecast(series, lags=10, epochs=60):
    import numpy as np
    import torch
    import torch.nn as nn
    if len(series) < lags + 5:
        return linear_forecast(series)
    data = np.array(series, dtype=np.float32)
    mean, std = float(data.mean()), float(data.std()) or 1.0
    norm = (data - mean) / std
    X = np.stack([norm[i:i + lags] for i in range(len(norm) - lags)])
    y = norm[lags:]
    Xt = torch.tensor(X).unsqueeze(-1)
    yt = torch.tensor(y).unsqueeze(-1)

    class Net(nn.Module):
        def __init__(self):
            super().__init__()
            self.lstm = nn.LSTM(1, 16, batch_first=True)
            self.fc = nn.Linear(16, 1)

        def forward(self, x):
            out, _ = self.lstm(x)
            return self.fc(out[:, -1, :])

    torch.manual_seed(0)
    net = Net()
    opt = torch.optim.Adam(net.parameters(), lr=0.01)
    loss_fn = nn.MSELoss()
    net.train()
    for _ in range(epochs):
        opt.zero_grad()
        loss = loss_fn(net(Xt), yt)
        loss.backward()
        opt.step()
    net.eval()
    with torch.no_grad():
        pred = net(torch.tensor(norm[-lags:]).unsqueeze(0)
                   .unsqueeze(-1)).item()
    return float(pred * std + mean)


_METHODS = {
    "linear": linear_forecast,
    "naive": naive_forecast,
    "arima": arima_forecast,
    "xgboost": xgboost_forecast,
    "lstm": lstm_forecast,
}


def forecast(series, method):
    """Forecast the next value of series with the named method.

    Raises ImportError if the method's library is missing — the caller
    catches it and falls back (see controller.py).
    """
    fn = _METHODS[method.lower()]
    return fn(list(series))


def backtest_smape(series, method, points=6):
    """One-step-ahead sMAPE of method over the last `points` of series."""
    if len(series) < points + 2:
        return float("inf")
    errs = []
    for i in range(len(series) - points, len(series)):
        try:
            pred = _METHODS[method](series[:i])
        except Exception:
            return float("inf")
        errs.append(smape([series[i]], [pred]))
    return sum(errs) / len(errs) if errs else float("inf")


def auto_forecast(series):
    """Pick the available method with the lowest backtest sMAPE.

    Returns (value, method_name). The paper expects LSTM to win; if
    torch is not installed it simply is not in the running and the
    chosen method is reported honestly in the cycle log.
    """
    best, best_err = None, float("inf")
    for method in ("arima", "xgboost", "lstm", "linear"):
        err = backtest_smape(series, method)
        if err < best_err:
            best, best_err = method, err
    if best is None:  # unreachable — linear always works
        return linear_forecast(series), "linear"
    return _METHODS[best](series), best


# ------------------------------------------------------------------- sizing
def smape(actual, predicted):
    """Symmetric mean absolute percentage error (fraction, not %)."""
    if len(actual) != len(predicted) or not actual:
        return float("nan")
    errs = []
    for a, p in zip(actual, predicted):
        denom = (abs(a) + abs(p)) / 2.0
        errs.append(0.0 if denom == 0 else abs(a - p) / denom)
    return sum(errs) / len(errs)


def planning_load(forecast_value, margin):
    """Paper eq. (2): L(t+1) = forecast * (1 + m)."""
    return forecast_value * (1 + margin)


def server_count(planning, capacity, target_util, n_min, n_max):
    """Paper eq. (3): N = clamp(ceil(L / (C * u)), N_min, N_max)."""
    n = math.ceil(planning / (capacity * target_util))
    return max(n_min, min(n_max, n))
