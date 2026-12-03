"""Tests for the pythiink client, using anonymized fixtures in tests/fixtures."""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import pytest

from pythiink import ThiinkClient, ThiinkConnectionError

FIXTURES = Path(__file__).parent / "fixtures"
ROUTES = {
    "/data?state=ems": "ems.json",
    "/data": "status.json",
    "/data?key=schedule": "schedule.json",
}
BASE = "https://thiink.example"


def load(name: str):
    return json.loads((FIXTURES / name).read_text())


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

    def __init__(self, errors=()):
        self.calls = []
        self._errors = list(errors)

    def get(self, url, timeout=None):
        self.calls.append(url)
        if self._errors:
            raise self._errors.pop(0)
        return FakeResponse(load(ROUTES[url.removeprefix(BASE)]))


def run(coro):
    return asyncio.run(coro)


def test_get_ems():
    raw = load("ems.json")["data"]
    ems = run(ThiinkClient(BASE, FakeSession()).get_ems())

    assert ems.grid_power == raw["grid"]
    assert ems.pv_power == raw["pv"]
    assert ems.battery_power == raw["battery"]
    assert ems.load_power == raw["load"]
    assert ems.soc == raw["soc"]
    gd = raw["grid_details"]
    assert ems.grid.voltage.l1 == gd["voltage"]["l1"]
    assert ems.grid.power.l3 == gd["power"]["l3"]
    assert ems.grid.current.l2 == gd["current"]["l2"]
    assert ems.grid.energy_import == gd["energy"]["in"]
    assert ems.grid.energy_export == gd["energy"]["out"]
    assert ems.battery.capacity == raw["battery_details"]["capacity"]
    assert ems.battery.voltage == raw["battery_details"]["voltage"]
    assert ems.inverter_temperature == raw["temp"]["inverter"]
    assert ems.battery_temperature == raw["temp"]["battery"]


def test_get_status():
    raw = load("status.json")
    status = run(ThiinkClient(BASE, FakeSession()).get_status())

    assert status.fw_version == raw["info"]["fw_version"]
    assert status.hw_version == raw["info"]["hw_version"]
    assert status.device_id == raw["info"]["device_id"]
    assert status.cabinet_temperature == raw["internal"]["temperature"]
    assert status.cabinet_humidity == raw["internal"]["humidity"]
    assert status.eth_status == "connected"


def test_get_schedule():
    raw = load("schedule.json")
    entries = run(ThiinkClient(BASE, FakeSession()).get_schedule())

    assert len(entries) == len(raw)
    starts = [e.start_at for e in entries]
    assert starts == sorted(starts)
    assert all(s.tzinfo == timezone.utc for s in starts)
    assert entries[0].start_at == datetime(2025, 1, 15, 12, 0, tzinfo=timezone.utc)
    assert [e.active for e in entries].count(True) == 1
    assert {e.mode for e in entries} == {"balancing", "forced"}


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
