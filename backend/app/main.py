from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import unquote
from uuid import UUID, uuid4, uuid5

import httpx

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from cryptography.exceptions import InvalidTag
from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr, model_validator
from starlette.concurrency import run_in_threadpool

from .config import ROOT, Settings, is_publishable, today_ist
from .crypto import VaultCipher
from .engines.agent_runner import DEFAULT_MODELS, AgentError, answer_domain_chat
from .engines.chat_context import CONTEXT_BUILDERS
from .engines.portfolio_chat import answer_question, broker_delta_context, portfolio_context
from .engines.portfolio_news import NewsUnavailable, company_name, fetch_company_news
from .engines.spending import analyze_spending
from .ingestion.indmoney_holdings import StatementExchangeRateRequired
from .ingestion.price_fetcher import FETCH_TIMEOUT, PRICE_TABLE, Observation, ProductError, record_check, resolve_product_link
from .ingestion.statement_parser import MAX_BYTES, StatementError, StatementReviewRequired, parse_csv, parse_pdf
from .ingestion.statement_files import import_document
from .ingestion.statement_review import ai_review, document_review
from .pipeline_runner import PipelineError, calculate, ledger_for_calculation, run_user
from .price_watch import deliver_pending_alerts, refresh_watch, watch_rows
from .store import Store, StoreError

Provider = Literal["gemini", "groq", "openai"]
Domain = Literal["budget", "portfolio", "itr"]
Money = Annotated[Decimal, Field(gt=0, max_digits=20, decimal_places=2)]
Percent = Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]
ModelName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}(?:/[A-Za-z0-9][A-Za-z0-9._:-]{0,99})?$", max_length=100)]
bearer = HTTPBearer(auto_error=False)
CHAT_PAGE_SIZE = 40
CHAT_MEMORY_SIZE = 12


class VaultPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    llm_provider: Provider = "gemini"
    llm_model: ModelName | None = None
    llm_api_key: Annotated[SecretStr, Field(min_length=1, max_length=1024)] | None = None
    gmail_email: EmailStr | None = None
    gmail_app_password: Annotated[SecretStr, Field(max_length=32)] | None = None
    cas_password: Annotated[SecretStr, Field(min_length=1, max_length=256)] | None = None
    indmoney_token: Annotated[SecretStr, Field(min_length=1, max_length=4096)] | None = None
    daily_enabled: bool = False
    monthly_budget: Money | None = None
    drawdown_threshold_pct: Percent = Decimal(3)
    large_outflow_limit: Money = Decimal(10_000)


class RuleFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    rule_pattern: Annotated[str, Field(min_length=1, max_length=160)]
    rule_action: Annotated[str, Field(min_length=1, max_length=400)]


class RuleInput(RuleFields):
    agent_domain: Domain


class RuleBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_domain: Domain
    rules: Annotated[list[RuleFields], Field(min_length=1)]


class DomainQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: Annotated[str, Field(min_length=1, max_length=1200)]
    request_id: UUID | None = None


class PortfolioTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    holding_id: UUID | None = None
    company: Annotated[str, Field(min_length=1, max_length=120)] | None = None

    @model_validator(mode="after")
    def one_company(self):
        if (self.holding_id is None) == (self.company is None):
            raise ValueError("Select one holding or enter a company name.")
        return self


class ChatTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    role: Literal["user", "assistant"]
    text: Annotated[str, Field(min_length=1, max_length=3000)]


class PortfolioQuestion(PortfolioTarget):
    question: Annotated[str, Field(min_length=1, max_length=1200)]
    history: Annotated[list[ChatTurn], Field(max_length=8)] = Field(default_factory=list)


WatchPrice = Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)]


class NewPriceWatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    url: Annotated[str, Field(min_length=1, max_length=2048)]
    target_price: WatchPrice | None = None


class ManualPrice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    last_price: WatchPrice


def vault_view(row, email, app_sender):
    row = row or {}
    return {
        "llm_provider": row.get("llm_provider", "gemini"),
        "llm_model": row.get("llm_model", DEFAULT_MODELS["gemini"]),
        "gmail_email": row.get("gmail_email"), "alert_email": email, "app_sender_configured": app_sender,
        "daily_enabled": row.get("daily_enabled", False), "monthly_budget": row.get("monthly_budget"),
        "drawdown_threshold_pct": row.get("drawdown_threshold_pct", 3),
        "large_outflow_limit": row.get("large_outflow_limit", 10_000),
        "llm_key_saved": bool(row.get("encrypted_llm_key")),
        "gmail_password_saved": bool(row.get("encrypted_imap_pass")),
        "cas_password_saved": bool(row.get("encrypted_cas_pass")),
        "indmoney_token_saved": bool(row.get("encrypted_indmoney_token")),
        "token_updated_at": row.get("token_updated_at"),
    }


def vault_changes(body, old, email, user_id, cipher, app_sender):
    changes = body.model_dump(mode="json", exclude_unset=True,
                              exclude={"llm_api_key", "gmail_app_password", "cas_password", "indmoney_token"})
    provider = changes.get("llm_provider", old.get("llm_provider", "gemini"))
    provider_changed = provider != old.get("llm_provider", "gemini")
    if provider_changed and old.get("encrypted_llm_key") and not body.llm_api_key:
        raise HTTPException(422, "Enter an API key for the new provider.")
    if not old or provider_changed or "llm_api_key" in body.model_fields_set:
        changes["llm_provider"] = provider
    else:
        changes.pop("llm_provider", None)
    if (provider_changed and "llm_model" not in changes) or ("llm_model" in changes and not changes["llm_model"]):
        changes["llm_model"] = DEFAULT_MODELS[provider]
    if provider == "gemini" and "/" in str(changes.get("llm_model", "")):
        raise HTTPException(422, "Enter the Gemini model ID without a models/ prefix.")
    if not old and not email:
        raise HTTPException(422, "Confirm your sign-in email before saving vault settings.")
    if email and old.get("alert_email") != email:
        changes["alert_email"] = email
    secrets = {"llm_api_key": ("encrypted_llm_key", f"llm:{provider}"),
               "gmail_app_password": ("encrypted_imap_pass", "imap"), "cas_password": ("encrypted_cas_pass", "cas"),
               "indmoney_token": ("encrypted_indmoney_token", "indmoney")}
    for field, (column, bound_field) in secrets.items():
        if field not in body.model_fields_set:
            continue
        secret = getattr(body, field)
        value = secret.get_secret_value() if secret else None
        if field == "gmail_app_password" and value is not None:
            value = "".join(value.split())
            if len(value) != 16 or not value.isascii() or not value.isalpha():
                raise HTTPException(422, "Enter the 16-letter Google App Password.")
        if field == "llm_api_key" and value is not None:
            value = value.strip()
            if not value.isascii() or any(char.isspace() for char in value) or not value:
                raise HTTPException(422, "Enter a valid model API key.")
        if field == "indmoney_token":
            if value is not None:
                value = value.strip().removeprefix("Bearer ").strip()
                if not value or any(not 33 <= ord(char) <= 126 for char in value):
                    raise HTTPException(422, "Enter a valid INDmoney access token.")
            changes["token_updated_at"] = datetime.now(timezone.utc).isoformat() if value else None
        changes[column] = cipher.encrypt(value, user_id, bound_field) if value else None
    if ("gmail_email" in changes and (changes["gmail_email"] or email) != (old.get("gmail_email") or email)
            and "encrypted_imap_pass" not in changes):
        changes["encrypted_imap_pass"] = None
    combined = old | changes
    if combined.get("encrypted_imap_pass") and not (combined.get("gmail_email") or email):
        raise HTTPException(422, "Enter the Gmail address for the App Password.")
    if combined.get("daily_enabled"):
        if not email or not combined.get("encrypted_llm_key"):
            raise HTTPException(422, "Daily digests require a confirmed sign-in email and a model API key.")
        if not app_sender and not combined.get("encrypted_imap_pass"):
            raise HTTPException(422, "Email delivery needs an app SMTP sender or a saved Google App Password.")
    return changes


def create_app(settings=None, store=None):
    settings = settings or Settings.load()
    store = store or Store(settings)

    @asynccontextmanager
    async def lifespan(_app):
        yield
        store.client.close()

    app = FastAPI(title="Financial Agent", lifespan=lifespan)
    if settings.cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_origins),
                           allow_methods=["GET", "POST", "PATCH", "DELETE"],
                           allow_headers=["Authorization", "Content-Type", "X-Statement-Password", "X-Statement-USD-INR"])

    @app.middleware("http")
    async def prevent_api_caching(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    def current_user(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
        if credentials is None:
            raise HTTPException(401, "Sign in to continue.")
        try:
            user_id, email = store.authenticate(credentials.credentials)
        except StoreError as error:
            if error.status in (400, 401, 403):
                raise HTTPException(401, "Your session expired. Sign in again.") from None
            raise
        return user_id, email, credentials.credentials

    def vault_cipher():
        try:
            return VaultCipher(settings.master_key)
        except ValueError:
            raise HTTPException(503, "Vault encryption has not been configured on the server.") from None

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, error):
        fields = sorted({str(detail["loc"][-1]) for detail in error.errors() if detail["loc"]})
        return JSONResponse({"detail": "Invalid request" + (f" ({', '.join(fields)})." if fields else ".")}, status_code=422)

    @app.exception_handler(StoreError)
    async def database_error(_request, error):
        if error.status == 409:
            return JSONResponse({"detail": "This record conflicts with a saved record. Refresh and try again."}, status_code=409)
        if _request.url.path.startswith("/api/price-watches") and error.code in {"PGRST202", "PGRST204", "PGRST205", "42501", "42703", "42P01"}:
            return JSONResponse({"detail": "Set up Price Watch once by running supabase/price_watch.sql in the Supabase SQL Editor, then refresh this page."},
                                status_code=503)
        if error.code in {"PGRST202", "PGRST205", "42P01"}:
            return JSONResponse({"detail": "The database schema needs setup. Run supabase/schema.sql in the Supabase SQL Editor."},
                                status_code=503)
        return JSONResponse({"detail": "Supabase could not complete the request."}, status_code=503)

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/config")
    def public_config():
        if not settings.supabase_url or not is_publishable(settings.public_key):
            raise HTTPException(503, "Set SUPABASE_URL and a publishable SUPABASE_PUBLIC_KEY to enable sign-in.")
        return {"supabase_url": settings.supabase_url, "supabase_key": settings.public_key, "models": DEFAULT_MODELS}

    @app.get("/api/vault")
    def read_vault(user=Depends(current_user)):
        user_id, email, _ = user
        return vault_view(store.vault(user_id), email, settings.smtp is not None)

    @app.patch("/api/vault")
    def save_vault(body: VaultPatch, user=Depends(current_user), cipher=Depends(vault_cipher)):
        user_id, email, _ = user
        old = store.vault(user_id) or {}
        app_sender = settings.smtp is not None
        changes = vault_changes(body, old, email, user_id, cipher, app_sender)
        saved = store.save_vault(user_id, changes, old.get("revision")) if changes else old
        return vault_view(saved, email, app_sender)

    @app.get("/api/chat/{domain}/history")
    def read_chat(domain: Domain, before: datetime | None = None, user=Depends(current_user)):
        user_id, _, token = user
        if before is not None and before.tzinfo is None:
            raise HTTPException(422, "The history cursor needs a time zone.")
        rows = store.chat_messages(user_id, domain, token, limit=CHAT_PAGE_SIZE + 1, before=before)
        page = rows[:CHAT_PAGE_SIZE]
        return {"messages": list(reversed(page)),
                "next_before": page[-1]["created_at"] if len(rows) > CHAT_PAGE_SIZE else None}

    @app.delete("/api/chat/{domain}/history", status_code=204)
    def clear_chat(domain: Domain, user=Depends(current_user)):
        user_id, _, token = user
        store.clear_chat(user_id, domain, token)

    @app.post("/api/chat/{domain}")
    def send_chat(domain: Domain, body: DomainQuestion, user=Depends(current_user)):
        user_id, _, token = user
        request_id = body.request_id or uuid4()
        question_id = uuid5(request_id, f"{user_id}:{domain}:question")
        reply_id = uuid5(request_id, f"{user_id}:{domain}:reply")
        if body.request_id:
            existing = store.chat_messages(user_id, domain, token, limit=2, ids=(question_id, reply_id))
            if existing:
                if len(existing) != 2 or existing[-1]["content"] != body.question:
                    raise HTTPException(409, "This chat request ID has already been used. Send a new message.")
                return {"messages": list(reversed(existing))}

        vault = store.vault(user_id) or {}
        if not vault.get("encrypted_llm_key"):
            raise HTTPException(422, "Save your model API key in Vault settings to start chatting.")
        provider = vault["llm_provider"]
        try:
            key = vault_cipher().decrypt(vault["encrypted_llm_key"], user_id, f"llm:{provider}")
        except (InvalidTag, ValueError):
            raise HTTPException(422, "Re-save your model API key in Vault settings and try again.") from None

        recent = store.chat_messages(user_id, domain, token, limit=CHAT_MEMORY_SIZE)
        head = recent[0]["id"] if recent else None
        history = [{field: row[field] for field in ("role", "content")} for row in reversed(recent)]
        period_hint = " ".join([*(row["content"] for row in history if row["role"] == "user"), body.question])
        context = CONTEXT_BUILDERS[domain](store, user_id, token, today_ist(), vault, period_hint)
        rules = store.agent_rules(user_id, domain, token)
        try:
            reply = answer_domain_chat(domain, provider, vault["llm_model"], key, body.question, context, history, rules)
        except AgentError as error:
            raise HTTPException(502, str(error)) from None
        try:
            rows = store.append_chat_turn(user_id, domain, token, head, question_id, reply_id, body.question, reply)
        except StoreError as error:
            if error.status == 409:
                raise HTTPException(409, "This chat changed while the reply was being prepared. Review the history and try again.") from None
            raise
        rows.sort(key=lambda row: row["created_at"])
        return {"messages": [{field: row[field] for field in ("id", "role", "content", "created_at")} for row in rows]}

    @app.get("/api/summary")
    def summary(user=Depends(current_user)):
        user_id, _, token = user
        day = today_ist()
        rows = ledger_for_calculation(store, user_id, day, token)
        vault = store.vault(user_id) or {}
        snapshot = previous = None
        if vault.get("encrypted_indmoney_token"):
            try:
                snapshot = store.indmoney_snapshot(user_id, day, token=token)
                if snapshot is not None:
                    previous = store.indmoney_snapshot(user_id, day, previous=True, token=token)
            except StoreError:
                snapshot = None
        metrics = calculate(rows, day, vault, snapshot=snapshot, previous=previous)
        last_run = store.get("pipeline_runs", user_id=user_id, token=token, select="run_date,status,updated_at", limit=1)
        return {"as_of": day, **metrics, "last_run": last_run[0] if last_run else None}

    def portfolio_target(body, user):
        user_id, _, token = user
        holding = None
        if body.holding_id is not None:
            rows = store.get("ledger_entries", user_id=user_id, token=token, id=f"eq.{body.holding_id}",
                             entry_type="eq.holding", limit=1)
            if not rows:
                raise HTTPException(404, "This holding could not be found in your portfolio.")
            holding = rows[0]
        try:
            if holding:
                metadata = holding["metadata"]
                return company_name(holding["symbol_or_merchant"], metadata.get("market_symbol"), metadata.get("asset_id")), holding
            return company_name(body.company), None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

    def check_news(company):
        try:
            return fetch_company_news(company)
        except NewsUnavailable as error:
            return {"company": company, "status": "unavailable", "checked_at": None, "articles": [], "message": str(error)}

    @app.post("/api/portfolio/news")
    def portfolio_news(body: PortfolioTarget, user=Depends(current_user)):
        company, _ = portfolio_target(body, user)
        return check_news(company)

    @app.post("/api/portfolio/chat")
    def portfolio_chat(body: PortfolioQuestion, user=Depends(current_user), cipher=Depends(vault_cipher)):
        user_id, _, token = user
        company, holding = portfolio_target(body, user)
        news = check_news(company)
        vault = store.vault(user_id) or {}
        if not vault.get("encrypted_llm_key"):
            raise HTTPException(422, "Save a model API key in the Vault to use portfolio chat.")
        context = None
        if holding:
            day = today_ist()
            if holding.get("source") == "indmoney":
                snapshot = store.indmoney_snapshot(user_id, day, token=token)
                previous = store.indmoney_snapshot(user_id, day, previous=True, token=token)
                context = broker_delta_context(snapshot, previous, holding, day, vault["drawdown_threshold_pct"],
                                               vault["large_outflow_limit"])
            else:
                rows = list(store.pages("ledger_entries", user_id=user_id, token=token, entry_type="eq.holding",
                                        source="neq.indmoney", txn_date=f"lte.{day}", order="txn_date.desc,id.desc"))
                context = portfolio_context(rows, holding, day, vault["drawdown_threshold_pct"])
        rules = store.get("agent_rules", user_id=user_id, token=token, agent_domain="eq.portfolio",
                          select="agent_domain,rule_pattern,rule_action", order="created_at.asc,id.asc", limit=30)
        provider = vault["llm_provider"]
        try:
            key = cipher.decrypt(vault["encrypted_llm_key"], user_id, f"llm:{provider}")
            answer = answer_question(provider, vault["llm_model"], key, company, context, news, body.question,
                                     [turn.model_dump() for turn in body.history], rules)
        except (InvalidTag, ValueError):
            raise HTTPException(422, "Re-save your model API key in the Vault and try again.") from None
        except AgentError as error:
            raise HTTPException(502, str(error)) from None
        return {"answer": answer, "news": news}

    @app.post("/api/spending/analyze")
    def spending_review(
        month: Annotated[str | None, Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")] = None,
        user=Depends(current_user),
        cipher=Depends(vault_cipher),
    ):
        user_id, _, token = user
        today = today_ist()
        if not month:
            recent = store.get("ledger_entries", user_id=user_id, token=token, entry_type="eq.expense",
                               txn_date=f"lte.{today}", order="txn_date.desc", limit=1, select="txn_date")
            month = recent[0]["txn_date"][:7] if recent else str(today)[:7]
        try:
            start = date.fromisoformat(month + "-01")
            if start > today:
                raise ValueError
            next_month = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
        except ValueError:
            raise HTTPException(422, "Choose the current month or an earlier month.") from None
        rows = list(store.pages("ledger_entries", user_id=user_id, token=token, entry_type="in.(income,expense)",
                                order="txn_date.desc,id.desc", select="amount,entry_type,metadata,symbol_or_merchant,txn_date",
                                **{"and": f"(txn_date.gte.{start},txn_date.lt.{next_month},txn_date.lte.{today})"}))
        rules = store.get("agent_rules", user_id=user_id, token=token, agent_domain="eq.budget",
                          select="agent_domain,rule_pattern,rule_action", order="created_at.asc,id.asc", limit=30)
        return analyze_spending(rows, month, store.vault(user_id) or {}, cipher, user_id, rules)

    @app.get("/api/price-watches")
    def list_price_watches(user=Depends(current_user)):
        user_id, email, token = user
        watches = watch_rows(store, user_id, token)
        return {"watches": watches, "sender_configured": bool(settings.smtp), "email_ready": bool(email and settings.smtp)}

    def user_watch(watch_id, user_id, token):
        rows = watch_rows(store, user_id, token, watch_id)
        if not rows:
            raise HTTPException(404, "This product is not in your watchlist.")
        return rows[0]

    @app.post("/api/price-watches", status_code=201)
    def add_price_watch(body: NewPriceWatch, user=Depends(current_user)):
        user_id, email, token = user
        try:
            product = resolve_product_link(body.url)
        except ProductError as error:
            raise HTTPException(422, str(error)) from None
        rows = store.request("POST", f"rest/v1/{PRICE_TABLE}", data={
            "user_id": str(user_id), "marketplace": product.marketplace, "product_key": product.key,
            "product_url": product.url, "target_price": str(body.target_price) if body.target_price is not None else None,
        }, prefer="return=representation")
        watch = rows[0]
        with httpx.Client(timeout=FETCH_TIMEOUT) as client:
            refresh_watch(store, client, watch, email)
        return user_watch(watch["id"], user_id, token)

    @app.post("/api/price-watches/{watch_id}/check")
    def check_price_watch(watch_id: UUID, user=Depends(current_user)):
        user_id, email, token = user
        watch = {**user_watch(watch_id, user_id, token), "user_id": str(user_id)}
        with httpx.Client(timeout=FETCH_TIMEOUT) as client:
            refresh_watch(store, client, watch, email)
        return user_watch(watch_id, user_id, token)

    @app.patch("/api/price-watches/{watch_id}")
    def update_price_watch(watch_id: UUID, body: ManualPrice, user=Depends(current_user)):
        user_id, email, token = user
        watch = {**user_watch(watch_id, user_id, token), "user_id": str(user_id)}
        saved = record_check(store, watch, Observation("manual", body.last_price), datetime.now(timezone.utc))
        if saved:
            deliver_pending_alerts(store, saved, email)
        return user_watch(watch_id, user_id, token)

    @app.delete("/api/price-watches/{watch_id}", status_code=204)
    def remove_price_watch(watch_id: UUID, user=Depends(current_user)):
        user_id, _, token = user
        store.request("DELETE", f"rest/v1/{PRICE_TABLE}", token=token,
                      params={"id": f"eq.{watch_id}", "user_id": f"eq.{user_id}"})

    @app.get("/api/ledger")
    def recent_ledger(offset: Annotated[int, Query(ge=0, le=100_000)] = 0, user=Depends(current_user)):
        user_id, _, token = user
        rows = store.get("ledger_entries", user_id=user_id, token=token, offset=offset, limit=26,
                         order="txn_date.desc,id.desc", select="id,txn_date,source,entry_type,symbol_or_merchant,amount")
        for row in rows:
            row["amount"] = str(row["amount"])
        return {"entries": rows[:25], "has_more": len(rows) > 25}

    @app.post("/api/uploads/{kind}", openapi_extra={"requestBody": {"required": True, "content": {
        "text/csv": {"schema": {"type": "string", "format": "binary"}},
        "application/pdf": {"schema": {"type": "string", "format": "binary"}},
        "application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
    }}})
    async def upload(kind: Literal["csv", "pdf", "statement", "review", "ai-review"], request: Request, user=Depends(current_user)):
        user_id, _, token = user
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, "Statements must be 8 MB or smaller.")
            body.extend(chunk)
        if not body:
            raise HTTPException(422, "Select a statement to upload.")
        password = unquote(request.headers.get("X-Statement-Password", ""))
        if len(password) > 256:
            raise HTTPException(422, "The statement password is too long.")
        content = bytes(body)
        try:
            if kind in {"review", "ai-review"}:
                document = await run_in_threadpool(document_review, content, password)
                if kind == "review" or (document["rows"] and not document["warnings"]):
                    return document
                vault = await run_in_threadpool(store.vault, user_id)
                if not vault or not vault.get("encrypted_llm_key"):
                    raise HTTPException(422, "Save a model API key in the Vault to use AI extraction, or review the statement manually.")
                provider = vault["llm_provider"]
                try:
                    key = vault_cipher().decrypt(vault["encrypted_llm_key"], user_id, f"llm:{provider}")
                except (InvalidTag, ValueError):
                    raise HTTPException(422, "Re-save the model API key in the Vault and try again.") from None
                return await run_in_threadpool(ai_review, document, provider, vault["llm_model"], key)
            if kind == "csv":
                statement = await run_in_threadpool(parse_csv, content)
            elif kind == "pdf":
                statement = await run_in_threadpool(parse_pdf, content, password)
            else:
                try:
                    usd_inr = request.headers.get("X-Statement-USD-INR")
                    options = {"usd_inr": usd_inr} if usd_inr is not None else {}
                    statement = await run_in_threadpool(import_document, content, password, **options)
                except StatementReviewRequired as error:
                    draft = await run_in_threadpool(document_review, content, password)
                    return {"review": {**draft, "warnings": [str(error), *draft["warnings"]]}}
        except StatementExchangeRateRequired as error:
            return JSONResponse({"detail": str(error), "code": "statement_usd_inr_required"}, status_code=422)
        except StatementError as error:
            raise HTTPException(422, str(error)) from None
        except AgentError as error:
            raise HTTPException(502, str(error)) from None
        imported = await run_in_threadpool(store.insert_entries, user_id, statement.rows, token)
        return {"imported": imported, "duplicates": len(statement.rows) - imported, "warnings": statement.warnings}

    @app.get("/api/rules")
    def rules(domain: Domain, user=Depends(current_user)):
        user_id, _, token = user
        return list(store.pages("agent_rules", user_id=user_id, token=token, agent_domain=f"eq.{domain}",
                                select="id,agent_domain,rule_pattern,rule_action", order="created_at.asc,id.asc"))

    @app.post("/api/rules", status_code=201)
    def add_rule(body: RuleInput, user=Depends(current_user)):
        user_id, _, token = user
        rows = store.request("POST", "rest/v1/agent_rules", token=token, prefer="return=representation",
                             data={**body.model_dump(), "user_id": str(user_id)})
        return rows[0]

    @app.post("/api/rules/batch", status_code=204)
    def add_rules(body: RuleBatch, user=Depends(current_user)):
        user_id, _, token = user
        saved_at = datetime.now(timezone.utc)
        # Keep paste order when the agents read their first 30 rules by creation time.
        rows = [{**rule.model_dump(), "user_id": str(user_id), "agent_domain": body.agent_domain,
                 "created_at": (saved_at + timedelta(microseconds=index)).isoformat()}
                for index, rule in enumerate(body.rules)]
        try:
            store.request("POST", "rest/v1/agent_rules", token=token, data=rows)
        except StoreError as error:
            if error.code == "23505":
                raise HTTPException(409, "Each rule for this agent needs a unique When value.") from None
            raise

    @app.delete("/api/rules/{rule_id}", status_code=204)
    def delete_rule(rule_id: UUID, user=Depends(current_user)):
        user_id, _, token = user
        store.request("DELETE", "rest/v1/agent_rules", token=token,
                      params={"user_id": f"eq.{user_id}", "id": f"eq.{rule_id}"})

    @app.post("/api/pipeline/run")
    def run_now(user=Depends(current_user), cipher=Depends(vault_cipher)):
        user_id, email, _ = user
        try:
            return run_user(store, cipher, user_id, recipient=email)
        except PipelineError as error:
            raise HTTPException(422, str(error)) from None

    frontend = ROOT / "frontend" / "dist"
    if frontend.is_dir():
        app.mount("/", StaticFiles(directory=frontend, html=True), name="dashboard")
    return app


app = create_app()
