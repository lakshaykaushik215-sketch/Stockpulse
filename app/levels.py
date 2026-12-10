"""Stop loss, target, buy-at and trailing-stop levels (shared by the bot and the dashboard)."""
import re

KINDS = ("sl", "target", "buy", "trail")


def parse(raw: str, price: float, kind: str) -> float | None:
    """'1450' → 1450; '5%' → 5% below (stop loss / buy) or above (target) today's price."""
    raw = str(raw).strip().replace(",", "").replace("₹", "").lower()
    m = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*%", raw)
    if m and price:
        pct = abs(float(m.group(1)))
        return round(price * (1 + pct / 100) if kind == "target" else price * (1 - pct / 100), 2)
    try:
        v = float(raw)
    except ValueError:
        return None
    return v if v > 0 else None


def apply(plans: dict, sym: str, kind: str, raw, price: float, fmt=lambda x: f"₹{x:,.0f}") -> tuple[float | None, str]:
    """Validate and save one level. Returns (level, "") or (None, reason)."""
    if kind not in KINDS:
        return None, "Unknown level type."
    if kind == "trail":
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%?", str(raw).strip())
        if not m or not 0.5 <= float(m.group(1)) <= 50:
            return None, "Send a percentage from 0.5 to 50, like 5%."
        p = plans.setdefault(sym, {})
        p["trail"] = float(m.group(1))
        p["trail_high"] = price
        p["sl"] = round(price * (1 - p["trail"] / 100), 2)
        p.pop("sl_hit", None)
        return p["sl"], ""
    level = parse(raw, price, kind)
    if not level:
        return None, "I couldn't read that price."
    if kind == "sl" and level >= price:
        return None, f"A stop loss must be below today's price ({fmt(price)}). Use a target for a price above."
    if kind == "target" and level <= price:
        return None, f"A target must be above today's price ({fmt(price)})."
    if kind == "buy" and level >= price:
        return None, f"It's already at {fmt(price)}, below that. A buy-at alert is for a lower price than today."
    p = plans.setdefault(sym, {})
    p[kind] = level
    p.pop(kind + "_hit", None)
    if kind == "sl":
        p.pop("trail", None)
        p.pop("trail_high", None)
    return level, ""


def clear(plans: dict, sym: str, kind: str) -> bool:
    p = plans.get(sym)
    if not p:
        return False
    keys = {"sl": ("sl", "sl_hit", "trail", "trail_high"), "trail": ("sl", "sl_hit", "trail", "trail_high"),
            "target": ("target", "target_hit"), "buy": ("buy", "buy_hit")}.get(kind, tuple(p))
    for k in keys:
        p.pop(k, None)
    if not any(k in p for k in ("sl", "target", "buy")):
        plans.pop(sym, None)
    return True
