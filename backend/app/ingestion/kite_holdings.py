import re
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from .statement_parser import MAX_ROWS, Statement, StatementError, assign_ids, decimal_text, entry, fingerprint, number

TITLE = re.compile(r"(Equity|Mutual Funds|Combined) Holdings Statement as on\s+(.+)", re.I)
ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]")
REQUIRED_COLUMNS = {"symbol", "isin", "quantity available", "previous closing price"}
PLEDGED_COLUMNS = ("quantity pledged (margin)", "quantity pledged (loan)")


def holding_section(rows, report_date):
    for offset, row in enumerate(rows[:60]):
        columns = [value.strip().casefold() for value in row]
        if REQUIRED_COLUMNS <= set(columns):
            break
    else:
        raise StatementError("The Zerodha holdings export is missing its symbol, ISIN, quantity or closing price columns.")

    summary = {}
    for row in rows[:offset]:
        cells = [value.strip() for value in row if value.strip()]
        if len(cells) >= 2:
            summary[cells[0].casefold()] = cells[1]
    client = summary.get("client id")
    if not client:
        raise StatementError("The Zerodha holdings export is missing its Client ID.")
    try:
        day = date.fromisoformat(report_date)
    except ValueError:
        raise StatementError("The Zerodha holdings export has an invalid statement date.") from None
    account = fingerprint("kite-holdings-account", client.casefold())

    holdings = []
    for record, row in enumerate(rows[offset + 1:], start=1):
        cells = dict(zip(columns, row))
        try:
            name, isin = cells.get("symbol", "").strip(), cells.get("isin", "").strip().upper()
            if not name or not ISIN.fullmatch(isin):
                raise ValueError("invalid holding identity")
            units = number(cells.get("quantity available", "")) + sum(
                number(cells.get(label, "").strip() or "0") for label in PLEDGED_COLUMNS
            )
            price = number(cells.get("previous closing price", "").strip() or ("0" if not units else ""))
            value = (units * price).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
            holdings.append(entry("kite", "holding", name, value, day,
                                  {"account": account, "asset_id": isin, "units": decimal_text(units)}))
        except (InvalidOperation, ValueError):
            raise StatementError(f"Check the symbol, ISIN, quantities and closing price in Zerodha holdings record {record}.") from None

    reported_value = summary.get("present value")
    if reported_value is not None:
        try:
            calculated_value = sum(Decimal(holding["amount"]) for holding in holdings)
            # Allow for a closing value rounded to the nearest paise on each line.
            if abs(number(reported_value) - calculated_value) > Decimal("0.005") * (len(holdings) + 1):
                raise ValueError("holdings total does not match")
        except (InvalidOperation, ValueError):
            raise StatementError("The Zerodha holdings do not add up to the export's Present Value. Check the quantities and closing prices.") from None
    return holdings


def parse_kite_holdings(sheets):
    reports = []
    for rows in sheets:
        title = next((match for row in rows[:60] for cell in row if (match := TITLE.fullmatch(cell.strip()))), None)
        if title:
            reports.append((title[1].casefold(), title[2], rows))
    if not reports:
        return None

    # Combined repeats the individual sections in Console's XLSX export.
    combined = [report for report in reports if report[0] == "combined"]
    holdings = {}
    for _, report_date, rows in combined or reports:
        for holding in holding_section(rows, report_date):
            metadata = holding["metadata"]
            key = (metadata["account"], metadata["asset_id"], holding["txn_date"])
            if key in holdings and holdings[key] != holding:
                raise StatementError("The Zerodha workbook has conflicting holdings for the same ISIN and statement date.")
            holdings[key] = holding
    if not holdings:
        raise StatementError("This Zerodha statement contains no holdings to import.")
    if len(holdings) > MAX_ROWS:
        raise StatementError(f"A statement can contain up to {MAX_ROWS:,} holdings.")
    rows = list(holdings.values())
    assign_ids(rows)
    return Statement(rows, [])
