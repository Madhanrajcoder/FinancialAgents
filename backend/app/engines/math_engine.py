from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, localcontext

from ..ingestion.indmoney_tax import is_us_tax_report
from ..ingestion.statement_parser import decimal_text

ZERO = Decimal(0)
TAX_ASSETS = {"listed_equity", "equity_fund"}


def amount(row):
    return Decimal(str(row["amount"]))


def display_decimal(value):
    return decimal_text(value.quantize(Decimal("0.01")))


def fiscal_year_start(day):
    return date(day.year - (day.month < 4), 4, 1)


def anniversary(day):
    try:
        return day.replace(year=day.year + 1)
    except ValueError:
        return day.replace(year=day.year + 1, day=28)


def asset_key(row):
    metadata = row["metadata"]
    return metadata.get("asset_id", row["symbol_or_merchant"]), metadata.get("account", "")


def month_totals(rows, day, limit):
    start = day.replace(day=1).isoformat()
    end = day.isoformat()
    categories = defaultdict(Decimal)
    income = ZERO
    for row in rows:
        if not start <= row["txn_date"] <= end:
            continue
        if row["entry_type"] == "expense":
            categories[str(row["metadata"].get("category") or "Uncategorized")[:120]] += amount(row)
        elif row["entry_type"] == "income" and not is_us_tax_report(row):
            income += amount(row)
    spent = sum(categories.values(), ZERO)
    budget = Decimal(str(limit)) if limit else None
    return {
        "month": start[:7], "spent_inr": display_decimal(spent), "income_inr": display_decimal(income),
        "limit_inr": display_decimal(budget) if budget else None,
        "burn_pct": display_decimal(spent / budget * 100) if budget else None,
        "categories_inr": {name: display_decimal(total) for name, total in sorted(categories.items(), key=lambda pair: (-pair[1], pair[0]))},
    }


@dataclass
class Lot:
    day: date
    units: Decimal
    cost: Decimal


def trade_order(row):
    metadata = row["metadata"]
    return row["txn_date"], int(metadata.get("sequence", 0)), metadata.get("side") != "buy", row.get("source_id", "")


def reported_sale(row, sold_on):
    metadata = row["metadata"]
    holding_days = (sold_on - date.fromisoformat(metadata["acquired_on"])).days
    return {
        "name": row["symbol_or_merchant"], "sold_on": row["txn_date"], "asset_type": "us_stock",
        "basis": "broker_tax_report", "unmatched_quantity": "0",
        "matched": [{
            "classification": metadata["reported_classification"], "quantity": metadata["units"],
            "cost_inr": metadata["reported_cost_inr"], "proceeds_inr": decimal_text(amount(row)),
            "fees_inr": metadata["reported_fees_inr"], "gain_inr": metadata["reported_gain_inr"],
            "min_holding_days": holding_days, "max_holding_days": holding_days,
        }],
    }


def tax_totals(rows, day, *, include_sales=False):
    start = fiscal_year_start(day)
    totals = {"stcg_inr": ZERO, "ltcg_inr": ZERO, "80C_inr": ZERO, "80D_inr": ZERO}
    unclassified_sales = unmatched_sales = invalid_trades = 0
    sales = []
    matched_pnl = ZERO
    foreign_amounts = {"stcg_inr": ZERO, "ltcg_inr": ZERO, "dividends_inr": ZERO, "interest_inr": ZERO, "withheld_inr": ZERO}
    reported_lots = foreign_income_records = 0
    lots = defaultdict(deque)
    trades = [row for row in rows if row["entry_type"] == "trade" and row["txn_date"] <= day.isoformat()]
    with localcontext() as ctx:
        ctx.prec = 60
        for row in sorted(trades, key=trade_order):
            metadata = row["metadata"]
            trade_day = date.fromisoformat(row["txn_date"])
            if is_us_tax_report(row):
                if start <= trade_day:
                    gain = Decimal(metadata["reported_gain_inr"])
                    foreign_amounts[f"{metadata['reported_classification'].lower()}_inr"] += gain
                    reported_lots += 1
                    if include_sales:
                        matched_pnl += gain
                        sales.append(reported_sale(row, trade_day))
                continue
            side = metadata.get("side")
            try:
                units = Decimal(str(metadata.get("units")))
                if not units.is_finite() or units <= 0 or side not in {"buy", "sell"}:
                    raise ValueError
            except (InvalidOperation, ValueError):
                invalid_trades += 1
                continue
            position = lots[asset_key(row)]
            if side == "buy":
                position.append(Lot(trade_day, units, amount(row)))
                continue
            asset_type = metadata.get("asset_type", "unknown")
            tracked = asset_type in TAX_ASSETS
            remaining_units = units
            remaining_proceeds = amount(row)
            in_period = start <= trade_day
            sale_parts = {} if include_sales and in_period else None
            if in_period and not tracked:
                unclassified_sales += 1
            while remaining_units and position:
                lot = position[0]
                matched = min(lot.units, remaining_units)
                cost = lot.cost if matched == lot.units else lot.cost * matched / lot.units
                proceeds = remaining_proceeds if matched == remaining_units else remaining_proceeds * matched / remaining_units
                classification = ("LTCG" if trade_day > anniversary(lot.day) else "STCG") if tracked else "unclassified"
                gain = proceeds - cost
                if tracked and in_period:
                    totals[f"{classification.lower()}_inr"] += gain
                if sale_parts is not None:
                    matched_pnl += gain
                    days = (trade_day - lot.day).days
                    part = sale_parts.setdefault(classification, {
                        "quantity": ZERO, "cost_inr": ZERO, "proceeds_inr": ZERO,
                        "min_holding_days": days, "max_holding_days": days,
                    })
                    part["quantity"] += matched
                    part["cost_inr"] += cost
                    part["proceeds_inr"] += proceeds
                    part["min_holding_days"] = min(part["min_holding_days"], days)
                    part["max_holding_days"] = max(part["max_holding_days"], days)
                lot.units -= matched
                lot.cost -= cost
                remaining_units -= matched
                remaining_proceeds -= proceeds
                if not lot.units:
                    position.popleft()
            if remaining_units and tracked and in_period:
                unmatched_sales += 1
            if sale_parts is not None:
                sales.append({
                    "name": row["symbol_or_merchant"], "sold_on": row["txn_date"], "asset_type": asset_type,
                    "unmatched_quantity": decimal_text(remaining_units),
                    "matched": [{
                        "classification": classification, "quantity": decimal_text(part["quantity"]),
                        "cost_inr": display_decimal(part["cost_inr"]), "proceeds_inr": display_decimal(part["proceeds_inr"]),
                        "gain_inr": display_decimal(part["proceeds_inr"] - part["cost_inr"]),
                        "min_holding_days": part["min_holding_days"], "max_holding_days": part["max_holding_days"],
                    } for classification, part in sale_parts.items()],
                })
        for row in rows:
            if not start.isoformat() <= row["txn_date"] <= day.isoformat():
                continue
            if row["entry_type"] == "income" and is_us_tax_report(row):
                bucket = "dividends_inr" if row["metadata"]["category"] == "Foreign dividends" else "interest_inr"
                foreign_amounts[bucket] += amount(row)
                foreign_amounts["withheld_inr"] += Decimal(row["metadata"]["tax_withheld_inr"])
                foreign_income_records += 1
            deduction = row["metadata"].get("deduction")
            if row["entry_type"] == "expense" and deduction in {"80C", "80D"}:
                totals[f"{deduction}_inr"] += amount(row)
        result = {
            "financial_year": f"{start.year}–{str(start.year + 1)[-2:]}",
            **{key: display_decimal(value) for key, value in totals.items()},
            "unmatched_sales": unmatched_sales, "unclassified_sales": unclassified_sales, "invalid_trades": invalid_trades,
        }
        if include_sales:
            result.update(sales=sales, matched_pnl_inr=display_decimal(matched_pnl))
        if reported_lots or foreign_income_records:
            result["us_stock_tax_report"] = {**{key: display_decimal(value) for key, value in foreign_amounts.items()},
                                             "sale_lots": reported_lots, "income_records": foreign_income_records}
        return result


def holding_history(rows, day):
    positions = defaultdict(dict)
    for row in rows:
        if row["entry_type"] != "holding" or row["txn_date"] > day.isoformat():
            continue
        by_date = positions[asset_key(row)]
        previous = by_date.get(row["txn_date"])
        if previous is None or (row.get("created_at", ""), row.get("id", "")) > (previous.get("created_at", ""), previous.get("id", "")):
            by_date[row["txn_date"]] = row
    return [sorted(versions.values(), key=lambda row: row["txn_date"], reverse=True) for versions in positions.values()]


def portfolio_totals(rows, day, threshold, outflow_limit, quotes=None):
    largest = Decimal(str(outflow_limit))
    threshold = Decimal(str(threshold))
    quotes = quotes or {}
    positions = []
    drawdowns = []
    for history in holding_history(rows, day):
        current = history[0]
        metadata = current["metadata"]
        latest_value = amount(current)
        as_of = current["txn_date"]
        comparison_as_of = history[1]["txn_date"] if len(history) > 1 else None
        comparisons = [amount(row) for row in history[:2]]
        quantity = Decimal(str(metadata["units"])) if "units" in metadata else None
        if quantity == 0 or (quantity is None and latest_value == 0):
            continue
        prices = quotes.get(metadata.get("market_symbol"))
        # Two genuine trading-session closes at the same quantity isolate price movement.
        native_us_quotes = (len(history) > 1 and all(row["metadata"].get("currency") == "USD"
                                                    and "ltp" in row["metadata"] for row in history[:2]))
        if len(history) > 1 and (current.get("source") == "indmoney" or native_us_quotes):
            comparisons = [Decimal(row["metadata"]["ltp"]) for row in history[:2]]
        elif prices and quantity and quantity > 0 and prices[0][0] >= as_of:
            as_of, close = prices[0]
            comparison_as_of = prices[1][0]
            latest_value = close * quantity
            comparisons = [latest_value, prices[1][1] * quantity]
        elif len(history) > 1 and quantity and history[1]["metadata"].get("units"):
            prior_units = Decimal(str(history[1]["metadata"]["units"]))
            if prior_units > 0:
                comparisons[1] = comparisons[1] / prior_units * quantity
        change = None
        if len(comparisons) == 2 and comparisons[1] > 0:
            change = (comparisons[0] - comparisons[1]) / comparisons[1] * 100
        name = current["symbol_or_merchant"]
        positions.append({
            "id": current.get("id"), "name": name, "market_symbol": metadata.get("market_symbol"),
            "value_inr": display_decimal(latest_value), "as_of": as_of,
            "change_pct": display_decimal(change) if change is not None else None,
            "comparison_as_of": comparison_as_of if change is not None else None,
        })
        if change is not None and change < -threshold:
            alert = {"name": name, "change_pct": display_decimal(change), "as_of": as_of}
            if current.get("source") == "indmoney":
                alert.update(market=metadata["market"], comparison_as_of=comparison_as_of)
            drawdowns.append(alert)
    recent = (day - timedelta(days=1)).isoformat()
    outflows = [{"date": row["txn_date"], "amount_inr": display_decimal(amount(row))} for row in rows
                if row["entry_type"] == "expense" and recent <= row["txn_date"] <= day.isoformat() and amount(row) > largest]
    return {"position_count": len(positions), "positions": sorted(positions, key=lambda row: row["name"]),
            "drawdowns": sorted(drawdowns, key=lambda row: Decimal(row["change_pct"])),
            "large_outflows": sorted(outflows, key=lambda row: Decimal(row["amount_inr"]), reverse=True)}


def indmoney_portfolio(rows, snapshot, previous, day, threshold, outflow_limit):
    current = {asset_key(row): row["metadata"] for row in snapshot.rows}
    earlier_holdings = previous.rows if previous is not None else []
    active_history = [row for row in earlier_holdings if asset_key(row) in current]
    portfolio = portfolio_totals(
        [row for row in rows if row["entry_type"] != "holding"] + snapshot.rows + active_history,
        day, threshold, outflow_limit,
    )
    limit = Decimal(str(outflow_limit))
    reductions = []
    for row in earlier_holdings:
        before = row["metadata"]
        after = current.get(asset_key(row))
        quantity_after = Decimal(after["quantity"]) if after is not None else ZERO
        invested_after = Decimal(after["invested_amount"]) if after is not None else ZERO
        fx_rate = Decimal(before["fx_rate_inr"])
        quantity_drop = max(ZERO, Decimal(before["quantity"]) - quantity_after)
        quantity_value_drop = quantity_drop * Decimal(before["ltp"]) * fx_rate
        invested_drop = max(ZERO, Decimal(before["invested_amount"]) - invested_after) * fx_rate
        if max(quantity_value_drop, invested_drop) > limit:
            reductions.append((max(quantity_value_drop, invested_drop), {
                "name": row["symbol_or_merchant"], "market": before["market"],
                "kind": "exit" if after is None else "reduction", "quantity_drop": decimal_text(quantity_drop),
                "quantity_value_drop_inr": display_decimal(quantity_value_drop),
                "invested_drop_inr": display_decimal(invested_drop),
                "as_of": snapshot.day, "comparison_as_of": previous.day,
            }))
    reductions.sort(key=lambda item: (-item[0], item[1]["market"], item[1]["name"]))
    portfolio["position_reductions"] = [alert for _, alert in reductions]
    return portfolio
