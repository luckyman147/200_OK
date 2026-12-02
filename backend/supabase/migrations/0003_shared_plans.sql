-- Shared plans and team notes. A shared plan is a frozen copy of one plan version, published by its owner to a
-- workspace. Members read it and add notes. The API connects as the database owner and checks access in code;
-- these RLS policies are a second layer.

create table if not exists shared_plans (
  id uuid primary key default gen_random_uuid(),
  workspace_id uuid not null references workspaces(id) on delete cascade,
  owner_id uuid not null references auth.users(id) on delete cascade,
  project_ref text not null,                 -- the owner's local project id; groups the rounds of one project
  name text not null,
  version int not null check (version >= 1),
  summary text,
  plan jsonb not null,
  previous_id uuid references shared_plans(id) on delete set null,
  status text not null default 'open' check (status in ('open', 'closed')),
  created_at timestamptz not null default now(),
  unique (workspace_id, owner_id, project_ref, version)
);
create index if not exists shared_plans_ws on shared_plans (workspace_id, created_at desc);

create table if not exists plan_notes (
  id uuid primary key default gen_random_uuid(),
  shared_plan_id uuid not null references shared_plans(id) on delete cascade,
  workspace_id uuid not null references workspaces(id) on delete cascade,
  author_id uuid not null references auth.users(id) on delete cascade,
  path text not null default '',             -- the plan place the note is on ('' = a general note)
  text text not null,
  created_at timestamptz not null default now(),
  edited_at timestamptz,
  imported_at timestamptz                    -- set when the owner pulled it into their plan comments
);
create index if not exists plan_notes_plan on plan_notes (shared_plan_id, created_at);

alter table shared_plans enable row level security;
alter table plan_notes   enable row level security;

create policy shared_plans_select on shared_plans for select using (is_member(workspace_id));
create policy plan_notes_select   on plan_notes   for select using (is_member(workspace_id));
-- Writes happen only through the API (database owner).

alter table notifications drop constraint if exists notifications_type_check;
alter table notifications add constraint notifications_type_check
  check (type in ('file_shared', 'invite', 'plan_shared', 'plan_note'));
