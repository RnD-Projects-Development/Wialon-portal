-- FleetView snapshot store for the /tcs page
-- ==========================================
-- Paste this whole file into Supabase -> SQL Editor -> New query, and press Run. It is safe to run twice.
--
-- The FleetView Stream page does not poll live. A scheduled job fetches one fleet snapshot per PKT day
-- (just after midnight) from the FleetView / TPL Trakker API and stores it here; the page reads the
-- most recent snapshot. This mirrors the Wialon archive (portal_archive_days) for a different platform.
--
--   fleetview_snapshots   one row per PKT day, holding that day's flattened device rows as JSON
--
-- This is optional: when Supabase is not configured the app keeps the same data in local SQLite
-- (compliance.db). Row level security is on with no policies, so only the service-role key sees it.

create table if not exists public.fleetview_snapshots (
    day           date primary key,            -- PKT calendar day of the snapshot
    status        text not null,               -- building | done (readers trust only done)
    rows          jsonb,                       -- array of flattened device rows (fleetview_client.flatten)
    device_count  integer not null default 0,
    fetched_at    timestamptz,                 -- when the snapshot was pulled from FleetView
    built_at      timestamptz not null default now()
);

create index if not exists fleetview_snapshots_day_idx on public.fleetview_snapshots (day);

alter table public.fleetview_snapshots enable row level security;

grant select, insert, update, delete on public.fleetview_snapshots to service_role;


-- Daily summary for the /tcs/summary page
-- ---------------------------------------
-- One row per finished PKT day: every vehicle's start/end odometer, km, max speed, travelling time,
-- excess idle and reporting status for that day (fleetview_summary.build_day), as a JSON array.
-- Built just after midnight for the day before. Optional, like the snapshot table above.

create table if not exists public.fleetview_daily_summaries (
    day           date primary key,            -- PKT calendar day the figures cover
    rows          jsonb,                       -- array of per-vehicle summary rows
    device_count  integer not null default 0,
    built_at      timestamptz not null default now()
);

alter table public.fleetview_daily_summaries enable row level security;

grant select, insert, update, delete on public.fleetview_daily_summaries to service_role;
