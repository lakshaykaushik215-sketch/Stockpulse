"""Time-series AI models for each stock: RNN, LSTM and GRU, written in plain numpy so they run
on a small free server (no PyTorch/TensorFlow needed).

For every stock, all three models are trained on its own daily price history and then tested
on the most recent ~20% of days they never saw (walk-forward test). The question they learn is
simple: "will the price be higher 5 trading days from now?". The model that was right most
often in that test is the one used for the stock, and only if it beat a no-skill guess
("always say the same as the usual direction"). Otherwise the AI vote is left out.

This is a statistical signal, not a promise: daily stock moves are mostly noise and even good
models are right only a little more than half the time.
"""
import asyncio
import logging
import math
import time
from datetime import datetime, timedelta, timezone

import numpy as np

log = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))

WINDOW = 20          # days of history each prediction looks at
HORIZON = 5          # predict the move over the next 5 trading days
HIDDEN = 16
MODELS = ("RNN", "LSTM", "GRU")
MIN_DAYS = 300       # need roughly 1.5 years of daily prices


# ------------------------------------------------------------------ features
def _rsi(close, n=14):
    d = np.diff(close, prepend=close[0])
    up = np.maximum(d, 0)
    dn = np.maximum(-d, 0)
    k = np.ones(n) / n
    au = np.convolve(up, k, "full")[:len(close)]
    ad = np.convolve(dn, k, "full")[:len(close)]
    return au / (au + ad + 1e-12)


def make_features(close: np.ndarray, volume: np.ndarray | None = None) -> np.ndarray:
    """Per-day inputs: 1-day and 5-day returns, distance from 20-day average,
    20-day volatility, RSI, and volume versus its 20-day average."""
    close = np.asarray(close, float)
    n = len(close)
    lr = np.diff(np.log(close), prepend=np.log(close[0]))
    r5 = np.zeros(n)
    r5[5:] = np.log(close[5:] / close[:-5])
    sma = np.convolve(close, np.ones(20) / 20, "full")[:n]
    sma[:19] = close[:19]
    dist = close / sma - 1
    vol = np.array([lr[max(0, i - 19):i + 1].std() for i in range(n)])
    rsi = _rsi(close) - 0.5
    if volume is not None and np.nansum(volume) > 0:
        v = np.nan_to_num(np.asarray(volume, float)) + 1
        vma = np.convolve(v, np.ones(20) / 20, "full")[:n]
        vma[:19] = v[:19]
        vr = np.log(v / vma)
    else:
        vr = np.zeros(n)
    return np.stack([lr, r5, dist, vol, rsi, vr], axis=1)


def make_dataset(close, volume=None):
    """Windows of WINDOW days -> label: price higher HORIZON days later. Also returns the
    newest window (whose future isn't known yet) for the live prediction."""
    close = np.asarray(close, float)
    f = make_features(close, volume)
    start = 25                                  # let the 20-day features warm up
    xs, ys, rets = [], [], []
    for t in range(start + WINDOW, len(close) - HORIZON + 1):
        xs.append(f[t - WINDOW:t])
        r = math.log(close[t - 1 + HORIZON] / close[t - 1])
        ys.append(1.0 if r > 0 else 0.0)
        rets.append(r)
    latest = f[len(close) - WINDOW:len(close)]
    return np.array(xs), np.array(ys), np.array(rets), latest


# ------------------------------------------------------------------ models
def _sig(x):
    return 1 / (1 + np.exp(-np.clip(x, -30, 30)))


class _Net:
    """Recurrent layer + one output unit (probability the price goes up)."""
    gates = 1

    def __init__(self, n_in, hidden=HIDDEN, seed=0):
        rng = np.random.default_rng(seed)
        g = self.gates
        s_in, s_h = 1 / math.sqrt(n_in), 1 / math.sqrt(hidden)
        self.p = {"W": rng.normal(0, s_in, (n_in, g * hidden)),
                  "U": rng.normal(0, s_h, (hidden, g * hidden)),
                  "b": np.zeros(g * hidden),
                  "Wy": rng.normal(0, s_h, (hidden, 1)), "by": np.zeros(1)}
        if g == 4:
            self.p["b"][hidden:2 * hidden] = 1.0     # LSTM forget gate starts open
        self.H = hidden

    def predict(self, X, chunk=2048):
        """In chunks, and the training cache is dropped afterwards, so a big prediction doesn't
        hold hundreds of MB on the small server."""
        out = []
        for i in range(0, len(X), chunk):
            h = self._forward(X[i:i + chunk])
            out.append(_sig(h @ self.p["Wy"] + self.p["by"])[:, 0])
        self.cache, self.X = [], None
        return np.concatenate(out) if out else np.zeros(0)

    def grads(self, X, y):
        h = self._forward(X)
        p = _sig(h @ self.p["Wy"] + self.p["by"])[:, 0]
        B = len(y)
        loss = -np.mean(y * np.log(p + 1e-9) + (1 - y) * np.log(1 - p + 1e-9))
        dlogit = ((p - y) / B)[:, None]
        g = {k: np.zeros_like(v) for k, v in self.p.items()}
        g["Wy"] = h.T @ dlogit
        g["by"] = dlogit.sum(0)
        self._backward(dlogit @ self.p["Wy"].T, g)
        return loss, g


class RNN(_Net):
    gates = 1

    def _forward(self, X):
        B, L, _ = X.shape
        h = np.zeros((B, self.H))
        self.cache = [h]
        self.X = X
        for t in range(L):
            h = np.tanh(X[:, t] @ self.p["W"] + h @ self.p["U"] + self.p["b"])
            self.cache.append(h)
        return h

    def _backward(self, dh, g):
        for t in reversed(range(self.X.shape[1])):
            h, hp = self.cache[t + 1], self.cache[t]
            da = dh * (1 - h * h)
            g["W"] += self.X[:, t].T @ da
            g["U"] += hp.T @ da
            g["b"] += da.sum(0)
            dh = da @ self.p["U"].T


class GRU(_Net):
    gates = 3          # columns: update z | reset r | candidate n

    def _forward(self, X):
        B, L, _ = X.shape
        H = self.H
        W, U, b = self.p["W"], self.p["U"], self.p["b"]
        h = np.zeros((B, H))
        self.X, self.cache = X, []
        for t in range(L):
            xw = X[:, t] @ W + b
            z = _sig(xw[:, :H] + h @ U[:, :H])
            r = _sig(xw[:, H:2 * H] + h @ U[:, H:2 * H])
            n = np.tanh(xw[:, 2 * H:] + (r * h) @ U[:, 2 * H:])
            hn = (1 - z) * n + z * h
            self.cache.append((h, z, r, n))
            h = hn
        return h

    def _backward(self, dh, g):
        H = self.H
        U = self.p["U"]
        for t in reversed(range(self.X.shape[1])):
            h, z, r, n = self.cache[t]
            x = self.X[:, t]
            dz = dh * (h - n)
            dn = dh * (1 - z)
            dhp = dh * z
            dan = dn * (1 - n * n)
            drh = dan @ U[:, 2 * H:].T
            dr = drh * h
            dhp += drh * r
            daz = dz * z * (1 - z)
            dar = dr * r * (1 - r)
            da = np.concatenate([daz, dar, dan], axis=1)
            g["W"] += x.T @ da
            g["b"] += da.sum(0)
            g["U"][:, :H] += h.T @ daz
            g["U"][:, H:2 * H] += h.T @ dar
            g["U"][:, 2 * H:] += (r * h).T @ dan
            dhp += daz @ U[:, :H].T + dar @ U[:, H:2 * H].T
            dh = dhp


class LSTM(_Net):
    gates = 4          # columns: input i | forget f | output o | cell g

    def _forward(self, X):
        B, L, _ = X.shape
        H = self.H
        h = np.zeros((B, H))
        c = np.zeros((B, H))
        self.X, self.cache = X, []
        for t in range(L):
            a = X[:, t] @ self.p["W"] + h @ self.p["U"] + self.p["b"]
            i, f, o = _sig(a[:, :H]), _sig(a[:, H:2 * H]), _sig(a[:, 2 * H:3 * H])
            gg = np.tanh(a[:, 3 * H:])
            cn = f * c + i * gg
            tc = np.tanh(cn)
            self.cache.append((h, c, i, f, o, gg, tc))
            h, c = o * tc, cn
        return h

    def _backward(self, dh, g):
        dc = np.zeros_like(dh)
        for t in reversed(range(self.X.shape[1])):
            hp, cp, i, f, o, gg, tc = self.cache[t]
            do = dh * tc
            dc = dc + dh * o * (1 - tc * tc)
            di, dg, df = dc * gg, dc * i, dc * cp
            da = np.concatenate([di * i * (1 - i), df * f * (1 - f), do * o * (1 - o), dg * (1 - gg * gg)], axis=1)
            g["W"] += self.X[:, t].T @ da
            g["U"] += hp.T @ da
            g["b"] += da.sum(0)
            dh = da @ self.p["U"].T
            dc = dc * f


KINDS = {"RNN": RNN, "LSTM": LSTM, "GRU": GRU}


def train(kind: str, X, y, seed=0, epochs=40, lr=0.004, batch=64, patience=6):
    """Adam with early stopping on the last 15% of the training days (kept in time order)."""
    net = KINDS[kind](X.shape[2], seed=seed)
    nv = max(20, int(len(X) * 0.15))
    Xt, yt, Xv, yv = X[:-nv], y[:-nv], X[-nv:], y[-nv:]
    m = {k: np.zeros_like(v) for k, v in net.p.items()}
    v2 = {k: np.zeros_like(v) for k, v in net.p.items()}
    rng = np.random.default_rng(seed + 1)
    best, best_p, bad, step = 1e9, None, 0, 0
    for _ in range(epochs):
        idx = rng.permutation(len(Xt))
        for s in range(0, len(idx), batch):
            j = idx[s:s + batch]
            _, g = net.grads(Xt[j], yt[j])
            norm = math.sqrt(sum(float((x * x).sum()) for x in g.values()))
            scale = min(1.0, 5.0 / (norm + 1e-12))
            step += 1
            for k in net.p:
                gk = g[k] * scale + 1e-4 * net.p[k]
                m[k] = 0.9 * m[k] + 0.1 * gk
                v2[k] = 0.999 * v2[k] + 0.001 * gk * gk
                mh = m[k] / (1 - 0.9 ** step)
                vh = v2[k] / (1 - 0.999 ** step)
                net.p[k] -= lr * mh / (np.sqrt(vh) + 1e-8)
        pv = net.predict(Xv)
        vl = -np.mean(yv * np.log(pv + 1e-9) + (1 - yv) * np.log(1 - pv + 1e-9))
        if vl < best - 1e-4:
            best, best_p, bad = vl, {k: v.copy() for k, v in net.p.items()}, 0
        else:
            bad += 1
            if bad >= patience:
                break
    if best_p:
        net.p = best_p
    return net


def evaluate(close, volume=None, seeds=(0, 1)) -> dict:
    """Walk-forward test of every model on one stock, then a live prediction from the winner."""
    X, y, rets, latest = make_dataset(close, volume)
    if len(X) < 200:
        return {"ok": False, "reason": f"only {len(close)} days of prices, need about {MIN_DAYS}"}
    n_test = max(60, int(len(X) * 0.2))
    split = len(X) - n_test
    tr_end = split - HORIZON                     # gap so no training label peeks into the test days
    mu = X[:tr_end].reshape(-1, X.shape[2]).mean(0)
    sd = X[:tr_end].reshape(-1, X.shape[2]).std(0) + 1e-9
    Xn = (X - mu) / sd
    Xtr, ytr, Xte, yte, rte = Xn[:tr_end], y[:tr_end], Xn[split:], y[split:], rets[split:]
    majority = 1.0 if ytr.mean() >= 0.5 else 0.0
    base_acc = float((yte == majority).mean())
    results = {}
    for kind in MODELS:
        probs = np.mean([train(kind, Xtr, ytr, seed=s).predict(Xte) for s in seeds], axis=0)
        pred = (probs >= 0.5).astype(float)
        acc = float((pred == yte).mean())
        # average 5-day return when the model said "up" vs when it said "down"
        up_ret = float(rte[pred == 1].mean()) if (pred == 1).any() else 0.0
        dn_ret = float(rte[pred == 0].mean()) if (pred == 0).any() else 0.0
        results[kind] = {"accuracy": round(acc, 4), "edge": round(acc - base_acc, 4),
                         "avg_ret_when_up": round(up_ret * 100, 2), "avg_ret_when_down": round(dn_ret * 100, 2)}
    best = max(MODELS, key=lambda k: (results[k]["accuracy"], -MODELS.index(k)))
    # The winner must beat the no-skill guess by more than luck would explain
    # (one-sided 95% on the test days, corrected for picking the best of three models),
    # and do better on "up" calls than "down" calls.
    n_eff = n_test / 2.5          # 5-day windows overlap, so the days aren't independent
    need = max(0.03, 2.13 * math.sqrt(0.25 / n_eff))
    r = results[best]
    trusted = r["edge"] >= need and r["accuracy"] > 0.5 and r["avg_ret_when_up"] > r["avg_ret_when_down"]
    out = {"ok": True, "models": results, "best": best, "trusted": trusted, "baseline": round(base_acc, 4),
           "test_days": int(n_test), "train_days": int(tr_end), "horizon": HORIZON,
           "needed_edge": round(need, 4)}
    # retrain the winner on everything up to today for the live call (also kept when not
    # trusted, so its track record builds up and shows whether it should be)
    mu2 = X.reshape(-1, X.shape[2]).mean(0)
    sd2 = X.reshape(-1, X.shape[2]).std(0) + 1e-9
    Xa = (X - mu2) / sd2
    lat = ((latest - mu2) / sd2)[None]
    prob = float(np.mean([train(best, Xa, y, seed=s).predict(lat)[0] for s in seeds]))
    out["call_prob"] = round(prob, 3)
    if trusted:
        out["prob_up"] = round(prob, 3)
    return out


# ------------------------------------------------------------------ live track record
_store = None          # set by attach(): predictions live in store.root["ai_log"]


def attach(store):
    global _store
    _store = store


def _log() -> dict:
    if _store is None:
        return {}
    return _store.root.setdefault("ai_log", {})


def record(symbol: str, days: list, res: dict) -> bool:
    """Check old predictions against what really happened, then save today's.
    Each entry: [base_time, base_close, prob_up %, model, trusted 0/1, outcome (1 right / 0 wrong / None)]."""
    if _store is None or not days:
        return False
    log_ = _log().setdefault(symbol, [])
    ts = [int(d[0]) for d in days]
    closes = [d[1] for d in days]
    changed = False
    for e in log_:
        if e[5] is not None:
            continue
        try:
            i = ts.index(e[0])
        except ValueError:
            i = next((k for k, t in enumerate(ts) if t >= e[0]), None)
            if i is None:
                continue
        if i + HORIZON < len(closes):
            went_up = closes[i + HORIZON] > closes[i]
            e[5] = 1 if (e[2] >= 50) == went_up else 0
            changed = True
    if res.get("ok") and res.get("call_prob") is not None and len(days) > 1:
        base = len(days) - 1          # the call is about 5 trading days after the newest day used
        if not log_ or log_[-1][0] != ts[base]:
            log_.append([ts[base], round(closes[base], 2), round(res["call_prob"] * 100), res["best"],
                         1 if res.get("trusted") else 0, None])
            del log_[:-120]
            changed = True
    return changed


def track(symbol: str | None = None, trusted_only: bool = False) -> tuple[int, int]:
    """(right, checked) for one stock, or across every stock when symbol is None."""
    logs = [_log().get(symbol, [])] if symbol else list(_log().values())
    right = total = 0
    for lg in logs:
        for e in lg[-50:] if symbol else lg:
            if e[5] is None or (trusted_only and not e[4]):
                continue
            total += 1
            right += e[5]
    return right, total


def track_text(symbol: str) -> str:
    right, total = track(symbol)
    if total < 5:
        return "track record is still building (each call is checked 5 trading days later)"
    return f"right {right} of the last {total} times on this stock ({round(right / total * 100)}%)"


# ------------------------------------------------------------------ cache + background runs
_results: dict[str, tuple[str, dict]] = {}     # symbol -> (day, result)
_running: dict[str, asyncio.Task] = {}
_lock = asyncio.Lock()


def _today():
    return datetime.now(IST).strftime("%Y-%m-%d")


def cached(symbol: str) -> dict | None:
    hit = _results.get(symbol)
    return hit[1] if hit and hit[0] == _today() else None


async def run_for(source, symbol: str) -> dict:
    """Results for today (trains once a day per stock; one stock at a time to spare the CPU)."""
    c = cached(symbol)
    if c:
        return c
    if symbol in _running:
        return await _running[symbol]

    async def job():
        async with _lock:
            c2 = cached(symbol)
            if c2:
                return c2
            try:
                days = await source.daily(symbol)
            except Exception as e:  # noqa: BLE001
                log.warning("AI models: no history for %s (%s)", symbol, e)
                days = []
            close = np.array([d[1] for d in days if d[1]], float)
            vol = np.array([d[2] or 0 for d in days if d[1]], float)
            if len(close) < MIN_DAYS:
                res = {"ok": False, "reason": f"only {len(close)} days of price history, need about {MIN_DAYS}"}
            else:
                t0 = time.time()
                res = await asyncio.to_thread(evaluate, close, vol)
                res["seconds"] = round(time.time() - t0, 1)
                log.info("AI models %s: best %s (%s) in %.0fs", symbol, res.get("best"),
                         res.get("models", {}).get(res.get("best"), {}).get("accuracy"), res["seconds"])
            _results[symbol] = (_today(), res)
            try:
                if record(symbol, [d for d in days if d[1]], res) and _store is not None:
                    _store.save()
            except Exception:  # noqa: BLE001
                log.exception("AI track record %s", symbol)
            return res
    task = asyncio.create_task(job())
    _running[symbol] = task
    try:
        return await task
    finally:
        _running.pop(symbol, None)


def lean(res: dict) -> str:
    """'up', 'down' or 'flat' for the team AI: how its call did in testing vs. the usual."""
    p, base = res.get("call_prob"), res.get("up_rate", 0.5)
    if p is None:
        return "flat"
    d = p - base
    return "up" if d >= 0.02 else "down" if d <= -0.02 else "flat"


def vote(res: dict | None) -> float:
    """The AI's vote for the combined score: -2..+2, zero when the models aren't trustworthy."""
    if res and res.get("team"):
        if not res.get("weight") or res.get("call_prob") is None:
            return 0.0
        d = (res["call_prob"] - res.get("up_rate", 0.5)) / 0.03
        return round(max(-2.0, min(2.0, d)) * res["weight"] * 2) / 2
    if not res or not res.get("ok") or not res.get("trusted") or "prob_up" not in res:
        return 0.0
    p = res["prob_up"]
    if p >= 0.62:
        return 2.0
    if p >= 0.55:
        return 1.0
    if p <= 0.38:
        return -2.0
    if p <= 0.45:
        return -1.0
    return 0.0


def team_summary(res: dict) -> str:
    """One short line for the simple answer."""
    word = {"up": "leaning up", "down": "leaning down", "flat": "no clear direction"}[lean(res)]
    w = res.get("weight") or 0
    how = "counts fully" if w >= 0.99 else "counts a little" if w > 0 else "for information only"
    return (f"AI team (RNN, LSTM, GRU): {word} for the next {res['horizon']} days, "
            f"{round(res['call_prob'] * 100)}% chance higher ({how})")


def explain(res: dict | None) -> list[str]:
    """Plain-language lines for the explanation."""
    if res and res.get("team"):
        each = res["each"]
        agree = len({v >= 0.5 for v in each.values()}) == 1
        lines = [f"AI team: RNN, LSTM and GRU vote together. They learned from {res['stocks']} stocks' daily prices "
                 f"and were tested on {res['test_windows']:,} past 5-day periods they had never seen.",
                 f"Now: {lean(res).replace('flat', 'no clear direction').replace('up', 'leaning up').replace('down', 'leaning down')}. "
                 f"In testing, when the team was this {'bullish' if res['rank'] >= 50 else 'bearish'} "
                 f"(more than {res['rank'] if res['rank'] >= 50 else 100 - res['rank']}% of its calls), the price was higher "
                 f"5 days later {round(res['call_prob'] * 100)}% of the time"
                 + (f", average move {res['calib_ret']:+.1f}%" if res.get("calib_ret") is not None else "") + ".",
                 "Each model: " + ", ".join(f"{k} {'up' if v >= 0.5 else 'down'}" for k, v in each.items())
                 + (" (all agree)" if agree else " (they disagree, so the call is weaker)")]
        tt = res["team_test"]
        w = res.get("weight") or 0
        lines.append(f"How much it counts: {'full weight' if w >= 0.99 else f'{round(w * 100)}% weight' if w > 0 else 'not counted'}. "
                     f"In testing its most bullish calls beat its most bearish by {tt.get('top_vs_bottom', 0):+.2f}% per 5 days "
                     f"(needs to be clearly more than luck to count fully).")
        st = res.get("stock_test")
        if st:
            lines.append(f"On this stock's own test days it was right {st['accuracy'] * 100:.0f}% of the time "
                         f"(a fixed guess got {st['baseline'] * 100:.0f}%).")
        return lines
    if not res:
        return ["AI models: still training for this stock, ask again in a minute"]
    if not res.get("ok"):
        return [f"AI models: skipped ({res.get('reason')})"]
    m = res["models"]
    table = ", ".join(f"{k} {m[k]['accuracy'] * 100:.0f}%" for k in MODELS)
    lines = [f"AI models tested on the last {res['test_days']} trading days they hadn't seen "
             f"(right about the {res['horizon']}-day direction): {table}. "
             f"A no-skill guess got {res['baseline'] * 100:.0f}%."]
    if not res.get("trusted"):
        lines.append(f"Best was {res['best']}, but it didn't beat the no-skill guess by more than luck "
                     f"(needed +{res.get('needed_edge', 0.03) * 100:.0f} points), so the AI vote is left out for this stock.")
    else:
        p = res["prob_up"] * 100
        lines.append(f"Using {res['best']} (best in the test): {p:.0f}% chance the price is higher in "
                     f"{res['horizon']} trading days" + (" → bullish" if p >= 55 else " → bearish" if p <= 45 else " → no clear direction"))
    return lines
