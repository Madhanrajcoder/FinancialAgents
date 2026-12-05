begin;

create table if not exists public.user_vault (
  user_id uuid primary key references auth.users(id) on delete cascade,
  revision uuid not null default gen_random_uuid(),
  llm_provider text not null default 'gemini' check (llm_provider in ('gemini', 'groq', 'openai')),
  llm_model text not null default 'gemini-3.5-flash-lite',
  encrypted_llm_key text,
  encrypted_imap_pass text,
  encrypted_cas_pass text,
  encrypted_indmoney_token text,
  token_updated_at timestamptz,
  gmail_email text,
  alert_email text not null,
  daily_enabled boolean not null default false,
  monthly_budget numeric(20,2) check (monthly_budget > 0),
  drawdown_threshold_pct numeric(5,2) not null default 3 check (drawdown_threshold_pct between 0 and 100),
  large_outflow_limit numeric(20,2) not null default 10000 check (large_outflow_limit > 0)
);
alter table public.user_vault
  add column if not exists encrypted_indmoney_token text,
  add column if not exists token_updated_at timestamptz;

create table if not exists public.ledger_entries (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  source text not null,
  source_id text not null,
  entry_type text not null check (entry_type in ('expense', 'income', 'holding', 'trade')),
  symbol_or_merchant text not null check (length(symbol_or_merchant) between 1 and 240),
  amount numeric(28,8) not null check (amount >= 0 and amount <> 'NaN'::numeric),
  txn_date date not null,
  metadata jsonb not null default '{}'::jsonb check (jsonb_typeof(metadata) = 'object'),
  created_at timestamptz not null default now(),
  unique (user_id, source, source_id)
);
alter table public.ledger_entries drop constraint if exists ledger_entries_source_check;
alter table public.ledger_entries add constraint ledger_entries_source_check
  check (source in ('csv', 'gmail_alert', 'cas_pdf', 'kite', 'indmoney'));
create index if not exists ledger_user_date on public.ledger_entries (user_id, txn_date desc, id desc);
create index if not exists ledger_user_type_date on public.ledger_entries (user_id, entry_type, txn_date);

create table if not exists public.indmoney_snapshots (
  user_id uuid not null references auth.users(id) on delete cascade,
  snapshot_date date not null,
  primary key (user_id, snapshot_date)
);

create table if not exists public.agent_rules (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  agent_domain text not null check (agent_domain in ('budget', 'portfolio', 'itr')),
  rule_pattern text not null check (length(rule_pattern) between 1 and 160),
  rule_action text not null check (length(rule_action) between 1 and 400),
  created_at timestamptz not null default now(),
  unique (user_id, agent_domain, rule_pattern)
);

create table if not exists public.chat_messages (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  agent_domain text not null check (agent_domain in ('budget', 'portfolio', 'itr')),
  role text not null check (role in ('user', 'assistant')),
  content text not null check (length(btrim(content)) between 1 and 4500),
  created_at timestamptz not null default clock_timestamp()
);
create index if not exists chat_messages_thread on public.chat_messages (user_id, agent_domain, created_at desc, id desc);

create table if not exists public.pipeline_runs (
  user_id uuid primary key references auth.users(id) on delete cascade,
  run_date date not null,
  lease_id uuid not null,
  lease_until timestamptz not null,
  status text not null check (status in ('running', 'sending', 'sent', 'failed')),
  updated_at timestamptz not null default now()
);

alter table public.user_vault enable row level security;
alter table public.ledger_entries enable row level security;
alter table public.indmoney_snapshots enable row level security;
alter table public.agent_rules enable row level security;
alter table public.chat_messages enable row level security;
alter table public.pipeline_runs enable row level security;

revoke all on public.user_vault, public.ledger_entries, public.indmoney_snapshots, public.agent_rules, public.pipeline_runs from public, anon, authenticated;
revoke all on public.chat_messages from public, anon, authenticated;
grant select, insert on public.ledger_entries to authenticated;
grant select, insert, update, delete on public.agent_rules to authenticated;
grant select on public.indmoney_snapshots, public.pipeline_runs to authenticated;
grant select on public.chat_messages to authenticated;
grant select, insert, update, delete on public.user_vault, public.ledger_entries, public.indmoney_snapshots, public.agent_rules, public.pipeline_runs to service_role;

drop policy if exists ledger_owner on public.ledger_entries;
create policy ledger_owner on public.ledger_entries for all to authenticated
  using ((select auth.uid()) = user_id)
  with check ((select auth.uid()) = user_id and source <> 'indmoney');

drop policy if exists indmoney_snapshot_owner on public.indmoney_snapshots;
create policy indmoney_snapshot_owner on public.indmoney_snapshots for select to authenticated
  using ((select auth.uid()) = user_id);

drop policy if exists rules_owner on public.agent_rules;
create policy rules_owner on public.agent_rules for all to authenticated
  using ((select auth.uid()) = user_id) with check ((select auth.uid()) = user_id);

drop policy if exists chat_owner on public.chat_messages;
create policy chat_owner on public.chat_messages for select to authenticated
  using ((select auth.uid()) = user_id);

drop policy if exists run_owner on public.pipeline_runs;
create policy run_owner on public.pipeline_runs for select to authenticated
  using ((select auth.uid()) = user_id);

create or replace function public.import_ledger(p_user_id uuid, p_entries jsonb)
returns integer language sql set search_path = '' as $$
  with inserted as (
    insert into public.ledger_entries (user_id, source, source_id, entry_type, symbol_or_merchant, amount, txn_date, metadata)
    select p_user_id, source, source_id, entry_type, symbol_or_merchant, amount, txn_date, metadata
    from jsonb_to_recordset(p_entries) as entry (
      source text, source_id text, entry_type text, symbol_or_merchant text, amount numeric, txn_date date, metadata jsonb
    )
    on conflict (user_id, source, source_id) do nothing
    returning 1
  )
  select count(*)::integer from inserted;
$$;

revoke all on function public.import_ledger(uuid,jsonb) from public, anon;
grant execute on function public.import_ledger(uuid,jsonb) to authenticated, service_role;

create or replace function public.save_indmoney_snapshot(p_user_id uuid, p_snapshot_date date, p_holdings jsonb)
returns integer language sql set search_path = '' as $$
  with saved_snapshot as (
    insert into public.indmoney_snapshots (user_id, snapshot_date)
    values (p_user_id, p_snapshot_date)
    on conflict (user_id, snapshot_date) do nothing
    returning user_id, snapshot_date
  ), saved_holdings as (
    insert into public.ledger_entries (user_id, source, source_id, entry_type, symbol_or_merchant, amount, txn_date, metadata)
    select snapshot.user_id, 'indmoney', holding.source_id, 'holding', holding.symbol_or_merchant,
           holding.amount, snapshot.snapshot_date, holding.metadata
    from saved_snapshot as snapshot
    cross join jsonb_to_recordset(p_holdings) as holding (
      source_id text, symbol_or_merchant text, amount numeric, metadata jsonb
    )
    returning 1
  )
  select count(*)::integer from saved_holdings;
$$;

revoke all on function public.save_indmoney_snapshot(uuid,date,jsonb) from public, anon, authenticated;
grant execute on function public.save_indmoney_snapshot(uuid,date,jsonb) to service_role;

create or replace function public.append_chat_turn(
  p_user_id uuid, p_domain text, p_expected_head uuid, p_question_id uuid, p_reply_id uuid, p_question text, p_reply text
)
returns setof public.chat_messages
language plpgsql security definer set search_path = '' as $$
declare
  head public.chat_messages;
  turn_at timestamptz;
begin
  -- Only the authenticated owner may write through this function.
  if auth.uid() is null or auth.uid() is distinct from p_user_id
      or p_domain is null or p_domain not in ('budget', 'portfolio', 'itr') then
    raise insufficient_privilege;
  end if;

  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_user_id::text || ':' || p_domain, 0));
  if exists (
    select 1 from public.chat_messages where user_id = p_user_id and agent_domain = p_domain
      and id = p_question_id and role = 'user' and content = p_question
  ) then
    return query select * from public.chat_messages where user_id = p_user_id and agent_domain = p_domain
      and id in (p_question_id, p_reply_id) order by created_at, id;
    return;
  end if;

  select * into head from public.chat_messages
  where user_id = p_user_id and agent_domain = p_domain
  order by created_at desc, id desc limit 1;
  if head.id is distinct from p_expected_head then
    -- Avoid appending an answer based on a stale or cleared conversation.
    raise sqlstate 'PT409' using message = 'This chat changed while the reply was being prepared.';
  end if;

  turn_at := greatest(pg_catalog.clock_timestamp(), head.created_at + interval '1 microsecond');
  return query
    insert into public.chat_messages (id, user_id, agent_domain, role, content, created_at)
    values (p_question_id, p_user_id, p_domain, 'user', p_question, turn_at),
           (p_reply_id, p_user_id, p_domain, 'assistant', p_reply, turn_at + interval '1 microsecond')
    returning *;
end;
$$;

create or replace function public.clear_domain_chat(p_user_id uuid, p_domain text)
returns void language plpgsql security definer set search_path = '' as $$
begin
  if auth.uid() is null or auth.uid() is distinct from p_user_id
      or p_domain is null or p_domain not in ('budget', 'portfolio', 'itr') then
    raise insufficient_privilege;
  end if;

  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_user_id::text || ':' || p_domain, 0));
  delete from public.chat_messages where user_id = p_user_id and agent_domain = p_domain;
end;
$$;

revoke all on function public.append_chat_turn(uuid,text,uuid,uuid,uuid,text,text),
  public.clear_domain_chat(uuid,text) from public, anon, authenticated;
grant execute on function public.append_chat_turn(uuid,text,uuid,uuid,uuid,text,text),
  public.clear_domain_chat(uuid,text) to authenticated;

create or replace function public.claim_pipeline(p_user_id uuid, p_run_date date, p_lease_id uuid)
returns boolean language sql set search_path = '' as $$
  with claimed as (
    insert into public.pipeline_runs as runs (user_id, run_date, lease_id, lease_until, status)
    values (p_user_id, p_run_date, p_lease_id, now() + interval '45 minutes', 'running')
    on conflict (user_id) do update set
      run_date = excluded.run_date,
      lease_id = excluded.lease_id,
      lease_until = excluded.lease_until,
      status = 'running',
      updated_at = now()
    where runs.run_date <= excluded.run_date
      and (runs.status = 'failed' or (
        runs.lease_until < now() and (runs.status = 'running' or runs.run_date < excluded.run_date)
      ))
    returning 1
  )
  select exists(select 1 from claimed);
$$;

revoke all on function public.claim_pipeline(uuid,date,uuid) from public, anon, authenticated;
grant execute on function public.claim_pipeline(uuid,date,uuid) to service_role;

commit;
