import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "py_modules"))

import decky  # noqa: E402
from btac.audio import PactlAudio  # noqa: E402
from btac.bluez import BluezBus  # noqa: E402
from btac.controller import Controller  # noqa: E402


class _DeckyLogHandler(logging.Handler):
    """Re-emits btac log records into decky.logger."""

    def emit(self, record):
        try:
            decky.logger.log(record.levelno, record.getMessage(), exc_info=record.exc_info)
        except Exception:
            pass


def _forward_logging():
    log = logging.getLogger("btac")
    log.setLevel(logging.INFO)
    if not any(isinstance(h, _DeckyLogHandler) for h in log.handlers):
        log.addHandler(_DeckyLogHandler())
    log.propagate = False


def _dump_tasks():
    """Debug aid: on SIGUSR1, log every asyncio task and where it is waiting."""
    import asyncio
    import io
    import time

    loop = asyncio.get_running_loop()
    lines = [f"task dump: loop.time={loop.time():.1f} monotonic={time.monotonic():.1f} "
             f"timers={len(getattr(loop, '_scheduled', []))}"]
    for h in sorted(getattr(loop, "_scheduled", []), key=lambda h: h.when()):
        lines.append(f"timer in {h.when() - loop.time():.1f}s cancelled={h.cancelled()} {h!r}"[:300])
    for t in asyncio.all_tasks(loop):
        buf = io.StringIO()
        t.print_stack(limit=20, file=buf)
        # print_stack only shows the outermost frame of a suspended coroutine:
        # follow the await chain by hand
        chain, c = [], t.get_coro()
        while c is not None and len(chain) < 30:
            f = getattr(c, "cr_frame", None) or getattr(c, "ag_frame", None) or getattr(c, "gi_frame", None)
            if f is not None:
                chain.append(f"{f.f_code.co_filename.rsplit('/', 1)[-1]}:{f.f_lineno} {f.f_code.co_name}")
            c = getattr(c, "cr_await", None) or getattr(c, "ag_await", None) or getattr(c, "gi_yieldfrom", None)
        lines.append(f"--- {t.get_name()} done={t.done()} awaits: {' > '.join(chain)}\n{buf.getvalue().rstrip()}")
    decky.logger.warning("\n".join(lines))


def _install_debug_signal():
    import asyncio
    import signal

    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, _dump_tasks)
    except (NotImplementedError, RuntimeError, ValueError) as e:
        decky.logger.info("SIGUSR1 task dump unavailable: %s", e)


class Plugin:
    controller = None

    async def _main(self):
        _forward_logging()
        _install_debug_signal()
        os.makedirs(decky.DECKY_PLUGIN_SETTINGS_DIR, exist_ok=True)

        async def emit(state):
            await decky.emit("bt_state", state)

        self.controller = Controller(
            BluezBus(),
            PactlAudio(),
            os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "settings.json"),
            emit=emit,
        )
        await self.controller.start()
        decky.logger.info("BT Autoconnect loaded")

    async def _unload(self):
        if self.controller is not None:
            await self.controller.stop()
        decky.logger.info("BT Autoconnect unloaded")

    async def _uninstall(self):
        decky.logger.info("BT Autoconnect uninstalled")

    def _ctl(self, name):
        if self.controller is None:
            decky.logger.warning("%s ignored: backend not running", name)
        return self.controller

    async def get_state(self):
        if self.controller is None:
            return {"error": "backend_not_running"}
        return await self.controller.get_state()

    async def set_device_option(self, mac, key, value):
        c = self._ctl("set_device_option")
        if c is None:
            return False
        try:
            await c.set_device_option(mac, key, value)
            return True
        except ValueError as e:
            decky.logger.warning("set_device_option rejected: %s", e)
            return False

    async def scan_now(self):
        c = self._ctl("scan_now")
        if c is not None:
            await c.scan_now()

    async def set_window_s(self, seconds):
        c = self._ctl("set_window_s")
        if c is None:
            return False
        try:
            await c.set_window_s(seconds)
            return True
        except ValueError as e:
            decky.logger.warning("set_window_s rejected: %s", e)
            return False

    async def frontend_loaded(self):
        c = self._ctl("frontend_loaded")
        if c is not None:
            await c.frontend_loaded()

    async def set_game_running(self, running):
        c = self._ctl("set_game_running")
        if c is not None:
            await c.set_game_running(running)
