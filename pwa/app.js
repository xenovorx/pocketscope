(() => {
  const hostLabel = document.getElementById("host-label");
  const connPill = document.getElementById("conn-pill");
  const statusMsg = document.getElementById("status-message");
  const statusMeta = document.getElementById("status-meta");
  const logoutBtn = document.getElementById("logout-btn");
  const tabs = Array.from(document.querySelectorAll(".tab"));
  const panels = new Map(
    Array.from(document.querySelectorAll(".panel")).map((el) => [el.id.replace("tab-", ""), el])
  );

  let reconnectMs = 1000;
  let ws = null;

  function setPill(state, text) {
    connPill.className = `pill pill-${state}`;
    connPill.textContent = text;
  }

  function selectTab(name) {
    for (const btn of tabs) {
      btn.classList.toggle("active", btn.dataset.tab === name);
    }
    for (const [key, panel] of panels.entries()) {
      const active = key === name;
      panel.classList.toggle("active", active);
      panel.hidden = !active;
    }
  }

  for (const btn of tabs) {
    btn.addEventListener("click", () => selectTab(btn.dataset.tab));
  }

  async function loadStatus() {
    try {
      const res = await fetch("/api/status", { cache: "no-store" });
      if (res.status === 401) {
        location.reload();
        return;
      }
      const data = await res.json();
      hostLabel.textContent = data.hostname || "Console";
      statusMsg.textContent = data.message || "PocketScope ready";
      statusMeta.textContent = `v${data.version || "0.1.0"} · port ${data.port} · ${data.clients} active client(s)`;
    } catch {
      statusMsg.textContent = "Unable to reach console";
      statusMeta.textContent = "Check LAN connection and try again.";
    }
  }

  function connectWs() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    setPill("wait", "Connecting");
    ws = new WebSocket(`${proto}//${location.host}/ws`);
    ws.addEventListener("open", () => {
      reconnectMs = 1000;
      setPill("ok", "Live");
      void loadStatus();
    });
    ws.addEventListener("message", (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "hello" && msg.hostname) {
          hostLabel.textContent = msg.hostname;
        }
      } catch {
        // Ignore malformed frames
      }
    });
    ws.addEventListener("close", (ev) => {
      if (ev.code === 4001) {
        setPill("err", "Unpaired");
        statusMsg.textContent = "Session rotated";
        statusMeta.textContent = "Scan the new QR code in Decky Quick Access Menu.";
        return;
      }
      setPill("wait", "Reconnecting");
      const delay = reconnectMs;
      reconnectMs = Math.min(reconnectMs * 2, 10000);
      window.setTimeout(connectWs, delay);
    });
  }

  logoutBtn.addEventListener("click", async () => {
    await fetch("/api/auth/logout", { method: "POST" }).catch(() => {});
    location.reload();
  });

  void loadStatus();
  connectWs();
})();
