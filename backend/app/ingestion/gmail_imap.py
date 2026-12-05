import imaplib
import re
import ssl
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from time import monotonic

from ..config import IST
from .statement_parser import MAX_BYTES, StatementError, entry, fingerprint, number, parse_pdf

LABEL = '"FinAlerts"'
MAX_MESSAGE_BYTES = 12 * 1024 * 1024
CURRENCY = r"(?:INR\b|RS\.?\s*|₹)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)(?![\d,])"
DIRECTION = r"\b(debited|credited|spent|withdrawn|received|paid|deducted|debit|credit)\b"
DIRECTION_FIRST = re.compile(DIRECTION + r"(?:\s+(?:by|with|for|of|amount|a|sum)){0,5}\s*[:=-]?\s*" + CURRENCY, re.I)
AMOUNT_FIRST = re.compile(CURRENCY + r"(?:\s+(?:was|has|been|is|successfully)){0,5}\s*" + DIRECTION, re.I)
MERCHANT = re.compile(r"\b(?:Info\s*:\s*|Merchant\s*:\s*|(?:at|to|towards|from)\s+)(?=[A-Za-z0-9])", re.I)
MERCHANT_END = re.compile(r"\s+(?:on\s+(?=\d)|using\b|via\b|ref(?:erence)?\b|avl\b|available\b|balance\b)", re.I)
ACCOUNT = re.compile(r"^(?:your\b|a/c\b|account\b|card\b|bank a/c\b|xx+\d|\d{4}\b)", re.I)


class MailError(RuntimeError):
    pass


class BodyText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


@dataclass
class IngestionResult:
    inserted: int = 0
    unread: int = 0


def alert_entry(text, day, message_id):
    match = DIRECTION_FIRST.search(text)
    if match:
        direction, amount = match.groups()
    elif match := AMOUNT_FIRST.search(text):
        amount, direction = match.groups()
    else:
        return None
    kind = "income" if direction.lower() in {"credited", "credit", "received"} else "expense"
    counterparty = "Bank credit" if kind == "income" else "Bank debit"
    tail = text[match.end():]
    for candidate in MERCHANT.finditer(tail):
        phrase = re.split(r"[\r\n;]", tail[candidate.end():candidate.end() + 91], maxsplit=1)[0]
        name = MERCHANT_END.split(phrase, maxsplit=1)[0].strip(" .,-:")
        if name and not ACCOUNT.match(name):
            counterparty = name
            break
    return entry("gmail_alert", kind, counterparty, number(amount), day, {}, source_id=message_id)


def parse_message(raw, stable_id, cas_password, fallback_date):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    rows = []
    for attachment in message.iter_attachments():
        filename = attachment.get_filename() or ""
        if attachment.get_content_type() != "application/pdf" and not filename.lower().endswith(".pdf"):
            continue
        data = attachment.get_payload(decode=True)
        if not data or len(data) > MAX_BYTES:
            raise StatementError("Unsupported CAS attachment size.")
        rows.extend(parse_pdf(data, cas_password).rows)
    if rows:
        return list({(row["source"], row["source_id"]): row for row in rows}.values())

    body = message.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body else ""
    if body and body.get_content_type() == "text/html":
        extracted = BodyText()
        extracted.feed(text)
        text = " ".join(extracted.parts)
    try:
        timestamp = parsedate_to_datetime(str(message["Date"]))
        day = timestamp.astimezone(IST).date() if timestamp.tzinfo else timestamp.date()
    except (ValueError, TypeError, OverflowError):
        day = fallback_date
    alert = alert_entry(text, day, stable_id) or alert_entry(str(message.get("Subject", "")), day, stable_id)
    return [alert] if alert else []


def checked(status, data):
    if status != "OK":
        raise MailError("Gmail IMAP rejected a command. Check the FinAlerts label and App Password.")
    return data


def ingest_gmail(store, user_id, email, password, cas_password, day):
    result = IngestionResult()
    deadline = monotonic() + 180
    try:
        with imaplib.IMAP4_SSL("imap.gmail.com", 993, ssl_context=ssl.create_default_context(), timeout=12) as mailbox:
            checked(*mailbox.login(email, password))
            checked(*mailbox.select(LABEL))
            uids = checked(*mailbox.uid("search", None, "UNSEEN"))[0].split()
            validity = mailbox.response("UIDVALIDITY")[1][0]
            for index, uid in enumerate(uids):
                if index >= 80 or monotonic() >= deadline:
                    result.unread += len(uids) - index
                    break
                headers = checked(*mailbox.uid("fetch", uid, "(RFC822.SIZE X-GM-MSGID)"))
                attributes = b" ".join(item for item in headers if isinstance(item, bytes))
                size = re.search(rb"RFC822\.SIZE (\d+)", attributes)
                if not size or int(size[1]) > MAX_MESSAGE_BYTES:
                    result.unread += 1
                    continue
                gmail_id = re.search(rb"X-GM-MSGID (\d+)", attributes)
                reference = gmail_id[1].decode() if gmail_id else f"{validity!r}:{uid!r}"
                stable_id = fingerprint("gmail-message", email.casefold(), reference)
                payload = checked(*mailbox.uid("fetch", uid, "(BODY.PEEK[])"))
                raw = next((item[1] for item in payload if isinstance(item, tuple)), b"")
                if not raw:
                    result.unread += 1
                    continue
                try:
                    rows = parse_message(raw, stable_id, cas_password, day)
                except (StatementError, ValueError, LookupError):
                    rows = []
                if not rows:
                    result.unread += 1
                    continue
                result.inserted += store.insert_entries(user_id, rows)
                checked(*mailbox.uid("store", uid, "+FLAGS.SILENT", r"(\Seen)"))
    except (OSError, imaplib.IMAP4.error):
        raise MailError("Gmail IMAP failed. Check account access, the App Password and the FinAlerts label.") from None
    return result
