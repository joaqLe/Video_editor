-- Usuario de desarrollo (coincide con DEFAULT_USER_ID del .env.example).
insert into auth.users (id, email, raw_user_meta_data)
values ('00000000-0000-0000-0000-000000000001', 'dev@localhost', '{"name": "Dev"}')
on conflict (id) do nothing;
