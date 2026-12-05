import logging
import smtplib
from datetime import datetime, timezone
from uuid import UUID, uuid4

import httpx
from cryptography.exceptions import InvalidTag

from .config import Settings, SmtpSettings, today_ist
from .crypto import VaultCipher
from .engines.agent_runner import DOMAINS, AgentError, run_agents
from .engines.market import fetch_quotes, usd_inr_rate
from .engines.math_engine import indmoney_portfolio, month_totals, portfolio_totals, tax_totals
from .ingestion.gmail_imap import IngestionResult, MailError, ingest_gmail
from .ingestion.indmoney_client import IndmoneyClient, IndmoneyError, IndmoneyTokenExpired, token_expired
from .ingestion.news_fetcher import fetch_holding_news
from .ingestion.price_fetcher import FETCH_TIMEOUT, PRICE_TABLE, evaluate_watchlist
from .notifier import digest_email, smtp_connection
from .store import Store, StoreError

logger = logging.getLogger(__name__)


class PipelineError(RuntimeError):
    pass


def ledger_for_calculation(store, user_id, day, token=None):
    return list(store.pages("ledger_entries", user_id=user_id, token=token,
                            source="neq.indmoney", txn_date=f"lte.{day}", order="txn_date.asc,id.asc"))


def calculate(rows, day, vault, quotes=None, *, snapshot=None, previous=None):
    vault = vault or {}
    threshold = vault.get("drawdown_threshold_pct", 3)
    outflow_limit = vault.get("large_outflow_limit", 10_000)
    portfolio = (portfolio_totals(rows, day, threshold, outflow_limit, quotes) if snapshot is None
                 else indmoney_portfolio(rows, snapshot, previous, day, threshold, outflow_limit))
    return {
        "budget": month_totals(rows, day, vault.get("monthly_budget")),
        "portfolio": portfolio,
        "itr": tax_totals(rows, day),
    }


def sync_indmoney(store, cipher, user_id, day, vault, notes):
    encrypted = vault.get("encrypted_indmoney_token")
    if not encrypted:
        return None, None
    try:
        if token_expired(vault.get("token_updated_at"), datetime.now(timezone.utc)):
            raise IndmoneyTokenExpired()
        snapshot = store.indmoney_snapshot(user_id, day)
        if snapshot is None:
            token = cipher.decrypt(encrypted, user_id, "indmoney")
            with httpx.Client(timeout=12) as client:
                holdings = IndmoneyClient(client, token).fetch_snapshot(day, usd_inr_rate)
            store.save_indmoney_snapshot(user_id, day, holdings)
            snapshot = store.indmoney_snapshot(user_id, day)
            if snapshot is None:
                raise IndmoneyError("The saved snapshot could not be read.")
        return snapshot, store.indmoney_snapshot(user_id, day, previous=True)
    except IndmoneyTokenExpired:
        logger.info("INDmoney access token expired or was rejected by the broker.")
        notes.append("The INDmoney access token expired or was rejected. Update it in the Vault. "
                     "This digest used imported holdings.")
    except (InvalidTag, ValueError):
        notes.append("The saved INDmoney token could not be read. Re-save it in the Vault. "
                     "This digest used imported holdings.")
    except IndmoneyError as error:
        logger.warning("INDmoney sync unavailable: %s", error)
        notes.append(f"INDmoney holdings could not be refreshed. {error} This digest used imported holdings.")
    except StoreError as error:
        logger.warning("INDmoney snapshot storage unavailable (%s).", error.status)
        notes.append("INDmoney snapshots could not be loaded or saved. This digest used imported holdings.")
    return None, None


def watchlist_deals(store, user_id, notes):
    try:
        watches = list(store.pages(PRICE_TABLE, user_id=user_id, order="id.asc"))
    except StoreError as error:
        logger.warning("Price watchlist could not be loaded (%s).", error.status)
        notes.append("Product prices could not be checked during this digest.")
        return []
    if not watches:
        return []
    with httpx.Client(timeout=FETCH_TIMEOUT) as client:
        deals, failures = evaluate_watchlist(store, client, watches)
    if failures:
        notes.append(f"Automatic price checks were unavailable for {failures} watched product(s).")
    return deals


def run_user(store, cipher, user_id, vault=None, *, recipient):
    vault = vault or store.vault(user_id) or {}
    sender = store.settings.smtp
    encrypted_pass = vault.get("encrypted_imap_pass")
    if not recipient:
        raise PipelineError("Confirm your sign-in email to receive digests.")
    if not vault.get("encrypted_llm_key"):
        raise PipelineError("Save a model API key in the vault to generate digests.")
    if not sender and not encrypted_pass:
        raise PipelineError("Email delivery needs an app SMTP sender or a saved Google App Password.")
    day = today_ist()
    lease_id = uuid4()
    if not store.claim_pipeline(user_id, day, lease_id):
        return {"status": "skipped", "message": "A digest is already sent, pending confirmation, or running today."}

    def transition(old, new):
        now = datetime.now(timezone.utc).isoformat()
        return store.update_run(user_id, lease_id, old, new, now=now)

    stage = "running"
    try:
        provider = vault["llm_provider"]
        ingestion = IngestionResult()
        notes = []
        if encrypted_pass:
            gmail = vault.get("gmail_email") or recipient
            app_password = cipher.decrypt(encrypted_pass, user_id, "imap")
            if not sender:
                sender = SmtpSettings("smtp.gmail.com", 465, gmail, gmail, app_password)
            cas_password = cipher.decrypt(vault["encrypted_cas_pass"], user_id, "cas") if vault.get("encrypted_cas_pass") else ""
            try:
                ingestion = ingest_gmail(store, user_id, gmail, app_password, cas_password, day)
            except MailError as error:
                notes.append(str(error))
        snapshot, previous = sync_indmoney(store, cipher, user_id, day, vault, notes)
        rows = ledger_for_calculation(store, user_id, day)
        quotes, missing_quotes = fetch_quotes(rows, day) if snapshot is None else ({}, 0)
        metrics = calculate(rows, day, vault, quotes, snapshot=snapshot, previous=previous)
        news_rows = rows if snapshot is None else rows + snapshot.rows
        metrics["portfolio"]["holding_news"] = fetch_holding_news(news_rows, day)
        rules = {domain: store.get("agent_rules", user_id=user_id, agent_domain=f"eq.{domain}",
                                   select="agent_domain,rule_pattern,rule_action", order="created_at.asc,id.asc", limit=30)
                 for domain in DOMAINS}
        key = cipher.decrypt(vault["encrypted_llm_key"], user_id, f"llm:{provider}")
        summaries = run_agents(metrics, rules, provider, vault["llm_model"], key)
        if ingestion.unread:
            notes.append(f"{ingestion.unread} message(s) under FinAlerts remain unread for review or a later run.")
        if missing_quotes:
            notes.append(f"Price quotes were unavailable for {missing_quotes} symbol(s). Statement values were used where available.")
        if any(metrics["itr"][key] for key in ("unclassified_sales", "unmatched_sales", "invalid_trades")):
            notes.append("Some trades lack an asset classification or sufficient purchase history. Gains shown are partial.")
        triggered_deals = watchlist_deals(store, user_id, notes)
        message = digest_email(sender.from_email, recipient, day, summaries, metrics, notes, triggered_deals)
        with smtp_connection(sender) as smtp:
            if not transition("running", "sending"):
                raise PipelineError("The processing window expired before email delivery.")
            stage = "sending"
            smtp.send_message(message)
            if not transition("sending", "sent"):
                raise PipelineError("The mail server accepted the digest, but its delivery status could not be recorded.")
        return {"status": "sent", "message": "Digest sent.", "imported": ingestion.inserted,
                "notes": notes, "triggered_deals": triggered_deals}
    except (AgentError, PipelineError) as error:
        if stage == "running":
            transition("running", "failed")
        raise PipelineError(str(error)) from None
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError):
        transition(stage, "failed")
        raise PipelineError("The mail server rejected the digest. Check the recipient and sender settings.") from None
    except (OSError, smtplib.SMTPException):
        if stage == "running":
            transition("running", "failed")
            raise PipelineError("Could not connect to the mail sender. Check its SMTP settings or Google App Password.") from None
        raise PipelineError("Email delivery could not be confirmed. Check the mailbox before running again tomorrow.") from None
    except (InvalidTag, ValueError):
        if stage == "running":
            transition("running", "failed")
        raise PipelineError("Stored settings or ledger values could not be processed.") from None
    except Exception:
        if stage == "running":
            transition("running", "failed")
        raise


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    settings = Settings.load()
    try:
        cipher = VaultCipher(settings.master_key)
    except ValueError:
        logger.error("MASTER_KEK_HEX must be a 32-byte hexadecimal key.")
        return 1
    store = Store(settings)
    failures = 0
    total = 0
    try:
        for vault in store.pages("user_vault", daily_enabled="eq.true", order="user_id.asc"):
            total += 1
            try:
                user_id = UUID(vault["user_id"])
                result = run_user(store, cipher, user_id, vault, recipient=store.account_email(user_id))
                logger.info("Account %d: %s", total, result["status"])
            except PipelineError as error:
                failures += 1
                logger.error("Account %d: %s", total, error)
            except Exception as error:
                failures += 1
                logger.error("Account %d: processing failed (%s)", total, type(error).__name__)
    except StoreError as error:
        logger.error("Scheduled account lookup failed (%s)", error.status)
        return 1
    finally:
        store.client.close()
    logger.info("Processed %d scheduled account(s) with %d failure(s)", total, failures)
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
