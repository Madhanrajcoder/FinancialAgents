import csv
import re
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO

from .statement_parser import (
    MAX_ROWS, PDF_LOCK, Statement, StatementError, StatementReviewRequired, decimal_text, entry, fingerprint, number,
)

HEADERS = {
    "date": {"date", "transactiondate", "txndate", "trandate", "postingdate", "postdate", "bookingdate"},
    "value_date": {"valuedate", "valuedt"},
    "name": {"description", "narration", "particulars", "transactiondescription", "transactionremarks", "remarks", "details"},
    "debit": {"debit", "debits", "debitamt", "debitamount", "debitinr", "debitamountinr", "withdrawal", "withdrawals", "withdrawalamt", "withdrawalamount", "withdrawl", "dr"},
    "credit": {"credit", "credits", "creditamt", "creditamount", "creditinr", "creditamountinr", "deposit", "deposits", "depositamt", "depositamount", "cr"},
    "balance": {"balance", "closingbalance", "runningbalance", "balanceinr", "closingbalanceinr"},
    "amount": {"amount", "transactionamount", "amountinr"},
    "direction": {"type", "transactiontype", "drcr", "debitcredit", "creditdebit", "crdr"},
    "reference": {"reference", "referenceno", "referenceid", "refno", "chqrefno", "chequenumber", "utr", "transactionid"},
}
BANKS = {"hdfc bank": "hdfc", "icici bank": "icici", "state bank of india": "sbi", "axis bank": "axis"}
ACCOUNT = re.compile(r"\b(?:account|a/c)\s*(?:number|no\.?|#)\s*[:=-]?\s*([\dxX*]{5,24})\b", re.I)
DATE_START = re.compile(r"^(?:\d{4}-\d{2}-\d{2}|\d{1,2}[ ./-](?:\d{1,2}|[A-Za-z]{3,9})[ ./-]\d{2,4})\b")
PRIVATE_TEXT = re.compile(r"\b[\w.+-]+@[\w.-]+\b|\b[A-Z]{5}\d{4}[A-Z]\b|\b[A-Z]{4}0[A-Z0-9]{6}\b|(?:\d[ -]?){6,}", re.I)
PDF_LABELS = {
    "date": r"(?:(?:transaction|txn\.?|tran\.?|value|posting|post|booking)\s+)?(?:date|dt\.?)",
    "name": r"(?:transaction\s+)?(?:narration|particulars|description|remarks|details)",
    "debit": r"(?:withdrawals?|withdrawl|debits?)(?:\s+(?:amt|amount))?|(?<!/)\bdr\b(?!\s*[/.(])",
    "credit": r"(?:deposits?|credits?)(?:\s+(?:amt|amount))?|(?<!/)\bcr\b(?!\s*[/.(])",
    "balance": r"(?:(?:closing|running|available)\s+)?balance",
    "reference": r"chq\.?\s*/\s*ref\.?\s*(?:no\.?)?|(?:cheque|ref(?:erence)?)\s+(?:no\.?|number)|(?:transaction|txn)\s+id",
    "value_date": r"value\s+(?:date|dt\.?)",
    "amount": r"(?:transaction\s+)?(?:amount|amt)",
    "direction": r"dr\s*/\s*cr|cr\s*/\s*dr|(?:transaction\s+)?type",
}
PDF_LABEL_PATTERNS = {name: re.compile(rf"\b(?:{pattern})\b", re.I) for name, pattern in PDF_LABELS.items()}


def public_description(value):
    return " ".join(PRIVATE_TEXT.sub(" ", value).split()).strip(" -:/")[:160] or "Bank transaction"


def statement_date(value):
    if not (match := DATE_START.match(value.strip())):
        raise ValueError("No transaction date")
    compact = re.sub(r"[ ./-]", "-", match[0])
    for pattern in ("%Y-%m-%d", "%d-%m-%Y", "%d-%m-%y", "%d-%b-%Y", "%d-%b-%y", "%d-%B-%Y"):
        try:
            return datetime.strptime(compact, pattern).date()
        except ValueError:
            continue
    raise ValueError("Invalid transaction date")


def bank_number(value):
    text = re.sub(r"^(?:INR|Rs\.?|₹)\s*", "", value.strip(), flags=re.I)
    if text in {"", "--", "-", "–", "—"}:
        return None
    suffix = re.search(r"\s*(CR|DR)$", text, re.I)
    if suffix:
        text = text[:suffix.start()].strip()
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    result = number(text, signed=True)
    return -abs(result) if suffix and suffix[1].upper() == "DR" else result


def transaction(fields):
    day = statement_date(fields["date"])
    description = fields.get("name", "").strip()
    if not description:
        raise ValueError("Missing description")
    if "amount" in fields:
        value = bank_number(fields["amount"])
        if value is None or value == 0:
            raise ValueError("Missing amount")
        direction = fields.get("direction", "").casefold().strip()
        if direction in {"dr", "d", "debit", "withdrawal"}:
            value = -abs(value)
        elif direction in {"cr", "c", "credit", "deposit"}:
            value = abs(value)
        elif "direction" in fields:
            raise ValueError("Unknown debit or credit type")
    else:
        debit = bank_number(fields.get("debit", "")) or Decimal(0)
        credit = bank_number(fields.get("credit", "")) or Decimal(0)
        if bool(debit) == bool(credit):
            raise ValueError("Expected either debit or credit")
        value = abs(credit) - abs(debit)
    return day, description, value, bank_number(fields.get("balance", "")), fields.get("reference", "").strip()


def normalize_transactions(transactions, preamble, format_name):
    if not transactions:
        raise StatementError("The bank statement has no transaction rows to import.")
    if len(transactions) > MAX_ROWS:
        raise StatementError(f"A statement can contain up to {MAX_ROWS:,} transactions.")
    account = ACCOUNT.search(preamble)
    bank = next((code for title, code in BANKS.items() if title in preamble.casefold()), "")
    occurrences = Counter()
    rows = []
    for day, description, value, balance, reference in transactions:
        key = fingerprint("bank-entry", bank, account[1] if account else "", day.isoformat(),
                          " ".join(description.casefold().split()), decimal_text(value),
                          decimal_text(balance) if balance is not None else "", reference)
        occurrences[key] += 1
        kind = "income" if value > 0 else "expense"
        rows.append(entry("csv", kind, public_description(description), abs(value), day,
                          {"statement_format": format_name}, fingerprint(key, occurrences[key])))
    return Statement(rows, [])


def bank_columns(headers):
    columns = {}
    for index, label in enumerate(headers):
        name = re.sub(r"[^a-z]", "", label.lower())
        for field, aliases in HEADERS.items():
            if name in aliases:
                columns.setdefault(field, index)
    if "date" not in columns and "value_date" in columns:
        columns["date"] = columns["value_date"]
    if not {"date", "name"} <= columns.keys():
        return None
    if {"debit", "credit"} <= columns.keys():
        columns.pop("amount", None)
    elif "amount" not in columns or not {"direction", "balance"} & columns.keys():
        return None
    return columns


def parse_bank_csv(text):
    for delimiter in (",", ";", "\t"):
        reader = csv.reader(StringIO(text, newline=""), delimiter=delimiter, strict=True)
        preamble = []
        columns = None
        try:
            for raw in reader:
                if (columns := bank_columns(raw)) is not None:
                    break
                preamble.append(" ".join(raw))
                if len(preamble) >= 60:
                    break
            else:
                continue
            if columns is None:
                continue
            transactions = []
            for raw in reader:
                if not any(cell.strip() for cell in raw) or bank_columns(raw) is not None:
                    continue
                first = " ".join(raw).strip().casefold()
                if first.startswith(("opening balance", "closing balance", "total ", "grand total", "statement summary")) or set(first) <= {"*", "-", " "}:
                    continue
                try:
                    transactions.append(transaction({field: raw[index] for field, index in columns.items()}))
                except (IndexError, ValueError, InvalidOperation):
                    raise StatementError(f"Invalid bank transaction on CSV line {reader.line_num}. Check its date, amount, and debit or credit fields.") from None
                if len(transactions) > MAX_ROWS:
                    break
            if "amount" in columns and "direction" not in columns and (len(transactions) < 2 or not balances_match(transactions)):
                raise StatementError("The signed transaction amounts could not be matched to the running balance. Use separate debit and credit columns.")
            return normalize_transactions(transactions, "\n".join(preamble), "bank_csv")
        except csv.Error:
            if columns:
                raise StatementError(f"Invalid CSV near line {reader.line_num}. Export the original bank CSV again.") from None
    return None


def line_coordinates(line):
    chars = sorted(line.chars, key=lambda char: char.x0)
    heights = sorted(char.h for char in chars)
    gap = max(1.5, 0.6 * heights[len(heights) // 2]) if chars else 1.5
    previous = None
    parts, coordinates = [], []
    for char in chars:
        if previous is not None and char.x0 - previous > gap:
            parts.append(" ")
            coordinates.append(previous)
        parts.append(char.text)
        coordinates.extend([char.x0] * len(char.text))
        previous = char.x1
    return "".join(parts), coordinates


def pdf_anchors(text, coordinates):
    anchors = {}
    for name, pattern in PDF_LABEL_PATTERNS.items():
        if match := pattern.search(text):
            anchors[name] = coordinates[match.start()]
    return anchors


def pdf_columns(anchors):
    if not {"date", "name", "balance"} <= anchors.keys():
        return None
    columns = dict(anchors)
    if columns.get("value_date") == columns["date"]:
        columns.pop("value_date")
    if {"debit", "credit"} <= columns.keys():
        columns.pop("amount", None)
        columns.pop("direction", None)
    elif "amount" in columns:
        columns.pop("debit", None)
        columns.pop("credit", None)
    else:
        return None
    return sorted(columns.items(), key=lambda pair: pair[1])


def pdf_cells(text, coordinates, columns):
    fields = {name: [] for name, _ in columns}
    index = 0
    for char, x in zip(text, coordinates):
        if x < columns[0][1] - 8:
            continue
        while index + 1 < len(columns) and x >= columns[index + 1][1] - 8:
            index += 1
        fields[columns[index][0]].append(char)
    return {name: "".join(chars).strip() for name, chars in fields.items()}


def balances_match(transactions):
    balances = [(row[2], row[3]) for row in transactions]
    if not all(balance is not None for _, balance in balances):
        return False
    forward = all(previous[1] + current[0] == current[1] for previous, current in zip(balances, balances[1:]))
    backward = all(current[1] + previous[0] == previous[1] for previous, current in zip(balances, balances[1:]))
    return forward or backward


def parse_bank_pdf(content, password):
    from casparser.parsers.extract import extract_pages
    from pypdfium2 import PdfDocument, PdfiumError

    try:
        with PDF_LOCK, PdfDocument(BytesIO(content), password=password) as document:
            pages = extract_pages(BytesIO(content), password, _doc=document)
    except PdfiumError:
        return None
    return parse_bank_pages(pages)


def parse_bank_pages(pages, format_name="bank_pdf"):
    columns, preamble, transactions = None, [], []
    incomplete = False
    for page in pages:
        previous_labels, previous_baseline = {}, None
        for line in page.lines:
            text, coordinates = line_coordinates(line)
            fields = pdf_cells(text, coordinates, columns) if columns else {}
            if DATE_START.match(fields.get("date", "")):
                try:
                    transactions.append(transaction(fields))
                except (KeyError, ValueError, InvalidOperation):
                    raise StatementReviewRequired("The PDF opened. Review the transaction amounts and debit or credit columns.") from None
                incomplete |= "amount" in fields and "direction" not in fields and len(transactions) == 1
                if len(transactions) > MAX_ROWS:
                    raise StatementError(f"A statement can contain up to {MAX_ROWS:,} transactions.")
                previous_labels, previous_baseline = {}, None
                continue
            anchors = pdf_anchors(text, coordinates)
            layout = pdf_columns(anchors)
            if layout is None and anchors and previous_baseline is not None and abs(line.baseline - previous_baseline) <= 18:
                layout = pdf_columns({**anchors, **previous_labels})
            if layout:
                columns = layout
                previous_labels, previous_baseline = {}, None
            else:
                previous_labels, previous_baseline = anchors, line.baseline
                if columns is None:
                    preamble.append(text)
    if columns is None:
        return None
    if not transactions:
        raise StatementReviewRequired("The PDF opened. The table needs review to identify its transactions.")
    if (incomplete and len(transactions) < 2) or not balances_match(transactions):
        raise StatementReviewRequired("The extracted amounts could not be verified against the running balance. Review the transactions before import.")
    return normalize_transactions(transactions, "\n".join(preamble), format_name)
