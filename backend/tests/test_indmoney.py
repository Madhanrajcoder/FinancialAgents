import unittest
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx

from backend.app.config import SmtpSettings
from backend.app.crypto import VaultCipher
from backend.app.engines.agent_runner import DOMAINS, domain_payload
from backend.app.ingestion.indmoney_client import IndmoneyClient, IndmoneyError, token_expired
from backend.app.ingestion.statement_parser import parse_csv
from backend.app.main import VaultPatch, vault_changes, vault_view
from backend.app.pipeline_runner import calculate, run_user, sync_indmoney
from backend.app.store import IndmoneySnapshot

DAY = date(2026, 12, 5)
PREVIOUS_DAY = "2026-12-03"


def holding(day, ticker, market, quantity, price, invested, fx):
    return {
        "source": "indmoney", "entry_type": "holding", "txn_date": day, "symbol_or_merchant": ticker,
        "amount": str(Decimal(quantity) * Decimal(price) * Decimal(fx)),
        "metadata": {"asset_id": f"{market}:{ticker}", "account": "indmoney", "market": market, "quantity": quantity,
                     "units": quantity, "ltp": price, "invested_amount": invested, "fx_rate_inr": fx},
    }


class IndmoneyTests(unittest.TestCase):
    def test_vault_encrypts_replaces_and_clears_the_token(self):
        user = uuid4()
        cipher = VaultCipher("a3" * 32)
        email = "recipient@example.com"
        changes = vault_changes(VaultPatch(indmoney_token=" Bearer sample-token "), {}, email, user, cipher, True)
        self.assertNotIn("indmoney_token", changes)
        self.assertEqual(cipher.decrypt(changes["encrypted_indmoney_token"], user, "indmoney"), "sample-token")
        view = vault_view(changes, email, True)
        self.assertTrue(view["indmoney_token_saved"])
        self.assertEqual(view["token_updated_at"], changes["token_updated_at"])
        self.assertNotIn("encrypted_indmoney_token", view)
        self.assertNotIn("sample-token", str(view))
        removed = vault_changes(VaultPatch(indmoney_token=None), changes, email, user, cipher, True)
        self.assertEqual(removed, {"encrypted_indmoney_token": None, "token_updated_at": None})

    def test_token_expiry_uses_next_day_at_seven_ist(self):
        updated = "2026-12-04T23:01:00+05:30"
        self.assertFalse(token_expired(updated, datetime.fromisoformat("2026-12-05T01:29:59+00:00")))
        self.assertTrue(token_expired(updated, datetime.fromisoformat("2026-12-05T01:30:00+00:00")))

    def test_fetches_both_markets_with_read_only_calls_and_scoped_quotes(self):
        def broker(request):
            host, path = request.url.host, request.url.path
            action = (host, path)
            bearer = request.headers["authorization"]
            self.assertEqual(request.method, "GET")
            if host == "api.indmoneyglobal.com":
                self.assertEqual(bearer, "Bearer sample-token")
            if action == ("api.indmoneyglobal.com", "/v1/portfolio"):
                self.assertEqual(request.url.params["is_active"], "true")
                if request.url.params["offset"] == "0":
                    page = {"holdings": [{"symbol": "USFUND", "security_id": "287", "is_active": True,
                                          "quantity": 0.5, "avg_price": 120, "invested_amount": 60}],
                            "has_more": True, "next_offset": 1}
                else:
                    self.assertEqual(request.url.params["offset"], "1")
                    page = {"holdings": [{"symbol": "LSEFUND", "security_id": "320", "is_active": True,
                                          "quantity": 1, "avg_price": 100, "invested_amount": 100},
                                         {"symbol": "CLOSED", "security_id": "999", "is_active": False,
                                          "quantity": 2, "avg_price": None}], "has_more": False}
                return httpx.Response(200, json={"status": "success", "data": page})
            if action == ("api.indmoneyglobal.com", "/v1/market/instruments"):
                return httpx.Response(200, text="SECURITY_ID,REGION,CURRENCY\n287,US,USD\n320,LSE,GBP\n")
            if action == ("api.indmoneyglobal.com", "/v1/market/quotes/ltp"):
                self.assertEqual(request.url.params["security_ids"], "287")
                quote = {"live_price": 130, "extended_price": 140, "session": "POST"}
                return httpx.Response(200, json={"success": True, "data": {"287": quote}})
            if action == ("api.indstocks.com", "/portfolio/holdings"):
                if bearer == "Bearer sample-token":
                    return httpx.Response(401)
                self.assertEqual(bearer, "sample-token")
                return httpx.Response(200, json={"status": "success", "data": [
                    {"symbol": "INSTOCK", "security_id": "522222", "isin": "INE123000001", "total_qty": 10, "avg_price": 10}
                ]})
            self.assertEqual(bearer, "sample-token")
            if action == ("api.indstocks.com", "/market/instruments"):
                self.assertEqual(request.url.params["source"], "equity")
                return httpx.Response(200, text="SECURITY_ID,EXCH,ISIN\n522222,BSE,INE123000001\n")
            self.assertEqual(action, ("api.indstocks.com", "/market/quotes/ltp"))
            self.assertEqual(request.url.params["scrip-codes"], "BSE_522222")
            return httpx.Response(200, json={"status": "success", "data": {"BSE_522222": {"live_price": 11}}})

        with httpx.Client(transport=httpx.MockTransport(broker)) as http:
            client = IndmoneyClient(http, "sample-token")
            us, india = client.fetch_snapshot(DAY, lambda _: Decimal("81.5"))
        self.assertEqual((us["source"], us["entry_type"], us["txn_date"]), ("indmoney", "holding", DAY.isoformat()))
        self.assertEqual((us["symbol_or_merchant"], us["amount"]), ("USFUND", "5705"))
        self.assertEqual({key: us["metadata"][key] for key in ("market", "quantity", "avg_price", "ltp", "invested_amount")},
                         {"market": "US", "quantity": "0.5", "avg_price": "120", "ltp": "140", "invested_amount": "60"})
        self.assertEqual((india["symbol_or_merchant"], india["amount"]), ("INSTOCK", "110"))
        self.assertEqual((india["metadata"]["market"], india["metadata"]["invested_amount"]), ("IN", "100"))

    def test_does_not_follow_redirects_or_treat_a_failed_market_as_empty(self):
        hosts = []

        def broker(request):
            hosts.append(request.url.host)
            if request.url.host == "api.indmoneyglobal.com":
                return httpx.Response(302, headers={"Location": "https://untrusted.example/orders"})
            if request.url.host == "api.indmoney.com":
                return httpx.Response(200, json={"status": "success", "data": {"holdings": [], "has_more": False}})
            return httpx.Response(502)

        with httpx.Client(transport=httpx.MockTransport(broker), follow_redirects=True) as http:
            with self.assertRaisesRegex(IndmoneyError, "IN broker API returned HTTP 502"):
                IndmoneyClient(http, "sample-token").fetch_snapshot(DAY, lambda _: None)
        self.assertEqual(hosts, ["api.indmoneyglobal.com", "api.indmoney.com", "api.indstocks.com"])

    def test_separates_price_drops_exits_reductions_and_fx_changes(self):
        previous = IndmoneySnapshot(PREVIOUS_DAY, [
            holding(PREVIOUS_DAY, "US REDUCED", "US", "20", "10", "200", "80"),
            holding(PREVIOUS_DAY, "IN EXITED", "IN", "5", "2500", "10000", "1"),
            holding(PREVIOUS_DAY, "USD FX ONLY", "US", "1", "20", "18", "80"),
        ])
        current = IndmoneySnapshot(DAY.isoformat(), [
            holding(DAY.isoformat(), "US REDUCED", "US", "5", "9", "50", "71"),
            holding(DAY.isoformat(), "USD FX ONLY", "US", "1", "20", "18", "71"),
        ])
        metrics = calculate([], DAY, {}, snapshot=current, previous=previous)
        portfolio = metrics["portfolio"]
        self.assertEqual(portfolio["position_count"], 2)
        self.assertEqual([(row["name"], row["change_pct"]) for row in portfolio["drawdowns"]], [("US REDUCED", "-10")])
        self.assertEqual([(row["kind"], row["quantity_value_drop_inr"], row["invested_drop_inr"])
                          for row in portfolio["position_reductions"]], [("exit", "12500", "10000"), ("reduction", "12000", "12000")])
        empty = calculate([], DAY, {}, snapshot=IndmoneySnapshot(DAY.isoformat(), []), previous=previous)
        self.assertEqual(empty["portfolio"]["position_count"], 0)
        self.assertEqual(len(empty["portfolio"]["position_reductions"]), 2)
        rules = [{"agent_domain": name, "rule_pattern": name, "rule_action": "summarize"} for name in DOMAINS]
        payload = domain_payload("portfolio", metrics, rules)
        self.assertEqual(payload["rules"], [{"pattern": "portfolio", "action": "summarize"}])
        self.assertEqual(set(payload["metrics"]), {"drawdowns", "large_outflows", "position_reductions"})
        self.assertNotIn("position_reductions", domain_payload("itr", metrics, rules)["metrics"])

    def test_digest_after_401_uses_imported_holdings_and_includes_the_notice(self):
        cipher = VaultCipher("a3" * 32)
        user = uuid4()
        vault = {"llm_provider": "gemini", "llm_model": "model",
                 "encrypted_llm_key": cipher.encrypt("model-key", user, "llm:gemini"),
                 "encrypted_indmoney_token": cipher.encrypt("sample-token", user, "indmoney")}
        imported = parse_csv(b"txn_date,entry_type,symbol_or_merchant,amount\n2026-12-05,holding,Imported,5000\n").rows
        store = Mock()
        store.settings.smtp = SmtpSettings("smtp.example.com", 587, "digest@example.com")
        store.indmoney_snapshot.return_value = None
        store.pages.side_effect = lambda table, **_: imported if table == "ledger_entries" else []
        store.get.return_value = []
        smtp = Mock()

        @contextmanager
        def sender(_settings):
            yield smtp

        def unauthenticated(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/v1/portfolio")
            return httpx.Response(401)

        broker = httpx.Client(transport=httpx.MockTransport(unauthenticated))
        headlines = [{"title": "Imported company announces earnings", "holdings": ["IMPORTED"]}]
        with (patch("backend.app.pipeline_runner.smtp_connection", new=sender),
              patch("backend.app.pipeline_runner.today_ist", return_value=DAY),
              patch("backend.app.pipeline_runner.httpx.Client", return_value=broker),
              patch("backend.app.pipeline_runner.fetch_holding_news", return_value=headlines) as news,
              patch("backend.app.pipeline_runner.run_agents", return_value={domain: "Summary" for domain in DOMAINS}) as agents):
            result = run_user(store, cipher, user, vault, recipient="recipient@example.com")
        store.save_indmoney_snapshot.assert_not_called()
        news.assert_called_once_with(imported, DAY)
        metrics = agents.call_args.args[0]
        self.assertEqual([row["name"] for row in metrics["portfolio"]["positions"]], ["IMPORTED"])
        self.assertEqual(domain_payload("portfolio", metrics, [])["holding_news"], headlines)
        self.assertNotIn("holding_news", domain_payload("budget", metrics, []))
        self.assertNotIn("holding_news", domain_payload("itr", metrics, []))
        self.assertEqual(result["status"], "sent")
        email = smtp.send_message.call_args.args[0].get_body(preferencelist=("plain",)).get_content()
        self.assertIn("INDmoney access token expired or was rejected", email)
        self.assertNotIn("sample-token", email)

    def test_a_complete_empty_snapshot_is_saved_once_and_compared_with_the_previous_day(self):
        cipher = VaultCipher("a3" * 32)
        user = uuid4()
        vault = {"encrypted_indmoney_token": cipher.encrypt("sample-token", user, "indmoney")}
        current = IndmoneySnapshot(DAY.isoformat(), [])
        previous = IndmoneySnapshot(PREVIOUS_DAY, [holding(PREVIOUS_DAY, "EXITED", "IN", "5", "2500", "10000", "1")])
        store = Mock()
        store.indmoney_snapshot.side_effect = [None, current, previous, current, previous]
        notes = []
        with patch("backend.app.pipeline_runner.IndmoneyClient") as adapter:
            adapter.return_value.fetch_snapshot.return_value = []
            for _ in range(2):
                self.assertEqual(sync_indmoney(store, cipher, user, DAY, vault, notes), (current, previous))
        adapter.assert_called_once()
        self.assertEqual(adapter.call_args.args[1], "sample-token")
        store.save_indmoney_snapshot.assert_called_once_with(user, DAY, [])
        self.assertEqual(notes, [])
