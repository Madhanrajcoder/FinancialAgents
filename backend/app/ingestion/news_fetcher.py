import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

import requests

from ..engines.math_engine import amount, holding_history
from ..engines.portfolio_news import MAX_FEED_BYTES, NEWS_URL, NewsUnavailable, read_items

HEADLINES_PER_HOLDING = 2
HEADLINES_PER_USER = 15


def active_holding_terms(rows, day):
    terms = {}
    for history in holding_history(rows, day):
        latest = history[0]
        metadata = latest["metadata"]
        quantity = metadata.get("units", metadata.get("quantity"))
        try:
            size = Decimal(str(quantity)) if quantity is not None else amount(latest)
            if not size.is_finite() or size <= 0:
                continue
        except (InvalidOperation, ValueError):
            continue
        name = " ".join(latest["symbol_or_merchant"].split())
        symbol = metadata.get("market_symbol")
        term = symbol if isinstance(symbol, str) and symbol.strip() else name
        term = re.sub(r"\.(?:NS|BO)$", "", term, flags=re.I).replace('"', "").strip()
        if name and term:
            terms.setdefault(term.casefold(), (name, term))
    return sorted(terms.values(), key=lambda holding: holding[1].casefold())


def fetch_holding_feed(term, now):
    params = {"q": f'"{term}" (stock OR news) when:1d', "hl": "en-IN", "gl": "IN", "ceid": "IN:en"}
    try:
        with requests.get(NEWS_URL, params=params, timeout=(3, 5), stream=True, allow_redirects=False) as response:
            response.raise_for_status()
            raw = bytearray()
            for chunk in response.iter_content(chunk_size=16 * 1024):
                if len(raw) + len(chunk) > MAX_FEED_BYTES:
                    return []
                raw.extend(chunk)
        return read_items(raw, now, max_age=timedelta(hours=24), limit=HEADLINES_PER_HOLDING)
    except (requests.RequestException, NewsUnavailable, ElementTree.ParseError, UnicodeError):
        return []


def fetch_holding_news(rows, day, *, now=None):
    holdings = active_holding_terms(rows, day)
    if not holdings:
        return []
    now = now if now is not None else datetime.now(timezone.utc)
    articles = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        feeds = pool.map(lambda holding: fetch_holding_feed(holding[1], now), holdings)
        for (name, _), feed in zip(holdings, feeds):
            for item in feed:
                headline = articles.setdefault(item["url"], {**item, "holdings": []})
                if name not in headline["holdings"]:
                    headline["holdings"].append(name)
    return sorted(articles.values(), key=lambda item: item["published_at"], reverse=True)[:HEADLINES_PER_USER]
