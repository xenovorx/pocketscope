import { useEffect, useMemo, useState } from "react";
import { addEventListener, call, definePlugin, removeEventListener, toaster } from "@decky/api";
import {
  ButtonItem,
  DropdownItem,
  Navigation,
  PanelSection,
  PanelSectionRow,
  SingleDropdownOption,
  TextField,
  ToggleField,
  staticClasses,
} from "@decky/ui";
import { encode } from "uqr";

interface NetInterface {
  ip: string;
  iface: string;
  kind: string;
  label: string;
}

interface UpdateInfo {
  current_version: string;
  latest_version: string;
  latest_tag: string;
  has_update: boolean;
  release_url: string;
  asset_name: string;
  asset_url: string;
  sha256: string;
  checked_ok: boolean;
  checked_at: number;
  error: string;
  active_jobs: number;
  gaming: boolean;
}

interface PocketScopeState {
  version?: string;
  running: boolean;
  error: string;
  port: number;
  selected_ip: string;
  interfaces: NetInterface[];
  pair_url: string;
  pin_enabled: boolean;
  has_pin: boolean;
  clients: number;
  monitor_clients?: number;
  active_jobs?: number;
  top_job?: { title: string; percent: number } | null;
  token_epoch?: number;
  update?: UpdateInfo;
}

interface RpcResponse {
  ok: boolean;
  error?: string;
  state?: PocketScopeState;
}

enum PluginInstallType {
  INSTALL = 0,
  REINSTALL = 1,
  UPDATE = 2,
  DOWNGRADE = 3,
}

interface PreparedUpdate {
  ok: boolean;
  error?: string;
  path?: string;
  sha256?: string;
  version?: string;
  release_url?: string;
}

// Decky Loader's own backend bridge. It is internal (not part of @decky/api),
// so a Decky update may remove it: callers fall back to the release page.
declare global {
  interface Window {
    DeckyBackend?: { call: (route: string, ...args: unknown[]) => Promise<unknown> };
  }
}

const UPDATE_EVENT = "pocketscope_update";

// Hands Decky a zip our backend already downloaded and checked against
// SHA256SUMS. Decky uninstalls the old plugin before it compares the hash, so
// it must never get a URL or hash that could still change under it.
const installPluginUpdate = async (path: string, version: string, sha256: string) => {
  const backend = window.DeckyBackend;
  if (!backend) {
    throw new Error("Decky's installer isn't available");
  }
  await backend.call("utilities/install_plugin", `file://${path}`, "PocketScope", version, sha256, PluginInstallType.UPDATE);
};

let toastedVersion = "";

// Once per version and Steam session: from the backend's event or from asking it directly.
const onUpdateFound = (u: UpdateInfo | null | undefined) => {
  if (!u?.has_update || !u.latest_version || u.latest_version === toastedVersion) return;
  toastedVersion = u.latest_version;
  try {
    toaster.toast({
      title: "PocketScope update available",
      body: `v${u.latest_version}: open PocketScope in the Quick Access Menu to install it`,
      duration: 8000,
    });
  } catch {
    // Ignore toast errors outside the live Decky UI
  }
};

function QrCodeSvg({ value, size = 188 }: { value: string; size?: number }) {
  const pathData = useMemo(() => {
    if (!value) return null;
    const qr = encode(value, { ecc: "M", border: 2 });
    const parts: string[] = [];
    for (let y = 0; y < qr.size; y++) {
      for (let x = 0; x < qr.size; x++) {
        if (qr.data[y][x]) {
          parts.push(`M${x},${y}h1v1h-1z`);
        }
      }
    }
    return { dim: qr.size, d: parts.join("") };
  }, [value]);

  if (!pathData) return null;

  return (
    <div
      style={{
        display: "flex",
        justifyContent: "center",
        padding: "10px 0 6px",
      }}
    >
      <div
        style={{
          background: "#ffffff",
          padding: "8px",
          borderRadius: "10px",
          lineHeight: 0,
        }}
      >
        <svg
          width={size}
          height={size}
          viewBox={`0 0 ${pathData.dim} ${pathData.dim}`}
          shapeRendering="crispEdges"
          aria-label="PocketScope pairing QR code"
        >
          <rect width={pathData.dim} height={pathData.dim} fill="#ffffff" />
          <path d={pathData.d} fill="#0d1117" />
        </svg>
      </div>
    </div>
  );
}

function Content() {
  const [state, setState] = useState<PocketScopeState | null>(null);
  const [portInput, setPortInput] = useState("8795");
  const [pinInput, setPinInput] = useState("");
  const [feedback, setFeedback] = useState("");
  const [updateMsg, setUpdateMsg] = useState("");
  const [releaseUrl, setReleaseUrl] = useState("");
  const [busy, setBusy] = useState(false);

  const syncState = (next: PocketScopeState, updatePort = false) => {
    setState(next);
    if (updatePort && next.port) {
      setPortInput(String(next.port));
    }
  };

  useEffect(() => {
    let active = true;
    const refresh = async (initial: boolean) => {
      try {
        const res = await call<[], PocketScopeState>("get_state");
        if (active && res) {
          syncState(res, initial);
        }
      } catch (err) {
        if (active) {
          setFeedback(String(err));
        }
      }
    };
    void refresh(true);
    const id = window.setInterval(() => {
      void refresh(false);
    }, 3000);
    return () => {
      active = false;
      window.clearInterval(id);
    };
  }, []);

  const options: SingleDropdownOption[] = useMemo(() => {
    if (!state?.interfaces.length) {
      return [{ data: "", label: "No active IPv4 interface" }];
    }
    return state.interfaces.map((item) => ({
      data: item.ip,
      label: item.label,
    }));
  }, [state?.interfaces]);

  const handleIpChange = async (opt: SingleDropdownOption) => {
    setBusy(true);
    setFeedback("");
    try {
      const res = await call<[string], RpcResponse>("set_selected_ip", String(opt.data));
      if (res.state) syncState(res.state);
      if (!res.ok && res.error) setFeedback(res.error);
    } finally {
      setBusy(false);
    }
  };

  const handleApplyPort = async () => {
    const parsed = Number.parseInt(portInput.trim(), 10);
    if (Number.isNaN(parsed) || parsed < 1024 || parsed > 65535) {
      setFeedback("Port must be between 1024 and 65535");
      return;
    }
    setBusy(true);
    setFeedback("");
    try {
      const res = await call<[number], RpcResponse>("set_port", parsed);
      if (res.state) syncState(res.state, true);
      if (!res.ok && res.error) {
        setFeedback(res.error);
      } else {
        setFeedback(`Listening on port ${parsed}`);
      }
    } finally {
      setBusy(false);
    }
  };

  const handleTogglePin = async (checked: boolean) => {
    setBusy(true);
    setFeedback("");
    try {
      const res = await call<[boolean, string], RpcResponse>("set_pin", checked, pinInput.trim());
      if (res.state) syncState(res.state);
      if (!res.ok && res.error) {
        setFeedback(res.error);
      } else if (checked) {
        setPinInput("");
        setFeedback("PIN login enabled");
      } else {
        setFeedback("PIN login disabled");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleSavePin = async () => {
    const clean = pinInput.trim();
    if (!/^\d{4}$/.test(clean)) {
      setFeedback("Enter a 4-digit numeric PIN");
      return;
    }
    setBusy(true);
    setFeedback("");
    try {
      const res = await call<[boolean, string], RpcResponse>(
        "set_pin",
        state?.pin_enabled ?? true,
        clean
      );
      if (res.state) syncState(res.state);
      if (!res.ok && res.error) {
        setFeedback(res.error);
      } else {
        setPinInput("");
        setFeedback("PIN updated");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleRotate = async () => {
    setBusy(true);
    setFeedback("");
    try {
      const res = await call<[], RpcResponse>("rotate_token");
      if (res.state) syncState(res.state);
      setFeedback("Token rotated; previous sessions disconnected");
    } finally {
      setBusy(false);
    }
  };

  const handleCheckUpdate = async () => {
    setBusy(true);
    setUpdateMsg("");
    setReleaseUrl("");
    try {
      const res = await call<[boolean], UpdateInfo>("check_update", true);
      setState((prev) => (prev ? { ...prev, update: res } : prev));
      if (!res.checked_ok) {
        setUpdateMsg(res.error || "Couldn't check for updates");
      } else if (res.has_update) {
        setUpdateMsg(`v${res.latest_version} available`);
      } else {
        setUpdateMsg("Up to date");
      }
    } catch (err) {
      console.error("PocketScope: update check failed", err);
      setUpdateMsg("Couldn't check for updates");
    } finally {
      setBusy(false);
    }
  };

  const handleInstallUpdate = async () => {
    const u = state?.update;
    if (!u?.has_update) return;
    setBusy(true);
    setReleaseUrl("");
    setUpdateMsg("Downloading and checking the update…");
    let url = u.release_url;
    try {
      const prep = await call<[], PreparedUpdate>("prepare_update");
      url = prep.release_url || url;
      if (!prep.ok || !prep.path || !prep.sha256 || !prep.version) {
        setUpdateMsg(`${prep.error || "Couldn't download the update"}. Install the zip from the release page.`);
        setReleaseUrl(url);
        return;
      }
      await installPluginUpdate(prep.path, prep.version, prep.sha256);
      setUpdateMsg("Confirm the update in Decky's window.");
    } catch (err) {
      console.error("PocketScope: update failed", err);
      setUpdateMsg("Couldn't start Decky's installer. Install the zip from the release page.");
      setReleaseUrl(url);
    } finally {
      setBusy(false);
    }
  };

  const jobsText = state?.active_jobs
    ? state.top_job
      ? ` · 1 job ${state.top_job.percent}%`
      : ` · ${state.active_jobs} jobs`
    : "";
  const statusText = state
    ? state.running
      ? `Running on :${state.port} · ${state.clients} connected${
          state.monitor_clients ? ` · ${state.monitor_clients} monitoring` : ""
        }${jobsText}`
      : `Stopped${state.error ? `: ${state.error}` : ""}`
    : "Loading…";

  return (
    <>
      <PanelSection title="Pairing">
        <PanelSectionRow>
          <div style={{ fontSize: "13px", color: state?.running ? "#7ee787" : "#f85149" }}>
            {statusText}
          </div>
        </PanelSectionRow>

        {state?.pair_url ? (
          <PanelSectionRow>
            <div>
              <QrCodeSvg value={state.pair_url} />
              <div
                style={{
                  fontSize: "11px",
                  color: "#8b949e",
                  wordBreak: "break-all",
                  textAlign: "center",
                  marginBottom: "4px",
                }}
              >
                {`http://${state.selected_ip}:${state.port}/pair?t=…`}
              </div>
            </div>
          </PanelSectionRow>
        ) : (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: "#8b949e" }}>
              No active LAN or Tailscale IPv4 address detected.
            </div>
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <DropdownItem
            label="Interface"
            rgOptions={options}
            selectedOption={state?.selected_ip ?? ""}
            disabled={busy || !state?.interfaces.length}
            onChange={handleIpChange}
          />
        </PanelSectionRow>

        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy} onClick={handleRotate}>
            Rotate Token / Disconnect All
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title="Server & PIN">
        <PanelSectionRow>
          <TextField
            label="Port"
            mustBeNumeric
            value={portInput}
            disabled={busy}
            onChange={(e) => setPortInput(e.target.value)}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy} onClick={handleApplyPort}>
            Apply Port
          </ButtonItem>
        </PanelSectionRow>

        <PanelSectionRow>
          <ToggleField
            label="Allow 4-digit PIN login"
            description={state?.has_pin ? "PIN configured" : "Set a 4-digit PIN below"}
            checked={Boolean(state?.pin_enabled)}
            disabled={busy}
            onChange={handleTogglePin}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <TextField
            label="New 4-digit PIN"
            bIsPassword
            mustBeNumeric
            placeholder="••••"
            value={pinInput}
            disabled={busy}
            onChange={(e) => setPinInput(e.target.value.slice(0, 4))}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy || !/^\d{4}$/.test(pinInput.trim())} onClick={handleSavePin}>
            Save PIN
          </ButtonItem>
        </PanelSectionRow>

        {(feedback || state?.error) && (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: state?.error ? "#f85149" : "#8b949e" }}>
              {feedback || state?.error}
            </div>
          </PanelSectionRow>
        )}
      </PanelSection>

      <PanelSection title="Updates">
        <PanelSectionRow>
          <div style={{ fontSize: "12px", color: "#8b949e" }}>
            {`Installed: v${state?.version ?? "?"} · ${
              state?.update?.checked_ok
                ? state.update.has_update
                  ? `v${state.update.latest_version} available`
                  : "Up to date"
                : state?.update?.error
                  ? state.update.error
                  : "Not checked yet"
            }`}
          </div>
        </PanelSectionRow>

        {state?.update?.has_update && (state.update.gaming || (state.update.active_jobs ?? 0) > 0) && (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: "#fbbf24" }}>
              {state.update.gaming
                ? "Close the running game before updating."
                : "Wait for active jobs to finish before updating."}
            </div>
          </PanelSectionRow>
        )}

        {state?.update?.has_update && !state.update.sha256 && (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: "#fbbf24" }}>
              This release has no checksum file, so it can't be installed from here. Install the zip from the release
              page.
            </div>
          </PanelSectionRow>
        )}

        {state?.update?.has_update && (
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              disabled={
                busy || !state.update.sha256 || state.update.gaming || (state.update.active_jobs ?? 0) > 0
              }
              onClick={handleInstallUpdate}
            >
              {`Update to v${state.update.latest_version}`}
            </ButtonItem>
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy} onClick={handleCheckUpdate}>
            Check for Updates
          </ButtonItem>
        </PanelSectionRow>

        {updateMsg && (
          <PanelSectionRow>
            <div style={{ fontSize: "12px", color: "#8b949e" }}>{updateMsg}</div>
          </PanelSectionRow>
        )}

        {(releaseUrl || (state?.update?.has_update && !state.update.sha256)) && (
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              onClick={() => Navigation.NavigateToExternalWeb(releaseUrl || state?.update?.release_url || "")}
            >
              Open the release page
            </ButtonItem>
          </PanelSectionRow>
        )}
      </PanelSection>
    </>
  );
}

/** Simple phone glyph (own artwork, so no icon-font licence to carry). */
const PhoneIcon = () => (
  <svg viewBox="0 0 24 24" width="1em" height="1em" fill="none" stroke="currentColor" strokeWidth={2} aria-hidden="true">
    <rect x="6" y="2" width="12" height="20" rx="2.5" />
    <line x1="10.5" y1="18.5" x2="13.5" y2="18.5" strokeLinecap="round" />
  </svg>
);

export default definePlugin(() => {
  // Registered here, not in Content, so the toast shows without opening the panel.
  const listener = addEventListener<[UpdateInfo]>(UPDATE_EVENT, onUpdateFound);
  // Decky drops plugin events while Steam's UI isn't connected (a cold boot can take
  // longer than the backend's check), so also ask for the result after loading.
  const timers = [5_000, 60_000].map((ms) =>
    window.setTimeout(() => {
      call<[], UpdateInfo>("get_update_status").then(onUpdateFound, () => undefined);
    }, ms)
  );
  return {
    name: "PocketScope",
    titleView: <div className={staticClasses.Title}>PocketScope</div>,
    content: <Content />,
    icon: <PhoneIcon />,
    onDismount() {
      timers.forEach((t) => window.clearTimeout(t));
      removeEventListener(UPDATE_EVENT, listener);
    },
  };
});
