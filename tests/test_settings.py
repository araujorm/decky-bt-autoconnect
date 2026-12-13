from btac.settings import (is_audio, is_input, default_cfg, DeviceCfg, Settings,
                           load_settings, save_settings)


def test_is_audio():
    assert is_audio(["0000110B-0000-1000-8000-00805F9B34FB"])
    assert not is_audio(["00001124-0000-1000-8000-00805f9b34fb"])


def test_is_input():
    assert is_input(["00001124-0000-1000-8000-00805F9B34FB"])  # HID classico (gamepad)
    assert is_input(["00001812-0000-1000-8000-00805f9b34fb"])  # HOGP (BLE)
    assert not is_input(["0000110b-0000-1000-8000-00805f9b34fb"])
    assert not is_input([])


def test_default_cfg_resume_by_type():
    assert default_cfg(True).on_resume is True
    assert default_cfg(False).on_resume is False
    assert default_cfg(True).autoconnect is False and default_cfg(True).interval_min == 1


def test_roundtrip(tmp_path):
    p = tmp_path / "s.json"
    s = Settings(window_s=300)
    s.devices["00:11:22:33:44:55"] = DeviceCfg(autoconnect=True, on_resume=True, profile="a2dp-sink")
    s.known_profiles["00:11:22:33:44:55"] = [("a2dp-sink", "aptX HD")]
    save_settings(str(p), s)
    assert load_settings(str(p)) == s


def test_missing_file_gives_defaults(tmp_path):
    assert load_settings(str(tmp_path / "nope.json")) == Settings()


def test_corrupt_file_gives_defaults(tmp_path):
    p = tmp_path / "s.json"; p.write_text("{not json")
    assert load_settings(str(p)) == Settings()
    assert (tmp_path / "s.json.bad").exists()


def test_cfg_for_unknown_uses_default():
    assert Settings().cfg_for("AA:BB:CC:DD:EE:FF", audio=True) == default_cfg(True)


def _write(tmp_path, text):
    p = tmp_path / "s.json"
    p.write_text(text)
    return str(p)


def test_unknown_fields_ignored(tmp_path):
    p = _write(tmp_path, '{"window_s": 60, "extra": 1, "devices": {"AA:BB:CC:DD:EE:FF": {"autoconnect": true, "bogus": 9}}}')
    s = load_settings(p)
    assert s.window_s == 60
    assert s.devices["AA:BB:CC:DD:EE:FF"] == DeviceCfg(autoconnect=True)


def test_interval_out_of_range_resets(tmp_path):
    p = _write(tmp_path, '{"devices": {"AA:BB:CC:DD:EE:FF": {"interval_min": 7}}}')
    assert load_settings(p).devices["AA:BB:CC:DD:EE:FF"].interval_min == 1


def test_window_out_of_range_resets(tmp_path):
    p = _write(tmp_path, '{"window_s": 45}')
    assert load_settings(p).window_s == 120


def test_mac_uppercased_on_load(tmp_path):
    p = _write(tmp_path, '{"devices": {"aa:bb:cc:dd:ee:ff": {"periodic": true}}, "known_profiles": {"aa:bb:cc:dd:ee:ff": [["a2dp-sink", "x"]]}}')
    s = load_settings(p)
    assert "AA:BB:CC:DD:EE:FF" in s.devices and "aa:bb:cc:dd:ee:ff" not in s.devices
    assert s.known_profiles["AA:BB:CC:DD:EE:FF"] == [("a2dp-sink", "x")]
    assert s.cfg_for("aa:bb:cc:dd:ee:ff", audio=False).periodic is True


def test_non_dict_root_gives_defaults(tmp_path):
    p = _write(tmp_path, '[1, 2]')
    assert load_settings(p) == Settings()
    assert (tmp_path / "s.json.bad").exists()


# --- pairing_only ---


def test_pairing_only_defaults_false():
    assert DeviceCfg().pairing_only is False
    assert default_cfg(True).pairing_only is False and default_cfg(False).pairing_only is False


def test_pairing_only_missing_in_file_loads_false(tmp_path):
    p = _write(tmp_path, '{"devices": {"AA:BB:CC:DD:EE:FF": {"autoconnect": true, "periodic": true}}}')
    cfg = load_settings(p).devices["AA:BB:CC:DD:EE:FF"]
    assert cfg.pairing_only is False and cfg.autoconnect is True


def test_pairing_only_roundtrip(tmp_path):
    p = tmp_path / "s.json"
    s = Settings()
    s.devices["00:11:22:33:44:55"] = DeviceCfg(autoconnect=True, pairing_only=True)
    save_settings(str(p), s)
    assert load_settings(str(p)).devices["00:11:22:33:44:55"].pairing_only is True


def test_pairing_only_non_bool_in_file_resets(tmp_path):
    p = _write(tmp_path, '{"devices": {"AA:BB:CC:DD:EE:FF": {"pairing_only": "yes"}}}')
    assert load_settings(p).devices["AA:BB:CC:DD:EE:FF"].pairing_only is False
