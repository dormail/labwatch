"""Bluefors dilution refrigerator via the Control Software (CS1) v2.x HTTP API.

Tested against Control Software 2.6.1 (``api-2.6.1``) and 2.7.0 (``api-2.7.0``). The API is served over
HTTPS on port 49098 with a self-signed certificate. Authentication is an API
key (created in the control software) passed as the ``key`` query parameter.

Endpoints used:

* ``GET /system/?key=..`` -> ``{"data": {"system_name": "Flash", "sw_version": "2.6.1", ...}}``
* ``GET /values/<dotted/path/as/slashes>?key=..`` -> ``{"data": {"<dotted.path>": node, ...}}``
  Without a ``recursion`` parameter the whole subtree below the path is returned;
  ``recursion=N`` limits the depth.

A value node looks like::

    {"name": "mapper.bf.temperatures.t50k",
     "type": "Value.Number.Float.Unit.temperature",
     "content": {"maximum_age": 900000,
                 "latest_value":       {"value": "269.09", "date": 1795636845763,
                                        "status": "INDEPENDENT", "outdated": false, "exception": ""},
                 "latest_valid_value": {...same shape, or null...}}}

``value`` is always a string ("" when invalid), ``date`` is ms since the epoch,
``status`` is e.g. SYNCHRONIZED / INDEPENDENT / CHANGED / INVALID.

Errors come back as ``{"error": {"code": 2003, "name": "Access denied", ...}}``.
NOTE: error bodies echo the full query *including the API key* - never log them raw.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import ssl
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from labwatch.devices.base import (
    ChannelSpec,
    Device,
    DeviceConfigError,
    DeviceError,
    DeviceUnreachable,
    DiscoveredValue,
    parse_channels,
    register,
)
from labwatch.models import Reading, parse_duration, utcnow
from labwatch.scripts import script_title

log = logging.getLogger(__name__)

DEFAULT_PORT = 49098

# Paths verified on a Bluefors system running CS 2.6.1 with a Cryomech CPA compressor.
# Enumerations: pulse tube / pumps / valves (onOffError): 0 = off, 1 = on, 2 = error.
#               CPA compressor_running_status: 0 = stopped, 1 = running.
ON_OFF_ERROR = ((0, "off"), (1, "on"), (2, "error"))
RUNNING = ((0, "stopped"), (1, "running"))

DEFAULT_CHANNELS: dict[str, ChannelSpec] = {
    spec.name: spec
    for spec in [
        ChannelSpec("T50K", "mapper.bf.temperatures.t50k", "K"),
        ChannelSpec("T4K", "mapper.bf.temperatures.t4k", "K"),
        ChannelSpec("Tstill", "mapper.bf.temperatures.tstill", "K"),
        ChannelSpec("TMXC", "mapper.bf.temperatures.tmixing", "mK", scale=1000.0),
        # The API reports pressures in bar; show them in mbar like the Bluefors UI.
        ChannelSpec("P1", "mapper.bf.pressures.p1", "mbar", scale=1000.0),
        ChannelSpec("P2", "mapper.bf.pressures.p2", "mbar", scale=1000.0),
        ChannelSpec("P3", "mapper.bf.pressures.p3", "mbar", scale=1000.0),
        ChannelSpec("P4", "mapper.bf.pressures.p4", "mbar", scale=1000.0),
        ChannelSpec("P5", "mapper.bf.pressures.p5", "mbar", scale=1000.0),
        ChannelSpec("P6", "mapper.bf.pressures.p6", "mbar", scale=1000.0),
        ChannelSpec("flow", "mapper.bf.flow", "mmol/s"),
        ChannelSpec("pulse_tube", "mapper.bf.pulsetube", labels=ON_OFF_ERROR),
        ChannelSpec("compressor", "driver.cpa.compressor_running_status", labels=RUNNING),
        ChannelSpec("cpa_alarm", "driver.cpa.alarm_state"),
        ChannelSpec("cpa_alarm_text", "driver.cpa.alarm_state_text"),
        ChannelSpec("cpa_warning", "driver.cpa.warning_state"),
        ChannelSpec("cpa_warning_text", "driver.cpa.warning_state_text"),
        ChannelSpec("cooling_water_in", "driver.cpa.coolant_in_temperature", "K"),
        ChannelSpec("cooling_water_out", "driver.cpa.coolant_out_temperature", "K"),
        ChannelSpec("cpa_oil", "driver.cpa.oil_temperature", "K"),
        ChannelSpec("cpa_helium", "driver.cpa.helium_temperature", "K"),
        ChannelSpec("cpa_high_pressure", "driver.cpa.high_pressure"),
        ChannelSpec("cpa_low_pressure", "driver.cpa.low_pressure"),
        ChannelSpec("status_text", "general.status.status"),
        ChannelSpec("cpa_motor_current", "driver.cpa.motor_current", "A"),
        # Automation scripts (cooldown, warm-up, ...): 1 = running. The step text reads e.g.
        # "Waiting 00:00:46 until executing 210: ..."; the script name is its first comment line.
        ChannelSpec("script_status", "script.legacy.status", labels=((0, "not running"), (1, "running"))),
        ChannelSpec("script_step", "script.legacy.status_message"),
        ChannelSpec("script_name", "script.legacy.scripts.script"),
        # Computed: a growing in/out difference means too little water flows through the compressor.
        ChannelSpec("cooling_water_dT", "= cooling_water_out - cooling_water_in", "K",
                    expr="cooling_water_out - cooling_water_in"),
        # Gas handling pumps (onOffError). "ghs_compressor" is the gas-handling compressor,
        # not the pulse tube compressor ("compressor").
        ChannelSpec("scroll1", "mapper.bf.pumps.scroll1", labels=ON_OFF_ERROR),
        ChannelSpec("scroll2", "mapper.bf.pumps.scroll2", labels=ON_OFF_ERROR),
        ChannelSpec("turbo1", "mapper.bf.pumps.turbo1", labels=ON_OFF_ERROR),
        ChannelSpec("turbo2", "mapper.bf.pumps.turbo2", labels=ON_OFF_ERROR),
        ChannelSpec("ghs_compressor", "mapper.bf.pumps.compressor", labels=ON_OFF_ERROR),
        # Pfeiffer TC400 turbo controllers, if the control software has them (driver.tc400,
        # driver.tc4002). Systems without them simply report these channels as not available.
        *(
            spec
            for tc in ("tc400", "tc4002")
            for spec in (
                ChannelSpec(f"{tc}_speed", f"driver.{tc}.active_rotational_speed", "Hz"),
                ChannelSpec(f"{tc}_power", f"driver.{tc}.drive_power", "W"),
                ChannelSpec(f"{tc}_at_speed", f"driver.{tc}.setting_speed_attained", labels=((0, "no"), (1, "yes"))),
                ChannelSpec(f"{tc}_overtemp", f"driver.{tc}.pump_temperature_too_high", labels=((0, "no"), (1, "YES"))),
                ChannelSpec(f"{tc}_driver_overtemp", f"driver.{tc}.driver_temperature_too_high",
                            labels=((0, "no"), (1, "YES"))),
            )
        ),
    ]
}

INVALID_STATUSES = {"INVALID", "ERROR", "DISCONNECTED"}


def _make_verify(verify_tls: Any) -> bool | ssl.SSLContext:
    """``True``/``False`` or a path to the fridge's self-signed certificate (pinning).

    The Bluefors certificate's CN is "Self signed certificate", so when pinning we
    trust exactly that certificate but skip the hostname check.
    """
    if isinstance(verify_tls, bool):
        return verify_tls
    if isinstance(verify_tls, str) and verify_tls.lower() in {"true", "false"}:
        return verify_tls.lower() == "true"
    ctx = ssl.create_default_context(cafile=str(verify_tls))
    ctx.check_hostname = False
    return ctx


def _parse_date(ms: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _parse_float(raw: Any) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.lower() in {"none", "null", "nan"}:
        return None
    if s.lower() in {"true", "false"}:
        return 1.0 if s.lower() == "true" else 0.0
    try:
        return float(s)
    except ValueError:
        return None


def node_to_reading(device: str, spec: ChannelSpec, node: dict[str, Any] | None) -> Reading:
    """Convert one API value node into a :class:`Reading`."""
    if not node or not isinstance(node.get("content"), dict):
        return Reading(device, spec.name, spec.source, None, None, spec.unit, status="NOT_FOUND")
    content = node["content"]
    latest = content.get("latest_value") or {}
    raw = latest.get("value")
    status = latest.get("status")
    value = _parse_float(raw)
    if status in INVALID_STATUSES:
        value = None
    if value is not None:
        value *= spec.scale
    return Reading(
        label=spec.label_for(value),
        device=device,
        channel=spec.name,
        source=spec.source,
        value=value,
        timestamp=_parse_date(latest.get("date")),
        unit=spec.unit,
        raw=None if raw is None else str(raw),
        status=status,
        outdated=bool(latest.get("outdated")),
    )


def _api_error(body: Any) -> str | None:
    """Return 'code name: description' from an API error body (without the echoed query/key)."""
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        e = body["error"]
        return f"{e.get('code')} {e.get('name')}: {e.get('description')}"
    return None


YES_NO = ((0, "no"), (1, "yes"))
OK_FAILED = ((0, "ok"), (1, "FAILED"))
VALVE = ((0, "closed"), (1, "open"))

# Bluefors FSE (fast sample exchange), enabled per device with `fse: true`.
FSE_CHANNELS: dict[str, ChannelSpec] = {
    spec.name: spec
    for spec in [
        ChannelSpec("T_FSE", "mapper.bf.temperatures.tfse", "K"),
        ChannelSpec("fse_probe_in", "driver.fse.port.in", labels=YES_NO),
        ChannelSpec("fse_probe_out", "driver.fse.port.out", labels=YES_NO),
        ChannelSpec("fse_position", "driver.fse.position", "m"),
        ChannelSpec("fse_probe_mounted", "driver.fse.port.probe_mounted", labels=YES_NO),
        ChannelSpec("fse_gate_valve", "driver.fse.gate_valve", labels=VALVE),
        ChannelSpec("fse_pump_valve", "driver.fse.pump_valve", labels=VALVE),
        ChannelSpec("fse_vacuum", "driver.fse.port.vacuum", labels=YES_NO),
        ChannelSpec("fse_status", "driver.fse.status.failed", labels=OK_FAILED),
        ChannelSpec("fse_motor_error", "driver.fse.motor.error", labels=YES_NO),
    ]
}

STATUS_SECTIONS = [
    ("Temperatures", ("T50K", "T4K", "Tstill", "TMXC", "T_FSE")),
    ("Pulse tube", ("pulse_tube", "compressor", "cpa_alarm_text", "cpa_warning_text", "cpa_helium", "cpa_oil",
                    "cpa_high_pressure", "cpa_low_pressure", "cpa_motor_current")),
    ("Cooling water", ("cooling_water_in", "cooling_water_out", "cooling_water_dT")),
    ("Circulation", ("flow", "scroll1", "scroll2", "turbo1", "turbo2", "ghs_compressor",
                     "tc400_speed", "tc400_power", "tc4002_speed", "tc4002_power")),
    ("Pressures", ("P1", "P2", "P3", "P4", "P5", "P6")),
    ("FSE", tuple(n for n in FSE_CHANNELS if n != "T_FSE")),
    ("Script", ("script_status", "script_name", "script_step")),
    ("", ("status_text",)),
]

# "Cold and circulating, settled for 6 h": anomaly rules only learn and alert then,
# so cooldowns, condensing and warm-ups are excluded.
BLUEFORS_STEADY_STATE = {
    "conditions": [{"channel": "T4K", "below": 4.5}, {"channel": "Tstill", "below": 1.5}],
    "for": "6h",
}

# Announced while a script runs, when the condition becomes true (see labwatch.scripts).
BLUEFORS_SCRIPT_MILESTONES = [
    {"channel": "pulse_tube", "equals": "on", "text": "Pulse tube started"},
    {"channel": "pulse_tube", "equals": "off", "text": "Pulse tube stopped"},
    {"channel": "T4K", "below": 4.5, "text": "4K plate below 4.5 K"},
    # Not the flow reading: the control software sometimes reports a wrong flow.
    {"channel": "scroll1", "equals": "on", "text": "Circulation scroll pump started (condensing)"},
    {"channel": "Tstill", "below": 1.0, "text": "Still below 1 K"},
    {"channel": "TMXC", "below": 20.0, "text": "Mixing chamber below 20 mK"},
    {"channel": "TMXC", "above": 4000.0, "text": "Mixing chamber above 4 K"},
    {"channel": "T4K", "above": 280.0, "text": "4K plate above 280 K (warm)"},
]


def bluefors_category(channel: str) -> str:
    """Alarm types users can mute separately (e.g. `/mute anomaly`)."""
    c = channel.lower()
    if c.startswith("fse_") or c == "t_fse":
        return "fse"
    if c.startswith("script_"):
        return "script"
    if c in ("t50k", "t4k", "tstill", "tmxc"):
        return "temperature"
    if c.startswith("cooling_water"):
        return "cooling_water"
    if c in ("pulse_tube", "compressor") or c.startswith("cpa_"):
        return "pulse_tube"
    if c in ("flow", "ghs_compressor") or c.startswith(("scroll", "turbo", "tc400")):
        return "circulation"
    if len(c) == 2 and c[0] == "p" and c[1].isdigit():
        return "pressure"
    return "other"


# Channels shown in every alert message, to give the full picture at a glance.
SUMMARY_CHANNELS = ("T50K", "T4K", "Tstill", "TMXC", "pulse_tube", "compressor", "flow", "cooling_water_in")


class ValueNotFound(DeviceError):
    """The API has no value at this path (error 3001): this system lacks that feature."""


@register("bluefors")
class BlueforsDevice(Device):
    summary_channels = SUMMARY_CHANNELS
    overview_channels = ("T4K", "TMXC", "pulse_tube")
    default_steady_state = BLUEFORS_STEADY_STATE
    default_script_milestones = BLUEFORS_SCRIPT_MILESTONES

    @property
    def status_sections(self) -> list[tuple[str, tuple[str, ...]]]:
        return [(title, tuple(c for c in chans if c in self.channels)) for title, chans in STATUS_SECTIONS]

    def category_for(self, channel: str) -> str:
        return bluefors_category(channel)

    def __init__(
        self,
        name: str,
        host: str,
        api_key: str,
        channels: dict[str, ChannelSpec],
        port: int = DEFAULT_PORT,
        verify_tls: Any = False,
        timeout: float = 10.0,
        poll_interval: float = 30.0,
        unreachable_after: float = 300.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(name, channels, poll_interval, unreachable_after)
        self.host = host
        self.port = port
        self._key = api_key
        self._client = httpx.AsyncClient(
            base_url=f"https://{host}:{port}",
            verify=_make_verify(verify_tls),
            timeout=timeout,
            transport=transport,
            headers={"User-Agent": "labwatch"},
        )
        self._missing_logged: set[str] = set()
        self._missing_until: dict[str, float] = {}  # source -> monotonic time to probe again

    @classmethod
    def from_config(cls, name: str, cfg: dict[str, Any]) -> BlueforsDevice:
        host = cfg.get("host")
        key = cfg.get("api_key")
        if not host:
            raise DeviceConfigError(f"device {name!r}: 'host' is required")
        if not key:
            raise DeviceConfigError(
                f"device {name!r}: 'api_key' is required (create a read-only key in the "
                "Bluefors control software and put it in .env)"
            )
        return cls(
            name=name,
            host=str(host),
            api_key=str(key),
            channels=parse_channels(
                name, cfg, {**DEFAULT_CHANNELS, **(FSE_CHANNELS if cfg.get("fse") else {})}
            ),
            port=int(cfg.get("port", DEFAULT_PORT)),
            verify_tls=cfg.get("verify_tls", False),
            timeout=parse_duration(cfg.get("timeout", 10.0)),
            poll_interval=parse_duration(cfg.get("poll_interval", 30.0)),
            unreachable_after=parse_duration(cfg.get("unreachable_after", 300.0)),
        )

    # -- HTTP -------------------------------------------------------------

    async def _get(self, path: str, **params: Any) -> dict[str, Any]:
        """GET an API path, returning ``data``. Raises DeviceError/DeviceUnreachable.

        Exception messages never contain the URL (which carries the API key).
        """
        try:
            resp = await self._client.get(path, params={**params, "key": self._key})
        except httpx.TimeoutException:
            raise DeviceUnreachable(f"{self.name}: timeout talking to {self.host}:{self.port}") from None
        except httpx.TransportError as e:
            raise DeviceUnreachable(
                f"{self.name}: cannot connect to {self.host}:{self.port} ({type(e).__name__})"
            ) from None
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code == 403:
            raise DeviceError(f"{self.name}: API key rejected ({_api_error(body) or 'HTTP 403'})")
        if isinstance(body, dict) and isinstance(body.get("error"), dict) and body["error"].get("code") == 3001:
            raise ValueNotFound(f"{self.name}: {path}: {_api_error(body)}")
        if resp.status_code >= 400 or not isinstance(body, dict) or "data" not in body:
            raise DeviceError(f"{self.name}: {path}: {_api_error(body) or f'HTTP {resp.status_code}'}")
        return body["data"] or {}

    async def describe(self) -> dict[str, Any]:
        return await self._get("/system/")

    def _not_found(self, spec: ChannelSpec) -> Reading:
        return Reading(self.name, spec.name, spec.source, None, None, spec.unit, status="NOT_FOUND")

    async def _read_channel(self, spec: ChannelSpec, sem: asyncio.Semaphore) -> tuple[Reading, bool]:
        """Returns (reading, value_does_not_exist)."""
        if self._missing_until.get(spec.source, 0) > time.monotonic():
            return self._not_found(spec), True
        async with sem:
            try:
                data = await self._get("/values/" + spec.source.replace(".", "/"), recursion=0)
            except DeviceUnreachable:
                raise
            except ValueNotFound as e:
                if spec.source not in self._missing_logged:
                    self._missing_logged.add(spec.source)
                    log.info("%s: channel %s (%s) not available on this system: %s",
                             self.name, spec.name, spec.source, e)
                return self._not_found(spec), True
            except DeviceError as e:
                if "API key" in str(e):
                    raise
                if spec.source not in self._missing_logged:
                    self._missing_logged.add(spec.source)
                    log.warning("%s: channel %s (%s) unavailable: %s", self.name, spec.name, spec.source, e)
                return self._not_found(spec), False
        self._missing_logged.discard(spec.source)
        return node_to_reading(self.name, spec, data.get(spec.source)), False

    async def poll(self) -> list[Reading]:
        sem = asyncio.Semaphore(8)
        specs = [s for s in self.channels.values() if not s.computed]
        results = await asyncio.gather(*(self._read_channel(s, sem) for s in specs), return_exceptions=True)
        readings: list[Reading] = []
        missing: list[str] = []
        for spec, r in zip(specs, results):
            if isinstance(r, DeviceError):
                raise r  # unreachable or bad key: the whole poll failed
            if isinstance(r, BaseException):
                raise DeviceError(f"{self.name}: unexpected error: {type(r).__name__}") from r
            reading, absent = r
            readings.append(reading)
            if absent:
                missing.append(spec.source)
        # The script channel holds the whole script source: keep only its name.
        readings = [dataclasses.replace(r, raw=script_title(r.raw)) if r.channel == "script_name" else r
                    for r in readings]
        if readings and all(r.status == "NOT_FOUND" for r in readings):
            raise DeviceError(f"{self.name}: none of the {len(readings)} channels could be read "
                              "(control software not ready?)")
        # Values this system doesn't have (e.g. no FSE / turbo controller): ask again in 30 min.
        # Only trusted when other values were readable, i.e. the value tree is up.
        until = time.monotonic() + 1800
        for source in missing:
            self._missing_until.setdefault(source, until)
            if self._missing_until[source] <= time.monotonic():
                self._missing_until[source] = until
        return readings

    async def discover(self, prefix: str = "") -> list[DiscoveredValue]:
        path = "/values/" + prefix.strip(".").replace(".", "/")
        data = await self._get(path)
        now = utcnow()
        out = []
        for source, node in sorted(data.items()):
            content = node.get("content") if isinstance(node, dict) else None
            if not isinstance(content, dict) or node.get("type") == "Method":
                continue
            latest = content.get("latest_value") or {}
            date = _parse_date(latest.get("date"))
            out.append(
                DiscoveredValue(
                    source=source,
                    type=node.get("type"),
                    raw=None if latest.get("value") is None else str(latest.get("value")),
                    status=latest.get("status"),
                    age=(now - date).total_seconds() if date else None,
                )
            )
        return out

    async def aclose(self) -> None:
        await self._client.aclose()

    def __repr__(self) -> str:  # never include the key
        return f"<BlueforsDevice {self.name!r} {self.host}:{self.port}>"
