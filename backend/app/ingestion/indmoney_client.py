import csv
import re
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import StringIO
from time import sleep

import httpx

from ..config import IST
from .statement_parser import decimal_text, entry, fingerprint

BASE_URLS = {
    "US": ("https://api.indmoneyglobal.com", "https://api.indmoney.com/global"),
    "IN": ("https://api.indstocks.com",),
}
READ_PATHS = {
    "US": {"holdings": "/v1/portfolio", "quotes": "/v1/market/quotes/ltp", "instruments": "/v1/market/instruments"},
    "IN": {"holdings": "/portfolio/holdings", "quotes": "/market/quotes/ltp", "instruments": "/market/instruments"},
}
TOKEN_ERRORS = {"api_authentication_failed", "TokenException"}
EXCHANGES_IN = {"NSE", "BSE"}


class IndmoneyError(RuntimeError):
    pass


class IndmoneyTokenExpired(IndmoneyError):
    pass


def token_expired(updated_at, now):
    if not updated_at:
        return False
    saved = datetime.fromisoformat(updated_at)
    expires = datetime.combine(saved.astimezone(IST).date() + timedelta(days=1), time(7), tzinfo=IST)
    return now >= expires


def nonnegative(value):
    result = Decimal(str(value))
    if not result.is_finite() or not 0 <= result < Decimal("1e20"):
        raise ValueError("invalid numeric value")
    return result


class IndmoneyClient:
    def __init__(self, client: httpx.Client, token: str):
        self.client = client
        self.token = token
        self.active_hosts = {}
        self.raw_token_hosts = set()

    def _get(self, market, resource, params=None):
        path = READ_PATHS[market][resource]
        hosts = (self.active_hosts[market],) if market in self.active_hosts else BASE_URLS[market]
        for host in hosts:
            def get(authorization):
                return self.client.get(host + path, params=params, headers={"Authorization": authorization},
                                       follow_redirects=False)

            try:
                authorization = self.token if host in self.raw_token_hosts else f"Bearer {self.token}"
                response = get(authorization)
                if response.status_code in (401, 403) and authorization != self.token:
                    # The broker also documents the unprefixed token format.
                    authorization = self.token
                    response = get(authorization)
                if response.status_code == 429:
                    wait = response.headers.get("Retry-After", "60")
                    sleep(min(int(wait), 60) if wait.isdecimal() else 60)
                    response = get(authorization)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                continue
            except httpx.HTTPError:
                raise IndmoneyError(f"The {market} broker API request could not complete.") from None
            if response.status_code in (401, 403):
                raise IndmoneyTokenExpired()
            if response.is_redirect or response.status_code in (404, 410):
                continue
            if not response.is_success:
                raise IndmoneyError(f"The {market} broker API returned HTTP {response.status_code}.")
            self.active_hosts[market] = host
            if authorization == self.token:
                self.raw_token_hosts.add(host)
            return response
        raise IndmoneyError(f"The {market} broker API is unavailable.")

    def _data(self, market, resource, params=None):
        response = self._get(market, resource, params)
        try:
            body = response.json(parse_float=Decimal)
            error = body.get("error")
            if isinstance(error, dict) and error.get("code") in TOKEN_ERRORS:
                raise IndmoneyTokenExpired()
            if body.get("status") != "success" and body.get("success") is not True:
                raise ValueError("unsuccessful API response")
            return body["data"]
        except (AttributeError, KeyError, ValueError, TypeError):
            raise IndmoneyError(f"The {market} broker API returned an invalid {resource} response.") from None

    def _us_holdings(self):
        holdings = []
        offset = 0
        while offset <= 10_000:
            page = self._data("US", "holdings", {"is_active": "true", "limit": 10, "offset": offset})
            if not isinstance(page, dict) or not isinstance(page.get("holdings"), list):
                break
            holdings.extend(page["holdings"])
            if page.get("has_more") is False:
                return holdings
            next_offset = page.get("next_offset")
            if page.get("has_more") is not True or type(next_offset) is not int or next_offset <= offset:
                break
            offset = next_offset
        raise IndmoneyError("The US broker API did not return a complete holdings list.")

    def _instruments(self, market):
        params = {"source": "equity"} if market == "IN" else None
        data = self._get(market, "instruments", params).text.lstrip("\ufeff")
        instruments = defaultdict(list)
        for row in csv.DictReader(StringIO(data)):
            instruments[row.get("SECURITY_ID")].append(row)
        return instruments

    def _quote_ids(self, market, holdings):
        instruments = None
        result = {}
        for holding in holdings:
            security_id = str(holding["security_id"])
            if not re.fullmatch(r"[0-9]{1,20}", security_id):
                raise ValueError("invalid security ID")
            if market == "US":
                region, currency = holding.get("region"), holding.get("currency")
                if not region or not currency:
                    if instruments is None:
                        instruments = self._instruments(market)
                    instrument, = instruments[security_id]
                    region, currency = instrument["REGION"], instrument["CURRENCY"]
                if region != "US" or currency != "USD":
                    continue
                quote_id = security_id
            else:
                exchange = holding.get("exchange")
                if exchange not in EXCHANGES_IN:
                    if instruments is None:
                        instruments = self._instruments(market)
                    matches = [row["EXCH"] for row in instruments[security_id]
                               if row.get("EXCH") in EXCHANGES_IN
                               and (row.get("ISIN") == holding["isin"] if holding.get("isin")
                                    else row.get("TRADING_SYMBOL") == holding.get("symbol"))]
                    exchange, = set(matches)
                quote_id = f"{exchange}_{security_id}"
            if quote_id in result:
                raise ValueError("duplicate holdings")
            result[quote_id] = holding
        return result

    def _latest_prices(self, market, identifiers):
        param = "security_ids" if market == "US" else "scrip-codes"
        prices = {}
        for index in range(0, len(identifiers), 1000):
            batch = identifiers[index:index + 1000]
            quotes = self._data(market, "quotes", {param: ",".join(batch)})
            for code in batch:
                quote = quotes[code]
                extended = quote.get("extended_price") if quote.get("session") in {"PRE", "POST"} else None
                price = nonnegative(extended if extended is not None else quote["live_price"])
                if not price:
                    raise ValueError("missing quote price")
                prices[code] = price
        return prices

    def fetch_snapshot(self, day, usd_inr_rate):
        try:
            raw_us = self._us_holdings()
            raw_in = self._data("IN", "holdings")
            if not isinstance(raw_in, list):
                raise ValueError("invalid Indian holdings list")
            active_us = [row for row in raw_us if row.get("is_active") is not False and nonnegative(row["quantity"])]
            active_in = [row for row in raw_in if nonnegative(row["total_qty"])]
            us = self._quote_ids("US", active_us)
            india = self._quote_ids("IN", active_in)
            rate = usd_inr_rate(day) if us else None
            if us and not rate:
                raise IndmoneyError("The USD to INR conversion rate was unavailable.")
            return [*self._normalize("US", us, day, rate), *self._normalize("IN", india, day, Decimal(1))]
        except (AttributeError, IndexError, InvalidOperation, KeyError, TypeError, ValueError):
            raise IndmoneyError("The broker API did not return complete holding and quote data.") from None

    def _normalize(self, market, holdings, day, rate):
        prices = self._latest_prices(market, sorted(holdings))
        for quote_id, price in prices.items():
            holding = holdings[quote_id]
            name = holding["symbol"].strip()
            if not name:
                raise ValueError("missing symbol")
            quantity = nonnegative(holding["quantity" if market == "US" else "total_qty"])
            average = nonnegative(holding["avg_price"])
            invested = holding.get("invested_amount")
            invested = nonnegative(invested) if invested is not None else quantity * average
            asset = f"{market}:{holding['security_id']}"
            value_inr = (quantity * price * rate).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
            yield entry("indmoney", "holding", name, value_inr, day, {
                "market": market, "asset_id": asset, "account": "indmoney", "currency": "USD" if market == "US" else "INR",
                "quantity": decimal_text(quantity), "units": decimal_text(quantity), "avg_price": decimal_text(average),
                "ltp": decimal_text(price), "invested_amount": decimal_text(invested), "fx_rate_inr": decimal_text(rate),
            }, fingerprint("indmoney", day.isoformat(), asset))
