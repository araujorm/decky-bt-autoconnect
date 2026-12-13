"""Ties together settings, scheduler, BlueZ and pactl: windows, connecting, profiles and recovery.

Design:
- A supervisor (`_run`) runs one session per bus connection: a task that reads
  events, one that redoes the snapshot when something changed (coalesced: a
  "dirty" mark and a single snapshot at a time, so handling of `Seen` events
  never falls behind a snapshot) and a loop that executes the plan. If any of
  them fails with a bus error, the supervisor cancels the others, closes the
  bus, waits (5 s doubling up to 60 s while failures repeat), then reopens and
  takes a snapshot again, without opening a new window.
- Only the loop makes discovery/connect calls, so there is never more than
  one connect in flight. Events and frontend calls change state, call
  `_replan()` (pure, no I/O) and wake the loop.
- Direct targets (the default) are paged by address when the plan lists them
  in `direct_due`; pairing_only targets are connected after a `Seen` during
  the plugin's own discovery.
- The loop sleeps until `plan.wake_at` or until woken (asyncio.Event), using
  the injected `sleep`, so tests can advance a fake clock.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from typing import Any, Awaitable, Callable

from jeepney.io.asyncio import RouterClosed

from .bluez import (BluezError, BtDevice, BusClosed, ConnectedChanged, DeviceRemoved,
                    DevicesChanged, DeviceUpdated, PoweredChanged, Resumed, Seen,
                    Subscribed)
from .scheduler import Plan, Scheduler
from .settings import (INTERVAL_CHOICES_MIN, WINDOW_CHOICES_S, DeviceCfg, Settings,
                       default_cfg, is_audio, is_input, is_input_only, load_settings,
                       save_settings)

log = logging.getLogger("btac")

CONNECT_TIMEOUT = 30.0
# a page normally fails in ~5 s in BlueZ. This is only the D-Bus call timeout:
# it does not cancel BlueZ's Connect, so a slow profile setup may still
# complete after it, and the next attempt may get InProgress.
DIRECT_CONNECT_TIMEOUT = 15.0
REOPEN_DELAY = 5.0
# Consecutive failures when reopening (bus or unexpected): 5, 10, 20, 40, 60, 60... s
UNEXPECTED_DELAY_MAX = 60.0
# a session that lasted this long counts as successful and resets the backoff
HEALTHY_SESSION_S = 60.0
CARD_WAIT_S = 10
# Errors meaning "the bus connection is gone": close, wait, reopen.
BUS_ERRORS = (BusClosed, OSError, EOFError, RouterClosed)
DEVICE_KEYS = ("autoconnect", "on_resume", "periodic", "interval_min", "profile",
               "pairing_only")
_IDLE = Plan(False, frozenset(), None, None)


def unexpected_delays(n: int) -> list[float]:
    """The first n backoff delays for unexpected errors."""
    out, d = [], REOPEN_DELAY
    for _ in range(n):
        out.append(d)
        d = min(d * 2, UNEXPECTED_DELAY_MAX)
    return out


class _Recover(Exception):
    """Internal: bus error coming from a call that is not connect()."""


class Controller:
    def __init__(self, bus, audio, settings_path: str,
                 emit: Callable[[dict], Awaitable[None]],
                 clock: Callable[[], float] = time.monotonic, sleep=asyncio.sleep):
        self._bus = bus
        self._audio = audio
        self._path = settings_path
        self._emit = emit
        self._clock = clock
        self._sleep = sleep
        self._settings = Settings()
        self._scheduler = Scheduler()
        self._powered = False
        self._devices: dict[str, BtDevice] = {}
        self._connected: set[str] = set()
        self._active_profile: dict[str, str | None] = {}
        self._game = False  # game running (value from the frontend)
        # what the scheduler sees: game running AND at least one BT input connected
        self._game_blocking = False
        self._discovering = False
        self._attempting = False  # a direct connect attempt is in progress
        self._plan: Plan = _IDLE
        self._pending: str | None = None  # mac seen, waiting for the loop to call connect()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._bg: set[asyncio.Task] = set()
        self._last_state: dict | None = None
        self._seeded = False
        self._subscribed = asyncio.Event()
        self._session_started_at: float | None = None  # a snapshot has been taken after subscribing
        # triggers requested before the 1st snapshot: (trigger, when)
        self._deferred: list[tuple[str, float]] = []
        # triggers requested while the adapter is off: (trigger, when)
        self._unpowered: list[tuple[str, float]] = []
        self._snap_needed = asyncio.Event()
        # bumped on every event-driven change that a snapshot in progress may not see
        self._gen = 0
        self._logged_burst: tuple[float, frozenset[str]] | None = None

    # --- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        # Subscription and snapshot run in the supervisor session (subscribe
        # first, then snapshot); the startup window opens after the first
        # snapshot.
        self._settings = load_settings(self._path)
        self._open_window("startup")
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        task, self._task = self._task, None
        tasks = [t for t in [task, *self._bg] if t is not None]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(BaseException):
                await t
        self._bg.clear()
        if self._discovering:
            self._discovering = False
            try:
                await self._bus.stop_discovery()
            except Exception as e:
                log.warning("stop_discovery on stop failed: %r", e)
        with contextlib.suppress(Exception):
            await self._bus.close()

    # --- frontend calls --------------------------------------------------

    async def frontend_loaded(self) -> None:
        self._open_window("startup")
        await self._emit_if_changed()

    async def scan_now(self) -> None:
        self._open_window("manual")
        await self._emit_if_changed()

    async def set_game_running(self, running: bool) -> None:
        self._game = bool(running)
        self._sync_game()
        self._changed()
        await self._emit_if_changed()

    async def set_device_option(self, mac: str, key: str, value: Any) -> None:
        mac = mac.upper()
        if key not in DEVICE_KEYS:
            raise ValueError(f"opcao desconhecida: {key}")
        if key == "interval_min":
            if isinstance(value, bool) or value not in INTERVAL_CHOICES_MIN:
                raise ValueError(f"invalid interval: {value!r}")
        elif key == "profile":
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError(f"invalid profile: {value!r}")
        elif not isinstance(value, bool):
            raise ValueError(f"{key} must be a boolean: {value!r}")
        cfg = self._settings.devices.get(mac)
        if cfg is None:
            cfg = self._settings.devices[mac] = default_cfg(self._is_audio(mac))
        was_periodic = cfg.periodic
        setattr(cfg, key, value)
        if key == "periodic" and value and not was_periodic:
            self._scheduler.periodic_enabled(mac, self._clock())
        self._save()
        self._changed()
        if key == "profile" and value is not None and mac in self._connected \
                and self._is_audio(mac):
            self._spawn(self._apply_profile(mac, value))
        await self._emit_if_changed()

    async def set_window_s(self, seconds: int) -> None:
        if isinstance(seconds, bool) or seconds not in WINDOW_CHOICES_S:
            raise ValueError(f"invalid window: {seconds!r}")
        self._settings.window_s = seconds
        self._save()
        self._changed()
        await self._emit_if_changed()

    async def get_state(self) -> dict:
        return self._state()

    # --- state ----------------------------------------------------------------

    def _is_audio(self, mac: str) -> bool:
        d = self._devices.get(mac)
        return d is not None and is_audio(d.uuids)

    def _cfg(self, mac: str) -> DeviceCfg:
        return self._settings.cfg_for(mac, self._is_audio(mac))

    def _listed(self) -> dict[str, BtDevice]:
        # paired devices, minus input-only ones (they reconnect to the host by themselves)
        return {m: d for m, d in self._devices.items() if not is_input_only(d.uuids)}

    def _sched_devices(self) -> dict[str, DeviceCfg]:
        # only the listed paired devices enter the scheduler; settings of input-only
        # devices are kept as they are, but they are never a target
        return {m: self._cfg(m) for m in self._listed()}

    def _sync_game(self) -> None:
        """A running game only blocks searching while a BT input device is connected.

        Only the switch to True closes windows/bursts (in the scheduler); the
        switch back to False reopens nothing, it just lets triggers count again.
        """
        blocking = self._game and any(
            is_input(self._devices[m].uuids) for m in self._connected if m in self._devices)
        if blocking != self._game_blocking:
            self._game_blocking = blocking
            self._scheduler.set_game_running(blocking)

    def _state(self) -> dict:
        ends = self._plan.window_ends_at
        devices = []
        for mac, d in self._listed().items():
            devices.append({
                "mac": mac,
                "name": d.name,
                "audio": is_audio(d.uuids),
                "connected": mac in self._connected,
                "cfg": dict(vars(self._cfg(mac))),
                "profiles": [{"name": n, "description": desc}
                             for n, desc in self._settings.known_profiles.get(mac, [])],
                "active_profile": self._active_profile.get(mac),
            })
        devices.sort(key=lambda x: (not x["connected"], x["name"].casefold(), x["mac"]))
        return {
            "powered": self._powered,
            "scanning": self._discovering or self._attempting,
            "window_ends_in": (max(0, math.ceil(ends - self._clock()))
                               if ends is not None else None),
            "game_running": self._game,
            "game_blocking": self._game_blocking,
            "window_s": self._settings.window_s,
            "devices": devices,
        }

    async def _emit_if_changed(self) -> None:
        st = self._state()
        if st == self._last_state:
            return
        self._last_state = st
        try:
            await self._emit(st)
        except Exception:
            log.exception("emit failed")

    def _save(self) -> None:
        try:
            save_settings(self._path, self._settings)
        except OSError as e:
            log.warning("could not save settings: %s", e)

    # --- plan -----------------------------------------------------------------

    def _replan(self) -> None:
        if not self._powered:
            self._plan = _IDLE
            return
        self._plan = self._scheduler.plan(self._clock(), self._sched_devices(), self._connected)
        burst = self._scheduler.last_burst
        if burst is not None and burst != self._logged_burst:
            self._logged_burst = burst
            log.info("periodic burst (%.0f s) for %s",
                     self._scheduler.periodic_burst, ", ".join(sorted(burst[1])))

    def _changed(self) -> None:
        self._replan()
        self._wake.set()

    def _open_window(self, trigger: str, requested_at: float | None = None) -> None:
        now = self._clock()
        if requested_at is None:
            requested_at = now
        if not self._seeded:
            if all(t != trigger for t, _ in self._deferred):
                self._deferred.append((trigger, requested_at))
            return
        if self._powered:
            if self._scheduler.open_window(trigger, now, self._settings.window_s,
                                           self._sched_devices()):
                effect = self._scheduler.last_window_effect
                if effect == "new":
                    log.info("window %s opened (%d s)", trigger, self._settings.window_s)
                elif effect == "extended":
                    log.info("window %s extended (%d s)", trigger, self._settings.window_s)
        else:
            # adapter off: remember it, open when it powers on (if still in time);
            # the latest request of each trigger is the one that ends last
            self._unpowered = [(t, a) for t, a in self._unpowered if t != trigger]
            self._unpowered.append((trigger, requested_at))
        self._changed()

    def _open_unpowered_triggers(self) -> None:
        pending, self._unpowered = self._unpowered, []
        now = self._clock()
        for trigger, at in pending:
            left = at + self._settings.window_s - now
            if left > 0 and self._scheduler.open_window(trigger, now, left,
                                                        self._sched_devices()):
                log.info("window %s opened on adapter power-on (%.0f s)", trigger, left)

    def _request_snapshot(self) -> None:
        self._snap_needed.set()

    async def _snapshots(self) -> None:
        # one snapshot at a time; requests arriving meanwhile coalesce into one
        while True:
            await self._snap_needed.wait()
            self._snap_needed.clear()
            try:
                await self._snapshot(discard_stale=True)
            except BusClosed:
                raise
            except BluezError as e:
                raise _Recover() from e
            await self._emit_if_changed()

    async def _snapshot(self, discard_stale: bool = False) -> None:
        gen = self._gen
        powered, devices = await self._bus.snapshot()
        if self._gen != gen:
            # an event arrived during the read: the result may predate it; read
            # again (and in the worker do not apply the stale result)
            self._request_snapshot()
            if discard_stale:
                return
        was_powered = self._powered
        self._powered = bool(powered)
        self._devices = {d.mac.upper(): d for d in devices if d.paired}
        self._connected = {m for m, d in self._devices.items() if d.connected}
        for m in list(self._active_profile):
            if m not in self._connected:
                del self._active_profile[m]
        if was_powered and not self._powered:
            self._power_lost()
        self._sync_game()
        if self._powered and not was_powered:
            self._open_unpowered_triggers()
        for m in self._connected:
            if m not in self._active_profile and self._is_audio(m):
                self._active_profile[m] = None
                self._spawn(self._refresh_card(m))
        self._changed()

    def _power_lost(self) -> None:
        # stop everything: windows, bursts and attempts start over
        self._scheduler = Scheduler()
        self._scheduler.set_game_running(self._game_blocking)
        self._pending = None
        self._discovering = False  # a powered-off adapter is no longer discovering

    # --- supervisor and session -----------------------------------------------------

    async def _run(self) -> None:
        delay: float | None = None  # None = first attempt, no wait
        unexpected = REOPEN_DELAY
        bus_backoff = REOPEN_DELAY
        last_logged: tuple[str, float] | None = None
        while True:
            if delay is not None:
                await self._sleep(delay)
            self._session_started_at = None
            try:
                await self._bus.open()
                await self._session()
            except asyncio.CancelledError:
                raise
            except (_Recover, *BUS_ERRORS, BluezError) as e:
                cause = e.__cause__ if isinstance(e, _Recover) else e
                if self._session_healthy():
                    bus_backoff = REOPEN_DELAY
                    last_logged = None
                delay = bus_backoff
                bus_backoff = min(bus_backoff * 2, UNEXPECTED_DELAY_MAX)
                # the same repeated failure (e.g. bluetoothd stopped) is logged
                # only once per backoff step
                key = (repr(cause), delay)
                if key != last_logged:
                    last_logged = key
                    log.warning("bus error (%r), reopening in %.0f s", cause, delay)
                else:
                    log.debug("bus error (%r), reopening in %.0f s", cause, delay)
            except Exception:
                if self._session_healthy():
                    unexpected = REOPEN_DELAY
                delay = unexpected
                unexpected = min(unexpected * 2, UNEXPECTED_DELAY_MAX)
                log.exception("unexpected controller error, reopening the bus in %.0f s",
                              delay)
            else:  # _session never returns normally
                delay = REOPEN_DELAY
            if self._session_healthy():
                unexpected = REOPEN_DELAY
                bus_backoff = REOPEN_DELAY
                last_logged = None
            self._discovering = False
            self._pending = None
            with contextlib.suppress(Exception):
                await self._bus.close()
            with contextlib.suppress(Exception):
                await self._emit_if_changed()

    def _session_healthy(self) -> bool:
        t = self._session_started_at
        return t is not None and self._clock() - t >= HEALTHY_SESSION_S

    async def _session(self) -> None:
        # 1) subscribe, 2) snapshot, 3) only then the loop (discovery/connect).
        # This way nothing that changes after the snapshot goes unsignalled.
        self._subscribed = asyncio.Event()
        self._snap_needed = asyncio.Event()
        tasks = [asyncio.create_task(self._read_events())]
        try:
            sub = asyncio.ensure_future(self._subscribed.wait())
            try:
                await asyncio.wait([tasks[0], sub], return_when=asyncio.FIRST_COMPLETED)
            finally:
                sub.cancel()
            if tasks[0].done():
                tasks[0].result()
                raise BusClosed("event stream ended before subscribing")
            try:
                await self._snapshot()
            except BusClosed:
                raise
            except BluezError as e:
                raise _Recover() from e
            if not self._seeded:
                self._seeded = True
                deferred, self._deferred = self._deferred, []
                for trigger, at in deferred:
                    self._open_window(trigger, at)
            self._session_started_at = self._clock()
            await self._emit_if_changed()
            tasks.append(asyncio.create_task(self._snapshots()))
            tasks.append(asyncio.create_task(self._loop()))
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                t.result()  # propagate the exception
            raise BusClosed("event stream ended")
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(BaseException):
                    await t

    async def _read_events(self) -> None:
        async with contextlib.aclosing(self._bus.events()) as it:
            async for ev in it:
                await self._handle(ev)

    async def _handle(self, ev) -> None:
        if isinstance(ev, Subscribed):
            self._subscribed.set()
            return
        if isinstance(ev, Seen):
            mac = ev.mac.upper()
            if (self._pending is None and self._discovering and self._plan.discover
                    and self._scheduler.may_connect(mac)):
                log.info("seen %s (RSSI %s), connecting", mac, ev.rssi)
                self._pending = mac
                self._wake.set()
            return
        if isinstance(ev, ConnectedChanged):
            mac = ev.mac.upper()
            if mac not in self._devices:
                return
            self._gen += 1
            if ev.connected:
                self._connected.add(mac)
                if self._is_audio(mac):
                    self._active_profile[mac] = None
                    self._spawn(self._on_audio_connected(mac))
            else:
                self._connected.discard(mac)
                self._active_profile.pop(mac, None)
            self._sync_game()
            self._changed()
        elif isinstance(ev, PoweredChanged):
            self._gen += 1
            if not ev.powered and self._powered:
                # stop right away, without waiting for the snapshot
                self._powered = False
                self._power_lost()
                self._changed()
            self._request_snapshot()
        elif isinstance(ev, DevicesChanged):
            self._request_snapshot()
        elif isinstance(ev, (DeviceRemoved, DeviceUpdated)):
            if ev.mac.upper() in self._devices:
                self._request_snapshot()
        elif isinstance(ev, Resumed):
            self._open_window("resume")
        await self._emit_if_changed()

    async def _loop(self) -> None:
        while True:
            self._wake.clear()
            self._replan()
            if self._pending is not None:
                mac, self._pending = self._pending, None
                await self._set_discovery(False)
                await self._connect(mac)
                continue
            if self._powered and self._plan.direct_due:
                mac = self._scheduler.direct_order(self._plan.direct_due)[0]
                if mac not in self._connected:
                    await self._set_discovery(False)
                    await self._try_direct(mac)
                    continue
            await self._set_discovery(self._powered and self._plan.discover)
            await self._emit_if_changed()
            await self._wait(self._plan.wake_at)

    async def _set_discovery(self, want: bool) -> None:
        if want == self._discovering:
            return
        try:
            if want:
                await self._bus.start_discovery()
            else:
                await self._bus.stop_discovery()
        except BusClosed:
            raise
        except BluezError as e:
            raise _Recover() from e
        self._discovering = want
        log.info("discovery %s", "started" if want else "stopped")
        await self._emit_if_changed()

    async def _connect(self, mac: str) -> None:
        try:
            await self._bus.connect(mac, timeout=CONNECT_TIMEOUT)
        except BusClosed:
            raise
        except BluezError as e:
            log.warning("connect %s failed: %s", mac, e)
            return
        log.info("connected %s", mac)
        self._mark_connected(mac)

    def _mark_connected(self, mac: str) -> None:
        """A connect call of ours succeeded (or found the device connected)."""
        self._gen += 1
        self._connected.add(mac)
        self._sync_game()

    async def _try_direct(self, mac: str) -> None:
        self._scheduler.attempted(mac, self._clock())
        log.info("trying %s (direct)", mac)
        self._attempting = True
        await self._emit_if_changed()
        try:
            await self._bus.connect(mac, timeout=DIRECT_CONNECT_TIMEOUT)
        except BusClosed:
            raise
        except BluezError as e:
            if mac in self._connected or "AlreadyConnected" in str(e):
                # it connected on its own (or via another path) meanwhile
                log.info("%s connected meanwhile", mac)
                if mac not in self._connected:
                    self._mark_connected(mac)
            elif "InProgress" in str(e):
                # a previous Connect (or the device itself) is still at it
                log.debug("connect to %s already in progress", mac)
            else:
                # the device is off, out of range or connected elsewhere:
                # expected. A ConnectedChanged already handled counts as
                # "connected meanwhile" above (checked right before logging);
                # one still on its way cannot be seen here.
                log.info("connect to %s failed: %s", mac, e)
            return
        finally:
            self._attempting = False
        log.info("connected %s", mac)
        self._mark_connected(mac)

    async def _wait(self, wake_at: float | None) -> None:
        waker = asyncio.ensure_future(self._wake.wait())
        tasks = {waker}
        if wake_at is not None:
            tasks.add(asyncio.ensure_future(self._sleep(max(0.0, wake_at - self._clock()))))
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(BaseException):
                    await t

    # --- profiles ----------------------------------------------------------------

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg_done)

    def _bg_done(self, t: asyncio.Task) -> None:
        self._bg.discard(t)
        if not t.cancelled() and t.exception() is not None:
            log.error("profile task failed", exc_info=t.exception())

    async def _on_audio_connected(self, mac: str) -> None:
        profile = self._cfg(mac).profile
        if profile:
            await self._apply_profile(mac, profile)
        else:
            await self._refresh_card(mac)

    async def _apply_profile(self, mac: str, profile: str) -> None:
        ok = await self._audio.apply_when_ready(mac, profile)
        if not ok:
            log.warning("profile %s not applied on %s", profile, mac)
        await self._refresh_card(mac)

    async def _refresh_card(self, mac: str, wait_s: int = CARD_WAIT_S) -> None:
        # right after connecting the card may not exist yet: wait up to ~10 s
        for i in range(wait_s + 1):
            if mac not in self._connected:
                return
            info = await self._audio.card(mac)
            if info is not None:
                break
            if i < wait_s:
                await self._sleep(1.0)
        else:
            return
        if mac not in self._connected:
            return
        self._active_profile[mac] = info.active or None
        profiles = [(p.name, p.description) for p in info.profiles]
        if profiles and self._settings.known_profiles.get(mac) != profiles:
            self._settings.known_profiles[mac] = profiles
            self._save()
        await self._emit_if_changed()
