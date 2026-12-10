-- TCS Fence-Based Trip Report — SQLite schema
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Configuration ---------------------------------------------------------
CREATE TABLE IF NOT EXISTS fences (
    code        TEXT PRIMARY KEY,          -- KHI, LHE ...
    name        TEXT NOT NULL,
    city        TEXT NOT NULL,
    type        TEXT NOT NULL CHECK (type IN ('Hub','Station','Office','Rest','Fuel')),  -- Hub/Station/Office = trip fences; Rest/Fuel = approved stop fences
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    radius_m    INTEGER NOT NULL,          -- circular fence; polygon support via geojson column
    geojson     TEXT                       -- optional polygon (GeoJSON) — takes precedence over circle if set
);

CREATE TABLE IF NOT EXISTS lanes (
    origin      TEXT NOT NULL REFERENCES fences(code),
    dest        TEXT NOT NULL REFERENCES fences(code),
    distance_km REAL NOT NULL,             -- planned road distance
    sla_hours   REAL NOT NULL,             -- planned fence-exit -> fence-entry TAT
    PRIMARY KEY (origin, dest)
);

CREATE TABLE IF NOT EXISTS vehicles (
    id          TEXT PRIMARY KEY,          -- V01 ...
    plate       TEXT NOT NULL UNIQUE,
    type        TEXT,
    driver      TEXT,
    home_fence  TEXT REFERENCES fences(code),   -- HOME PUMP (Fuel fence): round trips start/end here
    region      TEXT,                           -- city / region from the vehicle list upload
    home_office TEXT REFERENCES fences(code)    -- office in that city (informational)
);

CREATE TABLE IF NOT EXISTS params (
    key         TEXT PRIMARY KEY,
    value       REAL NOT NULL,
    unit        TEXT,
    description TEXT
);

-- Raw telematics -------------------------------------------------------
CREATE TABLE IF NOT EXISTS positions (
    id          INTEGER PRIMARY KEY,
    vehicle_id  TEXT NOT NULL REFERENCES vehicles(id),
    ts          TEXT NOT NULL,             -- ISO-8601 local time
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    speed_kmh   REAL NOT NULL DEFAULT 0,
    ignition    INTEGER NOT NULL DEFAULT 1,
    odometer    REAL                           -- vehicle odometer (km) at this position, from the platform API
);
CREATE INDEX IF NOT EXISTS ix_positions_vehicle_ts ON positions(vehicle_id, ts);

-- Engine output --------------------------------------------------------
CREATE TABLE IF NOT EXISTS fence_visits (
    id          INTEGER PRIMARY KEY,
    vehicle_id  TEXT NOT NULL REFERENCES vehicles(id),
    fence_code  TEXT NOT NULL REFERENCES fences(code),
    entry_ts    TEXT NOT NULL,
    exit_ts     TEXT,                      -- NULL = still inside at end of data
    dwell_hours REAL,
    pass_through INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_visits_vehicle ON fence_visits(vehicle_id, entry_ts);

CREATE TABLE IF NOT EXISTS trips (
    id              TEXT PRIMARY KEY,      -- T0001
    vehicle_id      TEXT NOT NULL REFERENCES vehicles(id),
    origin          TEXT NOT NULL REFERENCES fences(code),
    dest            TEXT REFERENCES fences(code),   -- NULL when trip not closed
    start_ts        TEXT NOT NULL,         -- origin fence exit
    end_ts          TEXT,                  -- destination fence entry
    plan_km         REAL,
    actual_km       REAL,
    sla_hours       REAL,
    tat_hours       REAL,
    avg_speed_kmh   REAL,
    status          TEXT NOT NULL,         -- On Time | Delayed | SLA Breach | Open / Outside Fence | No Lane
    orig_dwell_hours REAL,
    night_departure INTEGER NOT NULL DEFAULT 0,
    via             TEXT,                  -- comma-separated pass-through fences
    round_trip_id   TEXT,                  -- round trip this leg belongs to (NULL = not inside a fuel-to-fuel cycle)
    leg_no          INTEGER,
    start_fuel      TEXT,                  -- fuel fence the leg actually started from (round-trip start)
    start_odo       REAL,                  -- odometer at leg start / end (km), when positions carry odometer
    end_odo         REAL
);
CREATE INDEX IF NOT EXISTS ix_trips_start ON trips(start_ts);
CREATE INDEX IF NOT EXISTS ix_trips_vehicle ON trips(vehicle_id, start_ts);

CREATE TABLE IF NOT EXISTS round_trips (
    id          TEXT PRIMARY KEY,      -- R0001
    vehicle_id  TEXT NOT NULL REFERENCES vehicles(id),
    home_fence  TEXT,                  -- office the vehicle left before fuelling (if known)
    start_fence TEXT REFERENCES fences(code),   -- fuel fence where the round trip started
    start_ts    TEXT NOT NULL,         -- fuel fence exit
    end_fence   TEXT REFERENCES fences(code),   -- fuel fence that closed it (NULL = open)
    end_ts      TEXT,                  -- fuel fence entry
    hours       REAL,
    legs        INTEGER NOT NULL DEFAULT 0,
    km          REAL NOT NULL DEFAULT 0,
    on_time_legs INTEGER NOT NULL DEFAULT 0,
    breach_legs INTEGER NOT NULL DEFAULT 0,
    exceptions  INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL,         -- Closed | Open
    start_odo   REAL,
    end_odo     REAL
);
CREATE INDEX IF NOT EXISTS ix_rt_vehicle ON round_trips(vehicle_id, start_ts);

-- Fuel transactions uploaded from Excel/CSV (vehicle-wise litres & amount), matched to fuel stops / round trips
CREATE TABLE IF NOT EXISTS fuel_transactions (
    id          INTEGER PRIMARY KEY,
    vehicle_id  TEXT NOT NULL REFERENCES vehicles(id),
    ts          TEXT NOT NULL,
    station     TEXT,
    liters      REAL NOT NULL,
    amount      REAL NOT NULL,
    source_file TEXT,
    round_trip_id TEXT REFERENCES round_trips(id),
    match_note  TEXT
);
CREATE INDEX IF NOT EXISTS ix_fuel_vehicle_ts ON fuel_transactions(vehicle_id, ts);

CREATE TABLE IF NOT EXISTS trip_stops (
    id          INTEGER PRIMARY KEY,
    trip_id     TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    ts          TEXT NOT NULL,
    minutes     INTEGER NOT NULL,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    km_from_origin REAL,
    kind        TEXT NOT NULL DEFAULT 'Unauthorized',   -- Unauthorized | Fuel | Rest
    fence_code  TEXT                                     -- approved-stop fence, when kind <> Unauthorized
);

CREATE TABLE IF NOT EXISTS exceptions (
    id          INTEGER PRIMARY KEY,
    trip_id     TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    vehicle_id  TEXT NOT NULL REFERENCES vehicles(id),
    type        TEXT NOT NULL,             -- Unauthorized Stop | Overspeed | SLA Breach | Route Deviation | Late Departure | Trip Not Closed
    severity    TEXT NOT NULL CHECK (severity IN ('Warning','Serious','Critical')),
    detail      TEXT NOT NULL,
    ts          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_exceptions_trip ON exceptions(trip_id);

CREATE TABLE IF NOT EXISTS engine_runs (
    id          INTEGER PRIMARY KEY,
    ran_at      TEXT NOT NULL,
    positions   INTEGER,
    trips       INTEGER,
    exceptions  INTEGER,
    seconds     REAL
);

-- Branding / customer settings (TPL branding is fixed; customer is configurable)
CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);

-- Operator alert acknowledgements (key = vehicle|type|day)
CREATE TABLE IF NOT EXISTS alert_acks (
    key         TEXT PRIMARY KEY,
    acked_at    TEXT NOT NULL,
    note        TEXT
);
