import importlib.util
import logging
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


class FakeController:
    instances = []

    def __init__(self, bus, audio, settings_path, emit):
        self.settings_path, self.emit, self.calls = settings_path, emit, []
        FakeController.instances.append(self)

    async def start(self): self.calls.append(("start",))
    async def stop(self): self.calls.append(("stop",))
    async def get_state(self): return {"ok": 1}
    async def scan_now(self): self.calls.append(("scan",))
    async def frontend_loaded(self): self.calls.append(("fl",))
    async def set_game_running(self, r): self.calls.append(("game", r))
    async def set_window_s(self, s):
        if s < 0:
            raise ValueError("bad")
        self.calls.append(("win", s))
    async def set_device_option(self, mac, key, value):
        if key == "bad":
            raise ValueError("bad")
        self.calls.append(("opt", mac, key, value))


@pytest.fixture
def main_mod(tmp_path, monkeypatch):
    events = []
    fake = types.ModuleType("decky")
    fake.logger = logging.getLogger("fake-decky")
    # Mirrors the attribute names of the real decky_loader.plugin.imports.decky.
    # Do NOT add DECKY_SETTINGS_DIR: it does not exist in the real module.
    fake.DECKY_PLUGIN_SETTINGS_DIR = str(tmp_path / "settings")
    fake.DECKY_PLUGIN_DIR = str(tmp_path / "plugin")
    fake.DECKY_PLUGIN_LOG_DIR = str(tmp_path / "logs")
    fake.DECKY_HOME = str(tmp_path / "homebrew")
    fake.DECKY_USER_HOME = str(tmp_path / "home")

    async def emit(name, *args):
        events.append((name, args))

    fake.emit = emit
    monkeypatch.setitem(sys.modules, "decky", fake)
    spec = importlib.util.spec_from_file_location("plugin_main", ROOT / "main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "Controller", FakeController)
    monkeypatch.setattr(mod, "BluezBus", lambda: object())
    monkeypatch.setattr(mod, "PactlAudio", lambda: object())
    FakeController.instances.clear()
    mod.events = events
    mod.tmp = tmp_path
    return mod


async def test_plugin_delegates(main_mod):
    p = main_mod.Plugin()
    await p._main()
    await p._main()
    assert len(logging.getLogger("btac").handlers) == 1
    c = FakeController.instances[-1]
    assert c.settings_path == str(main_mod.tmp / "settings" / "settings.json")
    assert c.calls == [("start",)]
    await c.emit({"x": 1})
    assert main_mod.events == [("bt_state", ({"x": 1},))]

    assert await p.get_state() == {"ok": 1}
    assert await p.set_device_option("m", "k", 1) is True
    assert await p.set_device_option("m", "bad", 1) is False
    assert await p.set_window_s(5) is True
    assert await p.set_window_s(-1) is False
    await p.scan_now()
    await p.frontend_loaded()
    await p.set_game_running(True)
    assert c.calls[1:] == [("opt", "m", "k", 1), ("win", 5), ("scan",), ("fl",), ("game", True)]
    await p._unload()
    assert c.calls[-1] == ("stop",)


async def test_callables_without_controller(main_mod):
    p = main_mod.Plugin()
    assert await p.get_state() == {"error": "backend_not_running"}
    assert await p.set_device_option("m", "k", 1) is False
    assert await p.set_window_s(5) is False
    assert await p.scan_now() is None
    assert await p.frontend_loaded() is None
    assert await p.set_game_running(True) is None
    await p._unload()
