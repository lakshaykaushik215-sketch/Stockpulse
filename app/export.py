"""Download your data as an Excel file (bot /export and the dashboard's download button)."""
from .config import display_symbol


def xlsx(store, quotes) -> bytes:
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font
    d = store.data
    wb = Workbook()
    ws = wb.active
    ws.title = "Holdings"
    ws.append(["Symbol", "Quantity", "Average buy price", "Price now", "Value now", "Profit / loss", "Profit %"])
    for sym, h in store.holdings.items():
        q = quotes.get(sym)
        p = q.price if q else None
        ws.append([display_symbol(sym), h["qty"], h.get("avg"), p, round(p * h["qty"], 2) if p else None,
                   round((p - h["avg"]) * h["qty"], 2) if p and h.get("avg") else None,
                   round((p / h["avg"] - 1) * 100, 2) if p and h.get("avg") else None])
    ws2 = wb.create_sheet("Buy lots")
    ws2.append(["Symbol", "Quantity", "Buy price", "Buy date"])
    for sym in store.holdings:
        for lot in store.lots(sym):
            ws2.append([display_symbol(sym), lot.get("qty"), lot.get("price"), lot.get("date") or ""])
    ws3 = wb.create_sheet("Sold")
    ws3.append(["Symbol", "Quantity", "Sell price", "Sell date", "Buy price", "Buy date", "Profit", "Charges"])
    for t in d.get("trades", []):
        ws3.append([display_symbol(t.get("symbol", "")), t.get("qty"), t.get("price"), t.get("date"),
                    t.get("buy_price"), t.get("buy_date"),
                    round((t.get("st") or 0) + (t.get("lt") or 0) + (t.get("unknown") or 0), 2), t.get("charges")])
    ws4 = wb.create_sheet("Stop loss & targets")
    ws4.append(["Symbol", "Stop loss", "Target", "Buy at", "Trailing %"])
    for sym, p in (d.get("plans") or {}).items():
        ws4.append([display_symbol(sym), p.get("sl"), p.get("target"), p.get("buy"), p.get("trail")])
    ws5 = wb.create_sheet("Advice log")
    ws5.append(["Date", "Symbol", "Advice", "Price then", "Checked on", "Price then checked", "Move %", "Right?"])
    for e in d.get("advice_log", []):
        ws5.append([e["day"], display_symbol(e["sym"]), e["kind"].replace("KEEP", "DON'T SELL"), e["price"],
                    e.get("judged"), e.get("now"), round(e["result"] * 100, 2) if "result" in e else None,
                    ("yes" if e["ok"] else "no") if "ok" in e else ""])
    pr = d.get("practice") or {}
    if pr.get("closed") or pr.get("open"):
        ws6 = wb.create_sheet("Practice")
        ws6.append(["Symbol", "Quantity", "Bought at", "Sold at", "From", "To", "Why sold", "Profit"])
        for c in pr.get("closed", []):
            ws6.append([display_symbol(c["sym"]), c["qty"], c["buy"], c["sell"], c["in"], c["out"], c["reason"], c["pnl"]])
        for s, t in pr.get("open", {}).items():
            ws6.append([display_symbol(s), t["qty"], t["price"], None, t["day"], None, "still open", None])
    for sh in wb.worksheets:
        for c in sh[1]:
            c.font = Font(bold=True)
        for col in sh.columns:
            sh.column_dimensions[col[0].column_letter].width = max(12, min(28, max(len(str(c.value or "")) for c in col) + 2))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
