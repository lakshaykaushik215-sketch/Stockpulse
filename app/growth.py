"""Portfolio growth over time, compared with the Nifty 50, drawn as a PNG for Telegram.

Each trading day at close the bot saves a snapshot per person (value, money invested, Nifty
level) in store.data["history"]. Until there are a few snapshots, the chart shows how the
stocks you hold *now* moved over the last 3 months instead (and says so).
"""
import io
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def today() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def snapshot(store, value: float, invested: float, nifty: float | None) -> bool:
    hist = store.data.setdefault("history", [])
    d = today()
    row = [d, round(value, 2), round(invested, 2), round(nifty, 2) if nifty else None]
    if hist and hist[-1][0] == d:
        hist[-1] = row
    else:
        hist.append(row)
    del hist[:-800]
    return True


async def backfill(source, holdings: dict, days: int = 90):
    """Value of today's holdings on each of the last `days` trading days, plus the Nifty."""
    series = {}
    for sym in list(holdings)[:40] + ["^NSEI"]:
        try:
            pts = await source.history(sym)
        except Exception:  # noqa: BLE001
            pts = []
        series[sym] = {datetime.fromtimestamp(t, IST).strftime("%Y-%m-%d"): c for t, c in pts if c}
    nifty = series.pop("^NSEI", {})
    dates = sorted(set().union(*[set(v) for v in series.values()]) if series else set())[-days:]
    out = []
    last = {}
    for d in dates:
        val = 0.0
        for sym, h in holdings.items():
            c = series.get(sym, {}).get(d, last.get(sym))
            if c:
                last[sym] = c
                val += h["qty"] * c
        out.append([d, val, None, nifty.get(d)])
    return [r for r in out if r[1] > 0]


def chart_png(rows: list, title: str) -> bytes:
    """rows: [date, value, invested, nifty]. Plots % change from the first day for both lines."""
    from PIL import Image, ImageDraw, ImageFont
    W, H, L, R, T, B = 1000, 560, 90, 30, 70, 70
    img = Image.new("RGB", (W, H), "white")
    g = ImageDraw.Draw(img)
    try:
        f_big, f = ImageFont.load_default(size=26), ImageFont.load_default(size=18)
    except TypeError:                       # very old Pillow
        f_big = f = ImageFont.load_default()
    base_v = rows[0][1]
    nifty0 = next((r[3] for r in rows if r[3]), None)
    pv = [(r[1] / base_v - 1) * 100 for r in rows]
    nv = [((r[3] / nifty0 - 1) * 100) if (r[3] and nifty0) else None for r in rows]
    vals = pv + [v for v in nv if v is not None] + [0]
    lo, hi = min(vals), max(vals)
    pad = max(1.0, (hi - lo) * 0.1)
    lo, hi = lo - pad, hi + pad

    def y(v):
        return T + (hi - v) / (hi - lo) * (H - T - B)

    def x(i):
        return L + i / max(1, len(rows) - 1) * (W - L - R)
    g.text((L, 18), title, fill="#111", font=f_big)
    # grid
    step = max(1, round((hi - lo) / 6))
    v = int(lo // step) * step
    while v <= hi:
        if v >= lo:
            g.line([(L, y(v)), (W - R, y(v))], fill="#e5e7eb" if v else "#9ca3af", width=1)
            g.text((10, y(v) - 9), f"{v:+.0f}%", fill="#555", font=f)
        v += step
    for i in (0, len(rows) // 2, len(rows) - 1):
        lab = datetime.strptime(rows[i][0], "%Y-%m-%d").strftime("%d %b")
        g.text((min(x(i) - 25, W - R - 60), H - B + 12), lab, fill="#555", font=f)
    nifty_pts = [(x(i), y(v)) for i, v in enumerate(nv) if v is not None]
    if len(nifty_pts) > 1:
        g.line(nifty_pts, fill="#9ca3af", width=3)
    g.line([(x(i), y(v)) for i, v in enumerate(pv)], fill="#16a34a" if pv[-1] >= 0 else "#dc2626", width=4)
    # legend
    g.line([(L, H - 22), (L + 30, H - 22)], fill="#16a34a" if pv[-1] >= 0 else "#dc2626", width=4)
    g.text((L + 38, H - 32), f"Your portfolio {pv[-1]:+.1f}%", fill="#111", font=f)
    if nv and nv[-1] is not None:
        g.line([(L + 330, H - 22), (L + 360, H - 22)], fill="#9ca3af", width=3)
        g.text((L + 368, H - 32), f"Nifty 50 {nv[-1]:+.1f}%", fill="#111", font=f)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def summary_lines(rows: list, real: bool) -> list[str]:
    first, last = rows[0], rows[-1]
    p = (last[1] / first[1] - 1) * 100
    lines = []
    span = (datetime.strptime(last[0], "%Y-%m-%d") - datetime.strptime(first[0], "%Y-%m-%d")).days
    lines.append(f"Over {span} days: your {'portfolio' if real else 'current stocks'} "
                 f"{'gained' if p >= 0 else 'lost'} {abs(p):.0f}%")
    if first[3] and last[3]:
        n = (last[3] / first[3] - 1) * 100
        diff = p - n
        lines.append(f"Nifty 50 {'gained' if n >= 0 else 'lost'} {abs(n):.0f}% → you "
                     + ("beat the market" if diff > 0.5 else "trailed the market" if diff < -0.5 else "matched the market")
                     + (f" by {abs(diff):.0f} points" if abs(diff) > 0.5 else ""))
    best = max(rows, key=lambda r: r[1])
    lines.append(f"Highest value: ₹{best[1]:,.0f} on {datetime.strptime(best[0], '%Y-%m-%d').strftime('%d %b')}")
    if real and len(rows) >= 2 and rows[-1][2] is not None and rows[0][2] is not None and rows[-1][2] != rows[0][2]:
        lines.append("ℹ️ Includes money you added or took out (buys and sells), not only price moves")
    return lines

