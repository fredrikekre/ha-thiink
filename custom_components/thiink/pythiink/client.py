import aiohttp
from datetime import datetime

from .exceptions import ThiinkConnectionError, ThiinkInvalidDataError
from .models import BatteryDetails, EmsData, GridDetails, PhaseValues, ScheduleEntry, StatusData

# The device sends INT32_MAX (2147483647) for grid and load power when it has
# no value. Anything above 1 MW is far beyond a home's main fuse (~40 kW).
MAX_PLAUSIBLE_POWER = 1_000_000  # W


class ThiinkClient:
    """Async HTTP client for the Thiink Control Unit local API."""

    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self._base = base_url.rstrip("/")
        self._session = session

    async def get_ems(self) -> EmsData:
        """Fetch /data?state=ems — energy management data."""
        raw = await self._get("/data?state=ems")
        d = raw["data"]
        gd = d["grid_details"]
        # Occasionally a single sample comes back with placeholders in almost every
        # field (INT32_MAX power, zero voltages); reject it as a whole.
        if (
            abs(d["grid"]) > MAX_PLAUSIBLE_POWER
            or abs(d["load"]) > MAX_PLAUSIBLE_POWER
            or not any(gd["voltage"].values())
        ):
            raise ThiinkInvalidDataError(
                f"Invalid EMS sample: grid={d['grid']} load={d['load']} "
                f"voltage={gd['voltage']}"
            )
        # Some inverters (e.g. device_code 0x2171) send "battery_details": {} and
        # report the battery temperature as 0.0 even though a battery is present.
        bd = d.get("battery_details") or {}
        battery_temperature = d["temp"]["battery"]
        if not bd and battery_temperature == 0:
            battery_temperature = None
        # Some inverters (e.g. device_code 0x0E0F) don't measure grid current and
        # send 0.0 on every phase. A real reading of exactly 0 A on all three phases
        # at once is practically impossible, so treat that as not reported.
        current = gd["current"]
        if not any(current.values()):
            current = {phase: None for phase in current}
        return EmsData(
            grid_power=d["grid"],
            pv_power=d["pv"],
            battery_power=d["battery"],
            load_power=d["load"],
            soc=d["soc"],
            grid=GridDetails(
                voltage=PhaseValues(**gd["voltage"]),
                power=PhaseValues(**gd["power"]),
                current=PhaseValues(**current),
                energy_import=gd["energy"]["in"],
                energy_export=gd["energy"]["out"],
            ),
            battery=BatteryDetails(
                capacity=bd.get("capacity"),
                voltage=bd.get("voltage"),
            ),
            inverter_temperature=d["temp"]["inverter"],
            battery_temperature=battery_temperature,
        )

    async def get_status(self) -> StatusData:
        """Fetch /data — device status."""
        raw = await self._get("/data")
        return StatusData(
            cabinet_temperature=raw["internal"]["temperature"],
            cabinet_humidity=raw["internal"]["humidity"],
            fw_version=raw["info"]["fw_version"],
            hw_version=raw["info"]["hw_version"],
            device_id=raw["info"]["device_id"],
            eth_status=raw["eth"]["status"],
        )

    async def get_schedule(self) -> list[ScheduleEntry]:
        """Fetch /data?key=schedule — EMS schedule slots."""
        raw = await self._get("/data?key=schedule")
        entries = [
            ScheduleEntry(
                mode=e["mode"],
                dispatch=e["dispatch"],
                trig_charge=e["trig_charge"],
                trig_discharge=e["trig_discharge"],
                max_charge=e["max_charge"],
                max_discharge=e["max_discharge"],
                max_export=e["max_export"],
                max_import=e["max_import"],
                min_soc=e["min_soc"],
                max_soc=e["max_soc"],
                hysteresis=e["hysteresis"],
                start_at=datetime.fromisoformat(e["start_at"]),
                active=e.get("active", False),
            )
            for e in raw
            if e.get("type") == "ems"
        ]
        entries.sort(key=lambda entry: entry.start_at)
        return entries

    async def _get(self, path: str) -> dict:
        url = f"{self._base}{path}"
        timeout = aiohttp.ClientTimeout(total=5)
        for attempt in range(2):
            try:
                async with self._session.get(url, timeout=timeout) as resp:
                    resp.raise_for_status()
                    data = await resp.json(content_type=None)
                    return data
            except aiohttp.ClientError as err:
                if isinstance(err, aiohttp.ServerDisconnectedError) and attempt == 0:
                    # The device closed the TCP connection, retry once with fresh connection.
                    continue
                raise ThiinkConnectionError(f"Cannot reach device at {self._base}: {err}") from err
