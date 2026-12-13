import { DropdownItem, PanelSectionRow, ToggleField } from "@decky/ui";
import { BtDeviceState, DeviceCfg, setDeviceOption } from "./backend";
import { t } from "./i18n";

const INTERVALS = [1, 2, 5, 10, 15].map((m) => ({ data: m, label: `${m} min` }));

function set(mac: string, key: keyof DeviceCfg, value: boolean | number | string | null) {
  setDeviceOption(mac, key, value)
    .then((ok) => {
      if (!ok) console.warn(`[btac] set_device_option(${key}) devolveu false`);
    })
    .catch((e) => console.warn("[btac] set_device_option falhou", e));
}

export function DeviceSection({ device }: { device: BtDeviceState }) {
  const { mac, cfg } = device;
  const profileOptions = [
    { data: null, label: t("automatic") },
    ...device.profiles.map((p) => ({ data: p.name, label: p.description })),
  ];
  return (
    <>
      <PanelSectionRow>
        <div style={{ display: "flex", justifyContent: "space-between", width: "100%", fontWeight: "bold" }}>
          <span>{device.name}</span>
          <span style={{ opacity: 0.7 }}>{device.connected ? t("connected") : t("disconnected")}</span>
        </div>
      </PanelSectionRow>
      <ToggleField
        label={t("autoconnect")}
        checked={cfg.autoconnect}
        onChange={(v) => set(mac, "autoconnect", v)}
      />
      {cfg.autoconnect && (
        <>
          <ToggleField
            label={t("onResume")}
            checked={cfg.on_resume}
            onChange={(v) => set(mac, "on_resume", v)}
          />
          <ToggleField
            label={t("periodic")}
            checked={cfg.periodic}
            onChange={(v) => set(mac, "periodic", v)}
          />
          {cfg.periodic && (
            <DropdownItem
              label={t("interval")}
              rgOptions={INTERVALS}
              selectedOption={cfg.interval_min}
              onChange={(o) => set(mac, "interval_min", o.data)}
            />
          )}
          <ToggleField
            label={t("pairingOnly")}
            description={t("pairingOnlyDesc")}
            checked={cfg.pairing_only}
            onChange={(v) => set(mac, "pairing_only", v)}
          />
        </>
      )}
      {device.audio &&
        (device.profiles.length === 0 ? (
          <PanelSectionRow>
            <div style={{ opacity: 0.7 }}>{t("connectOnce")}</div>
          </PanelSectionRow>
        ) : (
          <DropdownItem
            label={t("profile")}
            rgOptions={profileOptions}
            selectedOption={cfg.profile ?? null}
            onChange={(o) => set(mac, "profile", o.data)}
          />
        ))}
    </>
  );
}
