-- New direct-message attachments have their own bucket. The existing public
-- bucket also serves other clients, avatars and stickers.
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('chatter-dm', 'chatter-dm', false, 20971520, array['image/*','audio/wav']);

create policy chatter_dm_upload on storage.objects for insert to authenticated
with check (
  bucket_id = 'chatter-dm'
  and (storage.foldername(name)) = array[(select public.my_acc())]
  and storage.filename(name) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
);

create policy chatter_dm_read on storage.objects for select to authenticated
using (
  bucket_id = 'chatter-dm'
  and exists (
    select 1 from public.messages m
    where m.id = case when storage.filename(name) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                      then storage.filename(name)::uuid end
      and name = m.from_acc || '/' || m.id::text
      and m.body = 'dm:' || name and m.type in ('image','voice')
      and ((select public.my_acc()) in (m.from_acc,m.to_acc)
        or (m.conv_key = m.to_acc and m.conv_key like 'g:%' and
            public.is_group_member(case when m.conv_key ~ '^g:[0-9a-f-]{36}$'
              then substring(m.conv_key from 3)::uuid end, (select public.my_acc()))))
  )
);

-- Clients cannot broadcast to this namespace. The RPC stamps the sender.
create policy chatter_call_receive on realtime.messages for select to authenticated
using (realtime.topic() = 'chatter-call:' || (select public.my_acc()));

create function public.chatter_call_signal(peer text, signal jsonb)
returns void language plpgsql security definer set search_path = '' as $$
declare sender text := public.my_acc();
begin
  if sender is null or not exists (
    select 1 from public.friendships f where f.owner_acc = sender and f.friend_acc = peer
  ) or public.is_blocked_between(sender,peer) then raise exception 'Call unavailable'; end if;
  if jsonb_typeof(signal) is distinct from 'object' or not (signal ?& array['id','t'])
     or coalesce(signal->>'t','') not in ('invite','accept','ice','reject','busy','end')
     or coalesce(signal->>'id','') !~ '^[0-9a-f-]{36}$'
     or octet_length(signal::text) > 65536 then raise exception 'Invalid call signal'; end if;
  perform realtime.send(signal || jsonb_build_object('from',sender), 'sig', 'chatter-call:' || peer, true);
end;
$$;
revoke all on function public.chatter_call_signal(text,jsonb) from public, anon;
grant execute on function public.chatter_call_signal(text,jsonb) to authenticated;

revoke execute on function public.is_group_member(uuid,text), public.is_group_owner(uuid,text) from public, anon;
grant execute on function public.is_group_member(uuid,text), public.is_group_owner(uuid,text) to authenticated, service_role;

-- The existing profile trigger ignores conflicts. Abort this client's signup
-- transaction if it didn't obtain its requested profile (including legacy names).
create function public.chatter_verify_signup() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  if not exists (select 1 from public.profiles p where p.id = new.id
      and p.account_id = lower(new.raw_user_meta_data->>'account_id')) then
    raise exception 'Account unavailable';
  end if;
  return new;
end;
$$;
revoke all on function public.chatter_verify_signup() from public, anon, authenticated;
create constraint trigger chatter_verify_signup after insert on auth.users
deferrable initially deferred for each row
when (new.email like '%@chatter.local' and new.raw_user_meta_data ? 'account_id')
execute function public.chatter_verify_signup();
