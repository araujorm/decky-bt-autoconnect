from btac.scheduler import Plan, Scheduler
from btac.settings import DeviceCfg

A, B = "00:11:22:33:44:55", "00:11:22:33:44:66"


def devs():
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
    d = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=5)}
    assert s.plan(0, d, set()).wake_at == 300
    d = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=2)}
    p = s.plan(60, d, set())
    assert not p.discover and p.wake_at == 120
    assert s.plan(120, d, set()).discover
    # shortening to an interval that is already due fires right away
    s2 = Scheduler()
    d5 = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=5)}
    s2.plan(0, d5, set())
    assert s2.plan(150, d, set()).discover


def test_interval_longer_postpones_due():
    s = Scheduler()
    d2 = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=2)}
    s.plan(0, d2, set())
    d10 = {A: DeviceCfg(autoconnect=True, periodic=True, interval_min=10)}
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
