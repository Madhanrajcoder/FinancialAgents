import json
import unittest
from datetime import date
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from openpyxl import Workbook

from backend.app.config import Settings
from backend.app.engines.math_engine import portfolio_totals
from backend.app.ingestion.indmoney_holdings import RATE_URL, fetch_reference_rate
from backend.app.ingestion.statement_files import import_document
from backend.app.main import create_app
from backend.app.store import Store

DAY = date(2026, 12, 5)


def holdings_workbook(day=DAY):
    book = Workbook()
    sheet = book.active
    sheet.title = "Holdings Report"
    sheet.append(["Holdings Details"])
    sheet.append(["As Of Date", day])
    sheet.append(["Account Number", "TEST-ACCOUNT"])
    sheet.append(["Symbol", "Name", "Quantity", "($) Cost Price", "($) Invested Value", "($) Market Price",
                  "($) Market Value", "($) Unrealized Returns", "Broker"])
    sheet.append(["DEMO", "Example stock", 0.625, 96.000000001, 60, 112, 70, 10, "Example broker"])
    sheet.append(["Disclaimer:-"])
    sheet.append(["* Statement note"])
    raw = BytesIO()
    book.save(raw)
    return raw.getvalue()


class IndmoneyHoldingsImportTests(unittest.TestCase):
    def test_historical_reference_uses_only_the_report_date_and_validates_fallback_dates(self):
        request = httpx.Request("GET", RATE_URL)
        with patch("backend.app.ingestion.indmoney_holdings.httpx.get", return_value=httpx.Response(
            200, request=request, json={"base": "USD", "quote": "INR", "rate": 80.25, "date": "2026-12-04"}
        )) as get:
            self.assertEqual(fetch_reference_rate(DAY), (Decimal("80.25"), date(2026, 12, 4), "Frankfurter"))
        self.assertEqual(get.call_args.kwargs["params"], {"date": "2026-12-05"})
        with patch("backend.app.ingestion.indmoney_holdings.httpx.get", return_value=httpx.Response(
            200, request=request, json={"base": "USD", "quote": "INR", "rate": 80.25, "date": "2026-12-06"}
        )):
            with self.assertRaises(ValueError):
                fetch_reference_rate(DAY)

    def test_import_preserves_usd_values_and_uses_native_prices_for_comparison(self):
        with patch("backend.app.ingestion.indmoney_holdings.fetch_reference_rate",
                   return_value=(Decimal("80"), date(2026, 12, 4), "Frankfurter")):
            first, = import_document(holdings_workbook(), "").rows
        self.assertEqual((first["entry_type"], first["txn_date"], first["amount"]), ("holding", "2026-12-05", "5600"))
        self.assertNotIn("TEST-ACCOUNT", str(first))
        fields = ("market_symbol", "units", "avg_price", "market_value_usd", "ltp", "unrealized_returns_usd", "fx_as_of")
        self.assertEqual(tuple(first["metadata"][key] for key in fields),
                         ("DEMO", "0.625", "96.000000001", "70", "112", "10", "2026-12-04"))
        manual, = import_document(holdings_workbook(), "", usd_inr="95").rows
        self.assertEqual(first["source_id"], manual["source_id"])
        following, = import_document(holdings_workbook(date(2026, 12, 6)), "", usd_inr="95").rows
        metrics = portfolio_totals([first, following], date(2026, 12, 6), 3, 10000)
        self.assertEqual(metrics["positions"][0]["change_pct"], "0")
        self.assertEqual(metrics["positions"][0]["value_inr"], "6650")

    def test_upload_can_finish_with_a_manual_rate_when_the_provider_is_unavailable(self):
        user = str(uuid4())
        settings = Settings("https://db.example.com", "sb_publishable_test", "sb_secret_test", "", ())
        saved = []

        def database(request):
            self.assertEqual(request.headers["authorization"], "Bearer test-token")
            if request.url.path == "/auth/v1/user":
                return httpx.Response(200, json={"id": user})
            self.assertEqual(request.url.path, "/rest/v1/rpc/import_ledger")
            data = json.loads(request.content)
            self.assertEqual(data["p_user_id"], user)
            saved.extend(data["p_entries"])
            return httpx.Response(200, json=1)

        headers = {"Authorization": "Bearer test-token"}
        body = holdings_workbook()
        with (TestClient(create_app(settings, Store(settings, httpx.MockTransport(database)))) as client,
              patch("backend.app.ingestion.indmoney_holdings.fetch_reference_rate", side_effect=httpx.ConnectError("offline"))):
            result = client.post("/api/uploads/statement", headers=headers, content=body)
            self.assertEqual(result.status_code, 422, result.text)
            self.assertEqual(result.json()["code"], "statement_usd_inr_required")
            self.assertFalse(saved)
            review = client.post("/api/uploads/ai-review", headers=headers, content=body)
            self.assertEqual(review.status_code, 422)
            self.assertIn("Use Import statement", review.json()["detail"])
            result = client.post("/api/uploads/statement", headers={**headers, "X-Statement-USD-INR": "80.5"}, content=body)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["imported"], 1)
        holding, = saved
        self.assertEqual((holding["amount"], holding["metadata"]["fx_source"]), ("5635", "manual"))
