"""
AGTL Tractor Telemetry — configuration.
Values can be overridden with environment variables (see .env.example).
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _env(name, default):
    return os.environ.get(name, default)


SECRET_KEY = _env("SECRET_KEY", "agtl-telemetry-change-me")
DB_PATH = str(BASE_DIR / _env("DB_PATH", "telemetry.db"))

# mock = built-in simulator, device = only /api/ingest pushes
DATA_SOURCE = _env("DATA_SOURCE", "mock")
SIM_INTERVAL_SEC = int(_env("SIM_INTERVAL_SEC", "5"))
SIM_HISTORY_DAYS = int(_env("SIM_HISTORY_DAYS", "7"))
RETENTION_DAYS = int(_env("RETENTION_DAYS", "90"))
# A tractor is "offline" after 12 h without data, whether its last message had ignition on or off
OFFLINE_AFTER_SEC = int(_env("OFFLINE_AFTER_SEC", "43200"))        # last message had ignition ON
OFFLINE_PARKED_SEC = int(_env("OFFLINE_PARKED_SEC", "43200"))      # ignition OFF (device reports only every ~30 min)
REFRESH_SECONDS = int(_env("REFRESH_SECONDS", "10"))
# Engine hours are summed from ignition-on time between readings; a longer gap (lost signal) counts only up to this
ENGINE_GAP_MAX_SEC = int(_env("ENGINE_GAP_MAX_SEC", "900"))
# Battery / temperature alerts open only if the condition still holds this long after it was first seen
# (engine cranking drops the battery to ~9 V and makes the temperature sender read ~110 °C for a few seconds)
ALERT_CONFIRM_SEC = int(_env("ALERT_CONFIRM_SEC", "60"))
# Oil pressure needs a second reading (~30 s later): it is still building up in the first seconds after the start
OIL_CONFIRM_SEC = int(_env("OIL_CONFIRM_SEC", "20"))
ALERT_CONFIRM = {"battery": ALERT_CONFIRM_SEC, "temperature": ALERT_CONFIRM_SEC, "oil_pressure": OIL_CONFIRM_SEC}

# API key for device / gateway pushes to /api/ingest (blank = pushes are refused; the Wialon feed does not need it)
INGEST_API_KEY = _env("INGEST_API_KEY", "")

BRAND = {
    "customer_name": "AGTL",
    "customer_unit": "Tractor Telematics Platform",
    "customer_logo": "logos/agtl.png",
    "tpl_logo": "logos/tpl_trakker.png",
    "report_title": "Tractor Telemetry Dashboard",
    "dept": "Product Development & AI",
}

# Alert thresholds — gauge zones come from signals.py (AGTL calibration sheet); these are the remaining limits
THRESHOLDS = {
    "rpm":      {"warn": 2600, "crit": 2900, "unit": "rpm",  "label": "Engine RPM", "min": 0, "max": 3500},
    "battery":  {"low_warn": 12.0, "low_crit": 11.5, "high_warn": 15.0, "unit": "V", "label": "Battery Voltage", "min": 9, "max": 16},
    "speed":    {"warn": 25, "crit": 32, "unit": "km/h", "label": "Speed", "min": 0, "max": 45},
    "temp":     {"warn_pos": 0.70, "red_pos": 0.80, "label": "Coolant Temperature (zone)"},
    "fuel":     {"reserve": 0.10, "red_end": 0.34, "label": "Fuel level"},
    "hz_to_rpm": 4.1,
}

# Demo fleet (simulator). Real tractors auto-register through /api/ingest.
TRACTORS = [
    ("AGTL-001", "NH 480 Ghazi",    "Sahiwal Farm — Block A", "M. Aslam"),
    ("AGTL-002", "NH 640 Special",  "Sahiwal Farm — Block A", "R. Hussain"),
    ("AGTL-003", "NH 55-56",        "Okara — Block C",        "S. Bashir"),
    ("AGTL-004", "NH Dabung 85",    "Okara — Block C",        "T. Mehmood"),
    ("AGTL-005", "NH TD-95",        "Pakpattan — Unit 2",     "A. Rehman"),
    ("AGTL-006", "NH 480 Ghazi",    "Pakpattan — Unit 2",     "K. Shah"),
    ("AGTL-007", "NH 640 Special",  "Bahawalpur — Unit 1",    "I. Khan"),
    ("AGTL-008", "NH Dabung 85",    "Bahawalpur — Unit 1",    "F. Ahmed"),
    ("AGTL-009", "NH TD-95",        "Multan — Block D",       "N. Iqbal"),
    ("AGTL-010", "NH 55-56",        "Multan — Block D",       "Z. Malik"),
    ("AGTL-011", "NH 480 Ghazi",    "Vehari — Unit 3",        "H. Raza"),
    ("AGTL-012", "NH 640 Special",  "Vehari — Unit 3",        "W. Akram"),
]
