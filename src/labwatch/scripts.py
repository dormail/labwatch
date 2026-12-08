"""Automation scripts and FSE moves: a few progress messages instead of a stream of alarms.

While the fridge's control software runs a script (cooldown, warm-up, FSE pumping, ...)
labwatch sends one message when it starts, one per *milestone* (pulse tube started,
4K plate cold, condensing, MXC below 20 mK, ...) and one when it ends. Most alarms
are paused meanwhile (see ``Rule.pause_in_script``); the engine does that part.

A milestone is announced once per script run, when its condition *becomes* true.
Conditions that are already true when the script starts don't count, so one list
covers both cooldowns and warm-ups.

The FSE tracker reports when the sample-exchange probe starts and stops moving.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from labwatch.models import (
    AlertEvent,
    EventKind,
    Reading,
    Severity,
    format_quantity,
    parse_duration,
)

SCRIPT_STATUS, SCRIPT_STEP, SCRIPT_NAME = "script_status", "script_step", "script_name"
RUNNING = 1.0


def fmt_ago(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 5400:
        return f"{max(1, seconds // 60)} min"
    if seconds < 86400 * 2:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} days"


def script_title(text: str | None) -> str:
    """Name of a script from its source: the first comment line ("C Automatic CoolDown. ...")."""
    for line in (text or "").replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        if line[:2].upper() == "C ":
            line = line[2:].strip()
        head, dot, _ = line.partition(". ")
        line = head if dot and len(head) >= 4 else line.rstrip(".")
        return line if len(line) <= 80 else line[:79] + "…"
    return ""


class ScriptConfigError(ValueError):
    pass


@dataclass
class Milestone:
    channel: str
    text: str
    above: float | None = None
    below: float | None = None
    equals: str | None = None  # a label ("on") or a number

    def reached(self, readings: dict[str, Reading]) -> bool:
        r = readings.get(self.channel)
        if r is None or r.value is None:
            return False
        if self.equals is not None:
            if r.label is not None and r.label.lower() == self.equals.lower():
                return True
            try:
                return r.value == float(self.equals)
            except ValueError:
                return False
        if self.above is not None and not r.value > self.above:
            return False
        if self.below is not None and not r.value < self.below:
            return False
        return True

    @classmethod
    def parse(cls, device: str, cfg: Any, channels: dict[str, Any]) -> Milestone:
        where = f"device {device!r}, script_milestones"
        if not isinstance(cfg, dict) or not cfg.get("channel") or not cfg.get("text"):
            raise ScriptConfigError(f"{where}: each entry needs 'channel' and 'text', got {cfg!r}")
        if cfg["channel"] not in channels:
            raise ScriptConfigError(f"{where}: unknown channel {cfg['channel']!r}")
        unknown = set(cfg) - {"channel", "text", "above", "below", "equals"}
        if unknown or not ({"above", "below", "equals"} & cfg.keys()):
            raise ScriptConfigError(f"{where}: {cfg!r} needs one of above/below/equals (and nothing else)")
        return cls(
            str(cfg["channel"]), str(cfg["text"]),
            None if cfg.get("above") is None else float(cfg["above"]),
            None if cfg.get("below") is None else float(cfg["below"]),
            None if cfg.get("equals") is None else str(cfg["equals"]),
        )


@dataclass
class ScriptState:
    running: bool = False
    name: str = ""
    started_at: float | None = None
    passed: list[int] = field(default_factory=list)  # milestones already reached in this run
    paused: list[str] = field(default_factory=list)  # alarms that were firing when it started

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ScriptState:
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in d.items() if k in known})


class ScriptTracker:
    """Follows ``script_status`` / ``script_step`` / ``script_name`` of one device."""

    def __init__(self, device: str, milestones: list[Milestone]) -> None:
        self.device = device
        self.milestones = milestones
        self.state = ScriptState()
        self.known = False  # seen the status once (or restored it): changes are real changes

    @property
    def running(self) -> bool:
        return self.state.running

    @property
    def rule_id(self) -> str:
        return f"{self.device}/script"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self.state)

    def restore(self, d: dict[str, Any] | None) -> None:
        if d:
            self.state = ScriptState.from_dict(d)
            self.known = True

    def detail(self, readings: dict[str, Reading]) -> str:
        step = _text(readings.get(SCRIPT_STEP))
        name = self.state.name or "script"
        return f"{name} running" + (f" ({step})" if step else "")

    def update(self, readings: dict[str, Reading], now: float, snapshot: str = "") -> list[AlertEvent]:
        r = readings.get(SCRIPT_STATUS)
        if r is None or r.value is None:
            return []  # no script support or unreadable: keep the last known state
        running = r.value == RUNNING
        st = self.state
        name = _text(readings.get(SCRIPT_NAME)) or st.name or "Script"
        step = _text(readings.get(SCRIPT_STEP))
        reached = {i for i, m in enumerate(self.milestones) if m.reached(readings)}
        events: list[AlertEvent] = []
        if not self.known:
            self.known = True
            if running:
                # labwatch (re)started in the middle of a script: say so once, don't
                # announce the milestones that already happened.
                started = r.timestamp.timestamp() if r.timestamp else now
                self.state = ScriptState(True, name, min(started, now), sorted(reached))
                events.append(self._event("▶️", f"{name} is running",
                                          [f"Started {fmt_ago(now - started)} ago."], step, snapshot))
            return events
        if running and not st.running:
            self.state = ScriptState(True, name, now, sorted(reached))
            events.append(self._event("▶️", f"{name} started", [], step, snapshot))
        elif running:
            for i in sorted(reached - set(st.passed)):
                st.passed.append(i)
                took = f"{fmt_ago(now - st.started_at)} after the start." if st.started_at else ""
                events.append(self._event("📍", self.milestones[i].text, [f"{st.name}: {took}".strip()],
                                          step, snapshot))
        elif st.running:
            took = f" after {fmt_ago(now - st.started_at)}" if st.started_at else ""
            ok = "success" in step.lower()
            if ok:
                ev = self._event("✅", f"{st.name} finished{took}",
                                 ["All alarms are active again."], "", snapshot)
            else:
                ev = self._event("⚠️", f"{st.name} stopped{took}",
                                 [f"Last message: {step or '(none)'}",
                                  "It did not report success. All alarms are active again."], "", snapshot,
                                 severity=Severity.WARNING)
            events.append(ev)
            self.state = ScriptState(False, st.name)
        return events

    def _event(self, icon: str, what: str, lines: list[str], step: str, snapshot: str,
               severity: Severity = Severity.INFO) -> AlertEvent:
        lines = [x for x in lines if x]
        if step:
            lines.append(f"Step: {step}")
        if snapshot:
            lines.append(f"\nNow: {snapshot}")
        return AlertEvent(EventKind.INFO, self.rule_id, self.device, f"{icon} {self.device}: {what}",
                          "\n".join(lines), severity, category="script")


def _text(r: Reading | None) -> str:
    if r is None or r.raw is None or r.status in ("INVALID", "NOT_FOUND"):
        return ""
    return " ".join(r.raw.split())


def build_script_tracker(device: Any, cfg: dict[str, Any]) -> ScriptTracker | None:
    """From the device section: ``scripts: false`` turns it off, ``script_milestones`` replaces the defaults."""
    if SCRIPT_STATUS not in device.channels or cfg.get("scripts", True) is False:
        return None
    raw = cfg.get("script_milestones")
    if raw is None:
        raw = [m for m in (device.default_script_milestones or []) if m["channel"] in device.channels]
    if not isinstance(raw, list):
        raise ScriptConfigError(f"device {device.name!r}: 'script_milestones' must be a list")
    return ScriptTracker(device.name, [Milestone.parse(device.name, m, device.channels) for m in raw])


# ---------------------------------------------------------------------------
# FSE probe moves
# ---------------------------------------------------------------------------


@dataclass
class FseTracker:
    """Announces when the FSE probe starts moving and where it stops."""

    device: str
    tolerance: float = 0.001  # m; smaller changes are noise
    stop_after: float = 120.0  # s without movement = stopped
    channel: str = "fse_position"
    last_pos: float | None = None
    moving: bool = False
    start_pos: float | None = None
    last_change: float = 0.0

    @property
    def rule_id(self) -> str:
        return f"{self.device}/fse_move"

    def update(self, readings: dict[str, Reading], now: float) -> list[AlertEvent]:
        r = readings.get(self.channel)
        if r is None or r.value is None:
            return []
        pos, unit = r.value, r.unit
        if self.last_pos is None:
            self.last_pos = pos
            return []
        events = []
        if abs(pos - self.last_pos) > self.tolerance:
            if not self.moving:
                self.moving = True
                self.start_pos = self.last_pos
                events.append(self._event("FSE probe moving", f"From {format_quantity(self.start_pos, unit)}, "
                                          f"now at {format_quantity(pos, unit)}.", readings))
            self.last_pos = pos
            self.last_change = now
        elif self.moving and now - self.last_change >= self.stop_after:
            self.moving = False
            moved = pos - (self.start_pos if self.start_pos is not None else pos)
            events.append(self._event(
                "FSE probe stopped",
                f"At {format_quantity(pos, unit)} (moved {format_quantity(moved, unit)} "
                f"from {format_quantity(self.start_pos, unit)}).", readings))
        return events

    def _event(self, what: str, text: str, readings: dict[str, Reading]) -> AlertEvent:
        lines = [text]
        port = [f"{name.replace('fse_', '').replace('_', ' ')}: {readings[name].format_value()}"
                for name in ("fse_probe_in", "fse_probe_out", "fse_gate_valve")
                if name in readings and readings[name].value is not None]
        if port:
            lines.append(" | ".join(port))
        t = readings.get("T_FSE")
        if t is not None and t.value is not None:
            lines.append(f"T_FSE {t.format_value()}")
        return AlertEvent(EventKind.INFO, self.rule_id, self.device, f"↕️ {self.device}: {what}",
                          "\n".join(lines), Severity.INFO, category="fse")


def build_fse_tracker(device: Any, cfg: dict[str, Any]) -> FseTracker | None:
    if "fse_position" not in device.channels or cfg.get("fse_moves", True) is False:
        return None
    return FseTracker(
        device.name,
        tolerance=float(cfg.get("fse_move_tolerance", 0.001)),
        stop_after=parse_duration(cfg.get("fse_stop_after", "2m")),
    )

