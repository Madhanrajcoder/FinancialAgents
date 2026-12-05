import json
import re
import unittest
from datetime import date
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

import httpx
from fastapi.testclient import TestClient
from openpyxl import Workbook
from casparser.parsers.extract import Char, Line, Page

from backend.app.config import Settings
from backend.app.crypto import VaultCipher
from backend.app.ingestion.bank_statement import parse_bank_pages
from backend.app.ingestion.statement_files import import_document
from backend.app.ingestion.statement_parser import StatementReviewRequired
from backend.app.ingestion.statement_review import ai_review, balance_review, document_review
from backend.app.main import create_app
from backend.app.store import Store


class StatementReviewTests(unittest.TestCase):
    def test_local_review_recovers_rows_that_match_running_balances(self):
        source = [
            {"line": 1, "text": "Date | Details | Entries | Balance"},
            {"line": 2, "text": "04/12/2026 | First deposit | 1000.00 | 1000.00"},
            {"line": 3, "text": "05/12/2026 | Groceries | 125.00 | 875.00"},
            {"line": 4, "text": "05/12/2026 | Payroll | 500.00 | 1375.00"},
            {"line": 5, "text": "06/12/2026 | Illegible | 40.00 | 1250.00"},
        ]
        recovered = balance_review(source)
        self.assertEqual([(row["source_line"], row["entry_type"], row["amount"]) for row in recovered],
                         [(3, "expense", "125"), (4, "income", "500")])

    def test_bank_pdf_reads_two_line_headers_with_a_signed_amount_and_running_balance(self):
        def line(baseline, *cells):
            chars = [Char(char, x + 5 * offset, baseline, x + 5 * (offset + 1), baseline + 8)
                     for x, value in cells for offset, char in enumerate(value)]
            return Line(1, baseline, chars)

        page = Page(1, [
            line(710, (10, "Booking"), (112, "Transaction Details")),
            line(699, (10, "Date"), (310, "Amount"), (430, "Running Balance")),
            line(680, (10, "04/12/2026"), (112, "Groceries"), (310, "-125.00"), (430, "875.00")),
            line(660, (10, "05/12/2026"), (112, "Payroll"), (310, "500.00"), (430, "1375.00")),
        ])
        parsed = parse_bank_pages([page])
        self.assertEqual([(row["entry_type"], row["amount"]) for row in parsed.rows],
                         [("expense", "125"), ("income", "500")])

    def test_upload_returns_a_local_review_when_an_opened_pdf_needs_mapping(self):
        user_id = uuid4()
        settings = Settings("https://db.example.com", "sb_publishable_test", "sb_secret_test", "", ())

        def database(request):
            self.assertEqual(request.url.path, "/auth/v1/user")
            return httpx.Response(200, json={"id": str(user_id)})

        content = b"%PDF-example"
        draft = {"document_id": "test", "rows": [], "source": [{"line": 1, "text": "Extracted text"}], "warnings": []}
        with (patch("backend.app.main.import_document", side_effect=StatementReviewRequired("Review PDF columns.")),
              patch("backend.app.main.document_review", return_value=draft) as review,
              TestClient(create_app(settings, Store(settings, httpx.MockTransport(database)))) as client):
            result = client.post("/api/uploads/statement", content=content,
                                 headers={"Authorization": "Bearer sample-token", "X-Statement-Password": "test%20password"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["review"], {**draft, "warnings": ["Review PDF columns."]})
        review.assert_called_once_with(content, "test password")

    def test_import_excel_with_native_dates_and_ofx_without_a_model(self):
        book = Workbook()
        sheet = book.active
        sheet.append(["Transaction Date", "Particulars", "Debit Amt", "Credit Amt", "Balance"])
        sheet.append([date(2026, 12, 4), "Grocery", 125, None, 875])
        sheet.append([date(2026, 12, 5), "Payroll", None, 500, 1375])
        raw = BytesIO()
        book.save(raw)
        rows = import_document(raw.getvalue(), "").rows
        self.assertEqual([(row["txn_date"], row["entry_type"], row["amount"]) for row in rows],
                         [("2026-12-04", "expense", "125"), ("2026-12-05", "income", "500")])
        ofx = (b"OFXHEADER:100\n<OFX><STMTTRN><DTPOSTED>20261205000000<TRNAMT>-29.90"
               b"<NAME>Local shop<FITID>sample</STMTTRN></OFX>")
        row, = import_document(ofx, "").rows
        self.assertEqual((row["entry_type"], row["amount"]), ("expense", "29.9"))

    def test_upload_zerodha_holdings_with_incorrect_sheet_dimensions(self):
        book = Workbook()
        equity = book.active
        equity.title = "Equity"
        combined = book.create_sheet("Combined")
        for sheet in (equity, combined):
            sheet.append([None, "Client ID", "TEST123"])
            sheet.append([None, f"{sheet.title} Holdings Statement as on 2026-12-04"])
            sheet.append([None, "Present Value", 625.5])
            sheet.append([None, "Symbol", "ISIN", "Quantity Available", "Quantity Discrepant",
                          "Quantity Pledged (Margin)", "Quantity Pledged (Loan)", "Previous Closing Price"])
            sheet.append([None, "TEST STOCK", "INE000A01001", 4, 2, 1, 0, 125.1])
        raw = BytesIO()
        book.save(raw)
        broken = BytesIO()
        with ZipFile(raw) as original, ZipFile(broken, "w") as export:
            for name in original.namelist():
                data = original.read(name)
                if name.startswith("xl/worksheets/sheet"):
                    data = re.sub(rb'<dimension ref="[^"]+"', b'<dimension ref="A1:A1"', data)
                export.writestr(name, data)

        user_id = uuid4()
        settings = Settings("https://db.example.com", "sb_publishable_test", "sb_secret_test", "", ())
        source_ids = set()

        def database(request):
            if request.url.path == "/auth/v1/user":
                return httpx.Response(200, json={"id": str(user_id)})
            self.assertEqual(request.url.path, "/rest/v1/rpc/import_ledger")
            payload = json.loads(request.content)
            self.assertEqual(payload["p_user_id"], str(user_id))
            row, = payload["p_entries"]
            self.assertEqual((row["source"], row["entry_type"], row["txn_date"], row["amount"]),
                             ("kite", "holding", "2026-12-04", "625.5"))
            self.assertEqual(row["metadata"]["asset_id"], "INE000A01001")
            self.assertEqual(row["metadata"]["units"], "5")
            self.assertNotEqual(row["metadata"]["account"], "TEST123")
            imported = int(row["source_id"] not in source_ids)
            source_ids.add(row["source_id"])
            return httpx.Response(200, json=imported)

        with TestClient(create_app(settings, Store(settings, httpx.MockTransport(database)))) as client:
            for imported in (1, 0):
                response = client.post("/api/uploads/statement", content=broken.getvalue(),
                                       headers={"Authorization": "Bearer sample-token"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), {"imported": imported, "duplicates": 1 - imported, "warnings": []})

    def test_review_redacts_identifiers_and_rejects_unverified_model_data(self):
        text = (b"Account No: 123456789123\nTxn date, Description, Debit, Balance\n"
                b"5 Dec 2026, Shop contact@example.com, 125.50, 874.50\n"
                b"6 Dec 2026, Grocery, 34.50, 840.00\n")
        document = document_review(text, "")
        self.assertNotIn("123456789123", str(document))
        self.assertNotIn("contact@example.com", str(document))
        model_answer = """[
            {"line":2,"txn_date":"2026-12-05","entry_type":"expense","amount":"125.50","description":"Shop"},
            {"line":3,"txn_date":"2026-12-06","entry_type":"expense","amount":"700.00","description":"Grocery"}
        ]"""
        with patch("backend.app.ingestion.statement_review.model_text", return_value=model_answer) as model:
            review = ai_review(document, "gemini", "model", "test-key")
        candidate, = review["rows"]
        self.assertEqual(candidate["amount"], "125.5")
        self.assertTrue(any("unverified" in warning for warning in review["warnings"]))
        payload = model.call_args.args[-2]
        self.assertNotIn("contact@example.com", str(payload))

    def test_native_unknown_layout_can_open_review_without_writing_to_ledger(self):
        user_id = uuid4()
        settings = Settings("https://db.example.com", "sb_publishable_test", "sb_secret_test", "ab" * 32, ())
        cipher = VaultCipher(settings.master_key)
        def database(request):
            if request.url.path == "/auth/v1/user":
                return httpx.Response(200, json={"id": str(user_id)})
            self.assertEqual(request.url.path, "/rest/v1/user_vault")
            return httpx.Response(200, json=[{"llm_provider": "gemini", "llm_model": "model",
                                              "encrypted_llm_key": cipher.encrypt("test-key", user_id, "llm:gemini")}])

        data = b"Date | Shop | Debit\n2026-12-05 | Small Shop | 10.00"
        reply = '[{"line":2,"txn_date":"2026-12-05","entry_type":"expense","amount":"10.00","description":"Small Shop"}]'
        with (patch("backend.app.ingestion.statement_review.model_text", return_value=reply),
              TestClient(create_app(settings, Store(settings, httpx.MockTransport(database)))) as client):
            headers = {"Authorization": "Bearer sample-token"}
            self.assertEqual(client.post("/api/uploads/statement", content=data, headers=headers).status_code, 422)
            manual = client.post("/api/uploads/review", content=data, headers=headers)
            self.assertEqual(manual.status_code, 200, manual.text)
            self.assertEqual(manual.json()["rows"], [])
            assisted = client.post("/api/uploads/ai-review", content=data, headers=headers)
            self.assertEqual(assisted.status_code, 200, assisted.text)
            self.assertEqual(assisted.json()["rows"][0]["amount"], "10")
