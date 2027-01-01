"""Which area of the economy each stock is in, and whether too much money sits in one area."""
import re
import time

# Fallback for well-known NSE names (used when Yahoo doesn't answer)
KNOWN = {
    "Banks": "HDFCBANK ICICIBANK SBIN KOTAKBANK AXISBANK INDUSINDBK BANKBARODA PNB CANBK IDFCFIRSTB FEDERALBNK AUBANK YESBANK UNIONBANK BANDHANBNK",
    "Finance": "BAJAJHLDNG CDSL BSE POLICYBZR BAJFINANCE BAJAJFINSV SHRIRAMFIN CHOLAFIN MUTHOOTFIN LICHSGFIN PFC RECLTD JIOFIN SBICARD HDFCLIFE SBILIFE ICICIPRULI ICICIGI LICI HDFCAMC IRFC",
    "IT": "NAUKRI TCS INFY WIPRO HCLTECH TECHM LTIM PERSISTENT COFORGE MPHASIS OFSS KPITTECH TATAELXSI",
    "Oil & gas": "RELIANCE ONGC IOC BPCL HINDPETRO GAIL OIL PETRONET ADANITOTAL",
    "Cars & auto": "TIINDIA BHARATFORG MARUTI TATAMOTORS M&M BAJAJ-AUTO HEROMOTOCO EICHERMOT TVSMOTOR ASHOKLEY BOSCHLTD MOTHERSON TMPV TMCV",
    "FMCG": "UNITDSPL HINDUNILVR ITC NESTLEIND BRITANNIA DABUR MARICO GODREJCP COLPAL TATACONSUM VBL UBL",
    "Pharma & health": "ABBOTINDIA SUNPHARMA DRREDDY CIPLA DIVISLAB LUPIN AUROPHARMA TORNTPHARM ZYDUSLIFE APOLLOHOSP MAXHEALTH MANKIND ALKEM BIOCON",
    "Metals": "TATASTEEL JSWSTEEL HINDALCO VEDL SAIL NMDC COALINDIA JINDALSTEL NATIONALUM HINDZINC HINDCOPPER JSL APLAPOLLO",
    "Power": "NTPC POWERGRID TATAPOWER ADANIPOWER ADANIGREEN NHPC JSWENERGY TORNTPOWER SUZLON IREDA",
    "Cement & building": "ULTRACEMCO GRASIM SHREECEM AMBUJACEM ACC DALBHARAT ASIANPAINT BERGEPAINT PIDILITIND",
    "Infra & capital goods": "LT ADANIENT ADANIPORTS SIEMENS ABB BEL HAL BHEL CGPOWER RVNL IRCTC CUMMINSIND POLYCAB HAVELLS DIXON",
    "Telecom": "BHARTIARTL IDEA INDUSTOWER TATACOMM",
    "Consumer & retail": "TITAN TRENT DMART ZOMATO ETERNAL NYKAA PAGEIND SWIGGY INDHOTEL INDIGO",
    "Real estate": "DLF LODHA GODREJPROP OBEROIRLTY PRESTIGE PHOENIXLTD",
    "Chemicals": "SRF PIIND SOLARINDS UPL DEEPAKNTR",
    "Defence & ships": "MAZDOCK BDL COCHINSHIP GRSE",
}
KNOWN["Gold & silver"] = ("GOLDBEES SILVERBEES HDFCGOLD HDFCSILVER TATAGOLD TATSILV SETFGOLD SBISILVER GOLDIETF SILVERIETF "
                          "GOLDCASE SILVERCASE AXISGOLD AXISILVER GOLD1 SILVER1 GOLDSHARE BSLGOLDETF SILVER QGOLDHALF GOLDETF "
                          "SILVERETF LICMFGOLD GROWWGOLD GROWWSLVR EGOLD ESILVER")
_KNOWN = {s: sec for sec, names in KNOWN.items() for s in names.split()}
# Yahoo's English names → simpler words
RENAME = {"Financial Services": "Finance", "Technology": "IT", "Energy": "Oil & gas", "Consumer Cyclical": "Consumer & retail",
          "Consumer Defensive": "FMCG", "Healthcare": "Pharma & health", "Basic Materials": "Metals & materials",
          "Industrials": "Infra & capital goods", "Utilities": "Power", "Communication Services": "Telecom & media",
          "Real Estate": "Real estate"}
_cache: dict[str, tuple[float, str]] = {}


METALS = ("Metals", "Metals & materials")
GOLD = "Gold & silver"
FUND = "Index funds & ETFs"
FIRM = {"Metals", GOLD, FUND}
_FUNDS = set("SMALL250 SMALLCAP MID150 MIDCAP MID150BEES MIDCAPETF MONIFTY500 NIFTYIETF NIFTY1 SETFNIF50 SETFNN50 SETFNIFBK "
             "UTINIFTETF ICICINIFTY HDFCNIFTY MON100 MAFANG MOM100 MASPTOP50 BSE500IETF NEXT50 NEXT50IETF".split())


def fund_group(base: str) -> str | None:
    """"Gold & silver" or "Index funds & ETFs" for a fund on the exchange, None for a company."""
    base = base.rsplit(".", 1)[0].upper()
    if _KNOWN.get(base) == GOLD:
        return GOLD
    if base in _FUNDS or re.search(r"(BEES|ETF|IETF)$", base):
        return GOLD if re.search(r"GOLD|SILV|SLV", base) else FUND
    return None


async def sector_of(source, sym: str) -> str:
    base = sym.rsplit(".", 1)[0].upper()
    hit = _cache.get(sym)
    if hit and time.time() - hit[0] < 7 * 86400:
        return hit[1]
    known = _KNOWN.get(base) or fund_group(base)
    if known in FIRM:                    # Yahoo says nothing for funds, and files copper under "basic materials"
        _cache[sym] = (time.time(), known)
        return known
    sec = ""
    try:
        p = await source.profile(sym)
        ind = (p or {}).get("industry", "")
        sec = (p or {}).get("sector", "")
        if "Bank" in ind:
            sec = "Banks"
        else:
            sec = RENAME.get(sec, sec)
    except Exception:  # noqa: BLE001
        sec = ""
    sec = sec or _KNOWN.get(base, "Other")
    _cache[sym] = (time.time(), sec)
    return sec


async def breakdown(source, holdings: dict, quotes: dict) -> list[tuple[str, float, float, list]]:
    """[(sector, value, share%, [symbols])] biggest first."""
    by: dict[str, list] = {}
    total = 0.0
    for sym, h in holdings.items():
        q = quotes.get(sym)
        v = h["qty"] * (q.price if q else h["avg"])
        total += v
        sec = await sector_of(source, sym)
        by.setdefault(sec, [0.0, []])
        by[sec][0] += v
        by[sec][1].append(sym)
    out = [(s, v, (v / total * 100) if total else 0, syms) for s, (v, syms) in by.items()]
    return sorted(out, key=lambda r: -r[1])
