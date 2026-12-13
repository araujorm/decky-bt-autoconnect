import asyncio

import pytest
from jeepney import DBusAddress, HeaderFields, new_signal

from btac.bluez import (
    LOCAL_RULES,
    BluezBus,
    BluezError,
    BusClosed,
    BtDevice,
    ConnectedChanged,
    DeviceRemoved,
    DevicesChanged,
    DeviceUpdated,
    PoweredChanged,
    Resumed,
    Seen,
    Subscribed,
    event_from_signal,
    parse_objects,
)

MAC = "00:11:22:33:44:55"
DEV = "/org/bluez/hci0/dev_00_11_22_33_44_55"
A2DP = "0000110b-0000-1000-8000-00805f9b34fb"


def signal(path, iface, member, sig, body, sender=":1.5"):
    msg = new_signal(DBusAddress(path, interface=iface), member, sig, body)
    msg.header.fields[HeaderFields.sender] = sender
    return msg


def props_changed(path, iface, changed, invalidated=(), sender=":1.5"):
    return signal(path, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                  "sa{sv}as", (iface, changed, list(invalidated)), sender)


def test_rssi_signal_from_unique_name_is_seen():
    msg = props_changed(DEV, "org.bluez.Device1", {"RSSI": ("n", -59)})
    assert event_from_signal(msg) == [Seen(MAC, -59)]
    rules = [r for r in LOCAL_RULES if r.header_fields.get("member") == "PropertiesChanged"]
    assert rules and any(r.matches(msg) for r in rules)
    assert all("sender" not in r.header_fields for r in LOCAL_RULES)


def test_rssi_invalidated_is_not_seen():
    msg = props_changed(DEV, "org.bluez.Device1", {}, invalidated=["RSSI", "TxPower"])
    assert event_from_signal(msg) == []


def test_connected_changed():
    msg = props_changed(DEV, "org.bluez.Device1", {"Connected": ("b", True)})
    assert event_from_signal(msg) == [ConnectedChanged(MAC, True)]


def test_powered():
    msg = props_changed("/org/bluez/hci0", "org.bluez.Adapter1", {"Powered": ("b", False)})
    assert event_from_signal(msg) == [PoweredChanged(False)]


def iface_added(props):
    return signal("/", "org.freedesktop.DBus.ObjectManager", "InterfacesAdded", "oa{sa{sv}}",
                  (DEV, {"org.bluez.Device1": props}))


def test_interfaces_added_unpaired_with_rssi_is_only_seen():
    msg = iface_added({"Address": ("s", MAC), "RSSI": ("n", -60)})
    assert event_from_signal(msg) == [Seen(MAC, -60)]
    msg = iface_added({"Address": ("s", MAC), "Paired": ("b", False)})
    assert event_from_signal(msg) == []


def test_interfaces_added_paired_is_devices_changed():
    msg = iface_added({"Address": ("s", MAC), "Paired": ("b", True), "RSSI": ("n", -61)})
    assert event_from_signal(msg) == [Seen(MAC, -61), DevicesChanged()]


def test_interfaces_removed_names_the_device():
    msg = signal("/", "org.freedesktop.DBus.ObjectManager", "InterfacesRemoved", "oas",
                 (DEV, ["org.bluez.Device1"]))
    assert event_from_signal(msg) == [DeviceRemoved(MAC)]


def test_paired_change_is_devices_changed():
    msg = props_changed(DEV, "org.bluez.Device1", {"Paired": ("b", True)})
    assert event_from_signal(msg) == [DevicesChanged()]


def test_alias_name_uuids_change_is_device_updated():
    for key, sig, v in (("Alias", "s", "X"), ("Name", "s", "X"), ("UUIDs", "as", [A2DP])):
        msg = props_changed(DEV, "org.bluez.Device1", {key: (sig, v)})
        assert event_from_signal(msg) == [DeviceUpdated(MAC)]


def test_prepare_for_sleep_false_is_resume():
    mk = lambda v: signal("/org/freedesktop/login1", "org.freedesktop.login1.Manager",
                          "PrepareForSleep", "b", (v,))
    assert event_from_signal(mk(False)) == [Resumed()]
    assert event_from_signal(mk(True)) == []


def objs(with_paired_on_hci1=True):
    return {
        "/org/bluez/hci0": {"org.bluez.Adapter1": {"Powered": ("b", True)}},
        "/org/bluez/hci1": {"org.bluez.Adapter1": {"Powered": ("b", False)}},
        "/org/bluez/hci1/dev_00_11_22_33_44_55": {"org.bluez.Device1": {
            "Address": ("s", MAC), "Alias": ("s", "Headset"), "Paired": ("b", True),
            "Connected": ("b", False), "UUIDs": ("as", [A2DP])}},
        "/org/bluez/hci1/dev_11_22_33_44_55_66": {"org.bluez.Device1": {
            "Paired": ("b", False)}},
    }


def test_parse_objects_picks_adapter_with_paired():
    path, powered, devices = parse_objects(objs())
    assert path == "/org/bluez/hci1" and powered is False
    assert devices == [BtDevice(MAC, "Headset", (A2DP,), False, True)]


def test_parse_objects_lowest_path_without_paired():
    o = objs()
    del o["/org/bluez/hci1/dev_00_11_22_33_44_55"]
    assert parse_objects(o)[0] == "/org/bluez/hci0"


def test_parse_objects_no_adapter():
    assert parse_objects({}) == (None, False, [])


def test_parse_objects_mac_from_path_and_name_fallback():
    o = {"/org/bluez/hci0": {"org.bluez.Adapter1": {"Powered": ("b", True)}},
         "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF": {"org.bluez.Device1": {"Paired": ("b", True)}}}
    _, _, devs = parse_objects(o)
    assert devs[0].mac == "AA:BB:CC:DD:EE:FF"


class FakeRouter:
    def __init__(self, replies):
        self.replies = replies
        self.sent = []

    async def send_and_get_reply(self, msg):
        self.sent.append(msg)
        r = self.replies.pop(0)
        if isinstance(r, BaseException):
            raise r
        if r == "hang":
            await asyncio.sleep(10)
        return r


async def test_connect_timeout_is_bluezerror():
    bus = BluezBus()
    bus._router = FakeRouter(["hang"])
    bus._device_paths[MAC] = DEV
    with pytest.raises(BluezError):
        await bus.connect(MAC, timeout=0.05)


def _reply(body):
    class R:
        pass
    r = R()
    r.body = body
    return r


async def test_bluez_calls_never_auto_start_bluetoothd(monkeypatch):
    from jeepney.low_level import MessageFlag
    import btac.bluez as bz
    monkeypatch.setattr(bz, "unwrap_msg", lambda r: r.body)
    objects = {"/org/bluez/hci0": {"org.bluez.Adapter1": {"Powered": ("b", True)}},
               DEV: {"org.bluez.Device1": {"Address": ("s", MAC), "Paired": ("b", True)}}}
    bus = BluezBus()
    bus._router = FakeRouter([_reply((objects,)), _reply(()), _reply(()), _reply(())])
    await bus.snapshot()
    await bus.start_discovery()
    await bus.stop_discovery()
    await bus.connect(MAC)
    assert [m.header.fields[HeaderFields.member] for m in bus._router.sent] == [
        "GetManagedObjects", "StartDiscovery", "StopDiscovery", "Connect"]
    for m in bus._router.sent:
        assert m.header.flags & MessageFlag.no_auto_start


class FakeEventsRouter:
    def __init__(self, rcv):
        self.queues = []
        self._rcv_task = rcv

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        # like the real DBusRouter: re-raise the receiver's failure
        if self._rcv_task.done() and not self._rcv_task.cancelled():
            self._rcv_task.result()
        return False

    conn = None

    def filter(self, rule, *, queue=None, bufsize=1):
        import contextlib

        @contextlib.contextmanager
        def cm():
            self.queues.append(queue)
            yield queue
        return cm()


def fake_bus(router):
    class B(BluezBus):
        _open_router = staticmethod(lambda: router)

        @staticmethod
        async def _add_matches(r):
            pass

        @staticmethod
        def _receiver_task(r):
            return r._rcv_task
    return B()


async def test_events_burst_without_awaits_is_not_dropped():
    router = FakeEventsRouter(asyncio.get_running_loop().create_future())
    gen = fake_bus(router).events()
    assert await gen.__anext__() == Subscribed()
    assert router.queues
    task = asyncio.ensure_future(gen.__anext__())
    await asyncio.sleep(0)
    q = router.queues[0]
    assert all(x is q for x in router.queues)
    for rssi in (-50, -51, -52, -53):
        q.put_nowait(props_changed(DEV, "org.bluez.Device1", {"RSSI": ("n", rssi)}))
    got = [await task]
    for _ in range(3):
        got.append(await gen.__anext__())
    assert got == [Seen(MAC, r) for r in (-50, -51, -52, -53)]
    await gen.aclose()


async def test_events_raises_when_receiver_ends():
    rcv = asyncio.get_running_loop().create_future()
    router = FakeEventsRouter(rcv)
    closed = []

    class Conn:
        async def close(self):
            closed.append(True)

    router.conn = Conn()
    gen = fake_bus(router).events()
    assert await gen.__anext__() == Subscribed()
    task = asyncio.ensure_future(gen.__anext__())
    await asyncio.sleep(0)
    rcv.set_exception(EOFError())
    with pytest.raises(BusClosed):
        await task
    assert closed == [True]


async def test_events_subscribed_only_after_matches_and_filters():
    order = []
    router = FakeEventsRouter(asyncio.get_running_loop().create_future())
    orig_filter = router.filter

    def filt(rule, *, queue=None, bufsize=1):
        order.append("filter")
        return orig_filter(rule, queue=queue, bufsize=bufsize)
    router.filter = filt

    class B(BluezBus):
        _open_router = staticmethod(lambda: router)

        @staticmethod
        async def _add_matches(r):
            order.append("match")

        @staticmethod
        def _receiver_task(r):
            return r._rcv_task

    gen = B().events()
    assert await asyncio.wait_for(gen.__anext__(), 1) == Subscribed()
    assert order[0] == "match" and order.count("filter") == len(LOCAL_RULES)
    await gen.aclose()
