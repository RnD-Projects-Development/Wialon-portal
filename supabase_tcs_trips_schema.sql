-- TCS Trip Report archive (/tcs/trips)
-- =====================================
-- Paste this whole file into Supabase -> SQL Editor -> New query, and press Run. It is safe to run twice.
--
-- The Trip Report builds its trips on the server from GPS positions kept in a local file
-- (wialon_output/tcs/tcs_trips.db). Everything the report shows is copied here after each rebuild and
-- after each change made on its pages, and a fresh server (a new deploy) loads the report from here at
-- start-up. The raw GPS positions are not stored here. Code: tcs_trips/archive.py.
--
-- Times are kept as text (ISO 8601, Pakistan time), exactly as the report stores them.
-- Row level security is on with no policies, so only the service-role connection sees these tables.

-- TCS platform geofences (pumps, offices, hubs)
create table if not exists public.tcs_trip_fences (
    code      text primary key,
    name      text,
    city      text,
    type      text,
    lat       double precision,
    lon       double precision,
    radius_m  bigint,
    geojson   text
);

alter table public.tcs_trip_fences enable row level security;
grant select, insert, update, delete on public.tcs_trip_fences to service_role;

-- fleet vehicles from FleetView, home pump / office
create table if not exists public.tcs_trip_vehicles (
    id           text primary key,
    plate        text,
    type         text,
    driver       text,
    home_fence   text,
    region       text,
    home_office  text
);

alter table public.tcs_trip_vehicles enable row level security;
grant select, insert, update, delete on public.tcs_trip_vehicles to service_role;

-- origin -> destination lanes with planned km and SLA
create table if not exists public.tcs_trip_lanes (
    origin       text not null,
    dest         text not null,
    distance_km  double precision,
    sla_hours    double precision,
    primary key (origin, dest)
);

alter table public.tcs_trip_lanes enable row level security;
grant select, insert, update, delete on public.tcs_trip_lanes to service_role;

-- engine parameters (Trip Settings)
create table if not exists public.tcs_trip_params (
    key          text primary key,
    value        double precision,
    unit         text,
    description  text
);

alter table public.tcs_trip_params enable row level security;
grant select, insert, update, delete on public.tcs_trip_params to service_role;

-- report settings and branding
create table if not exists public.tcs_trip_settings (
    key    text primary key,
    value  text
);

alter table public.tcs_trip_settings enable row level security;
grant select, insert, update, delete on public.tcs_trip_settings to service_role;

-- days of positions the server has fetched (kept for reference, not restored)
create table if not exists public.tcs_trip_synced_days (
    day        text primary key,
    vehicles   bigint,
    positions  bigint,
    failed     bigint,
    synced_at  text
);

alter table public.tcs_trip_synced_days enable row level security;
grant select, insert, update, delete on public.tcs_trip_synced_days to service_role;

-- one row per fence-engine rebuild
create table if not exists public.tcs_trip_engine_runs (
    id          bigint primary key,
    ran_at      text,
    positions   bigint,
    trips       bigint,
    exceptions  bigint,
    seconds     double precision
);

alter table public.tcs_trip_engine_runs enable row level security;
grant select, insert, update, delete on public.tcs_trip_engine_runs to service_role;

-- fence entries and exits
create table if not exists public.tcs_trip_fence_visits (
    id            bigint primary key,
    vehicle_id    text,
    fence_code    text,
    entry_ts      text,
    exit_ts       text,
    dwell_hours   double precision,
    pass_through  bigint
);

alter table public.tcs_trip_fence_visits enable row level security;
grant select, insert, update, delete on public.tcs_trip_fence_visits to service_role;

-- fence-to-fence trips (legs)
create table if not exists public.tcs_trip_trips (
    id                text primary key,
    vehicle_id        text,
    origin            text,
    dest              text,
    start_ts          text,
    end_ts            text,
    plan_km           double precision,
    actual_km         double precision,
    sla_hours         double precision,
    tat_hours         double precision,
    avg_speed_kmh     double precision,
    status            text,
    orig_dwell_hours  double precision,
    night_departure   bigint,
    via               text,
    round_trip_id     text,
    leg_no            bigint,
    start_fuel        text,
    start_odo         double precision,
    end_odo           double precision
);

alter table public.tcs_trip_trips enable row level security;
grant select, insert, update, delete on public.tcs_trip_trips to service_role;

-- stops on each trip
create table if not exists public.tcs_trip_trip_stops (
    id              bigint primary key,
    trip_id         text,
    ts              text,
    minutes         bigint,
    lat             double precision,
    lon             double precision,
    km_from_origin  double precision,
    kind            text,
    fence_code      text
);

alter table public.tcs_trip_trip_stops enable row level security;
grant select, insert, update, delete on public.tcs_trip_trip_stops to service_role;

-- trip exceptions (breaches, stops, night driving...)
create table if not exists public.tcs_trip_exceptions (
    id          bigint primary key,
    trip_id     text,
    vehicle_id  text,
    type        text,
    severity    text,
    detail      text,
    ts          text
);

alter table public.tcs_trip_exceptions enable row level security;
grant select, insert, update, delete on public.tcs_trip_exceptions to service_role;

-- fuel-to-fuel round trips
create table if not exists public.tcs_trip_round_trips (
    id            text primary key,
    vehicle_id    text,
    home_fence    text,
    start_fence   text,
    start_ts      text,
    end_fence     text,
    end_ts        text,
    hours         double precision,
    legs          bigint,
    km            double precision,
    on_time_legs  bigint,
    breach_legs   bigint,
    exceptions    bigint,
    status        text,
    start_odo     double precision,
    end_odo       double precision
);

alter table public.tcs_trip_round_trips enable row level security;
grant select, insert, update, delete on public.tcs_trip_round_trips to service_role;

-- acknowledged alerts
create table if not exists public.tcs_trip_alert_acks (
    key       text primary key,
    acked_at  text,
    note      text
);

alter table public.tcs_trip_alert_acks enable row level security;
grant select, insert, update, delete on public.tcs_trip_alert_acks to service_role;

-- uploaded fuel card transactions
create table if not exists public.tcs_trip_fuel_transactions (
    id             bigint primary key,
    vehicle_id     text,
    ts             text,
    station        text,
    liters         double precision,
    amount         double precision,
    source_file    text,
    round_trip_id  text,
    match_note     text
);

alter table public.tcs_trip_fuel_transactions enable row level security;
grant select, insert, update, delete on public.tcs_trip_fuel_transactions to service_role;

create index if not exists tcs_trip_trips_start_ts_idx on public.tcs_trip_trips (start_ts);
create index if not exists tcs_trip_fence_visits_entry_ts_idx on public.tcs_trip_fence_visits (entry_ts);
create index if not exists tcs_trip_exceptions_ts_idx on public.tcs_trip_exceptions (ts);
create index if not exists tcs_trip_round_trips_start_ts_idx on public.tcs_trip_round_trips (start_ts);
create index if not exists tcs_trip_trip_stops_trip_idx on public.tcs_trip_trip_stops (trip_id);

-- Added 2 Dec 2026: round trips for the home base NOT selected ("Round trip from": home pump / designated
-- office). The engine builds both in one run, so the toggle on the page switches at once.
create table if not exists public.tcs_trip_rt_alt (
    id            text primary key,
    vehicle_id    text,
    home_fence    text,
    start_fence   text,
    start_ts      text,
    end_fence     text,
    end_ts        text,
    hours         double precision,
    legs          bigint,
    km            double precision,
    on_time_legs  bigint,
    breach_legs   bigint,
    exceptions    bigint,
    status        text,
    start_odo     double precision,
    end_odo       double precision,
    anchor        bigint                        -- 0 = home pump, 1 = designated office
);

alter table public.tcs_trip_rt_alt enable row level security;
grant select, insert, update, delete on public.tcs_trip_rt_alt to service_role;

create table if not exists public.tcs_trip_trip_rt_alt (
    trip_id        text primary key,
    round_trip_id  text,
    leg_no         bigint,
    anchor         bigint
);

alter table public.tcs_trip_trip_rt_alt enable row level security;
grant select, insert, update, delete on public.tcs_trip_trip_rt_alt to service_role;
