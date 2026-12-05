from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from .statement_parser import MAX_ROWS, Statement, StatementError, assign_ids, decimal_text, entry, number

TAX_REPORT = "indmoney_us_tax"
SECTIONS = {"short-term": "STCG", "long-term": "LTCG", "dividend": "Foreign dividends", "interest": "Foreign interest"}
EMPTY_CELLS = {"", "-", "--", "–", "—"}


def label(value):
    return " ".join(value.strip().casefold().split())


def is_us_tax_report(row):
    return row["metadata"].get("report") == TAX_REPORT


def us_tax_sheet(sheets):
    return next((rows for rows in sheets
                 if any(label(row[0]) == "us stocks summary" for row in rows[:30])
                 and any(label(row[0]).startswith("tax year") for row in rows[:20])), None)


def reported_number(value, *, signed=False):
    parsed = Decimal(value.strip().replace(",", ""))
    return number(parsed.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP), signed=signed)


def sale_columns(header, details):
    total = header.index("total (in inr)")
    fees = header.index("expense (in inr)")
    if details[total:total + 2] != ["sell value", "purchase value"] or details[fees:fees + 2] != [
        "on sale of shares", "on purchase of shares",
    ]:
        raise ValueError("missing INR columns")
    return {"name": header.index("name of stock"), "date": header.index("sell date"),
            "acquired": header.index("purchase date"), "quantity": header.index("qty sold"),
            "proceeds": total, "cost": total + 1, "sale_fee": fees, "purchase_fee": fees + 1,
            "gain": header.index("taxable gains/losses"), "broker": header.index("broker name")}


def income_columns(header, details, section):
    amount = header.index("amount")
    if details[amount:amount + 2] != ["us$", "inr"]:
        raise ValueError("missing INR column")
    columns = {"date": header.index("date received"), "gross": amount + 1, "broker": header.index("broker name")}
    if section == "dividend":
        withheld = header.index("tax deducted")
        if details[withheld:withheld + 2] != ["us$", "inr"]:
            raise ValueError("missing withholding column")
        columns.update(name=header.index("name of the company"), withheld=withheld + 1)
    return columns


def sale_entry(cells, classification):
    sold_on = date.fromisoformat(cells["date"])
    acquired_on = date.fromisoformat(cells["acquired"])
    quantity = reported_number(cells["quantity"])
    if not cells["name"] or not quantity or acquired_on > sold_on:
        raise ValueError("invalid sale identity or dates")
    proceeds = reported_number(cells["proceeds"])
    cost = reported_number(cells["cost"])
    fees = sum((reported_number(cells[key]) for key in ("purchase_fee", "sale_fee")
                if cells[key] not in EMPTY_CELLS), Decimal(0))
    gain = reported_number(cells["gain"], signed=True)
    if abs(proceeds - cost - fees - gain) > Decimal("0.03"):
        raise ValueError("reported gain does not reconcile")
    return entry("csv", "trade", cells["name"], proceeds, sold_on, {
        "report": TAX_REPORT, "market": "US", "side": "sell", "units": decimal_text(quantity),
        "asset_type": "us_stock", "broker": cells["broker"], "acquired_on": acquired_on.isoformat(),
        "reported_classification": classification, "reported_cost_inr": decimal_text(cost),
        "reported_fees_inr": decimal_text(fees), "reported_gain_inr": decimal_text(gain),
    })


def income_entry(cells, category):
    day = date.fromisoformat(cells["date"])
    gross = reported_number(cells["gross"])
    withheld = cells.get("withheld", "")
    withheld = reported_number(withheld) if withheld not in EMPTY_CELLS else Decimal(0)
    return entry("csv", "income", cells.get("name") or "US stock interest", gross, day, {
        "report": TAX_REPORT, "market": "US", "category": category, "broker": cells["broker"],
        "tax_withheld_inr": decimal_text(withheld),
    })


def parse_section(rows, section):
    capital_gain = section in {"short-term", "long-term"}
    header_label = "name of stock" if capital_gain else "name of the company" if section == "dividend" else "date received"
    try:
        index = next(index for index, row in enumerate(rows) if label(row[0]) == header_label)
        header, details = [list(map(label, row)) for row in rows[index:index + 2]]
        columns = sale_columns(header, details) if capital_gain else income_columns(header, details, section)
    except (StopIteration, ValueError):
        raise StatementError(f"The INDmoney US tax report has missing or changed {section} columns. Download a fresh XLSX export.") from None

    entries = []
    for count, row in enumerate(rows[index + 2:], start=1):
        first = label(row[0])
        if first == "total":
            return entries
        if all(value.strip() in EMPTY_CELLS for value in row) or (len(row) == 1 and first in {"gains", "losses"}):
            continue
        cells = {key: row[col].strip() if col < len(row) else "" for key, col in columns.items()}
        try:
            reader = sale_entry if capital_gain else income_entry
            entries.append(reader(cells, SECTIONS[section]))
        except (ValueError, InvalidOperation):
            raise StatementError(f"Check the INDmoney US tax report's {section} detail row {count}. The dates or INR amounts could not be verified.") from None
    raise StatementError(f"The INDmoney US tax report's {section} section is missing its total row.")


def parse_indmoney_tax(sheets):
    rows = us_tax_sheet(sheets)
    if rows is None:
        return None
    sections = []
    for offset, row in enumerate(rows):
        title = label(row[0]).split(" (", 1)[0]
        if len(row) == 1 and title in SECTIONS:
            sections.append((offset, title))
    entries = []
    for index, (offset, name) in enumerate(sections):
        end = sections[index + 1][0] if index + 1 < len(sections) else len(rows)
        entries.extend(parse_section(rows[offset + 1:end], name))
    if not entries:
        raise StatementError("This INDmoney US tax report has no sale, dividend, or interest detail rows to import.")
    if len(entries) > MAX_ROWS:
        raise StatementError(f"A statement can contain up to {MAX_ROWS:,} rows.")
    assign_ids(entries)
    return Statement(entries, ["Imported INDmoney US stock sale lots and foreign income from the detail sections. "
                               "The filing schedules remain in the original workbook."])
