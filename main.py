"""
GEX India Backend — Angel SmartAPI
Live Gamma Exposure dashboard for Nifty, BankNifty, FinNifty, Sensex
"""
import os
import time
import logging
import pyotp
from datetime import datetime, time as dtime, timedelta
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from SmartApi import SmartConnect

# ============================================================
# Logging
# ============================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("gex")

# ============================================================
# Config — loaded from environment variables
# ============================================================
API_KEY = os.environ.get("ANGEL_API_KEY", "").strip()
CLIENT_ID = os.environ.get("ANGEL_CLIENT_ID", "").strip()
PASSWORD = os.environ.get("ANGEL_PASSWORD", "").strip()  # MPIN/password
TOTP_SECRET = os.environ.get("ANGEL_TOTP_SECRET", "").strip()

# Lot sizes (as of 2025)
LOT_SIZES = {
    "NIFTY": 75,
    "BANKNIFTY": 30,
    "FINNIFTY": 65,
    "MIDCPNIFTY": 120,
    "SENSEX": 20,
    "BANKEX": 30,
}

# Symbol mapping for Angel's getGreeks endpoint
ANGEL_SYMBOLS = {
    "NIFTY": "NIFTY",
    "BANKNIFTY": "BANKNIFTY",
    "FINNIFTY": "FINNIFTY",
    "SENSEX": "SENSEX",
}

IST = ZoneInfo("Asia/Kolkata")

# ============================================================
# Session — login once, reuse token for 23h
# ============================================================
_session = {
    "smart": None,
    "logged_in_at": None,
    "jwt": None,
    "feed_token": None,
}

def _is_market_open() -> bool:
    now = datetime.now(IST)
    if now.weekday() >= 5:
        return False
    t = now.time()
    return dtime(9, 15) <= t <= dtime(15, 30)

def _need_relogin() -> bool:
    if not _session["smart"] or not _session["logged_in_at"]:
        return True
    age = datetime.now(IST) - _session["logged_in_at"]
    return age > timedelta(hours=23)

def _login():
    """Login to Angel SmartAPI using TOTP."""
    if not all([API_KEY, CLIENT_ID, PASSWORD, TOTP_SECRET]):
        raise HTTPException(
            status_code=500,
            detail="Missing env vars. Set ANGEL_API_KEY, ANGEL_CLIENT_ID, ANGEL_PASSWORD, ANGEL_TOTP_SECRET",
        )

    log.info("Logging in to Angel SmartAPI as %s", CLIENT_ID)
    smart = SmartConnect(api_key=API_KEY)
    try:
        totp = pyotp.TOTP(TOTP_SECRET).now()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Invalid TOTP secret: {e}")

    try:
        resp = smart.generateSession(CLIENT_ID, PASSWORD, totp)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Angel login failed: {e}")

    if not resp or not resp.get("status"):
        msg = resp.get("message", "Unknown error") if resp else "No response"
        raise HTTPException(status_code=401, detail=f"Angel auth rejected: {msg}")

    _session["smart"] = smart
    _session["jwt"] = resp["data"]["jwtToken"]
    _session["feed_token"] = smart.getfeedToken()
    _session["logged_in_at"] = datetime.now(IST)
    log.info("✓ Logged in successfully")

def _smart() -> SmartConnect:
    if _need_relogin():
        _login()
    return _session["smart"]

# ============================================================
# GEX calculation using Angel's pre-computed Greeks
# ============================================================
def _parse_expiry(s: str) -> datetime:
    """Parse Angel expiry format like '24APR2025' or '24-APR-2025'."""
    s = s.upper().replace("-", "")
    try:
        return datetime.strptime(s, "%d%b%Y").replace(hour=15, minute=30, tzinfo=IST)
    except ValueError:
        return datetime.now(IST) + timedelta(days=7)

def _fmt_expiry(exp_str: str) -> str:
    """Convert to display format '24-Apr-2026'."""
    try:
        d = _parse_expiry(exp_str)
        return d.strftime("%d-%b-%Y")
    except Exception:
        return exp_str

def _compute_gex(
    greeks_rows: List[Dict[str, Any]], symbol: str
) -> Dict[str, Any]:
    """Compute GEX from Angel getGreeks response."""
    if not greeks_rows:
        raise HTTPException(status_code=502, detail="Empty Greeks response")

    lot_size = LOT_SIZES.get(symbol, 75)

    # Group by expiry+strike+option_type
    grouped: Dict[str, Dict[float, Dict[str, Any]]] = {}
    spot_candidate = 0.0

    for row in greeks_rows:
        try:
            exp = row.get("expiry", "")
            strike = float(row.get("strikePrice", 0))
            opt_type = row.get("optionType", "").upper()  # "CE" / "PE"
            gamma = float(row.get("gamma", 0) or 0)
            oi = float(row.get("openInterest", 0) or 0)
            iv = float(row.get("impliedVolatility", 0) or 0)
            ltp = float(row.get("tradeVolume", 0) or 0)  # fallback

            if not exp or not strike:
                continue

            if exp not in grouped:
                grouped[exp] = {}
            if strike not in grouped[exp]:
                grouped[exp][strike] = {
                    "strike": strike,
                    "callOI": 0, "putOI": 0,
                    "callGamma": 0, "putGamma": 0,
                    "callIV": 0, "putIV": 0,
                }

            cell = grouped[exp][strike]
            if opt_type == "CE":
                cell["callOI"] = oi
                cell["callGamma"] = gamma
                cell["callIV"] = iv
            elif opt_type == "PE":
                cell["putOI"] = oi
                cell["putGamma"] = gamma
                cell["putIV"] = iv
        except (ValueError, TypeError) as e:
            log.warning("Skip bad row: %s", e)

    if not grouped:
        raise HTTPException(status_code=502, detail="No valid Greek rows after parsing")

    # Get live spot price via LTP endpoint
    try:
        spot = _get_spot(symbol)
    except Exception as e:
        log.warning("Spot fetch failed, using ATM estimate: %s", e)
        # Estimate from strikes with highest OI
        all_strikes = []
        for exp_data in grouped.values():
            all_strikes.extend(exp_data.keys())
        all_strikes.sort()
        spot = all_strikes[len(all_strikes) // 2] if all_strikes else 0

    # Sort expiries chronologically, keep nearest 6
    sorted_expiries = sorted(grouped.keys(), key=_parse_expiry)[:6]
    all_strikes = sorted({s for exp in sorted_expiries for s in grouped[exp].keys()})

    # Build per-expiry GEX
    by_expiry: Dict[str, Dict[int, Dict[str, Any]]] = {}
    for exp in sorted_expiries:
        fmt_exp = _fmt_expiry(exp)
        by_expiry[fmt_exp] = {}
        for strike in all_strikes:
            cell = grouped[exp].get(strike)
            if not cell:
                by_expiry[fmt_exp][int(strike)] = {
                    "gex": 0, "callOI": 0, "putOI": 0,
                    "callIV": 0, "putIV": 0,
                }
                continue
            # GEX = (CallOI × CallGamma − PutOI × PutGamma) × LotSize × Spot
            # Angel gamma is per-share; divide by 1e7 for crores
            gex = (
                (cell["callOI"] * cell["callGamma"]
                 - cell["putOI"] * cell["putGamma"])
                * lot_size * spot / 1e7
            )
            by_expiry[fmt_exp][int(strike)] = {
                "gex": round(gex, 2),
                "callOI": int(cell["callOI"]),
                "putOI": int(cell["putOI"]),
                "callIV": round(cell["callIV"], 1),
                "putIV": round(cell["putIV"], 1),
            }

    formatted_expiries = [_fmt_expiry(e) for e in sorted_expiries]
    int_strikes = sorted(int(s) for s in all_strikes)

    # Derived metrics
    total_by_strike = {s: 0.0 for s in int_strikes}
    for fmt_exp in formatted_expiries:
        for s in int_strikes:
            total_by_strike[s] += by_expiry[fmt_exp][s]["gex"]

    # Net GEX across first 3 expiries
    net_gex = 0.0
    for fmt_exp in formatted_expiries[:3]:
        for s in int_strikes:
            net_gex += by_expiry[fmt_exp][s]["gex"]

    # Gamma flip
    gamma_flip = int(spot)
    sorted_s = sorted(int_strikes)
    for i in range(1, len(sorted_s)):
        prev = total_by_strike[sorted_s[i - 1]]
        curr = total_by_strike[sorted_s[i]]
        if (prev <= 0 < curr) or (prev >= 0 > curr):
            gamma_flip = sorted_s[i]
            break

    # Walls (largest OI) - use nearest expiry
    nearest = formatted_expiries[0] if formatted_expiries else None
    call_wall = {"strike": 0, "oi": 0}
    put_wall = {"strike": 0, "oi": 0}
    if nearest:
        for s in int_strikes:
            c_oi = by_expiry[nearest][s]["callOI"]
            p_oi = by_expiry[nearest][s]["putOI"]
            if c_oi > call_wall["oi"]:
                call_wall = {"strike": s, "oi": c_oi}
            if p_oi > put_wall["oi"]:
                put_wall = {"strike": s, "oi": p_oi}

    # Max pain (nearest expiry)
    max_pain = int(spot)
    min_pain = float("inf")
    if nearest:
        for candidate in int_strikes:
            pain = 0.0
            for s in int_strikes:
                if s < candidate:
                    pain += (candidate - s) * by_expiry[nearest][s]["callOI"]
                elif s > candidate:
                    pain += (s - candidate) * by_expiry[nearest][s]["putOI"]
            if pain < min_pain:
                min_pain = pain
                max_pain = candidate

    # PCR
    total_call = total_put = 0
    if nearest:
        for s in int_strikes:
            total_call += by_expiry[nearest][s]["callOI"]
            total_put += by_expiry[nearest][s]["putOI"]
    pcr = round(total_put / total_call, 2) if total_call > 0 else 0

    # Max +/- GEX strikes
    max_pos = max(int_strikes, key=lambda s: total_by_strike[s]) if int_strikes else int(spot)
    max_neg = min(int_strikes, key=lambda s: total_by_strike[s]) if int_strikes else int(spot)

    # IV Skew
    iv_skew = 0
    if nearest and int_strikes:
        atm = min(int_strikes, key=lambda s: abs(s - spot))
        otm_put_target = spot * 0.95
        otm = min(int_strikes, key=lambda s: abs(s - otm_put_target))
        atm_iv = (by_expiry[nearest][atm]["callIV"] + by_expiry[nearest][atm]["putIV"]) / 2
        iv_skew = round(by_expiry[nearest][otm]["putIV"] - atm_iv, 1)

    regime = "POSITIVE" if net_gex >= 0 else "NEGATIVE"

    return {
        "symbol": symbol,
        "spot": round(spot, 2),
        "lotSize": lot_size,
        "timestamp": datetime.now(IST).isoformat(),
        "marketOpen": _is_market_open(),
        "expiries": formatted_expiries,
        "strikes": int_strikes,
        "byExpiry": {e: {str(k): v for k, v in d.items()} for e, d in by_expiry.items()},
        "totalByStrike": {str(k): round(v, 2) for k, v in total_by_strike.items()},
        "netGex": round(net_gex, 1),
        "gammaFlip": gamma_flip,
        "callWall": call_wall,
        "putWall": put_wall,
        "maxPain": max_pain,
        "pcr": pcr,
        "ivSkew": iv_skew,
        "regime": regime,
        "maxPosStrike": max_pos,
        "maxNegStrike": max_neg,
        "maxPosVal": round(total_by_strike[max_pos], 1) if int_strikes else 0,
        "maxNegVal": round(total_by_strike[max_neg], 1) if int_strikes else 0,
    }

def _get_spot(symbol: str) -> float:
    """Fetch spot LTP from Angel."""
    token_map = {
        "NIFTY": ("26000", "NSE"),
        "BANKNIFTY": ("26009", "NSE"),
        "FINNIFTY": ("26037", "NSE"),
        "SENSEX": ("99919000", "BSE"),
    }
    tok, exch = token_map.get(symbol, ("26000", "NSE"))
    try:
        ltp = _smart().ltpData(exch, symbol, tok)
        if ltp and ltp.get("status") and ltp.get("data"):
            return float(ltp["data"].get("ltp", 0))
    except Exception as e:
        log.warning("ltpData failed: %s", e)
    return 0.0

# ============================================================
# FastAPI app
# ============================================================
app = FastAPI(title="GEX India", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["*"],
)

@app.get("/")
def root():
    return {
        "status": "ok",
        "service": "gex-india",
        "endpoints": ["/health", "/api/gex?symbol=NIFTY"],
        "marketOpen": _is_market_open(),
    }

@app.get("/health")
def health():
    return {
        "status": "ok",
        "loggedIn": _session["logged_in_at"] is not None and not _need_relogin(),
        "marketOpen": _is_market_open(),
    }

_cache: Dict[str, Dict[str, Any]] = {}
CACHE_TTL_SEC = 20

@app.get("/api/gex")
def get_gex(symbol: str = Query("NIFTY"), expiry: Optional[str] = None):
    symbol = symbol.upper()
    if symbol not in ANGEL_SYMBOLS:
        raise HTTPException(status_code=400, detail=f"Unsupported symbol: {symbol}")

    cache_key = f"{symbol}|{expiry or ''}"
    now = time.time()
    cached = _cache.get(cache_key)
    if cached and (now - cached["t"] < CACHE_TTL_SEC):
        return cached["data"]

    # Fetch Greeks from Angel
    smart = _smart()
    try:
        if expiry:
            params = {"name": ANGEL_SYMBOLS[symbol], "expirydate": expiry}
        else:
            # Get nearest expiry from Angel — use a known-near expiry format
            # Angel's getGreeks *requires* an expirydate, so pick next Thursday
            params = {
                "name": ANGEL_SYMBOLS[symbol],
                "expirydate": _next_thursday_str(),
            }
        resp = smart.optionGreek(params)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Angel optionGreek call failed: {e}")

    if not resp or not resp.get("status"):
        msg = resp.get("message", "unknown") if resp else "no response"
        raise HTTPException(status_code=502, detail=f"Angel returned error: {msg}")

    data_rows = resp.get("data") or []
    if not data_rows:
        raise HTTPException(
            status_code=204,
            detail=f"No Greeks data for {symbol}. Market may be closed.",
        )

    result = _compute_gex(data_rows, symbol)
    _cache[cache_key] = {"t": now, "data": result}
    return result

def _next_thursday_str() -> str:
    """Return next Thursday in Angel format 'DDMMMYYYY' uppercase."""
    today = datetime.now(IST).date()
    days_ahead = (3 - today.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    nth = today + timedelta(days=days_ahead)
    return nth.strftime("%d%b%Y").upper()

@app.get("/api/spot")
def get_spot(symbol: str = Query("NIFTY")):
    symbol = symbol.upper()
    return {"symbol": symbol, "spot": _get_spot(symbol), "marketOpen": _is_market_open()}

# ============================================================
# Startup: eagerly log in so first request is fast
# ============================================================
@app.on_event("startup")
def startup():
    try:
        _login()
    except Exception as e:
        log.warning("Startup login failed (will retry on first request): %s", e)

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
