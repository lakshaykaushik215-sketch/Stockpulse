"""The team AI: RNN, LSTM and GRU trained together on many stocks at once.

One stock alone has only ~250 test days, too few to prove a model beats luck, so the
per-stock models were almost always left out. Training on 50+ stocks gives the models
tens of thousands of examples, and the test (on the last 20% of days for every stock,
never seen in training) is big enough to show whether they really help.

The three models then vote together (the average of their chances), which is steadier
than any one of them. Each stock still gets its own check: how the team did on that
stock's own test days.
"""
import asyncio
import logging
import math
import time
from datetime import datetime

import numpy as np

from . import ml

log = logging.getLogger(__name__)

MAX_TRAIN = 24000          # windows used for training (keeps the small server fast)
MAX_DAYS = 3 * 250         # last ~3 years of each stock (memory: the server has 512 MB)
MAX_STOCKS = 90
_state = {"day": None, "models": None, "report": None, "busy": False}
_series: dict = {}         # symbol -> (day, close, volume, days) recent daily prices
_lock = asyncio.Lock()


def _today():
    return datetime.now(ml.IST).strftime("%Y-%m-%d")


def _windows(close, volume, ts):
    """Like ml.make_dataset, plus the date index of each window."""
    X, y, rets, latest = ml.make_dataset(close, volume)
    start = 25 + ml.WINDOW
    t_idx = np.array([ts[t - 1] for t in range(start, start + len(X))]) if len(X) else np.array([])
    return X, y, rets, latest, t_idx


def fit(series: dict, seeds=(0,)) -> dict:
    """series: {symbol: (close, volume, timestamps)}. Trains the team and tests it."""
    parts = []
    for sym, (c, v, ts) in series.items():
        c = np.asarray(c, float)
        if len(c) < 120:
            continue
        X, y, r, latest, t_idx = _windows(c[-MAX_DAYS:], v[-MAX_DAYS:], ts[-MAX_DAYS:])
        if len(X) < 60:
            continue
        X = X.astype(np.float32)
        n_test = max(20, int(len(X) * 0.2))
        parts.append((sym, X, y, r, t_idx, len(X) - n_test))
    if len(parts) < 5:
        return {"ok": False, "reason": f"only {len(parts)} stocks with enough history"}
    # training: everything before each stock's test part (minus a gap), sorted by date so the
    # early-stopping check uses the newest training days
    tr = [(X[:s - ml.HORIZON], y[:s - ml.HORIZON], t[:s - ml.HORIZON]) for _, X, y, r, t, s in parts]
    Xtr = np.concatenate([a for a, _, _ in tr])
    ytr = np.concatenate([b for _, b, _ in tr])
    ttr = np.concatenate([c for _, _, c in tr])
    order = np.argsort(ttr, kind="stable")
    Xtr, ytr = Xtr[order], ytr[order]
    if len(Xtr) > MAX_TRAIN:                       # keep the newest examples
        Xtr, ytr = Xtr[-MAX_TRAIN:], ytr[-MAX_TRAIN:]
    mu = Xtr.reshape(-1, Xtr.shape[2]).mean(0)
    sd = Xtr.reshape(-1, Xtr.shape[2]).std(0) + 1e-9
    Xtr = (Xtr - mu) / sd
    nets = {k: [ml.train(k, Xtr, ytr, seed=s, epochs=25, patience=4) for s in seeds] for k in ml.MODELS}

    def probs(Xn):
        each = {k: np.mean([n.predict(Xn) for n in nets[k]], axis=0) for k in ml.MODELS}
        each["TEAM"] = np.mean([each[k] for k in ml.MODELS], axis=0)
        return each
    # test on every stock's unseen last 20%
    all_y, all_r, all_p, base_hits = [], [], {k: [] for k in ml.MODELS + ("TEAM",)}, 0
    per_stock = {}
    for sym, X, y, r, t, s in parts:
        Xte = (X[s:] - mu) / sd
        yte, rte = y[s:], r[s:]
        p = probs(Xte)
        for k in p:
            all_p[k].append(p[k])
        all_y.append(yte)
        all_r.append(rte)
        maj = 1.0 if y[:s].mean() >= 0.5 else 0.0
        base_hits += float((yte == maj).sum())
        pred = (p["TEAM"] >= 0.5).astype(float)
        per_stock[sym] = {"accuracy": round(float((pred == yte).mean()), 4), "days": int(len(yte)),
                          "baseline": round(float((yte == maj).mean()), 4)}
    Y = np.concatenate(all_y)
    R = np.concatenate(all_r)
    n = len(Y)
    base = max(base_hits / n, 0.5)                  # never easier than a coin flip
    models = {}
    for k in all_p:
        P = np.concatenate(all_p[k])
        pred = (P >= 0.5).astype(float)
        acc = float((pred == Y).mean())
        up = float(R[pred == 1].mean()) if (pred == 1).any() else 0.0
        dn = float(R[pred == 0].mean()) if (pred == 0).any() else 0.0
        # confident calls (chance ≥ 60% or ≤ 40%): how often right
        conf = (P >= 0.6) | (P <= 0.4)
        cacc = float((pred[conf] == Y[conf]).mean()) if conf.sum() >= 30 else None
        models[k] = {"accuracy": round(acc, 4), "edge": round(acc - base, 4),
                     "avg_ret_when_up": round(up * 100, 2), "avg_ret_when_down": round(dn * 100, 2),
                     "confident_share": round(float(conf.mean()), 3), "confident_accuracy": None if cacc is None else round(cacc, 4)}
    n_eff = n / 2.5                                  # 5-day windows overlap
    need = max(0.01, 2.0 * math.sqrt(0.25 / n_eff))
    team = models["TEAM"]
    P = np.concatenate(all_p["TEAM"])
    # Does the team pick better days? Compare the average 5-day move on its 30% most bullish
    # calls with its 30% most bearish, and check that gap is bigger than luck (t-test, with
    # the overlap of 5-day windows taken into account).
    hi_cut, lo_cut = np.quantile(P, 0.7), np.quantile(P, 0.3)
    top, bot = R[P >= hi_cut], R[P <= lo_cut]
    gap = float(top.mean() - bot.mean()) if len(top) and len(bot) else 0.0
    se = float(R.std()) * math.sqrt(2.5 / max(1, len(top)) + 2.5 / max(1, len(bot)))
    t = gap / se if se else 0.0
    team["top_vs_bottom"] = round(gap * 100, 2)
    team["t"] = round(t, 2)
    acc_w = max(0.0, min(1.0, team["edge"] / need)) if team["edge"] > 0 and team["accuracy"] > 0.5 else 0.0
    rank_w = max(0.0, min(1.0, (t - 1.0) / 1.5))      # t 1.0 → 0, t 2.5 → full weight
    weight = round(max(acc_w, rank_w), 2)
    quant = [round(float(x), 5) for x in np.quantile(P, np.linspace(0, 1, 101))]
    # what actually happened next, for each tenth of the team's calls (most bearish .. most bullish)
    edges = np.quantile(P, np.linspace(0, 1, 11))
    bins = np.clip(np.searchsorted(edges, P, side="right") - 1, 0, 9)
    calib = [{"up": round(float(Y[bins == b].mean()), 3) if (bins == b).any() else None,
              "ret": round(float(R[bins == b].mean()) * 100, 2) if (bins == b).any() else None} for b in range(10)]
    move = _fit_move(parts, tr_order=order, Xtr=Xtr, mu=mu, sd=sd)
    report = {"ok": True, "stocks": len(parts), "test_windows": int(n), "train_windows": int(len(Xtr)),
              "move": move["report"],
              "baseline": round(base, 4), "needed_edge": round(need, 4), "models": models,
              "weight": weight, "trusted": weight >= 0.99, "per_stock": per_stock, "day": _today(),
              "quantiles": quant, "calib": calib, "up_rate": round(float(Y.mean()), 3)}
    return {"ok": True, "nets": nets, "move_nets": move["nets"], "mu": mu, "sd": sd, "report": report}


def _scale(X):
    """A stock's usual 5-day move at each window: its 20-day daily volatility × √5 (feature 3, raw)."""
    return np.maximum(X[:, -1, 3].astype(float), 1e-4) * math.sqrt(ml.HORIZON)


def _fit_move(parts, tr_order, Xtr, mu, sd) -> dict:
    """Second job for the same three models: will the next 5 days move MORE than usual for this stock?
    Big and small moves come in clusters, so this is far more predictable than the direction.
    Tested like the direction: on each stock's last 20% of days, never seen in training."""
    H = ml.HORIZON
    mtr = np.concatenate([np.abs(r[:s - H]) / _scale(X[:s - H]) for _, X, y, r, t, s in parts])[tr_order]
    mtr = mtr[-len(Xtr):]
    thr = float(np.median(mtr))
    ybig = (mtr > thr).astype(float)
    nets = {k: [ml.train(k, Xtr, ybig, seed=7, epochs=15, patience=3)] for k in ml.MODELS}
    P, M, odd = [], [], []
    for i, (_, X, y, r, t, s) in enumerate(parts):
        Xte = (X[s:] - mu) / sd
        P.append(np.mean([nets[k][0].predict(Xte) for k in ml.MODELS], axis=0))
        M.append(np.abs(r[s:]) / _scale(X[s:]))
        odd.append(np.full(len(P[-1]), i % 2))
    P, M, odd = np.concatenate(P), np.concatenate(M), np.concatenate(odd)
    big = (M > thr).astype(float)
    acc = float(((P >= 0.5) == (big == 1)).mean())
    base_acc = float(max(big.mean(), 1 - big.mean()))
    edges = np.quantile(P, np.linspace(0, 1, 11))

    def calib(mask):
        b = np.clip(np.searchsorted(edges, P[mask], side="right") - 1, 0, 9)
        mm = M[mask]
        return [float(mm[b == j].mean()) if (b == j).any() else float(mm.mean()) for j in range(10)]
    # calibrate on half the stocks, judge on the other half (so the test is fair)
    cal_a = calib(odd == 0)
    bt = np.clip(np.searchsorted(edges, P[odd == 1], side="right") - 1, 0, 9)
    pred = np.array([cal_a[j] for j in bt])
    actual = M[odd == 1]
    const = float(M[odd == 0].mean())
    mae_model = float(np.abs(actual - pred).mean())
    mae_base = float(np.abs(actual - const).mean())
    better = 1 - mae_model / mae_base if mae_base else 0.0
    cal_all = calib(np.ones(len(P), bool))
    mean_all = float(M.mean())
    trusted = better >= 0.02 and acc >= base_acc + 0.02
    rep = {"accuracy": round(acc, 4), "baseline": round(base_acc, 4), "better": round(better, 4),
           "trusted": trusted, "edges": [round(float(e), 5) for e in edges],
           "factor": [round(c / mean_all, 3) for c in cal_all], "windows": int(len(P))}
    return {"nets": nets, "report": rep}


def ready() -> bool:
    return bool(_state["models"])


def report() -> dict | None:
    return _state["report"]


def predict(close, volume=None) -> dict | None:
    """Team chance the price is higher in 5 trading days, for any stock with ~45+ days of prices."""
    m = _state["models"]
    if not m:
        return None
    close = np.asarray(close, float)
    if len(close) < ml.WINDOW + 26:
        return None
    f = ml.make_features(close, volume)
    x = ((f[-ml.WINDOW:] - m["mu"]) / m["sd"])[None]
    each = {k: float(np.mean([n.predict(x)[0] for n in m["nets"][k]])) for k in ml.MODELS}
    team = float(np.mean(list(each.values())))
    q = (_state["report"] or {}).get("quantiles") or []
    pct = int(np.searchsorted(q, team)) if q else 50        # 0..100: how bullish vs. all tested calls
    cal = ((_state["report"] or {}).get("calib") or [{}] * 10)[min(9, pct // 10)]
    out = {"team": round(team, 3), "each": {k: round(v, 3) for k, v in each.items()}, "rank": min(100, pct),
           "calib_up": cal.get("up"), "calib_ret": cal.get("ret")}
    mv = (_state["report"] or {}).get("move")
    if mv and m.get("move_nets"):
        pb = float(np.mean([m["move_nets"][k][0].predict(x)[0] for k in ml.MODELS]))
        j = int(np.clip(np.searchsorted(mv["edges"], pb, side="right") - 1, 0, 9))
        out.update(move_prob=round(pb, 3), move_factor=mv["factor"][j], move_trusted=mv["trusted"])
    return out


def stock_view(sym: str, close, volume=None) -> dict | None:
    """Everything the advice needs for one stock from the team AI."""
    rep = _state["report"]
    p = predict(close, volume)
    if not p or not rep:
        return None
    ps = rep["per_stock"].get(sym)
    w = rep["weight"]
    if ps and ps["days"] >= 40 and ps["accuracy"] < 0.47:
        w = round(w * 0.5, 2)                       # did poorly on this stock's own test: counts less
    return {"ok": True, "team": True, "prob": p["team"], "each": p["each"], "weight": w, "rank": p["rank"],
            "calib_up": p["calib_up"], "calib_ret": p["calib_ret"], "up_rate": rep.get("up_rate", 0.5),
            "trusted": w > 0, "stock_test": ps, "pool": {k: rep[k] for k in ("stocks", "test_windows", "baseline",
                                                                                "needed_edge", "weight")},
            "team_test": rep["models"]["TEAM"], "models_test": {k: rep["models"][k] for k in ml.MODELS},
            "horizon": ml.HORIZON, "move_factor": p.get("move_factor"), "move_trusted": p.get("move_trusted", False),
            "move_prob": p.get("move_prob")}


async def history(source, sym: str) -> list:
    """Daily prices; a BSE stock with little history on BSE uses its NSE twin (same company, ~same price)."""
    try:
        days = [d for d in await source.daily(sym) if d[1]]
    except Exception as e:  # noqa: BLE001
        log.info("no history for %s (%s)", sym, e)
        days = []
    if len(days) < 250 and sym.endswith(".BO"):
        try:
            twin = [d for d in await source.daily(sym[:-3] + ".NS") if d[1]]
        except Exception:  # noqa: BLE001
            twin = []
        if len(twin) > len(days):
            log.info("%s: using NSE price history (%d days instead of %d)", sym, len(twin), len(days))
            days = twin
    return days


async def ensure(source, symbols: list[str]) -> dict | None:
    """Train once a day on the given stocks (one run at a time)."""
    if _state["day"] == _today() and _state["models"]:
        return _state["report"]
    async with _lock:
        if _state["day"] == _today() and _state["models"]:
            return _state["report"]
        series = {}
        for s in symbols:
            days = await history(source, s)
            _series[s] = (_today(), days)
            if len(days) >= 120:
                series[s] = ([d[1] for d in days], [d[2] or 0 for d in days], [d[0] for d in days])
            await asyncio.sleep(0.2)
        t0 = time.time()
        if len(series) > MAX_STOCKS:
            series = dict(list(series.items())[:MAX_STOCKS])
        res = await asyncio.to_thread(fit, series)
        import gc
        gc.collect()
        if not res.get("ok"):
            log.warning("team AI not trained: %s", res.get("reason"))
            return None
        _state.update(day=_today(), models={"nets": res["nets"], "move_nets": res.get("move_nets"),
                                            "mu": res["mu"], "sd": res["sd"]},
                      report=res["report"])
        log.info("team AI trained on %d stocks in %.0fs: team accuracy %.3f vs %.3f (weight %.2f)",
                 res["report"]["stocks"], time.time() - t0, res["report"]["models"]["TEAM"]["accuracy"],
                 res["report"]["baseline"], res["report"]["weight"])
        return res["report"]


async def daily(source, sym: str) -> list:
    hit = _series.get(sym)
    if hit and hit[0] == _today():
        return hit[1]
    days = await history(source, sym)
    _series[sym] = (_today(), days)
    return days


async def view_for(source, sym: str) -> dict | None:
    """The team AI's view on one stock, in the same shape the advice uses for the AI."""
    if not ready():
        return None
    days = await daily(source, sym)
    if len(days) < ml.WINDOW + 26:
        return None
    v = stock_view(sym, [d[1] for d in days], [d[2] or 0 for d in days])
    if not v:
        return None
    w = v["weight"]
    rep = _state["report"]
    team_test = rep["models"]["TEAM"]
    res = {"ok": True, "team": True, "best": "AI team", "trusted": w > 0, "weight": w, "horizon": ml.HORIZON,
           "call_prob": v["calib_up"], "rank": v["rank"], "each": v["each"], "calib_ret": v["calib_ret"],
           "up_rate": v["up_rate"], "stock_test": v["stock_test"], "stocks": rep["stocks"],
           "test_windows": rep["test_windows"], "team_test": team_test, "models_test": v["models_test"],
           "baseline": rep["baseline"], "move_factor": v.get("move_factor"), "move_trusted": v.get("move_trusted"),
           "move_test": rep.get("move")}
    if w > 0 and v["calib_up"] is not None:
        res["prob_up"] = v["calib_up"]
    try:
        ml.record(sym, days, {"ok": True, "call_prob": v["calib_up"], "best": "TEAM", "trusted": w > 0})
    except Exception:  # noqa: BLE001
        pass
    return res
