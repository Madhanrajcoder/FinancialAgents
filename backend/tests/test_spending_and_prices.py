import json
import unittest
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx

from backend.app.config import SmtpSettings
from backend.app.crypto import VaultCipher
from backend.app.engines.spending import analyze_spending
from backend.app.ingestion.statement_parser import parse_csv
from backend.app.ingestion.price_fetcher import ProductError, fetch_product_price, product_from_url, resolve_product_link
from backend.app.price_watch import deliver_pending_alerts


class SpendingAndPriceTests(unittest.TestCase):
    def test_amazon_share_links_resolve_without_fetching_external_redirects(self):
        seen = []

        def amazon(request):
            seen.append(request.url.host)
            self.assertEqual(request.url.host, "amzn.in")
            if request.url.path.endswith("external"):
                return httpx.Response(302, headers={"Location": "https://example.com/dp/B0D7Z8XYZ1"})
            return httpx.Response(301, headers={"Location": "https://www.amazon.in/product/dp/B0D7Z8XYZ1?tag=remove"})

        with httpx.Client(transport=httpx.MockTransport(amazon), follow_redirects=True) as client:
            product = resolve_product_link("https://amzn.in/d/example", client)
            self.assertEqual(product.url, "https://www.amazon.in/dp/B0D7Z8XYZ1")
            with self.assertRaisesRegex(ProductError, "Amazon India"):
                resolve_product_link("https://amzn.in/d/external", client)
        self.assertEqual(seen, ["amzn.in", "amzn.in"])

    def test_bank_export_imports_debits_and_credits_without_raw_identifiers(self):
        data = (b"HDFC Bank\nAccount No: 1234567890\n"
                b"Date,Narration,Chq/Ref No,Value Dt,Withdrawal Amt,Deposit Amt,Closing Balance\n"
                b"01/12/26,NETFLIX UPI 987654321,9988776655,01/12/26,499.00,,9501.00\n"
                b"02/12/26,SALARY,,,0,15000.00,24501.00\n")
        first = parse_csv(data).rows
        self.assertEqual(first, parse_csv(data).rows)
        self.assertEqual([(row["entry_type"], row["amount"]) for row in first],
                         [("expense", "499"), ("income", "15000")])
        self.assertEqual(first[0]["symbol_or_merchant"], "NETFLIX UPI")
        self.assertNotIn("9988776655", str(first))

    def test_spending_agents_keep_totals_deterministic_and_sanitize_inputs(self):
        user_id = uuid4()
        cipher = VaultCipher("ab" * 32)
        vault = {"encrypted_llm_key": cipher.encrypt("test-key", user_id, "llm:gemini"),
                 "llm_provider": "gemini", "llm_model": "model"}
        rows = [
            {"entry_type": "expense", "amount": "125.30", "symbol_or_merchant": "Test Bakery 123456789 UPIuser@example.com", "metadata": {}},
            {"entry_type": "expense", "amount": "9300", "symbol_or_merchant": "Self Transfer", "metadata": {}},
            {"entry_type": "income", "amount": "25000", "symbol_or_merchant": "Salary", "metadata": {}},
        ]
        with patch("backend.app.engines.spending.model_text", side_effect=['{"1":"Dining"}', "Reduce bakery visits."]) as model:
            result = analyze_spending(rows, "2026-12", vault, cipher, user_id, [])
        self.assertEqual(result["debits_inr"], "9425.3")
        self.assertEqual(result["tracked_spending_inr"], "125.3")
        self.assertEqual(result["suggestions"], "Reduce bakery visits.")
        self.assertEqual(model.call_args_list[0].args[-2]["merchants"], {"1": "Test Bakery"})
        self.assertNotIn("merchants", model.call_args_list[1].args[-2])

    def test_price_quote_accepts_only_the_matching_buyable_inr_offer(self):
        amazon = product_from_url("https://amazon.in/widget/dp/B0D7Z8XYZ1?tag=ignore")
        flipkart = product_from_url("https://flipkart.com/widget/p/itm12ab34cd56ef?pid=MOBGTAGPTB3VS24W&lid=ignore")
        self.assertEqual(amazon.url, "https://www.amazon.in/dp/B0D7Z8XYZ1")
        self.assertEqual(flipkart.url, "https://www.flipkart.com/widget/p/itm12ab34cd56ef?pid=MOBGTAGPTB3VS24W")
        for url in ("https://amazon.in.evil.example/dp/B0D7Z8XYZ1", "https://amazon.in@evil.example/dp/B0D7Z8XYZ1"):
            with self.assertRaises(ProductError):
                product_from_url(url)
        data = {"@type": "Product", "name": "Sample Product", "sku": flipkart.key,
                "offers": {"@type": "Offer", "price": 899.9, "priceCurrency": "INR", "availability": "InStock"}}

        def store_page(request):
            self.assertEqual(str(request.url), flipkart.url)
            return httpx.Response(200, text=f'<script type="application/ld+json">{json.dumps(data)}</script>')

        with httpx.Client(transport=httpx.MockTransport(store_page)) as client:
            self.assertEqual(fetch_product_price(client, flipkart.url).price, Decimal("899.90"))
            data["offers"]["availability"] = "OutOfStock"
            self.assertEqual(fetch_product_price(client, flipkart.url).status, "out_of_stock")
            data["sku"] = "DIFFERENTVARIANT"
            self.assertEqual(fetch_product_price(client, flipkart.url).status, "error")

    def test_price_quote_records_blocks_and_refuses_redirects(self):
        url = "https://www.amazon.in/dp/B0D7Z8XYZ1"
        markup = ('<span id="productTitle">Product</span><div id="corePrice_feature_div">'
                  '<span class="a-price a-text-price"><span class="a-offscreen">&#8377;1999</span></span>'
                  '<span class="a-price"><span class="a-offscreen">&#8377;899.00</span></span></div>')
        responses = iter([
            httpx.Response(200, text=markup),
            httpx.Response(403),
            httpx.Response(302, headers={"Location": "http://127.0.0.1/"}),
        ])

        def store_page(request):
            self.assertEqual(str(request.url), url)
            return next(responses)

        with httpx.Client(transport=httpx.MockTransport(store_page), follow_redirects=True) as client:
            self.assertEqual(fetch_product_price(client, url).price, Decimal("899.00"))
            self.assertEqual(fetch_product_price(client, url).status, "blocked")
            self.assertEqual(fetch_product_price(client, url).status, "error")

    def test_price_alert_uses_confirmed_recipient_and_claims_once(self):
        store = Mock()
        store.settings.smtp = SmtpSettings("smtp.example.com", 587, "alerts@example.com")
        smtp = Mock()
        watch = {"id": str(uuid4()), "user_id": str(uuid4()), "marketplace": "amazon",
                 "product_url": "https://www.amazon.in/dp/B0D7Z8XYZ1", "title": "Sample Product"}
        alert = {"id": str(uuid4()), "price": "899.90", "target_price": "1000.00"}
        current = "pending"

        def change(method, route, *, params, data, prefer):
            nonlocal current
            self.assertEqual(params["user_id"], f"eq.{watch['user_id']}")
            if params["status"] != f"eq.{current}":
                return []
            current = data["status"]
            return [alert]

        @contextmanager
        def connect(_sender):
            yield smtp

        store.request.side_effect = change
        store.get.return_value = [alert]  # A second runner raced and loaded the same pending alert.
        with patch("backend.app.price_watch.smtp_connection", new=connect):
            deliver_pending_alerts(store, watch, "account@example.com")
            deliver_pending_alerts(store, watch, "account@example.com")
        self.assertEqual(current, "sent")
        smtp.send_message.assert_called_once()
        message, = smtp.send_message.call_args.args
        self.assertEqual(message["To"], "account@example.com")
        self.assertIn("899.90", message.get_content())
