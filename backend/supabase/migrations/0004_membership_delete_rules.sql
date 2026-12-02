-- Membership removal rules for direct database access. The API already refuses these cases (service.remove_member),
-- but a signed-in person can also call Supabase directly with their own login, so the policy must be as strict:
--   * the owner can never be removed, and cannot leave their own workspace;
--   * an admin can remove members and guests, not other admins;
--   * the owner can remove anyone else;
--   * anyone who is not the owner can leave.

create or replace function my_role(ws uuid) returns text
language sql security definer stable set search_path = public as $$
  select role from memberships where workspace_id = ws and user_id = auth.uid();
$$;

drop policy if exists mem_delete on memberships;
create policy mem_delete on memberships for delete using (
  role <> 'owner' and (
    user_id = auth.uid()
    or my_role(workspace_id) = 'owner'
    or (my_role(workspace_id) = 'admin' and role in ('member', 'guest'))
  )
);
