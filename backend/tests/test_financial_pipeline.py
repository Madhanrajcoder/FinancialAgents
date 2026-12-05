import json
import unittest
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from email.message import EmailMessage
from uuid import uuid4
from unittest.mock import Mock, patch

import httpx
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from backend.app.config import Settings, SmtpSettings
from backend.app.crypto import VaultCipher
from backend.app.engines.agent_runner import DOMAINS, domain_payload
from backend.app.ingestion.gmail_imap import parse_message
from backend.app.ingestion.price_fetcher import Observation
from backend.app.ingestion.statement_parser import parse_csv
from backend.app.main import VaultPatch, create_app, vault_changes, vault_view
from backend.app.pipeline_runner import calculate, run_user
from backend.app.store import Store


class FinancialPipelineTests(unittest.TestCase):
    def test_vault_uses_confirmed_sign_in_address_for_app_delivery(self):
        user_id = uuid4()
        cipher = VaultCipher("7a" * 32)
        body = VaultPatch(llm_api_key="mock-model-key", daily_enabled=True)
        changes = vault_changes(body, {}, "account@example.com", user_id, cipher, app_sender=True)
        self.assertTrue(changes["daily_enabled"])
        self.assertNotIn("encrypted_imap_pass", changes)
        view = vault_view({**changes, "alert_email": "old@example.com"}, "account@example.com", True)
        self.assertEqual(view["alert_email"], "account@example.com")
        self.assertTrue(view["app_sender_configured"])

    def test_app_sender_delivers_to_account_without_reading_gmail(self):
        user_id = uuid4()
        cipher = VaultCipher("7a" * 32)
        sender = SmtpSettings("smtp.example.com", 587, "digest@example.com")
        smtp = Mock()
        store = Mock()
        store.settings.smtp = sender
        store.pages.return_value = []
        store.get.return_value = []
        vault = {"llm_provider": "gemini", "llm_model": "model", "alert_email": "old@example.com",
                 "encrypted_llm_key": cipher.encrypt("model-key", user_id, "llm:gemini")}

        @contextmanager
        def connect(config):
            self.assertEqual(config, sender)
            yield smtp

        with (patch("backend.app.pipeline_runner.smtp_connection", new=connect),
              patch("backend.app.pipeline_runner.ingest_gmail") as ingest,
              patch("backend.app.pipeline_runner.run_agents", return_value={domain: "Summary" for domain in DOMAINS}),
              patch("backend.app.pipeline_runner.evaluate_watchlist") as evaluate):
            result = run_user(store, cipher, user_id, vault, recipient="account@example.com")

        self.assertEqual(result["status"], "sent")
        ingest.assert_not_called()
        evaluate.assert_not_called()
        message, = smtp.send_message.call_args.args
        self.assertEqual(message["To"], "account@example.com")
        self.assertEqual(message["From"], "digest@example.com")

    def test_digest_includes_target_prices_even_when_another_store_is_blocked(self):
        user_id = uuid4()
        cipher = VaultCipher("7a" * 32)
        vault = {"llm_provider": "gemini", "llm_model": "model",
                 "encrypted_llm_key": cipher.encrypt("model-key", user_id, "llm:gemini")}
        watches = [
            {"id": str(uuid4()), "user_id": str(user_id), "marketplace": "amazon", "title": "Automatic deal",
             "product_url": "https://www.amazon.in/dp/B0D7Z8XYZ1", "target_price": "100.00"},
            {"id": str(uuid4()), "user_id": str(user_id), "marketplace": "amazon", "title": "Manual deal",
             "product_url": "https://www.amazon.in/dp/B0D7Z8XYZ2", "target_price": "50.00"},
            {"id": str(uuid4()), "user_id": str(user_id), "marketplace": "amazon", "title": "Old automatic quote",
             "product_url": "https://www.amazon.in/dp/B0D7Z8XYZ3", "target_price": "50.00"},
        ]
        store = Mock()
        store.settings.smtp = SmtpSettings("smtp.example.com", 587, "digest@example.com")
        store.get.return_value = []
        store.pages.side_effect = lambda table, **kwargs: watches if table == "price_watchlist" else []
        smtp = Mock()

        @contextmanager
        def connect(_settings):
            yield smtp

        store.request.side_effect = [
            [{**watches[0], "last_price": "100.00", "last_price_source": "automatic"}],
            [{**watches[1], "last_price": "49.00", "last_price_source": "manual"}],
            [{**watches[2], "last_price": "49.00", "last_price_source": "automatic"}],
        ]
        with (patch("backend.app.pipeline_runner.smtp_connection", new=connect),
              patch("backend.app.pipeline_runner.run_agents", return_value={domain: "Summary" for domain in DOMAINS}),
              patch("backend.app.ingestion.price_fetcher.fetch_product_price", side_effect=[
                  Observation("ok", Decimal("100.00")), Observation("blocked"), Observation("error"),
              ])):
            result = run_user(store, cipher, user_id, vault, recipient="account@example.com")

        self.assertEqual([deal["title"] for deal in result["triggered_deals"]], ["Automatic deal", "Manual deal"])
        self.assertIn("2 watched product(s)", result["notes"][0])
        statuses = [call.kwargs["data"]["p_status"] for call in store.request.call_args_list]
        self.assertEqual(statuses, ["ok", "blocked", "error"])
        message, = smtp.send_message.call_args.args
        self.assertIn("₹100.00", message.get_body(preferencelist=("plain",)).get_content())
        self.assertIn("manually entered", message.get_body(preferencelist=("html",)).get_content())

    def test_manual_price_update_checks_watch_ownership_and_uses_the_record_check_rpc(self):
        user_id, owned_watch, other_watch = uuid4(), uuid4(), uuid4()
        settings = Settings("https://db.example.com", "sb_publishable_test", "sb_secret_test", "", ())
        item = {"id": str(owned_watch), "user_id": str(user_id), "last_price": None}

        def supabase(request):
            if request.url.path == "/auth/v1/user":
                return httpx.Response(200, json={"id": str(user_id)})
            if request.method == "GET":
                self.assertEqual(request.url.path, "/rest/v1/price_watchlist")
                self.assertEqual(request.headers["authorization"], "Bearer verified-token")
                self.assertEqual(request.url.params["user_id"], f"eq.{user_id}")
                return httpx.Response(200, json=[item] if request.url.params["id"] == f"eq.{owned_watch}" else [])
            self.assertEqual(request.url.path, "/rest/v1/rpc/record_price_check")
            body = json.loads(request.content)
            self.assertEqual((body["p_watch_id"], body["p_user_id"], body["p_status"]),
                             (str(owned_watch), str(user_id), "manual"))
            item["last_price"] = body["p_price"]
            return httpx.Response(200, json=[item])

        with TestClient(create_app(settings, Store(settings, httpx.MockTransport(supabase)))) as client:
            headers = {"Authorization": "Bearer verified-token"}
            for watch_id, value, expected in [(other_watch, "90.00", 404), (owned_watch, "-1", 422), (owned_watch, "90.00", 200)]:
                result = client.patch(f"/api/price-watches/{watch_id}", json={"last_price": value}, headers=headers)
                self.assertEqual(result.status_code, expected, result.text)
            self.assertEqual(result.json()["last_price"], "90.00")

    def test_ciphertext_is_bound_to_user_and_field(self):
        cipher = VaultCipher("7a" * 32)
        user_id = uuid4()
        first = cipher.encrypt("test-token", user_id, "llm:gemini")
        self.assertNotEqual(first, cipher.encrypt("test-token", user_id, "llm:gemini"))
        self.assertEqual(cipher.decrypt(first, user_id, "llm:gemini"), "test-token")
        for owner, field in ((uuid4(), "llm:gemini"), (user_id, "imap")):
            with self.assertRaises(InvalidTag):
                cipher.decrypt(first, owner, field)

    def test_duplicate_csv_rows_have_distinct_but_repeatable_ids(self):
        content = (b"txn_date,entry_type,symbol_or_merchant,amount\n"
                   b"2026-12-01,expense,Groceries,200.01\n"
                   b"2026-12-01,expense,Groceries,200.01\n")
        first = parse_csv(content).rows
        self.assertNotEqual(first[0]["source_id"], first[1]["source_id"])
        self.assertEqual(first, parse_csv(content).rows)

    def test_fifo_anniversary_and_scope(self):
        content = (b"txn_date,entry_type,symbol_or_merchant,amount,account,side,units,asset_type,category,deduction\n"
                   b"2025-12-01,trade,STOCK,150,main,buy,3,listed_equity,,\n"
                   b"2026-12-01,trade,STOCK,90,main,sell,1,listed_equity,,\n"
                   b"2026-12-02,trade,STOCK,240,main,sell,3,listed_equity,,\n"
                   b"2026-12-02,expense,Premium,125.50,bank,,,,Health,80D\n"
                   b"2026-12-03,holding,STOCK,500,main,,5,,,\n"
                   b"2026-12-04,holding,STOCK,475,main,,5,,,\n")
        metrics = calculate(parse_csv(content).rows, date(2026, 12, 5), {"monthly_budget": "500"})
        self.assertEqual(metrics["budget"]["burn_pct"], "25.1")
        self.assertEqual(metrics["itr"]["stcg_inr"], "40")
        self.assertEqual(metrics["itr"]["ltcg_inr"], "60")
        self.assertEqual(metrics["itr"]["80D_inr"], "125.5")
        self.assertEqual(metrics["itr"]["unmatched_sales"], 1)
        self.assertEqual(metrics["portfolio"]["drawdowns"][0]["change_pct"], "-5")
        rules = [{"agent_domain": key, "rule_pattern": f"{key}-private", "rule_action": "summarize"} for key in DOMAINS]
        for domain in DOMAINS:
            payload = domain_payload(domain, metrics, rules)
            self.assertEqual([rule["pattern"] for rule in payload["rules"]], [f"{domain}-private"])
        self.assertEqual(set(domain_payload("budget", metrics, rules)["metrics"]), {"month", "categories_inr"})
        self.assertEqual(set(domain_payload("portfolio", metrics, rules)["metrics"]), {"drawdowns", "large_outflows"})

    def test_gmail_amount_merchant_and_ist_day(self):
        message = EmailMessage()
        message["Date"] = "Fri, 04 Dec 2026 20:15:00 +0000"
        message.set_content("INR 12,345.60 debited from your account at Big Store on 05 Dec. Balance INR 995.05")
        row, = parse_message(message.as_bytes(), "stable-id", "", date(2026, 12, 4))
        self.assertEqual(row["amount"], "12345.6")
        self.assertEqual(row["symbol_or_merchant"], "Big Store")
        self.assertEqual(row["txn_date"], "2026-12-05")
        self.assertEqual(row["source_id"], "stable-id")

    def test_upload_uses_verified_user_and_user_bearer(self):
        user_id = uuid4()
        settings = Settings("https://db.example.com", "sb_publishable_test", "sb_secret_test", "be" * 32, ())

        def supabase(request):
            self.assertEqual(request.headers["authorization"], "Bearer verified-token")
            self.assertEqual(request.headers["apikey"], "sb_publishable_test")
            if request.url.path == "/auth/v1/user":
                return httpx.Response(200, json={"id": str(user_id), "email": "test@example.com"})
            self.assertEqual(request.url.path, "/rest/v1/rpc/import_ledger")
            data = json.loads(request.content)
            self.assertEqual(data["p_user_id"], str(user_id))
            self.assertEqual(Decimal(data["p_entries"][0]["amount"]), Decimal("12.34"))
            return httpx.Response(200, json=1)

        with TestClient(create_app(settings, Store(settings, httpx.MockTransport(supabase)))) as client:
            self.assertEqual(client.get("/api/summary").status_code, 401)
            result = client.post("/api/uploads/csv", headers={"Authorization": "Bearer verified-token"},
                                 content=b"txn_date,entry_type,symbol_or_merchant,amount\n2026-12-04,expense,Bus,12.34\n")
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json(), {"imported": 1, "duplicates": 0, "warnings": []})

    def test_public_config_rejects_service_key(self):
        settings = Settings("https://db.example.com", "sb_secret_test", "", "", ())
        with TestClient(create_app(settings)) as client:
            response = client.get("/api/config")
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("sb_secret_test", response.text)

    def test_rule_batch_validates_all_rows_and_saves_in_paste_order(self):
        user_id = str(uuid4())
        settings = Settings("https://db.example.com", "sb_publishable_test", "sb_secret_test", "", ())
        inserts = []

        def supabase(request):
            self.assertEqual(request.headers["authorization"], "Bearer verified-token")
            if request.url.path == "/auth/v1/user":
                return httpx.Response(200, json={"id": user_id})
            self.assertEqual(request.url.path, "/rest/v1/agent_rules")
            self.assertEqual(request.method, "POST")
            inserts.append(json.loads(request.content))
            return httpx.Response(201) if len(inserts) == 1 else httpx.Response(409, json={"code": "23505"})

        headers = {"Authorization": "Bearer verified-token"}
        body = {"agent_domain": "budget", "rules": [
            {"rule_pattern": " Monthly spending ", "rule_action": "List the top categories in ₹."},
            {"rule_pattern": "Transfers", "rule_action": "Report them separately."},
        ]}
        with TestClient(create_app(settings, Store(settings, httpx.MockTransport(supabase)))) as client:
            rejected = {**body, "rules": [*body["rules"], {"rule_pattern": "Empty", "rule_action": " "}]}
            self.assertEqual(client.post("/api/rules/batch", json=rejected, headers=headers).status_code, 422)
            self.assertEqual(inserts, [])
            self.assertEqual(client.post("/api/rules/batch", json=body, headers=headers).status_code, 204)
            first, second = inserts[0]
            self.assertEqual([first["rule_pattern"], second["rule_pattern"]], ["Monthly spending", "Transfers"])
            self.assertEqual(first["rule_action"], "List the top categories in ₹.")
            self.assertLess(first["created_at"], second["created_at"])
            self.assertTrue(all(row["user_id"] == user_id and row["agent_domain"] == "budget" for row in inserts[0]))
            duplicate = client.post("/api/rules/batch", json=body, headers=headers)
            self.assertEqual(duplicate.status_code, 409)
            self.assertIn("unique When", duplicate.json()["detail"])

    def test_summary_reports_missing_app_schema(self):
        settings = Settings("https://db.example.com", "sb_publishable_test", "sb_secret_test", "", ())
        user_id = uuid4()

        def supabase(request):
            if request.url.path == "/auth/v1/user":
                return httpx.Response(200, json={"id": str(user_id), "email": "test@example.com"})
            self.assertEqual(request.url.path, "/rest/v1/ledger_entries")
            return httpx.Response(404, json={"code": "PGRST205", "message": "Could not find the table"})

        with TestClient(create_app(settings, Store(settings, httpx.MockTransport(supabase)))) as client:
            result = client.get("/api/summary", headers={"Authorization": "Bearer verified-token"})
            self.assertEqual(result.status_code, 503)
            self.assertIn("supabase/schema.sql", result.json()["detail"])
