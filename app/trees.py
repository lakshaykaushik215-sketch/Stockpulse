"""The fourth model: gradient-boosted decision trees ("the tree model").

Its job is the question a trade really depends on: if I buy now with a stop loss one "risk"
below and a target two risks above, does the price hit the TARGET before the STOP within
10 trading days? (A risk = about two normal days' move of that stock.)

Trees are good at mixing many different signals: the stock's own trend and momentum, volume,
volatility, and how the whole market (Nifty) is doing, including how the stock is doing
compared with the market.

Honest test, like the other models: trained on older days, tested on each stock's last 20%
of days it never saw. It only counts when the trades it likes did clearly better than taking
every trade (more target hits and a better average result).

Written in plain numpy (no extra libraries), small enough for the 512 MB server.
"""
import asyncio
import logging
import math
from datetime import datetime, timedelta, timezone

import numpy as np

log = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))
HOLD_DAYS = 10
RISK_DAYS = 2.0          # stop = 2 normal days' moves below; target = twice that above
REWARD = 2.0
MAX_DAYS = 3 * 250
FEATURES = ["ret 1d", "ret 5d", "ret 20d", "ret 60d", "vs 20-day avg", "vs 50-day avg", "vs 200-day avg",
            "volatility", "volatility change", "RSI", "volume vs avg", "52-week position",
            "Nifty 5d", "Nifty 20d", "Nifty vs 50-day avg", "vs Nifty 20d", "up days of last 10"]
_state = {"day": None, "model": None, "report": None}
_lock = asyncio.Lock()


def _today():
    return datetime.now(IST).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- features and labels
def _sma(x, n):
    c = np.cumsum(np.insert(x, 0, 0.0))
    out = np.full(len(x), np.nan)
    out[n - 1:] = (c[n:] - c[:-n]) / n
    return out


def _roll_std(x, n):
    out = np.full(len(x), np.nan)
    for i in range(n - 1, len(x)):
        out[i] = x[i - n + 1:i + 1].std()
    return out


def features(close, volume, nifty_close=None) -> np.ndarray:
    """One row per day (NaN where not enough history yet). nifty_close: aligned to the same days."""
    c = np.asarray(close, float)
    n = len(c)
    lr = np.diff(np.log(c), prepend=np.log(c[0]))

    def ret(k):
        r = np.full(n, np.nan)
        r[k:] = c[k:] / c[:-k] - 1
        return r
    vol20 = _roll_std(lr, 20)
    vol60 = _roll_std(lr, 60)
    gain = np.where(lr > 0, lr, 0.0)
    loss = np.where(lr < 0, -lr, 0.0)
    ag, al = _sma(gain, 14), _sma(loss, 14)
    rsi = np.where(al > 0, 1 - 1 / (1 + ag / np.maximum(al, 1e-12)), 1.0) - 0.5
    v = np.asarray(volume if volume is not None else np.ones(n), float) + 1
    vr = np.log(v / np.where(np.isnan(_sma(v, 20)), v, _sma(v, 20)))
    hi = np.array([c[max(0, i - 249):i + 1].max() for i in range(n)])
    lo = np.array([c[max(0, i - 249):i + 1].min() for i in range(n)])
    pos = np.where(hi > lo, (c - lo) / np.maximum(hi - lo, 1e-9), 0.5)
    ups = np.full(n, np.nan)
    upd = (lr > 0).astype(float)
    cs = np.cumsum(np.insert(upd, 0, 0))
    ups[10:] = (cs[11:] - cs[1:-10]) / 10
    cols = [ret(1), ret(5), ret(20), ret(60), c / _sma(c, 20) - 1, c / _sma(c, 50) - 1, c / _sma(c, 200) - 1,
            vol20, vol20 / vol60 - 1, rsi, vr, pos]
    if nifty_close is not None and len(nifty_close) == n:
        nc = np.asarray(nifty_close, float)
        n5 = np.full(n, np.nan)
        n20 = np.full(n, np.nan)
        n5[5:] = nc[5:] / nc[:-5] - 1
        n20[20:] = nc[20:] / nc[:-20] - 1
        cols += [n5, n20, nc / _sma(nc, 50) - 1, ret(20) - n20]
    else:
        cols += [np.full(n, np.nan)] * 4
    cols.append(ups)
    return np.stack(cols, axis=1).astype(np.float32)


def labels(close, vol20) -> tuple[np.ndarray, np.ndarray]:
    """(hit target before stop within HOLD_DAYS: 1/0/NaN, result in risks: +2, -1 or the close-out move)."""
    c = np.asarray(close, float)
    n = len(c)
    y = np.full(n, np.nan)
    res = np.full(n, np.nan)
    for t in range(n - HOLD_DAYS):
        s = vol20[t]
        if not np.isfinite(s) or s <= 0:
            continue
        risk = c[t] * s * RISK_DAYS
        stop, tgt = c[t] - risk, c[t] + REWARD * risk
        out = None
        for k in range(t + 1, t + 1 + HOLD_DAYS):
            if c[k] <= stop:
                out = (0.0, -1.0)
                break
            if c[k] >= tgt:
                out = (1.0, REWARD)
                break
        if out is None:
            out = (0.0, (c[t + HOLD_DAYS] - c[t]) / risk)
        y[t], res[t] = out
    return y, res


# ---------------------------------------------------------------- gradient-boosted trees (numpy)
class GBM:
    def __init__(self, n_trees=120, depth=3, lr=0.08, bins=24, min_leaf=80, subsample=0.7, seed=0):
        self.n_trees, self.depth, self.lr, self.bins, self.min_leaf = n_trees, depth, lr, bins, min_leaf
        self.subsample, self.seed = subsample, seed

    def _bin(self, X):
        return np.stack([np.clip(np.searchsorted(self.edges[j], X[:, j], side="right"), 0, self.bins - 1)
                         for j in range(X.shape[1])], axis=1).astype(np.int16)

    def fit(self, X, y, Xv=None, yv=None):
        X = np.where(np.isfinite(X), X, 0.0)
        qs = np.linspace(0, 1, self.bins + 1)[1:-1]
        self.edges = [np.unique(np.quantile(X[:, j], qs)) for j in range(X.shape[1])]
        B = self._bin(X)
        p0 = min(max(y.mean(), 1e-3), 1 - 1e-3)
        self.base = math.log(p0 / (1 - p0))
        F = np.full(len(y), self.base)
        self.trees = []
        rng = np.random.default_rng(self.seed)
        best, best_n, bad = 1e9, 0, 0
        Fv = None
        if Xv is not None:
            Bv = self._bin(np.where(np.isfinite(Xv), Xv, 0.0))
            Fv = np.full(len(yv), self.base)
        for t in range(self.n_trees):
            p = 1 / (1 + np.exp(-F))
            g, h = p - y, np.maximum(p * (1 - p), 1e-6)
            idx = rng.random(len(y)) < self.subsample
            tree = self._grow(B[idx], g[idx], h[idx])
            self.trees.append(tree)
            F += self.lr * self._apply(tree, B)
            if Fv is not None:
                Fv += self.lr * self._apply(tree, Bv)
                pv = 1 / (1 + np.exp(-Fv))
                ll = -np.mean(yv * np.log(pv + 1e-9) + (1 - yv) * np.log(1 - pv + 1e-9))
                if ll < best - 1e-5:
                    best, best_n, bad = ll, t + 1, 0
                else:
                    bad += 1
                    if bad >= 15:
                        break
        if Fv is not None and best_n:
            self.trees = self.trees[:best_n]
        return self

    def _grow(self, B, g, h):
        """A tree as nested tuples: ("leaf", value) or (feature, bin, left, right)."""
        def node(rows, d):
            G, H = g[rows].sum(), h[rows].sum()
            if d == self.depth or len(rows) < 2 * self.min_leaf:
                return ("leaf", -G / (H + 1.0))
            best = (0.0, None)
            base_gain = G * G / (H + 1.0)
            for j in range(B.shape[1]):
                bj = B[rows, j]
                gs = np.bincount(bj, weights=g[rows], minlength=self.bins).cumsum()
                hs = np.bincount(bj, weights=h[rows], minlength=self.bins).cumsum()
                cnt = np.bincount(bj, minlength=self.bins).cumsum()
                ok = (cnt >= self.min_leaf) & (len(rows) - cnt >= self.min_leaf)
                if not ok.any():
                    continue
                gain = gs ** 2 / (hs + 1.0) + (G - gs) ** 2 / (H - hs + 1.0) - base_gain
                gain = np.where(ok, gain, -np.inf)
                k = int(np.argmax(gain))
                if gain[k] > best[0]:
                    best = (float(gain[k]), (j, k))
            if best[1] is None:
                return ("leaf", -G / (H + 1.0))
            j, k = best[1]
            left = rows[B[rows, j] <= k]
            right = rows[B[rows, j] > k]
            return (j, k, node(left, d + 1), node(right, d + 1))
        return node(np.arange(len(g)), 0)

    def _apply(self, tree, B):
        out = np.zeros(len(B))

        def walk(t, rows):
            if t[0] == "leaf":
                out[rows] = t[1]
                return
            j, k, l, r = t
            m = B[rows, j] <= k
            walk(l, rows[m])
            walk(r, rows[~m])
        walk(tree, np.arange(len(B)))
        return out

    def predict(self, X):
        B = self._bin(np.where(np.isfinite(X), X, 0.0))
        F = np.full(len(B), self.base)
        for t in self.trees:
            F += self.lr * self._apply(t, B)
        return 1 / (1 + np.exp(-F))

    def importance(self) -> dict[int, float]:
        imp = {}

        def walk(t):
            if t[0] == "leaf":
                return
            imp[t[0]] = imp.get(t[0], 0) + 1
            walk(t[2])
            walk(t[3])
        for t in self.trees:
            walk(t)
        return imp


# ---------------------------------------------------------------- training and the honest test
def _align(days, nifty_days):
    """Nifty close for each of the stock's days (last known close on or before that day)."""
    if not nifty_days:
        return None
    nts = np.array([d[0] for d in nifty_days], float)
    nc = np.array([d[1] for d in nifty_days], float)
    ts = np.array([d[0] for d in days], float)
    idx = np.searchsorted(nts, ts + 6 * 3600, side="right") - 1
    if (idx < 0).mean() > 0.2:
        return None
    return np.where(idx >= 0, nc[np.clip(idx, 0, None)], np.nan)


def build(series: dict, nifty_days) -> list:
    parts = []
    for sym, days in series.items():
        days = days[-MAX_DAYS - 200:]
        if len(days) < 300:
            continue
        c = np.array([d[1] for d in days], float)
        v = np.array([d[2] or 0 for d in days], float)
        X = features(c, v, _align(days, nifty_days))
        y, res = labels(c, X[:, 7].astype(float))
        ok = np.isfinite(y) & np.isfinite(X[:, :12]).all(1)
        X, y, res = X[ok], y[ok], res[ok]
        X, y, res = X[-MAX_DAYS:], y[-MAX_DAYS:], res[-MAX_DAYS:]
        if len(y) < 150:
            continue
        parts.append((sym, X, y, res))
    return parts


def fit(series: dict, nifty_days) -> dict:
    parts = build(series, nifty_days)
    if len(parts) < 8:
        return {"ok": False, "reason": f"only {len(parts)} stocks with enough history"}
    gap = HOLD_DAYS
    tr, te = [], []
    for sym, X, y, r in parts:
        s = int(len(y) * 0.8)
        tr.append((X[:s - gap], y[:s - gap]))
        te.append((sym, X[s:], y[s:], r[s:]))
    Xtr = np.concatenate([a for a, _ in tr])
    ytr = np.concatenate([b for _, b in tr])
    nv = int(len(ytr) * 0.15)
    perm = np.random.default_rng(1).permutation(len(ytr))
    vi, ti = perm[:nv], perm[nv:]
    model = GBM().fit(Xtr[ti], ytr[ti], Xtr[vi], ytr[vi])
    P = np.concatenate([model.predict(X) for _, X, _, _ in te])
    Y = np.concatenate([y for _, _, y, _ in te])
    R = np.concatenate([r for _, _, _, r in te])
    base_hit, base_res = float(Y.mean()), float(R.mean())
    cut = float(np.quantile(P, 0.8))                 # the 20% of setups it likes most
    top = P >= cut
    top_hit, top_res = float(Y[top].mean()), float(R[top].mean())
    n_eff = max(1.0, top.sum() / (HOLD_DAYS / 2))     # 10-day trades overlap
    se = float(R.std()) / math.sqrt(n_eff)
    t = (top_res - base_res) / se if se else 0.0
    trusted = t >= 2.0 and top_res > 0 and top_hit > base_hit
    edges = np.quantile(P, np.linspace(0, 1, 11))
    bins = np.clip(np.searchsorted(edges, P, side="right") - 1, 0, 9)
    calib = [{"hit": round(float(Y[bins == b].mean()), 3) if (bins == b).any() else None,
              "res": round(float(R[bins == b].mean()), 3) if (bins == b).any() else None} for b in range(10)]
    imp = model.importance()
    tot = sum(imp.values()) or 1
    top_feats = [FEATURES[j] for j, _ in sorted(imp.items(), key=lambda kv: -kv[1])[:5]]
    report = {"ok": True, "day": _today(), "stocks": len(parts), "train": int(len(ytr)), "test": int(len(Y)),
              "base_hit": round(base_hit, 3), "base_res": round(base_res, 3), "top_hit": round(top_hit, 3),
              "top_res": round(top_res, 3), "t": round(t, 2), "trusted": bool(trusted), "cut": round(cut, 4),
              "edges": [round(float(e), 5) for e in edges], "calib": calib, "top_features": top_feats,
              "trees": len(model.trees), "importance": {FEATURES[j]: round(v / tot, 3) for j, v in imp.items()}}
    return {"ok": True, "model": model, "report": report}


def ready() -> bool:
    return _state["model"] is not None


def report() -> dict | None:
    return _state["report"]


def score(days, nifty_days) -> dict | None:
    """Today's setup for one stock: chance the target is hit before the stop, and the plan."""
    m, rep = _state["model"], _state["report"]
    if m is None or len(days) < 260:
        return None
    days = days[-MAX_DAYS - 200:]
    c = np.array([d[1] for d in days], float)
    v = np.array([d[2] or 0 for d in days], float)
    X = features(c, v, _align(days, nifty_days))
    x = X[-1:]
    if not np.isfinite(x[0, :12]).all():
        return None
    p = float(m.predict(x)[0])
    j = int(np.clip(np.searchsorted(rep["edges"], p, side="right") - 1, 0, 9))
    cal = rep["calib"][j]
    risk = c[-1] * float(X[-1, 7]) * RISK_DAYS
    return {"prob": round(p, 3), "decile": j + 1, "hit": cal["hit"], "res": cal["res"], "liked": p >= rep["cut"],
            "trusted": rep["trusted"], "risk": round(risk, 2), "stop": round(c[-1] - risk, 2),
            "target": round(c[-1] + REWARD * risk, 2)}


async def ensure(source, symbols: list[str]) -> dict | None:
    if _state["day"] == _today() and _state["model"] is not None:
        return _state["report"]
    async with _lock:
        if _state["day"] == _today() and _state["model"] is not None:
            return _state["report"]
        from . import pool
        nifty = await pool.daily(source, "^NSEI")
        series = {}
        for s in symbols[:pool.MAX_STOCKS]:
            d = await pool.daily(source, s)
            if len(d) >= 300:
                series[s] = d
        res = await asyncio.to_thread(fit, series, nifty)
        import gc
        gc.collect()
        if not res.get("ok"):
            log.warning("tree model not trained: %s", res.get("reason"))
            return None
        _state.update(day=_today(), model=res["model"], report=res["report"])
        r = res["report"]
        log.info("tree model on %d stocks: liked setups hit target %.0f%% (all %.0f%%), avg %.2f vs %.2f risks, t %.1f",
                 r["stocks"], r["top_hit"] * 100, r["base_hit"] * 100, r["top_res"], r["base_res"], r["t"])
        return r
