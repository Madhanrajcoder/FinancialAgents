import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree

import requests

from backend.app.ingestion.news_fetcher import active_holding_terms, fetch_holding_feed, fetch_holding_news

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
DAY = NOW.date()


def holding(name, *, day=DAY, account="broker", amount="1000", market_symbol=None, **metadata):
    return {"entry_type": "holding", "txn_date": day.isoformat(), "symbol_or_merchant": name, "amount": amount,
            "metadata": {"account": account, "market_symbol": market_symbol, **metadata}}


def rss_response(*headlines):
    root = ElementTree.Element("rss")
    channel = ElementTree.SubElement(root, "channel")
    for title, link, published in headlines:
        item = ElementTree.SubElement(channel, "item")
        ElementTree.SubElement(item, "title").text = f"{title} - Example Publisher"
        ElementTree.SubElement(item, "source").text = "Example Publisher"
        ElementTree.SubElement(item, "link").text = f"https://news.google.com/rss/articles/{link}"
        ElementTree.SubElement(item, "pubDate").text = format_datetime(published)
    response = MagicMock()
    response.__enter__.return_value = response
    response.iter_content.return_value = [ElementTree.tostring(root, encoding="utf-8")]
    return response


class HoldingNewsTests(unittest.TestCase):
    def test_only_unique_active_stocks_and_funds_are_selected(self):
        yesterday = DAY - timedelta(days=1)
        rows = [
            holding("ACME", market_symbol="ACME.NS", units="1"),
            holding("Acme", account="secondary", market_symbol="Acme.BO", units="2"),
            holding("No longer held", day=yesterday, units="12"),
            holding("No longer held", amount="900", units="0"),
            holding("Example Balanced Mutual Fund", account="CAS"),
            holding("Fractional Stock", amount="0", quantity="0.03"),
            holding("Tomorrow", day=DAY + timedelta(days=1), units="1"),
            {**holding("Imported trade", units="8"), "entry_type": "trade"},
        ]
        self.assertEqual(active_holding_terms(rows, DAY), [
            ("ACME", "ACME"), ("Example Balanced Mutual Fund", "Example Balanced Mutual Fund"),
            ("Fractional Stock", "Fractional Stock"),
        ])

    def test_uses_india_rss_and_keeps_only_the_two_newest_recent_headlines(self):
        response = rss_response(
            ("Older than 24 hours", "old", NOW - timedelta(hours=24, seconds=1)),
            ("Future", "future", NOW + timedelta(seconds=1)),
            ("At the cutoff", "cutoff", NOW - timedelta(hours=24)),
            ("Most recent", "fresh", NOW - timedelta(minutes=5)),
            ("Duplicate URL", "fresh", NOW - timedelta(minutes=10)),
            ("Another valid item", "another", NOW - timedelta(hours=2)),
        )
        with patch("backend.app.ingestion.news_fetcher.requests.get", return_value=response) as get:
            result = fetch_holding_feed("Acme & Co", NOW)
        self.assertEqual([item["title"] for item in result], ["Most recent", "Another valid item"])
        self.assertEqual(get.call_args.args, ("https://news.google.com/rss/search",))
        self.assertEqual(get.call_args.kwargs["params"], {
            "q": '"Acme & Co" (stock OR news) when:1d', "hl": "en-IN", "gl": "IN", "ceid": "IN:en",
        })
        with patch("backend.app.ingestion.news_fetcher.requests.get", return_value=rss_response(
            ("At the cutoff", "cutoff", NOW - timedelta(hours=24)),
            ("Older than 24 hours", "old", NOW - timedelta(hours=24, seconds=1)),
        )):
            self.assertEqual([item["title"] for item in fetch_holding_feed("ACME", NOW)], ["At the cutoff"])

    def test_caps_total_and_keeps_other_holdings_when_one_feed_fails(self):
        rows = [holding(f"Asset {index:02}") for index in range(10)]

        def google(_url, **kwargs):
            index = int(kwargs["params"]["q"].split('"')[1].split()[-1])
            if index == 3:
                raise requests.Timeout()
            return rss_response(
                (f"Headline for {index}", f"item-{index}", NOW - timedelta(minutes=index)),
                ("Shared headline", "shared", NOW - timedelta(minutes=20)) if index in {0, 1}
                else (f"Older headline for {index}", f"older-{index}", NOW - timedelta(minutes=30 + index)),
            )

        with patch("backend.app.ingestion.news_fetcher.requests.get", side_effect=google) as get:
            articles = fetch_holding_news(rows, DAY, now=NOW)
        self.assertEqual(get.call_count, 10)
        self.assertEqual(len(articles), 15)
        self.assertEqual(articles[0]["holdings"], ["Asset 00"])
        shared, = [item for item in articles if item["title"] == "Shared headline"]
        self.assertEqual(shared["holdings"], ["Asset 00", "Asset 01"])
        self.assertFalse(any("Asset 03" in item["holdings"] for item in articles))
