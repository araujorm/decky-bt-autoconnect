"""BlueZ over D-Bus via jeepney: snapshot, discovery, connect and signal events."""
import asyncio
import contextlib
import re
from dataclasses import dataclass
from typing import AsyncIterator

from jeepney import DBusAddress, HeaderFields as _F, MatchRule, message_bus, new_method_call
from jeepney.io.asyncio import Proxy, RouterClosed, open_dbus_router
from jeepney.low_level import MessageFlag
from jeepney.wrappers import DBusErrorResponse, unwrap_msg

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"
PROPS_IFACE = "org.freedesktop.DBus.Properties"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"
LOGIN1 = "org.freedesktop.login1"
LOGIN1_MANAGER = "org.freedesktop.login1.Manager"

_DEV_PATH = re.compile(r"/dev_([0-9A-Fa-f]{2}(?:_[0-9A-Fa-f]{2}){5})$")


class BluezError(Exception):
    pass


class BusClosed(BluezError):
    """The system bus connection ended; the caller should reopen."""


@dataclass(frozen=True)
class BtDevice:
    mac: str
    name: str
    uuids: tuple[str, ...]
    connected: bool
    paired: bool


@dataclass(frozen=True)
class Seen:
    mac: str
    rssi: int


@dataclass(frozen=True)
class ConnectedChanged:
    mac: str
    connected: bool


@dataclass(frozen=True)
class PoweredChanged:
    powered: bool


@dataclass(frozen=True)
class Resumed:
    pass


@dataclass(frozen=True)
class DevicesChanged:
    pass


@dataclass(frozen=True)
class DeviceRemoved:
    """A device object went away. The controller re-reads only if it was paired."""
    mac: str


@dataclass(frozen=True)
class DeviceUpdated:
    """Alias/Name/UUIDs of a device changed. Matters only for paired devices."""
    mac: str


@dataclass(frozen=True)
class Subscribed:
    """First event of every events() stream: the bus match rules and the local
    filters are active, so anything that changes from here on is signalled.
    Take the state snapshot only after this."""


def _rules(with_sender: bool) -> list[MatchRule]:
    """The signal subscriptions. The bus match may name the sender, but the
    local filter must not: signals carry the sender's unique name (':1.5'),
    and jeepney compares header fields literally."""
    def sender(name):
        return {"sender": name} if with_sender else {}

    return [
        MatchRule(type="signal", interface=PROPS_IFACE, member="PropertiesChanged",
                  path_namespace="/org/bluez", **sender(BLUEZ)),
        MatchRule(type="signal", interface=OM_IFACE, member="InterfacesAdded",
                  **sender(BLUEZ)),
        MatchRule(type="signal", interface=OM_IFACE, member="InterfacesRemoved",
                  **sender(BLUEZ)),
        MatchRule(type="signal", interface=LOGIN1_MANAGER, member="PrepareForSleep",
                  **sender(LOGIN1)),
    ]


BUS_RULES = _rules(True)
LOCAL_RULES = _rules(False)


def _val(props: dict, key: str, default=None):
    v = props.get(key)
    if v is None:
        return default
    return v[1] if isinstance(v, tuple) else v


def _mac_of(path: str, props: dict | None = None) -> str | None:
    if props:
        addr = _val(props, "Address")
        if addr:
            return str(addr).upper()
    m = _DEV_PATH.search(path)
    return m.group(1).replace("_", ":").upper() if m else None


def parse_objects(objects: dict) -> tuple[str | None, bool, list[BtDevice]]:
    adapters = sorted(p for p, i in objects.items() if ADAPTER_IFACE in i)
    if not adapters:
        return None, False, []
    paired = {}
    for path, ifaces in objects.items():
        dev = ifaces.get(DEVICE_IFACE)
        if dev is None or not _val(dev, "Paired", False):
            continue
        paired[path] = dev
    owners = {p.rsplit("/", 1)[0] for p in paired}
    adapter = next((a for a in adapters if a in owners), adapters[0])
    powered = bool(_val(objects[adapter][ADAPTER_IFACE], "Powered", False))
    devices = []
    for path in sorted(paired):
        if path.rsplit("/", 1)[0] != adapter:
            continue
        dev = paired[path]
        mac = _mac_of(path, dev)
        if mac is None:
            continue
        devices.append(BtDevice(
            mac=mac,
            name=str(_val(dev, "Alias") or _val(dev, "Name") or mac),
            uuids=tuple(_val(dev, "UUIDs", []) or ()),
            connected=bool(_val(dev, "Connected", False)),
            paired=True,
        ))
    return adapter, powered, devices


def event_from_signal(msg) -> list:
    h = msg.header
    member = h.fields.get(_F.member)
    iface = h.fields.get(_F.interface)
    path = h.fields.get(_F.path, "")
    body = msg.body
    out: list = []
    if member == "PropertiesChanged" and iface == PROPS_IFACE:
        which, changed = body[0], body[1]
        if which == DEVICE_IFACE:
            mac = _mac_of(path)
            if mac is None:
                return out
            if "RSSI" in changed:
                out.append(Seen(mac, int(_val(changed, "RSSI"))))
            if "Connected" in changed:
                out.append(ConnectedChanged(mac, bool(_val(changed, "Connected"))))
            if "Paired" in changed:
                out.append(DevicesChanged())
            elif any(k in changed for k in ("Alias", "Name", "UUIDs")):
                out.append(DeviceUpdated(mac))
        elif which == ADAPTER_IFACE and "Powered" in changed:
            out.append(PoweredChanged(bool(_val(changed, "Powered"))))
    elif member == "InterfacesAdded" and iface == OM_IFACE:
        obj, ifaces = body[0], body[1]
        dev = ifaces.get(DEVICE_IFACE)
        if dev is not None:
            mac = _mac_of(obj, dev)
            if mac and "RSSI" in dev:
                out.append(Seen(mac, int(_val(dev, "RSSI"))))
            # in a crowded place dozens of new devices show up: only the
            # paired ones change the plugin list
            if _val(dev, "Paired", False):
                out.append(DevicesChanged())
    elif member == "InterfacesRemoved" and iface == OM_IFACE:
        if DEVICE_IFACE in body[1]:
            mac = _mac_of(body[0])
            if mac is not None:
                out.append(DeviceRemoved(mac))
    elif member == "PrepareForSleep" and iface == LOGIN1_MANAGER:
        if body and body[0] is False:
            out.append(Resumed())
    return out


class BluezBus:
    def __init__(self):
        self._ctx = None
        self._router = None
        self._adapter: str | None = None
        self._device_paths: dict[str, str] = {}

    async def open(self) -> None:
        if self._router is not None:
            return
        ctx = open_dbus_router(bus="SYSTEM")
        self._router = await ctx.__aenter__()
        self._ctx = ctx

    async def close(self) -> None:
        ctx, self._ctx, self._router = self._ctx, None, None
        if ctx is not None:
            try:
                await ctx.__aexit__(None, None, None)
            except Exception:
                pass

    async def _call(self, addr: DBusAddress, method: str, sig=None, body=(), timeout=10.0):
        if self._router is None:
            raise BluezError("bus not open")
        msg = new_method_call(addr, method, sig, body)
        # never activate bluetoothd over D-Bus: if the user stopped it, it stays stopped
        msg.header.flags |= MessageFlag.no_auto_start
        try:
            reply = await asyncio.wait_for(self._router.send_and_get_reply(msg), timeout)
            return unwrap_msg(reply)
        except DBusErrorResponse as e:
            raise BluezError(f"{e.name}: {e.data}") from e
        except asyncio.TimeoutError as e:
            raise BluezError(f"{method} timed out after {timeout}s") from e
        except OSError as e:
            raise BluezError(str(e)) from e

    async def _objects(self) -> dict:
        addr = DBusAddress("/", bus_name=BLUEZ, interface=OM_IFACE)
        return (await self._call(addr, "GetManagedObjects"))[0]

    async def snapshot(self) -> tuple[bool, list[BtDevice]]:
        objects = await self._objects()
        adapter, powered, devices = parse_objects(objects)
        self._adapter = adapter
        self._device_paths = {}
        for path, ifaces in objects.items():
            dev = ifaces.get(DEVICE_IFACE)
            if dev is not None:
                mac = _mac_of(path, dev)
                if mac:
                    self._device_paths[mac] = path
        return powered, devices

    async def _adapter_addr(self) -> DBusAddress:
        if self._adapter is None:
            await self.snapshot()
        if self._adapter is None:
            raise BluezError("no BlueZ adapter")
        return DBusAddress(self._adapter, bus_name=BLUEZ, interface=ADAPTER_IFACE)

    async def start_discovery(self) -> None:
        await self._call(await self._adapter_addr(), "StartDiscovery")

    async def stop_discovery(self) -> None:
        try:
            await self._call(await self._adapter_addr(), "StopDiscovery")
        except BluezError as e:
            if "org.bluez.Error.Failed" in str(e) or "org.bluez.Error.NotReady" in str(e):
                return
            raise

    async def connect(self, mac: str, timeout: float = 30.0) -> None:
        mac = mac.upper()
        path = self._device_paths.get(mac)
        if path is None:
            await self.snapshot()
            path = self._device_paths.get(mac)
        if path is None:
            raise BluezError(f"unknown device {mac}")
        addr = DBusAddress(path, bus_name=BLUEZ, interface=DEVICE_IFACE)
        await self._call(addr, "Connect", timeout=timeout)

    _open_router = staticmethod(lambda: open_dbus_router(bus="SYSTEM"))

    @staticmethod
    async def _add_matches(router) -> None:
        proxy = Proxy(message_bus, router)
        for rule in BUS_RULES:
            await proxy.AddMatch(rule)

    @staticmethod
    def _receiver_task(router):
        # jeepney has no public way to learn that the connection died, and
        # nobody awaits its receiver task, so watch it ourselves.
        return router._rcv_task

    async def events(self) -> AsyncIterator:
        """Signal events, on a connection of its own.

        Yields Subscribed() first, once the subscription is active.
        Raises BluezError if the bus connection ends. Filters share one
        unbounded queue: jeepney's own default is a size-1 queue and drops
        signals that arrive in one read. The local rules are disjoint (one
        member each), so a message is never queued twice.
        """
        queue: asyncio.Queue = asyncio.Queue()
        ctx = self._open_router()
        router = await ctx.__aenter__()
        failure: BaseException | None = None
        try:
            try:
                await self._add_matches(router)
            except (EOFError, OSError, RouterClosed) as e:
                raise BusClosed(f"D-Bus connection ended: {e!r}") from e
            rcv = self._receiver_task(router)
            with contextlib.ExitStack() as stack:
                for rule in LOCAL_RULES:
                    stack.enter_context(router.filter(rule, queue=queue))
                yield Subscribed()
                while True:
                    getter = asyncio.ensure_future(queue.get())
                    try:
                        await asyncio.wait({getter, rcv}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        if not getter.done():
                            getter.cancel()
                    if getter.done() and not getter.cancelled():
                        for ev in event_from_signal(getter.result()):
                            yield ev
                    elif rcv.done():
                        exc = None if rcv.cancelled() else rcv.exception()
                        raise BusClosed(f"D-Bus connection ended: {exc!r}") from exc
        except BaseException as e:
            failure = e
            raise
        finally:
            # jeepney's router __aexit__ re-raises the receiver's error and then
            # skips closing the socket, so absorb it and close the connection.
            try:
                await ctx.__aexit__(*( (type(failure), failure, failure.__traceback__) if failure else (None, None, None)))
            except (EOFError, OSError, RouterClosed) as e:
                if failure is None:
                    raise BusClosed(f"D-Bus connection ended: {e!r}") from e
            finally:
                conn = getattr(ctx, "conn", None)
                if conn is not None:
                    with contextlib.suppress(Exception):
                        await conn.close()
