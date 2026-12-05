import re
import sqlite3
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx
from casparser_isin.isin import ISINDb

NEWS_URL = "https://news.google.com/rss/search"
NEWS_DAYS = 7
NEWS_LIMIT = 8
MAX_FEED_BYTES = 512 * 1024
COMPANY_LABEL = re.compile(r"[\w][\w .&'’()+,/-]{0,119}\Z")
TICKER = re.compile(r"[A-Z0-9][A-Z0-9&_-]{0,27}(?:\.(?:NS|BO))?\Z")
ISIN = re.compile(r"INE[A-Z0-9]{8}\d\Z")
LEGAL_SUFFIX = re.compile(r"\s+(?:limited|ltd\.?|inc\.?|corporation|corp\.?|plc)\Z", re.I)


class NewsUnavailable(RuntimeError):
    pass


def company_label(value):
    text = " ".join(value.split())
    if not COMPANY_LABEL.fullmatch(text):
        raise ValueError("Enter a public company name or stock ticker.")
    return text


def company_name(label, market_symbol=None, asset_id=None):
    """Resolve listed issuer names from the local CAS lookup when there is an exact match."""
    label = " ".join(label.split())
    ticker = str(market_symbol or label).upper()
    issuer = None
    try:
        with ISINDb() as db:
            if isinstance(asset_id, str) and ISIN.fullmatch(asset_id):
                asset = db.isin_lookup(asset_id)
                issuer = asset.issuer if asset else None
            if not issuer and TICKER.fullmatch(ticker):
                base, _, suffix = ticker.partition(".")
                exchange = {"NS": "NSE", "BO": "BSE"}.get(suffix, "NSE")
                result = db.run_query(
                    "select issuer from isin where symbol = :symbol and exchange = :exchange limit 1",
                    {"symbol": base, "exchange": exchange}, fetchone=True,
                )
                issuer = result["issuer"] if result else None
    except (OSError, sqlite3.Error):
        pass
    if isinstance(issuer, str):
        try:
            return company_label(LEGAL_SUFFIX.sub("", issuer.strip()))
        except ValueError:
            pass
    if COMPANY_LABEL.fullmatch(label):
        return LEGAL_SUFFIX.sub("", label) or label
    return company_label(ticker)


def read_items(raw, now, *, max_age=timedelta(days=NEWS_DAYS), limit=NEWS_LIMIT):
    # Google publishes UTF-8 RSS. Reject custom XML declarations before parsing the bounded feed.
    xml = raw.decode("utf-8-sig")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml, re.I):
        raise NewsUnavailable("Google News returned an unreadable feed. Try refreshing.")
    root = ElementTree.fromstring(xml)
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        raise NewsUnavailable("Google News returned an unreadable feed. Try refreshing.")
    earliest = now - max_age
    items = []
    for item in channel.findall("item"):
        title = (item.findtext("title") or "").strip()
        publisher = (item.findtext("source") or "").strip()
        url = (item.findtext("link") or "").strip()
        try:
            link = urlsplit(url)
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (TypeError, ValueError, OverflowError):
            continue
        if (not title or not publisher or link.scheme != "https" or not link.hostname
                or link.username is not None or link.password is not None or len(url) > 2048
                or published.tzinfo is None or not earliest <= published <= now):
            continue
        suffix = " - " + publisher
        if title.endswith(suffix):
            title = title[:-len(suffix)]
        items.append({"title": title[:350], "publisher": publisher[:120],
                      "url": url, "published_at": published.astimezone(timezone.utc).isoformat()})
    recent = sorted(items, key=lambda item: item["published_at"], reverse=True)
    seen_titles = set()
    seen_urls = set()
    unique = []
    for item in recent:
        title = item["title"].casefold()
        url = item["url"]
        if title in seen_titles or url in seen_urls:
            continue
        seen_titles.add(title)
        seen_urls.add(url)
        unique.append(item)
        if len(unique) == limit:
            break
    return unique


def fetch_company_news(company, client=None):
    company = company_label(company)
    term = company.removesuffix(".NS").removesuffix(".BO")
    query = f'"{term}"'
    if TICKER.fullmatch(company):
        query += " (stock OR shares OR company)"
    params = {"q": f"{query} when:{NEWS_DAYS}d", "hl": "en-IN", "gl": "IN", "ceid": "IN:en"}
    if client is None:
        with httpx.Client(timeout=8) as client:
            return fetch_company_news(company, client)
    try:
        with client.stream("GET", NEWS_URL, params=params, headers={"Cache-Control": "no-cache"}) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=16 * 1024):
                if len(data) + len(chunk) > MAX_FEED_BYTES:
                    raise NewsUnavailable("Google News returned an unreadable feed. Try refreshing.")
                data.extend(chunk)
        now = datetime.now(timezone.utc)
        return {"company": company, "articles": read_items(data, now), "checked_at": now.isoformat(), "status": "ok"}
    except (httpx.HTTPError, ElementTree.ParseError, UnicodeError):
        raise NewsUnavailable("Could not check Google News. Try refreshing.") from None
