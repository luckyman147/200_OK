-- Files, shares and notifications. The hosted API connects as the database owner and checks access in code;
-- these RLS policies are a second layer in case a table is ever reached with a user token.

create table if not exists files (
  id uuid primary key default gen_random_uuid(),
  workspace_id uuid not null references workspaces(id) on delete cascade,
  uploader_id uuid not null references auth.users(id) on delete cascade,
  name text not null,
  size bigint not null check (size >= 0),
  mime text,
  storage_path text not null unique,
  created_at timestamptz not null default now()
);
create index if not exists files_ws on files (workspace_id, created_at desc);

create table if not exists shares (
  id uuid primary key default gen_random_uuid(),
  workspace_id uuid not null references workspaces(id) on delete cascade,
  file_id uuid not null references files(id) on delete cascade,
  from_user uuid not null references auth.users(id) on delete cascade,
  to_user uuid not null references auth.users(id) on delete cascade,
  message text,
  created_at timestamptz not null default now(),
  unique (file_id, to_user)
);
create index if not exists shares_to on shares (to_user, created_at desc);

create table if not exists notifications (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users(id) on delete cascade,
  workspace_id uuid references workspaces(id) on delete cascade,
  type text not null check (type in ('file_shared', 'invite')),
  resource_type text not null,
  resource_id uuid not null,
  title text not null,
  body text,
  created_at timestamptz not null default now(),
  read_at timestamptz
);
create index if not exists notif_user on notifications (user_id, created_at desc);

alter table files          enable row level security;
alter table shares         enable row level security;
alter table notifications  enable row level security;

create policy files_select on files for select
  using (uploader_id = auth.uid() or exists (select 1 from shares s where s.file_id = files.id and s.to_user = auth.uid()));
create policy shares_select on shares for select using (from_user = auth.uid() or to_user = auth.uid());
create policy notif_select on notifications for select using (user_id = auth.uid());
create policy notif_update on notifications for update using (user_id = auth.uid()) with check (user_id = auth.uid());
-- Inserts happen only through the API (database owner).
