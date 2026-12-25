import concurrent.futures
import io
import json
import math
import os
import pathlib
import re
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import numpy as np
import pandas as pd
import yfinance as yf

try:  # cloud hosts like Vercel only allow writing to the temp folder
    yf.set_tz_cache_location(tempfile.gettempdir() + "/yfcache")
except Exception:
    pass

PERIODS = {"prev", "1d", "5d", "1mo", "6mo", "1y", "5y"}
INTERVALS = {"1m", "5m", "15m", "30m", "1h", "6h", "12h", "1d", "1wk"}
INDICATORS = {"SMA", "EMA", "RSI", "BB", "ATR", 'MACD', 'ADX', 'STOCH', 'SUPERTREND', 'DONCHIAN', 'ROC', 'HV', 'WMA', 'HMA', 'DEMA', 'TEMA', 'CCI', 'WILLR', 'PPO', 'TRIX', 'KELTNER', 'NATR', 'BBWIDTH', 'PIVOT', 'AROON', 'VORTEX', 'CHOP', "VWAP"}

# Index lot sizes from 2026 (NSE/BSE). Lot sizes change, so re-check them on the exchange website.
# Add stock lot sizes here from NSE's website, for example "TCS.NS": 175
LOT_SIZES = {"^NSEI": 65, "^NSEBANK": 30, "^BSESN": 20}
STRIKE_STEPS = {"^NSEI": 50, "^NSEBANK": 100, "^BSESN": 100}


def market_today():
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def saved_nifty_daily(symbol):
    if symbol.upper() != "^NSEI":
        return None
    try:
        return pd.read_csv(pathlib.Path(__file__).resolve().parent / "market_data" / "nifty50-yahoo.csv", index_col="Date", parse_dates=True).tz_localize("Asia/Kolkata")
    except (OSError, ValueError):
        return None


def get_price(symbol):
    try:
        df = yf.Ticker(symbol).history(period="5d", timeout=6).dropna(subset=["Close"])
    except Exception:
        df = None
    source = "Market chart feed"
    if df is None or df.empty:
        df = saved_nifty_daily(symbol)
        source = "Saved daily snapshot"
    if df is None or df.empty:
        return {"error": f"No data for {symbol}"}
    return {"symbol": symbol, "price": round(float(df["Close"].iloc[-1]), 2),
            "as_of": str(df.index[-1])[:10] if source.startswith("Saved") else str(df.index[-1])[:16],
            "source": source, "note": "Timestamp shown as of source data"}


RISK_FREE = 0.065  # assumed interest rate (6.5%) for the model


def _cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def black_scholes(spot, strike, t, sigma, r=RISK_FREE):
    """Theoretical call/put prices and deltas (Black-Scholes model)."""
    if not all(math.isfinite(v) for v in (spot, strike, t, sigma, r)) or min(spot, strike) <= 0 or min(t, sigma) < 0:
        raise ValueError("Invalid Black–Scholes inputs.")
    if t == 0 or sigma == 0:
        gap = spot - strike * math.exp(-r * t)
        delta = 1.0 if gap > 0 else 0.0 if gap < 0 else 0.5
        return max(gap, 0), max(-gap, 0), delta, delta - 1
    d1 = (math.log(spot / strike) + (r + sigma ** 2 / 2) * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    disc = math.exp(-r * t)
    call = spot * _cdf(d1) - strike * disc * _cdf(d2)
    put = strike * disc * _cdf(-d2) - spot * _cdf(-d1)
    return call, put, _cdf(d1), _cdf(d1) - 1


def greeks(spot, strike, t, sigma, cp, r=RISK_FREE):
    """Delta, gamma (per unit) and theta (rupees lost per calendar day) of one option, Black-Scholes."""
    d1 = (math.log(spot / strike) + (r + sigma ** 2 / 2) * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    pdf = math.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi)
    gamma = pdf / (spot * sigma * math.sqrt(t))
    decay = -(spot * pdf * sigma) / (2 * math.sqrt(t))
    disc = math.exp(-r * t)
    if cp == "CE":
        return _cdf(d1), gamma, (decay - r * strike * disc * _cdf(d2)) / 365
    return _cdf(d1) - 1, gamma, (decay + r * strike * disc * _cdf(-d2)) / 365


def bs_steps(spot, strike, days, sigma, r=RISK_FREE):
    """Every number of the Black-Scholes calculation, so it can be shown step by step."""
    t = max(days, 0.5) / 365
    d1 = (math.log(spot / strike) + (r + sigma ** 2 / 2) * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    disc = math.exp(-r * t)
    call, put, _, _ = black_scholes(spot, strike, t, sigma, r)
    d_call, gamma, th_call = greeks(spot, strike, t, sigma, "CE", r)
    d_put, _, th_put = greeks(spot, strike, t, sigma, "PE", r)
    return {"S": spot, "K": strike, "days": days, "T": t, "r": r, "sigma": sigma, "d1": d1, "d2": d2,
            "Nd1": _cdf(d1), "Nd2": _cdf(d2), "Nmd1": _cdf(-d1), "Nmd2": _cdf(-d2), "disc": disc, "Kdisc": strike * disc,
            "call": call, "put": put, "delta_call": d_call, "delta_put": d_put, "gamma": gamma,
            "theta_call": th_call, "theta_put": th_put}


def tick(x):  # NSE option prices move in steps of 0.05
    return max(0.05, round(round(x / 0.05) * 0.05, 2))


def hist_vol(symbol):
    """Yearly volatility from the last year of daily prices (kept between 10% and 80%)."""
    try:
        c = yf.Ticker(symbol).history(period="1y", timeout=6)["Close"].dropna()
    except Exception:
        c = pd.Series(dtype=float)
    if len(c) < 100:
        saved = saved_nifty_daily(symbol)
        if saved is not None:
            c = saved.Close.tail(252)
    if len(c) < 100:
        return None
    v = float(np.log(c / c.shift(1)).dropna().std() * math.sqrt(252))
    return min(max(v, 0.10), 0.80)


NSE_PAGE = "https://www.nseindia.com/option-chain"
NSE_INDEX = {"^NSEI": "NIFTY", "^NSEBANK": "BANKNIFTY", "^BSESN": "SENSEX"}
_nse = {"session": None, "at": 0.0, "raw": {}}


def _nse_session():
    """Browser-like session; NSE needs cookies from its own page first."""
    if _nse["session"] and time.time() - _nse["at"] < 240:
        return _nse["session"]
    try:
        from curl_cffi import requests as http  # installed together with yfinance
        s = http.Session(impersonate="chrome")
    except Exception:
        import requests as http
        s = http.Session()
        s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                          "Accept-Language": "en-US,en;q=0.9"})
    s.get(NSE_PAGE, timeout=10)
    _nse.update(session=s, at=time.time())
    return s


def nse_raw(name, kind):
    """Raw option chain JSON from NSE, or None. Cached for 30 seconds."""
    key = (name, kind)
    hit = _nse["raw"].get(key)
    if hit and time.time() - hit[0] < 30:
        return hit[1]
    url = f"https://www.nseindia.com/api/option-chain-{kind}?symbol={quote(name)}"
    for _ in range(2):
        try:
            r = _nse_session().get(url, timeout=10, headers={"Referer": NSE_PAGE, "Accept": "application/json"})
            data = r.json()
            if data.get("records", {}).get("data"):
                _nse["raw"][key] = (time.time(), data)
                return data
        except Exception:
            pass
        _nse["session"] = None  # retry with a fresh session
    return None


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def nse_live_chain(symbol, expiry, width=10):
    """Live NSE chain around the current price, or None if NSE cannot be reached."""
    sym = symbol.upper()
    if sym in NSE_INDEX:
        name, kind = NSE_INDEX[sym], "indices"
    elif sym.endswith(".NS"):
        name, kind = sym[:-3], "equities"
    else:
        return None
    data = nse_raw(name, kind)
    if not data:
        return None
    try:
        rec = data["records"]
        exps = []
        for s in rec.get("expiryDates", []):
            try:
                exps.append(datetime.strptime(s, "%d-%b-%Y").date())
            except ValueError:
                pass
        if not exps:
            return None
        exps.sort()
        chosen = next((e for e in exps if e >= expiry), exps[-1])
        label = chosen.strftime("%d-%b-%Y").upper()
        rows, spot = {}, rec.get("underlyingValue")
        for it in rec["data"]:
            if str(it.get("expiryDate", "")).upper() != label or it.get("strikePrice") is None:
                continue
            k, ce, pe = it["strikePrice"], it.get("CE") or {}, it.get("PE") or {}
            spot = spot or ce.get("underlyingValue") or pe.get("underlyingValue")
            rows[k] = {"strike": k,
                       "ce": _num(ce.get("lastPrice")), "ce_oi": _num(ce.get("openInterest")), "ce_iv": _num(ce.get("impliedVolatility")),
                       "pe": _num(pe.get("lastPrice")), "pe_oi": _num(pe.get("openInterest")), "pe_iv": _num(pe.get("impliedVolatility")),
                       "ce_chg": _num(ce.get("change")), "ce_pchg": _num(ce.get("pChange")),
                       "pe_chg": _num(pe.get("change")), "pe_pchg": _num(pe.get("pChange")),
                       "ce_bq": _num(ce.get("totalBuyQuantity")), "ce_sq": _num(ce.get("totalSellQuantity")),
                       "pe_bq": _num(pe.get("totalBuyQuantity")), "pe_sq": _num(pe.get("totalSellQuantity")),
                       "ce_oich": _num(ce.get("changeinOpenInterest")), "pe_oich": _num(pe.get("changeinOpenInterest"))}
        if not rows or not spot:
            return None
        strikes = sorted(rows)
        ce_oi = {k: rows[k]["ce_oi"] or 0 for k in strikes}
        pe_oi = {k: rows[k]["pe_oi"] or 0 for k in strikes}
        tot_ce, tot_pe = sum(ce_oi.values()), sum(pe_oi.values())
        stats = None
        if tot_ce > 0 and tot_pe > 0:
            pain = {s: sum(ce_oi[k] * max(s - k, 0) + pe_oi[k] * max(k - s, 0) for k in strikes) for s in strikes}
            stats = {"pcr": round(tot_pe / tot_ce, 2), "max_pain": min(pain, key=pain.get),
                     "call_wall": max(ce_oi, key=ce_oi.get), "put_wall": max(pe_oi, key=pe_oi.get),
                     "total_ce_oi": int(tot_ce), "total_pe_oi": int(tot_pe),
                     "ce_oich": int(sum(rows[k]["ce_oich"] or 0 for k in strikes)),
                     "pe_oich": int(sum(rows[k]["pe_oich"] or 0 for k in strikes))}
        atm = min(strikes, key=lambda k: abs(k - spot))
        i = strikes.index(atm)
        window = strikes[max(0, i - width): i + width + 1]
        out = [rows[k] for k in window]
        days = (chosen - market_today()).days
        # Model Greeks are tied to snapshot time and observed IV, never fallback IV.
        try:
            snap_time = datetime.strptime(str(rec.get("timestamp", "")).strip(), "%d-%b-%Y %H:%M:%S")
            expiry_time = datetime.combine(chosen, datetime.min.time()).replace(hour=15, minute=30)
            t = (expiry_time - snap_time).total_seconds() / (365 * 86400)
        except ValueError:
            t = 0
        for row in out:
            for key, cp in (("ce", "CE"), ("pe", "PE")):
                iv = row.get(key + "_iv")
                if t <= 0 or iv is None or not 3 <= iv <= 150:
                    continue
                s, k, sig = float(spot), float(row["strike"]), iv / 100
                delta, gamma, theta = greeks(s, k, t, sig, cp)
                d1 = (math.log(s / k) + (RISK_FREE + sig**2 / 2) * t) / (sig * math.sqrt(t))
                vega = s * math.exp(-d1*d1/2) / math.sqrt(2*math.pi) * math.sqrt(t) / 100
                row[key + "_greeks"] = [delta, theta, gamma, vega]
        hv = []  # past volatility, fetched only if a strike needs it

        for r_ in out:  # no last traded price yet -> Black-Scholes estimate (marked ce_model / pe_model)
            for key, ivkey, kind in (("ce", "ce_iv", "CE"), ("pe", "pe_iv", "PE")):
                if r_[key] is None or r_[key] <= 0:
                    iv = r_[ivkey] or rows[atm]["ce_iv"] or rows[atm]["pe_iv"]
                    if iv and 3 <= iv <= 150:
                        sigma = iv / 100
                    else:
                        hv = hv or [hist_vol(symbol) or 0.20]
                        sigma = hv[0]
                    call, put, _, _ = black_scholes(float(spot), r_["strike"], max(days, 0.5) / 365, sigma)
                    r_[key] = tick(call if kind == "CE" else put)
                    r_[key + "_model"] = True
        return {"source": "live", "symbol": symbol, "spot": round(float(spot), 2), "as_of": str(rec.get("timestamp", "")),
                "requested_expiry": expiry.isoformat(), "expiry": chosen.isoformat(), "days": (chosen - market_today()).days, "atm": atm,
                "expiries": [e.isoformat() for e in exps], "lot_size": LOT_SIZES.get(sym),
                "exact_strikes": True, "stats": stats, "rows": out}
    except Exception:
        return None


def live_oi_sample(symbol, expiry):
    """Timestamped, exact-expiry NSE OI only. No modeled or EOD fallback."""
    sym = symbol.upper()
    name = NSE_INDEX.get(sym) or (sym[:-3] if sym.endswith(".NS") else None)
    if not name:
        return None
    raw = nse_raw(name, "indices" if sym in NSE_INDEX else "equities") or {}
    records = raw.get("records", {})
    tz = ZoneInfo("Asia/Kolkata")
    try:
        ts = datetime.strptime(records.get("timestamp", "").strip(), "%d-%b-%Y %H:%M:%S").replace(tzinfo=tz)
    except (TypeError, ValueError, AttributeError):
        return None
    now = datetime.now(tz)
    if ts.date() != now.date() or not 0 <= (now-ts).total_seconds() <= 300 or not 555 <= ts.hour*60+ts.minute < 930:
        return None
    ce, pe = {}, {}
    quotes = {}
    asks = {"ce": {}, "pe": {}}
    bids = {"ce": {}, "pe": {}}
    spot = _num(records.get("underlyingValue"))
    for row in records.get("data", []):
        if str(row.get("expiryDate", "")).upper() != expiry.strftime("%d-%b-%Y").upper():
            continue
        strike = _num(row.get("strikePrice"))
        if strike is None or not math.isfinite(strike):
            continue
        for key, dest in (("CE", ce), ("PE", pe)):
            leg = row.get(key) or {}
            if not leg:
                continue
            oi = _num(leg.get("openInterest"))
            if oi is None or not math.isfinite(oi) or oi < 0:
                return None
            dest[strike] = oi
            bid = _num(leg.get("bidprice"))
            if bid is not None and math.isfinite(bid) and bid > 0:
                bids[key.lower()][strike] = bid
            ask = _num(leg.get("askPrice"))
            if ask is not None and math.isfinite(ask) and ask > 0:
                asks[key.lower()][strike] = ask
            price = _num(leg.get("lastPrice"))
            if price is not None and math.isfinite(price) and price > 0:
                quotes.setdefault(strike, {})[key.lower()] = price
    call, put = sum(ce.values()), sum(pe.values())
    if call <= 0 or put <= 0:
        return None
    atm = min(ce.keys() | pe.keys(), key=lambda k: (abs(k-spot), k)) if spot and math.isfinite(spot) and spot > 0 else None
    return {"spot": spot if atm is not None else None, "atm": atm,
            "position_asks": asks, "position_bids": bids, "atm_quotes": quotes.get(atm, {}), "call_wall": max(ce, key=ce.get), "put_wall": max(pe, key=pe.get),
            "source": "NSE", "expiry": expiry.isoformat(), "as_of": ts.isoformat(),
            "call_oi": int(call), "put_oi": int(put), "pcr": round(put/call, 4)}


def option_chain(symbol, expiry, width=10):
    """Live NSE chain when possible, otherwise the model chain."""
    if expiry < market_today():
        return {"error": "This expiry date has already passed."}
    live = nse_live_chain(symbol, expiry, width)
    if live:
        if not live.get("stats"):
            snapshot = archived_oi_snapshot(symbol, date.fromisoformat(live["expiry"]))
            if snapshot:
                live["stats"], live["stats_as_of"] = snapshot
                live["stats_source"] = "nse_eod"
        return live
    res = model_chain(symbol, expiry, width)
    if "error" not in res:
        res["source"] = "model"
        snapshot = archived_oi_snapshot(symbol, expiry)
        if snapshot:
            res["stats"], res["stats_as_of"] = snapshot
            res["stats_source"] = "nse_eod"
        res["fallback_reason"] = ("Live BSE data is not connected yet." if symbol.upper() == "^BSESN" else
                                  "Live NSE data could not be reached (NSE often blocks cloud servers).")
    return res


def model_chain(symbol, expiry, width=10):
    """Model-based option chain around the current price. Not live exchange quotes."""
    days = (expiry - market_today()).days
    if days < 0:
        return {"error": "This expiry date has already passed."}
    p = get_price(symbol)
    if "error" in p:
        return {"error": "Could not get the latest price. Try again in a minute."}
    sigma = hist_vol(symbol)
    if sigma is None:
        return {"error": "Not enough past data to build the chain for this market."}
    spot = p["price"]
    step = STRIKE_STEPS.get(symbol.upper())
    exact = step is not None
    if not exact:  # stock strike gaps differ, so this is approximate
        step = max(5, round(spot * 0.01 / 5) * 5)
    atm = int(round(spot / step) * step)
    t_years = max(days, 0.5) / 365
    rows = []
    for i in range(-width, width + 1):
        k = atm + i * step
        if k <= 0:
            continue
        call, put, dc, dp = black_scholes(spot, k, t_years, sigma)
        rows.append({"strike": k, "ce": tick(call), "ce_delta": round(dc, 2),
                     "pe": tick(put), "pe_delta": round(dp, 2)})
    return {"symbol": symbol, "spot": spot, "as_of": p["as_of"], "spot_source": p["source"], "expiry": expiry.isoformat(), "days": days,
            "atm": atm, "step": step, "exact_strikes": exact, "vol_pct": round(sigma * 100, 1),
            "rate_pct": RISK_FREE * 100, "lot_size": LOT_SIZES.get(symbol.upper()), "rows": rows}


def report_stats(symbol, hold, days, direction, need_pct=None):
    """Past-data facts (5 years) about the underlying for the chosen holding style.
    direction: 1 = gains when the market rises (futures, call), -1 = gains when it falls (put)."""
    try:
        df = yf.Ticker(symbol).history(period="5y").dropna(subset=["High", "Low", "Close"])
    except Exception as e:
        return {"error": str(e)}
    if len(df) < 300:
        return {"error": f"Not enough history for {symbol}"}
    c = df["Close"]
    if hold == "Intraday":
        rng = (df["High"] - df["Low"]) / c * 100
        return {"median_range": round(float(rng.median()), 2), "big_range": round(float(rng.quantile(0.9)), 2)}
    n = int(min(max(round(days * 5 / 7), 1), 252))  # calendar days -> trading days
    raw = ((c.shift(-n) / c - 1) * 100).dropna()
    r = raw * direction  # positive = in your favour
    out = {"n": n, "profit_chance": round(float((r > 0).mean() * 100)),
           "p10": round(float(r.quantile(0.10)), 1), "p50": round(float(r.quantile(0.50)), 1),
           "p75": round(float(r.quantile(0.75)), 1), "p90": round(float(r.quantile(0.90)), 1)}
    if need_pct is not None:
        hit = (raw >= need_pct) if direction == 1 else (raw <= need_pct)
        out["cover_chance"] = round(float(hit.mean() * 100))
    return out


def series(s, tm):
    return [{"time": tm[i], "value": float(v)} for i, v in enumerate(s) if pd.notna(v)]


def atr(df, n):
    """Wilder ATR, seeded with the first n true ranges."""
    prev = df["Close"].shift()
    tr = pd.concat([df["High"] - df["Low"], (df["High"] - prev).abs(),
                    (df["Low"] - prev).abs()], axis=1).max(axis=1)
    if len(tr) < n:
        return tr * np.nan
    seeded = tr.copy()
    seeded.iloc[:n-1] = np.nan
    seeded.iloc[n-1] = tr.iloc[:n].mean()
    return seeded.ewm(alpha=1/n, adjust=False).mean()


def compute(df, tm, inds):
    c, out = df["Close"], {}
    for name, n in inds:
        if name == "ATR":
            out[name] = series(atr(df, n), tm)
        elif name == "SMA":
            out[name] = series(c.rolling(n).mean(), tm)
        elif name == "EMA":
            out[name] = series(c.ewm(span=n, adjust=False).mean(), tm)
        elif name == "RSI":
            d = c.diff()
            up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
            dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
            out[name] = series(100 - 100 / (1 + up / dn), tm)
        elif name == "BB":
            m, s = c.rolling(n).mean(), c.rolling(n).std()
            out[name] = {"upper": series(m + 2 * s, tm), "lower": series(m - 2 * s, tm)}
        elif name == "VWAP":
            # Session VWAP: reset each trading day, volume-weighted typical price.
            hh, ll = df["High"], df["Low"]
            tp = (hh + ll + c) / 3
            sess = pd.Series(list(df.index.date), index=c.index)
            volf = None
            if "Volume" in df.columns:
                v = pd.to_numeric(df["Volume"], errors="coerce").fillna(0.0).clip(lower=0.0)
                if float(v.sum()) > 0:
                    volf = v
            if volf is not None:
                den = volf.groupby(sess).cumsum().replace(0.0, np.nan)
                out[name] = series((tp * volf).groupby(sess).cumsum() / den, tm)
            else:
                cnt = pd.Series(1.0, index=c.index).groupby(sess).cumsum()
                out[name] = series(tp.groupby(sess).cumsum() / cnt, tm)
        else:
            h, l = df.High, df.Low
            ema = lambda x, p: x.ewm(span=p, adjust=False, min_periods=p).mean()
            wma = lambda x, p: x.rolling(p).apply(lambda a: np.dot(a, np.arange(1,p+1)) / (p*(p+1)/2), raw=True)
            div = lambda x,y: x / y.replace(0,np.nan)
            mid, hi, lo = c.rolling(n).mean(), h.rolling(n).max(), l.rolling(n).min()
            if name in {"MACD", "PPO"}:
                fast, slow = ema(c,12), ema(c,26)
                v = fast-slow if name == "MACD" else 100*div(fast-slow,slow)
                signal = ema(v,9)
                value = {"line":v,"signal":signal,"histogram":v-signal}
            elif name == "ADX":
                u,d=h.diff(),-l.diff()
                a=atr(df,n)
                plus=100*div(u.where((u>d)&(u>0),0).ewm(alpha=1/n,adjust=False,min_periods=n).mean(),a)
                minus=100*div(d.where((d>u)&(d>0),0).ewm(alpha=1/n,adjust=False,min_periods=n).mean(),a)
                value={"ADX":(100*div((plus-minus).abs(),plus+minus)).ewm(alpha=1/n,adjust=False,min_periods=n).mean(),"+DI":plus,"−DI":minus}
            elif name == "STOCH":
                k=100*div(c-lo,hi-lo);value={"%K":k,"%D":k.rolling(3).mean()}
            elif name == "DONCHIAN": value={"upper":hi,"mid":(hi+lo)/2,"lower":lo}
            elif name == "KELTNER":
                m=ema(c,n);a=atr(df,n);value={"upper":m+2*a,"mid":m,"lower":m-2*a}
            elif name == "SUPERTREND":
                a=atr(df,n);up=((h+l)/2+3*a).to_numpy(copy=True);down=((h+l)/2-3*a).to_numpy(copy=True);cs=c.to_numpy();v=np.full(len(c),np.nan);bull=True
                for j in range(len(c)):
                    if not np.isfinite(up[j]): continue
                    if j and np.isfinite(v[j-1]):
                        if cs[j-1]<=up[j-1]: up[j]=min(up[j],up[j-1])
                        if cs[j-1]>=down[j-1]: down[j]=max(down[j],down[j-1])
                        bull=cs[j]>=down[j] if bull else cs[j]>up[j]
                    v[j]=down[j] if bull else up[j]
                value=pd.Series(v,index=c.index)
            elif name == "ROC": value=100*(c/c.shift(n)-1)
            elif name == "HV": value=100*np.log(c/c.shift()).rolling(n).std()
            elif name == "NATR": value=100*div(atr(df,n),c)
            elif name == "BBWIDTH": value=400*div(c.rolling(n).std(),mid)
            elif name == "WMA": value=wma(c,n)
            elif name == "HMA": value=wma(2*wma(c,max(1,n//2))-wma(c,n),max(1,int(n**.5)))
            elif name in {"DEMA","TEMA","TRIX"}:
                a=ema(c,n);b=ema(a,n);v=ema(b,n);value=2*a-b if name=="DEMA" else 3*a-3*b+v if name=="TEMA" else 100*(v/v.shift()-1)
            elif name == "CCI":
                t=(h+l+c)/3; m=t.rolling(n).mean();value=div(t-m,.015*t.rolling(n).apply(lambda a: np.abs(a-a.mean()).mean(),raw=True))
            elif name == "WILLR": value=-100*div(hi-c,hi-lo)
            elif name == "AROON": value={"up":100*h.rolling(n+1).apply(np.argmax,raw=True)/n,"down":100*l.rolling(n+1).apply(np.argmin,raw=True)/n}
            elif name in {"VORTEX","CHOP"}:
                tr=pd.concat([h-l,(h-c.shift()).abs(),(l-c.shift()).abs()],axis=1).max(axis=1).rolling(n).sum()
                value={"positive":div((h-l.shift()).abs().rolling(n).sum(),tr),"negative":div((l-h.shift()).abs().rolling(n).sum(),tr)} if name=="VORTEX" else 100*np.log10(div(tr,hi-lo))/np.log10(n)
            elif name == "PIVOT":
                if not tm or not isinstance(tm[0], int):
                    out[name] = []
                    continue
                sessions=pd.Series(df.index.date,index=c.index)
                prev=df.groupby(sessions).agg({"High":"max","Low":"min","Close":"last"}).shift()
                p=(prev.High+prev.Low+prev.Close)/3
                value={"pivot":sessions.map(p),"R1":sessions.map(2*p-prev.Low),"S1":sessions.map(2*p-prev.High)}
            else: continue
            clean=lambda x: series(x.replace([np.inf,-np.inf],np.nan),tm)
            out[name]={k:clean(v) for k,v in value.items()} if isinstance(value,dict) else clean(value)
    return out


def valid_ohlc(frame):
    cols = ["Open", "High", "Low", "Close"]
    if frame is None or not set(cols).issubset(frame.columns):
        return None
    o, h, l, c = (pd.to_numeric(frame[k], errors="coerce") for k in cols)
    good = (np.isfinite(o) & np.isfinite(h) & np.isfinite(l) & np.isfinite(c)
            & (l > 0) & (l <= o) & (l <= c) & (h >= o) & (h >= c) & frame.index.notna())
    result = frame.assign(Open=o,High=h,Low=l,Close=c).loc[good]
    result = result[~result.index.duplicated(keep="last")].sort_index()
    return result if not result.empty else None


def upstox_intraday(symbol, interval):
    token = os.getenv("UPSTOX_ACCESS_TOKEN")
    key = _UPSTOX_INDEX.get(symbol.upper())
    if not token or not key or interval not in {"1m", "5m", "15m", "30m", "1h"}:
        return None
    try:
        unit, step = ("hours", 1) if interval == "1h" else ("minutes", int(interval[:-1]))
        data = _upstox_json(f"/v3/historical-candle/intraday/{quote(key, safe='')}/{unit}/{step}", {}, token)
        frame = pd.DataFrame(data["candles"], columns=["Date","Open","High","Low","Close","Volume","OI"])
        frame.index = pd.to_datetime(frame.pop("Date"), utc=True).dt.tz_convert("Asia/Kolkata")
        for col in ("Open","High","Low","Close"):
            frame[col] = pd.to_numeric(frame[col], errors="coerce")
        frame = valid_ohlc(frame)
        if frame is None or frame.index[-1].date() != market_today():
            return None
        now = pd.Timestamp.now(tz="Asia/Kolkata")
        frame = frame.loc[frame.index <= now]
        if frame.empty or frame.index[-1].date() != now.date():
            return None
        age = (now - frame.index[-1]).total_seconds()
        if 555 <= now.hour*60+now.minute < 930 and age > (step * (3600 if unit == "hours" else 60)) + 180:
            return None
        return frame
    except Exception:
        return None


def _get_candles_uncached(symbol, period, interval, inds):
    aggregate = {"30m": 30, "6h": 360, "12h": 720}.get(interval)
    df = upstox_intraday(symbol, interval) if period == "1d" else None
    source = "Upstox intraday" if df is not None else "Market chart feed"
    if df is None:
        try:
            df = yf.Ticker(symbol).history(period="5d" if period == "prev" else period, interval="15m" if aggregate else interval, timeout=6)
        except Exception:
            df = None
    df = valid_ohlc(df)
    if df is None:
        df = valid_ohlc(saved_nifty_daily(symbol)) if interval in {"1d", "1wk"} and period != "prev" else None
        if df is None or df.empty:
            return None
        source = "Saved daily snapshot"
        offsets = {"1d": pd.DateOffset(days=1), "5d": pd.DateOffset(days=5), "1mo": pd.DateOffset(months=1), "6mo": pd.DateOffset(months=6), "1y": pd.DateOffset(years=1), "5y": pd.DateOffset(years=5)}
        df = df.loc[df.index > df.index[-1] - offsets[period]]
    saved_date = df.index[-1].strftime("%Y-%m-%d") if source.startswith("Saved") else None
    if source.startswith("Saved") and interval == "1wk":
        df = df.resample("W-MON", closed="left", label="left").agg({"Open":"first", "High":"max", "Low":"min", "Close":"last"})
    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    df = df[~df.index.duplicated(keep="last")].sort_index()
    if df.empty:
        return None
    # Hardening: naive intraday indexes are exchange-local wall time. Localising to IST makes the
    # "+19800 shifted epoch" convention in t() independent of the server's own timezone.
    if df.index.tz is None:
        try:
            df.index = df.index.tz_localize("Asia/Kolkata")
        except (TypeError, ValueError):
            pass
    if period == "prev":
        tz = df.index.tz or ZoneInfo("Asia/Kolkata")
        past = df.loc[df.index.date < datetime.now(tz).date()]
        if past.empty:
            return None
        df = past.loc[past.index.date == past.index[-1].date()]
    if aggregate:
        # Group by exchange-local session, anchored at 09:15 for Indian markets.
        # Never merge the close of one trading day with the next day's open.
        indian = symbol.upper().startswith("^NSE") or symbol.upper().endswith((".NS", ".BO")) or symbol.upper() == "^BSESN"
        anchor = 555 if indian else 0
        ix = df.index.tz_convert("Asia/Kolkata") if indian and df.index.tz is not None else df.index
        minute = ix.hour * 60 + ix.minute
        if indian:
            keep = (minute >= 555) & (minute < 930)
            df, ix, minute = df.loc[keep].copy(), ix[keep], minute[keep]
        if df.empty:
            return None
        df.index = ix.normalize() + pd.to_timedelta(anchor + ((minute - anchor) // aggregate) * aggregate, unit="min")
        agg = {"Open": "first", "High": "max", "Low": "min", "Close": "last"}
        if "Volume" in df.columns:
            agg["Volume"] = "sum"
        df = df.groupby(level=0, sort=True).agg(agg)
    intraday = interval[-1] in "mh"

    def t(ts):
        if intraday:  # show exchange local time
            return int(ts.timestamp() + (ts.utcoffset() or timedelta()).total_seconds())
        return ts.strftime("%Y-%m-%d")

    as_of = saved_date or df.index[-1].strftime("%Y-%m-%d %H:%M %Z" if intraday else "%Y-%m-%d").strip()
    tm = [t(ts) for ts in df.index]
    has_vol = "Volume" in df.columns
    candles = []
    for i, r in enumerate(df.itertuples()):
        vol = 0.0
        if has_vol:
            try:
                v = float(r.Volume)
                if math.isfinite(v) and v > 0:
                    vol = v
            except (TypeError, ValueError, AttributeError):
                vol = 0.0
        candles.append({"time": tm[i], "open": float(r.Open), "high": float(r.High),
                        "low": float(r.Low), "close": float(r.Close), "volume": vol})
    return {"candles": candles, "indicators": compute(df, tm, inds), "source": source, "as_of": as_of}


_CANDLE_CACHE = {}


def get_candles(symbol, period, interval, inds):
    """Cached wrapper around the candle pipeline. TTL (env CANDLE_CACHE_SEC, default 45s)
    keeps a 5-minute scan cadence well inside yfinance rate limits. Failures are not cached."""
    try:
        ttl = max(0.0, float(os.getenv("CANDLE_CACHE_SEC", "45")))
    except (TypeError, ValueError):
        ttl = 45.0
    try:
        key = (symbol, period, interval, tuple(inds))
    except TypeError:
        key = (symbol, period, interval, str(inds))
    now = time.time()
    hit = _CANDLE_CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    res = _get_candles_uncached(symbol, period, interval, inds)
    if res is not None:
        if len(_CANDLE_CACHE) > 64:
            for k in [k for k, v in _CANDLE_CACHE.items() if now - v[0] >= ttl]:
                _CANDLE_CACHE.pop(k, None)
        _CANDLE_CACHE[key] = (now, res)
    return res


# ---------------- daily market news (Google News RSS, no key, no AI credits) ----------------
NEWS_QUERIES = [  # (group, search, how many headlines); international first
    ("Global", '(Wall Street OR "Federal Reserve" OR "crude oil" OR "US inflation" OR "China economy" '
               'OR "global markets" OR tariffs) when:1d', 7),
    ("India", '(Nifty OR Sensex OR RBI OR "Indian rupee" OR FII) when:1d', 3)]
TOPICS = [("Interest rates", ["fed", "federal reserve", "interest rate", "rate cut", "rate hike", "rbi", "central bank"]),
          ("Oil", ["oil", "crude", "opec", "brent"]),
          ("Inflation", ["inflation", "cpi"]),
          ("Geopolitics", ["war", "sanctions", "tension", "tensions", "attack", "conflict", "ceasefire"]),
          ("Trade", ["tariff", "tariffs", "trade deal", "trade war"]),
          ("China", ["china", "beijing", "yuan"]),
          ("Currency", ["dollar", "rupee", "forex"]),
          ("Earnings", ["earnings", "profit", "results"]),
          ("Markets", ["wall street", "stocks", "nasdaq", "dow", "s&p", "nifty", "sensex"])]
_TOPIC_RE = [(name, re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b", re.I)) for name, words in TOPICS]
_news = {"cache": {}}


def topic_of(title):
    for name, rx in _TOPIC_RE:
        if rx.search(title):
            return name
    return "General"


UP_RE = re.compile(r"\b(?:rise|rises|rising|rose|jump|jumps|jumped|surge|surges|surged|climb|climbs|soar|soars|"
                   r"higher|gain|gains|gained|rally|rallies|hike|hikes|hiked|spike|spikes|record high|strengthen|"
                   r"strengthens|firm|firms|lift|lifts|boost|boosts)\b", re.I)
DOWN_RE = re.compile(r"\b(?:fall|falls|fell|falling|drop|drops|dropped|slump|slumps|slide|slides|plunge|plunges|"
                     r"tumble|tumbles|lower|decline|declines|sink|sinks|cut|cuts|crash|selloff|sell-off|ease|eases|"
                     r"cool|cools|cooling|slip|slips|weaken|weakens|retreat|retreats)\b", re.I)
PEACE_RE = re.compile(r"\b(?:ceasefire|peace|truce|talks)\b", re.I)
DEAL_RE = re.compile(r"\b(?:deal|pause|paused|truce|eases|cut|cuts|exemption)\b", re.I)
MARKET_RE = re.compile(r"\b(?:wall street|stocks|shares|nasdaq|dow|s&p|nifty|sensex)\b", re.I)
POLARITY = {"Interest rates": -1, "Oil": -1, "Inflation": -1, "China": 1, "Earnings": 1, "Markets": 1}
WHY = {("Interest rates", 1): "Lower rates make borrowing cheaper and usually support stocks.",
       ("Interest rates", -1): "Higher rates raise borrowing costs and usually weigh on stocks.",
       ("Oil", 1): "Cheaper crude lowers India's import bill and eases inflation.",
       ("Oil", -1): "Costlier crude raises India's import bill and can pressure the rupee.",
       ("Inflation", 1): "Cooling inflation raises hopes of rate cuts.",
       ("Inflation", -1): "Hotter inflation can delay rate cuts.",
       ("Geopolitics", 1): "Calmer tensions reduce risk and support markets.",
       ("Geopolitics", -1): "Tension raises uncertainty and often hits markets.",
       ("Trade", 1): "Easing trade friction helps global growth and exporters.",
       ("Trade", -1): "Tariffs hurt trade and can weigh on global stocks.",
       ("China", 1): "Stronger China data supports global demand.",
       ("China", -1): "Weak China data hurts global demand and risk appetite.",
       ("Currency", 1): "A stronger rupee or weaker dollar eases pressure on Indian markets.",
       ("Currency", -1): "A stronger dollar tends to pull money out of emerging markets like India.",
       ("Earnings", 1): "Strong results lift confidence.",
       ("Earnings", -1): "Weak results hurt confidence.",
       ("Markets", 1): "A positive global mood often carries into Indian markets.",
       ("Markets", -1): "A weak global mood can spill over into Indian markets."}


_CURRENCY_RE = re.compile(r"\b(rupee|dollar|dxy)\b", re.I)


def direction(title, start=0):
    """+1 / -1 for the first up / down word at or after `start` (else anywhere in the title), or 0."""
    for s in (start, 0):
        up, dn = UP_RE.search(title, s), DOWN_RE.search(title, s)
        if up or dn:
            return 1 if up and (not dn or up.start() < dn.start()) else -1
    return 0


def effect_of(title, topic):
    """Rule-based guess of the likely market bias from the headline words. Not a forecast."""
    unclear = {"effect": "Unclear", "move": "No clear bias", "why": "No clear direction in the headline."}
    market, cur = MARKET_RE.search(title), _CURRENCY_RE.search(title)
    if market:  # the headline describes a market move itself
        use, d, pol = "Markets", direction(title, market.end()), 1
    elif cur:  # rupee up is good for India, dollar up is not
        use, d, pol = "Currency", direction(title, cur.end()), (1 if cur.group(1).lower() == "rupee" else -1)
    elif topic in POLARITY:
        use, d, pol = topic, direction(title), POLARITY[topic]
    elif topic == "Geopolitics":
        use, d, pol = topic, 1, (1 if PEACE_RE.search(title) else -1)
    elif topic == "Trade":
        use, d, pol = topic, 1, (1 if DEAL_RE.search(title) else -1)
    else:
        return unclear
    if d == 0:
        return unclear
    sign = d * pol
    return {"effect": "Positive" if sign > 0 else "Negative",
            "move": "Mild upward bias" if sign > 0 else "Mild downward bias", "why": WHY[(use, sign)]}


_NEWS_MARKET = re.compile(r"\b(?:NSE|Nifty|Sensex|RBI|SEBI|FIIs?|DIIs?|CPI|INR|crude(?:\s+oil)?|Federal Reserve|(?:US|U\.S\.)\s+Fed|Fed\s+(?:rates?|policy|chair|meeting|cuts?|hikes?|holds?|signals?)|rate (?:cuts?|hikes?) by (?:the )?Fed|(?:the )?Fed[’']s)\b", re.I)


def market_news_headline(title):
    return bool(_NEWS_MARKET.search(title))


def parse_news(xml_bytes, group, limit):
    """Headlines from one Google News RSS reply, newest first."""
    out, seen = [], set()
    for it in ET.fromstring(xml_bytes).iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        src = (it.findtext("source") or "").strip()
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        if not title or not link.startswith("https://") or title.lower() in seen or not market_news_headline(title):
            continue
        try:
            when = parsedate_to_datetime(it.findtext("pubDate")).astimezone(timezone.utc).isoformat()
        except Exception:
            when = None
        seen.add(title.lower())
        topic = topic_of(title)
        out.append({"group": group, "title": title, "source": src, "link": link, "time": when, "topic": topic,
                    **effect_of(title, topic)})
    out.sort(key=lambda x: x["time"] or "", reverse=True)
    return out[:limit]


def get_news(market=None):
    """About 10 recent headlines (international first), or 8 for one market. Cached for 10 minutes."""
    key = market or ""
    hit = _news["cache"].get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    queries = [("Market", f'"{market}" when:1d', 8)] if market else NEWS_QUERIES
    items = []
    for group, query, limit in queries:
        url = "https://news.google.com/rss/search?q=" + quote(query) + "&hl=en-IN&gl=IN&ceid=IN:en"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            items += parse_news(urllib.request.urlopen(req, timeout=10).read(), group, limit)
        except Exception:
            continue
    if not items:
        return {"items": [], "updated": datetime.now(timezone.utc).isoformat()}
    data = {"items": items, "updated": datetime.now(timezone.utc).isoformat()}
    _news["cache"][key] = (time.time(), data)
    return data


# ---------------- backtest on REAL NSE prices (daily F&O "bhavcopy" files) ----------------
BHAV_URL = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d}_F_0000.csv.zip"
BHAV_CACHE = pathlib.Path(os.getenv("BHAV_CACHE", ".cache/bhav"))
_BHAV_COLS = {"TckrSymb", "XpryDt", "StrkPric", "OptnTp", "ClsPric", "UndrlygPric", "TtlTradgVol", "NewBrdLotQty", "OpnIntrst", "ChngInOpnIntrst"}
BHAV_NAMES = ["NIFTY", "BANKNIFTY", "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "SBIN", "AXISBANK", "KOTAKBANK",
              "ITC", "LT", "BHARTIARTL", "BAJFINANCE", "MARUTI", "TATASTEEL", "HINDUNILVR"]  # saved together from one download


def bhav_day(day, name, timeout=40, require_oi=False):
    """Real option rows of one symbol from NSE's F&O bhavcopy for `day`. Saved on disk. None = file not available."""
    BHAV_CACHE.mkdir(parents=True, exist_ok=True)
    f = BHAV_CACHE / f"{day:%Y%m%d}_{name}.csv"
    if f.exists():
        cached = pd.read_csv(f, parse_dates=["XpryDt"])
        if not require_oi or {"OpnIntrst", "ChngInOpnIntrst"}.issubset(cached.columns):
            return cached
    try:
        req = urllib.request.Request(BHAV_URL.format(d=f"{day:%Y%m%d}"), headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=timeout).read()
        df = pd.read_csv(io.BytesIO(raw), compression="zip", usecols=lambda c: c.strip() in _BHAV_COLS)
    except Exception:
        return None
    df.columns = [c.strip() for c in df.columns]
    missing = {"TckrSymb", "XpryDt", "StrkPric", "OptnTp", "ClsPric"} - set(df.columns)
    if missing:
        raise ValueError(f"NSE changed the bhavcopy file layout (missing columns {sorted(missing)}).")
    df["TckrSymb"] = df["TckrSymb"].astype(str).str.strip()
    df = df[df["OptnTp"].isin(["CE", "PE"])].copy()
    df["XpryDt"] = pd.to_datetime(df["XpryDt"])
    for col in ("StrkPric", "ClsPric", "UndrlygPric", "TtlTradgVol", "NewBrdLotQty", "OpnIntrst", "ChngInOpnIntrst"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    for n in set(BHAV_NAMES) | {name}:  # the file holds every symbol, so save all the ones this app uses
        df[df["TckrSymb"] == n].to_csv(BHAV_CACHE / f"{day:%Y%m%d}_{n}.csv", index=False)
    return df[df["TckrSymb"] == name]



def archived_oi_snapshot(symbol, expiry):
    """Use the newest published NSE closing OI for the exact expiry; never model OI."""
    sym = symbol.upper()
    name = NSE_INDEX.get(sym) or (sym[:-3] if sym.endswith(".NS") else None)
    if not name:
        return None
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    start = now.date() - timedelta(days=int((now.hour, now.minute) < (15, 30)))
    for offset in range(5):
        day = start - timedelta(days=offset)
        if day.weekday() >= 5 or day > expiry:
            continue
        try:
            frame = bhav_day(day, name, timeout=3, require_oi=True)
            if frame is None or not {"OpnIntrst", "ChngInOpnIntrst"}.issubset(frame.columns):
                continue
            rows = frame.loc[frame.XpryDt.dt.date.eq(expiry)].dropna(subset=["StrkPric"])
            if rows.empty or rows.OpnIntrst.isna().any() or rows.OpnIntrst.lt(0).any():
                continue
            ce, pe = (rows.loc[rows.OptnTp.eq(t)] for t in ("CE", "PE"))
            calls = ce.groupby("StrkPric").OpnIntrst.sum().to_dict()
            puts = pe.groupby("StrkPric").OpnIntrst.sum().to_dict()
            c, p = sum(calls.values()), sum(puts.values())
            if c <= 0 or p <= 0:
                continue
            strikes = sorted(calls.keys() | puts.keys())
            def pain(s):
                return sum(v * max(s-k, 0) for k,v in calls.items()) + sum(v * max(k-s, 0) for k,v in puts.items())
            def change(side):
                v = side.ChngInOpnIntrst
                return int(v.sum()) if v.notna().all() else None
            closing = {}
            for side, frame_side in (("ce", ce), ("pe", pe)):
                for strike, group in frame_side.groupby("StrkPric"):
                    row = closing.setdefault(float(strike), {"strike": float(strike)})
                    row[side + "_oi"] = int(group.OpnIntrst.sum())
                    row[side + "_oich"] = change(group)
                    if len(group) == 1:
                        close = _num(group.ClsPric.iloc[0])
                        if close is not None and math.isfinite(close) and close > 0:
                            row[side] = close
            return {"pcr": round(p/c, 2), "max_pain": min(strikes, key=pain),
                    "call_wall": max(calls, key=calls.get), "put_wall": max(puts, key=puts.get),
                    "total_ce_oi": int(c), "total_pe_oi": int(p),
                    "ce_oich": change(ce), "pe_oich": change(pe), "closing_rows": list(closing.values())}, day.isoformat()
        except (ValueError, OSError, KeyError, AttributeError):
            continue
    return None

def backtest_position_sizes(cash, cap, cost, target):
    def affordable(value):
        return min(target, max(0, math.floor(value / cost + 1e-10)))
    baseline = affordable(cash[0])
    filtered = affordable(min(cash[1], cap))
    base_reason = "Insufficient cash for one lot" if not baseline else "Reduced: available cash" if baseline < target else "Target filled"
    filter_reason = (("Insufficient cash for one lot" if cash[1] <= cap else "Risk budget below one lot") if not filtered else
                     ("Reduced: available cash" if cash[1] <= cap else "Reduced: risk budget") if filtered < target else "Target filled")
    return baseline, filtered, base_reason, filter_reason


def archived_option_close(frame, expiry, strike, side):
    if "TtlTradgVol" not in frame:
        return None
    rows = frame[(frame["XpryDt"].dt.date == expiry) & (frame["StrkPric"] == strike)
                 & (frame["OptnTp"] == side) & (frame["TtlTradgVol"] > 0) & (frame["ClsPric"] > 0)]
    return float(rows.iloc[0]["ClsPric"]) if not rows.empty else None


def bull_put_legs(frame, reference, dist=.03, width=2, put_wall=None):
    strikes = sorted(frame.loc[frame.OptnTp.eq("PE"), "StrkPric"].dropna().unique())
    ceiling = min(reference * (1-dist), put_wall) if put_wall is not None else reference * (1-dist)
    eligible = [j for j, k in enumerate(strikes) if k <= ceiling]
    if not eligible or eligible[-1] < width:
        return None
    j = eligible[-1]
    return float(strikes[j]), float(strikes[j-width])


def spread_prior_oi(frame, expiry):
    if frame is None or "OpnIntrst" not in frame:
        return None, None
    rows = frame[frame.XpryDt.dt.date.eq(expiry)]
    calls, puts = (rows.loc[rows.OptnTp.eq(side)].groupby("StrkPric").OpnIntrst.sum(min_count=1)
                   for side in ("CE", "PE"))
    if calls.empty or puts.empty or calls.isna().any() or puts.isna().any() or min(calls.sum(), puts.sum()) <= 0:
        return None, None
    return puts.sum() / calls.sum(), float(puts.idxmax())


def spread_managed_exit(frames, sessions, expiry, short, long, credit):
    """Observe completed closes; book at the next session with both verified marks."""
    trigger = None
    for day in sessions:
        frame = frames.get(day)
        if frame is None or frame.empty:
            continue
        s = archived_option_close(frame, expiry, short, "PE")
        l = archived_option_close(frame, expiry, long, "PE")
        if s is None or l is None or not 0 <= s-l <= short-long:
            continue
        debit = s-l
        if trigger:
            return day, s, l, trigger
        if debit <= .5 * credit:
            trigger = "50% credit capture trigger"
        elif debit >= 1.5 * credit:
            trigger = "1.5× credit stop trigger"
    return None


def spread_accounting(short_strike, long_strike, short_px, long_px, expiry_spot, lot, cost_rate):
    width = short_strike - long_strike
    credit = short_px - long_px
    if not 0 < credit < width:
        raise ValueError("spread credit was not positive and below the strike width")
    short_intrinsic = max(short_strike-expiry_spot, 0)
    long_intrinsic = max(long_strike-expiry_spot, 0)
    liability = short_intrinsic - long_intrinsic
    entry_fee = cost_rate * (short_px + long_px)
    # Apply modeled costs to both legs. Net intrinsic width stays bounded;
    # reserve worst-case settlement fees using a zero underlying price.
    exit_fee = cost_rate * (short_intrinsic + long_intrinsic)
    reserve = (width - credit + entry_fee + cost_rate * (short_strike + long_strike)) * lot
    pnl = (credit - liability - entry_fee - exit_fee) * lot
    return reserve, reserve + pnl, liability


def realized_drawdown(rows, capital, side):
    exits = {}
    for r in rows:
        if r["lots_" + side]:
            exits[r["exit_iso"]] = exits.get(r["exit_iso"], 0) + r["pnl_" + side]
    equity = peak = capital
    drawdown = 0.
    for day in sorted(exits):
        equity += exits[day]
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak-equity)/peak)
    return drawdown if exits else None


def completed_trend_side(close):
    """Use only completed daily closes: 3-session momentum confirmed by SMA20."""
    if len(close) < 20:
        return None
    last, reference, sma = close.iloc[-1], close.iloc[-4], close.iloc[-20:].mean()
    if last > reference and last > sma:
        return "CE"
    if last < reference and last < sma:
        return "PE"
    return None


def real_backtest(symbol, capital, cap, fixed_lots, trades=10, min_days=21, span=504, strategy="baseline", cost_bps=25, exit_rule="expiry", spread_width=2, sizing_only=False):
    """Same trades with a fixed number of lots (no filter) and with the risk filter. Every price is a real NSE price:
    entry = that option's real closing price, exit = real cash settlement (underlying's close on expiry day),
    lot size = the real lot size of that day."""
    sym = symbol.upper()
    spread = strategy == "credit_spread"
    if spread and (sym not in NSE_INDEX or exit_rule not in {"expiry", "managed"}):
        return {"error": "Bull put spread requires an NSE index and expiry or managed exit."}
    name = NSE_INDEX.get(sym) or (sym[:-3] if sym.endswith(".NS") else None)
    if not name:
        return {"error": "Real option prices are available for NSE markets only (Nifty, Bank Nifty and NSE stocks). Sensex needs BSE data."}
    try:
        history = yf.Ticker(symbol).history(period="5y", timeout=10).dropna(subset=["Open", "High", "Low", "Close"])
        history = history[~history.index.duplicated(keep="last")].sort_index()
        c = history.Close
    except Exception:
        return {"error": "Could not read past prices. Try again in a minute."}
    days = [ts.date() for ts in c.index]
    vix = None
    if spread:
        try:
            v = yf.Ticker("^INDIAVIX").history(period="5y", timeout=10)["Close"]
            v.index = [t.date() for t in v.index]
            # No forward-fill: stale volatility cannot qualify a date for the filtered arm.
            vix = v[~v.index.duplicated(keep="last")].reindex(days).where(lambda x: x.gt(0) & np.isfinite(x))
        except Exception:
            pass
    pool = [i for i, d in enumerate(days) if i >= 200 and d <= market_today() - timedelta(days=45)][-(1260 if spread else span):]
    pool = pool[int(len(pool) * .70):]  # fixed recent evaluation window for both strategies
    if len(pool) < trades:
        return {"error": "Not enough past data for this market."}
    picks = sorted({pool[int(round(x))] for x in np.linspace(0, len(pool) - 1, trades)})

    skipped, plan, signals = [], [], {}
    no_signal = []
    for i in picks:
        if spread:
            direction = "PE"
        elif strategy == "baseline":
            direction = "CE" if c.iloc[i-1] > c.iloc[i-50:i].mean() else "PE"
        elif strategy == "trend":
            direction = completed_trend_side(c.iloc[:i])
        else:
            direction = backtest_technical_side(history.iloc[:i])
        if direction:
            signals[i] = direction
        else:
            no_signal.append(days[i].strftime("%d %b %Y"))

    def skip(d, why):
        skipped.append({"date": d.strftime("%d %b %Y"), "why": why})
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            entry = dict(zip(signals, ex.map(lambda i: bhav_day(days[i], name), signals)))
            for i in signals:
                df = entry[i]
                if df is None or df.empty:
                    skip(days[i], "NSE file for this day could not be downloaded")
                    continue
                exps = sorted({e.date() for e in df["XpryDt"]})
                e = next((x for x in exps if (25 <= (x-days[i]).days <= 30 if spread else (x-days[i]).days >= min_days)), None)
                if e is None:
                    skip(days[i], "no listed expiry 25–30 days away" if spread else f"no expiry at least {min_days} days away")
                    continue
                exit_day = days[i+5] if exit_rule == "5d" else e
                if exit_day > e:
                    skip(days[i], "scheduled exit is after expiry")
                    continue
                plan.append((i, e, exit_day))
            exit_days = sorted({day for _, _, day in plan})
            exitf = dict(zip(exit_days, ex.map(lambda d: bhav_day(d, name), exit_days)))
            prior = {}
            managed = {}
            if spread:
                prior_days = sorted({days[i-1] for i, _, _ in plan})
                prior = dict(zip(prior_days, ex.map(lambda d: bhav_day(d, name, timeout=8, require_oi=True), prior_days)))
                if exit_rule == "managed":
                    managed_days = sorted({d for i, e, _ in plan for d in days[i+1:] if d < e})
                    managed = dict(zip(managed_days, ex.map(lambda d: bhav_day(d, name, timeout=8), managed_days)))
    except ValueError as e:
        return {"error": str(e)}

    rows = []
    cash = [capital, capital]
    risk_fraction = cap / capital
    fixed_lots = fixed_lots or 4
    pending = []
    for i, e, exit_day in plan:
        d0, df, dx = days[i], entry[i], exitf.get(exit_day)
        if not spread and (dx is None or dx.empty):
            skip(d0, "NSE archive unavailable for the scheduled exit")
            continue
        sub = df[df["XpryDt"].dt.date == e]
        signal_close = float(c.iloc[i - 1])
        cp = signals[i]
        side = sub[(sub["OptnTp"] == cp) & sub["StrkPric"].notna()]
        if side.empty:
            skip(d0, "no listed contract for the selected side and expiry")
            continue
        long_strike = None
        gates = []
        pcr = None
        entry_vix = None
        dist = None
        exit_reason = "Scheduled exit"
        if spread:
            ema20 = float(c.iloc[:i].ewm(span=20, adjust=False).mean().iloc[-1])
            ema50 = float(c.iloc[:i].ewm(span=50, adjust=False).mean().iloc[-1])
            if signal_close <= c.iloc[i-50:i].mean():
                gates.append("prior close not above SMA50")
            if signal_close <= ema20 or ema20 <= ema50:
                gates.append("short-term trend (EMA20 > EMA50) not bullish")
            if vix is None or pd.isna(vix.iloc[i-1]):
                gates.append("prior India VIX unavailable")
            else:
                entry_vix = float(vix.iloc[i-1])
                lookback = vix.iloc[max(0, i-253):i-1].dropna()
                if len(lookback) < 60:
                    gates.append("insufficient India VIX history")
                elif entry_vix < lookback.quantile(.30):
                    gates.append("India VIX below trailing 30th percentile")
            pcr, put_wall = spread_prior_oi(prior.get(days[i-1]), e)
            if pcr is None:
                gates.append("prior expiry OI unavailable")
            elif pcr < .70:
                gates.append("prior expiry PCR below 0.70")
            dist = .03 if entry_vix is None else min(max(1.0 * entry_vix/100 * math.sqrt((e-d0).days/365), .025), .06)
            legs = bull_put_legs(side, signal_close, dist, spread_width, put_wall)
            if not legs:
                skip(d0, "not enough listed put strikes for both legs")
                continue
            k, long_strike = legs
            short_row = side.loc[side.StrkPric.eq(k)].iloc[0]
            long_row = side.loc[side.StrkPric.eq(long_strike)].iloc[0]
            if not (short_row.get("NewBrdLotQty", 0) > 0 and short_row.get("NewBrdLotQty") == long_row.get("NewBrdLotQty")):
                skip(d0, "spread legs have missing or different lot sizes")
                continue
            short_px = archived_option_close(side, e, k, "PE")
            long_px = archived_option_close(side, e, long_strike, "PE")
            if short_px is None or long_px is None:
                skip(d0, "one or both exact legs had no traded closing price")
                continue
            buy_px, lot = short_px-long_px, int(short_row["NewBrdLotQty"])
        else:
            row = side.iloc[(side["StrkPric"] - signal_close).abs().argsort()[:1]].iloc[0]
            if not (row["ClsPric"] > 0 and row.get("TtlTradgVol", 0) > 0):
                skip(d0, "preselected strike had no verified traded closing price")
                continue
            lot = row.get("NewBrdLotQty")
            if lot is None or pd.isna(lot) or lot <= 0:
                skip(d0, "lot size missing in the NSE file")
                continue
            k, buy_px, lot = float(row["StrkPric"]), float(row["ClsPric"]), int(lot)
        early = spread_managed_exit(managed, (d for d in days[i+1:] if d < e), e, k, long_strike, buy_px) if spread and exit_rule == "managed" else None
        if early:
            exit_day, early_short, early_long, exit_reason = early
        elif spread:
            exit_reason = "Expiry settlement"
        if early:
            pass
        elif exit_rule == "5d":
            sell_px = archived_option_close(dx, e, k, cp)
            if sell_px is None:
                skip(d0, "no traded close for the exact contract on the scheduled fifth session")
                continue
        else:
            if dx is None or dx.empty:
                skip(d0, "NSE archive unavailable for expiry settlement")
                continue
            if "UndrlygPric" in dx.columns and dx["UndrlygPric"].notna().any():
                s1 = float(dx["UndrlygPric"].median())
            else:
                on_day = c[[d == e for d in days]]
                if on_day.empty:
                    skip(d0, "underlying price on expiry day missing")
                    continue
                s1 = float(on_day.iloc[0])
            sell_px = max(s1 - k, 0) if cp == "CE" else max(k - s1, 0)  # cash settlement at expiry
        cost_rate = cost_bps / 10_000
        if spread:
            try:
                cost_lot, proceeds_lot, sell_px = spread_accounting(k, long_strike, short_px, long_px, 0 if early else s1, lot, cost_rate)
                if early:
                    sell_px = early_short - early_long
                    pnl = (buy_px - sell_px - cost_rate * (short_px + long_px + early_short + early_long)) * lot
                    proceeds_lot = cost_lot + pnl
            except ValueError as exc:
                skip(d0, str(exc))
                continue
        else:
            proceeds_lot = sell_px * lot * (1 - cost_rate)
            cost_lot = buy_px * lot * (1 + cost_rate)
        if spread:
            short_exit, long_exit = (early_short, early_long) if early else (max(k-s1, 0), max(long_strike-s1, 0))
            gross = ((short_px-short_exit)+(long_exit-long_px))*lot
        else:
            short_exit, long_exit = None, sell_px
            gross = (sell_px-buy_px)*lot
        per_lot = proceeds_lot - cost_lot
        # Release proceeds only after settlement day, not before that day’s fill.
        for expiry_day, base_proceeds, capped_proceeds, _, _ in pending:
            if expiry_day < d0:
                cash[0] += base_proceeds
                cash[1] += capped_proceeds
        pending = [position for position in pending if position[0] >= d0]
        open_cost = [sum(p[k] for p in pending) for k in (3, 4)]
        budgets = [max(0., (cash[k] + open_cost[k]) * risk_fraction) for k in (0, 1)]
        no_filter, with_lots, reason_without, reason_with = backtest_position_sizes(cash, budgets[1], cost_lot, fixed_lots)
        if gates and not sizing_only:
            with_lots, reason_with = 0, "Entry gate: " + "; ".join(gates)
        cost_without, cost_with = no_filter * cost_lot, with_lots * cost_lot
        cash[0] -= cost_without
        cash[1] -= cost_with
        pending.append((exit_day, proceeds_lot * no_filter, proceeds_lot * with_lots, cost_without, cost_with))
        rows.append({"date": d0.strftime("%d %b %Y"), "expiry": e.strftime("%d %b %Y"), "exit_date": exit_day.strftime("%d %b %Y"), "exit_iso": exit_day.isoformat(), "cp": cp, "strike": k,
                     "long_strike": long_strike, "short_premium": short_px if spread else None, "long_premium": long_px if spread else None,
                     "lot_size": lot, "buy_px": round(buy_px, 2), "sell_px": round(sell_px, 2),
                     "cash_without": round(cash[0], 2), "cash_with": round(cash[1], 2),
                     "reason_without": reason_without, "reason_with": reason_with,
                     "exit_reason": exit_reason, "short_exit_px": short_exit, "long_exit_px": long_exit,
                     "gross_per_lot": round(gross, 4), "modeled_cost_per_lot": round(gross-per_lot, 4), "entry_gate": gates, "prior_pcr": pcr, "prior_vix": entry_vix, "strike_distance": dist,
                     "risk_budget_with": round(budgets[1], 2), "risk_per_lot": round(cost_lot, 2),
                     "over_without": cost_without - budgets[0] > 1e-8, "over_with": cost_with - budgets[1] > 1e-8,
                     "lots_without": no_filter, "cost_without": round(cost_lot * no_filter), "pnl_without": round(per_lot * no_filter, 2),
                     "lots_with": with_lots, "cost_with": round(cost_lot * with_lots),
                     "pnl_with": round(per_lot * with_lots, 2)})
    def pair(f):
        return [f("without"), f("with")]
    n = len(rows)

    def stats(s):  # how often it wins, and how big the wins and losses are
        p = [r["pnl_" + s] for r in rows if r["lots_" + s] > 0]
        w, lo = [x for x in p if x > 0], [x for x in p if x < 0]
        return {"executed": len(p), "wins": len(w), "losses": len(lo), "flat": len(p) - len(w) - len(lo),
                "win_rate": len(w) / len(p) if p else None, "avg_win": round(sum(w) / len(w)) if w else 0,
                "avg_loss": round(sum(lo) / len(lo)) if lo else 0,
                "expectancy": sum(p)/len(p) if p else None, "profit_factor": sum(w)/-sum(lo) if lo else None,
                "realized_drawdown": realized_drawdown(rows, capital, s)}
    summary = {
        "total_pnl": pair(lambda s: sum(r["pnl_" + s] for r in rows)),
        "worst_trade": pair(lambda s: min((r["pnl_" + s] for r in rows if r["lots_" + s]), default=None)),
        "above_limit": pair(lambda s: sum(1 for r in rows if r["over_" + s])),
        "avg_at_risk": pair(lambda s: round(sum(r["cost_" + s] for r in rows) / count) if (count := sum(r["lots_" + s] > 0 for r in rows)) else None),
        "gate_skips": sum(bool(r["entry_gate"]) for r in rows),
        "skipped_without": sum(1 for r in rows if r["lots_without"] == 0),
        "skipped": sum(1 for r in rows if r["lots_with"] == 0), "stats": pair(stats), "n": n}
    return {"symbol": symbol, "capital": capital, "cap": round(cap), "fixed_lots": fixed_lots, "requested": trades, "risk_pct": round(100 * risk_fraction, 2), "rows": rows,
            "summary": summary, "skipped": skipped, "no_signal": no_signal, "strategy": strategy,
            "candidate_dates": [days[i].isoformat() for i in picks],
            "note": (f"Evaluation window {days[pool[0]]:%d %b %Y}–{days[pool[-1]]:%d %b %Y}; evenly spaced candidate dates, no replacements. " +
                     (f"Spread: prior India VIX sets 2–6% strike distance (3% fallback); short put at or below the prior OI wall when available; long put {spread_width} listed strikes lower. Filter requires prior close above SMA50, EMA20 > EMA50, India VIX at or above its trailing 30th percentile, and prior expiry PCR ≥0.70. These are experimental gates, not price predictions. Risk reserve includes conservative modeled fees, not broker margin. " if spread else f"Rule: {'prior close vs SMA50' if strategy == 'baseline' else 'prior close vs SMA20 and three-session momentum must agree; otherwise no trade' if strategy == 'trend' else 'prior completed EMA alignment, ADX ≥25, and a confirmed breakout retest in the same direction'}. ") +
                     f"Entry uses NSE Bhavcopy closes; exit uses {'next verified two-leg close after a 50% credit or 1.5× debit trigger, else expiry settlement' if exit_rule == 'managed' else 'its traded NSE close five sessions after entry' if exit_rule == '5d' else 'intrinsic value at expiry'}. "
                     f"P&L includes a configurable {cost_bps:g} bps on each leg’s entry premium and exit value; this is a cost proxy, not itemized brokerage, STT or taxes. "
                     "Close fills, full lot execution, and expiry settlement are simulated. Stock delivery obligations are not modeled. "
                     "Historical results are not a forward guarantee.")}


def evaluate_next_session(close):
    """Fixed rule, evaluated on the final 30% in chronological order.

    Black–Scholes/GBM supplies a volatility range, not direction. The direction
    rule is a separate momentum hypothesis. No option profitability is inferred.
    """
    close = pd.to_numeric(close, errors="coerce").sort_index()
    close = close[~close.index.duplicated(keep="last")]
    close = close[(close > 0) & np.isfinite(close)]
    if len(close) < 250:
        return {"error": "At least 250 completed daily closes are required."}
    log_close = np.log(close)
    daily_vol = log_close.diff().rolling(20).std()
    momentum = log_close.diff(5)
    score = momentum / (daily_vol * math.sqrt(5)).replace(0, np.nan)
    signal = pd.Series(np.select([score >= 0.5, score <= -0.5], [1, -1], default=0), index=close.index)
    actual = np.sign(close.shift(-1) - close)
    start = int(len(close) * 0.7)
    pred, truth = signal.iloc[start:-1], actual.iloc[start:-1]
    active = pred != 0
    n = int(active.sum())
    hits = int((pred[active] == truth[active]).sum())
    rate = hits / n if n else None
    # Descriptive Wilson interval; serial dependence can make it optimistic.
    low = ((rate + 1.96**2 / (2*n) - 1.96 * math.sqrt(rate*(1-rate)/n + 1.96**2/(4*n*n))) / (1 + 1.96**2/n)) if n else None
    up_baseline = float((truth[active] == 1).mean()) if n else None
    vol = float(daily_vol.iloc[-1])
    spot = float(close.iloc[-1])
    drift = RISK_FREE / 252 - vol**2 / 2
    return {"as_of": str(close.index[-1])[:10], "close": spot,
            "direction": {1: "Up", -1: "Down", 0: "No signal"}[int(signal.iloc[-1])],
            "range": [round(spot * math.exp(drift - vol), 2), round(spot * math.exp(drift + vol), 2)],
            "hits": hits, "signals": n, "sessions": len(truth), "accuracy": rate,
            "wilson_lower": low, "always_up": up_baseline,
            "test_start": str(pred.index[0])[:10], "test_end": str(truth.index[-1])[:10],
            "target": 0.8, "target_supported": bool(n >= 100 and low >= 0.8 and rate > up_baseline)}


def next_session(symbol):
    try:
        history = yf.Ticker(symbol).history(period="5y", interval="1d", timeout=8)
        close = history["Close"]
        # Exclude today's bar even after the close: the upstream daily bar may not be final.
        close = close[[t.date() < market_today() for t in close.index]]
        return evaluate_next_session(close)
    except Exception:
        return {"error": "Completed daily history is unavailable. Try again later."}


def _depth_snapshot(buy, sell, stamp, source, bid=None, ask=None):
    try:
        bq, sq = float(buy), float(sell)
        if not all(math.isfinite(q) and q >= 0 and q.is_integer() for q in (bq, sq)):
            return None
        ist = ZoneInfo("Asia/Kolkata")
        try:
            observed = datetime.fromisoformat(str(stamp))
        except ValueError:
            observed = datetime.strptime(str(stamp), "%d-%b-%Y %H:%M:%S")
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=ist)
        age = (datetime.now(timezone.utc) - observed).total_seconds()
        return {"bq": int(bq), "sq": int(sq), "as_of": observed.astimezone(ist).isoformat(),
                "source": source, "stale": not (-10 <= age <= 120), "liquidity": liquidity(bid, ask)}
    except (ValueError, TypeError, OverflowError):
        return None


_UPSTOX_INDEX = {"^NSEI": "NSE_INDEX|Nifty 50", "^NSEBANK": "NSE_INDEX|Nifty Bank",
                 "^BSESN": "BSE_INDEX|SENSEX"}


def _upstox_json(path, params, token):
    from urllib.parse import urlencode
    req = urllib.request.Request("https://api.upstox.com" + path + "?" + urlencode(params),
                                 headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as response:
        import json
        return json.load(response).get("data")


def contract_depth(symbol, expiry, strike, side, archive=False):
    """Real aggregate bid/ask quantities only; never substitute a nearby contract."""
    name, kind = ((NSE_INDEX[symbol], "indices") if symbol in NSE_INDEX else
                  (symbol[:-3], "equities") if symbol.endswith(".NS") else (None, None))
    stale = None
    quote = None
    if name:
        raw = nse_raw(name, kind) or {}
        records = raw.get("records", {})
        label = expiry.strftime("%d-%b-%Y").upper()
        for row in records.get("data", []):
            if row.get("strikePrice") == strike and str(row.get("expiryDate")).upper() == label:
                leg = row.get(side) or {}
                quote = premium_quote(leg.get("lastPrice"), records.get("timestamp"), "NSE")
                snap = _depth_snapshot(leg.get("totalBuyQuantity"), leg.get("totalSellQuantity"),
                                       records.get("timestamp"), "NSE", leg.get("bidprice"), leg.get("askPrice"))
                if snap and not snap["stale"] and snap["bq"] + snap["sq"] > 0:
                    return {**snap, "premium_quote": quote}
                stale = snap
                break
    token = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
    if token and symbol in _UPSTOX_INDEX:
        try:
            contracts = _upstox_json("/v2/option/contract", {"instrument_key": _UPSTOX_INDEX[symbol],
                                     "expiry_date": expiry.isoformat()}, token) or []
            key = next((c["instrument_key"] for c in contracts if c.get("expiry") == expiry.isoformat()
                        and c.get("strike_price") == strike and c.get("instrument_type") == side), None)
            if key:
                quotes = _upstox_json("/v3/market-quote/quotes", {"instrument_key": key}, token) or {}
                for item in quotes.values():
                    if item.get("instrument_token") == key:
                        broker_quote = premium_quote(item.get("last_price"), item.get("timestamp"), "Upstox")
                        if broker_quote and (not quote or broker_quote["as_of"] >= quote["as_of"]):
                            quote = broker_quote
                        snap = _depth_snapshot(item.get("total_buy_quantity"), item.get("total_sell_quantity"),
                                               item.get("timestamp"), "Upstox", *_upstox_best_prices(item))
                        if snap and not snap["stale"] and snap["bq"] + snap["sq"] > 0:
                            return {**snap, "premium_quote": quote}
                        stale = stale or snap
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
    if not quote and name and archive:
        quote = archive_premium(name, expiry, strike, side)
    if stale or quote:
        return {**(stale or {}), "premium_quote": quote}
    return {"error": "Real order-book data is unavailable for this exact contract."}


def premium_quote(value, stamp, source, lot_size=None):
    price = _num(value)
    if not price or not math.isfinite(price) or price <= 0:
        return None
    snapshot = _depth_snapshot(0, 0, stamp, source)
    if not snapshot:
        return None
    return {"price": price, "source": source, "as_of": snapshot["as_of"],
            "stale": snapshot["stale"], "lot_size": lot_size}


def archive_premium(name, expiry, strike, side):
    today = market_today()
    days = [today - timedelta(days=i) for i in range(5)]
    days = [d for d in days if d.weekday() < 5 and d <= expiry][:3]
    def lookup(day):
        try:
            df = bhav_day(day, name, timeout=5)
            if df is None or "TtlTradgVol" not in df:
                return None
            rows = df[(df["XpryDt"].dt.date == expiry) & (df["StrkPric"] == strike) &
                      (df["OptnTp"] == side) & (df["TtlTradgVol"] > 0)]
            if rows.empty:
                return None
            row = rows.iloc[0]
            lot = _num(row.get("NewBrdLotQty"))
            stamp = f"{day:%Y-%m-%d}T15:30:00+05:30"
            return premium_quote(row["ClsPric"], stamp, "NSE F&O Bhavcopy close",
                                 int(lot) if lot and math.isfinite(lot) and lot > 0 else None)
        except (OSError, ValueError, KeyError):
            return None
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        return next((q for q in pool.map(lookup, days) if q), None)


def liquidity(bid, ask, max_spread_pct=3.0):
    try:
        bid, ask = float(bid), float(ask)
        if not all(math.isfinite(v) for v in (bid, ask)) or not (0 < bid <= ask):
            raise ValueError()
    except (ValueError, TypeError):
        return {"status": "unavailable"}
    mid = bid + (ask - bid) / 2
    pct = 100 * ((ask - bid) / mid)
    return {"status": "pass" if pct <= max_spread_pct else "wide", "bid": bid,
            "ask": ask, "spread_pct": round(pct, 3), "limit_pct": max_spread_pct}


def _upstox_best_prices(item):
    depth = item.get("depth") or {}
    def prices(side):
        return [p for x in (depth.get(side) or []) if (p := _num(x.get("price"))) and p > 0]
    return max(prices("buy"), default=None), min(prices("sell"), default=None)


_CONTEXT_CACHE = {}


def _nse_context_call(path, tool, arguments, fields):
    cached = _CONTEXT_CACHE.get(tool)
    if cached and time.monotonic() - cached[0] < 120:
        return cached[1]
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments}}
    req = urllib.request.Request(f"https://mcp.nseindia.in/{path}/mcp", json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          "Accept": "application/json, text/event-stream"})
    try:
        with urllib.request.urlopen(req, timeout=6) as response:
            result = json.loads(response.read(200_000))["result"]
        if result.get("isError"):
            return None
        payload = result.get("structuredContent") or json.loads(result["content"][0]["text"])
        data = fields(payload)
        _CONTEXT_CACHE[tool] = (time.monotonic(), data)
        return data
    except (OSError, ValueError, TypeError, IndexError, KeyError):
        return None


def market_context():
    def eod(p):
        return {"date": date.fromisoformat(p["date"]).isoformat(), "advances": int(p["advances"]),
                "declines": int(p["declines"]), "unchanged": int(p["unchanged"])}

    def delayed(p):
        ts = datetime.strptime(p["nseTimestamp"], "%d-%b-%Y %H:%M:%S").replace(tzinfo=ZoneInfo("Asia/Kolkata"))
        b = p["benchmark"]
        return {"as_of": ts.isoformat(), "final": p.get("final") is True,
                "name": str(b["name"]), "last": float(b["last"]), "change_pct": float(b["percChange"])}

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(_nse_context_call, "bhavcopy/cm", "get_market_breadth", {"date": "today"}, eod)
        b = pool.submit(_nse_context_call, "cmmkt", "cm_get_market_wrap", {}, delayed)
        return {"breadth": a.result(), "snapshot": b.result()}


# ---------------- Technical setup: completed underlying candles only ----------------
def _setup_trend(close):
    if len(close) < 200:
        return "Insufficient history", []
    levels = [float(close.ewm(span=n, adjust=False).mean().iloc[-1]) for n in (20, 50, 200)]
    a, b, c = levels
    bias = "Bullish" if close.iloc[-1] > a > b > c else "Bearish" if close.iloc[-1] < a < b < c else "Mixed"
    return bias, levels


def _setup_pivots(values, high, width=2):
    cmp = np.greater if high else np.less
    return [(i, float(values[i])) for i in range(width, len(values) - width)
            if cmp(values[i], np.r_[values[i-width:i], values[i+1:i+1+width]]).all()]


def _setup_breakout(close, high, low, pivots, atr_value):
    # Each candidate uses pivots confirmed before that candle, not today's swing list.
    # Treat the zone as a band with half-width 0.15 ATR measured before the candidate.
    for i in range(len(close)-1, max(0, len(close)-11)-1, -1):
        if i < 3 or not np.isfinite(atr_value[i-1]) or atr_value[i-1] <= 0:
            continue
        scale = atr_value[i-1]
        for sign, swings in zip((1, -1), pivots):
            known = [v for j, v in swings if j + 2 < i]
            prior_side = [v for v in known if sign * (v - close[i-1]) >= 0]
            if not prior_side:
                continue
            level = min(prior_side) if sign == 1 else max(prior_side)
            edge = level + sign * .15 * scale
            if sign * (close[i] - edge) <= 0:
                continue
            invalid = any(sign * (v - (level - sign * .15 * scale)) < 0 for v in close[i+1:])
            tested = any(sign * (touch - edge) <= 0 and sign * (c - edge) > 0
                         for touch, c in zip((low if sign == 1 else high)[i+1:], close[i+1:]))
            return i, sign, level, ("Failed: closed through the zone" if invalid else
                                    "Retest confirmed" if tested else "Retest pending"), abs(close[i]-edge)/scale
    return None


def _setup_candles(o, h, l, c, a):
    hits = []
    body = abs(c[-1]-o[-1]); spread = h[-1]-l[-1]
    upper = h[-1]-max(o[-1],c[-1]); lower = min(o[-1],c[-1])-l[-1]
    if spread > 0 and 0 < body <= spread * .35:
        if lower >= 2*body and upper <= body:
            hits.append("Hammer shape")
        if upper >= 2*body and lower <= body:
            hits.append("Shooting-star shape")
    if c[-2] > o[-2] and c[-1] < o[-1] and o[-1] >= c[-2] and c[-1] <= o[-2]:
        hits.append("Bearish engulfing")
    if c[-2] < o[-2] and c[-1] > o[-1] and o[-1] <= c[-2] and c[-1] >= o[-2]:
        hits.append("Bullish engulfing")
    if a > 0 and c[-2] > o[-2] and c[-1] < o[-1] and abs(h[-1]-h[-2]) <= .1*a:
        hits.append("Tweezer top")
    first = abs(c[-3]-o[-3]); middle = abs(c[-2]-o[-2]); mid = (o[-3]+c[-3])/2
    if a > 0 and first >= .5*a and middle <= .4*first and body >= .5*first:
        if c[-3] < o[-3] and max(o[-2],c[-2]) <= c[-3] and c[-1] > o[-1] and c[-1] > mid:
            hits.append("Morning star")
        if c[-3] > o[-3] and min(o[-2],c[-2]) >= c[-3] and c[-1] < o[-1] and c[-1] < mid:
            hits.append("Evening star")
    return hits


def _setup_adx(frame):
    close, high, low = frame.Close, frame.High, frame.Low
    up, down = high.diff(), -low.diff()
    plus = up.where((up > down) & (up > 0), 0.).where(up.notna())
    minus = down.where((down > up) & (down > 0), 0.).where(down.notna())

    def wilder(values, n=14):
        valid = values.dropna()
        if len(valid) < n:
            return values * np.nan
        seeded = valid.copy()
        seeded.iloc[:n-1] = np.nan
        seeded.iloc[n-1] = valid.iloc[:n].mean()
        return seeded.ewm(alpha=1/n, adjust=False).mean().reindex(values.index)

    prev = close.shift()
    tr = pd.concat([high-low, (high-prev).abs(), (low-prev).abs()], axis=1).max(axis=1).where(prev.notna())
    tr_smooth = wilder(tr).replace(0, np.nan)
    plus_di, minus_di = 100*wilder(plus)/tr_smooth, 100*wilder(minus)/tr_smooth
    total = plus_di + minus_di
    dx = (100*(plus_di-minus_di).abs()/total.replace(0, np.nan)).mask(total.eq(0), 0.)
    return wilder(dx).iloc[-1], plus_di.iloc[-1], minus_di.iloc[-1]


def setup_momentum_rows(frame):
    close, high, low = frame.Close, frame.High, frame.Low
    macd = close.ewm(span=12, adjust=False, min_periods=12).mean() - close.ewm(span=26, adjust=False, min_periods=26).mean()
    signal = macd.ewm(span=9, adjust=False, min_periods=9).mean()
    hist = (macd - signal).iloc[-1]
    macd_text = "Insufficient history" if not np.isfinite(hist) else (
        f"Line {macd.iloc[-1]:.2f}, signal {signal.iloc[-1]:.2f}, histogram {hist:+.2f} points.")
    adx, plus_di, minus_di = _setup_adx(frame)
    adx_text = "Unavailable: insufficient history or range" if not np.isfinite(adx) else (
        f"{adx:.1f}; +DI {plus_di:.1f}, −DI {minus_di:.1f}. "
        + ("At or above the 25 trend-strength threshold." if adx >= 25 else "Below the 25 trend-strength threshold."))
    low14, high14 = low.rolling(14).min(), high.rolling(14).max()
    k = 100*(close-low14)/(high14-low14).replace(0, np.nan)
    d = k.rolling(3).mean().iloc[-1]
    latest = k.iloc[-1]
    stochastic = "Unavailable: insufficient history or range" if not np.isfinite(d) else (
        f"%K {latest:.1f}, %D {d:.1f}. "
        + ("Near the top of the recent range." if latest >= 80 else "Near the bottom of the recent range." if latest <= 20 else "Between the 20 and 80 reference levels."))
    return [["MACD (12/26/9)", macd_text], ["ADX / directional indicators (14)", adx_text],
            ["Stochastic (14/3)", stochastic]]


def setup_rows(frame, higher, volume_ok, timeframe, higher_name):
    o,h,l,c = (frame[col].to_numpy(dtype=float) for col in ("Open","High","Low","Close"))
    A = atr(frame,14).to_numpy(); a = A[-1]
    bias, emas = _setup_trend(frame.Close)
    higher_bias, _ = _setup_trend(higher.Close)
    highs, lows = _setup_pivots(h, True), _setup_pivots(l, False)
    structure = "Insufficient confirmed swings"
    if len(highs) >= 2 and len(lows) >= 2:
        dh, dl = highs[-1][1]-highs[-2][1], lows[-1][1]-lows[-2][1]
        structure = "Higher highs and higher lows" if dh > 0 and dl > 0 else "Lower highs and lower lows" if dh < 0 and dl < 0 else "Mixed swings"
    support = max((v for _,v in lows if v <= c[-1]), default=None)
    resistance = min((v for _,v in highs if v >= c[-1]), default=None)
    delta = frame.Close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14,adjust=False,min_periods=14).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14,adjust=False,min_periods=14).mean()
    rsi = (100*gain/(gain+loss)).to_numpy()
    divergence = []
    for swings, sign, name in ((highs,1,"Bearish"),(lows,-1,"Bullish")):
        if len(swings) >= 2:
            (i,v),(j,w) = swings[-2:]
            if len(c)-1-j <= 12 and sign*(w-v) > 0 and sign*(rsi[j]-rsi[i]) < 0:
                divergence.append(name)
    breakout = _setup_breakout(c,h,l,(highs,lows),A)
    setup_status = "No recent closing breakout"
    volume = "Unavailable: no verified traded-instrument volume." if not volume_ok else "Not assessed: no recent closing breakout."
    if breakout:
        i, sign, level, retest, distance = breakout
        breakout_text = f"{'Upside' if sign > 0 else 'Downside'} close beyond zone near {level:,.2f} on {frame.index[i]:%d %b %H:%M} ({distance:.2f} ATR beyond edge). {retest}."
        setup_status = retest if retest.startswith("Failed") else "Watch: " + retest.lower()
        if volume_ok:
            v = frame.Volume.iloc[max(0,i-20):i]
            active = frame.Volume.iloc[i]
            volume = "Unavailable: fewer than 20 valid baseline bars or missing breakout volume."
            if len(v) == 20 and (v > 0).all() and active > 0 and np.isfinite(active) and np.isfinite(v.mean()):
                ratio = active/v.mean()
                volume = f"Breakout bar: {ratio:.2f}× prior 20-bar mean ({'above' if ratio >= 1.5 else 'below'} the 1.5× participation threshold)."
    else:
        wick = (resistance is not None and h[-1] > resistance) or (support is not None and l[-1] < support)
        breakout_text = "Wick through a swing level, but no recent close beyond a zone." if wick else "No recent closing breakout detected."
    patterns = _setup_candles(o,h,l,c,a)
    near = [name for name, v in (("support",support),("resistance",resistance)) if v is not None and abs(c[-1]-v) <= .5*a]
    fmt = lambda v: f"{v:,.2f}" if v is not None else "Not found"
    confirmation = ("Agrees" if higher_bias == bias else "Conflicts") if {bias,higher_bias} <= {"Bullish","Bearish"} else "Not confirmed"
    as_of = frame.index[-1].strftime("%d %b %Y" if timeframe == "Daily" else "%d %b %Y %H:%M IST (bar start)")
    return [["Data basis", f"{timeframe} underlying candles through {as_of} (market chart feed)."],
            ["Setup status", f"{bias} EMA alignment · {setup_status}."],
            ["EMA 20 / 50 / 200", bias + (f" — {' / '.join(fmt(x) for x in emas)}; close {fmt(c[-1])}." if emas else "")],
            ["Market structure", structure + " (swings confirmed after two completed bars)."],
            ["Support / resistance", f"{fmt(support)} / {fmt(resistance)} (confirmed swing references)."],
            ["Breakout / retest", breakout_text], ["Higher timeframe", f"{higher_name}: {higher_bias}. {confirmation}."],
            ["RSI divergence", ", ".join(divergence) or "None detected at recent confirmed swings."],
            ["Volume confirmation", volume], ["ATR (14)", f"{a:,.2f} points per bar."], *setup_momentum_rows(frame),
            ["Candlestick patterns", (", ".join(patterns) + (" · Near " + " / ".join(near) if near else " · Away from identified nearby swing levels.")) if patterns else "None of the tracked patterns detected on the latest bar."],
            ["Interpretation", "Underlying setup only. These observations are not a trade recommendation or an estimate of the selected option’s win probability."]]


def technical_setup(symbol, hold):
    ist = ZoneInfo("Asia/Kolkata")
    now = datetime.now(ist)
    def bars(period, interval):
        f = yf.Ticker(symbol).history(period=period, interval=interval, timeout=7)
        idx = f.index.tz_localize(ist) if f.index.tz is None else f.index.tz_convert(ist)
        f.index = idx
        f = f[~f.index.duplicated(keep="last")].sort_index()
        f = f.dropna(subset=["Open","High","Low","Close"])
        return f[np.isfinite(f[["Open","High","Low","Close"]]).all(axis=1)]
    try:
        daily = bars("5y","1d")
        daily = daily[daily.index.date < now.date()]
        if hold == "Intraday":
            frame = bars("60d","15m")
            frame = frame[frame.index + pd.Timedelta(minutes=15) <= now]
            higher, basis, higher_name = daily, "15-minute", "Daily"
        else:
            frame, basis, higher_name = daily, "Daily", "Weekly"
            higher = daily.resample("W-FRI").last().dropna(subset=["Close"])
            higher = higher[higher.index.date < now.date()]
        if len(frame) < 20:
            raise ValueError("insufficient bars")
        return setup_rows(frame, higher, symbol.endswith(".NS") and "Volume" in frame, basis, higher_name)
    except Exception:  # optional upstream analysis must not prevent the contract report
        return [["Data unavailable", "Not enough completed underlying candles to calculate the technical setup. The rest of the report is still available."]]


def backtest_technical_side(frame):
    if len(frame) < 200:
        return None
    bias, _ = _setup_trend(frame.Close)
    sign = 1 if bias == "Bullish" else -1 if bias == "Bearish" else 0
    if not sign:
        return None
    h, l, c = (frame[col].to_numpy() for col in ("High", "Low", "Close"))
    result = _setup_breakout(c, h, l, (_setup_pivots(h, True), _setup_pivots(l, False)), atr(frame, 14).to_numpy())
    if not result or result[1] != sign or result[3] != "Retest confirmed":
        return None
    adx, _, _ = _setup_adx(frame)
    if not np.isfinite(adx) or adx < 25:
        return None
    return "CE" if sign == 1 else "PE"
