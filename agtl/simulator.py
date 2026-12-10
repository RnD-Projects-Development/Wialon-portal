"""Tractor telemetry simulator — emits the raw sender-unit signals from the AGTL spec:
alternator Hz, temperature-gauge volts, fuel-gauge volts, oil-pressure DI, coolant-level DI,
battery volts, ignition, GPS speed / position, odometer and hour meter."""
import random
from datetime import datetime, timedelta

from . import signals

SITE_CENTRES = {
    "Sahiwal": (30.665, 73.105), "Okara": (30.808, 73.452), "Pakpattan": (30.342, 73.387),
    "Bahawalpur": (29.398, 71.683), "Multan": (30.198, 71.469), "Vehari": (30.045, 72.352),
}
PKT = timedelta(hours=5)


class Simulator:
    def __init__(self, tid, site, seed):
        self.tid = tid
        self.rng = random.Random(seed * 7919 + 13)
        key = next((k for k in SITE_CENTRES if site.startswith(k)), "Sahiwal")
        base = SITE_CENTRES[key]
        self.home = (base[0] + self.rng.uniform(-0.03, 0.03), base[1] + self.rng.uniform(-0.03, 0.03))
        self.lat, self.lng = self.home
        self.ignition = False
        self.mode = "off"
        self.rpm = 0.0
        self.temp_pos = 0.05        # gauge needle position 0 (cold/white) .. 1 (red end)
        self.fuel = self.rng.uniform(0.3, 0.95)
        self.batt = 12.5
        self.speed = 0.0
        self.odo = round(self.rng.uniform(800, 4200), 1)
        self.hours = round(self.rng.uniform(300, 2600), 2)
        self.oil_ok = 1
        self.coolant_ok = 1
        self.fault = None
        self.fault_left = 0
        self.flaky = seed % 5 == 3
        self.gap_left = 0
        self.shift = self.rng.choice([0, 0, 1])

    def restore(self, row):
        if not row:
            return
        self.ignition = bool(row["ignition"]); self.rpm = row["rpm"] or 0.0
        self.temp_pos = row["temp_pos"] if row["temp_pos"] is not None else 0.05
        self.fuel = row["fuel_pct"] if row["fuel_pct"] is not None else 0.5
        self.batt = row["battery"] or 12.5; self.speed = row["speed"] or 0.0
        self.lat = row["lat"] or self.lat; self.lng = row["lng"] or self.lng
        self.odo = row["odo"] or self.odo; self.hours = row["hours"] or self.hours
        self.oil_ok = row["oil_di"] if row["oil_di"] is not None else 1
        self.coolant_ok = row["coolant_di"] if row["coolant_di"] is not None else 1
        self.mode = ("work" if self.rpm > 1500 else "idle") if self.ignition else "off"

    def _work_probability(self, now_utc):
        h = (now_utc + PKT).hour + (now_utc + PKT).minute / 60
        if self.shift:
            return 0.85 if 14 <= h < 23 else 0.05
        return 0.85 if 6.5 <= h < 18.5 else 0.03

    def step(self, dt_sec, now_utc):
        r = self.rng
        p_work = self._work_probability(now_utc)
        k = dt_sec / 60.0
        if self.flaky:
            if self.gap_left > 0:
                self.gap_left -= k
                return None
            if r.random() < 0.002 * k:
                self.gap_left = r.randint(6, 45)
        if self.ignition and r.random() < (1 - p_work) * 0.08 * k:
            self.ignition = False
        elif not self.ignition and r.random() < p_work * 0.12 * k:
            if self.fuel > 0.02:
                self.ignition = True

        if self.ignition:
            if self.mode == "off":
                self.mode = "idle"
            if r.random() < 0.05 * k:
                self.mode = r.choice(["idle", "work", "work", "work", "transport"])
            tgt_rpm = {"idle": 850, "work": 1900, "transport": 2250}[self.mode]
            tgt_spd = {"idle": 0, "work": 7, "transport": 22}[self.mode]
            self.rpm += (tgt_rpm - self.rpm) * min(1, 0.35 * k) + r.uniform(-50, 50)
            self.speed = max(0.0, self.speed + (tgt_spd - self.speed) * min(1, 0.35 * k) + r.uniform(-1.2, 1.2))
            # temperature needle: warms to mid-green (~0.5–0.65) depending on load
            tgt_t = 0.50 + (self.rpm - 1200) / 9000
            self.temp_pos += (tgt_t - self.temp_pos) * min(1, 0.08 * k) + r.uniform(-0.005, 0.005)
            self.fuel -= (0.0002 + self.rpm / 1500 * 0.0004) * k      # consumption (~30 h per tank)
            self.batt = 13.7 + r.uniform(-0.25, 0.35)
            self.hours += dt_sec / 3600
            self.oil_ok, self.coolant_ok = 1, 1
            if self.fault is None and r.random() < 0.003 * k:
                self.fault = r.choice(["overheat", "overheat", "oil", "coolant", "charge", "speed"])
                self.fault_left = r.randint(5, 25)
            if self.fault == "overheat":
                self.temp_pos += 0.02 * k
            elif self.fault == "oil":
                self.oil_ok = 0
            elif self.fault == "coolant":
                self.coolant_ok = 0
            elif self.fault == "charge":
                self.batt = 12.3 + r.uniform(-0.2, 0.2)
            elif self.fault == "speed":
                self.speed = 27 + r.uniform(0, 9); self.rpm = max(self.rpm, 2650)
            if self.fault:
                self.fault_left -= k
                if self.fault_left <= 0:
                    self.fault = None
            if self.fuel <= 0.01:
                self.fuel = 0.01; self.ignition = False
            if self.speed > 0.5:
                d = self.speed * dt_sec / 3600.0
                self.odo += d
                deg = d / 111.0
                self.lat += deg * 0.7 * (0.5 - r.random()) * 2 + deg * 0.3 * (self.home[0] - self.lat) * 10
                self.lng += deg * 0.7 * (0.5 - r.random()) * 2 + deg * 0.3 * (self.home[1] - self.lng) * 10
                self.lat = max(self.home[0] - 0.06, min(self.home[0] + 0.06, self.lat))
                self.lng = max(self.home[1] - 0.06, min(self.home[1] + 0.06, self.lng))
        else:
            self.mode = "off"
            self.rpm = 0.0
            self.speed = 0.0
            self.temp_pos += (0.05 - self.temp_pos) * min(1, 0.04 * k)
            self.batt = max(11.0, self.batt - 0.0008 * k + r.uniform(-0.02, 0.02))
            if self.batt < 11.9 and r.random() < 0.02 * k:
                self.batt = 12.5
            if self.fuel < 0.25 and r.random() < 0.03 * k:        # refuel while parked
                self.fuel = r.uniform(0.85, 1.0)
            # with key off the DI lines read 0 V; the dashboard greys them out
            self.oil_ok, self.coolant_ok = 0, 0
        self.temp_pos = max(0.0, min(1.0, self.temp_pos))
        self.fuel = max(0.0, min(1.0, self.fuel))
        on = self.ignition
        return {
            "tractor_id": self.tid,
            "ignition": on,
            "alt_hz": round(self.rpm / signals.HZ_TO_RPM, 1) if on else 0.0,
            "temp_v": signals.temp_to_v(self.temp_pos, on),
            "fuel_v": signals.fuel_to_v(self.fuel, on),
            "oil_di": self.oil_ok,
            "coolant_di": self.coolant_ok,
            "battery": round(self.batt, 2),
            "speed": round(self.speed, 1),
            "lat": round(self.lat, 6),
            "lng": round(self.lng, 6),
            "odo": round(self.odo, 1),
            "hours": round(self.hours, 2),
        }
