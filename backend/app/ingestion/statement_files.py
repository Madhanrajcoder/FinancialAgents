import csv
import re
from datetime import date, datetime
from decimal import InvalidOperation
from io import BytesIO, StringIO
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException

from .bank_statement import bank_columns, normalize_transactions
from .indmoney_holdings import parse_indmoney_holdings
from .indmoney_tax import parse_indmoney_tax
from .kite_holdings import parse_kite_holdings
from .statement_parser import MAX_ROWS, Statement, StatementError, number, parse_csv, parse_pdf

EXCEL_ZIP_LIMIT = 40 * 1024 * 1024
MAX_SHEETS = 16
MAX_COLUMNS = 80
LEDGER_COLUMNS = {"txn_date", "entry_type", "symbol_or_merchant", "amount"}


def file_kind(content):
    if b"%PDF-" in content[:1024]:
        return "pdf"
    if content.startswith(b"PK\x03\x04"):
        return "xlsx"
    if content.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "xls"
    if (content.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"II*\x00", b"MM\x00*"))
            or content.startswith(b"RIFF") and content[8:12] == b"WEBP"):
        return "image"
    return "text"


def decode_statement(content):
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        choices = ("utf-16",)
    else:
        choices = ("utf-8-sig", "cp1252")
    for encoding in choices:
        try:
            text = content.decode(encoding)
        except UnicodeError:
            continue
        if sum(not (char.isprintable() or char in "\r\n\t") for char in text) <= len(text) // 100:
            return text
    raise StatementError("This file could not be read as a statement. Upload a PDF, spreadsheet, text export, or statement image.")


def cell_text(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return "" if value is None else str(value)


def trim_row(row):
    values = [cell_text(value) for value in row]
    while values and not values[-1].strip():
        values.pop()
    return values


def worksheet_values(rows):
    result = []
    for raw in rows:
        values = trim_row(raw)
        if not values:
            continue
        result.append(values)
        if len(result) > MAX_ROWS + 80:
            raise StatementError("This workbook has too many rows. Split the statement before uploading.")
    return result


def xlsx_sheets(content):
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        with ZipFile(BytesIO(content)) as archive:
            files = archive.infolist()
            if len(files) > 512 or sum(file.file_size for file in files) > EXCEL_ZIP_LIMIT:
                raise StatementError("This Excel workbook is too large when opened. Split the statement before uploading.")
            if "xl/workbook.xml" not in archive.namelist():
                raise StatementError("This archive is not an Excel workbook. Upload the statement file directly.")
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True, keep_links=False)
        try:
            sheets = [sheet for sheet in workbook.worksheets if sheet.sheet_state == "visible"]
            if len(sheets) > MAX_SHEETS:
                raise StatementError("The workbook has too many visible sheets. Upload only the transaction sheets.")
            for sheet in sheets:
                # Some exports advertise A1:A1 even when the worksheet contains a full table.
                if sheet.max_row == sheet.max_column == 1:
                    sheet.reset_dimensions()
            return [worksheet_values(sheet.iter_rows(max_col=MAX_COLUMNS, values_only=True)) for sheet in sheets]
        finally:
            workbook.close()
    except StatementError:
        raise
    except (BadZipFile, InvalidFileException, KeyError, ValueError, OSError, ParseError, DefusedXmlException):
        raise StatementError("The workbook could not be opened. Try saving it as an unprotected XLSX or CSV.") from None


def xls_sheets(content):
    import xlrd

    def values(sheet, modes):
        for index in range(sheet.nrows):
            yield [xlrd.xldate_as_datetime(cell.value, modes) if cell.ctype == xlrd.XL_CELL_DATE else cell.value
                   for cell in sheet.row_slice(index, end_colx=MAX_COLUMNS)]

    workbook = None
    try:
        workbook = xlrd.open_workbook(file_contents=content, on_demand=True)
        if workbook.nsheets > MAX_SHEETS:
            raise StatementError("The workbook has too many sheets. Upload only the transaction sheets.")
        return [worksheet_values(values(workbook.sheet_by_index(index), workbook.datemode))
                for index in range(workbook.nsheets)]
    except (xlrd.XLRDError, ValueError, OverflowError, OSError):
        raise StatementError("The workbook could not be opened. Try saving it as an unprotected XLSX or CSV.") from None
    finally:
        if workbook is not None:
            workbook.release_resources()


def book_sheets(content, kind):
    return xlsx_sheets(content) if kind == "xlsx" else xls_sheets(content)


def parse_workbook(sheets, *, usd_inr=None):
    us_tax = parse_indmoney_tax(sheets)
    if us_tax is not None:
        return us_tax

    us_holdings = parse_indmoney_holdings(sheets, usd_inr=usd_inr)
    if us_holdings is not None:
        return us_holdings

    kite = parse_kite_holdings(sheets)
    if kite is not None:
        return kite

    combined = {}
    warnings = []
    for rows in sheets:
        for offset, row in enumerate(rows[:60]):
            headers = {value.strip().lower() for value in row}
            if LEDGER_COLUMNS <= headers or bank_columns(row):
                output = StringIO(newline="")
                writer = csv.writer(output)
                # Use the same bank identity hints and transaction mapping as a CSV export.
                data = rows if not LEDGER_COLUMNS <= headers else rows[offset:]
                writer.writerows(data)
                statement = parse_csv(output.getvalue().encode("utf-8"))
                for item in statement.rows:
                    combined.setdefault((item["source"], item["source_id"]), item)
                warnings.extend(statement.warnings)
                if len(combined) > MAX_ROWS:
                    raise StatementError(f"A statement can contain up to {MAX_ROWS:,} transactions.")
                break
    if not combined:
        raise StatementError("The workbook opened, but its transaction columns could not be mapped. Open a review to continue.")
    return Statement(list(combined.values()), list(dict.fromkeys(warnings)))


def parse_ofx(text):
    transactions = []
    preamble = text.split("<STMTTRN>", 1)[0]
    acct = ofx_field(preamble, "ACCTID")
    bank = ofx_field(preamble, "BANKID")
    for match in re.finditer(r"<STMTTRN>(.*?)</STMTTRN>", text, re.I | re.S):
        fields = match[1]
        try:
            posted = datetime.strptime(ofx_field(fields, "DTPOSTED")[:8], "%Y%m%d").date()
            value = number(ofx_field(fields, "TRNAMT"), signed=True)
        except (ValueError, InvalidOperation):
            raise StatementError("The OFX export contains an invalid transaction date or amount.") from None
        if value:
            label = ofx_field(fields, "NAME") or ofx_field(fields, "MEMO") or "Bank transaction"
            transactions.append((posted, label, value, None, ofx_field(fields, "FITID")))
        if len(transactions) > MAX_ROWS:
            break
    hint = f"Account No: {acct}" if re.fullmatch(r"[\dxX*]{5,24}", acct) else ""
    return normalize_transactions(transactions, hint + " " + bank, "bank_ofx")


def ofx_field(text, key):
    match = re.search(rf"<{key}>\s*([^<\r\n]+)", text, re.I)
    return match[1].strip() if match else ""


def import_document(content, password, *, usd_inr=None):
    kind = file_kind(content)
    if kind == "pdf":
        return parse_pdf(content, password)
    if kind in {"xlsx", "xls"}:
        return parse_workbook(book_sheets(content, kind), usd_inr=usd_inr)
    if kind == "image":
        # OCR-derived rows require approval even when a table layout was recognized.
        raise StatementError("Open a review to read your statement image and verify the recognized transactions.")
    text = decode_statement(content)
    if re.search(r"<OFX(?:\s[^>]*)?>", text, re.I):
        return parse_ofx(text)
    return parse_csv(text.encode("utf-8"))
