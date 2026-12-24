"""
Wialon portals
==============
The portal serves more than one Wialon account through the same pages and code. Each account is a
tenant here, and everything that differs between them lives in its Tenant: the Wialon token, which
resource and unit group are its own, the violation types it shows, the tracker parameters its telemetry
uses, its Supabase tables, its fatigue limits and its local caches.

Nothing is shared between tenants except code. Each has its own Wialon login, its own archive tables
and its own in-memory caches (app.Portal), and auth.py lets an account open only its own tenant's pages
and /api routes.

  unilever   /unilever, /dashboard, /api/*            tables portal_*        compliance_config.json
  sos        /sos,      /sos/dashboard, /api/sos/*    tables sos_portal_*    sos_compliance_config.json
"""

import os
from dataclasses import dataclass, field

import fleet_violations as fv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, "wialon_output")

# SOS's notification rules, as configured in the tpl_SOS resource. Keys follow Unilever's where the
# rule means the same thing, so the pages' colours and icons carry over. SOS has no seat-belt rules;
# Driver Door, Vault Door and Panic are SOS's own digital inputs (in1, in2, in3).
SOS_VIOLATION_TYPES = [
    {"key": "NIGHT_DRIVING", "label": "Night Driving", "evt_name": "(SOS) Night Time Violation",
     "description": "Driving during the night hours set in the Wialon rule"},
    {"key": "OVERSPEED", "label": "Overspeed", "evt_name": "(SOS) Over Speed (City) - 60 kmph",
     "description": "Above 60 km/h in the city"},
    {"key": "OVERSPEED_HIGHWAY", "label": "Overspeed-Highway", "evt_name": "(SOS) Over Speed (HW) - 80 Kmph",
     "description": "Above 80 km/h on a highway"},
    {"key": "OVERSPEED_MOTORWAY", "label": "Overspeed-Motorway", "evt_name": "(SOS) Over Speed (MW) - 110 Kmph",
     "description": "Above 110 km/h on a motorway"},
    {"key": "DRIVER_DOOR", "label": "Driver Door", "evt_name": "(SOS) Driver Door",
     "description": "Driver door opened (door sensor on input 1)"},
    {"key": "VAULT_DOOR", "label": "Vault Door", "evt_name": "(SOS) Vault Door Open",
     "description": "Cash vault door opened (door sensor on input 2)"},    {"key": "PANIC", "label": "Panic", "evt_name": "(SOS) Panic Alarm",
     "description": "Panic button pressed (input 3)"},
]


@dataclass(frozen=True)
class Tenant:
    key: str                  # also the auth client name
    label: str                # "Unilever", shown on pages and in exports
    home: str                 # the violations page
    dashboard: str            # the dashboard page
    api: str                  # prefix of this tenant's /api routes
    token_env: str            # .env variable holding the Wialon token
    resource_name: str        # the account's own Wialon resource (a token can see others' too)
    group_name: str           # unit group the fatigue shortlist report runs on
    violation_types: list
    ignition_param: str       # tracker parameter: ignition, 1 on / 0 off
    odometer_param: str       # tracker parameter: odometer, metres above 10,000
    table_prefix: str         # prefix on the Supabase archive tables
    config_path: str          # fatigue limits
    output_dir: str           # local caches
    fatigue_alerts: bool      # whether Fatigue Driving emails are sent
    snapshot_file: str = None  # offline vehicle list used when Wialon cannot be reached
    seatbelt_sensor: str = None  # the units' seat belt sensor, by name; None: this fleet has none, and
    seatbelt_param: str = None   # its tables and exports show no Seatbelt column
    live_only: bool = False   # shows today's Wialon events as they arrive (live_violations), and no archive
    # The fastest speed the dashboard believes; faster alert speeds are GPS jumps (the position leaps
    # kilometres away and back within seconds) and are left out of Max Speed and Avg O/S. None: no limit.
    max_plausible_kmh: float = None
    type_labels: dict = field(init=False)
    evt_name_to_type: dict = field(init=False)
    type_keys: list = field(init=False)
    telemetry_filter: str = field(init=False)

    def __post_init__(self):
        set_ = object.__setattr__
        set_(self, "type_labels", {t["key"]: t["label"] for t in self.violation_types})
        set_(self, "evt_name_to_type", {t["evt_name"]: t["key"] for t in self.violation_types if t["evt_name"]})
        set_(self, "type_keys", [t["key"] for t in self.violation_types])
        params = [self.ignition_param, self.odometer_param] + ([self.seatbelt_param] if self.seatbelt_param else [])
        set_(self, "telemetry_filter", "pos.s,pos.x,pos.y," + ",".join(f"p.{p}" for p in params))

    def owns_path(self, path):
        """Whether a request path is one of this tenant's pages or API routes."""
        for prefix in (self.home, self.dashboard, self.api):
            if path == prefix or path.startswith(prefix + "/"):
                return True
        return False


UNILEVER = Tenant(
    key="unilever", label="Unilever", home="/unilever", dashboard="/dashboard", api="/api",
    token_env="WIALON_TOKEN", resource_name="tpl_unilever", group_name="Unilever",
    violation_types=fv.VIOLATION_TYPES, ignition_param="io_239", odometer_param="io_16",
    table_prefix="", config_path=os.path.join(BASE_DIR, "compliance_config.json"),
    output_dir=OUTPUT_DIR, fatigue_alerts=True,
    snapshot_file=os.path.join(OUTPUT_DIR, "02_search_all_units_full_data.json"),
    # "Connected/Disconnected" on io_1 (four units have it the other way round; see fleet_violations)
    seatbelt_sensor="Seat Belt", seatbelt_param="io_1",
)

SOS = Tenant(
    key="sos", label="SOS", home="/sos", dashboard="/sos/dashboard", api="/api/sos",
    token_env="SOS_WIALON_TOKEN", resource_name="tpl_SOS", group_name="Multan Region",
    violation_types=SOS_VIOLATION_TYPES, ignition_param="acc", odometer_param="mileage",
    table_prefix="sos_", config_path=os.path.join(BASE_DIR, "sos_compliance_config.json"),
    output_dir=os.path.join(OUTPUT_DIR, "sos"), fatigue_alerts=False, live_only=True, max_plausible_kmh=150,
)

# SOS first: its paths are the more specific (/api/sos/... is also under /api)
TENANTS = {t.key: t for t in (SOS, UNILEVER)}


def for_path(path):
    """The tenant a request path belongs to, or None for paths outside the Wialon portals."""
    return next((t for t in TENANTS.values() if t.owns_path(path)), None)
