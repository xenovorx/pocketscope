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

  // Files tab elements
  const fsRootSelect = document.getElementById("fs-root");
  const fsDisk = document.getElementById("fs-disk");
  const fsBreadcrumbs = document.getElementById("fs-breadcrumbs");
  const fsUploadInput = document.getElementById("fs-upload-input");
  const fsUploadBtn = document.getElementById("fs-upload-btn");
  const fsMkdirBtn = document.getElementById("fs-mkdir-btn");
  const fsRefreshBtn = document.getElementById("fs-refresh-btn");
  const fsUploadBanner = document.getElementById("fs-upload-banner");
  const fsUploadLabel = document.getElementById("fs-upload-label");
  const fsUploadPct = document.getElementById("fs-upload-pct");
  const fsUploadBar = document.getElementById("fs-upload-bar");
  const fsJobBanner = document.getElementById("fs-job-banner");
  const fsJobLabel = document.getElementById("fs-job-label");
  const fsJobPct = document.getElementById("fs-job-pct");
  const fsJobBar = document.getElementById("fs-job-bar");
  const fsError = document.getElementById("fs-error");
  const fsList = document.getElementById("fs-list");
  const sheetBackdrop = document.getElementById("fs-sheet-backdrop");
  const sheetTitle = document.getElementById("fs-sheet-title");
  const sheetBody = document.getElementById("fs-sheet-body");
  const sheetClose = document.getElementById("fs-sheet-close");

  let reconnectMs = 1000;
  let ws = null;
  const fsState = {
    root: "",
    path: "",
    roots: [],
    loaded: false,
    activeJobId: "",
    jobPollTimer: null,
  };

  function setPill(state, text) {
    connPill.className = `pill pill-${state}`;
    connPill.textContent = text;
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) return "—";
    if (bytes < 1024) return `${bytes} B`;
    const units = ["KB", "MB", "GB", "TB"];
    let val = bytes / 1024;
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return `${val.toFixed(val >= 100 ? 0 : 1)} ${units[idx]}`;
  }

  function formatMtime(ts) {
    if (!ts) return "";
    return new Date(ts * 1000).toLocaleDateString();
  }

  function joinRelPath(base, name) {
    return base ? `${base}/${name}` : name;
  }

  function showFsError(msg) {
    if (!msg) {
      fsError.hidden = true;
      fsError.textContent = "";
      return;
    }
    fsError.textContent = msg;
    fsError.hidden = false;
  }

  function closeSheet() {
    sheetBackdrop.hidden = true;
    sheetBody.replaceChildren();
  }

  sheetClose.addEventListener("click", closeSheet);
  sheetBackdrop.addEventListener("click", (ev) => {
    if (ev.target === sheetBackdrop) closeSheet();
  });

  function openSheet(title, buildFn) {
    sheetTitle.textContent = title;
    sheetBody.replaceChildren();
    buildFn(sheetBody);
    sheetBackdrop.hidden = false;
  }

  async function apiJson(url, options = {}) {
    const res = await fetch(url, { cache: "no-store", ...options });
    if (res.status === 401) {
      location.reload();
      throw new Error("Authentication required");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `Request failed (${res.status})`);
    }
    return data;
  }

  function renderRoots(roots, selectedId) {
    fsRootSelect.replaceChildren();
    for (const r of roots) {
      const opt = document.createElement("option");
      opt.value = r.id;
      opt.textContent = r.label;
      if (r.id === selectedId) opt.selected = true;
      fsRootSelect.appendChild(opt);
    }
  }

  function renderBreadcrumbs(rootLabel, relPath) {
    fsBreadcrumbs.replaceChildren();
    const parts = relPath ? relPath.split("/").filter(Boolean) : [];

    const addCrumb = (label, targetPath, isCurrent) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = isCurrent ? "crumb current" : "crumb";
      btn.textContent = label;
      btn.addEventListener("click", () => {
        void loadDir(fsState.root, targetPath);
      });
      fsBreadcrumbs.appendChild(btn);
    };

    addCrumb(rootLabel || "Root", "", parts.length === 0);
    let acc = "";
    parts.forEach((seg, idx) => {
      acc = acc ? `${acc}/${seg}` : seg;
      const target = acc;
      addCrumb(seg, target, idx === parts.length - 1);
    });
  }

  function renderEntries(entries) {
    fsList.replaceChildren();
    if (!entries.length) {
      const empty = document.createElement("div");
      empty.className = "fs-empty";
      empty.textContent = "This folder is empty.";
      fsList.appendChild(empty);
      return;
    }

    for (const entry of entries) {
      const row = document.createElement("div");
      row.className = "fs-row";

      const mainBtn = document.createElement("button");
      mainBtn.type = "button";
      mainBtn.className = "fs-row-main";

      const badge = document.createElement("span");
      badge.className = entry.is_dir
        ? "fs-badge dir"
        : entry.is_archive
          ? "fs-badge arc"
          : "fs-badge";
      badge.textContent = entry.is_dir ? "DIR" : entry.is_archive ? "ARC" : "FILE";

      const info = document.createElement("div");
      info.className = "fs-info";

      const nameEl = document.createElement("div");
      nameEl.className = "fs-name";
      nameEl.textContent = entry.name;

      const metaEl = document.createElement("div");
      metaEl.className = "fs-meta";
      const mtime = formatMtime(entry.mtime);
      metaEl.textContent = entry.is_dir
        ? `Folder${mtime ? ` · ${mtime}` : ""}`
        : `${formatBytes(entry.size)}${mtime ? ` · ${mtime}` : ""}`;

      info.append(nameEl, metaEl);
      mainBtn.append(badge, info);

      const rel = joinRelPath(fsState.path, entry.name);
      mainBtn.addEventListener("click", () => {
        if (entry.is_dir) {
          void loadDir(fsState.root, rel);
        } else {
          openEntryActions(entry, rel);
        }
      });

      const moreBtn = document.createElement("button");
      moreBtn.type = "button";
      moreBtn.className = "fs-more";
      moreBtn.setAttribute("aria-label", `Actions for ${entry.name}`);
      moreBtn.textContent = "•••";
      moreBtn.addEventListener("click", () => openEntryActions(entry, rel));

      row.append(mainBtn, moreBtn);
      fsList.appendChild(row);
    }
  }

  function openEntryActions(entry, rel) {
    openSheet(entry.name, (body) => {
      if (!entry.is_dir) {
        const dlBtn = document.createElement("button");
        dlBtn.type = "button";
        dlBtn.className = "btn-primary";
        dlBtn.textContent = "Download";
        dlBtn.addEventListener("click", () => {
          closeSheet();
          const qs = new URLSearchParams({ root: fsState.root, path: rel });
          location.assign(`/api/fs/download?${qs.toString()}`);
        });
        body.appendChild(dlBtn);
      }

      if (entry.is_archive) {
        const exFolderBtn = document.createElement("button");
        exFolderBtn.type = "button";
        exFolderBtn.className = "btn-secondary";
        exFolderBtn.textContent = "Extract into folder";
        exFolderBtn.addEventListener("click", () => {
          closeSheet();
          void startExtract(rel, "folder");
        });

        const exHereBtn = document.createElement("button");
        exHereBtn.type = "button";
        exHereBtn.className = "btn-secondary";
        exHereBtn.textContent = "Extract here";
        exHereBtn.addEventListener("click", () => {
          closeSheet();
          void startExtract(rel, "here");
        });
        body.append(exFolderBtn, exHereBtn);
      }

      const renameBtn = document.createElement("button");
      renameBtn.type = "button";
      renameBtn.className = "btn-secondary";
      renameBtn.textContent = "Rename";
      renameBtn.addEventListener("click", () => openRenamePrompt(entry.name, rel));

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn-danger";
      delBtn.textContent = "Delete";
      delBtn.addEventListener("click", () => openDeleteConfirm(entry.name, rel, entry.is_dir));

      body.append(renameBtn, delBtn);
    });
  }

  function openRenamePrompt(currentName, rel) {
    openSheet(`Rename ${currentName}`, (body) => {
      const input = document.createElement("input");
      input.type = "text";
      input.className = "input-text";
      input.value = currentName;

      const saveBtn = document.createElement("button");
      saveBtn.type = "button";
      saveBtn.className = "btn-primary";
      saveBtn.textContent = "Save name";
      saveBtn.addEventListener("click", async () => {
        const nextName = input.value.trim();
        if (!nextName) return;
        try {
          await apiJson("/api/fs/rename", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ root: fsState.root, path: rel, new_name: nextName }),
          });
          closeSheet();
          await loadDir(fsState.root, fsState.path);
        } catch (err) {
          showFsError(err.message);
          closeSheet();
        }
      });

      body.append(input, saveBtn);
      input.focus();
      input.select();
    });
  }

  function openDeleteConfirm(name, rel, isDir) {
    openSheet(`Delete ${name}?`, (body) => {
      const note = document.createElement("p");
      note.className = "card-meta";
      note.textContent = isDir
        ? "This permanently deletes the folder and everything inside it."
        : "This permanently deletes the file from the console.";

      const confirmBtn = document.createElement("button");
      confirmBtn.type = "button";
      confirmBtn.className = "btn-danger";
      confirmBtn.textContent = "Confirm Delete";
      confirmBtn.addEventListener("click", async () => {
        try {
          await apiJson("/api/fs/delete", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ root: fsState.root, path: rel }),
          });
          closeSheet();
          await loadDir(fsState.root, fsState.path);
        } catch (err) {
          showFsError(err.message);
          closeSheet();
        }
      });

      body.append(note, confirmBtn);
    });
  }

  function updateExtractJobUI(job) {
    if (!job || (fsState.activeJobId && job.id !== fsState.activeJobId)) return;
    fsJobBanner.hidden = false;
    const pct = Number.isFinite(job.percent) ? job.percent : 0;
    fsJobPct.textContent = `${pct}%`;
    fsJobBar.style.width = `${pct}%`;

    if (job.status === "running") {
      fsJobLabel.textContent = `Extracting ${job.name} (${job.files_done}/${job.files_total || "?"})`;
      return;
    }

    if (fsState.jobPollTimer) {
      window.clearInterval(fsState.jobPollTimer);
      fsState.jobPollTimer = null;
    }
    fsState.activeJobId = "";

    if (job.status === "done") {
      fsJobLabel.textContent = `Extracted ${job.name} → ${job.target}`;
      void loadDir(fsState.root, fsState.path);
      window.setTimeout(() => {
        if (!fsState.activeJobId) fsJobBanner.hidden = true;
      }, 3500);
    } else {
      fsJobBanner.hidden = true;
      showFsError(job.error || "Extraction failed");
    }
  }

  async function startExtract(rel, mode) {
    showFsError("");
    try {
      const data = await apiJson("/api/fs/extract", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ root: fsState.root, path: rel, mode }),
      });
      const job = data.job;
      fsState.activeJobId = job.id;
      updateExtractJobUI(job);

      if (fsState.jobPollTimer) window.clearInterval(fsState.jobPollTimer);
      fsState.jobPollTimer = window.setInterval(async () => {
        if (!fsState.activeJobId) return;
        try {
          const poll = await apiJson(`/api/fs/jobs/${encodeURIComponent(fsState.activeJobId)}`);
          updateExtractJobUI(poll.job);
        } catch {
          // Ignore transient poll errors
        }
      }, 750);
    } catch (err) {
      showFsError(err.message);
    }
  }

  async function loadDir(rootId, relPath) {
    showFsError("");
    const qs = new URLSearchParams();
    if (rootId) qs.set("root", rootId);
    if (relPath) qs.set("path", relPath);
    try {
      const data = await apiJson(`/api/fs/list?${qs.toString()}`);
      fsState.root = data.root;
      fsState.path = data.path;
      fsState.roots = data.roots || [];
      fsState.loaded = true;

      renderRoots(fsState.roots, fsState.root);
      const activeRoot = fsState.roots.find((r) => r.id === fsState.root);
      fsDisk.textContent = data.disk
        ? `${formatBytes(data.disk.free_bytes)} free`
        : "—";
      renderBreadcrumbs(activeRoot ? activeRoot.label : fsState.root, fsState.path);
      renderEntries(data.entries || []);
    } catch (err) {
      showFsError(err.message);
    }
  }

  function uploadFiles(fileList) {
    if (!fileList || !fileList.length) return;
    showFsError("");
    const form = new FormData();
    for (const file of fileList) {
      form.append("file", file, file.name);
    }

    const qs = new URLSearchParams({ root: fsState.root, path: fsState.path });
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/fs/upload?${qs.toString()}`);

    fsUploadBanner.hidden = false;
    fsUploadLabel.textContent =
      fileList.length === 1 ? `Uploading ${fileList[0].name}` : `Uploading ${fileList.length} files`;
    fsUploadPct.textContent = "0%";
    fsUploadBar.style.width = "0%";

    xhr.upload.addEventListener("progress", (ev) => {
      if (!ev.lengthComputable) return;
      const pct = Math.min(100, Math.round((ev.loaded * 100) / ev.total));
      fsUploadPct.textContent = `${pct}%`;
      fsUploadBar.style.width = `${pct}%`;
    });

    xhr.addEventListener("load", () => {
      fsUploadBanner.hidden = true;
      fsUploadInput.value = "";
      if (xhr.status === 401) {
        location.reload();
        return;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        void loadDir(fsState.root, fsState.path);
      } else {
        let msg = `Upload failed (${xhr.status})`;
        try {
          const parsed = JSON.parse(xhr.responseText);
          if (parsed.error) msg = parsed.error;
        } catch {
          // keep fallback
        }
        showFsError(msg);
      }
    });

    xhr.addEventListener("error", () => {
      fsUploadBanner.hidden = true;
      fsUploadInput.value = "";
      showFsError("Upload connection failed");
    });

    xhr.send(form);
  }

  fsRootSelect.addEventListener("change", () => {
    void loadDir(fsRootSelect.value, "");
  });

  fsRefreshBtn.addEventListener("click", () => {
    void loadDir(fsState.root, fsState.path);
  });

  fsUploadBtn.addEventListener("click", () => {
    fsUploadInput.click();
  });

  fsUploadInput.addEventListener("change", () => {
    uploadFiles(fsUploadInput.files);
  });

  fsMkdirBtn.addEventListener("click", () => {
    openSheet("New Folder", (body) => {
      const input = document.createElement("input");
      input.type = "text";
      input.className = "input-text";
      input.placeholder = "Folder name";

      const createBtn = document.createElement("button");
      createBtn.type = "button";
      createBtn.className = "btn-primary";
      createBtn.textContent = "Create Folder";
      createBtn.addEventListener("click", async () => {
        const name = input.value.trim();
        if (!name) return;
        try {
          await apiJson("/api/fs/mkdir", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ root: fsState.root, path: fsState.path, name }),
          });
          closeSheet();
          await loadDir(fsState.root, fsState.path);
        } catch (err) {
          showFsError(err.message);
          closeSheet();
        }
      });

      body.append(input, createBtn);
      input.focus();
    });
  });

  function selectTab(name) {
    for (const btn of tabs) {
      btn.classList.toggle("active", btn.dataset.tab === name);
    }
    for (const [key, panel] of panels.entries()) {
      const active = key === name;
      panel.classList.toggle("active", active);
      panel.hidden = !active;
    }
    if (name === "files" && !fsState.loaded) {
      void loadDir(fsState.root, fsState.path);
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
        } else if (msg.type === "extract_job" && msg.job) {
          updateExtractJobUI(msg.job);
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
