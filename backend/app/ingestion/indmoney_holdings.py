import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import httpx

from .statement_parser import MAX_ROWS, Statement, StatementError, decimal_text, entry, fingerprint

HEADERS = {"symbol", "name", "quantity", "($) cost price", "($) invested value",
           "($) market price", "($) market value", "($) unrealized returns", "broker"}
RATE_URL = "https://api.frankfurter.dev/v2/rate/usd/inr"


class StatementExchangeRateRequired(StatementError):
    pass


def heading(value):
    return " ".join(value.split()).casefold()


def holdings_sheet(sheets):
    return next((rows for rows in sheets if rows and heading(rows[0][0]) == "holdings details"
                 and any(heading(row[0]) == "as of date" for row in rows[:10])), None)


def native_amount(value, *, signed=False):
    result = Decimal(value.strip().replace(",", ""))
    if (not result.is_finite() or abs(result) >= Decimal("1e20") or result.as_tuple().exponent < -18
            or (result < 0 and not signed)):
        raise ValueError("invalid amount")
    return result


def fetch_reference_rate(day):
    response = httpx.get(RATE_URL, params={"date": day.isoformat()}, timeout=6, follow_redirects=False)
    response.raise_for_status()
    result = response.json(parse_float=Decimal)
    if (result["base"], result["quote"]) != ("USD", "INR"):
        raise ValueError("unexpected exchange rate pair")
    observed = date.fromisoformat(result["date"])
    rate = native_amount(str(result["rate"]))
    if not rate or not day - timedelta(days=14) <= observed <= day:
        raise ValueError("invalid exchange rate or date")
    return rate, observed, "Frankfurter"


def conversion_rate(day, supplied):
    if supplied is not None:
        try:
            if re.fullmatch(r"\d{1,8}(?:\.\d{1,8})?", supplied.strip()):
                rate = native_amount(supplied)
                if rate > 0:
                    return rate, None, "manual"
        except (InvalidOperation, ValueError):
            pass
        raise StatementExchangeRateRequired(f"Enter a positive USD-to-INR rate for the {day} holdings report.")
    try:
        return fetch_reference_rate(day)
    except (httpx.HTTPError, InvalidOperation, KeyError, TypeError, ValueError):
        raise StatementExchangeRateRequired(
            f"The workbook was read. Enter a USD-to-INR rate for the {day} holdings report to finish importing."
        ) from None


def holding_record(row, header):
    cells = dict(zip(header, row))
    symbol = cells["symbol"].strip().upper()
    broker = cells["broker"].strip()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,27}", symbol) or not broker or not cells["name"].strip():
        raise ValueError("invalid holding identity")
    units = native_amount(cells["quantity"])
    avg_price = native_amount(cells["($) cost price"])
    invested = native_amount(cells["($) invested value"])
    price = native_amount(cells["($) market price"])
    value = native_amount(cells["($) market value"])
    returns = native_amount(cells["($) unrealized returns"], signed=True)
    if (not units and value) or abs(value - invested - returns) > Decimal("0.10"):
        raise ValueError("the market, invested and returns values do not reconcile")
    return symbol, cells["name"].strip(), broker, units, avg_price, invested, price, value, returns


def parse_indmoney_holdings(sheets, *, usd_inr=None):
    rows = holdings_sheet(sheets)
    if rows is None:
        return None
    for index, row in enumerate(rows[:30]):
        header = list(map(heading, row))
        if HEADERS <= set(header) and len(header) == len(set(header)):
            break
    else:
        raise StatementError("The INDmoney holdings workbook is missing its USD holdings columns.")
    try:
        preamble = {heading(row[0]): row[1].strip() for row in rows[:index] if len(row) >= 2}
        day = date.fromisoformat(preamble["as of date"])
        account_number = preamble["account number"]
        if not account_number:
            raise ValueError("missing account number")
    except (KeyError, ValueError):
        raise StatementError("Check the date, account and USD columns in the INDmoney holdings workbook.") from None

    records = []
    seen = set()
    for record, row in enumerate(rows[index + 1:], start=1):
        if heading(row[0]).startswith("disclaimer"):
            break
        if heading(row[0]) in {"total", "grand total"}:
            continue
        try:
            holding = holding_record(row, header)
            identity = (holding[0], holding[2].casefold())
            if identity in seen:
                raise ValueError("duplicate holding")
            seen.add(identity)
            records.append(holding)
        except (InvalidOperation, KeyError, ValueError):
            raise StatementError(f"Check the symbol, quantity and USD values in INDmoney holdings record {record}.") from None
    if not records:
        raise StatementError("The INDmoney holdings workbook contains no positions to import.")
    if len(records) > MAX_ROWS:
        raise StatementError(f"A statement can contain up to {MAX_ROWS:,} holdings.")

    rate, observed, source = conversion_rate(day, usd_inr)
    entries = []
    for symbol, name, broker, units, avg_price, invested, price, value, returns in records:
        account = fingerprint("indmoney-us-holdings", account_number.casefold(), broker.casefold())
        asset = f"US:{symbol}"
        native = tuple(map(decimal_text, (units, avg_price, invested, price, value, returns)))
        # Changes in the reference rate alone must not duplicate a re-uploaded workbook.
        source_id = fingerprint("indmoney-us-holdings", account, asset, day.isoformat(), native)
        try:
            amount = (value * rate).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
            entries.append(entry("csv", "holding", name, amount, day, {
                "account": account, "asset_id": asset, "market": "US", "market_symbol": symbol, "currency": "USD",
                "units": native[0], "avg_price": native[1], "invested_amount": native[2], "ltp": native[3],
                "market_value_usd": native[4], "unrealized_returns_usd": native[5],
                "fx_rate_inr": decimal_text(rate), "fx_source": source,
                "fx_as_of": observed.isoformat() if observed else None,
            }, source_id))
        except (InvalidOperation, ValueError):
            message = f"The USD-to-INR conversion for the {day} holdings report exceeds the supported amount."
            if usd_inr is not None:
                raise StatementExchangeRateRequired(message) from None
            raise StatementError(message) from None

    provenance = f"reference rate dated {observed} from {source}" if observed else "rate you entered"
    return Statement(entries, [f"INDmoney holdings dated {day}. INR values use the USD-to-INR {provenance}."])
