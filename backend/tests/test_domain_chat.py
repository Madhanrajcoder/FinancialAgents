import json
import unittest
from datetime import date, datetime, timedelta, timezone
from uuid import UUID, uuid4
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.crypto import VaultCipher
from backend.app.engines.agent_runner import AgentError
from backend.app.engines.chat_context import portfolio_context
from backend.app.main import create_app
from backend.app.store import IndmoneySnapshot, Store

DAY = date(2026, 12, 5)


def row(kind, name, day, amount, **metadata):
    return {"id": str(uuid4()), "entry_type": kind, "source": "csv", "txn_date": day, "amount": amount,
            "symbol_or_merchant": name, "metadata": metadata}


class DomainChatTests(unittest.TestCase):
    def setUp(self):
        self.users = {"first-token": str(uuid4()), "second-token": str(uuid4())}
        self.first = self.users["first-token"]
        self.second = self.users["second-token"]
        self.messages = []
        self.reads = []
        self.tick = 0
        self.settings = Settings("https://db.example.com", "sb_publishable_test", "sb_secret_test", "3b" * 32, ())
        cipher = VaultCipher(self.settings.master_key)
        self.vaults = {
            user_id: {"llm_provider": "gemini", "llm_model": "chat-model",
                      "encrypted_llm_key": cipher.encrypt("model-" + token, UUID(user_id), "llm:gemini"), "monthly_budget": "1000"}
            for token, user_id in self.users.items()
        }
        self.ledger = [
            row("expense", "Grocery transaction", "2026-11-03", "300", category="Food"),
            row("expense", "Ordinary expense", "2026-11-04", "100", category="Travel"),
            row("expense", "Tagged expense", "2026-10-04", "80", deduction="80C"),
            row("income", "Salary transfer", "2026-11-06", "1000", category="Salary"),
            row("holding", "ALPHA HOLDING", "2026-12-01", "4000"),
            row("holding", "ALPHA HOLDING", "2026-12-03", "3000"),
            row("holding", "BETA HOLDING", "2026-12-03", "1000"),
            row("trade", "EXAMPLE EQUITY", "2025-04-01", "100", side="buy", units="1", asset_type="listed_equity"),
            row("trade", "EXAMPLE EQUITY", "2026-09-01", "150", side="buy", units="1", asset_type="listed_equity"),
            row("trade", "EXAMPLE EQUITY", "2026-11-03", "400", side="sell", units="2", asset_type="listed_equity"),
        ]

    def database(self, request):
        path = request.url.path.removeprefix("/rest/v1/")
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if path == "/auth/v1/user":
            return httpx.Response(200, json={"id": self.users[token]})
        params = request.url.params
        if path == "user_vault":
            self.assertEqual(request.headers["apikey"], "sb_secret_test")
            vault = self.vaults.get(params["user_id"].removeprefix("eq."))
            return httpx.Response(200, json=[vault] if vault else [])
        user = self.users[token]
        if path.startswith("rpc/"):
            body = json.loads(request.content)
            self.assertEqual(user, body["p_user_id"])
            if path == "rpc/import_ledger":
                self.assertEqual(user, self.first)
                imported = [{**row, "id": str(uuid4())} for row in body["p_entries"]]
                self.ledger.extend(imported)
                return httpx.Response(200, json=len(imported))
            domain = body["p_domain"]
            self.assertIn(domain, {"budget", "portfolio", "itr"})
            thread = [item for item in self.messages if (item["user_id"], item["agent_domain"]) == (user, domain)]
            if path == "rpc/clear_domain_chat":
                self.messages = [item for item in self.messages if item not in thread]
                return httpx.Response(204)
            self.assertEqual(path, "rpc/append_chat_turn")
            if body["p_expected_head"] != (thread[-1]["id"] if thread else None):
                return httpx.Response(409, json={"code": "PT409"})
            result = []
            for role, prefix in [("user", "question"), ("assistant", "reply")]:
                self.tick += 1
                at = datetime(2026, 12, 5, tzinfo=timezone.utc) + timedelta(microseconds=self.tick)
                result.append({"id": body[f"p_{prefix}_id"], "role": role, "content": body[f"p_{prefix}"],
                               "user_id": user, "agent_domain": domain, "created_at": at.isoformat()})
            self.messages.extend(result)
            return httpx.Response(200, json=result)
        self.assertEqual(params["user_id"], f"eq.{user}")
        self.reads.append((path, user, dict(params)))
        if path == "chat_messages":
            domain = params["agent_domain"].removeprefix("eq.")
            matches = [item for item in self.messages if (item["user_id"], item["agent_domain"]) == (user, domain)]
            if "id" in params:
                ids = params["id"].removeprefix("in.(").removesuffix(")").split(",")
                matches = [item for item in matches if item["id"] in ids]
            return httpx.Response(200, json=[{key: item[key] for key in ("id", "role", "content", "created_at")}
                                            for item in reversed(matches[-int(params["limit"]):])])
        if path == "agent_rules":
            domain = params["agent_domain"].removeprefix("eq.")
            return httpx.Response(200, json=[{"agent_domain": domain, "rule_pattern": "Always",
                                             "rule_action": f"{token} {domain} rule"}])
        if path == "price_watchlist":
            return httpx.Response(200, json=[{"title": "Watched laptop", "target_price": 40000}])
        if path == "indmoney_snapshots":
            return httpx.Response(200, json=[])
        self.assertEqual(path, "ledger_entries")
        if params["offset"] != "0":
            return httpx.Response(200, json=[])
        types = params["entry_type"].removeprefix("in.(").removesuffix(")").removeprefix("eq.").split(",")
        matches = [item for item in self.ledger if item["entry_type"] in types] if user == self.first else []
        if "metadata->>deduction" in params:
            self.assertEqual(params["metadata->>deduction"], "in.(80C,80D)")
            matches = [item for item in matches if item["metadata"].get("deduction") in {"80C", "80D"}]
        return httpx.Response(200, json=sorted(matches, key=lambda item: item["txn_date"]))

    def client(self):
        return TestClient(create_app(self.settings, Store(self.settings, httpx.MockTransport(self.database))))

    def test_context_persistence_and_clear_are_separate_per_domain_and_user(self):
        first = {"Authorization": "Bearer first-token"}
        second = {"Authorization": "Bearer second-token"}
        sent = {}

        def completion(_client, _provider, _model, key, _system, payload, label, **_options):
            sent[(key, label)] = payload
            return "Scoped reply"

        with (self.client() as client,
              patch("backend.app.main.today_ist", return_value=DAY),
              patch("backend.app.engines.chat_context.fetch_holding_news", return_value=[{"title": "Portfolio headline"}]),
              patch("backend.app.engines.agent_runner.model_text", side_effect=completion) as model):
            request_id = str(uuid4())
            body = {"question": "Budget only", "request_id": request_id}
            budget_result = client.post("/api/chat/budget", json=body, headers=first)
            self.assertEqual(budget_result.status_code, 200, budget_result.text)
            self.assertEqual(client.post("/api/chat/budget", json=body, headers=first).json(), budget_result.json())
            self.assertEqual(model.call_count, 1)
            for domain in ("portfolio", "itr"):
                response = client.post(f"/api/chat/{domain}", json={"question": f"{domain} only"}, headers=first)
                self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(client.post("/api/chat/budget", json={"question": "Other account"}, headers=second).status_code, 200)
            self.assertEqual(client.post("/api/chat/budget", json={"question": "Budget follow-up"}, headers=first).status_code, 200)
            self.assertEqual(client.delete("/api/chat/budget/history", headers=first).status_code, 204)
            self.assertEqual(client.get("/api/chat/budget/history", headers=first).json()["messages"], [])
            self.assertEqual(client.get("/api/chat/budget/history", headers=second).json()["messages"][0]["content"], "Other account")
            for domain in ("portfolio", "itr"):
                self.assertEqual(client.get(f"/api/chat/{domain}/history", headers=first).json()["messages"][0]["content"],
                                 f"{domain} only")
        budget = sent[("model-first-token", "budget chat model")]
        november = next(month for month in budget["context"]["months"] if month["month"] == "2026-11")
        self.assertEqual(november["categories"][0], {"category": "Food", "spent_inr": "300", "share_pct": "75"})
        self.assertEqual(budget["history"][0]["content"], "Budget only")
        self.assertIn("Watched laptop", str(budget))
        self.assertNotIn("ALPHA HOLDING", str(budget))
        self.assertNotIn("Budget only", str(sent[("model-second-token", "budget chat model")]))
        portfolio = sent[("model-first-token", "portfolio chat model")]
        self.assertEqual(portfolio["history"], [])
        self.assertEqual(portfolio["rules"], [{"pattern": "Always", "action": "first-token portfolio rule"}])
        self.assertEqual(portfolio["context"]["uploaded"]["positions"][0]["weight_pct"], "75")
        self.assertEqual(portfolio["context"]["uploaded"]["largest_drawdown"]["change_pct"], "-25")
        self.assertEqual(portfolio["context"]["realized_trade_results"][0]["matched_pnl_inr"], "150")
        self.assertNotIn("Watched laptop", str(portfolio))
        itr = sent[("model-first-token", "itr chat model")]["context"]
        current = itr["tax_periods"][0]
        self.assertEqual((current["stcg_inr"], current["ltcg_inr"], current["80C_inr"]), ("50", "100", "80"))
        self.assertEqual([lot["classification"] for lot in current["sales"][0]["matched"]], ["LTCG", "STCG"])
        self.assertNotIn("Portfolio headline", str(itr))
        self.assertNotIn("Ordinary expense", str(itr))

    def test_requires_auth_valid_domain_and_key_and_does_not_save_failed_turns(self):
        headers = {"Authorization": "Bearer first-token"}
        with (self.client() as client,
              patch("backend.app.main.answer_domain_chat", side_effect=AgentError("Model unavailable"))):
            self.assertEqual(client.get("/api/chat/budget/history").status_code, 401)
            self.assertEqual(client.post("/api/chat/other", json={"question": "test"}, headers=headers).status_code, 422)
            self.assertEqual(client.post("/api/chat/budget", json={"question": "test"}, headers=headers).status_code, 502)
            self.assertEqual(self.messages, [])
            self.vaults.clear()
            response = client.post("/api/chat/budget", json={"question": "test"}, headers=headers)
            self.assertEqual(response.status_code, 422)
            self.assertIn("model API key in Vault", response.json()["detail"])

    def test_two_statement_uploads_feed_scoped_budget_and_itr_guidance(self):
        self.ledger.clear()
        headers = {"Authorization": "Bearer first-token"}
        columns = "txn_date,entry_type,symbol_or_merchant,amount,category,deduction\n"
        files = [
            columns + "2026-11-05,expense,Uber,250,,\n2026-11-09,expense,Studio ABCDE1234F,700,,\n",
            columns + "2026-11-18,income,Salary,2000,Salary,\n2026-11-19,expense,Health premium,500,,80D\n",
        ]
        responses = {}

        def reply(domain, _provider, _model, _key, _question, context, _history, _rules):
            responses[domain] = context
            return "Suggested next steps"

        with (self.client() as client, patch("backend.app.main.today_ist", return_value=DAY),
              patch("backend.app.main.answer_domain_chat", side_effect=reply)):
            for document in files:
                response = client.post("/api/uploads/statement", content=document.encode(), headers=headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["imported"], 2)
            for domain, question in (("budget", "Make my budget categories"), ("itr", "Guide me through ITR filing")):
                response = client.post(f"/api/chat/{domain}", headers=headers, json={"question": question})
                self.assertEqual(response.status_code, 200, response.text)

        budget = responses["budget"]
        self.assertEqual(budget["latest_imported_month"], "2026-11")
        november = next(month for month in budget["months"] if month["month"] == "2026-11")
        totals = {category["category"]: category["spent_inr"] for category in november["categories"]}
        self.assertEqual(totals["Transport"], "250")
        self.assertIn({"month": "2026-11", "description": "Studio", "spent_inr": "700"}, budget["uncategorized_labels_for_suggestions"])
        self.assertNotIn("ABCDE1234F", str(budget))
        itr = responses["itr"]
        self.assertEqual(itr["tax_periods"][0]["80D_inr"], "500")
        self.assertEqual(itr["tax_periods"][0]["record_count"], 2)
        self.assertTrue(itr["indian_tax_reference"]["preparation_steps"])
        self.assertNotIn("Studio", str(itr))

    def test_clear_rejects_a_reply_based_on_the_previous_thread(self):
        headers = {"Authorization": "Bearer first-token"}
        with self.client() as client:
            with patch("backend.app.main.answer_domain_chat", return_value="First reply"):
                self.assertEqual(client.post("/api/chat/budget", json={"question": "Initial"}, headers=headers).status_code, 200)

            def answer_after_clear(*_args):
                self.assertEqual(client.delete("/api/chat/budget/history", headers=headers).status_code, 204)
                return "Stale reply"

            with patch("backend.app.main.answer_domain_chat", side_effect=answer_after_clear):
                result = client.post("/api/chat/budget", json={"question": "Follow-up"}, headers=headers)
            self.assertEqual(result.status_code, 409)
            self.assertEqual(client.get("/api/chat/budget/history", headers=headers).json()["messages"], [])

    def test_portfolio_keeps_uploaded_and_synced_holdings_separate(self):
        store = Mock()
        uploaded = row("holding", "MANUAL FUND", "2026-12-04", "2000")
        synced = row("holding", "INDMONEY STOCK", "2026-12-04", "5000", asset_id="US:7", account="indmoney",
                     market="US", quantity="2", units="2", ltp="30", invested_amount="50", fx_rate_inr="80")
        synced["source"] = "indmoney"
        store.pages.return_value = [uploaded]
        store.indmoney_snapshot.side_effect = [IndmoneySnapshot("2026-12-04", [synced]), None]
        with patch("backend.app.engines.chat_context.fetch_holding_news", return_value=[]) as news:
            context = portfolio_context(store, self.first, "first-token", DAY, {}, "What are my portfolio weights?")
        self.assertEqual(context["uploaded"]["positions"][0]["weight_pct"], "100")
        self.assertEqual(context["indmoney"]["positions"][0]["weight_pct"], "100")
        self.assertEqual(context["indmoney"]["positions"][0]["unrealized_pnl_inr"], "1000")
        store.indmoney_snapshot.assert_any_call(self.first, DAY, latest=True, token="first-token")
        news.assert_called_once_with([uploaded, synced], DAY)
