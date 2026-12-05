import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.crypto import VaultCipher
from backend.app.engines.portfolio_news import NewsUnavailable, company_name, fetch_company_news, read_items
from backend.app.main import create_app
from backend.app.store import Store


class PortfolioNewsTests(unittest.TestCase):
    def test_feed_keeps_fresh_headlines_and_publisher_links(self):
        feed = b"""<rss version="2.0"><channel>
          <item><title>Results arrive - Wire</title><link>https://example.com/one</link>
            <pubDate>Fri, 04 Dec 2026 15:00:00 GMT</pubDate><source>Wire</source></item>
          <item><title>Results arrive - Wire</title><link>https://example.com/two</link>
            <pubDate>Fri, 04 Dec 2026 14:00:00 GMT</pubDate><source>Wire</source></item>
          <item><title>Old results</title><link>https://example.com/old</link>
            <pubDate>Tue, 10 Nov 2026 09:00:00 GMT</pubDate><source>Wire</source></item>
          <item><title>Unsafe link</title><link>javascript:alert(1)</link>
            <pubDate>Fri, 04 Dec 2026 16:00:00 GMT</pubDate><source>Wire</source></item>
        </channel></rss>"""
        item, = read_items(feed, datetime(2026, 12, 5, tzinfo=timezone.utc))
        self.assertEqual(item, {"title": "Results arrive", "publisher": "Wire", "url": "https://example.com/one",
                                "published_at": "2026-12-04T15:00:00+00:00"})
        with self.assertRaises(NewsUnavailable):
            read_items(b'<!DOCTYPE rss [<!ENTITY x "no">]><rss><channel/></rss>', datetime.now(timezone.utc))

    def test_lookup_uses_public_issuer_and_live_feed(self):
        company = company_name("HDFCBANK.NS")
        self.assertEqual(company.casefold(), "hdfc bank")

        def feed(request):
            self.assertEqual(request.url.host, "news.google.com")
            self.assertEqual(request.url.params["q"].casefold(), '"hdfc bank" when:7d')
            self.assertNotIn("Authorization", request.headers)
            return httpx.Response(200, content=b"<rss><channel/></rss>")

        with httpx.Client(transport=httpx.MockTransport(feed)) as client:
            news = fetch_company_news(company, client)
        self.assertEqual(news["status"], "ok")
        self.assertEqual(news["articles"], [])
        self.assertIsNotNone(news["checked_at"])

    def test_chat_refreshes_news_and_scopes_holdings_and_rules_to_account(self):
        user_id = uuid4()
        cipher = VaultCipher("3a" * 32)
        settings = Settings("https://db.example.com", "sb_publishable_test", "sb_secret_test", "3a" * 32, ())
        selected = {"id": str(uuid4()), "metadata": {"asset_id": "INFY", "market_symbol": "INFY.NS"},
                    "entry_type": "holding", "symbol_or_merchant": "INFY", "txn_date": "2026-12-04", "amount": "400"}
        other = {**selected, "id": str(uuid4()), "metadata": {"asset_id": "OTHER"},
                 "symbol_or_merchant": "Hidden holding", "amount": "600"}
        key = cipher.encrypt("model-key", user_id, "llm:gemini")

        def supabase(request):
            path = request.url.path
            if path == "/auth/v1/user":
                return httpx.Response(200, json={"id": str(user_id)})
            self.assertEqual(request.url.params["user_id"], f"eq.{user_id}")
            if path == "/rest/v1/user_vault":
                self.assertEqual(request.headers["apikey"], "sb_secret_test")
                return httpx.Response(200, json=[{"encrypted_llm_key": key, "llm_provider": "gemini",
                                                  "llm_model": "model", "drawdown_threshold_pct": 3}])
            self.assertEqual(request.headers["Authorization"], "Bearer access-token")
            if path == "/rest/v1/agent_rules":
                self.assertEqual(request.url.params["agent_domain"], "eq.portfolio")
                return httpx.Response(200, json=[])
            self.assertEqual(path, "/rest/v1/ledger_entries")
            self.assertEqual(request.url.params["entry_type"], "eq.holding")
            if request.url.params.get("id"):
                rows = [selected] if request.url.params["id"] == f"eq.{selected['id']}" else []
            else:
                rows = [selected, other] if request.url.params.get("offset") == "0" else []
            return httpx.Response(200, json=rows)

        news = {"status": "ok", "checked_at": "2026-12-05T00:08:00Z", "articles": [], "company": "INFOSYS"}
        headers = {"Authorization": "Bearer access-token"}
        with (patch("backend.app.main.today_ist", return_value=date(2026, 12, 5)),
              patch("backend.app.main.fetch_company_news", return_value=news) as fetch,
              patch("backend.app.main.answer_question", return_value="Watch exposure") as answer,
              TestClient(create_app(settings, Store(settings, httpx.MockTransport(supabase)))) as client):
            missing = client.post("/api/portfolio/news", headers=headers, json={"holding_id": str(uuid4())})
            self.assertEqual(missing.status_code, 404)
            self.assertEqual(fetch.call_count, 0)
            for question in ("What risks are there?", "What is my exposure?"):
                result = client.post("/api/portfolio/chat", headers=headers,
                                     json={"holding_id": selected["id"], "question": question})
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["answer"], "Watch exposure")
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(fetch.call_args.args[0], "INFOSYS")
            context = answer.call_args.args[4]
            self.assertEqual(context["share_of_tracked_portfolio_pct"], "40")
            self.assertEqual([position["name"] for position in context["selected_holdings"]], ["INFY"])
