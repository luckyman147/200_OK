-- Team workspace foundation: workspaces, memberships, devices, targeted invites,
-- E2E workspace keys, and read-only shared model usage. Run in the Supabase SQL editor
-- (or `supabase db push`). Row Level Security is the authority on who sees what.

create table if not exists workspaces (
  id uuid primary key default gen_random_uuid(),
  name text not null,
  created_by uuid not null references auth.users(id),
  created_at timestamptz not null default now()
);

create table if not exists memberships (
  workspace_id uuid not null references workspaces(id) on delete cascade,
  user_id uuid not null references auth.users(id) on delete cascade,
  role text not null check (role in ('owner','admin','member','guest')),
  joined_at timestamptz not null default now(),
  primary key (workspace_id, user_id)
);

-- One row per installed app. Existence of a row = "has downloaded and signed in to the app".
create table if not exists devices (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  label text,
  public_key text not null,          -- X25519/Ed25519 public key (base64)
  fingerprint text not null,         -- short hash shown in the safety-code UI and mDNS advert
  last_seen_at timestamptz not null default now(),
  created_at timestamptz not null default now(),
  unique (user_id, fingerprint)
);

-- Invites are bound to ONE existing user (who must already have a device): no public links.
create table if not exists invites (
  id uuid primary key default gen_random_uuid(),
  workspace_id uuid not null references workspaces(id) on delete cascade,
  invitee_user_id uuid not null references auth.users(id) on delete cascade,
  invited_by uuid not null references auth.users(id),
  role text not null default 'member' check (role in ('admin','member','guest')),
  status text not null default 'pending' check (status in ('pending','accepted','declined','revoked','expired')),
  expires_at timestamptz not null default now() + interval '7 days',
  created_at timestamptz not null default now()
);
create unique index if not exists invites_one_pending
  on invites (workspace_id, invitee_user_id) where status = 'pending';

-- Workspace symmetric key, wrapped per member with their device public key (ciphertext only).
create table if not exists workspace_keys (
  workspace_id uuid not null references workspaces(id) on delete cascade,
  user_id uuid not null references auth.users(id) on delete cascade,
  key_version int not null default 1,
  wrapped_key text not null,
  primary key (workspace_id, user_id, key_version)
);

-- Offline fallback for live usage streaming. payload is encrypted with the workspace key.
create table if not exists member_usage (
  workspace_id uuid not null references workspaces(id) on delete cascade,
  user_id uuid not null references auth.users(id) on delete cascade,
  provider text not null,
  payload text not null,             -- ciphertext of {used, limit, unit, resets_at, confidence}
  reported_at timestamptz not null default now(),
  primary key (workspace_id, user_id, provider)
);

-- Helper: is the caller a member of this workspace? (security definer avoids RLS recursion)
create or replace function is_member(ws uuid) returns boolean
language sql security definer stable set search_path = public as $$
  select exists (select 1 from memberships where workspace_id = ws and user_id = auth.uid());
$$;

create or replace function is_admin(ws uuid) returns boolean
language sql security definer stable set search_path = public as $$
  select exists (select 1 from memberships
                 where workspace_id = ws and user_id = auth.uid() and role in ('owner','admin'));
$$;

alter table workspaces      enable row level security;
alter table memberships     enable row level security;
alter table devices         enable row level security;
alter table invites         enable row level security;
alter table workspace_keys  enable row level security;
alter table member_usage    enable row level security;

create policy ws_select on workspaces for select using (is_member(id));
create policy ws_insert on workspaces for insert with check (created_by = auth.uid());

create policy mem_select on memberships for select using (is_member(workspace_id));
create policy mem_delete on memberships for delete
  using (is_admin(workspace_id) or user_id = auth.uid());
-- Memberships are created only by the API (service role) when an invite is accepted.

-- Devices: anyone signed in may check that a person has the app (needed by the invite picker)
-- but only the owner may write their own rows.
create policy dev_select on devices for select using (auth.uid() is not null);
create policy dev_write  on devices for all
  using (user_id = auth.uid()) with check (user_id = auth.uid());

create policy inv_select on invites for select
  using (invitee_user_id = auth.uid() or is_admin(workspace_id));
create policy inv_insert on invites for insert
  with check (is_admin(workspace_id) and invited_by = auth.uid()
              and exists (select 1 from devices d where d.user_id = invitee_user_id));
-- Direct UPDATE is admin-only and limited to revoking, on the status column only.
-- Invitees never update rows directly (that would let them change role/workspace/expiry);
-- they go through respond_to_invite() below.
revoke update on invites from authenticated, anon;
grant update (status) on invites to authenticated;
create policy inv_update on invites for update
  using (is_admin(workspace_id) and status = 'pending')
  with check (is_admin(workspace_id) and status = 'revoked');

create or replace function respond_to_invite(invite_id uuid, accept boolean)
returns void language plpgsql security definer set search_path = public as $$
declare inv invites%rowtype;
begin
  select * into inv from invites
   where id = invite_id and invitee_user_id = auth.uid()
     and status = 'pending' and expires_at > now()
   for update;
  if not found then
    raise exception 'invite not found, not yours, expired, or already answered';
  end if;
  if accept then
    insert into memberships (workspace_id, user_id, role)
    values (inv.workspace_id, inv.invitee_user_id, inv.role)
    on conflict do nothing;
    update invites set status = 'accepted' where id = inv.id;
  else
    update invites set status = 'declined' where id = inv.id;
  end if;
end $$;
revoke all on function respond_to_invite(uuid, boolean) from public, anon;
grant execute on function respond_to_invite(uuid, boolean) to authenticated;

create policy key_select on workspace_keys for select using (user_id = auth.uid());

-- Read-only for teammates: members read everyone's usage, but only write their own row.
create policy use_select on member_usage for select using (is_member(workspace_id));
create policy use_write  on member_usage for all
  using (user_id = auth.uid() and is_member(workspace_id))
  with check (user_id = auth.uid() and is_member(workspace_id));
