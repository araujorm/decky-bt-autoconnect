import asyncio
import logging
import math

import pytest

from btac.audio import CardInfo, Profile
from btac.bluez import (BluezError, BtDevice, BusClosed, ConnectedChanged, DeviceRemoved,
                        DevicesChanged, DeviceUpdated, PoweredChanged, Resumed, Seen,
                        Subscribed)
from btac.controller import Controller
from btac.settings import DeviceCfg, Settings, load_settings, save_settings

A, B, C = "00:11:22:33:44:55", "00:11:22:33:44:66", "00:11:22:33:44:77"
AUDIO = ("0000110b-0000-1000-8000-00805f9b34fb",)
HID = ("00001124-0000-1000-8000-00805f9b34fb",)
HOGP = ("00001812-0000-1000-8000-00805f9b34fb",)
# neither audio nor input (serial port): shown in the panel, on_resume off by default
OTHER = ("00001101-0000-1000-8000-00805f9b34fb",)
D, E = "AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"


def dev(mac, name, uuids=AUDIO, connected=False):
    return BtDevice(mac=mac, name=name, uuids=uuids, connected=connected, paired=True)


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.sleepers: list[tuple[float, asyncio.Future]] = []

    def __call__(self):
        return self.t

    async def sleep(self, d):
        if d <= 0:
            await asyncio.sleep(0)
            return
        fut = asyncio.get_running_loop().create_future()
        entry = (self.t + d, fut)
        self.sleepers.append(entry)
        try:
            await fut
        finally:
            if entry in self.sleepers:
                self.sleepers.remove(entry)

    async def advance(self, dt):
        target = self.t + dt
        while True:
            live = [s for s in self.sleepers if not s[1].done() and s[0] <= target]
            if not live:
                break
            when = min(s[0] for s in live)
            self.t = max(self.t, when)
            for s in live:
                if s[0] <= when and not s[1].done():
                    s[1].set_result(None)
            await settle()
        self.t = target
        await settle()


async def settle(n=50):
    for _ in range(n):
        await asyncio.sleep(0)


class FakeBus:
    def __init__(self, powered=True, devices=()):
        self.powered = powered
        self.devices = list(devices)
        self.discovering = False
        self.log: list = []
        self.connect_calls: list[str] = []
        self.connect_errors: list[BaseException] = []
        self.connect_gate: asyncio.Event | None = None  # if set, connect() waits
        self.in_flight = 0
        self.max_in_flight = 0
        # if set, connect() takes this long on the fake clock (a page to an absent device)
        self.connect_delay = 0.0
        self.clock = None  # FakeClock, set by the env fixture
        self.connect_times: list[tuple[str, float, float]] = []  # (mac, start, end)
        self.disc_log: list[tuple[str, float]] = []  # ("start"/"stop", time)
        self.call_errors: dict[str, BaseException] = {}
        self.open_calls = 0
        self.close_calls = 0
        self.snapshot_calls = 0
        self.snapshot_errors: list[BaseException] = []
        self.snapshot_gate: asyncio.Event | None = None  # if set, the snapshot waits
        self.discovery_gate: asyncio.Event | None = None  # if set, start_discovery waits
        self.queue: asyncio.Queue = asyncio.Queue()
        self.allow_subscribe = asyncio.Event()
        self.allow_subscribe.set()
        self.subscribed = False

    def _maybe_fail(self, name):
        err = self.call_errors.pop(name, None)
        if err is not None:
            raise err

    async def open(self):
        self.open_calls += 1
        self._maybe_fail("open")

    async def close(self):
        self.close_calls += 1
        self.discovering = False  # BlueZ drops the discovery of a client that exits

    async def snapshot(self):
        self.snapshot_calls += 1
        self.log.append("snapshot")
        if self.snapshot_errors:
            raise self.snapshot_errors.pop(0)
        self._maybe_fail("snapshot")
        result = self.powered, list(self.devices)  # state at the time of the request
        if self.snapshot_gate is not None:
            await self.snapshot_gate.wait()
        return result

    async def start_discovery(self):
        self._maybe_fail("start_discovery")
        if self.discovery_gate is not None:
            await self.discovery_gate.wait()
        assert self.subscribed, "discovery before subscription"
        self.log.append("start")
        if self.clock is not None:
            self.disc_log.append(("start", self.clock()))
        self.discovering = True

    async def stop_discovery(self):
        self.log.append("stop")
        if self.clock is not None and self.discovering:
            self.disc_log.append(("stop", self.clock()))
        self.discovering = False

    async def connect(self, mac, timeout=30.0):
        self.log.append(("connect", mac, self.discovering, timeout))
        self.connect_calls.append(mac)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            start = self.clock() if self.clock is not None else 0.0
            if self.connect_gate is not None:
                await self.connect_gate.wait()
            if self.connect_delay:
                await self.clock.sleep(self.connect_delay)
            if self.clock is not None:
                self.connect_times.append((mac, start, self.clock()))
        finally:
            self.in_flight -= 1
        if self.connect_errors:
            raise self.connect_errors.pop(0)
        self.devices = [dev(d.mac, d.name, d.uuids, True) if d.mac == mac else d
                        for d in self.devices]
        self.push(ConnectedChanged(mac, True))

    async def events(self):
        await self.allow_subscribe.wait()
        self.subscribed = True
        self.log.append("subscribed")
        try:
            yield Subscribed()
            while True:
                ev = await self.queue.get()
                if isinstance(ev, BaseException):
                    raise ev
                yield ev
        finally:
            self.subscribed = False

    def push(self, ev):
        self.queue.put_nowait(ev)


class FakeAudio:
    def __init__(self):
        self.apply_calls: list[tuple[str, str]] = []
        self.cards: dict[str, CardInfo] = {}

    async def card(self, mac):
        return self.cards.get(mac)

    async def apply_when_ready(self, mac, profile, timeout=10.0, settle=5.0, poll=0.5):
        self.apply_calls.append((mac, profile))
        info = self.cards.get(mac)
        if info is not None:
            self.cards[mac] = CardInfo(profile, info.profiles)
        return True


SINK = CardInfo("a2dp-sink-sbc", [Profile("a2dp-sink", "High Fidelity", True),
                                  Profile("a2dp-sink-sbc", "SBC", True)])


@pytest.fixture
def env(tmp_path):
    class Env:
        pass
    e = Env()
    e.path = str(tmp_path / "settings.json")
    e.clock = FakeClock()
    e.audio = FakeAudio()
    e.emitted = []
    e.ctrl = None

    def make(devices=(), powered=True, settings=None, emit=None):
        if settings is not None:
            save_settings(e.path, settings)
        e.bus = FakeBus(powered, devices)
        e.bus.clock = e.clock

        if emit is None:
            async def emit(state):
                e.emitted.append(state)
        e.ctrl = Controller(e.bus, e.audio, e.path, emit, clock=e.clock, sleep=e.clock.sleep)
        return e.ctrl
    e.make = make
    yield e


@pytest.fixture(autouse=True)
async def _cleanup(env):
    yield
    if env.ctrl is not None:
        await env.ctrl.stop()


def marked(**kw):
    # direct connect (the default)
    return DeviceCfg(autoconnect=True, **kw)


def scanned(**kw):
    # connects only after seeing the device in discovery (pairing mode)
    return DeviceCfg(autoconnect=True, pairing_only=True, **kw)


# --- core behaviour -------------------------------------------------------

async def test_startup_scans_and_connects_when_seen(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    assert env.bus.discovering
    env.bus.push(Seen(A, -59))
    await settle()
    assert env.bus.connect_calls == [A]
    connects = [x for x in env.bus.log if isinstance(x, tuple)]
    assert connects == [("connect", A, False, 30.0)]
    # after connect the target is connected, the window closes
    assert not env.bus.discovering
    st = await c.get_state()
    assert st["devices"][0]["connected"] and st["window_ends_in"] is None


async def test_not_seen_never_connects(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    await env.clock.advance(130)
    assert env.bus.connect_calls == []
    assert not env.bus.discovering
    # duty cycle: 6 connections of 10 s in a 120 s window
    assert env.bus.log.count("start") == 6
    assert env.bus.log.count("stop") == 6


async def test_powered_off_no_discovery(env):
    c = env.make([dev(A, "Headphones")], powered=False, settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    assert "start" not in env.bus.log
    assert (await c.get_state())["powered"] is False
    env.bus.powered = True
    env.bus.push(PoweredChanged(True))
    await settle()
    assert (await c.get_state())["powered"] is True
    # the startup trigger requested while the adapter was off runs now
    assert env.bus.discovering
    assert (await c.get_state())["window_ends_in"] == 120


async def test_bus_error_recovers(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    assert env.bus.discovering
    snaps = env.bus.snapshot_calls
    env.bus.push(BusClosed("bus caiu"))
    await settle()
    assert env.bus.close_calls == 1
    assert env.bus.open_calls == 1  # still waiting for the 5 s
    await env.clock.advance(5)
    assert env.bus.open_calls == 2
    assert env.bus.snapshot_calls == snaps + 1
    st = await c.get_state()
    assert st["devices"][0]["mac"] == A
    # the startup window continues (no new one was opened): same end, discovery resumes
    assert st["window_ends_in"] == 115
    assert env.bus.discovering
    env.bus.push(Seen(A, -50))
    await settle()
    assert env.bus.connect_calls == [A]


async def test_unpaired_marked_device_ignored(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={C: scanned()}))
    await c.start()
    await settle()
    assert "start" not in env.bus.log
    st = await c.get_state()
    assert [d["mac"] for d in st["devices"]] == [A]
    await c.set_device_option(A, "periodic", True)
    assert load_settings(env.path).devices[C] == scanned()


async def test_connect_failure_counts_and_resumes(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    env.bus.connect_errors = [BluezError("org.bluez.Error.Failed")] * 3
    await c.start()
    await settle()
    for i in range(3):
        env.bus.push(Seen(A, -60))
        await settle()
        assert len(env.bus.connect_calls) == i + 1
        # resumed after the failure, except after the 3rd: no attempts left, no discovery
        assert env.bus.discovering is (i < 2)
    assert (await c.get_state())["window_ends_in"] is None
    env.bus.push(Seen(A, -60))
    await settle()
    assert env.bus.connect_calls == [A, A, A]


async def test_profile_applied_on_connect_by_anyone(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: DeviceCfg(profile="a2dp-sink")}))
    env.audio.cards[A] = SINK
    await c.start()
    await settle()
    env.bus.push(ConnectedChanged(A, True))
    await settle()
    assert env.audio.apply_calls == [(A, "a2dp-sink")]
    assert load_settings(env.path).known_profiles[A] == [("a2dp-sink", "High Fidelity"),
                                                         ("a2dp-sink-sbc", "SBC")]
    st = await c.get_state()
    d = st["devices"][0]
    assert d["connected"] and d["active_profile"] == "a2dp-sink"
    assert d["profiles"] == [{"name": "a2dp-sink", "description": "High Fidelity"},
                             {"name": "a2dp-sink-sbc", "description": "SBC"}]


async def test_game_running_stops_discovery(env):
    # only blocks while a BT input device is connected
    c = env.make([dev(A, "Headphones"), dev(D, "Gamepad", HID, connected=True)],
                 settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    assert env.bus.discovering
    await c.set_game_running(True)
    await settle()
    assert not env.bus.discovering
    assert env.emitted[-1]["scanning"] is False
    assert env.emitted[-1]["game_running"] is True
    assert env.emitted[-1]["game_blocking"] is True
    # a late Seen does not connect
    env.bus.push(Seen(A, -50))
    await settle()
    assert env.bus.connect_calls == []
    # during a game, only search now opens a window
    env.bus.push(Resumed())
    await settle()
    assert not env.bus.discovering
    await c.scan_now()
    await settle()
    assert env.bus.discovering


async def test_resume_opens_resume_window(env):
    c = env.make([dev(A, "Headphones"), dev(B, "Comando", OTHER)],
                 settings=Settings(devices={A: scanned(on_resume=True), B: scanned()}))
    await c.start()
    await settle()
    await env.clock.advance(130)  # startup window ends
    assert not env.bus.discovering
    env.bus.push(Resumed())
    await settle()
    await env.clock.advance(3)  # resume settle
    assert env.bus.discovering
    env.bus.push(Seen(B, -50))
    await settle()
    assert env.bus.connect_calls == []
    env.bus.push(Seen(A, -50))
    await settle()
    assert env.bus.connect_calls == [A]


async def test_set_profile_while_connected_applies_now(env):
    c = env.make([dev(A, "Headphones", connected=True)])
    env.audio.cards[A] = SINK
    await c.start()
    await settle()
    await c.set_device_option(A, "profile", "a2dp-sink")
    await settle()
    assert env.audio.apply_calls == [(A, "a2dp-sink")]
    assert load_settings(env.path).devices[A].profile == "a2dp-sink"
    # automatic applies nothing
    await c.set_device_option(A, "profile", None)
    await settle()
    assert env.audio.apply_calls == [(A, "a2dp-sink")]


# --- additional rules -------------------------------------------------------

async def test_set_profile_while_disconnected_only_saves(env):
    c = env.make([dev(A, "Headphones")])
    await c.start()
    await c.set_device_option(A, "profile", "a2dp-sink")
    await settle()
    assert env.audio.apply_calls == []
    assert load_settings(env.path).devices[A].profile == "a2dp-sink"


async def test_set_device_option_validation(env):
    c = env.make([dev(A, "Headphones")])
    await c.start()
    await settle()
    with pytest.raises(ValueError):
        await c.set_device_option(A, "bogus", True)
    with pytest.raises(ValueError):
        await c.set_device_option(A, "interval_min", 3)
    with pytest.raises(ValueError):
        await c.set_device_option(A, "autoconnect", "sim")
    with pytest.raises(ValueError):
        await c.set_window_s(90)
    await c.set_device_option(A.lower(), "interval_min", 10)
    assert load_settings(env.path).devices[A].interval_min == 10
    await c.set_device_option(A, "interval_min", 1)
    assert load_settings(env.path).devices[A].interval_min == 1
    # a new cfg starts from the default (audio -> on_resume)
    assert load_settings(env.path).devices[A].on_resume is True
    await c.set_window_s(300)
    assert load_settings(env.path).window_s == 300
    assert (await c.get_state())["window_s"] == 300


async def test_marking_device_replans_but_no_new_window(env):
    c = env.make([dev(A, "Headphones")])
    await c.start()
    await settle()
    await c.set_device_option(A, "autoconnect", True)
    await settle()
    assert "start" not in env.bus.log and env.bus.connect_calls == []
    await c.frontend_loaded()
    await settle()
    assert env.bus.connect_calls == [A]  # direct connect (default)
    assert "start" not in env.bus.log


async def test_unmarking_target_stops_discovery(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    assert env.bus.discovering
    await c.set_device_option(A, "autoconnect", False)
    await settle()
    assert not env.bus.discovering


async def test_frontend_loaded_merges_startup_window(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    await env.clock.advance(5)
    await c.frontend_loaded()
    await settle()
    assert env.bus.log.count("start") == 1  # no repeated start
    assert (await c.get_state())["window_ends_in"] == 120


async def test_window_ends_in_rounds_up(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    env.clock.t += 0.5
    assert (await c.get_state())["window_ends_in"] == 120
    env.clock.t += 1
    assert (await c.get_state())["window_ends_in"] == 119


async def test_seen_ignored_when_not_scanning(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    await env.clock.advance(12)  # off phase of the duty cycle
    assert not env.bus.discovering
    env.bus.push(Seen(A, -50))
    await settle()
    assert env.bus.connect_calls == []
    await env.clock.advance(10)  # on phase again
    assert env.bus.discovering
    env.bus.push(Seen(A, -50))
    await settle()
    assert env.bus.connect_calls == [A]


async def test_seen_of_non_target_ignored(env):
    c = env.make([dev(A, "Headphones"), dev(B, "Comando", OTHER)],
                 settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    env.bus.push(Seen(B, -40))
    env.bus.push(Seen(C, -40))
    await settle()
    assert env.bus.connect_calls == []


async def test_devices_changed_resnapshots(env):
    c = env.make([dev(A, "Headphones")])
    await c.start()
    await settle()
    env.bus.devices.append(dev(B, "Comando", OTHER))
    env.bus.push(DevicesChanged())
    await settle()
    st = await c.get_state()
    assert sorted(d["mac"] for d in st["devices"]) == sorted([A, B])
    assert env.emitted[-1] == st


async def test_powered_off_stops_everything(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    assert env.bus.discovering
    env.bus.powered = False
    env.bus.push(PoweredChanged(False))
    await settle()
    st = await c.get_state()
    assert st["powered"] is False and st["scanning"] is False and st["window_ends_in"] is None
    env.bus.powered = True
    env.bus.push(PoweredChanged(True))
    await settle()
    await env.clock.advance(20)
    assert env.bus.log.count("start") == 1  # the old window does not come back


async def test_periodic_burst(env):
    c = env.make([dev(A, "Headphones")],
                 settings=Settings(devices={A: scanned(periodic=True, interval_min=5)}))
    await c.start()
    await settle()
    await env.clock.advance(125)  # startup window ended
    assert not env.bus.discovering
    starts = env.bus.log.count("start")
    await env.clock.advance(170)
    assert not env.bus.discovering
    await env.clock.advance(5)  # due at t0 + 300
    assert env.bus.discovering
    assert env.bus.log.count("start") == starts + 1
    await env.clock.advance(12)
    assert not env.bus.discovering


async def test_state_shape_and_order(env):
    s = Settings(devices={B: scanned()})
    c = env.make([dev(A, "zeta"), dev(B, "Alfa", OTHER), dev(C, "beta", connected=True)], settings=s)
    await c.start()
    await settle()
    st = await c.get_state()
    assert set(st) == {"powered", "scanning", "window_ends_in", "game_running",
                       "game_blocking", "window_s", "devices"}
    assert [d["name"] for d in st["devices"]] == ["beta", "Alfa", "zeta"]
    d = {x["mac"]: x for x in st["devices"]}
    assert d[B]["audio"] is False and d[A]["audio"] is True
    assert d[B]["cfg"] == {"autoconnect": True, "on_resume": False, "periodic": False,
                           "interval_min": 1, "profile": None, "pairing_only": True}
    assert d[A]["cfg"]["pairing_only"] is False
    assert d[A]["cfg"]["on_resume"] is True and d[A]["profiles"] == []
    assert st["scanning"] is True and st["window_s"] == 120
    assert env.emitted[-1] == st


async def test_bus_error_from_connect_recovers(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    env.bus.connect_errors = [BusClosed("caiu")]
    await c.start()
    await settle()
    env.bus.push(Seen(A, -50))
    await settle()
    assert env.bus.close_calls == 1
    await env.clock.advance(5)
    assert env.bus.open_calls == 2


async def test_bus_error_from_start_discovery_recovers(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    env.bus.call_errors["start_discovery"] = OSError("socket")
    await c.start()
    await settle()
    assert env.bus.close_calls == 1 and not env.bus.discovering
    await env.clock.advance(5)
    assert env.bus.open_calls == 2 and env.bus.discovering


async def test_unexpected_exception_logged_with_traceback(env, caplog):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    env.bus.call_errors["start_discovery"] = RuntimeError("bug")
    with caplog.at_level(logging.ERROR, logger="btac"):
        await c.start()
        await settle()
    recs = [r for r in caplog.records if r.exc_info and r.levelno >= logging.ERROR]
    assert recs and "bug" in str(recs[0].exc_info[1])


async def test_stop_stops_discovery_and_closes(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    assert env.bus.discovering
    await c.stop()
    assert env.bus.log[-1] == "stop" and env.bus.close_calls == 1


async def test_known_profiles_refreshed_for_connected_audio_at_start(env):
    c = env.make([dev(A, "Headphones", connected=True)])
    env.audio.cards[A] = SINK
    await c.start()
    await settle()
    st = await c.get_state()
    assert st["devices"][0]["active_profile"] == "a2dp-sink-sbc"
    assert len(st["devices"][0]["profiles"]) == 2
    assert env.audio.apply_calls == []


# --- subscription before the snapshot; the supervisor never dies ----------------------

async def test_no_snapshot_or_discovery_before_subscription(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    env.bus.allow_subscribe.clear()
    await c.start()
    await settle()
    assert env.bus.snapshot_calls == 0 and "start" not in env.bus.log
    env.bus.allow_subscribe.set()
    await settle()
    assert env.bus.log[:3] == ["subscribed", "snapshot", "start"]
    assert env.bus.discovering
    assert (await c.get_state())["window_ends_in"] == 120


async def test_change_before_subscription_not_lost(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    env.bus.allow_subscribe.clear()
    await c.start()
    await settle()
    # A connects before the subscription is active: the signal is lost
    env.bus.devices = [dev(A, "Headphones", connected=True)]
    env.bus.allow_subscribe.set()
    await settle()
    st = await c.get_state()
    assert st["devices"][0]["connected"] is True
    assert "start" not in env.bus.log  # target already connected, no discovery


async def test_resubscribes_before_snapshot_on_reopen(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    env.bus.allow_subscribe.clear()
    env.bus.push(BusClosed("caiu"))
    await settle()
    await env.clock.advance(5)
    snaps = env.bus.snapshot_calls
    assert env.bus.open_calls == 2 and not env.bus.discovering
    env.bus.allow_subscribe.set()
    await settle()
    assert env.bus.snapshot_calls == snaps + 1
    assert env.bus.log[-3:] == ["subscribed", "snapshot", "start"]


async def test_bus_unavailable_at_start_opens_startup_window_later(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    env.bus.call_errors["open"] = OSError("no bus")
    await c.start()
    await settle()
    assert not env.bus.discovering
    await env.clock.advance(5)
    assert env.bus.discovering  # the startup trigger had not run yet


async def test_unexpected_error_on_reopen_logged_and_retried_with_backoff(env, caplog):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    env.bus.snapshot_errors = [RuntimeError("parse"), RuntimeError("parse"),
                               RuntimeError("parse")]
    with caplog.at_level(logging.ERROR, logger="btac"):
        env.bus.push(BusClosed("caiu"))
        await settle()
        await env.clock.advance(5)  # bus error: 5 s
    assert env.bus.open_calls == 2
    recs = [r for r in caplog.records if r.exc_info and r.levelno >= logging.ERROR]
    assert recs and "parse" in str(recs[0].exc_info[1])
    assert not c._task.done()
    await env.clock.advance(4.9)
    assert env.bus.open_calls == 2
    await env.clock.advance(0.1)  # 1.o inesperado: 5 s
    assert env.bus.open_calls == 3
    await env.clock.advance(9.9)
    assert env.bus.open_calls == 3
    await env.clock.advance(0.1)  # 2.o: 10 s
    assert env.bus.open_calls == 4
    await env.clock.advance(20)  # 3rd: 20 s, then it works
    assert env.bus.open_calls == 5
    assert not c._task.done() and env.bus.discovering  # same startup window (t0+40)
    st = await c.get_state()
    assert st["devices"][0]["mac"] == A


def test_unexpected_backoff_caps_at_60():
    from btac.controller import unexpected_delays
    assert unexpected_delays(7) == [5, 10, 20, 40, 60, 60, 60]


# --- triggers with the adapter off ----------------------------------------

async def test_trigger_while_unpowered_opens_with_remaining_time(env):
    c = env.make([dev(A, "Headphones")], powered=False, settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    await env.clock.advance(50)
    assert "start" not in env.bus.log
    env.bus.powered = True
    env.bus.push(PoweredChanged(True))
    await settle()
    assert env.bus.discovering
    assert (await c.get_state())["window_ends_in"] == 70  # end = request + 120


async def test_expired_trigger_while_unpowered_dropped(env):
    c = env.make([dev(A, "Headphones")], powered=False, settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    await env.clock.advance(130)
    env.bus.powered = True
    env.bus.push(PoweredChanged(True))
    await settle()
    await env.clock.advance(30)
    assert "start" not in env.bus.log
    # it is not kept for the next time it powers on
    env.bus.powered = False
    env.bus.push(PoweredChanged(False))
    await settle()
    env.bus.powered = True
    env.bus.push(PoweredChanged(True))
    await settle()
    assert "start" not in env.bus.log


async def test_resume_while_unpowered_opens_resume_window_on_power(env):
    c = env.make([dev(A, "Headphones"), dev(B, "Comando", OTHER)],
                 settings=Settings(devices={A: scanned(on_resume=True), B: scanned()}))
    await c.start()
    await settle()
    await env.clock.advance(130)
    env.bus.powered = False
    env.bus.push(PoweredChanged(False))
    await settle()
    env.bus.push(Resumed())
    await settle()
    await env.clock.advance(10)
    env.bus.powered = True
    env.bus.push(PoweredChanged(True))
    await settle()
    await env.clock.advance(3)  # resume settle
    assert env.bus.discovering
    assert (await c.get_state())["window_ends_in"] == 110
    env.bus.push(Seen(B, -50))
    await settle()
    assert env.bus.connect_calls == []  # resume window: only A
    env.bus.push(Seen(A, -50))
    await settle()
    assert env.bus.connect_calls == [A]


# --- bluetoothd missing: backoff and no log spam --------------------------------

async def test_missing_bluetoothd_backs_off_and_logs_once_per_step(env, caplog):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    env.bus.snapshot_errors = [BluezError("org.freedesktop.DBus.Error.ServiceUnknown")] * 7
    with caplog.at_level(logging.WARNING, logger="btac"):
        await c.start()
        await settle()
        opens = [env.bus.open_calls]
        for step in (5, 10, 20, 40, 60, 60):
            await env.clock.advance(step - 0.1)
            assert env.bus.open_calls == opens[-1]
            await env.clock.advance(0.1)
            opens.append(env.bus.open_calls)
        assert opens == [1, 2, 3, 4, 5, 6, 7]
    warns = [r for r in caplog.records if "bus error" in r.getMessage()]
    # 7 identical failures: one warning per step (5, 10, 20, 40, 60), no more
    assert len(warns) == 5
    await env.clock.advance(60)  # 8th attempt works
    assert env.bus.open_calls == 8 and env.bus.discovering
    # a healthy session resets the backoff and the warning shows up again
    await env.clock.advance(61)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="btac"):
        env.bus.push(BusClosed("caiu"))
        await settle()
        await env.clock.advance(5)
    assert env.bus.open_calls == 9
    assert [r for r in caplog.records if "bus error" in r.getMessage()]


# --- device events: filtered and snapshots coalesced ----------------------

async def test_removed_or_updated_unknown_device_no_snapshot(env):
    c = env.make([dev(A, "Headphones")])
    await c.start()
    await settle()
    snaps = env.bus.snapshot_calls
    env.bus.push(DeviceRemoved(C))
    env.bus.push(DeviceUpdated(C))
    await settle()
    assert env.bus.snapshot_calls == snaps


async def test_removed_known_device_resnapshots(env):
    c = env.make([dev(A, "Headphones"), dev(B, "Comando", OTHER)])
    await c.start()
    await settle()
    env.bus.devices = [dev(A, "Headphones")]
    env.bus.push(DeviceRemoved(B))
    await settle()
    assert [d["mac"] for d in (await c.get_state())["devices"]] == [A]


async def test_updated_known_device_resnapshots(env):
    c = env.make([dev(A, "Headphones")])
    await c.start()
    await settle()
    env.bus.devices = [dev(A, "Headset")]
    env.bus.push(DeviceUpdated(A))
    await settle()
    assert (await c.get_state())["devices"][0]["name"] == "Headset"


async def test_seen_not_blocked_behind_snapshot_and_snapshots_coalesce(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    assert env.bus.discovering
    snaps = env.bus.snapshot_calls
    env.bus.snapshot_gate = asyncio.Event()
    for _ in range(5):
        env.bus.push(DevicesChanged())
    env.bus.push(Seen(A, -50))
    await settle()
    assert env.bus.connect_calls == [A]  # the Seen got ahead of the snapshot
    assert env.bus.snapshot_calls == snaps + 1  # one in progress, the rest is just marked
    env.bus.snapshot_gate.set()
    await settle()
    assert env.bus.snapshot_calls <= snaps + 2


async def test_connected_change_during_snapshot_not_lost(env):
    c = env.make([dev(A, "Headphones")])
    await c.start()
    await settle()
    env.bus.snapshot_gate = asyncio.Event()
    env.bus.push(DevicesChanged())  # snapshot with A disconnected stays hanging
    await settle()
    env.bus.devices = [dev(A, "Headphones", connected=True)]
    env.bus.push(ConnectedChanged(A, True))
    await settle()
    env.bus.snapshot_gate.set()
    await settle()
    assert (await c.get_state())["devices"][0]["connected"] is True


async def test_powered_off_event_stops_at_once(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    env.bus.snapshot_gate = asyncio.Event()
    env.bus.powered = False
    env.bus.push(PoweredChanged(False))
    env.bus.push(Seen(A, -50))
    await settle()
    assert env.bus.connect_calls == []
    assert (await c.get_state())["powered"] is False
    env.bus.snapshot_gate.set()
    await settle()


# --- event stream closed deterministically -----------------------------

async def test_events_stream_closed_when_handler_fails(env):
    c = env.make([dev(A, "Headphones")])

    async def boom(ev):
        raise RuntimeError("bug")
    c._handle = boom
    with pytest.raises(RuntimeError):
        await c._read_events()
    assert env.bus.subscribed is False  # the generator's finally already ran


async def test_stale_snapshot_does_not_undo_power_off(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    starts = env.bus.log.count("start")
    env.bus.snapshot_gate = asyncio.Event()
    env.bus.push(DevicesChanged())  # snapshot still with Powered true
    await settle()
    env.bus.powered = False
    env.bus.push(PoweredChanged(False))
    await settle()
    env.bus.snapshot_gate.set()
    await settle()
    st = await c.get_state()
    assert st["powered"] is False and st["scanning"] is False
    assert env.bus.log.count("start") == starts
    off = next(i for i, e in enumerate(env.emitted) if not e["powered"])
    assert all(not e["powered"] for e in env.emitted[off:])  # no flicker back


# --- a game only blocks with a BT input connected; input devices hidden from the panel ---


async def test_game_without_input_keeps_windows_and_duty_cycle(env):
    c = env.make([dev(A, "Headphones"), dev(D, "Gamepad", HID)],
                 settings=Settings(devices={A: scanned(on_resume=True)}))
    await c.start()
    await settle()
    await c.set_game_running(True)
    await settle()
    assert env.bus.discovering
    st = await c.get_state()
    assert st["game_running"] is True and st["game_blocking"] is False
    assert st["window_ends_in"] == 120
    await env.clock.advance(130)
    assert env.bus.log.count("start") == 6  # full duty cycle, the game did not close it
    assert not env.bus.discovering
    env.bus.push(Resumed())
    await settle()
    await env.clock.advance(3)  # resume settle
    assert env.bus.discovering
    env.bus.push(Seen(A, -50))
    await settle()
    assert env.bus.connect_calls == [A]


async def test_game_without_input_periodic_still_fires(env):
    c = env.make([dev(A, "Headphones")],
                 settings=Settings(devices={A: scanned(periodic=True, interval_min=5)}))
    await c.start()
    await settle()
    await c.set_game_running(True)
    await env.clock.advance(125)
    assert not env.bus.discovering
    await env.clock.advance(175)
    assert env.bus.discovering


async def test_game_with_input_connected_blocks(env):
    c = env.make([dev(A, "Headphones"), dev(D, "Gamepad", HID, connected=True)],
                 settings=Settings(devices={A: scanned(periodic=True, interval_min=5)}))
    await c.start()
    await settle()
    assert env.bus.discovering
    await c.set_game_running(True)
    await settle()
    assert not env.bus.discovering
    st = await c.get_state()
    assert st["game_running"] is True and st["game_blocking"] is True
    assert st["window_ends_in"] is None
    env.bus.push(Seen(A, -50))
    await settle()
    assert env.bus.connect_calls == []
    env.bus.push(Resumed())
    await settle()
    assert not env.bus.discovering
    await env.clock.advance(400)  # periodic suppressed
    assert not env.bus.discovering
    await c.scan_now()
    await settle()
    assert env.bus.discovering


async def test_input_connects_mid_game_closes_window(env):
    c = env.make([dev(A, "Headphones"), dev(D, "MX Keys", HOGP)],
                 settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    await c.set_game_running(True)
    await settle()
    assert env.bus.discovering
    env.bus.push(ConnectedChanged(D, True))
    await settle()
    assert not env.bus.discovering
    st = await c.get_state()
    assert st["game_blocking"] is True and st["window_ends_in"] is None
    assert env.emitted[-1]["game_blocking"] is True


async def test_last_input_disconnects_mid_game_triggers_valid_again(env):
    c = env.make([dev(A, "Headphones"), dev(D, "Gamepad", HID, connected=True),
                  dev(E, "MX Keys", HOGP, connected=True)],
                 settings=Settings(devices={A: scanned(on_resume=True)}))
    await c.start()
    await settle()
    await c.set_game_running(True)
    await settle()
    assert not env.bus.discovering
    env.bus.push(ConnectedChanged(D, False))
    await settle()
    assert (await c.get_state())["game_blocking"] is True  # there is still an input
    env.bus.push(ConnectedChanged(E, False))
    await settle()
    st = await c.get_state()
    assert st["game_running"] is True and st["game_blocking"] is False
    # a closed startup window does not reopen
    assert not env.bus.discovering and st["window_ends_in"] is None
    env.bus.push(Resumed())
    await settle()
    await env.clock.advance(3)  # resume settle
    assert env.bus.discovering


async def test_game_ends_with_input_connected_unblocks(env):
    c = env.make([dev(A, "Headphones"), dev(D, "Gamepad", HID, connected=True)],
                 settings=Settings(devices={A: scanned(on_resume=True)}))
    await c.start()
    await settle()
    await c.set_game_running(True)
    await settle()
    await c.set_game_running(False)
    await settle()
    st = await c.get_state()
    assert st["game_running"] is False and st["game_blocking"] is False
    assert not env.bus.discovering  # does not reopen
    env.bus.push(Resumed())
    await settle()
    await env.clock.advance(3)  # resume settle
    assert env.bus.discovering


async def test_game_blocking_survives_power_cycle(env):
    c = env.make([dev(A, "Headphones"), dev(D, "Gamepad", HID, connected=True)],
                 settings=Settings(devices={A: scanned(on_resume=True)}))
    await c.start()
    await settle()
    await c.set_game_running(True)
    await settle()
    env.bus.powered = False
    env.bus.push(PoweredChanged(False))
    await settle()
    env.bus.powered = True
    env.bus.push(PoweredChanged(True))
    await settle()
    env.bus.push(Resumed())
    await settle()
    assert not env.bus.discovering
    assert (await c.get_state())["game_blocking"] is True


async def test_input_only_device_never_target_and_not_listed(env):
    c = env.make([dev(A, "Headphones"), dev(D, "Gamepad", HID), dev(E, "MX Keys", HOGP)],
                 settings=Settings(devices={A: scanned(), D: scanned(on_resume=True),
                                            E: scanned(periodic=True)}))
    await c.start()
    await settle()
    assert env.bus.discovering
    st = await c.get_state()
    assert [d["mac"] for d in st["devices"]] == [A]
    assert env.emitted[-1] == st
    env.bus.push(Seen(D, -40))
    env.bus.push(Seen(E, -40))
    await settle()
    assert env.bus.connect_calls == []
    # A connected: the window ends, even with D/E "marked"
    env.bus.push(Seen(A, -40))
    await settle()
    assert env.bus.connect_calls == [A]
    assert not env.bus.discovering
    await c.scan_now()
    await settle()
    assert not env.bus.discovering  # nothing left to connect
    await env.clock.advance(400)
    assert env.bus.connect_calls == [A]
    # settings intact
    saved = load_settings(env.path).devices
    assert saved[D] == scanned(on_resume=True) and saved[E] == scanned(periodic=True)


async def test_input_only_only_marked_gives_no_window(env):
    c = env.make([dev(D, "Gamepad", HID)], settings=Settings(devices={D: scanned()}))
    await c.start()
    await settle()
    await c.scan_now()
    await settle()
    assert "start" not in env.bus.log
    assert (await c.get_state())["devices"] == []


async def test_audio_and_input_device_listed_and_eligible(env):
    c = env.make([dev(E, "Headset", AUDIO + HID)], settings=Settings(devices={E: scanned()}))
    await c.start()
    await settle()
    st = await c.get_state()
    assert [(d["mac"], d["audio"]) for d in st["devices"]] == [(E, True)]
    assert env.bus.discovering
    env.bus.push(Seen(E, -50))
    await settle()
    assert env.bus.connect_calls == [E]
    # connected, counts as input: with a game running it starts blocking
    await c.set_game_running(True)
    await settle()
    assert (await c.get_state())["game_blocking"] is True


async def test_resume_while_unpowered_and_game_blocking_opens_nothing_on_power(env):
    c = env.make([dev(A, "Headphones"), dev(D, "Gamepad", HID, connected=True)],
                 settings=Settings(devices={A: scanned(on_resume=True)}))
    await c.start()
    await settle()
    await c.set_game_running(True)
    await settle()
    env.bus.powered = False
    env.bus.push(PoweredChanged(False))
    await settle()
    env.bus.push(Resumed())
    await settle()
    await env.clock.advance(10)
    env.bus.powered = True
    env.bus.push(PoweredChanged(True))
    await settle()
    st = await c.get_state()
    assert st["powered"] is True and st["game_blocking"] is True
    assert not env.bus.discovering and st["window_ends_in"] is None


# --- regression: periodic burst did not fire after the headphones disconnected ---


async def test_periodic_enabled_while_connected_fires_after_disconnect(env):
    c = env.make([dev(A, "Headphones", connected=True)],
                 settings=Settings(devices={A: scanned(on_resume=True)}))
    await c.start()
    await settle()
    await env.clock.advance(30)
    await c.set_device_option(A, "periodic", True)
    await c.set_device_option(A, "interval_min", 2)
    await settle()
    await env.clock.advance(100)
    env.bus.push(ConnectedChanged(A, False))
    await settle()
    starts = env.bus.log.count("start")
    await env.clock.advance(119)
    assert env.bus.log.count("start") == starts
    await env.clock.advance(2)
    assert env.bus.discovering
    env.bus.push(Seen(A, -60))
    await settle()
    assert env.bus.connect_calls == [A]


async def test_periodic_enabled_while_disconnected_fires(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned(on_resume=True)}))
    await c.start()
    await settle()
    await env.clock.advance(125)  # startup window ended
    assert not env.bus.discovering
    await c.set_device_option(A, "periodic", True)
    await c.set_device_option(A, "interval_min", 2)
    await settle()
    await env.clock.advance(121)
    assert env.bus.discovering
    env.bus.push(Seen(A, -60))
    await settle()
    assert env.bus.connect_calls == [A]


async def test_periodic_enabled_before_first_snapshot_fires(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned(on_resume=True)}))
    env.bus.allow_subscribe.clear()
    await c.start()
    await settle()
    await c.set_device_option(A, "periodic", True)
    await c.set_device_option(A, "interval_min", 2)
    env.bus.allow_subscribe.set()
    await settle()
    await env.clock.advance(125)
    starts = env.bus.log.count("start")
    await env.clock.advance(125)
    assert env.bus.log.count("start") > starts


async def test_periodic_with_game_no_input_after_disconnect(env):
    c = env.make([dev(A, "Headphones", connected=True), dev(D, "Gamepad", HID)],
                 settings=Settings(devices={A: scanned(on_resume=True)}))
    await c.start()
    await settle()
    await c.set_game_running(True)
    await c.set_device_option(A, "periodic", True)
    await c.set_device_option(A, "interval_min", 2)
    await settle()
    await env.clock.advance(100)
    env.bus.push(ConnectedChanged(A, False))
    await settle()
    await env.clock.advance(121)
    assert env.bus.discovering
    env.bus.push(Seen(A, -60))
    await settle()
    assert env.bus.connect_calls == [A]


async def test_info_logs_window_burst_and_discovery(env, caplog):
    caplog.set_level(logging.INFO, logger="btac")
    c = env.make([dev(A, "Headphones")],
                 settings=Settings(devices={A: scanned(periodic=True, interval_min=2)}))
    await c.start()
    await settle()
    msgs = [r.getMessage() for r in caplog.records]
    assert "window startup opened (120 s)" in msgs
    assert msgs.count("discovery started") == 1
    await env.clock.advance(125)
    caplog.clear()
    await env.clock.advance(125)  # next burst at t0 + 240
    msgs = [r.getMessage() for r in caplog.records]
    assert msgs.count(f"periodic burst (12 s) for {A}") == 1
    assert "discovery started" in msgs and "discovery stopped" in msgs


# --- periodic switched on: immediate burst; window log without noise ---


async def test_periodic_turned_on_disconnected_bursts_immediately(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    await c.start()
    await settle()
    await env.clock.advance(125)  # startup window ended
    assert not env.bus.discovering
    await c.set_device_option(A, "periodic", True)
    await settle()
    assert env.bus.discovering
    env.bus.push(Seen(A, -60))
    await settle()
    assert env.bus.connect_calls == [A]


async def test_interval_change_alone_does_not_burst(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned(periodic=True, interval_min=5)}))
    await c.start()
    await settle()
    await env.clock.advance(125)
    assert not env.bus.discovering
    await c.set_device_option(A, "interval_min", 10)
    await settle()
    assert not env.bus.discovering


async def test_startup_window_merge_logs_once(env, caplog):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned(periodic=True)}))
    with caplog.at_level(logging.INFO, logger="btac"):
        await c.start()
        await settle()
        await c.frontend_loaded()
        await settle()
    lines = [r.getMessage() for r in caplog.records if "window startup" in r.getMessage()]
    assert len(lines) == 1


# --- direct connect (default): page the device by address, no discovery ---

PAGE_TIMEOUT = BluezError("org.bluez.Error.Failed: Page Timeout")


def connects(bus):
    return [x for x in bus.log if isinstance(x, tuple)]


async def test_direct_startup_connects_without_discovery(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    await c.start()
    await settle()
    assert connects(env.bus) == [("connect", A, False, 15.0)]
    assert "start" not in env.bus.log
    st = await c.get_state()
    assert st["devices"][0]["connected"] and st["window_ends_in"] is None
    assert st["scanning"] is False


async def test_direct_repeats_every_cycle_until_window_end(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_errors = [PAGE_TIMEOUT] * 50
    await c.start()
    await settle()
    assert env.bus.connect_calls == [A]
    await env.clock.advance(19)
    assert env.bus.connect_calls == [A]
    await env.clock.advance(1)
    assert env.bus.connect_calls == [A, A]
    st = await c.get_state()
    assert st["window_ends_in"] == 100 and st["scanning"] is False
    await env.clock.advance(100)  # window of 120 s: attempts at 0, 20, ... 100
    assert len(env.bus.connect_calls) == 6
    await env.clock.advance(60)
    assert len(env.bus.connect_calls) == 6
    assert (await c.get_state())["window_ends_in"] is None
    assert "start" not in env.bus.log


async def test_direct_failures_do_not_stop_attempts_then_connects(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_errors = [PAGE_TIMEOUT] * 4
    await c.start()
    await settle()
    await env.clock.advance(80)
    assert len(env.bus.connect_calls) == 5  # more than 3: no cap for direct targets
    assert (await c.get_state())["devices"][0]["connected"]
    await env.clock.advance(60)
    assert len(env.bus.connect_calls) == 5


async def test_direct_already_connected_not_attempted(env):
    c = env.make([dev(A, "Headphones", connected=True), dev(B, "Speaker")],
                 settings=Settings(devices={A: marked(periodic=True), B: marked()}))
    env.bus.connect_errors = [PAGE_TIMEOUT] * 50
    await c.start()
    await settle()
    await c.scan_now()
    await settle()
    await env.clock.advance(400)
    assert A not in env.bus.connect_calls
    assert B in env.bus.connect_calls


async def test_direct_periodic_attempt_when_due(env):
    c = env.make([dev(A, "Headphones")],
                 settings=Settings(devices={A: marked(periodic=True, interval_min=5)}))
    env.bus.connect_errors = [PAGE_TIMEOUT] * 50
    await c.start()
    await settle()
    await env.clock.advance(125)  # startup window: 6 attempts
    assert len(env.bus.connect_calls) == 6
    await env.clock.advance(174)
    assert len(env.bus.connect_calls) == 6
    await env.clock.advance(1)  # due at t0 + 300: a single attempt
    assert len(env.bus.connect_calls) == 7
    await env.clock.advance(299)
    assert len(env.bus.connect_calls) == 7
    await env.clock.advance(1)
    assert len(env.bus.connect_calls) == 8
    assert "start" not in env.bus.log


async def test_direct_periodic_enabled_attempts_immediately(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_errors = [PAGE_TIMEOUT] * 6
    await c.start()
    await settle()
    await env.clock.advance(125)  # startup window ended
    n = len(env.bus.connect_calls)
    await c.set_device_option(A, "periodic", True)
    await settle()
    assert len(env.bus.connect_calls) == n + 1
    assert (await c.get_state())["devices"][0]["connected"]


async def test_direct_powered_off_no_attempt(env):
    c = env.make([dev(A, "Headphones")], powered=False, settings=Settings(devices={A: marked()}))
    await c.start()
    await settle()
    await env.clock.advance(30)
    assert env.bus.connect_calls == []
    env.bus.powered = True
    env.bus.push(PoweredChanged(True))
    await settle()
    assert env.bus.connect_calls == [A]


async def test_direct_game_with_input_blocks_but_manual_works(env):
    c = env.make([dev(A, "Headphones"), dev(D, "Gamepad", HID, connected=True)],
                 settings=Settings(devices={A: marked(on_resume=True, periodic=True)}))
    env.bus.connect_errors = [PAGE_TIMEOUT] * 50
    await c.start()
    await settle()
    assert env.bus.connect_calls == [A]
    await c.set_game_running(True)
    await settle()
    env.bus.push(Resumed())
    await settle()
    await env.clock.advance(400)
    assert env.bus.connect_calls == [A]
    assert (await c.get_state())["window_ends_in"] is None
    await c.scan_now()
    await settle()
    assert env.bus.connect_calls == [A, A]
    assert "start" not in env.bus.log


async def test_direct_no_concurrent_connects(env):
    c = env.make([dev(A, "Headphones"), dev(B, "Speaker", OTHER)],
                 settings=Settings(devices={A: marked(), B: marked()}))
    env.bus.connect_errors = [PAGE_TIMEOUT] * 2
    env.bus.connect_gate = asyncio.Event()
    await c.start()
    await settle()
    assert env.bus.connect_calls == [A]  # B waits for A's attempt
    st = await c.get_state()
    assert st["scanning"] is True and st["window_ends_in"] == 120
    await c.scan_now()
    env.bus.push(Resumed())
    await settle()
    assert env.bus.connect_calls == [A]
    env.bus.connect_gate.set()
    await settle()
    assert env.bus.connect_calls == [A, B]
    assert env.bus.max_in_flight == 1
    assert (await c.get_state())["scanning"] is False


async def test_mixed_direct_and_pairing_only(env):
    c = env.make([dev(A, "Headphones"), dev(B, "Speaker", OTHER)],
                 settings=Settings(devices={A: marked(), B: scanned()}))
    env.bus.connect_errors = [PAGE_TIMEOUT]
    await c.start()
    await settle()
    # discovery runs only for B; A (direct) waits for the off phase
    assert env.bus.discovering and env.bus.connect_calls == []
    env.bus.push(Seen(A, -50))  # a direct target is not connected from discovery
    await settle()
    assert env.bus.connect_calls == []
    await env.clock.advance(10)
    assert connects(env.bus) == [("connect", A, False, 15.0)]  # paged with discovery off
    assert not env.bus.discovering
    await env.clock.advance(10)  # on phase again
    assert env.bus.discovering
    env.bus.push(Seen(B, -50))
    await settle()
    assert connects(env.bus)[-1] == ("connect", B, False, 30.0)
    assert not env.bus.discovering  # only A (direct) is left: no discovery
    # without pairing_only targets, A is due again one cycle after its last
    # attempt (t0 + 10), no longer held for the off phase
    await env.clock.advance(9)
    assert env.bus.connect_calls == [A, B]
    await env.clock.advance(1)
    assert env.bus.connect_calls == [A, B, A]
    assert not env.bus.discovering


async def test_direct_input_only_never_attempted(env):
    c = env.make([dev(D, "Gamepad", HID)], settings=Settings(devices={D: marked()}))
    await c.start()
    await settle()
    await c.scan_now()
    await env.clock.advance(60)
    assert env.bus.connect_calls == []


async def test_direct_logs(env, caplog):
    caplog.set_level(logging.INFO, logger="btac")
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_errors = [PAGE_TIMEOUT]
    await c.start()
    await settle()
    recs = [r for r in caplog.records if A in r.getMessage()]
    msgs = [r.getMessage() for r in recs]
    assert f"trying {A} (direct)" in msgs
    fail = [r for r in recs if r.getMessage().startswith(f"connect to {A} failed:")]
    assert len(fail) == 1 and fail[0].levelno == logging.INFO
    assert "Page Timeout" in fail[0].getMessage()
    assert "discovery started" not in [r.getMessage() for r in caplog.records]


async def test_set_pairing_only_option(env):
    c = env.make([dev(A, "Headphones")])
    await c.start()
    await settle()
    with pytest.raises(ValueError):
        await c.set_device_option(A, "pairing_only", "yes")
    with pytest.raises(ValueError):
        await c.set_device_option(A, "pairing_only", 1)
    await c.set_device_option(A, "pairing_only", True)
    assert load_settings(env.path).devices[A].pairing_only is True
    assert (await c.get_state())["devices"][0]["cfg"]["pairing_only"] is True


async def test_switching_to_pairing_only_mid_window_starts_discovery(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_errors = [PAGE_TIMEOUT]
    await c.start()
    await settle()
    assert not env.bus.discovering
    await c.set_device_option(A, "pairing_only", True)
    await settle()
    assert env.bus.discovering


# --- direct attempts that take time; discovery for pairing_only is not starved ---


def on_phases(bus, until):
    """Discovery spans (start, stop) from the bus log; a running one ends at `until`."""
    spans, start = [], None
    for ev, t in bus.disc_log:
        if ev == "start":
            start = t
        elif start is not None:
            spans.append((start, t))
            start = None
    if start is not None:
        spans.append((start, until))
    return spans


async def _mixed_slow(env, delay):
    c = env.make([dev(A, "Headphones"), dev(B, "Speaker", OTHER), dev(C, "Earbuds")],
                 settings=Settings(devices={A: marked(), C: marked(), B: scanned()}))
    env.bus.connect_delay = delay
    env.bus.connect_errors = [PAGE_TIMEOUT] * 100
    await c.start()
    await settle()
    t0 = env.clock.t
    await env.clock.advance(120)
    return t0


def _overlap(spans, a, b):
    return sum(max(0.0, min(e, b) - max(s, a)) for s, e in spans)


@pytest.mark.parametrize("delay", [5.0, 8.0, 9.9, 15.0])
async def test_slow_direct_attempts_do_not_starve_discovery(env, delay):
    t0 = await _mixed_slow(env, delay)
    spans = on_phases(env.bus, env.clock.t)
    times = env.bus.connect_times
    # discovery starts right away (direct attempts wait for the off phase)
    assert spans and spans[0][0] == t0
    # direct attempts only start in the first 2 s of an off phase, at most one
    # per off phase, one at a time
    offs = [math.floor((start - t0) / 20) for _, start, _ in times]
    for mac, start, end in times:
        assert 10 <= (start - t0) % 20 <= 12, (mac, start - t0)
    assert len(offs) == len(set(offs))
    assert env.bus.max_in_flight == 1
    # The only radio time an attempt can take from an on phase is the tail of
    # an attempt that started in the previous off-phase slack (it began at most
    # 12 s before the on phase and runs for `delay`). So: an on phase whose
    # start is not inside an attempt gets at least 9 s of discovery (10 s here,
    # the fake loop has no latency), and one whose start is inside an attempt
    # gets discovery from the end of that attempt to the end of the on phase.
    for k in range(6):
        on_start, on_end = t0 + 20 * k, t0 + 20 * k + 10
        covered = _overlap(spans, on_start, on_end)
        running = [e for _, s, e in times if s < on_start < e]
        if not running:
            assert covered >= 9.0, (k, covered, spans)
        else:
            assert covered >= on_end - running[0] - 1e-6, (k, covered, spans)
    # fairness: the two direct targets alternate, one per off phase
    macs = [m for m, _, _ in times]
    # one per off phase; a 15 s attempt started at 110 is still running at 120
    # and not recorded yet
    assert len(macs) == (5 if delay > 10 else 6)
    assert all(a != b for a, b in zip(macs, macs[1:])), macs
    assert {A, C} == set(macs)


async def test_three_direct_targets_round_robin_in_mixed_window(env):
    c = env.make([dev(A, "Headphones"), dev(B, "Speaker", OTHER), dev(C, "Earbuds"),
                  dev(E, "Buds")],
                 settings=Settings(devices={A: marked(), C: marked(), E: marked(),
                                            B: scanned()}))
    env.bus.connect_delay = 3.0
    env.bus.connect_errors = [PAGE_TIMEOUT] * 100
    await c.start()
    await settle()
    await env.clock.advance(120)
    macs = [m for m, _, _ in env.bus.connect_times]
    assert len(macs) == 6
    assert sorted(macs[:3]) == sorted([A, C, E]) and macs[3:] == macs[:3]


async def test_seen_during_mixed_slow_window_connects_pairing_only(env):
    c = env.make([dev(A, "Headphones"), dev(B, "Speaker", OTHER)],
                 settings=Settings(devices={A: marked(), B: scanned()}))
    env.bus.connect_delay = 5.0
    env.bus.connect_errors = [PAGE_TIMEOUT] * 100
    await c.start()
    await settle()
    for _ in range(3):
        await env.clock.advance(20)
    assert env.bus.discovering  # on phase of cycle 3
    env.bus.connect_errors = []
    env.bus.push(Seen(B, -50))
    await settle()
    await env.clock.advance(5)
    assert B in env.bus.connect_calls


async def test_direct_periodic_waits_for_pairing_only_burst(env):
    c = env.make([dev(A, "Headphones"), dev(B, "Speaker", OTHER)],
                 settings=Settings(devices={A: marked(periodic=True, interval_min=2),
                                            B: scanned(periodic=True, interval_min=2)}))
    env.bus.connect_errors = [PAGE_TIMEOUT] * 100
    await c.start()
    await settle()
    t0 = env.clock.t
    await env.clock.advance(239)
    assert not env.bus.discovering
    await env.clock.advance(1)  # both due at t0 + 240: discovery burst for B first
    assert env.bus.discovering
    await env.clock.advance(20)
    # periodic direct attempts (after the startup window) start when the 12 s
    # burst ends: t0 + 120 + 12 and t0 + 240 + 12
    starts = [s - t0 for _, s, _ in env.bus.connect_times if s - t0 >= 120]
    assert starts == [132, 252]


async def test_direct_timeout_crossing_cycle_boundary(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_delay = 15.0
    env.bus.connect_errors = [BluezError("Connect timed out after 15.0s")] * 100
    await c.start()
    await settle()
    t0 = env.clock.t
    await env.clock.advance(130)
    starts = [s - t0 for _, s, _ in env.bus.connect_times]
    assert starts == [0, 20, 40, 60, 80, 100]
    assert "start" not in env.bus.log


async def test_two_direct_targets_slow_attempts_spacing(env):
    c = env.make([dev(A, "Headphones"), dev(C, "Earbuds")],
                 settings=Settings(devices={A: marked(), C: marked()}))
    env.bus.connect_delay = 15.0
    env.bus.connect_errors = [PAGE_TIMEOUT] * 100
    await c.start()
    await settle()
    await env.clock.advance(130)
    times = env.bus.connect_times
    assert env.bus.max_in_flight == 1
    for prev, nxt in zip(times, times[1:]):
        assert nxt[1] >= prev[2]  # sequential radio use
    for mac in (A, C):
        starts = [s for m, s, _ in times if m == mac]
        assert len(starts) >= 3
        assert all(b - a >= 20 for a, b in zip(starts, starts[1:])), (mac, starts)


# --- device connected on its own during a direct attempt ---


async def test_direct_already_connected_error_not_logged_as_failure(env, caplog):
    caplog.set_level(logging.DEBUG, logger="btac")
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_errors = [BluezError("org.bluez.Error.AlreadyConnected: Already Connected")]
    await c.start()
    await settle()
    msgs = [r.getMessage() for r in caplog.records]
    assert not any(m.startswith(f"connect to {A} failed") for m in msgs)
    assert f"{A} connected meanwhile" in msgs


async def test_direct_in_progress_logged_at_info(env, caplog):
    caplog.set_level(logging.DEBUG, logger="btac")
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_errors = [BluezError("org.bluez.Error.InProgress: In Progress")]
    await c.start()
    await settle()
    recs = [r for r in caplog.records if r.getMessage()
            == f"{A}: a connection is already in progress (BlueZ or the device)"]
    assert len(recs) == 1 and recs[0].levelno == logging.INFO
    assert not any(r.getMessage().startswith(f"connect to {A} failed") for r in caplog.records)


def _msgs(caplog, mac):
    return [r.getMessage() for r in caplog.records if mac in r.getMessage()]


async def test_foreign_connect_and_disconnect_logged(env, caplog):
    caplog.set_level(logging.INFO, logger="btac")
    c = env.make([dev(A, "Headphones")])
    await c.start()
    await settle()
    env.bus.push(ConnectedChanged(A, True))
    await settle()
    env.bus.push(ConnectedChanged(A, False))
    await settle()
    msgs = _msgs(caplog, A)
    assert msgs.count(f"{A} connected (not by this plugin)") == 1
    assert msgs.count(f"{A} disconnected") == 1


async def test_input_only_connect_events_not_logged(env, caplog):
    caplog.set_level(logging.INFO, logger="btac")
    c = env.make([dev(D, "Gamepad", HID)])
    await c.start()
    await settle()
    env.bus.push(ConnectedChanged(D, True))
    env.bus.push(ConnectedChanged(D, False))
    await settle()
    assert not any("not by this plugin" in m or "disconnected" in m for m in _msgs(caplog, D))


async def test_own_connect_event_after_success_not_duplicated(env, caplog):
    caplog.set_level(logging.INFO, logger="btac")
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    await c.start()
    await settle()
    msgs = _msgs(caplog, A)
    assert msgs.count(f"connected {A}") == 1
    assert not any("not by this plugin" in m for m in msgs)
    env.bus.push(ConnectedChanged(A, True))
    await settle()
    assert not any("not by this plugin" in m for m in _msgs(caplog, A))


async def test_own_connect_event_before_success_not_duplicated(env, caplog):
    caplog.set_level(logging.INFO, logger="btac")
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_gate = asyncio.Event()
    await c.start()
    await settle()
    env.bus.push(ConnectedChanged(A, True))  # event first, Connect still pending
    await settle()
    env.bus.connect_gate.set()
    await settle()
    msgs = _msgs(caplog, A)
    assert msgs.count(f"connected {A}") == 1
    assert not any("not by this plugin" in m for m in msgs)


async def test_direct_connected_event_during_failed_attempt(env, caplog):
    caplog.set_level(logging.DEBUG, logger="btac")
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_errors = [PAGE_TIMEOUT]
    env.bus.connect_gate = asyncio.Event()
    await c.start()
    await settle()
    env.bus.devices = [dev(A, "Headphones", connected=True)]
    env.bus.push(ConnectedChanged(A, True))
    await settle()
    env.bus.connect_gate.set()
    await settle()
    msgs = [r.getMessage() for r in caplog.records]
    assert not any(m.startswith(f"connect to {A} failed") for m in msgs)
    assert f"{A} connected meanwhile" in msgs


async def test_resume_direct_attempt_waits_settle(env):
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked(on_resume=True)}))
    env.bus.connect_errors = [PAGE_TIMEOUT] * 50
    await c.start()
    await settle()
    await env.clock.advance(130)  # startup window over
    n = len(env.bus.connect_calls)
    env.bus.push(Resumed())
    await settle()
    await env.clock.advance(2.9)
    assert len(env.bus.connect_calls) == n  # nothing before the settle delay
    await env.clock.advance(0.1)
    assert len(env.bus.connect_calls) == n + 1


# --- stall protection: frontend emits, loop watchdog, attempt timeout ---


async def test_hung_emit_does_not_stall_direct_attempts(env, caplog):
    caplog.set_level(logging.INFO, logger="btac")
    calls = []

    async def hung_emit(state):
        calls.append(state)
        await asyncio.get_running_loop().create_future()  # never completes

    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}),
                 emit=hung_emit)
    env.bus.connect_errors = [PAGE_TIMEOUT] * 50
    await c.start()
    await settle()
    t0 = env.clock.t
    await env.clock.advance(110)
    starts = [s - t0 for _, s, _ in env.bus.connect_times]
    assert starts == [0, 20, 40, 60, 80, 100]
    assert len(calls) > 1  # later states are still sent after a timed out one
    st = await c.get_state()
    assert st["devices"][0]["mac"] == A
    warns = [r for r in caplog.records
             if r.getMessage() == "state emit to frontend timed out"]
    assert len(warns) == 1 and warns[0].levelno == logging.WARNING


async def test_emit_coalesces_to_latest_state(env):
    gate = asyncio.Event()
    sent = []

    async def slow_emit(state):
        await gate.wait()
        sent.append(state)

    c = env.make([dev(A, "Headphones")], emit=slow_emit)
    await c.start()
    await settle()
    for s in (60, 300, 120):
        await c.set_window_s(s)
    gate.set()
    await settle()
    assert sent[-1]["window_s"] == 120
    assert len(sent) <= 3  # intermediate states were dropped


async def test_emit_warning_again_after_recovery(env, caplog):
    caplog.set_level(logging.INFO, logger="btac")
    hang = [True]

    async def emit(state):
        if hang[0]:
            await asyncio.get_running_loop().create_future()

    c = env.make([dev(A, "Headphones")], emit=emit)
    await c.start()
    await settle()
    await env.clock.advance(6)
    hang[0] = False
    await c.set_window_s(60)
    await settle()
    hang[0] = True
    await c.set_window_s(300)
    await settle()
    await env.clock.advance(6)
    warns = [r for r in caplog.records
             if r.getMessage() == "state emit to frontend timed out"]
    assert len(warns) == 2


async def test_watchdog_logs_where_the_loop_is_stuck(env, caplog):
    caplog.set_level(logging.INFO, logger="btac")
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: scanned()}))
    env.bus.discovery_gate = asyncio.Event()  # StartDiscovery never returns
    await c.start()
    await settle()

    def stalls():
        return [r for r in caplog.records if "main loop stalled" in r.getMessage()]

    await env.clock.advance(29)
    assert stalls() == []
    await env.clock.advance(1)
    recs = stalls()
    assert len(recs) == 1 and recs[0].levelno == logging.WARNING
    msg = recs[0].getMessage()
    assert "_set_discovery" in msg and "start_discovery" in msg
    await env.clock.advance(25)
    assert len(stalls()) == 1  # rate limited
    await env.clock.advance(5)
    assert len(stalls()) == 2
    env.bus.discovery_gate.set()
    await settle()
    await env.clock.advance(60)
    assert len(stalls()) == 2  # no longer stuck: an idle wait is not a stall


async def test_watchdog_quiet_on_normal_direct_attempts(env, caplog):
    caplog.set_level(logging.INFO, logger="btac")
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_delay = 15.0
    env.bus.connect_errors = [BluezError("Connect timed out after 15.0s")] * 100
    await c.start()
    await settle()
    await env.clock.advance(300)
    assert not [r for r in caplog.records if "stalled" in r.getMessage()]


async def test_direct_attempt_controller_timeout(env, caplog):
    caplog.set_level(logging.INFO, logger="btac")
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_gate = asyncio.Event()  # Connect never returns
    await c.start()
    await settle()
    assert env.bus.connect_calls == [A]
    await env.clock.advance(19.9)
    assert not [r for r in caplog.records if "attempt timed out" in r.getMessage()]
    await env.clock.advance(0.1)
    msgs = [r.getMessage() for r in caplog.records]
    assert f"connect to {A} failed: attempt timed out" in msgs
    await settle()
    # the hung Connect was cancelled and the next attempt (due at 20 s) started
    assert env.bus.connect_calls == [A, A]
    assert env.bus.in_flight == 1 and env.bus.max_in_flight == 1
    await env.clock.advance(20)
    assert env.bus.connect_calls == [A, A, A]
    assert env.bus.max_in_flight == 1


async def test_direct_attempt_debug_timing(env, caplog):
    caplog.set_level(logging.DEBUG, logger="btac")
    c = env.make([dev(A, "Headphones")], settings=Settings(devices={A: marked()}))
    env.bus.connect_delay = 4.0
    env.bus.connect_errors = [PAGE_TIMEOUT]
    await c.start()
    await settle()
    await env.clock.advance(5)
    dbg = [r.getMessage() for r in caplog.records
           if r.levelno == logging.DEBUG and A in r.getMessage()]
    assert any("4.0 s" in m for m in dbg), dbg
