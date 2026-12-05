import json
import unittest
from datetime import date
from io import BytesIO
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from openpyxl import Workbook

from backend.app.config import Settings
from backend.app.engines.math_engine import month_totals, tax_totals
from backend.app.engines.spending import group_spending
from backend.app.ingestion.statement_files import import_document
from backend.app.ingestion.statement_parser import StatementError
from backend.app.main import create_app
from backend.app.store import Store


def tax_workbook(short_gain=-12):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "US Stocks"
    sheet.append(["Client Name:", "Sample Account"])
    sheet.append(["Client PAN:", "ABCDE1234F"])
    sheet.append(["Tax Year:", "2026-27"])
    sheet.append(["US Stocks Summary"])
    sheet.append(["Particulars", "Details", "Amount (INR)"])
    sheet.append(["Capital Gain", None, 38])
    for title, purchased, sale, cost, gain in [
        ("Short-term", "2026-07-01", 90, 100, short_gain),
        ("Long-term", "2023-07-01", 152, 100, 50),
    ]:
        sheet.append([title + " (Categorised as Income from Capital Gains)"])
        sheet.append(["Name of Stock", "Sell date", "Purchase date", "Qty sold", "Per unit (in US$)", None,
                      "Total (in US$)", None, "Expense (in US$)", None, "Exchange Rate", None,
                      "Total (in INR)", None, "Expense (in INR)", None, "Taxable Gains/Losses", "Broker name"])
        sheet.append([None, None, None, None, "Sell Value", "Purchase Value", "Sell Value", "Purchase Value",
                      "On Sale of Shares", "On Purchase of Shares", "Sell Date", "Purchase Date",
                      "Sell Value", "Purchase Value", "On Sale of Shares", "On Purchase of Shares"])
        sheet.append(["Gains"])
        sheet.append(["-"] * 18)
        sheet.append(["Losses"])
        sheet.append(["EXAMPLE", "2026-11-20", purchased, 0.25, 1, 2, 3, 4, 0, 0, 80, 80, sale, cost, 1, 1, gain, "Test Broker"])
        sheet.append(["Total", None, None, None, None, None, None, None, None, None, None, None, sale, cost, 1, 1, gain])
    sheet.append(["Dividend (Categorised as Income from Other Sources)"])
    sheet.append(["Name of the company", "Date Received", "Exchange Rates (SBI TT Buying Rates)", "Amount", None,
                  "Tax deducted", None, "Broker Name"])
    sheet.append([None, None, None, "US$", "INR", "US$", "INR"])
    sheet.append(["EXAMPLE", "2026-11-21", 80, 1, 80, 0.25, 20, "Test Broker"])
    sheet.append(["Total", None, None, 1, 80, 0.25, 20])
    sheet.append(["Interest (Categorised as Income from Other Sources)"])
    sheet.append(["Date Received", "Exchange Rates (SBI TT Buying Rates)", "Amount", None, "Broker Name"])
    sheet.append([None, None, "US$", "INR"])
    sheet.append(["2026-11-22", 80, 0.5, 40, "Test Broker"])
    sheet.append(["Total", None, 0.5, 40])
    workbook.create_sheet("Schedule FSI").append(["EXAMPLE", "ABCDE1234F", 120])
    raw = BytesIO()
    workbook.save(raw)
    return raw.getvalue()


class IndmoneyTaxImportTests(unittest.TestCase):
    def test_import_uses_reported_lots_and_keeps_tax_income_out_of_cash_budget(self):
        data = tax_workbook()
        rows = import_document(data, "").rows
        self.assertEqual(len(rows), 4)
        self.assertNotIn("ABCDE1234F", json.dumps(rows))
        self.assertNotIn("Sample Account", json.dumps(rows))
        self.assertEqual([(row["entry_type"], row["amount"]) for row in rows],
                         [("trade", "90"), ("trade", "152"), ("income", "80"), ("income", "40")])
        self.assertEqual([row["source_id"] for row in rows], [row["source_id"] for row in import_document(data, "").rows])

        day = date(2026, 11, 30)
        itr = tax_totals(rows, day, include_sales=True)
        self.assertEqual((itr["stcg_inr"], itr["ltcg_inr"], itr["unclassified_sales"], itr["unmatched_sales"]), ("0", "0", 0, 0))
        self.assertEqual(itr["us_stock_tax_report"], {
            "stcg_inr": "-12", "ltcg_inr": "50", "dividends_inr": "80", "interest_inr": "40",
            "withheld_inr": "20", "sale_lots": 2, "income_records": 2,
        })
        self.assertEqual(itr["matched_pnl_inr"], "38")
        self.assertEqual([sale["basis"] for sale in itr["sales"]], ["broker_tax_report", "broker_tax_report"])
        self.assertGreater(itr["sales"][1]["matched"][0]["min_holding_days"], 730)
        self.assertEqual(month_totals(rows, day, None)["income_inr"], "0")
        self.assertEqual(group_spending(rows[2:], {})["income_inr"], "0")

    def test_statement_endpoint_imports_and_deduplicates_the_report(self):
        user_id = str(uuid4())
        settings = Settings("https://db.example.com", "sb_publishable_test", "sb_secret_test", "", ())
        ids = set()

        def database(request):
            self.assertEqual(request.headers["authorization"], "Bearer sample-token")
            if request.url.path == "/auth/v1/user":
                return httpx.Response(200, json={"id": user_id})
            self.assertEqual(request.url.path, "/rest/v1/rpc/import_ledger")
            payload = json.loads(request.content)
            self.assertEqual(payload["p_user_id"], user_id)
            received = {row["source_id"] for row in payload["p_entries"]}
            inserted = len(received - ids)
            ids.update(received)
            return httpx.Response(200, json=inserted)

        headers = {"Authorization": "Bearer sample-token"}
        data = tax_workbook()
        with TestClient(create_app(settings, Store(settings, httpx.MockTransport(database)))) as client:
            rejected = client.post("/api/uploads/ai-review", content=data, headers=headers)
            self.assertEqual(rejected.status_code, 422)
            self.assertIn("Use Import statement", rejected.json()["detail"])
            for inserted in (4, 0):
                response = client.post("/api/uploads/statement", content=data, headers=headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["imported"], inserted)
                self.assertEqual(response.json()["duplicates"], 4 - inserted)

    def test_unreconciled_gain_fails_with_the_affected_section(self):
        with self.assertRaisesRegex(StatementError, "short-term detail row"):
            import_document(tax_workbook(short_gain=123), "")
