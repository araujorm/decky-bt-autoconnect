"""Bluetooth audio profiles via pactl."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass

log = logging.getLogger("btac")

CALL_TIMEOUT = 5.0


@dataclass(frozen=True)
class Profile:
    name: str
    description: str
    available: bool


@dataclass(frozen=True)
class CardInfo:
    active: str
    profiles: list[Profile]


def card_name(mac: str) -> str:
    return "bluez_card." + mac.replace(":", "_")


def parse_cards(json_text: str, mac: str) -> CardInfo | None:
    try:
        cards = json.loads(json_text)
    except (ValueError, TypeError):
        return None
    if not isinstance(cards, list):
        return None
    wanted = card_name(mac)
    for c in cards:
        if not isinstance(c, dict) or c.get("name") != wanted:
            continue
        profiles = []
        raw = c.get("profiles") or {}
        for name, p in raw.items():
            if name == "off":
                continue
            p = p if isinstance(p, dict) else {}
            profiles.append(
                Profile(name, str(p.get("description", name)), bool(p.get("available", True)))
            )
        return CardInfo(str(c.get("active_profile") or ""), profiles)
    return None


class PactlAudio:
    async def _run(self, *args: str) -> str | None:
        env = dict(os.environ)
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
        # Decky runs packaged with PyInstaller, which points LD_LIBRARY_PATH
        # at its own libs; the system pactl wants the system ones
        orig = env.get("LD_LIBRARY_PATH_ORIG")
        if orig is not None:
            env["LD_LIBRARY_PATH"] = orig
        else:
            env.pop("LD_LIBRARY_PATH", None)
        try:
            proc = await asyncio.create_subprocess_exec(
                "pactl", *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except (OSError, ValueError) as e:
            log.warning("pactl failed to start: %s", e)
            return None
        try:
            out, err = await asyncio.wait_for(proc.communicate(), CALL_TIMEOUT)
        except asyncio.TimeoutError:
            log.warning("pactl %s: timeout", " ".join(args))
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            return None
        if proc.returncode != 0:
            log.warning("pactl %s failed (%s): %s", " ".join(args), proc.returncode,
                        err.decode(errors="replace").strip())
            return None
        return out.decode(errors="replace")

    async def card(self, mac: str) -> CardInfo | None:
        out = await self._run("-f", "json", "list", "cards")
        if out is None:
            return None
        return parse_cards(out, mac)

    async def set_profile(self, mac: str, profile: str) -> bool:
        out = await self._run("set-card-profile", card_name(mac), profile)
        return out is not None

    async def apply_when_ready(self, mac: str, profile: str, timeout: float = 10.0,
                               settle: float = 5.0, poll: float = 0.5) -> bool:
        start = time.monotonic()
        first_seen: float | None = None
        while True:
            now = time.monotonic()
            info = await self.card(mac)
            if info is not None:
                if first_seen is None:
                    first_seen = now
                if info.active == profile:
                    return True
                if info.active != "off" or now - first_seen >= settle:
                    match = next((p for p in info.profiles if p.name == profile), None)
                    if match is None or not match.available:
                        log.warning("profile %s unavailable on card %s", profile, card_name(mac))
                        return False
                    return await self.set_profile(mac, profile)
            if now - start >= timeout:
                log.warning("card %s was not ready in time", card_name(mac))
                return False
            await asyncio.sleep(poll)
