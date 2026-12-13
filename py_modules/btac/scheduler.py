"""Pure logic for search windows, periodic bursts and attempts (no I/O, time comes via `now`).

Two kinds of target:
- direct (the default): the controller pages the device by address
  (Device1.Connect) without any discovery, one attempt at a time. Inside a
  window a device is due as soon as the window opens and then again one
  duty cycle (20 s) after its last attempt, until connected or the window
  ends; failures do not use up anything. A periodic "burst" of a direct
  target is one attempt, under the same rules (it also waits one cycle
  after the last attempt of any kind on the device).
  Mixed mode (a window is also searching for pairing_only targets): direct
  attempts (window or periodic) may only start in the first
  `direct_slack` seconds of the off phase, and at most one per off phase
  (the least recently tried device first); the others wait for a later off
  phase. A running periodic discovery burst holds all direct attempts until
  it ends. This way pages do not eat the radio time of discovery (the
  controller stops discovery during an attempt): only the tail of an attempt
  longer than the off phase reaches into the next on phase.
- pairing_only: the old behaviour. Discovery runs in the on-phase of the duty
  cycle (or during a periodic burst) and the device is connected only after
  it is seen, with at most `max_attempts` per window/burst.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from .settings import DeviceCfg

Trigger = Literal["startup", "resume", "manual"]

# After a resume the radio/controller is not ready at once (BlueZ itself waits
# ResumeDelay before reconnecting): a new resume window only starts working
# (first direct attempt / discovery) this long after it is opened.
RESUME_SETTLE_S = 3.0


@dataclass(frozen=True)
class Plan:
    discover: bool
    targets: frozenset[str]
    wake_at: float | None
    window_ends_at: float | None
    # direct targets for which a connect attempt is due now
    direct_due: frozenset[str] = frozenset()


class _Window:
    def __init__(self, start: float, end: float, targets: dict[str, bool]):
        self.start = start
        self.end = end
        # mac -> requires on_resume (criterion of the trigger that included it)
        self.targets = targets


def eligible_all(devices: dict[str, DeviceCfg]) -> list[str]:
    return [m for m, c in devices.items() if c.autoconnect and c.periodic]


def _scanned(devices: dict[str, DeviceCfg]) -> set[str]:
    """Targets that are only connected after being seen in discovery."""
    return {m for m, c in devices.items() if c.pairing_only}


class Scheduler:
    def __init__(self, burst_on: float = 10.0, burst_off: float = 10.0,
                 periodic_burst: float = 12.0, max_attempts: int = 3,
                 direct_slack: float = 2.0):
        self.burst_on = burst_on
        # mixed mode: a direct attempt may only start this long into the off phase
        self.direct_slack = direct_slack
        self.burst_off = burst_off
        self.periodic_burst = periodic_burst
        self.max_attempts = max_attempts
        self._window: _Window | None = None
        self._burst_end: float | None = None
        self._burst_targets: set[str] = set()
        # start of the periodic count (became eligible, or last burst); the
        # due time is computed from the current interval so that an interval
        # change takes effect immediately
        self._since: dict[str, float] = {}
        self._attempts: dict[str, int] = {}
        # pairing_only targets that a Seen may connect right now
        self._active: frozenset[str] = frozenset()
        # start of the last direct attempt per device
        self._last_try: dict[str, float] = {}
        # direct devices whose periodic attempt is due and not made yet
        self._periodic_direct: set[str] = set()
        self._game = False
        # last periodic discovery burst opened (start, targets), for the controller to log
        self.last_burst: tuple[float, frozenset[str]] | None = None
        # macs whose periodic option was just switched on (immediate burst if disconnected)
        self._flipped: set[str] = set()
        # effect of the last open_window: "new", "extended" or "merged" (end unchanged)
        self.last_window_effect: str = "new"

    def periodic_enabled(self, mac: str, now: float) -> None:
        """The device's periodic option went from off to on: if the device is not
        connected it is due at the next plan(); if it is, the count just starts."""
        self._flipped.add(mac)

    def open_window(self, trigger: Trigger, now: float, window_s: float,
                    devices: dict[str, DeviceCfg]) -> bool:
        """Open (or join) a window; returns False if nothing was opened."""
        if self._game and trigger != "manual":
            return False
        need_resume = trigger == "resume"
        targets = {m: need_resume for m, c in devices.items()
                   if c.autoconnect and (c.on_resume or not need_resume)}
        if not targets:
            return False
        w = self._window
        if w is not None and now >= w.end:
            w = self._window = None
        if w is not None:
            end = now + window_s
            for m, nr in targets.items():
                if m in w.targets:
                    w.targets[m] = w.targets[m] and nr
                else:
                    w.targets[m] = nr
                    self._attempts[m] = 0  # just joined: attempts for this window
            if not need_resume and w.start > now:
                w.start = now  # a startup/manual trigger must not wait for the settle
            if trigger == "manual":
                # "search now": restart the on/off phase and give 3 fresh attempts
                # (a direct target still keeps one cycle between its attempts)
                w.start = now
                for m in w.targets:
                    self._attempts[m] = 0
            self.last_window_effect = "extended" if end > w.end else "merged"
            w.end = max(w.end, end)
        else:
            self.last_window_effect = "new"
            start = now + RESUME_SETTLE_S if need_resume else now
            self._window = _Window(start, start + window_s, targets)
            for m in targets:
                self._attempts[m] = 0
        return True

    def set_game_running(self, running: bool) -> None:
        self._game = running
        if running:
            self._window = None
            self._burst_end = None
            self._burst_targets = set()
            self._periodic_direct = set()

    def attempted(self, mac: str, now: float) -> None:
        """The controller started a direct connect attempt on `mac`."""
        self._last_try[mac] = now
        self._periodic_direct.discard(mac)

    def direct_order(self, macs) -> list[str]:
        """Due direct targets, least recently tried first (so none is starved)."""
        return sorted(macs, key=lambda m: (self._last_try.get(m, -math.inf), m))

    def plan(self, now: float, devices: dict[str, DeviceCfg], connected: set[str]) -> Plan:
        # due times of the periodic devices
        eligible = {m: c for m, c in devices.items()
                    if c.autoconnect and c.periodic and m not in connected}
        for m in list(self._since):
            if m not in eligible:
                del self._since[m]
        for m in eligible:
            if m not in self._since:
                # periodic switched on while the device is disconnected: due now
                self._since[m] = (now - eligible[m].interval_min * 60
                                  if m in self._flipped else now)
        self._flipped.clear()
        due = {m: self._since[m] + c.interval_min * 60 for m, c in eligible.items()}

        # re-filter window/burst targets against the current configuration
        w = self._window
        if w is not None:
            w.targets = {m: nr for m, nr in w.targets.items()
                         if m in devices and devices[m].autoconnect
                         and (devices[m].on_resume or not nr)}
        scanned = _scanned(devices)
        self._burst_targets &= set(eligible_all(devices)) & scanned
        self._periodic_direct &= eligible.keys() - scanned

        # expire window / burst (targets that used up their attempts no longer count)
        done = connected | self._exhausted(scanned)
        if w is not None and (now >= w.end or not (w.targets.keys() - done)):
            self._window = w = None
        if self._burst_end is not None and (
                now >= self._burst_end or not (self._burst_targets - done)):
            self._burst_end = None
            self._burst_targets = set()

        if not self._game:
            due_now = {m for m, t in due.items() if now >= t}
            # periodic direct targets: one attempt each, gated like window
            # attempts below (spacing, off-phase slack, burst)
            for m in due_now - scanned:
                self._periodic_direct.add(m)
                self._since[m] = now
                due[m] = now + eligible[m].interval_min * 60
            # open a periodic discovery burst for the pairing_only ones
            due_now &= scanned
            if due_now and self._burst_end is None:
                self._burst_end = now + self.periodic_burst
                self._burst_targets = due_now
                self.last_burst = (now, frozenset(due_now))
                for m in due_now:
                    self._since[m] = now
                    due[m] = now + eligible[m].interval_min * 60
                    self._attempts[m] = 0
                done = connected | self._exhausted(scanned)

        targets: set[str] = set()
        scan: set[str] = set()
        direct_due: set[str] = set()
        discover = False
        wakes: list[float] = []
        window_ends_at = None
        scanning = False
        if w is not None and now < w.start:
            # resume window still settling: targets shown, nothing runs yet
            targets |= w.targets.keys() - done
            wakes += [w.start, w.end]
            window_ends_at = w.end
            w = None
        if w is not None:
            active = w.targets.keys() - done
            targets |= active
            cycle = self.burst_on + self.burst_off
            k = math.floor((now - w.start) / cycle)
            cycle_start = w.start + k * cycle
            if active & scanned:
                scanning = True
                scan |= active & scanned
                if now - cycle_start < self.burst_on:
                    discover = True
                    boundary = cycle_start + self.burst_on
                else:
                    boundary = cycle_start + cycle
                wakes.append(min(boundary, w.end))
            wakes.append(w.end)
            window_ends_at = w.end
        pending = self._periodic_direct - connected
        targets |= pending
        candidates = pending | (active - scanned if w is not None else set())
        for m in candidates:
            t = self._next_direct(w if scanning else None, m, now)
            if t <= now:
                direct_due.add(m)
            else:
                # a window-only target is not attempted after the window ends
                wakes.append(t if m in pending else min(t, w.end))
        if self._burst_end is not None:
            scan |= self._burst_targets - done
            targets |= self._burst_targets - done
            discover = True
            wakes.append(self._burst_end)
        if self._burst_end is not None:
            # a discovery burst is running: direct attempts wait for its end
            direct_due = set()
        if not self._game:
            wakes += [t for t in due.values() if t > now]

        self._active = frozenset(scan)
        return Plan(discover, frozenset(targets), min(wakes) if wakes else None,
                    window_ends_at, frozenset(direct_due))

    def _next_direct(self, w: _Window | None, mac: str, now: float) -> float:
        """Earliest time at which a direct attempt on `mac` may start.

        Always at least one cycle after the last attempt on the device. `w` is
        given only in mixed mode (the window is searching for pairing_only
        targets): then the attempt must also start within `direct_slack` of
        the start of an off phase, and only if no direct attempt started in
        that off phase yet.
        """
        cycle = self.burst_on + self.burst_off
        t = max(now, self._last_try.get(mac, -math.inf) + cycle)
        if w is None:
            return t
        latest = max(self._last_try.values(), default=-math.inf)
        off = w.start + math.floor((t - w.start) / cycle) * cycle + self.burst_on
        if t >= off + self.direct_slack:
            off += cycle  # missed this off phase's slack: the next one
        t = max(t, off)
        if latest >= off:
            t = off + cycle  # this off phase already had its attempt
        return t

    def _exhausted(self, scanned: set[str]) -> set[str]:
        # only pairing_only targets have an attempt cap
        return {m for m, n in self._attempts.items()
                if n >= self.max_attempts and m in scanned}

    def may_connect(self, mac: str) -> bool:
        if mac not in self._active:
            return False
        n = self._attempts.get(mac, 0)
        if n >= self.max_attempts:
            return False
        self._attempts[mac] = n + 1
        return True
