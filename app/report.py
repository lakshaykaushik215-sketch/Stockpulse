"""Full journey report as one printable HTML page (Save as PDF from the browser)."""
import html

from .config import display_symbol


def _r(x, signed=False) -> str:
    if x is None:
        return "—"
    s = f"₹{abs(x):,.0f}" if abs(x) >= 100 else f"₹{abs(x):,.1f}"
    if signed:
        return ("+" if x >= 0 else "−") + s
    return ("−" if x < 0 else "") + s


def _p(x) -> str:
    return "—" if x is None else f"{x:+.1f}%"


def _cls(x) -> str:
    return "up" if (x or 0) > 0 else "down" if (x or 0) < 0 else ""


def _line_chart(points: list, w=720, h=220) -> str:
    """Cumulative booked profit over time."""
    if len(points) < 2:
        return ""
    vals = [v for _, v in points]
    lo, hi = min(0, min(vals)), max(0, max(vals))
    span = (hi - lo) or 1
    pad_l, pad_b, pad_t = 70, 28, 12
    iw, ih = w - pad_l - 12, h - pad_b - pad_t
    x = lambda i: pad_l + i * iw / (len(points) - 1)  # noqa: E731
    y = lambda v: pad_t + (hi - v) / span * ih  # noqa: E731
    path = " ".join(f"{'M' if i == 0 else 'L'}{x(i):.1f},{y(v):.1f}" for i, (_, v) in enumerate(points))
    last = vals[-1]
    color = "var(--up)" if last >= 0 else "var(--down)"
    ticks = "".join(f'<text x="{pad_l - 8}" y="{y(v) + 4:.1f}" text-anchor="end">{_r(v)}</text>'
                    f'<line x1="{pad_l}" x2="{w - 12}" y1="{y(v):.1f}" y2="{y(v):.1f}" class="grid"/>'
                    for v in sorted({lo, 0, hi}))
    step = max(1, len(points) // 6)
    labels = "".join(f'<text x="{x(i):.1f}" y="{h - 8}" text-anchor="middle">{html.escape(points[i][0])}</text>'
                     for i in range(0, len(points), step))
    return (f'<svg viewBox="0 0 {w} {h}" class="chart" role="img" aria-label="Booked profit over time">{ticks}{labels}'
            f'<path d="{path}" fill="none" stroke="{color}" stroke-width="2.5"/>'
            f'<circle cx="{x(len(points) - 1):.1f}" cy="{y(last):.1f}" r="4" fill="{color}"/></svg>')


def _bars(rows: list, w=720) -> str:
    """Profit per stock, horizontal bars (best and worst)."""
    if not rows:
        return ""
    rows = rows[:8] + [r for r in rows[8:] if r["profit"] < 0][-4:] if len(rows) > 12 else rows
    m = max(abs(r["profit"]) for r in rows) or 1
    bh, gap, lab = 22, 6, 120
    mid = lab + (w - lab - 90) / 2
    half = (w - lab - 90) / 2
    out = []
    for i, r in enumerate(rows):
        yy = i * (bh + gap)
        bw = abs(r["profit"]) / m * half
        x0 = mid if r["profit"] >= 0 else mid - bw
        c = "var(--up)" if r["profit"] >= 0 else "var(--down)"
        tx = mid + bw + 6 if r["profit"] >= 0 else mid - bw - 6
        anchor = "start" if r["profit"] >= 0 else "end"
        out.append(f'<text x="0" y="{yy + 15}">{html.escape(display_symbol(r["symbol"]))[:16]}</text>'
                   f'<rect x="{x0:.1f}" y="{yy}" width="{max(bw, 1.5):.1f}" height="{bh}" rx="3" fill="{c}"/>'
                   f'<text x="{tx:.1f}" y="{yy + 15}" text-anchor="{anchor}">{_r(r["profit"], True)}</text>')
    h = len(rows) * (bh + gap)
    return (f'<svg viewBox="0 0 {w} {h}" class="chart" role="img" aria-label="Booked profit per stock">'
            f'<line x1="{mid}" x2="{mid}" y1="0" y2="{h}" class="grid"/>{"".join(out)}</svg>')


def render(j: dict, name: str = "") -> str:
    t = j["totals"]
    m = j["meta"]
    e = html.escape
    held_rows = "".join(
        f"<tr><td><b>{e(display_symbol(r['symbol']))}</b>{'' if r['live'] else ' <small>(no live price)</small>'}</td>"
        f"<td>{r['qty']:g}</td><td>{_r(r['avg'])}</td><td>{_r(r['price'])}</td><td>{_r(r['cost'])}</td>"
        f"<td>{_r(r['value'])}</td><td class='{_cls(r['profit'])}'>{_r(r['profit'], True)}</td>"
        f"<td class='{_cls(r['pct'])}'>{_p(r['pct'])}</td><td>{e(r['since'] or '—')}</td></tr>" for r in j["held"])
    sold_rows = "".join(
        f"<tr><td><b>{e(display_symbol(r['symbol']))}</b></td><td>{r['qty']:g}</td>"
        f"<td>{e(r['buy_date'] or '—')}</td><td>{_r(r['buy_price'])}</td><td>{e(r['sell_date'] or '—')}</td>"
        f"<td>{_r(r['sell_price'])}</td><td class='{_cls(r['profit'])}'>{_r(r['profit'], True)}</td>"
        f"<td class='{_cls(r['pct'])}'>{_p(r['pct'])}</td><td>{'' if r['days'] is None else r['days']}</td>"
        f"<td>{ {'long': 'Long', 'short': 'Short', 'mixed': 'Mixed'}.get(r['term'], '—') }</td>"
        f"<td class='{_cls(r['since_sale_pct'])}'>{_p(r['since_sale_pct'])}</td></tr>" for r in j["sold"])
    year_rows = "".join(
        f"<tr><td>{'FY ' + e(y['fy']) if y['fy'] != 'unknown' else 'No date'}</td><td>{y['trades']}</td>"
        f"<td>{y['wins']}</td><td class='{_cls(y['profit'])}'>{_r(y['profit'], True)}</td>"
        f"<td>{_r(y['st'], True)}</td><td>{_r(y['lt'], True)}</td><td>{_r(y['tax']) if y.get('tax') is not None else '—'}</td></tr>"
        for y in j["years"])
    per_rows = "".join(
        f"<tr><td><b>{e(display_symbol(p['symbol']))}</b></td><td>{p['trades']}</td><td>{p['qty']:g}</td>"
        f"<td>{_r(p['cost'])}</td><td class='{_cls(p['profit'])}'>{_r(p['profit'], True)}</td>"
        f"<td class='{_cls(p['pct'])}'>{_p(p['pct'])}</td></tr>" for p in j["per_stock"])
    tips = "".join(f"<li>{e(x)}</li>" for x in j["tips"])
    period = f"{e(m['first'])} to {e(j['today'])}" if m.get("first") else f"up to {e(j['today'])}"
    best, worst = t["best_sell"], t["worst_sell"]
    kpi = lambda label, val, sub="", c="": (f'<div class="kpi"><div class="l">{label}</div>'  # noqa: E731
                                            f'<div class="v {c}">{val}</div><div class="s">{sub}</div></div>')
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>StockPulse journey report</title>
<style>
:root {{ --bg:#f5f7fa; --card:#fff; --text:#18212f; --muted:#6b7686; --line:#e6e9ef; --up:#0c9e6a; --down:#d93f3f; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#0d121b; --card:#151c28; --text:#e8edf5; --muted:#8b96a8; --line:#253043; --up:#2fc48d; --down:#f06565; }} }}
* {{ box-sizing:border-box }} body {{ margin:0; font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text) }}
main {{ max-width:980px; margin:auto; padding:20px 14px 60px }}
h1 {{ font-size:24px; margin:0 }} h2 {{ font-size:18px; margin:0 0 10px }}
.sub {{ color:var(--muted) }} .up {{ color:var(--up) }} .down {{ color:var(--down) }}
section {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px; margin-top:16px }}
.kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:10px }}
.kpi {{ border:1px solid var(--line); border-radius:10px; padding:10px 12px }} .kpi .l {{ color:var(--muted); font-size:13px }}
.kpi .v {{ font-size:20px; font-weight:700; font-variant-numeric:tabular-nums }} .kpi .s {{ color:var(--muted); font-size:12.5px }}
.scroll {{ overflow-x:auto }} table {{ border-collapse:collapse; width:100%; font-variant-numeric:tabular-nums; font-size:14px }}
th, td {{ text-align:right; padding:7px 8px; border-bottom:1px solid var(--line); white-space:nowrap }}
th:first-child, td:first-child {{ text-align:left }} th {{ color:var(--muted); font-weight:600; font-size:12.5px }}
.chart {{ width:100%; height:auto; font-size:12px; fill:var(--muted) }} .chart .grid {{ stroke:var(--line) }}
.chart text {{ fill:var(--muted) }} ul {{ margin:0; padding-left:20px }} li {{ margin:4px 0 }}
.btn {{ border:1px solid var(--line); background:var(--card); color:var(--text); border-radius:8px; padding:8px 14px; font:inherit; cursor:pointer }}
.top {{ display:flex; justify-content:space-between; align-items:flex-start; gap:10px; flex-wrap:wrap }}
.fine {{ color:var(--muted); font-size:12.5px; margin-top:16px }}
@media print {{ .noprint {{ display:none }} body {{ background:#fff }} section {{ break-inside:avoid; border-color:#ddd }} }}
</style></head><body><main>
<div class="top"><div><h1>📈 Investing journey report</h1>
<div class="sub">{e(name) + ' · ' if name else ''}{period}{' · from ' + e(m.get('file', '')) if m.get('file') else ''}</div></div>
<div class="noprint"><button class="btn" onclick="print()">Save as PDF / print</button> <a class="btn" href="/" style="text-decoration:none">← Dashboard</a></div></div>

<section><h2>The big picture</h2><div class="kpis">
{kpi("Whole journey", _r(t['total'], True), (_p(t['total_pct']) + ' on ' + _r(t['invested_ever']) + ' put in') if t['total_pct'] is not None else '', _cls(t['total']))}
{kpi("Booked (sold)", _r(t['realised'], True), f"{t['sells']} sells" + (f", {t['win_rate']}% won" if t['win_rate'] is not None else ''), _cls(t['realised']))}
{kpi("Not sold yet", _r(t['unrealised'], True), f"{len(j['held'])} stocks worth {_r(t['value_now'])}", _cls(t['unrealised']))}
{kpi("Dividends", _r(t['dividends'], True), 'last 2 years', _cls(t['dividends'])) if t.get('dividends') else ''}
{kpi("Yearly return", _p(t['yearly_return']) if t['yearly_return'] is not None else '—', 'like an interest rate' if t['yearly_return'] is not None else 'needs buy dates for every share')}
{kpi("Best sell", (e(display_symbol(best['symbol'])) + ' ' + _r(best['profit'], True)) if best else '—', _p(best['pct']) if best else '', 'up' if best else '')}
{kpi("Worst sell", (e(display_symbol(worst['symbol'])) + ' ' + _r(worst['profit'], True)) if worst else '—', _p(worst['pct']) if worst else '', _cls(worst['profit']) if worst else '')}
</div></section>

{f'<section><h2>💡 What your history shows</h2><ul>{tips}</ul></section>' if tips else ''}

{f'<section><h2>Booked profit over time</h2>{_line_chart(j["timeline"])}</section>' if len(j["timeline"]) >= 2 else ''}

<section><h2>Stocks you hold now (not sold)</h2>
{'<div class="scroll"><table><tr><th>Stock</th><th>Qty</th><th>Avg buy</th><th>Now</th><th>Invested</th><th>Worth</th><th>Profit</th><th>%</th><th>Since</th></tr>' + held_rows + '</table></div>' if held_rows else '<div class="sub">None right now.</div>'}
</section>

{f'<section><h2>Profit per stock you sold</h2>{_bars(j["per_stock"])}<div class="scroll" style="margin-top:12px"><table><tr><th>Stock</th><th>Sells</th><th>Qty</th><th>Cost</th><th>Profit</th><th>%</th></tr>{per_rows}</table></div></section>' if per_rows else ''}

{f'<section><h2>Every sell</h2><div class="sub" style="margin-bottom:8px">"After you sold" is how the price has moved since your sell price.</div><div class="scroll"><table><tr><th>Stock</th><th>Qty</th><th>Bought</th><th>Buy price</th><th>Sold</th><th>Sell price</th><th>Profit</th><th>%</th><th>Days held</th><th>Term</th><th>After you sold</th></tr>{sold_rows}</table></div></section>' if sold_rows else ''}

{f'<section><h2>By tax year (April to March)</h2><div class="scroll"><table><tr><th>Year</th><th>Sells</th><th>Wins</th><th>Profit</th><th>Short-term</th><th>Long-term</th><th>Tax (est.)</th></tr>{year_rows}</table></div></section>' if year_rows else ''}

<div class="fine">Made by StockPulse from your broker file and live prices. Tax is an estimate (20% short-term, 12.5% long-term above ₹1.25 lakh a year, plus 4% cess) and leaves out charges. Not financial advice.</div>
</main></body></html>"""
