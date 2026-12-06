import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from ..ingestion.bank_statement import public_description
from ..ingestion.indmoney_tax import is_us_tax_report
from ..ingestion.news_fetcher import fetch_holding_news
from ..ingestion.price_fetcher import PRICE_TABLE
from ..store import StoreError
from .math_engine import amount, display_decimal, fiscal_year_start, indmoney_portfolio, month_totals, portfolio_totals, tax_totals
from .spending import known_category

TAX_REFERENCE = {
    "holding_period": "The app estimates STCG and LTCG for records tagged as qualifying India-listed equity or equity-oriented funds using matched purchase lots. More than 12 months is long-term for eligible assets. Other asset classes and foreign holdings may follow different rules.",
    "filing_context": "For AY 2026-27 (FY 2025-26), ITR-2 can cover capital gains for individuals and HUFs without business or professional income. Some otherwise eligible residents can use ITR-1 with section 112A gains of up to ₹1.25 lakh. For FY 2026-27 onward use the rules and forms for the applicable tax year under the Income-tax Act, 2025.",
    "deductions_context": "80C and 80D amounts are user-tagged records. Eligibility depends on the applicable law, tax regime and supporting documents. Imported bank income is not necessarily taxable income.",
    "preparation_steps": [
        "Identify the relevant financial or tax year and determine which return form applies to the full financial situation.",
        "Reconcile imported income and withholding with AIS and Form 26AS and obtain Form 16 or 16A where applicable.",
        "Reconcile broker statements and purchase lots for capital gains, check applicable foreign schedules, and collect proof for any deductions being considered.",
        "Review and validate the return on the e-filing portal, then verify it after submission.",
    ],
    "sources": [
        "https://www.incometax.gov.in/iec/foportal/help/all-topics/e-filing-services/file-itr-2-online",
        "https://www.incometax.gov.in/iec/foportal/downloads/income-tax-returns",
        "https://www.incometax.gov.in/iec/foportal/help/all-topics/e-filing-services/objective-and-scope-new-act-faq",
        "https://www.incometax.gov.in/iec/foportal/help/all-topics/e-filing-services/file-itr-2-online/itr-2-UM",
    ],
}


def ledger_rows(store, user_id, token, day, entry_type, **filters):
    return list(store.pages(
        "ledger_entries", user_id=user_id, token=token, entry_type=entry_type, txn_date=f"lte.{day}",
        select="id,source,source_id,entry_type,txn_date,amount,symbol_or_merchant,metadata,created_at",
        order="txn_date.asc,id.asc", **filters,
    ))


def budget_context(store, user_id, token, day, vault, question):
    rows = [row for row in ledger_rows(store, user_id, token, day, "in.(expense,income)") if not is_us_tax_report(row)]
    groups = defaultdict(list)
    uncategorized = defaultdict(lambda: defaultdict(Decimal))
    for row in rows:
        month = row["txn_date"][:7]
        if row["entry_type"] == "expense":
            category = row["metadata"].get("category")
            if not category or str(category).strip().casefold() == "uncategorized":
                description = public_description(row["symbol_or_merchant"])
                category = known_category(description) or "Uncategorized"
                row = {**row, "metadata": {**row["metadata"], "category": category}}
                if category == "Uncategorized" and description != "Bank transaction":
                    uncategorized[month][description] += amount(row)
        groups[month].append(row)
    current = day.isoformat()[:7]
    last = (day.replace(day=1) - timedelta(days=1)).isoformat()[:7]
    requested = {month for month in re.findall(r"\b\d{4}-(?:0[1-9]|1[0-2])\b", question) if month in groups}
    latest_imported = max(groups, default=None)
    focus = sorted(requested, reverse=True)[:3]
    months = sorted({current, last, *sorted(groups, reverse=True)[:12], *focus}, reverse=True)
    threshold = vault.get("monthly_budget")
    summaries = []
    for month in months:
        entries = groups[month]
        end = date.fromisoformat(entries[-1]["txn_date"] if entries else month + "-01")
        summary = month_totals(entries, end, threshold)
        category_totals = list(summary.pop("categories_inr").items())
        exact_amounts = defaultdict(Decimal)
        for row in entries:
            if row["entry_type"] == "expense":
                exact_amounts[str(row["metadata"].get("category") or "Uncategorized")[:120]] += amount(row)
        total = sum(exact_amounts.values(), Decimal(0))
        categories = [{"category": name, "spent_inr": value,
                       "share_pct": display_decimal(exact_amounts[name] / total * 100) if total else None}
                      for name, value in category_totals[:20]]
        transfers = exact_amounts.get("Transfers & savings", Decimal(0))
        summaries.append({**summary, "entry_count": len(entries), "categories": categories, "category_count": len(category_totals),
                          "transfers_and_savings_inr": display_decimal(transfers),
                          "spending_excluding_transfers_inr": display_decimal(total - transfers),
                          "first_record": entries[0]["txn_date"] if entries else None,
                          "last_record": entries[-1]["txn_date"] if entries else None})
    review_months = {last, current, latest_imported, *focus} - {None}
    review = [{"month": month, "description": description, "spent_inr": display_decimal(value)}
              for month in sorted(review_months, reverse=True)
              for description, value in sorted(uncategorized[month].items(), key=lambda item: (-item[1], item[0]))[:10]]
    try:
        watches = store.get(PRICE_TABLE, user_id=user_id, token=token, order="last_checked_at.desc.nullslast,id.asc", limit=15,
                            select="title,target_price,last_price,last_status,price_checked_at")
    except StoreError as error:
        if error.code not in {"PGRST205", "42P01"}:
            raise
        watches = []
    return {
        "as_of": day.isoformat(), "last_calendar_month": last, "latest_imported_month": latest_imported,
        "monthly_budget_inr": str(threshold) if threshold is not None else None,
        "months": summaries, "months_with_imports": len([entries for entries in groups.values() if entries]),
        "uncategorized_labels_for_suggestions": review,
        "price_watchlist": [{
            "title": item["title"], "target_inr": str(item["target_price"]) if item.get("target_price") is not None else None,
            "latest_inr": str(item["last_price"]) if item.get("last_price") is not None else None,
            "status": item.get("last_status"), "checked_at": item.get("price_checked_at"),
        } for item in watches],
    }


def tax_periods(rows, day, question):
    current = fiscal_year_start(day)
    starts = {current}
    evidence = next((row for row in reversed(rows)
                     if row["entry_type"] != "trade" or row["metadata"].get("side") == "sell"), None)
    if evidence:
        starts.add(fiscal_year_start(date.fromisoformat(evidence["txn_date"])))
    sale = next((row for row in reversed(rows)
                 if row["entry_type"] == "trade" and row["metadata"].get("side") == "sell"), None)
    if sale:
        starts.add(fiscal_year_start(date.fromisoformat(sale["txn_date"])))
    if re.search(r"\b(?:last|previous) (?:financial|tax) year\b", question, re.I):
        starts.add(date(current.year - 1, 4, 1))
    periods = re.findall(r"\b(FY|AY|TY|financial year|assessment year|tax year)\s+(\d{4})(?:\s*[-–]\s*\d{2,4})?", question, re.I)
    for kind, year in periods[-2:]:
        start_year = int(year) - int(kind.casefold() in {"ay", "assessment year"})
        if 1900 <= start_year <= current.year:
            starts.add(date(start_year, 4, 1))
    return [(start, min(day, date(start.year + 1, 3, 31))) for start in sorted(starts, reverse=True)]


def summarize_positions(portfolio, holdings):
    total = sum((Decimal(item["value_inr"]) for item in portfolio["positions"]), Decimal(0))
    holdings_by_id = {row.get("id"): row for row in holdings}
    positions = []
    for item in portfolio["positions"]:
        value = Decimal(item["value_inr"])
        record = {"name": item["name"], "value_inr": item["value_inr"], "as_of": item["as_of"],
                  "weight_pct": display_decimal(value / total * 100) if total else None,
                  "change_pct": item["change_pct"], "comparison_as_of": item["comparison_as_of"]}
        metadata = holdings_by_id.get(item["id"], {}).get("metadata", {})
        if "invested_amount" in metadata and "fx_rate_inr" in metadata:
            cost = Decimal(metadata["invested_amount"]) * Decimal(metadata["fx_rate_inr"])
            record["unrealized_pnl_inr"] = display_decimal(value - cost)
        positions.append(record)
    positions.sort(key=lambda item: (-Decimal(item["value_inr"]), item["name"]))
    declines = [item for item in positions if item["change_pct"] is not None and Decimal(item["change_pct"]) < 0]
    return {
        "positions": positions[:30], "position_count": len(positions), "total_value_inr": display_decimal(total),
        "largest_drawdown": min(declines, key=lambda item: Decimal(item["change_pct"]), default=None),
        "threshold_drawdowns": portfolio["drawdowns"][:15],
    }


def portfolio_trade_report(trades, day, question):
    periods = []
    for start, end in tax_periods(trades, day, question):
        report = tax_totals(trades, end, include_sales=True)
        sales = []
        for sale in reversed(report["sales"][-20:]):
            matched = sale["matched"]
            gain = sum((Decimal(part["gain_inr"]) for part in matched), Decimal(0))
            sales.append({"name": sale["name"], "sold_on": sale["sold_on"],
                          "basis": sale.get("basis", "matched_purchase_lots"),
                          "matched_pnl_inr": display_decimal(gain) if matched else None,
                          "holding_days": [min(part["min_holding_days"] for part in matched),
                                           max(part["max_holding_days"] for part in matched)] if matched else None,
                          "unmatched_quantity": sale["unmatched_quantity"]})
        periods.append({"from": start.isoformat(), "through": end.isoformat(), "matched_pnl_inr": report["matched_pnl_inr"],
                        "sale_count": len(report["sales"]), "sales": sales})
    return periods


def portfolio_context(store, user_id, token, day, vault, question):
    uploaded = ledger_rows(store, user_id, token, day, "in.(holding,trade)", source="neq.indmoney")
    trades = [row for row in uploaded if row["entry_type"] == "trade"]
    holdings = [row for row in uploaded if row["entry_type"] == "holding"]
    threshold = vault.get("drawdown_threshold_pct", 3)
    limit = vault.get("large_outflow_limit", 10_000)
    summary = {
        "as_of": day.isoformat(), "drawdown_threshold_pct": str(threshold),
        "position_reduction_threshold_inr": str(limit),
        "uploaded": summarize_positions(portfolio_totals(holdings, day, threshold, limit), holdings),
        "realized_trade_results": portfolio_trade_report(trades, day, question),
    }
    snapshot = store.indmoney_snapshot(user_id, day, latest=True, token=token)
    if snapshot is not None:
        previous = store.indmoney_snapshot(user_id, date.fromisoformat(snapshot.day), previous=True, token=token)
        portfolio = indmoney_portfolio([], snapshot, previous, day, threshold, limit)
        summary["indmoney"] = {**summarize_positions(portfolio, snapshot.rows), "snapshot_date": snapshot.day,
                               "position_reductions": portfolio["position_reductions"][:15]}
        holdings += snapshot.rows
    summary["holding_news"] = fetch_holding_news(holdings, day)
    return summary


def itr_context(store, user_id, token, day, _vault, question):
    rows = ledger_rows(store, user_id, token, day, "in.(trade,income)")
    rows += ledger_rows(store, user_id, token, day, "eq.expense", **{"metadata->>deduction": "in.(80C,80D)"})
    rows.sort(key=lambda row: row["txn_date"])
    periods = []
    for start, end in tax_periods(rows, day, question):
        report = tax_totals(rows, end, include_sales=True)
        sales = report.pop("sales")
        income = defaultdict(Decimal)
        tagged_expenses = 0
        record_dates = []
        for row in rows:
            if start.isoformat() <= row["txn_date"] <= end.isoformat():
                record_dates.append(row["txn_date"])
                if row["entry_type"] == "income" and not is_us_tax_report(row):
                    category = str(row["metadata"].get("category") or "Unclassified income")[:120]
                    income[category] += amount(row)
                elif row["entry_type"] == "expense":
                    tagged_expenses += 1
        periods.append({
            **report, "from": start.isoformat(), "through": end.isoformat(), "sale_count": len(sales),
            "sales": list(reversed(sales[-25:])), "tagged_deduction_records": tagged_expenses,
            "record_count": len(record_dates), "first_record": record_dates[0] if record_dates else None,
            "last_record": record_dates[-1] if record_dates else None,
            "recorded_income_inr": display_decimal(sum(income.values(), Decimal(0))),
            "recorded_income_by_category_inr": {label: display_decimal(total)
                                               for label, total in sorted(income.items(), key=lambda item: (-item[1], item[0]))[:15]},
        })
    return {"as_of": day.isoformat(), "tax_periods": periods, "indian_tax_reference": TAX_REFERENCE}


CONTEXT_BUILDERS = {"budget": budget_context, "portfolio": portfolio_context, "itr": itr_context}
