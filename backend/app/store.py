import json
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID, uuid4

import httpx

from .config import Settings, is_publishable


def confirmed_email(user):
    return user.get("email") if user.get("email_confirmed_at") else None


class StoreError(Exception):
    def __init__(self, status: int, code: str = ""):
        self.status = status
        self.code = code
        super().__init__(f"Supabase request failed ({status})")


@dataclass(frozen=True)
class IndmoneySnapshot:
    day: str
    rows: list[dict]


class Store:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        self.settings = settings
        self.client = httpx.Client(timeout=20, transport=transport)

    def request(self, method, path, *, token=None, params=None, data=None, prefer=None):
        key = self.settings.service_key if token is None else self.settings.public_key
        if not key or not self.settings.supabase_url or (token is not None and not is_publishable(key)):
            raise StoreError(503)
        headers = {"apikey": key}
        if token is not None or key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {token or key}"
        if prefer:
            headers["Prefer"] = prefer
        try:
            response = self.client.request(
                method, f"{self.settings.supabase_url}/{path}", headers=headers, params=params, json=data,
            )
        except httpx.RequestError:
            raise StoreError(503) from None
        if response.is_error:
            try:
                code = response.json().get("code", "")
            except (ValueError, AttributeError):
                code = ""
            raise StoreError(response.status_code, code)
        return json.loads(response.content, parse_float=Decimal) if response.content else None

    def authenticate(self, token):
        user = self.request("GET", "auth/v1/user", token=token)
        return UUID(user["id"]), confirmed_email(user)

    def account_email(self, user_id):
        data = self.request("GET", f"auth/v1/admin/users/{user_id}")
        return confirmed_email(data.get("user", data))

    def get(self, table, *, user_id=None, token=None, **filters):
        if user_id is not None:
            filters["user_id"] = f"eq.{user_id}"
        return self.request("GET", f"rest/v1/{table}", token=token, params=filters)

    def pages(self, table, *, user_id=None, token=None, **filters):
        # Advance by the actual page length so a lower PostgREST row cap works too.
        offset = 0
        while True:
            rows = self.get(table, user_id=user_id, token=token, limit=500, offset=offset, **filters)
            if not rows:
                return
            yield from rows
            offset += len(rows)

    def vault(self, user_id):
        rows = self.get("user_vault", user_id=user_id, limit=1)
        return rows[0] if rows else None

    def save_vault(self, user_id, values, revision):
        if revision:
            rows = self.request("PATCH", "rest/v1/user_vault",
                                params={"user_id": f"eq.{user_id}", "revision": f"eq.{revision}"},
                                data={**values, "revision": str(uuid4())}, prefer="return=representation")
        else:
            rows = self.request("POST", "rest/v1/user_vault", data={**values, "user_id": str(user_id)},
                                prefer="return=representation")
        if not rows:
            raise StoreError(409)
        return rows[0]

    def agent_rules(self, user_id, domain, token):
        return self.get("agent_rules", user_id=user_id, token=token, agent_domain=f"eq.{domain}",
                        select="agent_domain,rule_pattern,rule_action", order="created_at.asc,id.asc", limit=30)

    def chat_messages(self, user_id, domain, token, *, limit=41, before=None, ids=None):
        filters = {}
        if before is not None:
            filters["created_at"] = f"lt.{before.isoformat()}"
        if ids is not None:
            filters["id"] = "in.(" + ",".join(map(str, ids)) + ")"
        return self.get("chat_messages", user_id=user_id, token=token, agent_domain=f"eq.{domain}",
                        select="id,role,content,created_at", order="created_at.desc,id.desc", limit=limit, **filters)

    def append_chat_turn(self, user_id, domain, token, head, question_id, reply_id, question, reply):
        return self.request("POST", "rest/v1/rpc/append_chat_turn", token=token, data={
            "p_user_id": str(user_id), "p_domain": domain, "p_expected_head": head,
            "p_question_id": str(question_id), "p_reply_id": str(reply_id), "p_question": question, "p_reply": reply,
        })

    def clear_chat(self, user_id, domain, token):
        self.request("POST", "rest/v1/rpc/clear_domain_chat", token=token,
                     data={"p_user_id": str(user_id), "p_domain": domain})

    def insert_entries(self, user_id, entries, token=None):
        if not entries:
            return 0
        return self.request("POST", "rest/v1/rpc/import_ledger", token=token,
                            data={"p_user_id": str(user_id), "p_entries": entries})

    def save_indmoney_snapshot(self, user_id, day, holdings):
        return self.request("POST", "rest/v1/rpc/save_indmoney_snapshot", data={
            "p_user_id": str(user_id), "p_snapshot_date": day.isoformat(), "p_holdings": holdings,
        })

    def indmoney_snapshot(self, user_id, day, *, previous=False, latest=False, token=None):
        relation = "lt" if previous else "lte" if latest else "eq"
        records = self.get("indmoney_snapshots", user_id=user_id, token=token, snapshot_date=f"{relation}.{day}",
                           select="snapshot_date", order="snapshot_date.desc", limit=1)
        if not records:
            return None
        snapshot_date = records[0]["snapshot_date"]
        rows = list(self.pages("ledger_entries", user_id=user_id, token=token, source="eq.indmoney",
                               entry_type="eq.holding", txn_date=f"eq.{snapshot_date}", order="id.asc"))
        return IndmoneySnapshot(snapshot_date, rows)

    def claim_pipeline(self, user_id, run_date, lease_id):
        return self.request("POST", "rest/v1/rpc/claim_pipeline", data={
            "p_user_id": str(user_id), "p_run_date": run_date.isoformat(), "p_lease_id": str(lease_id),
        })

    def update_run(self, user_id, lease_id, previous, status, *, now):
        rows = self.request("PATCH", "rest/v1/pipeline_runs", params={
            "user_id": f"eq.{user_id}", "lease_id": f"eq.{lease_id}", "status": f"eq.{previous}",
            "lease_until": f"gt.{now}",
        }, data={"status": status, "updated_at": now}, prefer="return=representation")
        return bool(rows)
