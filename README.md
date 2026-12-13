# BT Autoconnect

A Decky Loader plugin that automatically connects already-paired Bluetooth devices: on Steam start, on resume from suspend, on demand, and optionally at a regular interval.

## Why

Headphones that are paired with several hosts usually only connect on their own to the one they were last used with. This plugin connects them to the Deck for you, so you do not have to open the Bluetooth menu and connect by hand.

By default the plugin connects directly: it asks BlueZ to connect to the device by its address, without running a discovery. A paired device does not need to be discoverable for that, it only needs to accept connections (page scan), which most headphones do whenever they are on. This is what makes multipoint headphones (two hosts at the same time) work, because they keep accepting connections from a second host but are only discoverable in pairing mode. If the device is off or out of range the attempt simply fails and is retried later.

Some headphones can only hold one connection: a direct connect would take them away from the phone or PC they are currently connected to. For those, turn on "Only when in pairing mode". The plugin then runs a discovery itself and only connects the device after it actually sees it, i.e. when you put it in pairing mode, so it never steals it from another host.

Upgrading from an earlier version: devices already marked for autoconnect now connect directly; for headphones that hold only one connection, turn on "Only when in pairing mode" to avoid taking them from another device.

## Features

- Per-device options: autoconnect, connect on resume, optional periodic search, and "Only when in pairing mode".
- A search window (60, 120 or 300 s) opens on Steam start, on resume from suspend, and on demand with "Search now". During the window each device is tried once every 20 s until it connects or the window ends (direct connect), or a discovery runs in 10 s on / 10 s off cycles (pairing mode only devices). When both kinds are searched for, a direct attempt only starts at the beginning of an off phase, one device per off phase (taking turns), so it does not take radio time from the discovery. After a resume the window waits 3 s before its first attempt or discovery, so the Bluetooth controller has time to come back.
- Optional periodic search per device, with a configurable interval (1 to 15 min): one direct connect attempt, or a short discovery for pairing mode only devices.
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
