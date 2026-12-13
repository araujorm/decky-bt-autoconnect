import { useEffect, useState } from "react";
import { ButtonItem, DropdownItem, PanelSection, PanelSectionRow, Router, staticClasses } from "@decky/ui";
import { addEventListener, definePlugin, removeEventListener } from "@decky/api";
import { FaBluetoothB } from "react-icons/fa";
import { BtError, BtState, frontendLoaded, getState, scanNow, setGameRunning, setWindowS } from "./backend";
import { DeviceSection } from "./DeviceSection";
import { t } from "./i18n";

declare const SteamClient: any;

const WINDOWS = [60, 120, 300].map((s) => ({ data: s, label: `${s / 60} min` }));

function fmt(sec: number): string {
  return `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}`;
}

function Content() {
  const [state, setState] = useState<BtState | null>(null);
  const [left, setLeft] = useState<number | null>(null);
  const [failed, setFailed] = useState(false);

  const apply = (s: BtState | BtError) => {
    if ("error" in s) {
      console.warn("[btac] get_state devolveu erro", s.error);
      setFailed(true);
      return;
    }
    setFailed(false);
    setState(s);
    setLeft(s.window_ends_in);
  };

  useEffect(() => {
    let alive = true;
    const listener = (s: BtState | BtError) => alive && apply(s);
    addEventListener<[BtState | BtError]>("bt_state", listener);
    getState()
      .then((s) => alive && apply(s))
      .catch((e) => {
        console.warn("[btac] get_state falhou", e);
        if (alive) setFailed(true);
      });
    return () => {
      alive = false;
      removeEventListener("bt_state", listener);
    };
  }, []);

  useEffect(() => {
    if (left === null) return;
    const t = setInterval(() => setLeft((l) => (l === null ? null : Math.max(0, l - 1))), 1000);
    return () => clearInterval(t);
  }, [state]);

  if (!state) {
    return (
      <PanelSection title="BT Autoconnect">
        <PanelSectionRow>
          {failed ? t("backendDown") : t("loading")}
        </PanelSectionRow>
      </PanelSection>
    );
  }

  // With a window open always show the countdown, also in the "off" half of the
  // cycle, so the status does not flicker between searching and stopped every 10 s.
  let status: string;
  if (!state.powered) status = t("btOff");
  else if (state.window_ends_in !== null) status = `${t("searching")} (${fmt(left ?? state.window_ends_in)})`;
  else if (state.game_blocking) status = t("inGame");
  else if (state.scanning) status = t("searching");
  else status = t("stopped");

  // the list already excludes input-only devices (the backend ignores them)
  const marked = state.devices.filter((d) => d.cfg.autoconnect);
  const anyMarked = marked.length > 0;
  // everything marked is already connected: nothing to search for
  const allConnected = anyMarked && marked.every((d) => d.connected);

  return (
    <>
      <PanelSection title={t("sectionSearch")}>
        <ButtonItem
          layout="below"
          disabled={!state.powered || !anyMarked || allConnected}
          onClick={() => scanNow().catch((e) => console.warn("[btac] scan_now falhou", e))}
        >
          {t("searchNow")}
        </ButtonItem>
        {state.powered && (!anyMarked || allConnected) && (
          <PanelSectionRow>
            <div style={{ opacity: 0.8 }}>{t(anyMarked ? "allConnected" : "nothingMarked")}</div>
          </PanelSectionRow>
        )}
        <PanelSectionRow>
          <div style={{ opacity: 0.8 }}>{status}</div>
        </PanelSectionRow>
        <DropdownItem
          label={t("searchDuration")}
          rgOptions={WINDOWS}
          selectedOption={state.window_s}
          onChange={(o) =>
            setWindowS(o.data)
              .then((ok) => {
                if (!ok) console.warn("[btac] set_window_s devolveu false");
              })
              .catch((e) => console.warn("[btac] set_window_s falhou", e))
          }
        />
      </PanelSection>
      <PanelSection title={t("sectionDevices")}>
        {state.devices.length === 0 ? (
          <PanelSectionRow>{t("noDevices")}</PanelSectionRow>
        ) : (
          state.devices.map((d) => <DeviceSection key={d.mac} device={d} />)
        )}
      </PanelSection>
    </>
  );
}

function startGameWatcher(): () => void {
  const running = new Set<number>();
  let last = false;
  const report = (v: boolean) => {
    if (v === last) return;
    last = v;
    setGameRunning(v).catch((e) => console.warn("[btac] set_game_running falhou", e));
  };

  try {
    last = (Router.RunningApps?.length ?? 0) > 0;
  } catch {
    last = false;
  }
  setGameRunning(last).catch((e) => console.warn("[btac] set_game_running falhou", e));

  const reg = SteamClient?.GameSessions?.RegisterForAppLifetimeNotifications;
  if (typeof reg === "function") {
    const sub = reg.call(SteamClient.GameSessions, (n: { unAppID: number; bRunning: boolean }) => {
      if (n.bRunning) running.add(n.unAppID);
      else running.delete(n.unAppID);
      report(running.size > 0);
    });
    return () => sub?.unregister?.();
  }

  console.log("[btac] RegisterForAppLifetimeNotifications unavailable, polling Router.MainRunningApp every 5 s");
  const t = setInterval(() => {
    try {
      report(!!Router.MainRunningApp);
    } catch {
      /* ignore */
    }
  }, 5000);
  return () => clearInterval(t);
}

export default definePlugin(() => {
  frontendLoaded().catch((e) => console.warn("[btac] frontend_loaded falhou", e));
  const stop = startGameWatcher();
  return {
    name: "BT Autoconnect",
    titleView: <div className={staticClasses.Title}>BT Autoconnect</div>,
    content: <Content />,
    icon: <FaBluetoothB />,
    onDismount() {
      stop();
    },
  };
});
