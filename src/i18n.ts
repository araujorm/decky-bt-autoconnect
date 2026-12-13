const en = {
  searchNow: "Search now",
  searching: "Searching...",
  stopped: "Stopped",
  btOff: "Bluetooth off",
  inGame: "In game",
  nothingMarked: "Nothing marked to connect",
  allConnected: "All marked devices are connected",
  noDevices: "No paired devices",
  loading: "Loading...",
  backendDown: "Backend not running, see the Decky log",
  connected: "Connected",
  disconnected: "Disconnected",
  autoconnect: "Connect automatically",
  onResume: "Search on wake",
  periodic: "Search periodically",
  interval: "Interval",
  pairingOnly: "Only when in pairing mode",
  pairingOnlyDesc: "Wait until the device is in pairing mode (for headphones that can only hold one connection)",
  profile: "Profile",
  automatic: "Automatic",
  connectOnce: "Connect once to see the profiles",
  searchDuration: "Search duration",
  sectionSearch: "Search",
  sectionDevices: "Devices",
};

export type Key = keyof typeof en;

const pt: Record<Key, string> = {
  searchNow: "Procurar agora",
  searching: "A procurar...",
  stopped: "Parado",
  btOff: "Bluetooth desligado",
  inGame: "Em jogo",
  nothingMarked: "Nada marcado para ligar",
  allConnected: "Todos os dispositivos marcados estão ligados",
  noDevices: "Sem dispositivos emparelhados",
  loading: "A carregar...",
  backendDown: "Backend não está a correr, vê o log do Decky",
  connected: "ligado",
  disconnected: "desligado",
  autoconnect: "Ligar automaticamente",
  onResume: "Procurar ao acordar",
  periodic: "Procurar periodicamente",
  interval: "Intervalo",
  pairingOnly: "Só em modo de emparelhamento",
  pairingOnlyDesc: "Esperar que o dispositivo esteja em modo de emparelhamento (para fones que só aguentam uma ligação)",
  profile: "Perfil",
  automatic: "Automático",
  connectOnce: "Liga uma vez para veres os perfis",
  searchDuration: "Duração da procura",
  sectionSearch: "Procura",
  sectionDevices: "Dispositivos",
};

function lang(): string {
  let l: unknown;
  try {
    l = (window as any).LocalizationManager?.m_rgLocalesToUse?.[0];
  } catch {
    /* ignora */
  }
  if (typeof l !== "string" || !l) {
    try {
      l = navigator.language;
    } catch {
      /* ignora */
    }
  }
  return typeof l === "string" && l ? l.toLowerCase() : "en";
}

export function t(key: Key): string {
  return (lang().startsWith("pt") ? pt : en)[key];
}
