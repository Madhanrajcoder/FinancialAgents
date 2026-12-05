from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from ..ingestion.statement_parser import MARKET_SYMBOL
from .math_engine import holding_history


def usd_inr_rate(day):
    import yfinance as yf

    try:
        ticker = yf.Ticker("INR=X")
        bars = ticker.history(period="5d", interval="1d", auto_adjust=False, timeout=8, raise_errors=True)
        if bars.empty or ticker.get_history_metadata().get("currency") != "INR":
            return None
        rates = [Decimal(str(value)) for stamp, value in bars["Close"].dropna().items()
                 if stamp.date() <= day and value > 0]
        return rates[-1] if rates and rates[-1].is_finite() else None
    except Exception:
        return None


def daily_closes(symbol, day):
    import yfinance as yf

    try:
        ticker = yf.Ticker(symbol)
        bars = ticker.history(period="1mo", interval="1d", auto_adjust=False, timeout=8, raise_errors=True)
        if ticker.get_history_metadata().get("currency") != "INR" or bars.empty:
            return symbol, ()
        closes = [(stamp.date().isoformat(), Decimal(str(value))) for stamp, value in bars["Close"].dropna().items()
                  if stamp.date() < day and value > 0]
        return symbol, tuple(reversed(closes[-2:])) if len(closes) >= 2 else ()
    except Exception:
        return symbol, ()


def fetch_quotes(rows, day):
    symbols = sorted({symbol for history in holding_history(rows, day)
                      if isinstance(symbol := history[0]["metadata"].get("market_symbol"), str)
                      and MARKET_SYMBOL.fullmatch(symbol)})
    with ThreadPoolExecutor(max_workers=4) as workers:
        quotes = dict(workers.map(lambda symbol: daily_closes(symbol, day), symbols[:32]))
    return quotes, len(symbols) - sum(bool(prices) for prices in quotes.values())
