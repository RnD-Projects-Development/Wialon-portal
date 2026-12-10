-- Portal sign-in accounts (see auth.py). Run once in the Supabase SQL editor.
--
-- Supabase is used only as Postgres here, not Supabase Auth. The backend reads this table with the
-- service role key; RLS is on with no policies, so the public anon key can read nothing - the table
-- holds password hashes.

create extension if not exists citext;

create table if not exists accounts (
  id                   uuid primary key default gen_random_uuid(),
  username             citext not null unique,          -- case-insensitive: Hiba and hiba are one account
  email                citext unique,                   -- optional; login also accepts it
  password_hash        text not null,
  name                 text not null default '',
  client               text not null,                   -- which portal the account opens
  password_changed_at  timestamptz not null default now(),
  created_at           timestamptz not null default now(),
  last_logged_in       timestamptz,
  check (username ~ '^[A-Za-z0-9_.]{3,30}$'),
  check (client in ('unilever', 'sos', 'tcs', 'ffc', 'agtl'))
);

alter table accounts enable row level security;

-- Newer Supabase projects no longer grant table access by default. Give it to the service role only
-- (the backend's key); anon and authenticated get nothing.
grant select, insert, update, delete on table accounts to service_role;

-- Added 2026-11-14 for FFC Fleet Safety (client 'ffc'). On a table made before that, run once:
--   alter table accounts drop constraint if exists accounts_client_check;
--   alter table accounts add constraint accounts_client_check check (client in ('unilever', 'sos', 'tcs', 'ffc'));
-- Added 2026-12-09 for AGTL Tractor Telemetry (client 'agtl'). On a table made before that, run once:
--   alter table accounts drop constraint if exists accounts_client_check;
--   alter table accounts add constraint accounts_client_check check (client in ('unilever', 'sos', 'tcs', 'ffc', 'agtl'));
-- (migrate_ffc_sqlite.py runs it for you.)
