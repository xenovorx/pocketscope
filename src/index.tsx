import { useEffect, useMemo, useState } from "react";
import { call, definePlugin } from "@decky/api";
import {
  ButtonItem,
  DropdownItem,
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
}

interface RpcResponse {
  ok: boolean;
  error?: string;
  state?: PocketScopeState;
}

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

export default definePlugin(() => ({
  name: "PocketScope",
  titleView: <div className={staticClasses.Title}>PocketScope</div>,
  content: <Content />,
  icon: <PhoneIcon />,
  onDismount() {},
}));
