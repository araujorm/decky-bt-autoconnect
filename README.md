# BT Autoconnect

A Decky Loader plugin that automatically connects already-paired Bluetooth devices when they show up in a discovery that the plugin runs itself.

## Why

Headphones that are paired with several hosts usually only connect to the one they were last used with. Putting them in pairing mode makes them visible to everyone, and this plugin grabs them as soon as it sees them, so you do not have to open the Bluetooth menu and connect by hand. Because the plugin only connects to devices it actually sees advertising, it does not steal a device that is currently connected to another host.

## Features

- Per-device options: autoconnect, connect on resume, optional periodic search.
- A search window (60, 120 or 300 s) opens on Steam start, on resume from suspend, and on demand with "Search now".
- Optional periodic search per device, with a configurable interval (1 to 15 min).
- Game-aware: while a game is running and a Bluetooth input device (gamepad, keyboard) is connected, automatic searching is paused. "Search now" still works.
- Audio devices: choose the profile / codec (any PipeWire card profile reported by pactl) that is applied after connecting.
- Input devices (gamepads, keyboards, mice) are hidden from the list: they reconnect to the host on their own.
- The UI is in English, with a Portuguese translation for Portuguese locales.

## Requirements

- Decky Loader 3.x
- BlueZ (bluetoothd)
- PipeWire with `pactl` available (only needed for the audio profile feature)

## Build

```
pnpm install
pnpm build
```

## Install

`scripts/deploy.sh` builds the plugin, copies it to the Decky plugins directory and restarts `plugin_loader` (which restarts the Steam UI, so it asks for confirmation first).

```
scripts/deploy.sh local          # this machine, ~/homebrew/plugins/bt-autoconnect (uses sudo)
scripts/deploy.sh user@host      # remote, over ssh (rsync), e.g. deck@steamdeck
```

For a remote target the default Decky home is `/home/deck/homebrew`; override it with `DECKY_HOME=/path/to/homebrew`. The ssh user must be root or have passwordless sudo on the target, because the plugins directory is root-owned and `plugin_loader` is restarted with systemctl.

## Tests

The backend tests need Python 3 with pytest and pytest-asyncio:

```
python -m venv .venv
.venv/bin/pip install pytest pytest-asyncio
.venv/bin/pytest -q
```

## Third-party software

`py_modules/jeepney` is a vendored copy of [jeepney](https://gitlab.com/takluyver/jeepney) 0.9.0 (pure-Python D-Bus client), distributed under the MIT license. Its license text is in `py_modules/jeepney-0.9.0.dist-info/licenses/LICENSE`.

## License

BSD 3-Clause, see `LICENSE`.
