from btac.scheduler import Plan, Scheduler
from btac.settings import DeviceCfg

A, B, C = "00:11:22:33:44:55", "00:11:22:33:44:66", "00:11:22:33:44:77"


def devs():
    # discovery-based targets (pairing_only): the original behaviour
    return {A: DeviceCfg(autoconnect=True, on_resume=True, pairing_only=True),
            B: DeviceCfg(autoconnect=True, pairing_only=True)}


def ddevs():
    # direct targets (the default)
    return {A: DeviceCfg(autoconnect=True, on_resume=True), B: DeviceCfg(autoconnect=True)}


def test_no_targets_no_window():
    s = Scheduler()
    s.open_window("startup", 0, 120, {A: DeviceCfg()})
    assert s.plan(0, {A: DeviceCfg()}, set()) == Plan(False, frozenset(), None, None)


def test_startup_duty_cycle():
    s = Scheduler()
    d = devs()
    s.open_window("startup", 0, 120, d)
    assert s.plan(0, d, set()).discover and s.plan(0, d, set()).targets == {A, B}
    assert s.plan(5, d, set()).wake_at == 10
    assert not s.plan(12, d, set()).discover
    assert s.plan(21, d, set()).discover
    assert s.plan(120, d, set()).targets == frozenset()


def test_resume_only_on_resume_devices():
    s = Scheduler()
    d = devs()
    s.open_window("resume", 0, 120, d)
    assert s.plan(0, d, set()).targets == {A}


def test_ends_early_when_all_connected():
    s = Scheduler()
    d = devs()
    s.open_window("startup", 0, 120, d)
    p = s.plan(3, d, {A, B})
    assert not p.discover and p.window_ends_at is None


def test_merge_keeps_start_extends_end():
    s = Scheduler()
    d = devs()
    s.open_window("startup", 0, 120, d)
    s.open_window("resume", 50, 120, d)
    assert s.plan(50, d, set()).window_ends_at == 170
    assert not s.plan(55, d, set()).discover  # on/off phase counts from 0


def test_manual_merge_restarts_phase_keeps_later_end():
    s = Scheduler()
    d = devs()
    s.open_window("startup", 0, 300, d)
    s.open_window("manual", 15, 120, d)  # pressed during the off phase
    p = s.plan(15, d, set())
    assert p.discover and p.window_ends_at == 300
    assert s.plan(24, d, set()).discover and not s.plan(26, d, set()).discover


def test_merge_resets_attempts_of_newly_added_target():
    s = Scheduler()
    d = devs()
    s.open_window("startup", 0, 120, d)
    s.plan(0, d, set())
    assert [s.may_connect(B) for _ in range(3)] == [True, True, True]
    s.plan(130, d, set())  # window ended
    s.open_window("resume", 200, 120, d)  # only A (on_resume)
    s.open_window("startup", 210, 120, d)  # B joins by merge
    assert B in s.plan(210, d, set()).targets
    assert s.may_connect(B)


def test_manual_during_window_resets_attempts():
    s = Scheduler()
    d = devs()
    s.open_window("startup", 0, 120, d)
    s.plan(0, d, set())
    assert [s.may_connect(A) for _ in range(4)] == [True, True, True, False]
    s.open_window("manual", 30, 120, d)
    assert A in s.plan(30, d, set()).targets
    assert s.may_connect(A)


def test_exhausted_targets_do_not_keep_discovery():
    s = Scheduler()
    d = devs()
    s.open_window("startup", 0, 120, d)
    s.plan(0, d, set())
    for _ in range(3):
        assert s.may_connect(A)
    p = s.plan(1, d, set())
    assert p.targets == {B} and p.discover
    for _ in range(3):
        assert s.may_connect(B)
    p = s.plan(2, d, set())
    assert p.targets == frozenset() and not p.discover and p.window_ends_at is None


def test_exhausted_burst_target_ends_burst():
    s, d = _periodic_burst()
    for _ in range(3):
        assert s.may_connect(A)
    p = s.plan(301, d, set())
    assert not p.discover and p.targets == frozenset()


def test_attempts_limit_per_window():
    s = Scheduler()
    d = devs()
    s.open_window("startup", 0, 120, d)
    s.plan(0, d, set())
    assert [s.may_connect(A) for _ in range(4)] == [True, True, True, False]
    s.plan(130, d, set())
    s.open_window("manual", 130, 120, d)
    s.plan(130, d, set())
    assert s.may_connect(A)


def test_may_connect_rejects_non_target():
    s = Scheduler()
    assert not s.may_connect(A)


def test_game_closes_window_and_blocks_auto_triggers():
    s = Scheduler()
    d = devs()
    s.open_window("startup", 0, 120, d)
    s.set_game_running(True)
    assert not s.plan(1, d, set()).discover
    s.open_window("resume", 2, 120, d)
    assert not s.plan(2, d, set()).discover
    s.open_window("manual", 3, 120, d)
    assert s.plan(3, d, set()).discover


def test_periodic_burst_all_due_together():
    d = devs()
    d[A].periodic = True
    d[A].interval_min = 5
    d[B].periodic = True
    d[B].interval_min = 2
    s = Scheduler()
    s.plan(0, d, set())
    assert s.plan(119, d, set()).wake_at == 120
    p = s.plan(120, d, set())
    assert p.discover and p.targets == {B}
    assert s.plan(131, d, set()).discover and not s.plan(132.5, d, set()).discover
    # B was due again at 240 and there was no plan() meanwhile: at 300 both are due
    assert s.plan(300, d, set()).targets == {A, B}


def test_periodic_suppressed_in_game_then_fires():
    d = devs()
    d[A].periodic = True
    s = Scheduler()
    s.plan(0, d, set())
    s.set_game_running(True)
    assert not s.plan(400, d, set()).discover
    s.set_game_running(False)
    assert s.plan(401, d, set()).targets == {A}


def test_periodic_skips_connected():
    d = devs()
    d[A].periodic = True
    s = Scheduler()
    s.plan(0, d, set())
    assert not s.plan(300, d, {A}).discover


def test_window_drops_removed_device():
    s = Scheduler()
    d = devs()
    s.open_window("startup", 0, 120, d)
    del d[B]
    p = s.plan(30, d, {A})
    assert not p.discover and p.targets == frozenset() and p.window_ends_at is None
    assert not s.may_connect(B)


def test_window_drops_autoconnect_off():
    s = Scheduler()
    d = devs()
    s.open_window("startup", 0, 120, d)
    d[B].autoconnect = False
    p = s.plan(41, d, {A})
    assert not p.discover and p.targets == frozenset()
    assert not s.may_connect(B)


def test_resume_window_drops_on_resume_off():
    s = Scheduler()
    d = devs()
    s.open_window("resume", 0, 120, d)
    d[A].on_resume = False
    assert s.plan(1, d, set()).targets == frozenset()


def _periodic_burst():
    d = devs()
    d[A].periodic = True
    s = Scheduler()
    s.plan(0, d, set())
    assert s.plan(300, d, set()).targets == {A}
    return s, d


def test_burst_drops_removed_device():
    s, d = _periodic_burst()
    del d[A]
    p = s.plan(301, d, set())
    assert not p.discover and p.targets == frozenset()
    assert not s.may_connect(A)


def test_burst_drops_periodic_off():
    s, d = _periodic_burst()
    d[A].periodic = False
    p = s.plan(301, d, set())
    assert not p.discover and p.targets == frozenset()
    assert not s.may_connect(A)


def test_interval_change_reschedules_due():
    # regression: the due time kept the old interval (setdefault)
    s = Scheduler()
    d = {A: DeviceCfg(autoconnect=True, pairing_only=True, periodic=True, interval_min=5)}
    assert s.plan(0, d, set()).wake_at == 300
    d = {A: DeviceCfg(autoconnect=True, pairing_only=True, periodic=True, interval_min=2)}
    p = s.plan(60, d, set())
    assert not p.discover and p.wake_at == 120
    assert s.plan(120, d, set()).discover
    # shortening to an interval that is already due fires right away
    s2 = Scheduler()
    d5 = {A: DeviceCfg(autoconnect=True, pairing_only=True, periodic=True, interval_min=5)}
    s2.plan(0, d5, set())
    assert s2.plan(150, d, set()).discover


def test_interval_longer_postpones_due():
    s = Scheduler()
    d2 = {A: DeviceCfg(autoconnect=True, pairing_only=True, periodic=True, interval_min=2)}
    s.plan(0, d2, set())
    d10 = {A: DeviceCfg(autoconnect=True, pairing_only=True, periodic=True, interval_min=10)}
    p = s.plan(60, d10, set())
    assert not p.discover and p.wake_at == 600


# --- periodic switched on: immediate burst ---


def test_periodic_enabled_disconnected_bursts_now_then_every_interval():
    d = devs()
    s = Scheduler()
    s.plan(0, d, set())  # periodic still off
    d[A].periodic = True
    s.periodic_enabled(A, 50)
    p = s.plan(50, d, set())
    assert p.discover and p.targets == {A}
    assert not s.plan(63, d, set()).discover
    assert s.plan(50 + 300, d, set()).targets == {A}


def test_periodic_enabled_connected_only_starts_countdown():
    d = devs()
    s = Scheduler()
    s.plan(0, d, {A})
    d[A].periodic = True
    s.periodic_enabled(A, 50)
    assert not s.plan(50, d, {A}).discover
    # switched off: the count starts at switch-off, no immediate burst
    assert not s.plan(100, d, set()).discover
    assert s.plan(100 + 300, d, set()).targets == {A}


def test_periodic_disconnect_and_first_plan_do_not_burst():
    d = devs()
    d[A].periodic = True
    s = Scheduler()
    assert not s.plan(0, d, set()).discover  # first plan (startup)
    s2 = Scheduler()
    s2.plan(0, d, {A})
    assert not s2.plan(40, d, set()).discover  # disconnected


def test_periodic_enabled_respects_game_block():
    d = devs()
    s = Scheduler()
    s.plan(0, d, set())
    s.set_game_running(True)
    d[A].periodic = True
    s.periodic_enabled(A, 10)
    assert not s.plan(10, d, set()).discover
    s.set_game_running(False)
    assert s.plan(20, d, set()).targets == {A}


# --- direct connect (default): page by address, no discovery ---


def test_direct_window_attempts_without_discovery():
    s = Scheduler()
    d = ddevs()
    assert s.open_window("startup", 0, 120, d)
    p = s.plan(0, d, set())
    assert not p.discover and p.direct_due == {A, B} and p.window_ends_at == 120
    s.attempted(A, 0)
    assert s.plan(0, d, set()).direct_due == {B}
    s.attempted(B, 1)
    p = s.plan(1, d, set())
    assert not p.discover and p.direct_due == frozenset() and p.wake_at == 20
    assert s.plan(20, d, set()).direct_due == {A}
    assert s.plan(21, d, set()).direct_due == {A, B}  # one cycle after its last attempt


def test_direct_attempt_repeats_every_cycle_until_window_end():
    s = Scheduler()
    d = {A: DeviceCfg(autoconnect=True)}
    s.open_window("startup", 0, 120, d)
    for k in range(6):  # 0, 20, ... 100: failures never exhaust a direct target
        t = 20 * k
        assert s.plan(t, d, set()).direct_due == {A}, t
        s.attempted(A, t)
        p = s.plan(t + 5, d, set())
        assert p.direct_due == frozenset() and p.wake_at == t + 20
    p = s.plan(120, d, set())
    assert p.direct_due == frozenset() and p.window_ends_at is None and p.wake_at is None


def test_direct_late_attempt_keeps_one_cycle_spacing():
    # the loop was busy (another attempt): the target is attempted late in the
    # cycle, and its next attempt is one full cycle later
    s = Scheduler()
    d = ddevs()
    s.open_window("startup", 0, 120, d)
    s.attempted(A, 0)
    assert s.plan(15, d, set()).direct_due == {B}
    s.attempted(B, 15)
    p = s.plan(16, d, set())
    assert p.direct_due == frozenset() and p.wake_at == 20
    assert s.plan(20, d, set()).direct_due == {A}
    s.attempted(A, 20)
    p = s.plan(21, d, set())
    assert p.direct_due == frozenset() and p.wake_at == 35
    assert s.plan(35, d, set()).direct_due == {B}


def test_direct_order_least_recently_tried_first():
    s = Scheduler()
    d = ddevs()
    s.open_window("startup", 0, 120, d)
    assert s.direct_order({A, B}) == [A, B]
    s.attempted(A, 0)
    assert s.direct_order({A, B}) == [B, A]


def test_direct_connected_not_due_and_window_ends():
    s = Scheduler()
    d = ddevs()
    s.open_window("startup", 0, 120, d)
    assert s.plan(0, d, {A}).direct_due == {B}
    p = s.plan(1, d, {A, B})
    assert p.direct_due == frozenset() and p.window_ends_at is None


def test_direct_target_never_connects_from_seen():
    s = Scheduler()
    d = ddevs()
    s.open_window("startup", 0, 120, d)
    s.plan(0, d, set())
    assert not s.may_connect(A)


def test_direct_manual_restarts_cycle_keeps_spacing():
    s = Scheduler()
    d = ddevs()
    s.open_window("startup", 0, 120, d)
    s.attempted(A, 0)
    assert s.plan(5, d, set()).direct_due == {B}
    s.open_window("manual", 5, 120, d)
    p = s.plan(5, d, set())
    # B (never tried) right away, A one cycle after its last attempt
    assert p.direct_due == {B} and p.window_ends_at == 125
    s.attempted(B, 5)
    assert s.plan(6, d, set()).wake_at == 20
    assert s.plan(20, d, set()).direct_due == {A}


def test_direct_periodic_single_attempt_when_due():
    d = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=5)}
    s = Scheduler()
    p = s.plan(0, d, set())
    assert p.direct_due == frozenset() and p.wake_at == 300
    p = s.plan(300, d, set())
    assert not p.discover and p.direct_due == {A} and p.window_ends_at is None
    s.attempted(A, 300)
    p = s.plan(301, d, set())
    assert p.direct_due == frozenset() and not p.discover and p.wake_at == 600
    assert s.plan(600, d, set()).direct_due == {A}


def test_direct_periodic_pending_dropped_when_connected():
    d = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=5)}
    s = Scheduler()
    s.plan(0, d, set())
    assert s.plan(300, d, set()).direct_due == {A}
    assert s.plan(301, d, {A}).direct_due == frozenset()
    assert s.plan(302, d, set()).direct_due == frozenset()  # next one after the interval


def test_direct_periodic_enabled_attempts_immediately():
    d = ddevs()
    s = Scheduler()
    s.plan(0, d, set())
    d[A].periodic = True
    s.periodic_enabled(A, 50)
    p = s.plan(50, d, set())
    assert p.direct_due == {A} and not p.discover
    s.attempted(A, 50)
    assert s.plan(51, d, set()).direct_due == frozenset()
    assert s.plan(350, d, set()).direct_due == {A}


def test_direct_blocked_by_game_but_manual_works():
    d = ddevs()
    d[A].periodic = True
    s = Scheduler()
    s.plan(0, d, set())
    s.open_window("startup", 0, 120, d)
    s.set_game_running(True)
    assert s.plan(1, d, set()).direct_due == frozenset()
    assert not s.open_window("resume", 2, 120, d)
    assert s.plan(400, d, set()).direct_due == frozenset()  # periodic suppressed
    assert s.open_window("manual", 401, 120, d)
    assert s.plan(401, d, set()).direct_due == {A, B}


def test_direct_periodic_pending_dropped_when_game_starts():
    d = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=5)}
    s = Scheduler()
    s.plan(0, d, set())
    assert s.plan(300, d, set()).direct_due == {A}
    s.set_game_running(True)
    assert s.plan(301, d, set()).direct_due == frozenset()


def test_mixed_direct_and_pairing_only():
    d = {A: DeviceCfg(autoconnect=True),
         B: DeviceCfg(autoconnect=True, pairing_only=True)}
    s = Scheduler()
    s.open_window("startup", 0, 120, d)
    p = s.plan(0, d, set())
    # on phase: discovery for B, the direct attempt on A waits for the off phase
    assert p.discover and p.direct_due == frozenset() and p.targets == {A, B}
    assert p.wake_at == 10
    assert not s.may_connect(A)
    p = s.plan(10, d, set())
    assert not p.discover and p.direct_due == {A}
    s.attempted(A, 10)
    p = s.plan(16, d, set())  # the attempt took 6 s
    assert p.direct_due == frozenset() and p.wake_at == 20
    p = s.plan(20, d, set())
    assert p.discover and p.direct_due == frozenset() and p.wake_at == 30
    assert s.plan(30, d, set()).direct_due == {A}
    s.attempted(A, 30)
    for _ in range(3):
        assert s.may_connect(B)
    p = s.plan(31, d, set())
    # B used up its attempts: discovery stops, A is no longer held for the
    # off phase, only by its spacing from the last attempt
    assert not p.discover and p.direct_due == frozenset() and p.window_ends_at == 120
    assert p.wake_at == 50  # one cycle after its last attempt (30)
    assert s.plan(50, d, set()).direct_due == {A}


def test_direct_late_attempt_with_pairing_only_waits_for_off_phase():
    d = {A: DeviceCfg(autoconnect=True), C: DeviceCfg(autoconnect=True),
         B: DeviceCfg(autoconnect=True, pairing_only=True)}
    s = Scheduler()
    s.open_window("startup", 0, 120, d)
    assert s.plan(10, d, set()).direct_due == {A, C}
    s.attempted(A, 10)
    # A's attempt timed out at 25 (on phase of cycle 1): C waits for 30
    p = s.plan(25, d, set())
    assert p.discover and p.direct_due == frozenset() and p.wake_at == 30
    assert s.plan(30, d, set()).direct_due == {A, C}


def test_only_direct_targets_never_discover():
    s = Scheduler()
    d = ddevs()
    s.open_window("startup", 0, 120, d)
    for t in range(0, 120, 3):
        assert not s.plan(t, d, set()).discover


def test_direct_periodic_waits_for_pairing_only_burst():
    # a running discovery burst holds a due direct attempt until it ends
    d = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=2),
         B: DeviceCfg(autoconnect=True, pairing_only=True, periodic=True, interval_min=2)}
    s = Scheduler()
    s.plan(0, d, set())
    p = s.plan(120, d, set())
    assert p.discover and p.targets == {A, B} and p.direct_due == frozenset()
    assert p.wake_at == 132
    p = s.plan(132, d, set())
    assert not p.discover and p.direct_due == {A}
    s.attempted(A, 133)
    assert s.plan(134, d, set()).direct_due == frozenset()


def test_direct_periodic_not_held_without_burst():
    d = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=5),
         B: DeviceCfg(autoconnect=True, pairing_only=True, periodic=True, interval_min=2)}
    s = Scheduler()
    s.plan(0, d, set())
    assert s.plan(120, d, set()).discover
    assert s.plan(240, d, set()).discover
    assert not s.plan(252, d, set()).discover  # B's second burst is over
    p = s.plan(300, d, set())
    assert p.direct_due == {A} and not p.discover


# --- mixed mode: direct attempts only in the off-phase slack, one per off phase ---


def mixed():
    return {A: DeviceCfg(autoconnect=True), C: DeviceCfg(autoconnect=True),
            B: DeviceCfg(autoconnect=True, pairing_only=True)}


def test_mixed_one_direct_attempt_per_off_phase_round_robin():
    d = mixed()
    s = Scheduler()
    s.open_window("startup", 0, 120, d)
    tried = []
    for k in range(6):
        off = 20 * k + 10
        p = s.plan(off, d, set())
        assert not p.discover and p.direct_due, k
        mac = s.direct_order(p.direct_due)[0]
        s.attempted(mac, off)
        tried.append(mac)
        # a fast failure: the other due target still waits for the next off phase
        p = s.plan(off + 1, d, set())
        assert p.direct_due == frozenset() and p.wake_at == off + 10, k
    assert tried == [A, C, A, C, A, C]


def test_mixed_direct_attempt_not_started_after_off_phase_slack():
    d = mixed()
    s = Scheduler()
    s.open_window("startup", 0, 120, d)
    assert s.plan(11.9, d, set()).direct_due == {A, C}
    # the loop was busy until 12.5: too late in the off phase, wait for the next one
    p = s.plan(12.5, d, set())
    assert p.direct_due == frozenset() and not p.discover and p.wake_at == 20
    p = s.plan(20, d, set())
    assert p.discover and p.direct_due == frozenset() and p.wake_at == 30
    assert s.plan(30, d, set()).direct_due == {A, C}


def test_mixed_spacing_pushes_attempt_to_a_later_off_phase():
    d = mixed()
    s = Scheduler()
    s.open_window("startup", 0, 120, d)
    s.attempted(A, 11.5)  # late, but inside the slack
    # next off phase starts at 30, A is allowed again only at 31.5 (in the slack)
    assert s.plan(30, d, set()).direct_due == {C}
    assert s.plan(31.5, d, set()).direct_due == {A, C}
    s.attempted(C, 31.5)
    assert s.plan(32, d, set()).direct_due == frozenset()


def test_mixed_periodic_direct_waits_for_off_phase():
    # window opened at 55 for pairing_only B; periodic direct C becomes due at 60
    d = {B: DeviceCfg(autoconnect=True, on_resume=True, pairing_only=True),
         C: DeviceCfg(autoconnect=True, on_resume=False, periodic=True, interval_min=1)}
    s = Scheduler()
    s.plan(0, d, set())
    assert s.open_window("startup", 55, 120, d)
    p = s.plan(55, d, set())
    assert p.discover and p.direct_due == frozenset()
    p = s.plan(60, d, set())
    assert p.discover and p.direct_due == frozenset() and p.wake_at == 65
    p = s.plan(65, d, set())
    assert not p.discover and p.direct_due == {C}
    s.attempted(C, 65)
    assert s.plan(66, d, set()).direct_due == frozenset()


def test_periodic_direct_keeps_spacing_from_window_attempt():
    # A is a window target and periodic: tried at 45, periodic due at 60 in the
    # on phase 55-65 and only 15 s later; it waits for the off phase at 65
    d = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=1),
         B: DeviceCfg(autoconnect=True, pairing_only=True)}
    s = Scheduler()
    s.plan(0, d, set())
    s.attempted(A, 45)
    s.open_window("startup", 55, 120, d)
    p = s.plan(60, d, set())
    assert p.discover and p.direct_due == frozenset() and p.wake_at == 65
    assert s.plan(65, d, set()).direct_due == {A}


def test_periodic_direct_spacing_past_slack_waits_next_off_phase():
    d = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=1),
         B: DeviceCfg(autoconnect=True, pairing_only=True)}
    s = Scheduler()
    s.plan(0, d, set())
    s.attempted(A, 50)
    s.open_window("startup", 55, 120, d)
    p = s.plan(65, d, set())  # A allowed only at 70, after the slack (65-67)
    assert p.direct_due == frozenset() and p.wake_at == 75
    assert s.plan(85, d, set()).direct_due == {A}


def test_periodic_direct_only_keeps_spacing():
    # no pairing_only targets: a periodic attempt still waits 20 s after the
    # last attempt on the device
    d = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=1)}
    s = Scheduler()
    s.plan(0, d, set())
    s.attempted(A, 50)
    p = s.plan(60, d, set())
    assert p.direct_due == frozenset() and p.wake_at == 70
    assert s.plan(70, d, set()).direct_due == {A}


# --- resume settle delay ---


def test_resume_waits_settle_before_direct_attempt():
    s = Scheduler()
    d = ddevs()
    assert s.open_window("resume", 100, 120, d)
    p = s.plan(100, d, set())
    assert p.direct_due == frozenset() and not p.discover and p.wake_at == 103
    assert s.plan(102.9, d, set()).direct_due == frozenset()
    assert s.plan(103, d, set()).direct_due == {A}


def test_resume_waits_settle_before_discovery():
    s = Scheduler()
    d = devs()
    s.open_window("resume", 100, 120, d)
    p = s.plan(100, d, set())
    assert not p.discover and p.wake_at == 103
    assert not s.plan(102, d, set()).discover
    assert s.plan(103, d, set()).discover


def test_resume_window_keeps_full_length_after_settle():
    s = Scheduler()
    d = ddevs()
    s.open_window("resume", 100, 120, d)
    assert s.plan(103, d, set()).window_ends_at == 223


def test_startup_and_manual_not_delayed():
    s = Scheduler()
    d = ddevs()
    s.open_window("startup", 100, 120, d)
    assert s.plan(100, d, set()).direct_due == {A, B}
    s = Scheduler()
    s.open_window("manual", 100, 120, d)
    assert s.plan(100, d, set()).direct_due == {A, B}


def test_resume_during_running_startup_window_does_not_pause_it():
    s = Scheduler()
    d = ddevs()
    s.open_window("startup", 0, 120, d)
    s.attempted(A, 0)
    s.attempted(B, 1)
    s.open_window("resume", 20, 120, d)
    assert s.plan(20, d, set()).direct_due == {A}


def test_startup_or_manual_during_pending_resume_window_starts_now():
    s = Scheduler()
    d = ddevs()
    s.open_window("resume", 100, 120, d)
    s.open_window("startup", 101, 120, d)
    assert s.plan(101, d, set()).direct_due == {A, B}
