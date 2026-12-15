"""Tests for the pythiink client, using anonymized fixtures in tests/fixtures."""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import pytest

from pythiink import PhaseValues, ThiinkClient, ThiinkConnectionError, ThiinkInvalidDataError

FIXTURES = Path(__file__).parent / "fixtures"
ROUTES = {
    "/data?state=ems": "ems.json",
    "/data": "status.json",
    "/data?key=schedule": "schedule.json",
}
BASE = "https://thiink.example"


# One fixture set per inverter (inverter_details.device_code); EMS fields differ.
INVERTERS = sorted(p.name for p in FIXTURES.iterdir() if p.is_dir())
DEFAULT = "0x0E0F"


def load(name: str, inverter: str = DEFAULT):
    return json.loads((FIXTURES / inverter / name).read_text())


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    async def json(self, content_type=None):
        return self._payload


class FakeSession:
    """Stands in for aiohttp.ClientSession, serving fixtures by path."""

    def __init__(self, errors=(), inverter=DEFAULT):
        self.calls = []
        self._errors = list(errors)
        self._inverter = inverter

    def get(self, url, timeout=None):
        self.calls.append(url)
        if self._errors:
            raise self._errors.pop(0)
        return FakeResponse(load(ROUTES[url.removeprefix(BASE)], self._inverter))


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("inverter", INVERTERS)
def test_get_ems(inverter):
    raw = load("ems.json", inverter)["data"]
    ems = run(ThiinkClient(BASE, FakeSession(inverter=inverter)).get_ems())

    assert ems.grid_power == raw["grid"]
    assert ems.pv_power == raw["pv"]
    assert ems.battery_power == raw["battery"]
    assert ems.load_power == raw["load"]
    assert ems.soc == raw["soc"]
    gd = raw["grid_details"]
    assert ems.grid.voltage.l1 == gd["voltage"]["l1"]
    assert ems.grid.power.l3 == gd["power"]["l3"]
    assert ems.grid.energy_import == gd["energy"]["in"]
    assert ems.grid.energy_export == gd["energy"]["out"]
    assert ems.inverter_temperature == raw["temp"]["inverter"]


INT32_MAX = 2**31 - 1


def ems_with(mutate):
    """A session serving the 0x0E0F EMS fixture after applying mutate to its data."""
    payload = load("ems.json")
    mutate(payload["data"])
    session = FakeSession()
    session.get = lambda url, timeout=None: FakeResponse(payload)
    return session


def invalid_sample(d):
    """The bad sample seen on 2026-12-10: placeholders everywhere but the energy counters."""
    d.update(grid=INT32_MAX, load=INT32_MAX, pv=0, battery=0, soc=0)
    gd = d["grid_details"]
    for key in ("voltage", "power", "current"):
        gd[key] = {p: 0 for p in gd[key]}
    d["battery_details"]["voltage"] = 0
    d["temp"] = {"inverter": 0.0, "battery": 0.0}


def test_get_ems_rejects_invalid_sample():
    with pytest.raises(ThiinkInvalidDataError):
        run(ThiinkClient(BASE, ems_with(invalid_sample)).get_ems())


@pytest.mark.parametrize("field", ["grid", "load"])
@pytest.mark.parametrize("value", [INT32_MAX, -INT32_MAX, 1_000_001])
def test_get_ems_rejects_implausible_power(field, value):
    with pytest.raises(ThiinkInvalidDataError):
        run(ThiinkClient(BASE, ems_with(lambda d: d.update({field: value}))).get_ems())


def test_get_ems_rejects_all_zero_voltage():
    def zero_voltage(d):
        d["grid_details"]["voltage"] = {"l1": 0.0, "l2": 0.0, "l3": 0.0}

    with pytest.raises(ThiinkInvalidDataError):
        run(ThiinkClient(BASE, ems_with(zero_voltage)).get_ems())


def test_get_ems_accepts_one_zero_voltage_phase():
    def one_phase_down(d):
        d["grid_details"]["voltage"]["l2"] = 0.0

    ems = run(ThiinkClient(BASE, ems_with(one_phase_down)).get_ems())
    assert ems.grid.voltage.l2 == 0.0


def test_get_ems_grid_current():
    raw = load("ems.json", "0x2171")["data"]["grid_details"]["current"]
    ems = run(ThiinkClient(BASE, FakeSession(inverter="0x2171")).get_ems())
    assert (ems.grid.current.l1, ems.grid.current.l2, ems.grid.current.l3) == (
        raw["l1"], raw["l2"], raw["l3"]
    )


def test_get_ems_grid_current_all_zero_is_missing():
    """Inverter 0x0E0F sends 0.0 A on every phase; that means not measured."""
    ems = run(ThiinkClient(BASE, FakeSession(inverter="0x0E0F")).get_ems())
    assert ems.grid.current == PhaseValues(None, None, None)
    assert any(v != 0 for v in vars(ems.grid.power).values())


def test_get_ems_battery_details():
    ems = run(ThiinkClient(BASE, FakeSession()).get_ems())
    raw = load("ems.json")["data"]
    assert ems.battery.capacity == raw["battery_details"]["capacity"]
    assert ems.battery.voltage == raw["battery_details"]["voltage"]
    assert ems.battery_temperature == raw["temp"]["battery"]


def test_get_ems_without_battery_details():
    """Inverter 0x2171 sends empty battery_details and a 0.0 battery temperature."""
    ems = run(ThiinkClient(BASE, FakeSession(inverter="0x2171")).get_ems())
    assert ems.battery.capacity is None
    assert ems.battery.voltage is None
    assert ems.battery_temperature is None
    assert ems.soc is not None and ems.battery_power is not None


def test_get_ems_keeps_real_zero_battery_temperature():
    """0.0 is only treated as missing when battery_details is empty too."""
    payload = load("ems.json")
    payload["data"]["temp"]["battery"] = 0.0
    session = FakeSession()
    session.get = lambda url, timeout=None: FakeResponse(payload)
    ems = run(ThiinkClient(BASE, session).get_ems())
    assert ems.battery_temperature == 0.0


@pytest.mark.parametrize("inverter", INVERTERS)
def test_get_status(inverter):
    raw = load("status.json", inverter)
    status = run(ThiinkClient(BASE, FakeSession(inverter=inverter)).get_status())

    assert status.fw_version == raw["info"]["fw_version"]
    assert status.hw_version == raw["info"]["hw_version"]
    assert status.device_id == raw["info"]["device_id"]
    assert status.cabinet_temperature == raw["internal"]["temperature"]
    assert status.cabinet_humidity == raw["internal"]["humidity"]
    assert status.eth_status == "connected"


@pytest.mark.parametrize("inverter", INVERTERS)
def test_get_schedule(inverter):
    raw = load("schedule.json", inverter)
    entries = run(ThiinkClient(BASE, FakeSession(inverter=inverter)).get_schedule())

    assert len(entries) == len(raw)
    starts = [e.start_at for e in entries]
    assert starts == sorted(starts)
    assert all(s.tzinfo == timezone.utc for s in starts)
    assert entries[0].start_at == datetime(2025, 1, 15, 12, 0, tzinfo=timezone.utc)
    assert [e.active for e in entries].count(True) == 1
    assert {e.mode for e in entries} <= {"balancing", "forced"}


def test_get_schedule_ignores_non_ems_entries():
    session = FakeSession()
    other = {"type": "relay", "start_at": "2025-01-15T12:00:00Z"}
    session.get = lambda url, timeout=None: FakeResponse(load("schedule.json") + [other])
    entries = run(ThiinkClient(BASE, session).get_schedule())
    assert len(entries) == len(load("schedule.json"))


def test_base_url_trailing_slash():
    session = FakeSession()
    run(ThiinkClient(BASE + "/", session).get_status())
    assert session.calls == [BASE + "/data"]


def test_retries_once_on_server_disconnect():
    session = FakeSession(errors=[aiohttp.ServerDisconnectedError()])
    status = run(ThiinkClient(BASE, session).get_status())
    assert status.fw_version == load("status.json")["info"]["fw_version"]
    assert len(session.calls) == 2


def test_connection_error_raises():
    session = FakeSession(errors=[aiohttp.ClientConnectionError("boom")])
    with pytest.raises(ThiinkConnectionError):
        run(ThiinkClient(BASE, session).get_status())
    assert len(session.calls) == 1
