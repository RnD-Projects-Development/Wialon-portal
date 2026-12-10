-- SOS portal: its own violations archive, and sign-in for SOS accounts
-- =====================================================================
-- Paste this whole file into Supabase -> SQL Editor -> New query, and press Run. It is safe to run twice.
--
-- The SOS portal (/sos, see tenants.py) is the Unilever portal over SOS's own Wialon account. Its
-- archive lives in tables of its own, the same shape as Unilever's (supabase_violations_schema.sql)
-- with an sos_ prefix, so neither portal ever reads or writes the other's violations or reviews.
-- SOS sends no Fatigue Driving emails, so it has no alerts table.
--
-- Row level security is switched on with no policies: the public (anon) key sees nothing, while the
-- portal's service-role key bypasses it as usual.

create table if not exists public.sos_portal_violations (
    id                        text primary key,
    day                       date not null,
    time_unix                 bigint not null,
    time_pkt                  timestamp not null,
    type                      text not null,           -- FATIGUE_DRIVING, OVERSPEED, DRIVER_DOOR, VAULT_DOOR, PANIC, ...
    type_label                text not null,
    source                    text not null,           -- telemetry (calculated) | wialon_notification
    vehicle_id                bigint not null,
    vehicle                   text not null,
    driver                    text,
    speed_kmh                 numeric,
    continuous_drive_minutes  numeric,
    rest_minutes              numeric,
    period                    text,
    lat                       double precision,
    lon                       double precision,
    address                   text,
    location                  text,
    details                   text,
    telemetry                 jsonb,
    text_names_other_unit     boolean not null default false,
    archived_at               timestamptz not null default now()
);

create index if not exists sos_portal_violations_day_idx on public.sos_portal_violations (day);
create index if not exists sos_portal_violations_type_day_idx on public.sos_portal_violations (type, day);
create index if not exists sos_portal_violations_vehicle_day_idx on public.sos_portal_violations (vehicle_id, day);

create table if not exists public.sos_portal_archive_days (
    day               date primary key,
    status            text not null,
    violations        integer not null default 0,
    fatigue           integer not null default 0,
    limits            jsonb,
    fleet_size        integer,
    vehicles_checked  integer,
    messages_read     bigint,
    seconds           integer,
    error             text,
    built_at          timestamptz not null default now()
);

create table if not exists public.sos_portal_violation_reviews (
    vehicle_id   bigint not null,
    type         text not null,
    time_unix    bigint not null,
    verdict      text not null check (verdict in ('GENUINE', 'FALSE')),
    reviewed_at  timestamptz not null default now(),
    primary key (vehicle_id, type, time_unix)
);

create index if not exists sos_portal_violation_reviews_time_idx on public.sos_portal_violation_reviews (time_unix);

alter table public.sos_portal_violations enable row level security;
alter table public.sos_portal_archive_days enable row level security;
alter table public.sos_portal_violation_reviews enable row level security;

grant select, insert, update, delete on public.sos_portal_violations to service_role;
grant select, insert, update, delete on public.sos_portal_archive_days to service_role;
grant select, insert, update, delete on public.sos_portal_violation_reviews to service_role;

-- Let portal accounts belong to SOS (supabase_auth_schema.sql allowed only unilever and tcs).
alter table public.accounts drop constraint if exists accounts_client_check;
alter table public.accounts add constraint accounts_client_check check (client in ('unilever', 'sos', 'tcs'));
