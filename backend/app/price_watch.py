import logging
import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import httpx

from .config import Settings
from .ingestion.price_fetcher import FETCH_TIMEOUT, PRICE_TABLE, fetch_watchlist_prices, record_check
from .notifier import smtp_connection
from .store import Store, StoreError

logger = logging.getLogger(__name__)
WATCH_SELECT = ("id,marketplace,product_url,title,target_price,last_price,lowest_price,last_status,"
                "check_message,last_checked_at,price_checked_at,last_price_source,"
                "price_watch_alerts(status,triggered_at,sent_at,reason)")


def watch_rows(store, user_id, token, watch_id=None):
    filters = {"id": f"eq.{watch_id}", "limit": 1} if watch_id else {"order": "created_at.desc", "limit": 100}
    return store.get(PRICE_TABLE, user_id=user_id, token=token, select=WATCH_SELECT,
                     **{"price_watch_alerts.order": "triggered_at.desc", "price_watch_alerts.limit": 1}, **filters)


def alert_state(store, user_id, alert_id, previous, state):
    data = {"status": state}
    if state == "sent":
        data["sent_at"] = datetime.now(timezone.utc).isoformat()
    rows = store.request("PATCH", "rest/v1/price_watch_alerts", params={
        "id": f"eq.{alert_id}", "user_id": f"eq.{user_id}", "status": f"eq.{previous}",
    }, data=data, prefer="return=representation")
    return bool(rows)


def price_email(sender, recipient, watch, alert):
    message = EmailMessage()
    dropped = alert.get("reason") == "drop"
    subject = "Price dropped" if dropped else "Target price reached"
    comparison = "Previous checked price" if dropped else "Your target"
    message["Subject"] = f"{subject} · ₹{alert['price']}"
    message["From"] = sender
    message["To"] = recipient
    name = watch.get("title") or ("Amazon India product" if watch["marketplace"] == "amazon" else "Flipkart product")
    message.set_content(
        f"{name}\n\n"
        f"Price observed: ₹{alert['price']}\n{comparison}: ₹{alert['target_price']}\n\n"
        f"{watch['product_url']}\n\nPrices and availability may change before checkout."
    )
    return message


def deliver_pending_alerts(store, watch, recipient):
    sender = store.settings.smtp
    if not recipient or not sender:
        return
    user_id = watch["user_id"]
    pending = store.get("price_watch_alerts", user_id=user_id, watch_id=f"eq.{watch['id']}", status="eq.pending",
                        order="triggered_at.asc", limit=5)
    for alert in pending:
        claimed = False
        try:
            with smtp_connection(sender) as smtp:
                claimed = alert_state(store, user_id, alert["id"], "pending", "sending")
                if claimed:
                    smtp.send_message(price_email(sender.from_email, recipient, watch, alert))
                    alert_state(store, user_id, alert["id"], "sending", "sent")
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError):
            if claimed:
                alert_state(store, user_id, alert["id"], "sending", "pending")
            return
        except (OSError, smtplib.SMTPException):
            # If the connection drops during send, keep the claimed state to avoid duplicate mail.
            return


def refresh_watch(store, client, watch, recipient):
    last_checked = watch["last_checked_at"]
    if not last_checked or datetime.now(timezone.utc) - datetime.fromisoformat(last_checked) >= timedelta(minutes=5):
        _, quote, started = next(fetch_watchlist_prices(client, [watch]))
        watch = record_check(store, watch, quote, started) or watch
    deliver_pending_alerts(store, watch, recipient)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    settings = Settings.load()
    store = Store(settings)
    failures = 0
    try:
        # Snapshot all rows before updating the timestamps used to sort them.
        watches = list(store.pages(PRICE_TABLE, order="last_checked_at.asc.nullsfirst,id.asc"))
        with httpx.Client(timeout=FETCH_TIMEOUT) as client:
            for watch, quote, started in fetch_watchlist_prices(client, watches):
                try:
                    saved = record_check(store, watch, quote, started) or watch
                    if settings.smtp:
                        deliver_pending_alerts(store, saved, store.account_email(watch["user_id"]))
                except StoreError as error:
                    failures += 1
                    logger.error("Price watch could not be processed (%s).", type(error).__name__)
        logger.info("Processed %d price watches with %d failures.", len(watches), failures)
    except StoreError as error:
        logger.error("Price watch lookup failed (%s).", error.status)
        return 1
    finally:
        store.client.close()
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
