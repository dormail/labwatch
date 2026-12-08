"""Automation scripts (cooldown / warm-up) and FSE moves: progress messages instead of alarms."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import httpx
import pytest

from labwatch import engine
from labwatch.config import Config, Section
from labwatch.devices.base import Device, register
from labwatch.devices.bluefors import (
    BLUEFORS_SCRIPT_MILESTONES,
    DEFAULT_CHANNELS,
    FSE_CHANNELS,
    BlueforsDevice,
    bluefors_category,
)
from labwatch.engine import Monitor, build_runtime
from labwatch.models import AlertEvent, EventKind, Reading, Severity
from labwatch.notifiers.base import Notifier
from labwatch.rules import RuleConfigError
from labwatch.scripts import script_title
from labwatch.state import StateStore

T0 = 1_800_000_000.0
H = 3600.0
CHANNELS = {**DEFAULT_CHANNELS, **FSE_CHANNELS}
NAMES = ("T50K", "T4K", "Tstill", "TMXC", "pulse_tube", "compressor", "flow", "scroll1", "cooling_water_in",
         "script_status", "script_step", "script_name", "fse_position", "fse_probe_in", "T_FSE")
TEXT = {"script_step", "script_name"}
COLD = {"T50K": 45.0, "T4K": 3.2, "Tstill": 0.8, "TMXC": 12.0, "pulse_tube": 1.0, "compressor": 1.0,
        "flow": 0.6, "scroll1": 1.0, "cooling_water_in": 291.0, "script_status": 0.0,
        "script_step": "Execution successfully finished.", "script_name": "Automatic CoolDown"}
WARM = {**COLD, "T50K": 290.0, "T4K": 290.0, "Tstill": 290.0, "TMXC": 290_000.0, "pulse_tube": 0.0,
        "compressor": 0.0, "flow": 0.0, "scroll1": 0.0}
RULES = [
    {"channel": "pulse_tube", "not_equals": 1, "severity": "critical"},
    {"channel": "compressor", "not_equals": 1, "severity": "critical"},
    {"channel": "T4K", "above": 5},
    {"channel": "cooling_water_in", "above": 300, "severity": "critical"},
]
DEFAULTS = {"for": 60, "clear_for": 120, "arm_after": "10m", "repeat_interval": "2h"}
PT, COMP, T4K, WATER = (f"Fridge/{x}" for x in ("pulse_tube is not on", "compressor is not running",
                                                 "T4K above 5 K", "cooling_water_in above 300 K"))


class FakeClock:
    def __init__(self) -> None:
        self.t = T0

    def time(self) -> float:
        return self.t

    def monotonic(self) -> float:
        return self.t


@register("scriptfridge")
class ScriptFridge(Device):
    summary_channels = ("T4K", "TMXC", "pulse_tube")
    default_script_milestones = BLUEFORS_SCRIPT_MILESTONES

    def __init__(self, name, clock, names=NAMES) -> None:
        super().__init__(name, {k: CHANNELS[k] for k in names}, poll_interval=30.0, unreachable_after=300.0)
        self.clock = clock
        self.values: dict = {}
        self.status_since: float | None = None  # when script_status last changed (the API's "date")

    def category_for(self, channel: str) -> str:
        return bluefors_category(channel)

    @classmethod
    def from_config(cls, name, cfg):
        return cls(name, cfg["clock"], cfg.get("names", NAMES))

    async def poll(self) -> list[Reading]:
        out = []
        for ch, v in self.values.items():
            spec = self.channels[ch]
            ts = datetime.fromtimestamp(self.clock.t, timezone.utc)
            if ch == "script_status" and self.status_since is not None:
                ts = datetime.fromtimestamp(self.status_since, timezone.utc)
            if ch in TEXT:
                out.append(Reading(self.name, ch, spec.source, None, ts, raw=v, status="OK"))
            else:
                out.append(Reading(self.name, ch, spec.source, v, ts, spec.unit, raw=str(v), status="OK",
                                   label=spec.label_for(v)))
        return out


class Inbox(Notifier):
    def __init__(self) -> None:
        super().__init__("inbox", Severity.INFO)
        self.events: list[AlertEvent] = []

    async def send(self, event: AlertEvent) -> None:
        self.events.append(event)

    @classmethod
    def from_config(cls, name, min_severity, cfg):
        return cls()


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    c = FakeClock()
    monkeypatch.setattr(engine, "time", c)
    return c


class Lab:
    def __init__(self, tmp_path, clock, store=None, rules=RULES, **extra) -> None:
        self.clock = clock
        self.config = Config(path=tmp_path / "c.yaml", state_db=tmp_path / "s.sqlite", history_days=30,
                             rule_defaults=dict(DEFAULTS), devices=[], notifiers=[], heartbeat_url=None,
                             heartbeat_interval=60.0, daily_summary=None, notify_startup=False, secrets=set())
        sec = Section({"name": "Fridge", "type": "scriptfridge", "clock": clock, "rules": rules, **extra}, set())
        self.config.devices.append(sec)
        self.rt = build_runtime(self.config, sec)
        self.dev: ScriptFridge = self.rt.device
        self.store = store if store is not None else StateStore(":memory:")
        self.inbox = Inbox()
        self.monitor = Monitor(self.config, [self.rt], [self.inbox], self.store)
        self.monitor._restore_state()
        self.rt.unreachable.started = clock.t

    def set(self, **values) -> None:
        if "script_status" in values and values["script_status"] != self.dev.values.get("script_status"):
            self.dev.status_since = self.clock.t + 30  # the next poll sees the change
        self.dev.values.update(values)

    def poll(self, dt: float = 30.0) -> list[AlertEvent]:
        self.clock.t += dt
        n = len(self.inbox.events)

        async def go():
            await self.monitor.poll_once(self.rt)
            while not self.monitor._queue.empty():
                await self.monitor.dispatch(self.monitor._queue.get_nowait(), retries=False)

        asyncio.run(go())
        return self.inbox.events[n:]

    def run_for(self, seconds: float) -> list[AlertEvent]:
        events = []
        for _ in range(round(seconds / 30)):
            events += self.poll()
        return events

    def rule(self, rid):
        return next(r for r in self.rt.all_rules if r.rule_id == rid)


def titles(events) -> list[str]:
    return [e.title for e in events]


# ---------------------------------------------------------------------------
# script names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text, title", [
    ("C Automatic CoolDown. Controls p1 pressure during condensing\nV 1 1\n", "Automatic CoolDown"),
    ("C BF Bottom-Loading FSE pumping + cooldown\r\nC more\r\n", "BF Bottom-Loading FSE pumping + cooldown"),
    ("\n\n  C Warm up\n", "Warm up"),
    ("C Warmup.\n", "Warmup"),
    ("", ""),
    (None, ""),
    ("C " + "x" * 200, "x" * 79 + "…"),
])
def test_script_title(text, title):
    assert script_title(text) == title


def test_bluefors_driver_keeps_only_the_script_name():
    script = "C Automatic CoolDown. Controls p1 pressure\nV 1 1\n" + "W 3 T4K<10\n" * 500

    def handler(request: httpx.Request) -> httpx.Response:
        source = request.url.path.removeprefix("/values/").strip("/").replace("/", ".")
        value = {"script.legacy.scripts.script": script, "script.legacy.status": "1"}[source]
        latest = {"value": value, "date": 1795636845763, "status": "SYNCHRONIZED", "outdated": False}
        return httpx.Response(200, json={"data": {source: {"name": source, "type": "String", "content": {
            "latest_value": latest, "latest_valid_value": latest}}}})

    chans = {k: DEFAULT_CHANNELS[k] for k in ("script_name", "script_status")}
    dev = BlueforsDevice("Ket", "h", "k", chans, transport=httpx.MockTransport(handler))

    async def go():
        try:
            return await dev.poll()
        finally:
            await dev.aclose()

    got = {r.channel: r for r in asyncio.run(go())}
    assert got["script_name"].raw == "Automatic CoolDown"
    assert got["script_status"].label == "running"
    assert bluefors_category("script_status") == "script"


# ---------------------------------------------------------------------------
# a cooldown
# ---------------------------------------------------------------------------


def test_cooldown_script_one_message_per_stage_and_no_alarms(tmp_path, clock):
    lab = Lab(tmp_path, clock)
    lab.set(**COLD)
    assert lab.run_for(H) == []  # cold, idle, armed: silence
    # The fridge warms up uncontrolled: the pulse tube alarm fires as usual.
    lab.set(pulse_tube=0.0)
    assert [(e.kind, e.rule_id) for e in lab.run_for(120)] == [(EventKind.FIRING, PT)]

    # Someone starts a cooldown script from a warm fridge.
    lab.set(**WARM)
    lab.set(script_status=1.0, script_step="Waiting until executing 12: T4K<300",
            script_name="Automatic CoolDown")
    (start,) = lab.poll()
    assert start.title == "▶️ Fridge: Automatic CoolDown started"
    assert start.kind is EventKind.INFO and start.severity is Severity.INFO and start.category == "script"
    assert "Step: Waiting until executing 12: T4K<300" in start.message
    assert "While it runs, 3 alarms are paused (pulse_tube, temperature)." in start.message
    assert "Still active: unreachable, cooling_water_in above 300 K." in start.message
    assert "Firing before, now paused: pulse_tube is not on." in start.message
    assert not lab.rule(PT).state.firing  # dropped quietly: no RESOLVED, no reminders
    assert lab.rule(PT).status_text() == "disarmed"

    # Pulse tube starts; plates cool for a day: one message per milestone, no alarms.
    lab.set(pulse_tube=1.0, compressor=1.0, script_step="Executing 40: PT on")
    (ev,) = lab.poll()
    assert ev.title == "📍 Fridge: Pulse tube started"
    assert "Automatic CoolDown: 1 min after the start." in ev.message
    assert "Step: Executing 40: PT on" in ev.message
    assert "Now: T4K 290 K" in ev.message
    lab.set(T50K=60.0, T4K=40.0, Tstill=40.0, TMXC=40_000.0)
    assert lab.run_for(20 * H) == []
    lab.set(T50K=45.0, T4K=3.5, Tstill=3.0, TMXC=3_000.0)
    assert titles(lab.poll()) == ["📍 Fridge: 4K plate below 4.5 K"]
    lab.set(flow=0.4)  # the flow reading alone (sometimes wrong) announces nothing
    assert lab.poll() == []
    lab.set(scroll1=1.0)
    assert titles(lab.poll()) == ["📍 Fridge: Circulation scroll pump started (condensing)"]
    lab.set(scroll1=0.0)  # stops and starts again: announced only once
    lab.poll()
    lab.set(scroll1=1.0)
    assert lab.run_for(H) == []
    lab.set(Tstill=0.8, TMXC=500.0)
    assert titles(lab.poll()) == ["📍 Fridge: Still below 1 K"]
    lab.set(TMXC=15.0)
    assert titles(lab.poll()) == ["📍 Fridge: Mixing chamber below 20 mK"]

    # The script ends: one message, then the alarms arm again without a message.
    lab.set(script_status=0.0, script_step="Execution successfully finished.")
    (done,) = lab.poll()
    assert done.title.startswith("✅ Fridge: Automatic CoolDown finished after 21.1 h")
    assert "All alarms are active again." in done.message
    assert lab.run_for(H) == []
    assert all(r.state.armed for r in lab.rt.rules)
    lab.set(pulse_tube=0.0)
    assert [(e.kind, e.rule_id) for e in lab.run_for(120)] == [(EventKind.FIRING, PT)]


def test_kept_alarms_still_fire_during_a_script(tmp_path, clock):
    lab = Lab(tmp_path, clock)
    lab.set(**COLD)
    lab.run_for(H)
    lab.set(script_status=1.0)
    lab.poll()
    lab.set(cooling_water_in=305.0, T4K=50.0, pulse_tube=0.0)
    events = lab.run_for(300)
    assert titles(events) == ["📍 Fridge: Pulse tube stopped", "Fridge: cooling_water_in above 300 K"]
    assert events[1].kind is EventKind.FIRING
    assert lab.rt.context(clock.t).script_detail == "Automatic CoolDown running (Execution successfully finished.)"


def test_warmup_announces_pt_stop_and_warm_but_not_what_was_true_at_the_start(tmp_path, clock):
    lab = Lab(tmp_path, clock)
    lab.set(**COLD)
    lab.run_for(H)
    lab.set(script_status=1.0, script_name="Warm up")
    assert titles(lab.poll()) == ["▶️ Fridge: Warm up started"]  # no "4K below 4.5 K" etc.
    lab.set(pulse_tube=0.0, compressor=0.0)
    assert titles(lab.poll()) == ["📍 Fridge: Pulse tube stopped"]
    lab.set(TMXC=5_000.0, T4K=150.0, Tstill=150.0)
    assert titles(lab.poll()) == ["📍 Fridge: Mixing chamber above 4 K"]
    lab.set(T4K=285.0)
    assert titles(lab.poll()) == ["📍 Fridge: 4K plate above 280 K (warm)"]
    lab.set(script_status=0.0, script_step="Execution successfully finished.")
    assert titles(lab.poll())[0].startswith("✅ Fridge: Warm up finished")
    assert lab.run_for(4 * H) == []  # warm fridge: the alarms stay disarmed, silently


def test_script_that_stops_without_success_warns(tmp_path, clock):
    lab = Lab(tmp_path, clock)
    lab.set(**COLD)
    lab.run_for(H)
    lab.set(script_status=1.0, script_step="Waiting until executing 210: P1<100")
    lab.poll()
    lab.set(script_status=0.0, script_step="Execution stopped by user.")
    (ev,) = lab.poll()
    assert ev.title == "⚠️ Fridge: Automatic CoolDown stopped after 1 min"
    assert ev.severity is Severity.WARNING and ev.kind is EventKind.INFO
    assert "Last message: Execution stopped by user." in ev.message


def test_unreadable_script_status_keeps_the_state(tmp_path, clock):
    lab = Lab(tmp_path, clock)
    lab.set(**COLD)
    lab.run_for(H)
    lab.set(script_status=1.0)
    lab.poll()
    del lab.dev.values["script_status"]
    assert lab.run_for(600) == []
    assert lab.rt.script.running


def test_global_mute_silences_script_messages_too(tmp_path, clock):
    lab = Lab(tmp_path, clock)
    lab.set(**COLD)
    lab.run_for(H)
    lab.store.mute("script", None)
    lab.set(script_status=1.0)
    assert lab.poll() == []
    assert lab.rt.script.running


# ---------------------------------------------------------------------------
# restarts
# ---------------------------------------------------------------------------


def test_restart_during_a_script_does_not_repeat_messages(tmp_path, clock):
    store = StateStore(tmp_path / "state.sqlite")
    lab = Lab(tmp_path, clock, store=store)
    lab.set(**COLD)
    lab.run_for(H)
    lab.set(script_status=1.0, pulse_tube=0.0)
    lab.poll()
    lab.set(pulse_tube=1.0)
    assert titles(lab.poll()) == ["📍 Fridge: Pulse tube started"]

    lab2 = Lab(tmp_path, clock, store=store)
    lab2.dev.values = dict(lab.dev.values)
    lab2.dev.status_since = lab.dev.status_since
    assert lab2.run_for(H) == []
    lab2.set(script_status=0.0)
    assert titles(lab2.poll())[0].startswith("✅ Fridge: Automatic CoolDown finished after 61 min")


def test_first_start_during_a_script_says_it_is_running(tmp_path, clock):
    lab = Lab(tmp_path, clock)
    lab.dev.values = {**COLD, "script_status": 1.0, "T4K": 3.0}
    lab.dev.status_since = clock.t - 22 * H
    (ev,) = lab.poll()
    assert ev.title == "▶️ Fridge: Automatic CoolDown is running"
    assert "Started 22.0 h ago." in ev.message
    assert lab.run_for(H) == []  # milestones already reached are not announced
    assert not any(r.state.armed for r in lab.rt.rules if r.pause_in_script)


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------


def test_during_script_keep_and_pause_override_the_alarm_type(tmp_path, clock):
    rules = [{"channel": "T4K", "above": 5, "during_script": "keep"},
             {"channel": "cooling_water_in", "above": 300, "during_script": "pause"}]
    lab = Lab(tmp_path, clock, rules=rules)
    assert [r.pause_in_script for r in lab.rt.rules] == [False, True]
    assert not lab.rt.unreachable.pause_in_script


def test_bad_during_script_is_a_config_error(tmp_path, clock):
    with pytest.raises(RuleConfigError, match="during_script"):
        Lab(tmp_path, clock, rules=[{"channel": "T4K", "above": 5, "during_script": "maybe"}])


def test_custom_milestones_and_scripts_off(tmp_path, clock):
    ms = [{"channel": "T4K", "below": 10, "text": "4K below 10 K"}]
    lab = Lab(tmp_path, clock, script_milestones=ms)
    assert [m.text for m in lab.rt.script.milestones] == ["4K below 10 K"]
    with pytest.raises(RuleConfigError, match="script_milestones"):
        Lab(tmp_path, clock, script_milestones=[{"channel": "nope", "below": 1, "text": "x"}])
    with pytest.raises(RuleConfigError, match="script_milestones"):
        Lab(tmp_path, clock, script_milestones=[{"channel": "T4K", "text": "x"}])
    off = Lab(tmp_path, clock, scripts=False)
    assert off.rt.script is None
    off.set(**COLD)
    off.run_for(H)
    off.set(script_status=1.0, pulse_tube=0.0)
    assert [e.rule_id for e in off.run_for(120)] == [PT]  # no pausing without the tracker


def test_devices_without_script_channels_have_no_tracker(tmp_path, clock):
    lab = Lab(tmp_path, clock, names=("T4K", "pulse_tube", "compressor", "cooling_water_in"))
    assert lab.rt.script is None and lab.rt.fse is None


# ---------------------------------------------------------------------------
# FSE
# ---------------------------------------------------------------------------


def test_fse_probe_move_start_and_stop(tmp_path, clock):
    lab = Lab(tmp_path, clock, rules=[])
    lab.set(**COLD, fse_position=0.100, fse_probe_in=0.0, T_FSE=290.0)
    assert lab.run_for(600) == []
    lab.set(fse_position=0.1004)  # noise
    assert lab.run_for(600) == []
    lab.set(fse_position=0.150)
    (ev,) = lab.poll()
    assert ev.title == "↕️ Fridge: FSE probe moving"
    assert ev.rule_id == "Fridge/fse_move" and ev.category == "fse" and ev.severity is Severity.INFO
    assert "From 0.1 m, now at 0.15 m." in ev.message
    assert "T_FSE 290 K" in ev.message
    for pos in (0.3, 0.5, 0.7):  # keeps moving: no more messages
        lab.set(fse_position=pos)
        assert lab.poll() == []
    lab.set(fse_probe_in=1.0)
    assert lab.run_for(90) == []  # stopped for 90 s: not yet
    (ev,) = lab.poll()
    assert ev.title == "↕️ Fridge: FSE probe stopped"
    assert "At 0.7 m (moved 0.6 m from 0.1 m)." in ev.message
    assert "probe in: yes" in ev.message
    assert lab.run_for(H) == []


def test_fse_moves_can_be_turned_off(tmp_path, clock):
    assert Lab(tmp_path, clock, rules=[], fse_moves=False).rt.fse is None
