from pathlib import Path

from btac.audio import CardInfo, PactlAudio, Profile, card_name, parse_cards

FIXTURE = (Path(__file__).parent / "fixtures" / "cards_headset.json").read_text()
MAC = "00:11:22:33:44:55"


def test_card_name():
    assert card_name(MAC) == "bluez_card.00_11_22_33_44_55"


def test_parse_cards_headset():
    info = parse_cards(FIXTURE, MAC)
    names = [p.name for p in info.profiles]
    assert "a2dp-sink" in names and "headset-head-unit" in names and "off" not in names
    assert info.active == "a2dp-sink-aptx"


def test_parse_cards_absent():
    assert parse_cards(FIXTURE, "AA:BB:CC:DD:EE:FF") is None


def test_parse_cards_garbage():
    assert parse_cards("not json", MAC) is None


def fake_card(seq):
    items = list(seq)

    async def card(mac):
        return items.pop(0) if len(items) > 1 else items[0]

    return card


def record(calls, result=True):
    async def set_profile(mac, profile):
        calls.append((mac, profile))
        return result

    return set_profile


def ci(active, name="a2dp-sink", available=True):
    return CardInfo(active, [Profile(name, "x", available)])


async def test_missing_profile_not_applied(monkeypatch):
    a = PactlAudio()
    calls = []
    monkeypatch.setattr(a, "card", fake_card([ci("a2dp-sink-aptx")]))
    monkeypatch.setattr(a, "set_profile", record(calls))
    assert await a.apply_when_ready(MAC, "a2dp-auto-prefer-quality", timeout=1, poll=0.01) is False
    assert calls == []


async def test_unavailable_profile_not_applied(monkeypatch):
    a = PactlAudio()
    calls = []
    monkeypatch.setattr(a, "card", fake_card([ci("a2dp-sink-aptx", available=False)]))
    monkeypatch.setattr(a, "set_profile", record(calls))
    assert await a.apply_when_ready(MAC, "a2dp-sink", timeout=1, poll=0.01) is False
    assert calls == []


async def test_waits_while_off_then_applies(monkeypatch):
    a = PactlAudio()
    calls = []
    seq = [None, None, ci("off"), ci("a2dp-sink-aptx")]
    monkeypatch.setattr(a, "card", fake_card(seq))
    monkeypatch.setattr(a, "set_profile", record(calls))
    assert await a.apply_when_ready(MAC, "a2dp-sink", timeout=2, settle=1, poll=0.01) is True
    assert calls == [(MAC, "a2dp-sink")]


async def test_applies_after_settle_even_if_off(monkeypatch):
    a = PactlAudio()
    calls = []
    monkeypatch.setattr(a, "card", fake_card([ci("off")]))
    monkeypatch.setattr(a, "set_profile", record(calls))
    assert await a.apply_when_ready(MAC, "a2dp-sink", timeout=2, settle=0.1, poll=0.01) is True
    assert calls == [(MAC, "a2dp-sink")]


async def test_already_active_not_reapplied(monkeypatch):
    a = PactlAudio()
    calls = []
    monkeypatch.setattr(a, "card", fake_card([ci("a2dp-sink")]))
    monkeypatch.setattr(a, "set_profile", record(calls))
    assert await a.apply_when_ready(MAC, "a2dp-sink", timeout=1, poll=0.01) is True
    assert calls == []


async def test_card_never_appears(monkeypatch):
    a = PactlAudio()
    calls = []
    monkeypatch.setattr(a, "card", fake_card([None]))
    monkeypatch.setattr(a, "set_profile", record(calls))
    assert await a.apply_when_ready(MAC, "a2dp-sink", timeout=0.1, poll=0.01) is False
    assert calls == []


def _capture_env(monkeypatch):
    import asyncio
    seen = {}

    class Proc:
        returncode = 0

        async def communicate(self):
            return b"[]", b""

    async def fake_exec(*args, env=None, **kw):
        seen["env"] = env
        return Proc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return seen


async def test_pactl_env_restores_original_ld_library_path(monkeypatch):
    seen = _capture_env(monkeypatch)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI123")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib/orig")
    await PactlAudio().card(MAC)
    assert seen["env"]["LD_LIBRARY_PATH"] == "/usr/lib/orig"
    assert seen["env"]["XDG_RUNTIME_DIR"].startswith("/run/user/")


async def test_pactl_env_drops_pyinstaller_ld_library_path(monkeypatch):
    seen = _capture_env(monkeypatch)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI123")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    await PactlAudio().card(MAC)
    assert "LD_LIBRARY_PATH" not in seen["env"]
