#!/usr/bin/env python3
"""Ember Trend — Live US Equities Trading Bot for predicted-stocks-week-01.

Designed for MPPM(gamma=10): steady positive risk-adjusted return, tight drawdown
control, stock-only execution (out_of_class_fills = 0), and 100% repo-to-tape
order tagging (client_order_id = mf1.<commit8>.<n>).

Zero third-party dependencies (Python 3.12+ / 3.13 stdlib only).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, time as dt_time, timezone
import json
import math
import os
from pathlib import Path
import random
import re
import statistics
import subprocess
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Constants & defaults
# ---------------------------------------------------------------------------

ET = ZoneInfo("America/New_York")
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
DECIMAL_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")

ASSET_CLASS = "stock"
TIME_IN_FORCE = "day"

DEFAULT_UNIVERSE: tuple[str, ...] = (
    "SPY",
    "QQQ",
    "AAPL",
    "MSFT",
    "NVDA",
    "AMZN",
    "GOOGL",
    "META",
    "AVGO",
    "LLY",
    "XLV",
    "XLP",
)

DEFENSIVE_SYMBOLS: frozenset[str] = frozenset({"SPY", "XLV", "XLP", "LLY"})

YAHOO_SPARK_ENDPOINTS: tuple[str, ...] = (
    "https://query1.finance.yahoo.com/v8/finance/spark?symbols={symbols}&range=5d&interval=5m",
    "https://query2.finance.yahoo.com/v8/finance/spark?symbols={symbols}&range=5d&interval=5m",
)

YAHOO_ENDPOINTS: tuple[str, ...] = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=5m&range=5d&includePrePost=false",
    "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}?interval=5m&range=5d&includePrePost=false",
)

CNBC_BATCH_URL = (
    "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
    "?symbols={symbols}&requestMethod=itv&noform=1&partnerId=2&fund=1&exthrs=1&output=json&events=1"
)

# Risk & MPPM(gamma=10) parameters
MAX_SYMBOL_FRAC = 0.10          # Max 10% of equity per symbol
MAX_GROSS_EXPOSURE = 0.45       # Max 45% gross equity exposure
RISK_OFF_GROSS_EXPOSURE = 0.25  # Reduced gross cap in weak market breadth
MIN_TRADE_FRAC = 0.015          # Minimum rebalance delta (1.5% of equity)
MIN_ORDER_NOTIONAL = 100.0      # Floor notional in USD
MAX_CONCURRENT_POSITIONS = 5    # Diversified top-N positions

STOP_LOSS_PCT = 0.012           # Hard -1.2% per-position stop loss
TRAIL_ACTIVATE_PCT = 0.006      # Activate trailing stop at +0.6% unrealized gain
TRAIL_STOP_PCT = 0.0045         # Exit on 0.45% pullback from peak
DAILY_DRAWDOWN_LIMIT = 0.015    # Pause new buys & flatten at -1.5% session DD

MARKET_OPEN_ET = dt_time(9, 30)
ENTRY_START_ET = dt_time(9, 35)     # Skip first 5 min opening auction noise
NO_NEW_ENTRIES_ET = dt_time(15, 35) # Stop opening new positions before close
FLATTEN_TIME_ET = dt_time(15, 50)   # Flatten all positions before 15:50 ET
MARKET_CLOSE_ET = dt_time(16, 0)

TARGET_MIN_SESSION_FILLS = 6        # Ensures >=12 fills across Dec 29 & Dec 30
PACING_CHECK_ET = dt_time(11, 30)   # Gentle pacing check if session is flat


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass
class QuoteSeries:
    symbol: str
    last_price: float
    closes: list[float]
    highs: list[float]
    lows: list[float]
    volumes: list[float]
    timestamps: list[int]
    regular_market_price: float


@dataclass
class SignalScore:
    symbol: str
    price: float
    mom_short: float
    mom_med: float
    ema_z: float
    rsi: float
    vol_5m: float
    composite: float
    eligible: bool
    reason: str


@dataclass
class Position:
    symbol: str
    qty: float
    avg_entry_price: float
    mark_price: float
    market_value: float
    asset_class: str = ASSET_CLASS


@dataclass
class RuntimeState:
    seq: int = 0
    commit8: str = ""
    session_date: str = ""
    session_start_equity: float = 0.0
    session_fills: int = 0
    total_fills: int = 0
    daily_halted: bool = False
    high_water_marks: dict[str, float] = field(default_factory=dict)
    entry_prices: dict[str, float] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "RuntimeState":
        if not path.is_file():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        return cls(
            seq=int(raw.get("seq", 0)),
            commit8=str(raw.get("commit8", "")),
            session_date=str(raw.get("session_date", "")),
            session_start_equity=float(raw.get("session_start_equity", 0.0)),
            session_fills=int(raw.get("session_fills", 0)),
            total_fills=int(raw.get("total_fills", 0)),
            daily_halted=bool(raw.get("daily_halted", False)),
            high_water_marks={
                str(k): float(v)
                for k, v in (raw.get("high_water_marks") or {}).items()
            },
            entry_prices={
                str(k): float(v)
                for k, v in (raw.get("entry_prices") or {}).items()
            },
        )

    def save(self, path: Path) -> None:
        payload = {
            "seq": self.seq,
            "commit8": self.commit8,
            "session_date": self.session_date,
            "session_start_equity": self.session_start_equity,
            "session_fills": self.session_fills,
            "total_fills": self.total_fills,
            "daily_halted": self.daily_halted,
            "high_water_marks": self.high_water_marks,
            "entry_prices": self.entry_prices,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Helpers: git commit, logging, formatting, market clock
# ---------------------------------------------------------------------------


def log(msg: str, *, err: bool = False) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stream = sys.stderr if err else sys.stdout
    print(f"[{ts}] {msg}", file=stream, flush=True)


def resolve_commit8(repo_dir: Path | None = None) -> str:
    """Resolve 8-char lowercase hex commit hash from env or git HEAD."""
    env_val = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if env_val:
        if not COMMIT8_RE.match(env_val):
            raise RuntimeError(
                f"RACE_COMMIT8={env_val!r} must be exactly 8 lowercase hex chars"
            )
        return env_val

    cwd = str(repo_dir or Path(__file__).resolve().parent.parent)
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip().lower()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(
            "Unable to read git HEAD commit hash; set RACE_COMMIT8 or commit first"
        ) from exc

    commit8 = out[:8]
    if not COMMIT8_RE.match(commit8):
        raise RuntimeError(f"Invalid git HEAD hash: {out!r}")
    return commit8


def fmt_decimal(value: float, places: int = 2) -> str:
    """Format a positive finite float as a plain decimal string (no sci notation)."""
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"Expected positive finite number, got {value!r}")
    formatted = f"{value:.{places}f}"
    if "." in formatted:
        formatted = formatted.rstrip("0").rstrip(".")
    if not formatted or float(formatted) <= 0.0 or not DECIMAL_RE.match(formatted):
        raise ValueError(f"Formatted decimal invalid: {formatted!r}")
    return formatted


def now_et(now_utc: datetime | None = None) -> datetime:
    dt = now_utc if now_utc is not None else datetime.now(timezone.utc)
    return dt.astimezone(ET)


def is_regular_market_hours(dt_et: datetime) -> bool:
    if dt_et.weekday() >= 5:
        return False
    t = dt_et.time()
    return MARKET_OPEN_ET <= t < MARKET_CLOSE_ET


def seconds_until_market_open(dt_et: datetime) -> int:
    """Conservative sleep interval when outside regular NYSE session."""
    if dt_et.weekday() >= 5:
        return 300
    t = dt_et.time()
    if t < MARKET_OPEN_ET:
        open_dt = dt_et.replace(hour=9, minute=30, second=0, microsecond=0)
        delta = int((open_dt - dt_et).total_seconds())
        return max(5, min(delta, 60))
    return 180


# ---------------------------------------------------------------------------
# Predicted.gg HTTP client (stdlib only)
# ---------------------------------------------------------------------------


class PredictedAPIError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, retry_after: float | None = None):
        super().__init__(f"HTTP {status} [{code}]: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after


class PredictedClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 25):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        max_retries: int = 3,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": "ember-trend-bot/1.0",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"

        last_err: Exception | None = None
        for attempt in range(max_retries):
            req = Request(url, data=data, method=method, headers=headers)
            try:
                with urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
            except HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                err_code = "http_error"
                err_msg = body[:300]
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, dict):
                        err_code = str(
                            parsed.get("code")
                            or parsed.get("error_code")
                            or (parsed.get("error") if isinstance(parsed.get("error"), str) else "")
                            or err_code
                        )
                        err_msg = str(parsed.get("message") or parsed.get("detail") or err_msg)
                except json.JSONDecodeError:
                    pass

                retry_after: float | None = None
                ra_hdr = exc.headers.get("Retry-After") if exc.headers else None
                if ra_hdr:
                    try:
                        retry_after = float(ra_hdr)
                    except ValueError:
                        retry_after = None

                if exc.code == 429 and attempt + 1 < max_retries:
                    wait_s = retry_after if retry_after is not None else (2.0 ** attempt) + random.uniform(0.2, 0.8)
                    log(f"Rate limited (429) on {path}, sleeping {wait_s:.1f}s", err=True)
                    time.sleep(min(wait_s, 30.0))
                    continue
                if exc.code >= 500 and attempt + 1 < max_retries:
                    time.sleep((1.5 ** attempt) + random.uniform(0.1, 0.5))
                    continue
                raise PredictedAPIError(exc.code, err_code, err_msg, retry_after) from exc
            except (URLError, TimeoutError, OSError) as exc:
                last_err = exc
                if attempt + 1 < max_retries:
                    time.sleep((1.5 ** attempt) + random.uniform(0.1, 0.5))
                    continue
                raise RuntimeError(f"Network error calling {path}: {exc}") from exc
        raise RuntimeError(f"Failed calling {path}: {last_err}")

    def get_account(self) -> dict[str, Any]:
        return self._request("GET", "/v1/account")

    def get_positions(self) -> list[Position]:
        doc = self._request("GET", "/v1/positions")
        out: list[Position] = []
        for item in doc.get("items", []):
            asset_cls = str(item.get("asset_class") or ASSET_CLASS).lower()
            if asset_cls != ASSET_CLASS:
                continue
            qty = float(item.get("qty") or 0.0)
            if abs(qty) <= 1e-9:
                continue
            mark = float(item.get("mark_price") or item.get("avg_entry_price") or 0.0)
            entry = float(item.get("avg_entry_price") or mark)
            mv = float(item.get("market_value") or (qty * mark))
            out.append(
                Position(
                    symbol=str(item["symbol"]),
                    qty=qty,
                    avg_entry_price=entry,
                    mark_price=mark,
                    market_value=mv,
                    asset_class=asset_cls,
                )
            )
        return out

    def get_instrument(self, symbol: str) -> dict[str, Any] | None:
        try:
            doc = self._request("GET", f"/v1/instruments/{quote(symbol, safe='')}")
            inst = doc.get("instrument", doc)
            return inst if isinstance(inst, dict) else None
        except PredictedAPIError as exc:
            if exc.status == 404:
                return None
            raise

    def place_order(self, order_request: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/v1/orders", payload=order_request, max_retries=2)


# ---------------------------------------------------------------------------
# Free live intraday US stock quote feed (Yahoo Finance v8 chart API)
# ---------------------------------------------------------------------------


class QuoteFetcher:
    """Multi-source intraday US equities quote fetcher (stdlib only).

    Primary: Yahoo Finance v8/finance/spark batch (1 HTTP call for entire universe).
    Overlay: CNBC restQuote batch for fresh real-time last prices.
    Fallback: Yahoo Finance v8/finance/chart per-symbol for any missing ticker.
    """

    def __init__(self, timeout: int = 12):
        self.timeout = timeout
        self._headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            "Accept": "application/json",
        }
        self._cnbc_history: dict[str, list[float]] = {}

    def _fetch_yahoo_spark_batch(self, symbols: list[str]) -> dict[str, QuoteSeries]:
        joined = ",".join(quote(s, safe="") for s in symbols)
        last_err: Exception | None = None
        for idx, template in enumerate(YAHOO_SPARK_ENDPOINTS):
            url = template.format(symbols=joined)
            for attempt in range(2):
                req = Request(url, headers=self._headers, method="GET")
                try:
                    with urlopen(req, timeout=self.timeout) as resp:
                        doc = json.loads(resp.read().decode("utf-8"))
                    if not isinstance(doc, dict):
                        continue
                    out: dict[str, QuoteSeries] = {}
                    for sym in symbols:
                        entry = doc.get(sym)
                        if not isinstance(entry, dict):
                            continue
                        raw_closes = entry.get("close") or []
                        raw_ts = entry.get("timestamp") or []
                        closes: list[float] = []
                        clean_ts: list[int] = []
                        for i, c in enumerate(raw_closes):
                            if c is None:
                                continue
                            cf = float(c)
                            if math.isfinite(cf) and cf > 0.0:
                                closes.append(cf)
                                clean_ts.append(int(raw_ts[i]) if i < len(raw_ts) else 0)
                        if len(closes) < 20:
                            continue
                        last_px = float(entry.get("fulldayPrice") or closes[-1])
                        if not math.isfinite(last_px) or last_px <= 0.0:
                            last_px = closes[-1]
                        out[sym] = QuoteSeries(
                            symbol=sym,
                            last_price=last_px,
                            closes=closes,
                            highs=list(closes),
                            lows=list(closes),
                            volumes=[0.0] * len(closes),
                            timestamps=clean_ts,
                            regular_market_price=last_px,
                        )
                    if out:
                        return out
                except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                    last_err = exc
                    time.sleep(0.5 * (attempt + 1) + idx * 0.3)
        if last_err is not None:
            log(f"Yahoo spark batch fetch warning: {last_err}", err=True)
        return {}

    def _fetch_cnbc_live_prices(self, symbols: list[str]) -> dict[str, float]:
        joined = "|".join(quote(s, safe="") for s in symbols)
        url = CNBC_BATCH_URL.format(symbols=joined)
        req = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                doc = json.loads(resp.read().decode("utf-8"))
            quotes = (doc.get("FormattedQuoteResult") or {}).get("FormattedQuote") or []
            if isinstance(quotes, dict):
                quotes = [quotes]
            out: dict[str, float] = {}
            for item in quotes:
                sym = str(item.get("symbol") or "").upper()
                raw_last = str(item.get("last") or "").replace(",", "").strip()
                if sym and raw_last:
                    try:
                        px = float(raw_last)
                        if math.isfinite(px) and px > 0.0:
                            out[sym] = px
                    except ValueError:
                        continue
            return out
        except Exception as exc:
            log(f"CNBC live quote overlay warning: {exc}", err=True)
            return {}

    def fetch_symbol(self, symbol: str) -> QuoteSeries | None:
        last_err: Exception | None = None
        for idx, template in enumerate(YAHOO_ENDPOINTS):
            url = template.format(symbol=quote(symbol, safe=""))
            for attempt in range(2):
                req = Request(url, headers=self._headers, method="GET")
                try:
                    with urlopen(req, timeout=self.timeout) as resp:
                        doc = json.loads(resp.read().decode("utf-8"))
                    series = self._parse_yahoo_chart(symbol, doc)
                    if series is not None:
                        return series
                except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                    last_err = exc
                    time.sleep(0.5 * (attempt + 1) + idx * 0.3)
        log(f"Quote fetch failed for {symbol}: {last_err}", err=True)
        return None

    @staticmethod
    def _parse_yahoo_chart(symbol: str, doc: dict[str, Any]) -> QuoteSeries | None:
        chart = doc.get("chart")
        if not isinstance(chart, dict):
            return None
        results = chart.get("result")
        if not results or not isinstance(results, list):
            return None
        res = results[0]
        meta = res.get("meta") or {}
        timestamps = res.get("timestamp") or []
        indicators = (res.get("indicators") or {}).get("quote") or []
        if not indicators or not timestamps:
            return None
        q = indicators[0]
        raw_closes = q.get("close") or []
        raw_highs = q.get("high") or []
        raw_lows = q.get("low") or []
        raw_vols = q.get("volume") or []

        closes: list[float] = []
        highs: list[float] = []
        lows: list[float] = []
        volumes: list[float] = []
        clean_ts: list[int] = []

        for i, c in enumerate(raw_closes):
            if c is None or not math.isfinite(float(c)) or float(c) <= 0.0:
                continue
            cf = float(c)
            hf = float(raw_highs[i]) if i < len(raw_highs) and raw_highs[i] is not None else cf
            lf = float(raw_lows[i]) if i < len(raw_lows) and raw_lows[i] is not None else cf
            vf = float(raw_vols[i]) if i < len(raw_vols) and raw_vols[i] is not None else 0.0
            closes.append(cf)
            highs.append(hf)
            lows.append(lf)
            volumes.append(vf)
            clean_ts.append(int(timestamps[i]))

        if len(closes) < 20:
            return None

        reg_price = float(meta.get("regularMarketPrice") or closes[-1])
        if not math.isfinite(reg_price) or reg_price <= 0.0:
            reg_price = closes[-1]

        return QuoteSeries(
            symbol=symbol,
            last_price=reg_price,
            closes=closes,
            highs=highs,
            lows=lows,
            volumes=volumes,
            timestamps=clean_ts,
            regular_market_price=reg_price,
        )

    def fetch_universe(self, symbols: list[str]) -> dict[str, QuoteSeries]:
        out = self._fetch_yahoo_spark_batch(symbols)
        cnbc_prices = self._fetch_cnbc_live_prices(symbols)

        # Overlay fresh CNBC real-time last price if available
        for sym, px in cnbc_prices.items():
            if sym in out:
                out[sym].last_price = px
                out[sym].regular_market_price = px

        # Fallback per-symbol chart fetch only for any symbols missing from spark batch
        missing = [s for s in symbols if s not in out]
        for sym in missing:
            series = self.fetch_symbol(sym)
            if series is not None:
                if sym in cnbc_prices:
                    series.last_price = cnbc_prices[sym]
                    series.regular_market_price = cnbc_prices[sym]
                out[sym] = series
            time.sleep(0.25)

        return out


# ---------------------------------------------------------------------------
# Strategy engine: Cross-sectional momentum + mean-reversion filter + vol scale
# ---------------------------------------------------------------------------


def compute_ema(values: list[float], period: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (period + 1.0)
    ema = values[0]
    for v in values[1:]:
        ema = alpha * v + (1.0 - alpha) * ema
    return ema


def compute_rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    deltas = [closes[i] - closes[i - 1] for i in range(len(closes) - period, len(closes))]
    gains = [d for d in deltas if d > 0.0]
    losses = [-d for d in deltas if d < 0.0]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss <= 1e-12:
        return 100.0 if avg_gain > 0.0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def score_symbol(series: QuoteSeries) -> SignalScore:
    closes = series.closes
    price = series.last_price
    if len(closes) < 30:
        return SignalScore(
            symbol=series.symbol,
            price=price,
            mom_short=0.0,
            mom_med=0.0,
            ema_z=0.0,
            rsi=50.0,
            vol_5m=0.01,
            composite=-1.0,
            eligible=False,
            reason="insufficient_bars",
        )

    # 30-min (6 bars) and 2-hour (24 bars) momentum
    mom_short = (price - closes[-6]) / closes[-6]
    mom_med = (price - closes[-24]) / closes[-24]

    # Realized 5-min return volatility over last 36 bars (~3 hours)
    window = closes[-37:]
    rets = [
        (window[i] - window[i - 1]) / window[i - 1]
        for i in range(1, len(window))
        if window[i - 1] > 0.0
    ]
    vol_5m = statistics.pstdev(rets) if len(rets) >= 5 else 0.0025
    vol_5m = max(vol_5m, 0.0008)  # Floor to avoid huge leverage on ultra-quiet bars

    # Mean-reversion z-score vs 20-bar EMA
    ema20 = compute_ema(closes[-40:], 20)
    bar_std = max(statistics.pstdev(closes[-20:]), price * 0.001)
    ema_z = (price - ema20) / bar_std

    rsi = compute_rsi(closes, 14)

    # Risk-adjusted momentum composite (penalizes high volatility for MPPM gamma=10)
    risk_adj_mom = (0.45 * mom_short + 0.55 * mom_med) / (vol_5m * math.sqrt(24.0))

    # Mild mean-reversion bonus for clean pullbacks in an uptrend; penalty for overextension
    mr_adjust = 0.0
    if ema_z > 2.2 or rsi > 74.0:
        mr_adjust = -1.5  # Overextended: avoid chasing top
    elif -0.6 <= ema_z <= 1.4 and 44.0 <= rsi <= 68.0:
        mr_adjust = 0.25  # Constructive trend zone

    composite = risk_adj_mom + mr_adjust

    # Strict entry filter: positive medium-term trend, not overbought, not collapsing
    eligible = (
        mom_med > 0.0012
        and mom_short > -0.0025
        and ema_z <= 2.2
        and rsi <= 74.0
        and composite > 0.25
    )
    reason = "trend_qualified" if eligible else "filtered_out"

    return SignalScore(
        symbol=series.symbol,
        price=price,
        mom_short=mom_short,
        mom_med=mom_med,
        ema_z=ema_z,
        rsi=rsi,
        vol_5m=vol_5m,
        composite=composite,
        eligible=eligible,
        reason=reason,
    )


def compute_target_weights(
    scores: list[SignalScore],
    *,
    allow_pacing_fallback: bool = False,
) -> dict[str, float]:
    """Cross-sectional ranking + inverse-volatility position sizing."""
    if not scores:
        return {}

    # Market breadth / regime check via SPY & QQQ
    by_sym = {s.symbol: s for s in scores}
    spy = by_sym.get("SPY")
    qqq = by_sym.get("QQQ")
    risk_off = False
    if spy and qqq and spy.mom_med < -0.003 and qqq.mom_med < -0.004:
        risk_off = True

    gross_cap = RISK_OFF_GROSS_EXPOSURE if risk_off else MAX_GROSS_EXPOSURE

    qualified = [s for s in scores if s.eligible]
    if risk_off:
        # In weak tape, prefer defensive or strongest relative strength names
        qualified = [
            s for s in qualified
            if s.symbol in DEFENSIVE_SYMBOLS or s.composite >= 0.85
        ]

    # Gentle pacing fallback if session is flat and we still need fills to clear >=12 gate
    if not qualified and allow_pacing_fallback:
        fallback_pool = [
            s for s in scores
            if s.rsi <= 70.0 and s.mom_med > -0.006 and s.ema_z <= 1.8
        ]
        fallback_pool.sort(key=lambda s: s.composite, reverse=True)
        selected = fallback_pool[:3]
        if not selected:
            return {}
        return {s.symbol: 0.04 for s in selected}

    qualified.sort(key=lambda s: s.composite, reverse=True)
    selected = qualified[:MAX_CONCURRENT_POSITIONS]
    if not selected:
        return {}

    # Inverse-volatility weighting scaled by positive composite conviction
    raw_weights: dict[str, float] = {}
    for s in selected:
        conviction = min(2.0, max(0.35, s.composite))
        raw_weights[s.symbol] = conviction / max(s.vol_5m, 0.001)

    total_raw = sum(raw_weights.values())
    if total_raw <= 0.0:
        return {}

    weights: dict[str, float] = {}
    for sym, rw in raw_weights.items():
        w = (rw / total_raw) * gross_cap
        weights[sym] = min(MAX_SYMBOL_FRAC, w)

    # Final gross cap normalization
    gross = sum(weights.values())
    if gross > gross_cap and gross > 0.0:
        scale = gross_cap / gross
        weights = {sym: w * scale for sym, w in weights.items()}

    return weights


# ---------------------------------------------------------------------------
# Trading loop & execution
# ---------------------------------------------------------------------------


class EmberTrendBot:
    def __init__(
        self,
        *,
        client: PredictedClient | None,
        fetcher: QuoteFetcher,
        symbols: list[str],
        commit8: str,
        state_path: Path,
        dry_run: bool = False,
        poll_interval_sec: int = 180,
    ):
        self.client = client
        self.fetcher = fetcher
        self.symbols = symbols
        self.commit8 = commit8
        self.state_path = state_path
        self.dry_run = dry_run
        self.poll_interval_sec = poll_interval_sec
        self.state = RuntimeState.load(state_path)
        self.state.commit8 = commit8

    def _next_client_order_id(self) -> str:
        next_seq = self.state.seq + 1
        return f"mf1.{self.commit8}.{next_seq}"

    def _commit_seq(self) -> None:
        self.state.seq += 1
        if not self.dry_run:
            self.state.save(self.state_path)

    def _reset_session_if_new_day(self, dt_et: datetime, equity: float) -> None:
        today_str = dt_et.strftime("%Y-%m-%d")
        if self.state.session_date != today_str:
            self.state.session_date = today_str
            self.state.session_start_equity = equity
            self.state.session_fills = 0
            self.state.daily_halted = False
            if not self.dry_run:
                self.state.save(self.state_path)
            log(f"New NYSE session {today_str} initialized (start_equity=${equity:,.2f})")
        elif self.state.session_start_equity <= 0.0:
            self.state.session_start_equity = equity

    def _submit_stock_order(
        self,
        *,
        symbol: str,
        side: str,
        notional: float | None = None,
        qty: float | None = None,
        reason: str = "",
    ) -> bool:
        if side not in ("buy", "sell"):
            raise ValueError(f"Invalid side: {side}")
        if symbol not in self.symbols and side == "buy":
            raise ValueError(f"Refusing to buy non-universe symbol {symbol}")

        client_order_id = self._next_client_order_id()
        order_req: dict[str, Any] = {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "time_in_force": TIME_IN_FORCE,
        }
        if side == "buy":
            if notional is None or notional < MIN_ORDER_NOTIONAL:
                return False
            order_req["notional"] = fmt_decimal(notional, 2)
            size_label = f"${order_req['notional']}"
        else:
            if qty is None or qty <= 1e-6:
                return False
            order_req["qty"] = fmt_decimal(qty, 6)
            size_label = f"{order_req['qty']} sh"

        if self.dry_run or self.client is None:
            log(
                f"[DRY-RUN] {side.upper()} {symbol} {size_label} "
                f"cid={client_order_id} reason={reason}"
            )
            self.state.seq += 1
            return True

        # Attempt submission with size_cap/volume_cap half-size retry
        for attempt in range(2):
            try:
                resp = self.client.place_order(order_req)
                self._commit_seq()
                order_obj = resp.get("order") if isinstance(resp.get("order"), dict) else {}
                receipt_obj = resp.get("receipt") if isinstance(resp.get("receipt"), dict) else {}
                oid = receipt_obj.get("order_id") or order_obj.get("id") or ""
                status = order_obj.get("status") or "accepted"
                self.state.session_fills += 1
                self.state.total_fills += 1
                self.state.save(self.state_path)
                log(
                    f"ORDER {side.upper()} {symbol} {size_label} "
                    f"cid={client_order_id} oid={oid} status={status} reason={reason}"
                )
                return True
            except PredictedAPIError as exc:
                code_l = exc.code.lower()
                msg_l = exc.message.lower()
                if "session_closed" in code_l or "session_closed" in msg_l or "extended_hours" in code_l or "extended_hours" in msg_l:
                    log(f"Market session closed for {symbol} ({exc.code}); waiting.", err=True)
                    return False
                if ("size_cap" in code_l or "volume_cap" in code_l or "size_cap" in msg_l or "volume_cap" in msg_l) and attempt == 0:
                    log(f"Cap hit for {symbol} ({exc.code}); retrying at 50% size.", err=True)
                    if "notional" in order_req:
                        halved = float(order_req["notional"]) * 0.5
                        if halved < MIN_ORDER_NOTIONAL:
                            return False
                        order_req["notional"] = fmt_decimal(halved, 2)
                    elif "qty" in order_req:
                        halved = float(order_req["qty"]) * 0.5
                        if halved <= 1e-6:
                            return False
                        order_req["qty"] = fmt_decimal(halved, 6)
                    # Advance client_order_id for retry
                    self._commit_seq()
                    client_order_id = self._next_client_order_id()
                    order_req["client_order_id"] = client_order_id
                    continue
                log(f"Order rejected for {symbol} ({side}): {exc}", err=True)
                return False
        return False

    def _flatten_all(self, positions: dict[str, Position], reason: str) -> None:
        if not positions:
            return
        log(f"Flattening {len(positions)} open stock position(s): reason={reason}")
        for sym, pos in list(positions.items()):
            if pos.qty > 1e-6:
                ok = self._submit_stock_order(
                    symbol=sym,
                    side="sell",
                    qty=pos.qty,
                    reason=reason,
                )
                if ok:
                    self.state.high_water_marks.pop(sym, None)
                    self.state.entry_prices.pop(sym, None)

    def _fetch_account_and_positions(self) -> tuple[float, dict[str, Position]]:
        if self.client is None:
            return 100_000.0, {}
        account = self.client.get_account()
        # Prefer equities_options domain equity if present
        equity = float(account.get("equity") or account.get("cash") or 0.0)
        for dom in account.get("domains") or []:
            if dom.get("domain") == "equities_options":
                dom_eq = float(dom.get("domain_equity") or 0.0)
                if dom_eq > 0.0:
                    equity = dom_eq
                break
        if not math.isfinite(equity) or equity <= 0.0:
            raise RuntimeError(f"Invalid account equity: {equity}")
        pos_list = self.client.get_positions()
        positions = {p.symbol: p for p in pos_list if p.asset_class == ASSET_CLASS}
        return equity, positions

    def run_cycle(self, *, now_utc: datetime | None = None, ignore_market_hours: bool = False) -> None:
        dt_et = now_et(now_utc)
        in_session = is_regular_market_hours(dt_et)

        if not in_session and not ignore_market_hours:
            log(
                f"Outside regular NYSE hours ({dt_et.strftime('%Y-%m-%d %H:%M:%S %Z')}); "
                f"standing by."
            )
            return

        equity, positions = self._fetch_account_and_positions()
        self._reset_session_if_new_day(dt_et, equity)

        # Fetch live intraday quotes
        quotes = self.fetcher.fetch_universe(self.symbols)
        if not quotes:
            log("No quotes fetched this cycle; skipping.", err=True)
            return

        # Check daily portfolio drawdown breaker
        if self.state.session_start_equity > 0.0:
            dd = (equity - self.state.session_start_equity) / self.state.session_start_equity
            if dd <= -DAILY_DRAWDOWN_LIMIT:
                if not self.state.daily_halted:
                    log(
                        f"DAILY DRAWDOWN BREAKER triggered ({dd*100:.2f}% <= -{DAILY_DRAWDOWN_LIMIT*100:.2f}%); "
                        f"flattening all positions and halting new entries today.",
                        err=True,
                    )
                    self.state.daily_halted = True
                self._flatten_all(positions, reason="daily_drawdown_breaker")
                if not self.dry_run:
                    self.state.save(self.state_path)
                return

        # End-of-day flatten before 15:50 ET to eliminate overnight gap risk
        if not ignore_market_hours and dt_et.time() >= FLATTEN_TIME_ET:
            self._flatten_all(positions, reason="eod_flatten")
            if not self.dry_run:
                self.state.save(self.state_path)
            return

        # 1. Per-position stop-loss (-1.2%) and trailing take-profit checks
        stopped_symbols: set[str] = set()
        for sym, pos in list(positions.items()):
            q = quotes.get(sym)
            curr_price = q.last_price if q else pos.mark_price
            if curr_price <= 0.0:
                continue

            entry_px = self.state.entry_prices.get(sym) or pos.avg_entry_price or curr_price
            self.state.entry_prices[sym] = entry_px
            hwm = max(self.state.high_water_marks.get(sym, entry_px), curr_price)
            self.state.high_water_marks[sym] = hwm

            pnl_pct = (curr_price - entry_px) / entry_px
            drawdown_from_peak = (curr_price - hwm) / hwm if hwm > 0.0 else 0.0

            if pnl_pct <= -STOP_LOSS_PCT:
                log(f"STOP-LOSS {sym}: pnl={pnl_pct*100:.2f}% (entry={entry_px:.2f}, curr={curr_price:.2f})")
                if self._submit_stock_order(symbol=sym, side="sell", qty=pos.qty, reason="stop_loss"):
                    stopped_symbols.add(sym)
                    positions.pop(sym, None)
                    self.state.high_water_marks.pop(sym, None)
                    self.state.entry_prices.pop(sym, None)
            elif (hwm - entry_px) / entry_px >= TRAIL_ACTIVATE_PCT and drawdown_from_peak <= -TRAIL_STOP_PCT:
                log(
                    f"TRAILING-TP {sym}: peak_pnl={(hwm-entry_px)/entry_px*100:.2f}%, "
                    f"retrace={drawdown_from_peak*100:.2f}%"
                )
                if self._submit_stock_order(symbol=sym, side="sell", qty=pos.qty, reason="trailing_take_profit"):
                    stopped_symbols.add(sym)
                    positions.pop(sym, None)
                    self.state.high_water_marks.pop(sym, None)
                    self.state.entry_prices.pop(sym, None)

        # Clean up stale watermarks for closed positions
        for sym in list(self.state.high_water_marks.keys()):
            if sym not in positions:
                self.state.high_water_marks.pop(sym, None)
                self.state.entry_prices.pop(sym, None)

        # Do not open new entries during first 5m noise or after 15:35 ET or if halted
        if self.state.daily_halted:
            return
        if not ignore_market_hours and (dt_et.time() < ENTRY_START_ET or dt_et.time() >= NO_NEW_ENTRIES_ET):
            log(f"Monitoring open positions ({len(positions)}) outside new-entry window.")
            return

        # 2. Score universe and compute volatility-scaled target weights
        scores = [score_symbol(quotes[sym]) for sym in self.symbols if sym in quotes]
        scores.sort(key=lambda s: s.composite, reverse=True)

        allow_pacing = (
            ignore_market_hours
            or (dt_et.time() >= PACING_CHECK_ET and self.state.session_fills < TARGET_MIN_SESSION_FILLS // 2)
        )
        target_weights = compute_target_weights(scores, allow_pacing_fallback=allow_pacing)

        top_summary = ", ".join(
            f"{s.symbol}(c={s.composite:+.2f},m2h={s.mom_med*100:+.2f}%,rsi={s.rsi:.0f},v={s.vol_5m*100:.2f}%)"
            for s in scores[:5]
        )
        log(
            f"Cycle equity=${equity:,.2f} open={len(positions)} fills={self.state.session_fills} "
            f"| top5: {top_summary}"
        )

        # 3. Exit positions that dropped out of target portfolio
        for sym, pos in list(positions.items()):
            if sym not in target_weights and pos.qty > 1e-6:
                if self._submit_stock_order(symbol=sym, side="sell", qty=pos.qty, reason="signal_exit"):
                    positions.pop(sym, None)
                    self.state.high_water_marks.pop(sym, None)
                    self.state.entry_prices.pop(sym, None)

        # 4. Rebalance / open target positions (respecting gross exposure & per-symbol caps)
        current_gross = sum(abs(p.market_value) for p in positions.values())
        max_gross_usd = equity * MAX_GROSS_EXPOSURE

        for sym, weight in target_weights.items():
            if sym in stopped_symbols:
                continue
            q = quotes.get(sym)
            if q is None:
                continue
            price = q.last_price
            pos = positions.get(sym)
            curr_val = pos.qty * price if pos else 0.0
            target_val = min(equity * MAX_SYMBOL_FRAC, equity * weight)
            delta = target_val - curr_val

            if abs(delta) < max(MIN_ORDER_NOTIONAL, equity * MIN_TRADE_FRAC):
                continue

            if delta > 0.0:
                room = max_gross_usd - current_gross
                buy_notional = min(delta, room)
                if buy_notional < MIN_ORDER_NOTIONAL:
                    continue
                if self._submit_stock_order(
                    symbol=sym,
                    side="buy",
                    notional=buy_notional,
                    reason=f"target_w={weight:.3f}",
                ):
                    current_gross += buy_notional
                    self.state.entry_prices.setdefault(sym, price)
                    self.state.high_water_marks[sym] = max(
                        self.state.high_water_marks.get(sym, price), price
                    )
            else:
                if pos is None or pos.qty <= 1e-6:
                    continue
                sell_qty = min(pos.qty, abs(delta) / price)
                if sell_qty * price < MIN_ORDER_NOTIONAL:
                    continue
                self._submit_stock_order(
                    symbol=sym,
                    side="sell",
                    qty=sell_qty,
                    reason=f"trim_w={weight:.3f}",
                )

        if not self.dry_run:
            self.state.save(self.state_path)

    def run_forever(self, *, once: bool = False) -> int:
        log(
            f"Starting Ember Trend live US equities bot "
            f"(commit8={self.commit8}, dry_run={self.dry_run}, symbols={','.join(self.symbols)})"
        )
        while True:
            try:
                self.run_cycle(ignore_market_hours=(self.dry_run and once))
            except Exception as exc:
                log(f"Cycle error: {exc}", err=True)

            if once:
                return 0

            dt_et = now_et()
            sleep_s = (
                self.poll_interval_sec
                if is_regular_market_hours(dt_et)
                else seconds_until_market_open(dt_et)
            )
            time.sleep(sleep_s)


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Ember Trend live US equities trading bot (predicted-stocks-week-01)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch live quotes & compute signals/orders without placing live orders.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single strategy evaluation cycle and exit.",
    )
    parser.add_argument(
        "--poll-sec",
        type=int,
        default=int(os.environ.get("POLL_INTERVAL_SEC", "180")),
        help="Seconds between strategy ticks during NYSE regular hours (default: 180).",
    )
    parser.add_argument(
        "--symbols",
        type=str,
        default=os.environ.get("TRADE_SYMBOLS", ",".join(DEFAULT_UNIVERSE)),
        help="Comma-separated US equity symbols.",
    )
    parser.add_argument(
        "--state-file",
        type=str,
        default=os.environ.get("BOT_STATE_FILE", ".bot_state.json"),
        help="Path to gitignored runtime state JSON file.",
    )
    parser.add_argument(
        "--verify-universe",
        action="store_true",
        help="Verify all configured symbols are active stock instruments on predicted.gg.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = Path(__file__).resolve().parent.parent
    commit8 = resolve_commit8(repo_root)

    base_url = (
        os.environ.get("PREDICTED_API_URL", "").strip()
        or os.environ.get("CT_API_URL", "").strip()
        or "https://api.predicted.gg"
    )
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key and not args.dry_run:
        log("Missing required environment variable: CT_API_KEY", err=True)
        return 1

    client = PredictedClient(base_url, api_key) if api_key else None
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]

    if args.verify_universe and client is not None:
        verified: list[str] = []
        for sym in symbols:
            inst = client.get_instrument(sym)
            if inst and inst.get("tradable") and inst.get("asset_class") == ASSET_CLASS:
                verified.append(sym)
            else:
                log(f"Skipping unsupported symbol on predicted.gg: {sym}", err=True)
        symbols = verified

    if not symbols:
        log("No tradable symbols configured.", err=True)
        return 1

    state_path = Path(args.state_file)
    if not state_path.is_absolute():
        state_path = repo_root / state_path

    bot = EmberTrendBot(
        client=client,
        fetcher=QuoteFetcher(),
        symbols=symbols,
        commit8=commit8,
        state_path=state_path,
        dry_run=args.dry_run,
        poll_interval_sec=max(30, args.poll_sec),
    )
    return bot.run_forever(once=args.once)


if __name__ == "__main__":
    raise SystemExit(main())
