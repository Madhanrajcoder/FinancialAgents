import smtplib
import ssl
from contextlib import contextmanager
from email.message import EmailMessage
from html import escape

from .config import SmtpSettings

TITLES = {"budget": "Budget", "portfolio": "Portfolio risk", "itr": "ITR preparation"}


def digest_email(sender, recipient, day, summaries, metrics, notes, triggered_deals=()):
    message = EmailMessage()
    message["Subject"] = f"Financial digest · {day:%d %b %Y}"
    message["From"] = sender
    message["To"] = recipient
    budget = metrics["budget"]
    portfolio = metrics["portfolio"]
    itr = metrics["itr"]
    lines = {
        "budget": f"Month-to-date spending ₹{budget['spent_inr']} · income ₹{budget['income_inr']}",
        "portfolio": f"{len(portfolio['drawdowns'])} drawdowns · {len(portfolio['large_outflows'])} large outflows",
        "itr": f"STCG ₹{itr['stcg_inr']} · LTCG ₹{itr['ltcg_inr']}",
    }
    if "position_reductions" in portfolio:
        lines["portfolio"] += f" · {len(portfolio['position_reductions'])} major position exits or reductions"
    if report := itr.get("us_stock_tax_report"):
        lines["itr"] += f" · US broker report STCG ₹{report['stcg_inr']} · LTCG ₹{report['ltcg_inr']}"
    if budget["burn_pct"] is not None:
        lines["budget"] += f" · {budget['burn_pct']}% of budget used"
    plain = ["Your financial digest", *(f"{TITLES[key]}\n{lines[key]}\n{summaries[key]}" for key in TITLES), *notes]
    sections = "".join(f"<h2>{title}</h2><p>{escape(lines[key])}</p>"
                       f"<p style='white-space:pre-line'>{escape(summaries[key])}</p>" for key, title in TITLES.items())
    if triggered_deals:
        heading = "Watched products at or below target"
        deal_lines = []
        for deal in triggered_deals:
            price = f"₹{deal['current_price']}"
            if deal["price_source"] == "manual":
                price += " (manually entered)"
            deal_lines.append(f"{deal['title']} · {price} · target ₹{deal['target_price']}\n{deal['product_url']}")
        plain.append("\n".join((heading, *deal_lines)))
        sections += f"<h2>{heading}</h2><ul>" + "".join(f"<li>{escape(line)}</li>" for line in deal_lines) + "</ul>"
    message.set_content("\n\n".join(plain))
    warnings = "".join(f"<li>{escape(note)}</li>" for note in notes)
    message.add_alternative(f"<!doctype html><html><body><h1>Your financial digest</h1>{sections}"
                            f"{f'<ul>{warnings}</ul>' if warnings else ''}</body></html>", subtype="html")
    return message


@contextmanager
def smtp_connection(settings: SmtpSettings):
    # Close locally so a failed QUIT cannot change the outcome of successful delivery.
    context = ssl.create_default_context()
    if settings.port == 465:
        connection = smtplib.SMTP_SSL(settings.host, settings.port, timeout=15, context=context)
    else:
        connection = smtplib.SMTP(settings.host, settings.port, timeout=15)
    try:
        if settings.port != 465:
            connection.starttls(context=context)
        if settings.username:
            connection.login(settings.username, settings.password)
        yield connection
    finally:
        connection.close()
