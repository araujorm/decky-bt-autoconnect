import { callable } from "@decky/api";

export interface DeviceCfg {
  autoconnect: boolean;
  on_resume: boolean;
  periodic: boolean;
  interval_min: number;
  profile: string | null;
  // only connect after seeing the device in discovery (pairing mode)
  pairing_only: boolean;
}

export interface BtProfile {
  name: string;
  description: string;
}

export interface BtDeviceState {
  mac: string;
  name: string;
  audio: boolean;
  connected: boolean;
  cfg: DeviceCfg;
  profiles: BtProfile[];
  active_profile: string | null;
}

export interface BtState {
  powered: boolean;
  scanning: boolean;
  window_ends_in: number | null;
  game_running: boolean;
  // game running AND a BT input device connected: only then is automatic search blocked
  game_blocking: boolean;
  window_s: number;
  devices: BtDeviceState[];
}

export interface BtError {
  error: string;
}

export const getState = callable<[], BtState | BtError>("get_state");
export const setDeviceOption = callable<
  [mac: string, key: string, value: boolean | number | string | null],
  boolean
>("set_device_option");
export const scanNow = callable<[], unknown>("scan_now");
export const setWindowS = callable<[seconds: number], boolean>("set_window_s");
export const frontendLoaded = callable<[], unknown>("frontend_loaded");
export const setGameRunning = callable<[running: boolean], unknown>("set_game_running");
