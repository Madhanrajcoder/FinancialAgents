import csv
import hashlib
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
from threading import Lock

MAX_BYTES = 8 * 1024 * 1024
MAX_ROWS = 5_000
ASSET_TYPES = {"listed_equity", "equity_fund", "unknown"}
MARKET_SYMBOL = re.compile(r"[A-Z0-9&._-]{1,28}\.(?:NS|BO)\Z")
PDF_LOCK = Lock()
logger = logging.getLogger(__name__)


class StatementError(ValueError):
    pass


class StatementReviewRequired(StatementError):
    pass


@dataclass
class Statement:
    rows: list[dict]
    warnings: list[str]


def number(value, *, signed=False):
    result = Decimal(str(value).strip().replace(",", ""))
    if (not result.is_finite() or (not signed and result < 0)
            or abs(result) >= Decimal("1e20") or result != result.quantize(Decimal("0.00000001"))):
        raise ValueError("invalid decimal")
    return result


def decimal_text(value: Decimal):
    fixed = format(value, "f")
    return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed


def fingerprint(*values):
    data = json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def entry(source, kind, name, amount, day, metadata, source_id=""):
    return {"source": source, "source_id": source_id, "entry_type": kind,
            "symbol_or_merchant": name.strip()[:240], "amount": decimal_text(number(amount)),
            "txn_date": day.isoformat(), "metadata": metadata}


def assign_ids(rows):
    occurrences = Counter()
    for row in rows:
        if not row["source_id"]:
            identity = row
            if row["source"] == "cas_pdf" and row["entry_type"] == "trade":
                # Statement coverage and classification can change across overlapping exports.
                identity = {**row, "metadata": {key: value for key, value in row["metadata"].items()
                                               if key not in {"asset_type", "sequence"}}}
            digest = fingerprint(identity)
            occurrences[digest] += 1
            row["source_id"] = fingerprint(digest, occurrences[digest])


def csv_row(row):
    kind = row["entry_type"].lower()
    name = row["symbol_or_merchant"]
    day = date.fromisoformat(row["txn_date"])
    amount = number(row["amount"], signed=True)
    source = row.get("source") or "csv"
    if kind not in {"income", "expense", "trade", "holding"} or not name or source not in {"csv", "kite"}:
        raise ValueError("invalid entry type, name or source")
    metadata = {}
    account = row.get("account", "")
    if kind in {"trade", "holding"}:
        name = name.upper()
        metadata = {"account": fingerprint("csv-account", account.casefold()), "asset_id": name}
    if kind in {"expense", "income"} and row.get("category"):
        metadata["category"] = row["category"][:120]
    if kind == "expense" and row.get("deduction"):
        deduction = row["deduction"].upper()
        if deduction not in {"80C", "80D"}:
            raise ValueError("invalid deduction")
        metadata["deduction"] = deduction
    if kind == "holding" and row.get("units"):
        metadata["units"] = decimal_text(number(row["units"]))
    if kind == "holding" and row.get("market_symbol"):
        symbol = row["market_symbol"].upper()
        if not MARKET_SYMBOL.fullmatch(symbol) or "units" not in metadata:
            raise ValueError("market_symbol requires units and an NSE/BSE Yahoo symbol")
        metadata["market_symbol"] = symbol
    if kind in {"holding", "trade"} and amount < 0:
        raise ValueError("negative holding or trade amount")
    if kind == "trade":
        side = row["side"].lower()
        asset_type = (row.get("asset_type") or "unknown").lower()
        units = number(row["units"])
        sequence = int(row.get("sequence") or 0)
        if side not in {"buy", "sell"} or asset_type not in ASSET_TYPES or not units or not 0 <= sequence <= 999_999:
            raise ValueError("invalid trade side, asset type, units or sequence")
        metadata.update(side=side, units=decimal_text(units), asset_type=asset_type, sequence=sequence)
    stable_id = fingerprint("csv-reference", account.casefold(), row["external_id"]) if row.get("external_id") else ""
    return entry(source, kind, name, abs(amount), day, metadata, stable_id)


def parse_csv(content):
    from .bank_statement import parse_bank_csv

    try:
        encoding = "utf-16" if content.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        text = content.decode(encoding)
        reader = csv.DictReader(StringIO(text, newline=""), strict=True)
        original = reader.fieldnames or []
        names = [name.strip().lower() for name in original]
        if len(names) != len(set(names)) or not {"txn_date", "entry_type", "symbol_or_merchant", "amount"} <= set(names):
            bank = parse_bank_csv(text)
            if bank is not None:
                return bank
            raise StatementError("Use a bank export with date, description and debit/credit columns, or the ledger CSV template.")
        reader.fieldnames = names
        rows = []
        for raw in reader:
            if len(rows) >= MAX_ROWS:
                raise StatementError(f"A statement can contain up to {MAX_ROWS:,} rows.")
            try:
                if None in raw or any(value is None for value in raw.values()):
                    raise ValueError("incorrect column count")
                rows.append(csv_row({key: value.strip() for key, value in raw.items()}))
            except (KeyError, ValueError, InvalidOperation):
                raise StatementError(f"Invalid values in CSV record ending on line {reader.line_num}.") from None
    except (UnicodeError, csv.Error):
        raise StatementError("Supply a valid UTF-8 comma-separated CSV.") from None
    if not rows:
        raise StatementError("The CSV has no ledger rows.")
    assign_ids(rows)
    keys = {(row["source"], row["source_id"]) for row in rows}
    if len(keys) != len(rows):
        raise StatementError("The CSV repeats an external ID for the same account and source.")
    return Statement(rows, [])


def cas_date(value):
    if isinstance(value, date):
        return value
    for pattern in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    raise ValueError("unrecognized statement date")


def fund_holding(scheme, account):
    asset_id = scheme.isin or scheme.amfi or scheme.scheme
    return entry("cas_pdf", "holding", scheme.scheme, scheme.valuation.value, cas_date(scheme.valuation.date), {
        "account": account, "asset_id": asset_id, "units": decimal_text(scheme.close),
    })


CAS_BUYS = {"PURCHASE", "PURCHASE_SIP", "SWITCH_IN", "DIVIDEND_REINVEST"}
CAS_SELLS = {"REDEMPTION", "SWITCH_OUT"}


def fund_rows(folio):
    account = fingerprint("cas-folio", folio.amc, folio.folio)
    for scheme in folio.schemes:
        holdings = fund_holding(scheme, account)
        yield holdings
        # CAS descriptions usually lack a verified tax classification. Preserve the lots for review.
        classification = str(scheme.type or "").strip().casefold()
        asset_type = "equity_fund" if classification in {"equity", "equity oriented", "equity-oriented"} else "unknown"
        sequence_by_date = Counter()
        for txn in scheme.transactions:
            kind = str(getattr(txn.type, "value", txn.type)).upper().replace(" ", "_")
            if kind not in CAS_BUYS | CAS_SELLS or not txn.units or txn.amount is None:
                continue
            day = cas_date(txn.date)
            sequence_by_date[day] += 1
            yield entry("cas_pdf", "trade", scheme.scheme, abs(txn.amount), day, {
                "account": account, "asset_id": holdings["metadata"]["asset_id"],
                "side": "buy" if kind in CAS_BUYS else "sell", "asset_type": asset_type,
                "units": decimal_text(abs(txn.units)), "sequence": sequence_by_date[day],
            })


def demat_rows(statement):
    day = cas_date(statement.statement_period.to)
    for account in statement.accounts:
        account_id = fingerprint("cas-demat", account.type, account.dp_id, account.client_id)
        for stock in account.equities:
            metadata = {"account": account_id, "asset_id": stock.isin, "units": decimal_text(stock.num_shares)}
            suffix = {"NSE": ".NS", "BSE": ".BO"}.get((stock.exchange or "").upper(), "")
            symbol = (stock.symbol or "").upper() + suffix
            if suffix and MARKET_SYMBOL.fullmatch(symbol):
                metadata["market_symbol"] = symbol
            yield entry("cas_pdf", "holding", stock.name or stock.isin, stock.value, day, metadata)
        for fund in account.mutual_funds:
            yield entry("cas_pdf", "holding", fund.name or fund.isin, fund.value, day, {
                "account": account_id, "asset_id": fund.isin, "units": decimal_text(fund.balance),
            })


def parse_pdf(content, password=""):
    from casparser import read_cas_pdf
    from casparser.exceptions import IncorrectPasswordError, ParserException
    from pypdfium2 import PdfiumError

    if b"%PDF-" not in content[:1024]:
        raise StatementError("The uploaded file does not contain a PDF document.")
    try:
        with PDF_LOCK:
            statement = read_cas_pdf(BytesIO(content), password, output="dict")
    except IncorrectPasswordError:
        message = "The PDF password is incorrect. Use the exact password that opens the original PDF."
        if not password:
            message = "This PDF is password-protected. Enter its PDF password and try again."
        raise StatementError(message) from None
    except ParserException as error:
        if isinstance(error.__cause__, PdfiumError):
            raise StatementError("The PDF could not be opened. Check that the file opens on your device.") from None
        from .bank_statement import parse_bank_pdf

        bank = parse_bank_pdf(content, password)
        if bank is not None:
            return bank
        raise StatementReviewRequired("The PDF opened. Its transaction columns need review before import.") from None
    except Exception as error:
        # Parser exceptions can contain raw statement text and identifiers.
        logger.warning("CAS PDF parser failed (%s)", type(error).__name__)
        raise StatementReviewRequired("The PDF needs a local review to identify its transactions.") from None

    try:
        if hasattr(statement, "folios"):
            rows = [row for folio in statement.folios for row in fund_rows(folio)]
        else:
            rows = list(demat_rows(statement))
    except (ValueError, InvalidOperation, TypeError, AttributeError) as error:
        logger.warning("CAS PDF values could not be normalized (%s)", type(error).__name__)
        raise StatementReviewRequired("The PDF opened. Some dates or amounts need review before import.") from None
    if not rows:
        raise StatementReviewRequired("The PDF opened. Review the extracted text for transactions or holdings.")
    if len(rows) > MAX_ROWS:
        raise StatementError(f"A CAS can contain up to {MAX_ROWS:,} supported rows. Download a statement for a shorter date range.")
    warnings = []
    if getattr(statement, "parse_warnings", None):
        warnings.append("The CAS parser reported discrepancies. Reconcile imported amounts with the statement.")
        for row in rows:
            if row["entry_type"] == "trade":
                row["metadata"]["asset_type"] = "unknown"
    if hasattr(statement, "accounts"):
        warnings.append("Depository CAS imports include equity and fund holdings. Import broker trades for ITR calculations.")
    assign_ids(rows)
    return Statement(rows, warnings)
