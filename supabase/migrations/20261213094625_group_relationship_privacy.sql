-- Group policies must be able to check their caller without recursing into
-- the same RLS-protected relation. These two predicates accept only a group.
create schema chatter_private;
revoke all on schema chatter_private from public, anon, authenticated, service_role;
grant usage on schema chatter_private to authenticated, service_role;

create function chatter_private.current_account_in_group(gid uuid)
returns boolean language sql stable security definer set search_path = ''
as $$
  select exists (
    select 1 from public.chat_group_members m
    where m.group_id = gid and m.account_id = (select public.my_acc())
  );
$$;

create function chatter_private.current_account_owns_group(gid uuid)
returns boolean language sql stable security definer set search_path = ''
as $$
  select exists (
    select 1 from public.chat_groups g
    where g.id = gid and g.owner_acc = (select public.my_acc())
  );
$$;

revoke all on function chatter_private.current_account_in_group(uuid),
  chatter_private.current_account_owns_group(uuid) from public, anon;
grant execute on function chatter_private.current_account_in_group(uuid),
  chatter_private.current_account_owns_group(uuid) to authenticated, service_role;

-- Keep the existing signatures and policy dependencies. For another account,
-- the caller can see exactly the group rows its normal table permissions allow.
-- Existing privileged server functions keep their own effective role.
create or replace function public.is_group_member(gid uuid, acc text)
returns boolean language plpgsql stable security invoker set search_path = ''
as $$
begin
  if gid is null or acc is null then return false; end if;
  if acc = (select public.my_acc()) then
    return chatter_private.current_account_in_group(gid);
  end if;
  return exists (
    select 1 from public.chat_group_members m where m.group_id = gid and m.account_id = acc
  );
end;
$$;

create or replace function public.is_group_owner(gid uuid, acc text)
returns boolean language plpgsql stable security invoker set search_path = ''
as $$
begin
  if gid is null or acc is null then return false; end if;
  if acc = (select public.my_acc()) then
    return chatter_private.current_account_owns_group(gid);
  end if;
  return exists (
    select 1 from public.chat_groups g where g.id = gid and g.owner_acc = acc
  );
end;
$$;
