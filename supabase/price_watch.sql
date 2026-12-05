begin;

do $$
begin
  if to_regclass('public.price_watches') is not null and to_regclass('public.price_watchlist') is null then
    alter table public.price_watches rename to price_watchlist;
    alter table public.price_watchlist rename column current_price to last_price;
    alter table public.price_watchlist rename column status to last_status;
    alter table public.price_watchlist rename column checked_at to last_checked_at;
  end if;
end;
$$;

create table if not exists public.price_watchlist (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  marketplace text not null check (marketplace in ('amazon', 'flipkart')),
  product_key text not null,
  product_url text not null,
  title text,
  target_price numeric(14,2) check (target_price > 0 and target_price <> 'NaN'::numeric),
  last_price numeric(14,2) check (last_price > 0 and last_price <> 'NaN'::numeric),
  lowest_price numeric(14,2) check (lowest_price > 0 and lowest_price <> 'NaN'::numeric),
  last_status text not null default 'waiting',
  check_message text,
  last_checked_at timestamptz,
  price_checked_at timestamptz,
  below_target boolean not null default false,
  created_at timestamptz not null default now(),
  unique (user_id, marketplace, product_key)
);

create table if not exists public.price_watch_alerts (
  id uuid primary key default gen_random_uuid(),
  watch_id uuid not null references public.price_watchlist(id) on delete cascade,
  user_id uuid not null references auth.users(id) on delete cascade,
  price numeric(14,2) not null,
  target_price numeric(14,2) not null,
  triggered_at timestamptz not null,
  reason text not null default 'target' check (reason in ('target', 'drop')),
  status text not null default 'pending' check (status in ('pending', 'sending', 'sent')),
  sent_at timestamptz,
  unique (watch_id, triggered_at)
);
alter table public.price_watchlist alter column target_price drop not null;
alter table public.price_watchlist add column if not exists last_price_source text
  check (last_price_source in ('automatic', 'manual'));
update public.price_watchlist set last_price_source = 'automatic'
where last_price is not null and last_price_source is null;
alter table public.price_watchlist drop constraint if exists price_watches_status_check;
alter table public.price_watchlist drop constraint if exists price_watchlist_last_status_check;
alter table public.price_watchlist add constraint price_watchlist_last_status_check
  check (last_status in ('waiting', 'ok', 'manual', 'out_of_stock', 'blocked', 'error'));
alter table public.price_watch_alerts add column if not exists reason text not null default 'target'
  check (reason in ('target', 'drop'));
create index if not exists price_watches_schedule on public.price_watchlist (last_checked_at, id);
create index if not exists price_alerts_watch on public.price_watch_alerts (watch_id, triggered_at desc);

alter table public.price_watchlist enable row level security;
alter table public.price_watch_alerts enable row level security;
revoke all on public.price_watchlist, public.price_watch_alerts from public, anon, authenticated;
grant select, delete on public.price_watchlist to authenticated;
grant select on public.price_watch_alerts to authenticated;
grant select, insert, update, delete on public.price_watchlist, public.price_watch_alerts to service_role;

drop policy if exists own_price_watches on public.price_watchlist;
create policy own_price_watches on public.price_watchlist for select to authenticated using (user_id = (select auth.uid()));
drop policy if exists remove_own_price_watches on public.price_watchlist;
create policy remove_own_price_watches on public.price_watchlist for delete to authenticated using (user_id = (select auth.uid()));
drop policy if exists own_price_alerts on public.price_watch_alerts;
create policy own_price_alerts on public.price_watch_alerts for select to authenticated using ((select auth.uid()) = user_id);

drop function if exists public.record_price_check(uuid,uuid,timestamptz,numeric,text,text,text);
create function public.record_price_check(
  p_watch_id uuid, p_user_id uuid, p_checked_at timestamptz, p_price numeric,
  p_title text, p_status text, p_message text
) returns setof public.price_watchlist language plpgsql set search_path = '' as $$
declare
  watch public.price_watchlist%rowtype;
begin
  select * into watch from public.price_watchlist
  where id = p_watch_id and user_id = p_user_id for update;
  if not found or (watch.last_checked_at is not null and watch.last_checked_at >= p_checked_at) then
    return;
  end if;

  if p_status in ('ok', 'manual') and p_price is not null and p_price > 0 then
    if watch.target_price is null and p_price < watch.last_price then
      insert into public.price_watch_alerts (watch_id, user_id, price, target_price, triggered_at, reason)
      values (watch.id, watch.user_id, p_price, watch.last_price, p_checked_at, 'drop');
    elsif watch.target_price is not null and p_price <= watch.target_price and not watch.below_target then
      insert into public.price_watch_alerts (watch_id, user_id, price, target_price, triggered_at, reason)
      values (watch.id, watch.user_id, p_price, watch.target_price, p_checked_at, 'target');
    end if;
    update public.price_watchlist set title = coalesce(p_title, title),
      last_price = p_price, lowest_price = least(lowest_price, p_price),
      last_status = p_status, check_message = null, last_checked_at = p_checked_at,
      last_price_source = case when p_status = 'manual' then 'manual' else 'automatic' end,
      price_checked_at = p_checked_at, below_target = coalesce(p_price <= watch.target_price, false)
    where id = watch.id returning * into watch;
  else
    update public.price_watchlist set last_status = p_status, check_message = p_message, last_checked_at = p_checked_at
    where id = watch.id returning * into watch;
  end if;
  return next watch;
end;
$$;

revoke all on function public.record_price_check(uuid,uuid,timestamptz,numeric,text,text,text) from public, anon, authenticated;
grant execute on function public.record_price_check(uuid,uuid,timestamptz,numeric,text,text,text) to service_role;

notify pgrst, 'reload schema';

commit;
