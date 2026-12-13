"""Persistent plugin settings (per device plus the global window)."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field, fields
from typing import Iterable

log = logging.getLogger("btac")

AUDIO_UUIDS = frozenset({
    "0000110b-0000-1000-8000-00805f9b34fb",
    "0000111e-0000-1000-8000-00805f9b34fb",
    "00001108-0000-1000-8000-00805f9b34fb",
})
# Classic HID (e.g. a gamepad) and HOGP/BLE (e.g. a keyboard)
INPUT_UUIDS = frozenset({
    "00001124-0000-1000-8000-00805f9b34fb",
    "00001812-0000-1000-8000-00805f9b34fb",
})
INTERVAL_CHOICES_MIN = (1, 2, 5, 10, 15)
WINDOW_CHOICES_S = (60, 120, 300)
DEFAULT_INTERVAL_MIN = 1
DEFAULT_WINDOW_S = 120


def is_audio(uuids: Iterable[str]) -> bool:
    return any(u.lower() in AUDIO_UUIDS for u in uuids)


def is_input(uuids: Iterable[str]) -> bool:
    return any(u.lower() in INPUT_UUIDS for u in uuids)


def is_input_only(uuids: Iterable[str]) -> bool:
    """Input device without audio: it reconnects to the host by itself, so it stays out of the panel and of autoconnect."""
    uuids = list(uuids)
    return is_input(uuids) and not is_audio(uuids)


@dataclass
class DeviceCfg:
    autoconnect: bool = False
    on_resume: bool = False
    periodic: bool = False
    interval_min: int = DEFAULT_INTERVAL_MIN
    profile: str | None = None
    # True: only connect after seeing the device in the plugin's own discovery
    # (i.e. in pairing mode). False (default): page the device directly by address.
    pairing_only: bool = False


def default_cfg(audio: bool) -> DeviceCfg:
    return DeviceCfg(on_resume=audio)


@dataclass
class Settings:
    window_s: int = DEFAULT_WINDOW_S
    devices: dict[str, DeviceCfg] = field(default_factory=dict)
    known_profiles: dict[str, list[tuple[str, str]]] = field(default_factory=dict)

    def cfg_for(self, mac: str, audio: bool) -> DeviceCfg:
        return self.devices.get(mac.upper()) or default_cfg(audio)


def _device_from_dict(d: dict) -> DeviceCfg:
    names = {f.name for f in fields(DeviceCfg)}
    cfg = DeviceCfg(**{k: v for k, v in d.items() if k in names})
    if cfg.interval_min not in INTERVAL_CHOICES_MIN:
        cfg.interval_min = DEFAULT_INTERVAL_MIN
    if not isinstance(cfg.pairing_only, bool):
        cfg.pairing_only = False
    return cfg


def load_settings(path: str) -> Settings:
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("root is not an object")
        window = raw.get("window_s", DEFAULT_WINDOW_S)
        if window not in WINDOW_CHOICES_S:
            window = DEFAULT_WINDOW_S
        devices = {str(m).upper(): _device_from_dict(d)
                   for m, d in (raw.get("devices") or {}).items()}
        profiles = {str(m).upper(): [(str(p[0]), str(p[1])) for p in lst]
                    for m, lst in (raw.get("known_profiles") or {}).items()}
        return Settings(window_s=window, devices=devices, known_profiles=profiles)
    except FileNotFoundError:
        return Settings()
    except Exception as e:  # invalid JSON or unexpected structure
        log.warning("corrupt settings (%s), moving to .bad", e)
        try:
            os.replace(path, path + ".bad")
        except OSError:
            pass
        return Settings()


def save_settings(path: str, s: Settings) -> None:
    data = {
        "window_s": s.window_s,
        "devices": {m: vars(c) for m, c in s.devices.items()},
        "known_profiles": {m: [list(p) for p in lst]
                           for m, lst in s.known_profiles.items()},
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
