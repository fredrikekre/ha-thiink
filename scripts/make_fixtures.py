"""Build anonymized Thiink API fixtures from real captures.

Structure and key order come from the real responses; every value that could
identify the installation or its usage is replaced with seeded random data.
Fields that are missing or empty in the capture stay missing or empty, and
device quirks (0.0 placeholders, 6553.5 for unused MPPT inputs, all-zero grid
currents) are kept, so the fixtures show what each inverter really sends.

Usage: python make_fixtures.py <capture_dir> <fixtures_dir>
The output goes to <fixtures_dir>/<inverter device_code>/.
"""
import copy
import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

src, fixtures = Path(sys.argv[1]), Path(sys.argv[2])
rng = random.Random(1234)
NOW = datetime(2025, 1, 15, 12, 7, 30, tzinfo=timezone.utc)
UNUSED = 6553.5  # device reports 0xFFFF/10 for MPPT inputs that are not connected
EPOCH = "1970-01-01T00:00:00Z"
PHASES = ("l1", "l2", "l3")


def load(name):
    return json.loads((src / f"{name}.json").read_text())


def fmt(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


# --- /data?state=ems ---------------------------------------------------------
ems = load("ems")
d = ems["data"]
ems["time"] = NOW.strftime("%Y-%m-%dT%H:%M:%S.000Z")
phase_power = {p: rng.randint(-1500, 2500) for p in PHASES}
grid = sum(phase_power.values())
pv = rng.randint(0, 6000)
battery = rng.randint(-4000, 4000)
d.update(grid=grid, pv=pv, battery=battery, load=grid + pv + battery, soc=rng.randint(10, 95))
gd = d["grid_details"]
gd["voltage"] = {p: round(rng.uniform(228, 242), 1) for p in PHASES}
gd["power"] = phase_power
if any(gd["current"].values()):  # some inverters report all zeros; keep that
    gd["current"] = {p: round(abs(phase_power[p]) / gd["voltage"][p], 1) for p in PHASES}
gd["energy"] = {"in": rng.randint(10_000, 90_000), "out": rng.randint(5_000, 40_000)}
if "pf" in gd:
    gd["pf"] = round(rng.uniform(-1.0, 1.0), 2)
if d.get("battery_details"):
    d["battery_details"] = {"capacity": rng.choice([10, 15, 20, 25]), "voltage": rng.randint(480, 540)}
for i, m in enumerate(d.get("pv_details", {}).get("mppt", [])):
    if m["voltage"] == UNUSED:
        continue
    m["voltage"] = round(rng.uniform(300, 600), 1)
    m["current"] = round(pv / 2 / m["voltage"], 1)
if "power" in d.get("inverter_details", {}):
    d["inverter_details"]["power"]["total"] = pv + battery
for k, v in d["temp"].items():
    if v != 0:  # 0.0 is a "not reported" placeholder on some inverters
        d["temp"][k] = round(rng.uniform(10, 40), 1)
d["schedule"]["id"] = "%064x" % rng.getrandbits(256)
d["modbus_quality"] = rng.randint(95, 100)
d["modbus_noise"] = rng.randint(0, 1000)

# --- /data -------------------------------------------------------------------
status = load("status")
status["info"].update(
    device_id=":".join("%02x" % b for b in [0x02] + [rng.randrange(256) for _ in range(5)]),
    note="",
    name="",
)
status["internal"] = {"temperature": round(rng.uniform(15, 30), 1), "humidity": round(rng.uniform(20, 60), 1)}
status["time"] = (NOW + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")  # device sends local time
status["eth"]["ip"] = "192.0.2.10"  # RFC 5737 documentation range

# --- /data?key=schedule ------------------------------------------------------
captured = load("schedule")
template = captured[0]
schedule = []
t = NOW.replace(minute=0, second=0, microsecond=0)
for _ in captured:
    e = copy.deepcopy(template)
    e.pop("active", None)
    e["start_at"] = fmt(t)
    e["stop_at"] = EPOCH
    if rng.random() < 0.35:
        e.update(mode="forced", dispatch=rng.choice([-1, 1]) * rng.randint(2000, 10000),
                 trig_charge=0, trig_discharge=0, max_discharge=10000)
    else:
        limited = rng.random() < 0.4
        e.update(mode="balancing", dispatch=0, trig_charge=0,
                 trig_discharge=0 if limited else template["max_export"],
                 max_discharge=rng.randint(5000, 9000) if limited else 2560)
    schedule.append(e)
    t += timedelta(minutes=15 * rng.choice([1, 1, 1, 2, 4]))
if any(e["stop_at"] != EPOCH for e in captured):
    # some devices give the last slot a real end time
    schedule[-1]["stop_at"] = fmt(t - timedelta(seconds=1))
schedule[0]["active"] = True
schedule[0] = {k: schedule[0][k] for k in template}  # device order: "active" after "mode"

active = schedule[0]
d["dispatch"]["scheduled"] = d["dispatch"]["set"] = active["dispatch"]
d["dispatch"]["schedule"] = {k: active[k] for k in d["dispatch"]["schedule"]}

out = fixtures / d["inverter_details"]["device_code"]
out.mkdir(parents=True, exist_ok=True)
for name, obj in (("ems", ems), ("status", status), ("schedule", schedule)):
    (out / f"{name}.json").write_text(json.dumps(obj, indent=2) + "\n")
    print("wrote", out / f"{name}.json")
