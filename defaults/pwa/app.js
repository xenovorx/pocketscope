(() => {
  const hostLabel = document.getElementById("host-label");
  const connPill = document.getElementById("conn-pill");
  const statusBadge = document.getElementById("status-badge");
  const statusMsg = document.getElementById("status-message");
  const statusPort = document.getElementById("status-port");
  const statusClients = document.getElementById("status-clients");
  const statusLatency = document.getElementById("status-latency");
  const statusHeadline = document.getElementById("status-headline");
  const statusPowerBtn = document.getElementById("status-power-btn");
  const statusMeta = document.getElementById("status-meta");
  const logoutBtn = document.getElementById("logout-btn");
  const tabs = Array.from(document.querySelectorAll(".tab"));
  const panels = new Map(
    Array.from(document.querySelectorAll(".panel")).map((el) => [el.id.replace("tab-", ""), el])
  );

  // Files tab elements
  const fsRootSelect = document.getElementById("fs-root");
  const fsDisk = document.getElementById("fs-disk");
  const fsDiskMeter = document.getElementById("fs-disk-meter");
  const fsDiskBar = document.getElementById("fs-disk-bar");
  const fsBreadcrumbs = document.getElementById("fs-breadcrumbs");
  const fsUploadInput = document.getElementById("fs-upload-input");
  const fsUploadBtn = document.getElementById("fs-upload-btn");
  const fsMkdirBtn = document.getElementById("fs-mkdir-btn");
  const fsRefreshBtn = document.getElementById("fs-refresh-btn");
  const fsUploadBanner = document.getElementById("fs-upload-banner");
  const fsUploadLabel = document.getElementById("fs-upload-label");
  const fsUploadPct = document.getElementById("fs-upload-pct");
  const fsUploadBar = document.getElementById("fs-upload-bar");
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

  // Every open/close bumps the sheet generation: an async answer for a sheet
  // that was closed or replaced in the meantime checks sheetGuard() and stops.
  let sheetSeq = 0;
  function sheetGuard() {
    const id = sheetSeq;
    return () => id === sheetSeq;
  }

  function closeSheet() {
    sheetSeq += 1;
    sheetBackdrop.hidden = true;
    sheetBody.replaceChildren();
  }

  sheetClose.addEventListener("click", closeSheet);
  sheetBackdrop.addEventListener("click", (ev) => {
    if (ev.target === sheetBackdrop) closeSheet();
  });

  function openSheet(title, buildFn) {
    // The Jobs drawer sits above sheets: close it, or a sheet opened from a
    // job card (Pick the game file, Abort, Shortcut) stays hidden behind it.
    if (jobsState.open) closeJobs();
    sheetSeq += 1;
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
      const err = new Error(data.error || `Request failed (${res.status})`);
      err.status = res.status;
      err.data = data;
      throw err;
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
      const sep = document.createElement("span");
      sep.className = "crumb-sep";
      sep.setAttribute("aria-hidden", "true");
      sep.textContent = "›";
      fsBreadcrumbs.appendChild(sep);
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
          : entry.is_torrent
            ? "fs-badge tor"
            : "fs-badge";
      badge.textContent = entry.is_dir ? "DIR" : entry.is_archive ? "ARC" : entry.is_torrent ? "TOR" : "FILE";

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

      if (entry.protected) {
        const lock = document.createElement("span");
        lock.className = "fs-lock";
        lock.title = "Protected: Steam or Decky need this folder";
        lock.setAttribute("aria-label", "Protected folder");
        lock.innerHTML =
          '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.2" ' +
          'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="11" width="16" height="10" rx="2"/>' +
          '<path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>';
        nameEl.prepend(lock);
      }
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
      moreBtn.innerHTML =
        '<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor" aria-hidden="true">' +
        '<circle cx="5" cy="12" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="19" cy="12" r="2"/></svg>';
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
        dlBtn.textContent = "Save to phone";
        dlBtn.addEventListener("click", () => {
          closeSheet();
          const qs = new URLSearchParams({ root: fsState.root, path: rel });
          location.assign(`/api/fs/download?${qs.toString()}`);
        });
        body.appendChild(dlBtn);
      }

      if (entry.is_torrent) {
        const torBtn = document.createElement("button");
        torBtn.type = "button";
        torBtn.className = "btn-secondary";
        torBtn.textContent = "Download torrent";
        torBtn.addEventListener("click", () => {
          openDownloadSheet({ mode: "torrent", consoleTorrent: { root: fsState.root, path: rel, name: entry.name } });
        });
        body.appendChild(torBtn);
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

      if (entry.is_dir || GAME_EXT_RE.test(entry.name)) {
        body.appendChild(button("Add to Steam", "btn-secondary", () => openAddToSteamSheet(entry, rel)));
      }
      if (entry.protected) {
        body.appendChild(note("🔒 PocketScope protects this folder: Steam or Decky need it, so it can't be renamed or deleted here."));
        return;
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
      delBtn.addEventListener("click", () => openDeleteConfirm(entry.name, rel, entry.is_dir, fsState.root));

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

  // Delete: to the Trash by default (Undo for ~10 s); permanent on request
  // or when the drive can't hold a trash folder (``can_trash: false``).
  function openDeleteConfirm(name, rel, isDir, root, noTrashReason) {
    const what = isDir ? "the folder and everything inside it" : "the file";
    openSheet(`Delete ${name}?`, (body) => {
      const msg = el("div", "fs-meta");
      async function doDelete(permanent, btn) {
        btn.disabled = true;
        try {
          const res = await postJson("/api/fs/delete", { root, path: rel, permanent });
          closeSheet();
          await loadDir(fsState.root, fsState.path);
          if (!permanent && res.trash_id) showUndoToast(`Moved “${name}” to the Trash`, res.trash_id);
        } catch (err) {
          if (!permanent && err.data && err.data.can_trash === false) {
            openDeleteConfirm(name, rel, isDir, root, err.message);
            return;
          }
          btn.disabled = false;
          setNote(msg, err.message, true);
        }
      }
      if (noTrashReason) {
        const perm = button("Delete permanently", "btn-danger", () => doDelete(true, perm));
        body.append(
          el("p", "card-meta", `${noTrashReason}.`),
          el("p", "card-meta", `This permanently deletes ${what}; it can't be undone.`),
          perm,
          msg
        );
        return;
      }
      const trash = button("Move to Trash", "btn-primary", () => doDelete(false, trash));
      const perm = button("Delete permanently", "btn-danger", () => doDelete(true, perm));
      body.append(
        el("p", "card-meta", `Moves ${what} to the Trash: you can undo it, and Desktop Mode's file manager can restore it.`),
        trash,
        el("p", "card-meta", "Trash keeps the space in use; delete permanently to free space."),
        perm,
        msg
      );
    });
  }

  const undoToast = { el: null, timer: 0 };
  function hideUndoToast() {
    if (undoToast.el) undoToast.el.remove();
    undoToast.el = null;
    window.clearTimeout(undoToast.timer);
  }

  function showUndoToast(text, trashId) {
    hideUndoToast();
    const t = el("div", "toast");
    t.setAttribute("role", "status");
    const label = el("span", "toast-text", text);
    const undo = button("Undo", "toast-btn", async () => {
      undo.disabled = true;
      try {
        const res = await postJson("/api/fs/restore", { trash_id: trashId });
        hideUndoToast();
        if (fsState.loaded && res.root === fsState.root) await loadDir(fsState.root, fsState.path);
      } catch (err) {
        label.textContent = err.message;
        undo.hidden = true;
        window.clearTimeout(undoToast.timer);
        undoToast.timer = window.setTimeout(hideUndoToast, 4000);
      }
    });
    t.append(label, undo);
    document.body.appendChild(t);
    undoToast.el = t;
    undoToast.timer = window.setTimeout(hideUndoToast, 10000);
  }

  async function startExtract(rel, mode) {
    showFsError("");
    try {
      const data = await apiJson("/api/fs/extract", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ root: fsState.root, path: rel, mode }),
      });
      jobsState.watched.add(data.job.id);
      upsertJob(data.job);
    } catch (err) {
      showFsError(err.message);
    }
  }

  // ---------------------------------------------------------------------
  // Jobs drawer: background jobs live on the console (jobs.json), so the
  // phone can lock, reload or switch tabs and pick the state up again.
  // ---------------------------------------------------------------------
  const jobsPill = document.getElementById("jobs-pill");
  const jobsBackdrop = document.getElementById("jobs-backdrop");
  const jobsList = document.getElementById("jobs-list");
  const jobsClear = document.getElementById("jobs-clear");
  const jobsClose = document.getElementById("jobs-close");
  const jobsState = {
    jobs: new Map(),
    open: false,
    logs: new Map(), // job id -> <pre> element while its log is shown
    watched: new Set(), // jobs started from this page (errors also shown in Files)
    seen: new Set(), // finished jobs already looked at in the drawer
    cards: new Map(), // job id -> { el, key, fill, meta }
    pollTimer: null,
  };
  const ACTIVE = new Set(["queued", "running"]);
  const STATUS_LABEL = {
    queued: "Queued",
    running: "Running",
    done: "Done",
    error: "Failed",
    cancelled: "Cancelled",
    interrupted: "Interrupted",
    paused: "Paused",
  };
  const RESUMABLE = new Set(["paused", "interrupted", "error"]);
  const INSTALL_PENDING = new Set(["installing", "pick_exe"]);

  function formatSpeed(bps) {
    return bps > 0 ? `${formatBytes(bps)}/s` : "";
  }

  function formatEta(sec) {
    if (!Number.isFinite(sec) || sec <= 0) return "";
    if (sec < 60) return `${Math.round(sec)}s left`;
    if (sec < 3600) return `${Math.floor(sec / 60)}m ${Math.round(sec % 60)}s left`;
    return `${Math.floor(sec / 3600)}h ${Math.floor((sec % 3600) / 60)}m left`;
  }

  function formatAgo(ts) {
    if (!ts) return "";
    const sec = Math.max(0, Date.now() / 1000 - ts);
    if (sec < 60) return "just now";
    if (sec < 3600) return `${Math.floor(sec / 60)} min ago`;
    if (sec < 86400) return `${Math.floor(sec / 3600)} h ago`;
    return new Date(ts * 1000).toLocaleDateString();
  }

  // "Clear finished" must never throw away a download that can still be
  // resumed (paused, or interrupted/failed with its partial data kept).
  function clearable(job) {
    const m = job.meta || {};
    if (job.kind === "steam_install" && INSTALL_PENDING.has(m.stage)) return false; // still needs Finish / Abort
    return !ACTIVE.has(job.status) && job.status !== "paused" && !m.resumable;
  }

  function sortedJobs() {
    return Array.from(jobsState.jobs.values()).sort((a, b) => {
      // Same order as the console: active, paused, finished.
      const group = (j) => (ACTIVE.has(j.status) ? 0 : j.status === "paused" ? 1 : 2);
      const aa = group(a);
      const bb = group(b);
      return aa - bb || (b.created_at || 0) - (a.created_at || 0);
    });
  }

  function onJobFinished(job, prev) {
    if (!prev || !ACTIVE.has(prev.status) || ACTIVE.has(job.status)) return;
    if (job.status === "done" && fsState.loaded && job.root === fsState.root) {
      void loadDir(fsState.root, fsState.path);
    }
    if (job.status === "error" && jobsState.watched.has(job.id)) {
      showFsError(`${job.title}: ${job.error || "failed"}`);
    }
    jobsState.watched.delete(job.id);
  }

  function upsertJob(job) {
    const prev = jobsState.jobs.get(job.id);
    jobsState.jobs.set(job.id, job);
    onJobFinished(job, prev);
    renderJobs();
    const pre = jobsState.logs.get(job.id);
    if (pre && prev && prev.status !== job.status) void loadJobLog(job.id, pre);
  }

  async function loadJobs() {
    try {
      const data = await apiJson("/api/jobs");
      const seen = new Set();
      for (const job of data.jobs || []) {
        seen.add(job.id);
        const prev = jobsState.jobs.get(job.id);
        jobsState.jobs.set(job.id, job);
        onJobFinished(job, prev);
      }
      for (const id of Array.from(jobsState.jobs.keys())) {
        if (!seen.has(id)) jobsState.jobs.delete(id);
      }
      renderJobs();
    } catch {
      // Offline: the WS reconnect calls this again
    }
  }

  function updateJobsPoll(activeCount) {
    // Pushes come over the WebSocket; poll only while it is down and a job runs.
    const wsDown = !ws || ws.readyState !== WebSocket.OPEN;
    const want = activeCount > 0 && wsDown && document.visibilityState === "visible";
    if (want && !jobsState.pollTimer) {
      jobsState.pollTimer = window.setInterval(() => void loadJobs(), 2000);
    } else if (!want && jobsState.pollTimer) {
      window.clearInterval(jobsState.pollTimer);
      jobsState.pollTimer = null;
    }
  }

  function renderJobsPill(jobs) {
    const active = jobs.filter((j) => ACTIVE.has(j.status));
    updateJobsPoll(active.length);
    if (!jobs.length) {
      jobsPill.hidden = true;
      return;
    }
    jobsPill.hidden = false;
    const failed = jobs.some((j) => j.status === "error" && !jobsState.seen.has(j.id));
    if (active.length === 1) {
      jobsPill.textContent = (active[0].meta || {}).indeterminate ? "Jobs …" : `Jobs ${active[0].percent || 0}%`;
    } else if (active.length > 1) {
      jobsPill.textContent = `Jobs ${active.length}`;
    } else {
      jobsPill.textContent = "Jobs";
    }
    jobsPill.className = `pill pill-jobs${active.length ? " pill-jobs-active" : ""}${failed ? " pill-jobs-failed" : ""}`;
    jobsPill.setAttribute("aria-label", `${active.length} active job(s)`);
  }

  function jobButton(label, cls, onClick) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = cls;
    btn.textContent = label;
    btn.addEventListener("click", onClick);
    return btn;
  }

  async function loadJobLog(id, pre) {
    try {
      const data = await apiJson(`/api/jobs/${encodeURIComponent(id)}/log?tail=200`);
      pre.textContent = (data.lines || []).join("\n") || "(no output)";
      pre.scrollTop = pre.scrollHeight;
    } catch (err) {
      pre.textContent = err.message;
    }
  }

  function jobMetaText(job) {
    const bits = [];
    if (ACTIVE.has(job.status)) {
      if (!(job.meta || {}).indeterminate) bits.push(`${job.percent || 0}%`);
      if (job.detail) bits.push(job.detail);
      if (job.bytes_total) bits.push(`${formatBytes(job.bytes_done || 0)} / ${formatBytes(job.bytes_total)}`);
      const sp = formatSpeed(job.speed_bps);
      if (sp) bits.push(sp);
      const eta = formatEta(job.eta_s);
      if (eta) bits.push(eta);
    } else {
      if ((job.status === "done" || (job.meta || {}).stage === "aborted") && job.detail) bits.push(job.detail);
      if (RESUMABLE.has(job.status) && (job.meta || {}).resumable && job.bytes_done) {
        bits.push(job.bytes_total ? `${formatBytes(job.bytes_done)} / ${formatBytes(job.bytes_total)}` : formatBytes(job.bytes_done));
      }
      bits.push(formatAgo(job.finished_at || job.updated_at));
    }
    return bits.filter(Boolean).join(" · ");
  }

  function cardKey(job) {
    const m = job.meta || {};
    return `${job.status}|${jobsState.logs.has(job.id) ? 1 : 0}|${m.pausable ? 1 : 0}${m.resumable ? 1 : 0}|${m.stage || ""}`;
  }

  function renderJobCard(job) {
    const card = document.createElement("div");
    card.className = `job-card job-${job.status}`;
    const active = ACTIVE.has(job.status);

    const head = document.createElement("div");
    head.className = "job-head";
    const title = document.createElement("span");
    title.className = "job-title";
    title.textContent = job.title;
    const chip = document.createElement("span");
    chip.className = `job-chip job-chip-${job.status}`;
    const needsYou = job.kind === "steam_install" && !active && INSTALL_PENDING.has((job.meta || {}).stage);
    chip.textContent = needsYou ? "Needs you" : STATUS_LABEL[job.status] || job.status;
    head.append(title, chip);
    card.appendChild(head);

    let fill = null;
    if (active) {
      const track = document.createElement("div");
      track.className = (job.meta || {}).indeterminate ? "progress-track indeterminate" : "progress-track";
      fill = document.createElement("div");
      fill.className = "progress-fill";
      fill.style.width = `${job.percent || 0}%`;
      track.appendChild(fill);
      card.appendChild(track);
    }

    const metaEl = document.createElement("div");
    metaEl.className = "job-meta";
    metaEl.textContent = jobMetaText(job);
    card.appendChild(metaEl);

    if (job.error && !active && job.status !== "cancelled") {
      const err = document.createElement("div");
      err.className = "job-error";
      err.textContent = job.error;
      card.appendChild(err);
    }

    const actions = document.createElement("div");
    actions.className = "job-actions";
    const meta = job.meta || {};
    const jobAction = (label, cls, url) =>
      jobButton(label, cls, async (ev) => {
        const btn = ev.currentTarget; // gone after the await
        btn.disabled = true;
        try {
          const data = await apiJson(url, { method: "POST" });
          if (data.job) upsertJob(data.job);
        } catch (err) {
          btn.disabled = false;
          showJobsToast(err.message);
        }
      });
    const jid = encodeURIComponent(job.id);
    if (active && meta.pausable) {
      actions.appendChild(jobAction("Pause", "btn-secondary", `/api/downloads/${jid}/pause`));
    }
    if (!active && meta.resumable && RESUMABLE.has(job.status)) {
      actions.appendChild(jobAction("Resume", "btn-primary", `/api/downloads/${jid}/resume`));
    }
    if (active) {
      actions.appendChild(jobAction("Cancel", "btn-danger", `/api/jobs/${jid}/cancel`));
    }
    if (job.kind === "steam_install" && !active && INSTALL_PENDING.has(meta.stage)) {
      actions.appendChild(jobButton("Pick the game file", "btn-primary", () => openInstallFinishSheet(job)));
      actions.appendChild(jobButton("Abort", "btn-danger", () => openInstallAbortSheet(job)));
    }
    if (job.kind === "steam_install" && meta.stage === "finished" && meta.appid) {
      actions.appendChild(jobButton("Shortcut", "btn-secondary", () => openShortcutSheet({ appid: meta.appid, name: meta.name })));
    }
    if (job.root) {
      actions.appendChild(
        jobButton("Open folder", "btn-secondary", () => {
          closeJobs();
          fsState.loaded = true;
          selectTab("files");
          // Extract jobs: path = the archive (open its folder). Downloads:
          // path/target are the destination folder already.
          const folder = job.kind === "extract" && job.status !== "done" ? parentPath(job.path) : job.target;
          void loadDir(job.root, folder);
        })
      );
    }
    const logBtn = jobButton(jobsState.logs.has(job.id) ? "Hide log" : "Log", "btn-secondary", () => {
      if (jobsState.logs.has(job.id)) jobsState.logs.delete(job.id);
      else jobsState.logs.set(job.id, document.createElement("pre"));
      renderJobs();
      const pre = jobsState.logs.get(job.id);
      if (pre) void loadJobLog(job.id, pre);
    });
    actions.appendChild(logBtn);
    if (!active && !meta.keep) {
      actions.appendChild(
        jobButton("Remove", "btn-ghost", async () => {
          try {
            await apiJson(`/api/jobs/${encodeURIComponent(job.id)}`, { method: "DELETE" });
            jobsState.jobs.delete(job.id);
            jobsState.logs.delete(job.id);
            renderJobs();
          } catch (err) {
            showJobsToast(err.message);
          }
        })
      );
    }
    card.appendChild(actions);

    const pre = jobsState.logs.get(job.id);
    if (pre) {
      pre.className = "job-log";
      if (!pre.textContent) pre.textContent = "Loading…";
      card.appendChild(pre);
    }
    return { el: card, key: cardKey(job), fill, meta: metaEl };
  }

  function parentPath(rel) {
    if (!rel) return "";
    const idx = rel.lastIndexOf("/");
    return idx === -1 ? "" : rel.slice(0, idx);
  }

  function showJobsToast(msg, info) {
    const note = document.createElement("div");
    note.className = info ? "job-note" : "job-error";
    note.textContent = msg;
    jobsList.before(note);
    window.setTimeout(() => note.remove(), info ? 9000 : 4000);
  }

  // "Needs you": a slim bar under the top bar, on every tab, while a game
  // installer runs or waits for the game file to be picked.
  const needsBanner = document.getElementById("needs-banner");
  function renderNeedsBanner(jobs) {
    const pending = jobs.filter((j) => j.kind === "steam_install" && INSTALL_PENDING.has((j.meta || {}).stage));
    // Waiting for the user beats "still running".
    const waiting = (j) => (j.meta || {}).stage === "pick_exe" || !ACTIVE.has(j.status);
    const job = pending.find(waiting) || pending[0];
    if (!job) {
      needsBanner.hidden = true;
      needsBanner.onclick = null;
      return;
    }
    const name = (job.meta || {}).name || job.title;
    if (waiting(job)) {
      const what = (job.meta || {}).stage === "pick_exe" ? "the installer finished" : "the installer stopped";
      needsBanner.textContent = `${name}: ${what}. Pick the game file →`;
      needsBanner.classList.add("needs-act");
      needsBanner.onclick = () => openInstallFinishSheet(jobsState.jobs.get(job.id) || job);
    } else {
      needsBanner.textContent = `${name}: the installer is running on the PC`;
      needsBanner.classList.remove("needs-act");
      needsBanner.onclick = openJobs;
    }
    needsBanner.hidden = false;
  }

  function renderJobs() {
    const jobs = sortedJobs();
    renderNeedsBanner(jobs);
    // Mark finished jobs seen first, so an open drawer clears the red pill now.
    if (jobsState.open) for (const job of jobs) if (!ACTIVE.has(job.status)) jobsState.seen.add(job.id);
    renderJobsPill(jobs);
    if (!jobsState.open) return;
    jobsClear.hidden = !jobs.some(clearable);
    if (!jobs.length) {
      jobsState.cards.clear();
      const empty = document.createElement("div");
      empty.className = "fs-empty";
      empty.textContent = "No jobs yet. Extractions, downloads and game installers show up here.";
      jobsList.replaceChildren(empty);
      return;
    }
    // Update cards in place so a tap on Cancel isn't lost to a redraw.
    const order = [];
    for (const job of jobs) {
      let card = jobsState.cards.get(job.id);
      if (card && card.key === cardKey(job)) {
        if (card.fill) card.fill.style.width = `${job.percent || 0}%`;
        card.meta.textContent = jobMetaText(job);
      } else {
        card = renderJobCard(job);
        const old = jobsState.cards.get(job.id);
        if (old && old.el.parentNode === jobsList) old.el.replaceWith(card.el);
        jobsState.cards.set(job.id, card);
      }
      order.push(card.el);
    }
    for (const id of Array.from(jobsState.cards.keys())) {
      if (!jobsState.jobs.has(id)) jobsState.cards.delete(id);
    }
    const current = Array.from(jobsList.children);
    if (current.length !== order.length || current.some((el, i) => el !== order[i])) {
      jobsList.replaceChildren(...order);
    }
  }

  function openJobs() {
    jobsState.open = true;
    jobsBackdrop.hidden = false;
    renderJobs();
    renderJobsPill(sortedJobs());
  }

  function closeJobs() {
    jobsState.open = false;
    jobsBackdrop.hidden = true;
    jobsState.logs.clear();
    jobsState.cards.clear();
    jobsList.replaceChildren();
  }

  jobsPill.addEventListener("click", openJobs);
  jobsClose.addEventListener("click", closeJobs);
  jobsBackdrop.addEventListener("click", (ev) => {
    if (ev.target === jobsBackdrop) closeJobs();
  });
  jobsClear.addEventListener("click", async () => {
    const finished = sortedJobs().filter(clearable);
    for (const job of finished) {
      try {
        await apiJson(`/api/jobs/${encodeURIComponent(job.id)}`, { method: "DELETE" });
        jobsState.jobs.delete(job.id);
        jobsState.logs.delete(job.id);
      } catch {
        // Keep it listed if the console refused
      }
    }
    renderJobs();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") void loadJobs();
    else updateJobsPoll(0);
  });

  // ---------------------------------------------------------------------
  // Downloads (link / .torrent / magnet) and Settings sheets
  // ---------------------------------------------------------------------
  const fsDownloadBtn = document.getElementById("fs-download-btn");
  const settingsBtn = document.getElementById("settings-btn");
  const canPaste = Boolean(window.isSecureContext && navigator.clipboard && navigator.clipboard.readText);

  function button(label, cls, onClick) {
    const b = el("button", cls, label);
    b.type = "button";
    if (onClick) b.addEventListener("click", onClick);
    return b;
  }

  function textInput(placeholder, type = "text") {
    const i = el("input", "input-text");
    i.type = type;
    i.placeholder = placeholder;
    i.autocapitalize = "off";
    i.autocomplete = "off";
    i.spellcheck = false;
    return i;
  }

  function labelled(text, control) {
    const wrap = el("div", "dl-field");
    wrap.append(el("span", "dl-label", text), control);
    return wrap;
  }

  function checkRow(text, checked) {
    const lab = el("label", "in-check");
    const box = el("input");
    box.type = "checkbox";
    box.checked = Boolean(checked);
    lab.append(box, document.createTextNode(` ${text}`));
    return { lab, box };
  }

  function rootLabel(rootId) {
    const r = fsState.roots.find((x) => x.id === rootId);
    return r ? r.label : rootId || "Root";
  }

  function folderPicker(dest, onChange) {
    // Browse folders; the folder shown is the destination.
    const wrap = el("div", "dl-picker");
    const head = el("div", "dl-picker-head");
    const rootSel = el("select", "select");
    for (const r of fsState.roots) {
      const opt = el("option", "", r.label);
      opt.value = r.id;
      opt.selected = r.id === dest.root;
      rootSel.appendChild(opt);
    }
    const up = button("↑ Up", "btn-ghost");
    head.append(rootSel, up);
    const list = el("div", "dl-picker-list");
    wrap.append(head, list);

    async function show() {
      list.replaceChildren(el("div", "fs-meta", "Loading…"));
      try {
        const qs = new URLSearchParams({ root: dest.root, path: dest.path });
        const data = await apiJson(`/api/fs/list?${qs.toString()}`);
        dest.free = data.disk ? data.disk.free_bytes : null;
        const dirs = (data.entries || []).filter((e) => e.is_dir);
        list.replaceChildren();
        if (!dirs.length) list.appendChild(el("div", "fs-meta", "No subfolders."));
        for (const d of dirs) {
          list.appendChild(
            button(`📁 ${d.name}`, "dl-folder", () => {
              dest.path = joinRelPath(dest.path, d.name);
              onChange();
              void show();
            })
          );
        }
      } catch (err) {
        list.replaceChildren(el("div", "job-error", err.message));
      }
      up.disabled = !dest.path;
    }
    rootSel.addEventListener("change", () => {
      dest.root = rootSel.value;
      dest.path = "";
      onChange();
      void show();
    });
    up.addEventListener("click", () => {
      dest.path = parentPath(dest.path);
      onChange();
      void show();
    });
    return { el: wrap, show };
  }

  function openDownloadSheet(opts = {}) {
    const dest = { root: fsState.root, path: fsState.path, free: null };
    let mode = opts.mode || "url";
    let torrentFile = null; // a .torrent picked on the phone
    let inspected = null;
    const consoleTorrent = opts.consoleTorrent || null;

    openSheet(consoleTorrent ? `Download ${consoleTorrent.name}` : "Get a file from a link or torrent", (body) => {
      const seg = el("div", "seg");
      const segBtns = new Map();
      if (!consoleTorrent) {
        for (const [key, label] of [["url", "Link"], ["torrent", ".torrent"], ["magnet", "Magnet"]]) {
          const b = button(label, "seg-btn", () => setMode(key));
          segBtns.set(key, b);
          seg.appendChild(b);
        }
      }

      // Link
      const urlInput = textInput("https://…", "url");
      urlInput.inputMode = "url";
      const urlRow = el("div", "dl-row");
      urlRow.appendChild(urlInput);
      const nameInput = textInput("Keep the server's name");
      const urlBox = el("div", "dl-box");
      urlBox.append(labelled("Link", urlRow), labelled("Save as (optional)", nameInput));

      // Magnet
      const magInput = el("textarea", "input-text in-textarea");
      magInput.rows = 3;
      magInput.placeholder = "magnet:?xt=urn:btih:…";
      magInput.spellcheck = false;
      magInput.autocapitalize = "off";
      const magRow = el("div", "dl-row");
      magRow.appendChild(magInput);
      const magBox = el("div", "dl-box");
      magBox.append(
        labelled("Magnet link", magRow),
        el("p", "in-hint", "Its file list arrives from peers: every file is downloaded, and paths and free space are checked then.")
      );

      if (canPaste) {
        for (const [row, inputEl] of [[urlRow, urlInput], [magRow, magInput]]) {
          row.appendChild(
            button("Paste", "btn-secondary", async () => {
              try {
                inputEl.value = (await navigator.clipboard.readText()).trim();
              } catch {
                // Permission refused: long-press paste still works
              }
            })
          );
        }
      }

      // .torrent
      const torBox = el("div", "dl-box");
      const torInput = el("input");
      torInput.type = "file";
      torInput.accept = ".torrent,application/x-bittorrent";
      torInput.hidden = true;
      const torPick = button("Choose .torrent file…", "btn-secondary", () => torInput.click());
      const torInfo = el("div", "fs-meta");
      const torFiles = el("div", "dl-files");
      torBox.append(torInput, torPick, torInfo, torFiles);
      if (consoleTorrent) torPick.hidden = true;

      // Destination
      const destText = el("span", "dl-dest-text");
      const destChange = button("Change", "btn-ghost");
      const destRow = el("div", "dl-dest");
      destRow.append(destText, destChange);
      const picker = folderPicker(dest, () => {
        renderDest();
        if (inspected) void runInspect();
      });
      picker.el.hidden = true;
      destChange.addEventListener("click", () => {
        picker.el.hidden = !picker.el.hidden;
        destChange.textContent = picker.el.hidden ? "Change" : "Done";
        if (!picker.el.hidden) void picker.show();
      });
      function renderDest() {
        destText.textContent = `${rootLabel(dest.root)}${dest.path ? ` / ${dest.path}` : ""}`;
      }
      renderDest();

      // Options
      const exSel = el("select", "select");
      for (const [v, t] of [["", "Don't extract"], ["folder", "Extract archives into a folder"], ["here", "Extract archives here"]]) {
        const o = el("option", "", t);
        o.value = v;
        exSel.appendChild(o);
      }
      const del = checkRow("Delete the archive after it extracted", false);
      del.box.disabled = true;
      exSel.addEventListener("change", () => {
        del.box.disabled = !exSel.value;
        if (!exSel.value) del.box.checked = false;
      });

      const err = el("div", "job-error");
      err.hidden = true;
      const startBtn = button("Start download", "btn-primary");

      body.append(seg, urlBox, torBox, magBox, labelled("Save to", destRow), picker.el,
        labelled("After download", exSel), del.lab, err, startBtn);

      function showErr(msg) {
        err.textContent = msg || "";
        err.hidden = !msg;
      }

      function setMode(next) {
        mode = next;
        for (const [k, b] of segBtns) b.classList.toggle("active", k === mode);
        urlBox.hidden = mode !== "url";
        torBox.hidden = mode !== "torrent";
        magBox.hidden = mode !== "magnet";
        showErr("");
        updateStart();
      }

      function selected() {
        if (!inspected) return [];
        return Array.from(torFiles.querySelectorAll("input[type=checkbox][data-index]"))
          .filter((b) => b.checked)
          .map((b) => Number(b.dataset.index));
      }

      function updateStart() {
        if (mode !== "torrent") {
          startBtn.disabled = false;
          return;
        }
        if (!inspected) {
          startBtn.disabled = true;
          return;
        }
        const chosen = new Set(selected());
        const size = inspected.files.filter((f) => chosen.has(f.index)).reduce((a, f) => a + f.size, 0);
        const free = inspected.free_bytes - (inspected.headroom_bytes || 0);
        torInfo.textContent = `${inspected.name} · ${chosen.size}/${inspected.files.length} files · ${formatBytes(size)} of ${formatBytes(inspected.total_size)} · ${formatBytes(inspected.free_bytes)} free`;
        torInfo.classList.toggle("dl-warn", size > free);
        startBtn.disabled = chosen.size === 0 || size > free || !inspected.aria2c;
        if (!inspected.aria2c) showErr("aria2c isn't installed on the console, so torrents can't run yet.");
      }

      function renderFiles() {
        torFiles.replaceChildren();
        if (!inspected) return;
        if (inspected.files.length > 1) {
          const all = checkRow("All files", true);
          all.box.addEventListener("change", () => {
            for (const b of torFiles.querySelectorAll("input[data-index]")) b.checked = all.box.checked;
            updateStart();
          });
          torFiles.appendChild(all.lab);
        }
        for (const f of inspected.files) {
          const row = checkRow(`${f.path} (${formatBytes(f.size)})`, true);
          row.box.dataset.index = String(f.index);
          row.box.hidden = inspected.files.length === 1;
          row.lab.classList.add("dl-file");
          row.box.addEventListener("change", updateStart);
          torFiles.appendChild(row.lab);
        }
        updateStart();
      }

      async function runInspect() {
        showErr("");
        torInfo.textContent = "Reading torrent…";
        try {
          let data;
          if (consoleTorrent) {
            data = await apiJson("/api/downloads/torrent/inspect", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ src_root: consoleTorrent.root, src_path: consoleTorrent.path, root: dest.root, path: dest.path }),
            });
          } else {
            const form = new FormData();
            form.append("torrent", torrentFile, torrentFile.name);
            form.append("options", JSON.stringify({ root: dest.root, path: dest.path }));
            data = await apiJson("/api/downloads/torrent/inspect", { method: "POST", body: form });
          }
          const keep = inspected ? new Set(selected()) : null;
          inspected = data;
          renderFiles();
          if (keep) {
            for (const b of torFiles.querySelectorAll("input[data-index]")) b.checked = keep.has(Number(b.dataset.index));
            updateStart();
          }
        } catch (e) {
          inspected = null;
          torInfo.textContent = "";
          torFiles.replaceChildren();
          showErr(e.message);
          updateStart();
        }
      }

      torInput.addEventListener("change", () => {
        torrentFile = torInput.files && torInput.files[0];
        inspected = null;
        if (torrentFile) void runInspect();
      });

      startBtn.addEventListener("click", async () => {
        showErr("");
        const common = { root: dest.root, path: dest.path, auto_extract: exSel.value, delete_archive: del.box.checked };
        let req;
        if (mode === "url") {
          const url = urlInput.value.trim();
          if (!url) return showErr("Paste a link first.");
          req = ["/api/downloads/url", { ...common, url, filename: nameInput.value.trim() }];
        } else if (mode === "magnet") {
          const magnet = magInput.value.trim();
          if (!magnet) return showErr("Paste a magnet link first.");
          req = ["/api/downloads/torrent", { ...common, magnet }];
        } else {
          if (!inspected) return showErr("Choose a .torrent file first.");
          const sel = selected();
          const options = { ...common, select: sel.length === inspected.files.length ? [] : sel };
          if (consoleTorrent) {
            req = ["/api/downloads/torrent", { ...options, src_root: consoleTorrent.root, src_path: consoleTorrent.path }];
          } else {
            const form = new FormData();
            form.append("torrent", torrentFile, torrentFile.name);
            form.append("options", JSON.stringify(options));
            req = ["/api/downloads/torrent", null, form];
          }
        }
        startBtn.disabled = true;
        try {
          const [url, json, form] = req;
          const data = await apiJson(url, form
            ? { method: "POST", body: form }
            : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(json) });
          closeSheet();
          jobsState.watched.add(data.job.id);
          upsertJob(data.job);
          openJobs();
        } catch (e) {
          startBtn.disabled = false;
          showErr(e.message);
        }
      });

      setMode(mode);
      if (consoleTorrent) void runInspect();
      else if (mode === "url") urlInput.focus();
    });
  }

  function openSettingsSheet() {
    openSheet("Settings", (body) => {
      const status = el("p", "card-meta", "Loading…");
      body.appendChild(status);
      void (async () => {
        let data;
        try {
          data = await apiJson("/api/settings");
        } catch (e) {
          status.textContent = e.message;
          return;
        }
        const st = data.settings || {};
        const dlInfo = data.downloads || {};
        status.textContent = [
          dlInfo.aria2c ? "aria2c found: torrents and magnets work" : "aria2c not installed: torrents and magnets won't run",
          dlInfo.gaming ? `game running, downloads capped at ${dlInfo.limit_kbps} KB/s` : "",
        ].filter(Boolean).join(" · ");
        const inhibit = checkRow("Keep the console awake while a job runs", st.inhibit_sleep);
        const seed = checkRow("Seed torrents after downloading (until ratio 1.0 or 2 h)", st.allow_seeding);
        const speed = textInput("0 = unlimited", "number");
        speed.min = "0";
        speed.value = String(st.speed_limit_kbps || 0);
        const throttle = checkRow("Slow downloads down while a game runs", st.throttle_while_gaming);
        const cap = textInput("KB/s", "number");
        cap.min = "64";
        cap.value = String(st.throttle_limit_kbps || 5120);
        cap.disabled = !throttle.box.checked;
        throttle.box.addEventListener("change", () => (cap.disabled = !throttle.box.checked));
        const sgdbKey = textInput(st.steamgriddb_api_key_set ? "Key saved (type a new one to replace it)" : "Paste your API key", "password");
        const sgdbClear = checkRow("Remove the saved key", false);
        sgdbClear.lab.hidden = !st.steamgriddb_api_key_set;
        const hidden = checkRow("Show hidden files (for experts)", st.show_hidden_files);
        const hiddenNote = note("Hidden files are the system's own settings and caches (names that start with a dot).");
        const trashInfo = note("Trash: checking size…");
        const emptyBtn = button("Empty trash", "btn-secondary", () => {
          if (emptyBtn.dataset.confirm !== "1") {
            emptyBtn.dataset.confirm = "1";
            emptyBtn.className = "btn-danger";
            emptyBtn.textContent = "Tap again: delete everything in the Trash for good";
            return;
          }
          emptyBtn.disabled = true;
          void (async () => {
            try {
              const r = await postJson("/api/fs/trash/empty", {});
              setNote(trashInfo, r.errors ? `Emptied, but ${r.errors} item(s) could not be removed.` : "Trash emptied.");
            } catch (e) {
              setNote(trashInfo, e.message, true);
            }
            emptyBtn.dataset.confirm = "";
            emptyBtn.className = "btn-secondary";
            emptyBtn.textContent = "Empty trash";
            void refreshTrash(false);
          })();
        });
        emptyBtn.disabled = true;
        const guard = sheetGuard();
        async function refreshTrash(setText = true) {
          try {
            const t = await apiJson("/api/fs/trash");
            if (!guard()) return;
            if (setText) {
              setNote(
                trashInfo,
                t.items ? `Trash: ${t.items} item${t.items === 1 ? "" : "s"}, ${formatBytes(t.size)} in use.` : "Trash is empty."
              );
            }
            emptyBtn.disabled = !t.items;
          } catch (e) {
            if (guard()) setNote(trashInfo, e.message, true);
          }
        }
        void refreshTrash();
        const msg = el("div", "fs-meta");
        const save = button("Save", "btn-primary", async () => {
          save.disabled = true;
          msg.textContent = "";
          const payload = {
            show_hidden_files: hidden.box.checked,
            inhibit_sleep: inhibit.box.checked,
            allow_seeding: seed.box.checked,
            speed_limit_kbps: Number(speed.value) || 0,
            throttle_while_gaming: throttle.box.checked,
            throttle_limit_kbps: Number(cap.value) || 5120,
          };
          if (sgdbClear.box.checked) payload.steamgriddb_api_key = "";
          else if (sgdbKey.value.trim()) payload.steamgriddb_api_key = sgdbKey.value.trim();
          try {
            const res = await apiJson("/api/settings", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(payload),
            });
            const set = Boolean((res.settings || {}).steamgriddb_api_key_set);
            sgdbKey.value = "";
            sgdbKey.placeholder = set ? "Key saved (type a new one to replace it)" : "Paste your API key";
            sgdbClear.box.checked = false;
            sgdbClear.lab.hidden = !set;
            steamState.status = null;
            msg.textContent = "Saved.";
            if (Boolean(st.show_hidden_files) !== hidden.box.checked) {
              st.show_hidden_files = hidden.box.checked;
              if (fsState.loaded) void loadDir(fsState.root, fsState.path);
            }
          } catch (e) {
            msg.textContent = e.message;
          }
          save.disabled = false;
        });
        body.append(
          el("div", "card-kicker", "Files"),
          hidden.lab,
          hiddenNote,
          trashInfo,
          emptyBtn,
          el("div", "card-kicker", "Jobs"),
          inhibit.lab,
          el("div", "card-kicker", "Downloads"),
          labelled("Speed limit (KB/s, 0 = unlimited)", speed),
          throttle.lab,
          labelled("Limit while a game runs (KB/s)", cap),
          seed.lab,
          el("div", "card-kicker", "Steam artwork"),
          labelled("SteamGridDB API key (optional, from steamgriddb.com → Preferences → API)", sgdbKey),
          sgdbClear.lab,
          save,
          msg
        );
      })();
    });
  }

  // ---------------------------------------------------------------------
  // Steam: Add to Steam, Windows installers, prefixes, SteamGridDB artwork
  // ---------------------------------------------------------------------
  const JSON_HDR = { "Content-Type": "application/json" };
  const GAME_EXT_RE = /\.(exe|appimage|sh|x86_64|x86)$/i;
  const EXE_RE = /\.exe$/i;
  const steamState = { status: null, tools: null };
  const ART_KINDS = [
    ["capsule", "Portrait"],
    ["wide", "Wide"],
    ["hero", "Hero"],
    ["logo", "Logo"],
    ["icon", "Icon"],
  ];

  async function steamStatus(force) {
    if (!steamState.status || force) steamState.status = await apiJson("/api/steam/status");
    return steamState.status;
  }

  async function compatTools() {
    if (!steamState.tools) steamState.tools = await apiJson("/api/steam/compat-tools");
    return steamState.tools;
  }

  async function ensureRoots() {
    // Pickers need the Files roots, also when Files was never opened.
    if (fsState.roots.length) return;
    const data = await apiJson("/api/fs/list");
    fsState.roots = data.roots || [];
  }

  function defaultDest() {
    return { root: fsState.root || (fsState.roots[0] || {}).id || "", path: fsState.root ? fsState.path || "" : "" };
  }

  function postJson(url, payload) {
    return apiJson(url, { method: "POST", headers: JSON_HDR, body: JSON.stringify(payload || {}) });
  }

  function note(text, cls = "fs-meta") {
    return el("div", cls, text);
  }

  function setNote(node, text, isError) {
    node.textContent = text;
    node.className = isError ? "job-error" : "fs-meta";
  }

  function openInFiles(root, path) {
    closeSheet();
    if (jobsState.open) closeJobs();
    fsState.loaded = true;
    selectTab("files");
    void loadDir(root, path);
  }

  function candidateList(cands, onSelect) {
    const list = el("div", "st-cands");
    const group = `st-cand-${Math.random().toString(36).slice(2)}`;
    cands.forEach((c, i) => {
      const row = el("label", "st-cand");
      const radio = el("input");
      radio.type = "radio";
      radio.name = group;
      radio.checked = i === 0;
      radio.addEventListener("change", () => {
        if (radio.checked) onSelect(i);
      });
      const badge = el("span", `fs-badge ${c.kind === "windows" ? "win" : "lin"}`, c.kind === "windows" ? "WIN" : "LINUX");
      const text = el("span", "st-cand-text");
      text.append(
        el("span", "st-cand-name", c.rel || c.name),
        el("span", "fs-meta", [formatBytes(c.size), c.installer ? "looks like an installer" : ""].filter(Boolean).join(" · "))
      );
      row.append(radio, badge, text);
      list.appendChild(row);
    });
    return list;
  }

  function filePicker(dest, accept, onPick) {
    // Browse folders and pick one file that ``accept(name)`` allows.
    const wrap = el("div", "dl-picker");
    const head = el("div", "dl-picker-head");
    const rootSel = el("select", "select");
    for (const r of fsState.roots) {
      const opt = el("option", "", r.label);
      opt.value = r.id;
      opt.selected = r.id === dest.root;
      rootSel.appendChild(opt);
    }
    const up = button("↑ Up", "btn-ghost");
    head.append(rootSel, up);
    const where = el("div", "fs-meta st-path");
    const list = el("div", "dl-picker-list");
    wrap.append(head, where, list);
    async function show() {
      where.textContent = `${rootLabel(dest.root)}/${dest.path}`;
      list.replaceChildren(note("Loading…"));
      try {
        const qs = new URLSearchParams({ root: dest.root, path: dest.path });
        const data = await apiJson(`/api/fs/list?${qs.toString()}`);
        list.replaceChildren();
        const entries = (data.entries || []).filter((e) => e.is_dir || accept(e.name));
        if (!entries.length) list.appendChild(note("Nothing to pick here."));
        for (const e of entries) {
          list.appendChild(
            button(`${e.is_dir ? "📁" : "▶"} ${e.name}`, "dl-folder", () => {
              if (e.is_dir) {
                dest.path = joinRelPath(dest.path, e.name);
                void show();
              } else {
                onPick({ root: dest.root, path: joinRelPath(dest.path, e.name), name: e.name });
              }
            })
          );
        }
      } catch (err) {
        list.replaceChildren(note(err.message, "job-error"));
      }
      up.disabled = !dest.path;
    }
    rootSel.addEventListener("change", () => {
      dest.root = rootSel.value;
      dest.path = "";
      void show();
    });
    up.addEventListener("click", () => {
      dest.path = parentPath(dest.path);
      void show();
    });
    return { el: wrap, show };
  }

  function artworkPanel(appid, gameName) {
    const wrap = el("div", "dl-box st-art-panel");
    const row = el("div", "dl-row");
    const q = textInput("Game name on SteamGridDB");
    q.value = gameName || "";
    const find = button("Search", "btn-secondary");
    row.append(q, find);
    const results = el("div", "dl-picker-list");
    const detail = el("div", "dl-box");
    wrap.append(el("div", "card-kicker", "Artwork from SteamGridDB"), row, results, detail);
    let searchSeq = 0;
    let kindSeq = 0;

    async function apply(payload, msg) {
      return postJson(`/api/steam/shortcuts/${encodeURIComponent(appid)}/artwork`, payload).catch((e) => {
        setNote(msg, e.message, true);
        return null;
      });
    }

    function pick(g) {
      results.replaceChildren(note(`Game: ${g.name}${g.year ? ` (${g.year})` : ""}`));
      const msg = note("");
      const best = button("Apply the top image of each kind", "btn-primary", async () => {
        best.disabled = true;
        setNote(msg, "Downloading and applying…");
        const r = await apply({ game_id: g.id }, msg);
        if (r) {
          const missing = (r.missing || []).length ? ` · none on SteamGridDB: ${r.missing.join(", ")}` : "";
          const failed = (r.failed || []).length ? ` · failed: ${r.failed.map((f) => `${f.kind} (${f.error})`).join(", ")}` : "";
          setNote(msg, `Applied: ${(r.applied || []).join(", ") || "nothing"}${missing}${failed}`, !!failed && !(r.applied || []).length);
        }
        best.disabled = false;
      });
      const seg = el("div", "seg st-seg");
      const grid = el("div", "st-art-grid");
      detail.replaceChildren(best, msg, el("div", "dl-label", "Or choose each one"), seg, grid);
      async function showKind(kind, label) {
        for (const b of seg.children) b.classList.toggle("active", b.dataset.kind === kind);
        grid.className = `st-art-grid st-art-${kind}`;
        grid.replaceChildren(note("Loading…"));
        const my = ++kindSeq;
        try {
          const qs = new URLSearchParams({ game_id: String(g.id), kind });
          const data = await apiJson(`/api/steam/artwork/assets?${qs.toString()}`);
          if (my !== kindSeq) return;
          grid.replaceChildren();
          if (!(data.assets || []).length) grid.appendChild(note("None on SteamGridDB."));
          for (const a of data.assets || []) {
            const tile = el("button", "st-art");
            tile.type = "button";
            const img = el("img");
            img.src = a.thumb;
            img.alt = "";
            img.loading = "lazy";
            img.referrerPolicy = "no-referrer";
            tile.appendChild(img);
            tile.addEventListener("click", async () => {
              tile.disabled = true;
              setNote(msg, `Applying ${label.toLowerCase()}…`);
              const r = await apply({ kind, url: a.url }, msg);
              if (r) {
                for (const t of grid.children) t.classList.remove("applied");
                tile.classList.add("applied");
                setNote(msg, `${label} applied.`);
              }
              tile.disabled = false;
            });
            grid.appendChild(tile);
          }
        } catch (e) {
          if (my === kindSeq) grid.replaceChildren(note(e.message, "job-error"));
        }
      }
      for (const [kind, label] of ART_KINDS) {
        const b = button(label, "seg-btn", () => void showKind(kind, label));
        b.dataset.kind = kind;
        seg.appendChild(b);
      }
    }

    async function search() {
      const term = q.value.trim();
      if (!term) return;
      results.replaceChildren(note("Searching…"));
      detail.replaceChildren();
      const my = ++searchSeq;
      kindSeq += 1;
      try {
        const data = await apiJson(`/api/steam/artwork/search?q=${encodeURIComponent(term)}`);
        if (my !== searchSeq) return;
        results.replaceChildren();
        if (!(data.games || []).length) results.appendChild(note("No match. Try a shorter name."));
        for (const g of data.games || []) {
          results.appendChild(
            button(`${g.name}${g.year ? ` (${g.year})` : ""}${g.verified ? " ✓" : ""}`, "dl-folder", () => {
              kindSeq += 1;
              pick(g);
            })
          );
        }
      } catch (e) {
        if (my === searchSeq) results.replaceChildren(note(e.message, "job-error"));
      }
    }
    find.addEventListener("click", () => void search());
    q.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") void search();
    });
    if (q.value) void search();
    return wrap;
  }

  async function artworkOrHint(appid, name) {
    try {
      const st = await steamStatus();
      if (st.steamgriddb) return artworkPanel(appid, name);
    } catch {
      // fall through to the hint
    }
    return note("Tip: save a SteamGridDB API key in Settings (⚙) to pick artwork here.");
  }

  function openAddToSteamSheet(entry, rel) {
    const root = fsState.root;
    openSheet(`Add ${entry.name} to Steam`, (body) => {
      const alive = sheetGuard();
      const status = note("Looking for the game's executable…");
      body.appendChild(status);
      void (async () => {
        let scan;
        let st;
        try {
          [scan, st] = await Promise.all([postJson("/api/steam/scan", { root, path: rel }), steamStatus(true)]);
        } catch (e) {
          setNote(status, e.message, true);
          return;
        }
        if (!alive()) return;
        if (!st.available) {
          setNote(status, `Steam isn't reachable: ${st.error || "is Steam running?"}`, true);
          return;
        }
        const cands = scan.candidates || [];
        if (!cands.length) {
          setNote(status, "No game executable (.exe, AppImage, .sh or Linux binary) found here.", true);
          return;
        }
        status.remove();
        let sel = 0;
        const name = textInput("Name in Steam");
        name.value = scan.name || entry.name;
        name.autocapitalize = "words";
        const toolSel = el("select", "select");
        const protonField = labelled("Proton version", toolSel);
        const installer = checkRow("Run it as a Windows installer first (setup.exe)", false);
        const installerHint = note("");
        const moveAppimage = checkRow("Move the AppImage to ~/AppImages", false);
        const ldPreload = checkRow('Launch with LD_PRELOAD="" (fixes some native games on NVIDIA; the Steam overlay then stays off)', false);
        const go = button("Add to Steam", "btn-primary");
        const msg = note("");
        let toolsLoaded = false;
        let toolsReady = false;
        let busy = false;
        const syncGo = () => {
          go.disabled = busy || (cands[sel].kind === "windows" && !toolsReady);
        };

        function placeholder(text) {
          const opt = el("option", "", text);
          opt.value = ""; // never sent as a Proton name
          return opt;
        }

        async function loadTools() {
          if (toolsLoaded) return;
          toolsLoaded = true;
          const loading = placeholder("Loading…");
          loading.disabled = true;
          loading.selected = true;
          toolSel.replaceChildren(loading);
          try {
            const t = await compatTools();
            toolSel.replaceChildren();
            for (const tool of t.tools || []) {
              const extra = tool.is_default ? " (Steam default)" : tool.is_legacy ? " (old)" : "";
              const opt = el("option", "", `${tool.display_name}${extra}`);
              opt.value = tool.name;
              opt.selected = tool.name === t.default;
              toolSel.appendChild(opt);
            }
            if (!toolSel.options.length) toolSel.appendChild(placeholder("Steam's default Proton"));
          } catch (e) {
            // PocketScope then asks Steam for its own default version.
            toolSel.replaceChildren(placeholder("Steam's default Proton (list unavailable)"));
            setNote(msg, `Proton list: ${e.message}`, true);
          }
          toolsReady = true;
          syncGo();
        }

        // Detected installers start ticked, unless the user set the box.
        let installerTouched = false;
        function refresh() {
          const c = cands[sel];
          const win = c.kind === "windows";
          if (!installerTouched) installer.box.checked = win && Boolean(c.installer);
          protonField.hidden = !win;
          installer.lab.hidden = !win;
          moveAppimage.lab.hidden = win || !/\.appimage$/i.test(c.name);
          ldPreload.lab.hidden = win;
          installerHint.textContent =
            win && c.installer && !installer.box.checked
              ? "This looks like an installer: tick the box above to install the game first."
              : win && installer.box.checked
                ? "Steam runs it with Proton; finish it on the console, then pick the game file (a banner shows when it's time)."
                : "";
          go.textContent = win && installer.box.checked ? "Start the installer" : "Add to Steam";
          syncGo();
          if (win) void loadTools();
        }
        installer.box.addEventListener("change", () => {
          installerTouched = true;
          refresh();
        });

        go.addEventListener("click", async () => {
          const c = cands[sel];
          if (!c.loc) {
            setNote(msg, "That file is outside the Files roots.", true);
            return;
          }
          const win = c.kind === "windows";
          if (busy || (win && !toolsReady)) return;
          const payload = { root: c.loc.root, path: c.loc.path, name: name.value.trim(), compat_tool: win ? toolSel.value : "" };
          busy = true;
          syncGo();
          setNote(msg, "Talking to Steam…");
          try {
            if (win && installer.box.checked) {
              const data = await postJson("/api/steam/install/start", payload);
              if (data.job) upsertJob(data.job);
              if (!alive()) return;
              closeSheet();
              openJobs();
              showJobsToast("Finish the installer on the console (the Input tab's trackpad helps), then tap “Pick the game file”.", true);
              return;
            }
            payload.move_appimage = moveAppimage.box.checked;
            payload.clear_ld_preload = ldPreload.box.checked;
            const data = await postJson("/api/steam/shortcuts", payload);
            const sc = data.shortcut || {};
            if (fsState.loaded) void loadDir(fsState.root, fsState.path);
            const art = await artworkOrHint(sc.appid, sc.name);
            if (!alive()) return;
            body.replaceChildren(
              el("p", "card-meta", `“${sc.name}” is in your Steam library${sc.compat_tool_name ? ` (${sc.compat_tool_name})` : ""}.`),
              art
            );
          } catch (e) {
            busy = false;
            syncGo();
            setNote(msg, e.message, true);
          }
        });

        const exeLabel = cands.length > 1 ? `Executable (${cands.length} found, best guess first)` : "Executable";
        body.append(
          labelled("Name", name),
          labelled(exeLabel, candidateList(cands, (i) => {
            sel = i;
            refresh();
          })),
          protonField,
          installer.lab,
          installerHint,
          moveAppimage.lab,
          ldPreload.lab,
          go,
          msg
        );
        refresh();
      })();
    });
  }

  function openInstallFinishSheet(job) {
    const meta = job.meta || {};
    openSheet(`Finish ${meta.name || job.title}`, (body) => {
      const alive = sheetGuard();
      let scanSeq = 0;
      const status = note("Looking for the game files the installer added…");
      const list = el("div");
      const msg = note("");
      const finish = button("Use this file", "btn-primary");
      finish.disabled = true;
      const other = button("Look in another folder", "btn-secondary");
      const openPfx = button("Open the game's Windows files (C: drive)", "btn-secondary");
      openPfx.hidden = true;
      body.append(status, list, finish, other, openPfx, msg);
      let cands = [];
      let sel = 0;

      async function scan(extra) {
        setNote(status, "Scanning…");
        list.replaceChildren();
        finish.disabled = true;
        const my = ++scanSeq;
        try {
          const data = await postJson("/api/steam/install/scan", { job_id: job.id, ...(extra || {}) });
          if (my !== scanSeq || !alive()) return;
          if (data.prefix) {
            openPfx.hidden = false;
            openPfx.onclick = () => openInFiles(data.prefix.root, data.prefix.path);
          }
          cands = data.candidates || [];
          sel = 0;
          if (!cands.length) {
            setNote(status, data.note || "No new .exe found. If you installed outside C:\\, look in that folder.");
            return;
          }
          setNote(status, `${cands.length} .exe file(s), best guess first:`);
          list.appendChild(candidateList(cands, (i) => (sel = i)));
          finish.disabled = false;
        } catch (e) {
          if (my === scanSeq) setNote(status, e.message, true);
        }
      }

      other.addEventListener("click", async () => {
        other.disabled = true;
        try {
          await ensureRoots();
        } catch (e) {
          other.disabled = false;
          setNote(msg, e.message, true);
          return;
        }
        if (!alive()) return;
        const dest = defaultDest();
        const all = checkRow("Show every .exe, not only the new ones", false);
        const picker = folderPicker(dest, () => {});
        const go = button("Scan this folder", "btn-secondary", () => void scan({ root: dest.root, path: dest.path, all: all.box.checked }));
        const box = el("div", "dl-box");
        box.append(picker.el, all.lab, go);
        other.replaceWith(box);
        void picker.show();
      });

      finish.addEventListener("click", async () => {
        const c = cands[sel];
        if (!c) return;
        finish.disabled = true;
        setNote(msg, "Pointing the shortcut at the game…");
        try {
          const data = await postJson("/api/steam/install/finish", { job_id: job.id, exe: c.path });
          if (data.job) upsertJob(data.job);
          const sc = data.shortcut || {};
          const art = await artworkOrHint(sc.appid, sc.name);
          if (!alive()) return;
          body.replaceChildren(
            el("p", "card-meta", `Done: “${sc.name}” now starts ${c.name}, with the prefix the installer used.`),
            art
          );
        } catch (e) {
          finish.disabled = false;
          setNote(msg, e.message, true);
        }
      });
      void scan();
    });
  }

  function openInstallAbortSheet(job) {
    openSheet(`Abort ${(job.meta || {}).name || job.title}`, (body) => {
      const alive = sheetGuard();
      const del = checkRow("Also delete the prefix (everything the installer put in it)", false);
      const msg = note("");
      const go = button("Remove the shortcut", "btn-danger", async () => {
        go.disabled = true;
        try {
          const data = await postJson("/api/steam/install/abort", { job_id: job.id, delete_prefix: del.box.checked });
          if (data.job) upsertJob(data.job);
          if (data.warning) showJobsToast(data.warning);
          if (alive()) closeSheet();
        } catch (e) {
          go.disabled = false;
          setNote(msg, e.message, true);
        }
      });
      body.append(el("p", "card-meta", "The Steam shortcut made for this installer is removed."), del.lab, go, msg);
    });
  }

  async function startRunInPrefix(appid, loc, msg, alive) {
    try {
      const data = await postJson("/api/steam/run-in-prefix", { appid, root: loc.root, path: loc.path });
      if (data.job) upsertJob(data.job);
      if (!alive()) return true;
      closeSheet();
      openJobs();
      showJobsToast("It runs on the console now; finish it there.", true);
      return true;
    } catch (e) {
      setNote(msg, e.message, true);
      return false;
    }
  }

  function openRunInPrefixPicker(sc) {
    openSheet(`Run a patch or redistributable in ${sc.name}`, (body) => {
      const alive = sheetGuard();
      const msg = note("Loading folders…");
      body.append(el("p", "card-meta", "Pick a patch, mod installer or redistributable. It runs with the game's Proton and prefix; the game's shortcut stays as it is."), msg);
      let busy = false;
      void (async () => {
        try {
          await ensureRoots();
        } catch (e) {
          setNote(msg, e.message, true);
          return;
        }
        if (!alive()) return;
        setNote(msg, "");
        const picker = filePicker(defaultDest(), (n) => EXE_RE.test(n), async (loc) => {
          if (busy) return;
          busy = true;
          setNote(msg, `Starting ${loc.name}…`);
          if (!(await startRunInPrefix(sc.appid, loc, msg, alive))) busy = false;
        });
        msg.before(picker.el);
        void picker.show();
      })();
    });
  }

  function openShortcutSheet(sc) {
    openSheet(sc.name || "Shortcut", (body) => {
      const alive = sheetGuard();
      const info = note("Loading…");
      body.appendChild(info);
      void (async () => {
        let d;
        try {
          d = (await apiJson(`/api/steam/shortcuts/${encodeURIComponent(sc.appid)}`)).shortcut;
        } catch (e) {
          setNote(info, e.message, true);
          return;
        }
        if (!alive()) return;
        info.className = "fs-meta st-path";
        info.textContent = [d.exe, d.compat_tool_name ? `Proton: ${d.compat_tool_name}` : "Native (no Proton)"].filter(Boolean).join(" · ");
        if (d.prefix) body.appendChild(button("Open the game's Windows files (C: drive)", "btn-secondary", () => openInFiles(d.prefix.root, d.prefix.path)));
        if (d.compat_tool && d.has_prefix) {
          const adv = el("details", "st-advanced");
          adv.append(
            el("summary", "", "Advanced"),
            button("Run a patch or redistributable…", "btn-secondary", () => openRunInPrefixPicker(d))
          );
          body.appendChild(adv);
        }
        const art = await artworkOrHint(d.appid, d.name);
        if (alive()) body.appendChild(art);
      })();
    });
  }

  function openShortcutsSheet() {
    openSheet("Steam shortcuts", (body) => {
      const alive = sheetGuard();
      const q = textInput("Search");
      const status = note("Loading…");
      const list = el("div", "dl-picker-list st-list");
      body.append(q, status, list);
      let all = [];
      const render = () => {
        const term = q.value.trim().toLowerCase();
        list.replaceChildren();
        for (const s of all.filter((x) => !term || x.name.toLowerCase().includes(term)).slice(0, 300)) {
          list.appendChild(button(s.name, "dl-folder", () => openShortcutSheet(s)));
        }
      };
      q.addEventListener("input", render);
      void (async () => {
        try {
          const data = await apiJson("/api/steam/shortcuts");
          if (!alive()) return;
          all = data.shortcuts || [];
          setNote(status, `${all.length} non-Steam shortcuts, recently played first. Add new ones from Files (⋯ on a game folder or .exe).`);
          render();
        } catch (e) {
          setNote(status, e.message, true);
        }
      })();
    });
  }

  for (const btn of document.querySelectorAll("[data-steam-shortcuts]")) {
    btn.addEventListener("click", openShortcutsSheet);
  }

  fsDownloadBtn.addEventListener("click", () => openDownloadSheet());
  settingsBtn.addEventListener("click", openSettingsSheet);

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
      if (data.disk && data.disk.total_bytes > 0) {
        const usedPct = Math.max(0, Math.min(100, ((data.disk.total_bytes - data.disk.free_bytes) / data.disk.total_bytes) * 100));
        fsDiskMeter.hidden = false;
        fsDiskMeter.className = `meter fs-disk-meter ${usedPct >= 95 ? "err" : usedPct >= 85 ? "warn" : "sec"}`;
        fsDiskBar.style.width = `${usedPct}%`;
      } else {
        fsDiskMeter.hidden = true;
      }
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

  // ---------------------------------------------------------------------
  // Monitor tab (live telemetry; the server polls only while subscribed)
  // ---------------------------------------------------------------------
  const monPill = document.getElementById("mon-pill");
  const monUpdated = document.getElementById("mon-updated");
  const monAlerts = document.getElementById("mon-alerts");
  const monGrid = document.getElementById("mon-grid");
  const SVG_NS = "http://www.w3.org/2000/svg";
  const HISTORY_LEN = 60;

  let activeTab = "home";
  const monState = {
    subscribed: false,
    lastFrameAt: 0,
    staleTimer: null,
    history: new Map(),
    cards: new Map(),
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function setMonPill(state, text) {
    monPill.className = `pill pill-${state}`;
    monPill.textContent = text;
  }

  function tempClass(c) {
    if (c === null || c === undefined) return "none";
    if (c >= 85) return "err";
    if (c >= 70) return "warn";
    return "ok";
  }

  function fmtTemp(c) {
    return c === null || c === undefined ? "— °C" : `${Math.round(c)} °C`;
  }

  function fmtPct(p) {
    return p === null || p === undefined ? "—" : `${Math.round(p)}`;
  }

  function pushHistory(key, value) {
    let arr = monState.history.get(key);
    if (!arr) {
      arr = [];
      monState.history.set(key, arr);
    }
    arr.push(Number.isFinite(value) ? value : null);
    if (arr.length > HISTORY_LEN) arr.shift();
    return arr;
  }

  function makeSpark(extraClass) {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", `spark${extraClass ? ` ${extraClass}` : ""}`);
    svg.setAttribute("viewBox", `0 0 ${HISTORY_LEN - 1} 100`);
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("aria-hidden", "true");
    const base = document.createElementNS(SVG_NS, "line");
    base.setAttribute("class", "base");
    base.setAttribute("x1", "0");
    base.setAttribute("y1", "86");
    base.setAttribute("x2", String(HISTORY_LEN - 1));
    base.setAttribute("y2", "86");
    const area = document.createElementNS(SVG_NS, "path");
    area.setAttribute("class", "area");
    const line = document.createElementNS(SVG_NS, "polyline");
    line.setAttribute("class", "line");
    svg.append(base, area, line);
    return svg;
  }

  function drawSpark(svg, values, max) {
    const offset = HISTORY_LEN - values.length;
    const pts = [];
    values.forEach((v, i) => {
      if (v === null) return;
      const y = 100 - Math.max(0, Math.min(1, v / max)) * 96 - 2;
      pts.push(`${(i + offset).toFixed(1)},${y.toFixed(1)}`);
    });
    const area = svg.querySelector(".area");
    const line = svg.querySelector(".line");
    line.setAttribute("points", pts.join(" "));
    if (pts.length > 1) {
      const first = pts[0].split(",")[0];
      const last = pts[pts.length - 1].split(",")[0];
      area.setAttribute("d", `M${first},100 L${pts.join(" L")} L${last},100 Z`);
    } else {
      area.setAttribute("d", "");
    }
  }

  function meter(pct, invert, extraClass) {
    const wrap = el("div", "meter");
    if (invert) wrap.dataset.invert = "1";
    if (extraClass) wrap.dataset.tone = extraClass;
    const fill = el("div");
    wrap.appendChild(fill);
    setMeter(wrap, pct);
    return wrap;
  }

  function meterLevel(wrap, p) {
    // Usage meters: high is bad. Battery meters (data-invert): low is bad.
    if (wrap.dataset.invert) return p <= 10 ? " err" : p <= 20 ? " warn" : " ok";
    const base = wrap.dataset.tone ? ` ${wrap.dataset.tone}` : "";
    return p >= 95 ? " err" : p >= 85 ? " warn" : base;
  }

  function setMeter(wrap, pct) {
    const p = Number.isFinite(pct) ? Math.max(0, Math.min(100, pct)) : 0;
    wrap.className = `meter${meterLevel(wrap, p)}`;
    wrap.firstChild.style.width = `${p}%`;
  }

  function rowLine(key, value, valueClass) {
    const line = el("div", "mon-row-line");
    line.append(el("span", "k", key), el("span", `v${valueClass ? ` ${valueClass}` : ""}`, value));
    return line;
  }

  function kickerIconSvg(kind) {
    if (kind === "gpu") {
      return (
        '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" ' +
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<rect x="2" y="6" width="20" height="12" rx="2"/><circle cx="9" cy="12" r="2.5"/><circle cx="16" cy="12" r="2.5"/></svg>'
      );
    }
    if (kind === "mem") {
      return (
        '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" ' +
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<rect x="2" y="7" width="20" height="10" rx="2"/><path d="M6 17v2M10 17v2M14 17v2M18 17v2M7 11h2M11 11h2M15 11h2"/></svg>'
      );
    }
    if (kind === "bat") {
      return (
        '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" ' +
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<rect x="2" y="7" width="18" height="10" rx="2"/><line x1="22" y1="11" x2="22" y2="13"/><path d="M10 9l-2 3h4l-2 3"/></svg>'
      );
    }
    if (kind === "fans") {
      return (
        '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" ' +
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<path d="M10.827 16.379a6.082 6.082 0 0 1-8.618-7.002l5.412 1.45a6.082 6.082 0 0 1 7.002-8.618l-1.45 5.412a6.082 6.082 0 0 1 8.618 7.002l-5.412-1.45a6.082 6.082 0 0 1-7.002 8.618l1.45-5.412z"/><circle cx="12" cy="12" r="1"/></svg>'
      );
    }
    if (kind === "drives") {
      return (
        '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" ' +
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<path d="M14 14.76V3.5a2.5 2.5 0 0 0-5 0v11.26a4.5 4.5 0 1 0 5 0z"/></svg>'
      );
    }
    if (kind === "storage") {
      return (
        '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" ' +
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/></svg>'
      );
    }
    return (
      '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/>' +
      '<line x1="9" y1="1" x2="9" y2="4"/><line x1="15" y1="1" x2="15" y2="4"/>' +
      '<line x1="9" y1="20" x2="9" y2="23"/><line x1="15" y1="20" x2="15" y2="23"/>' +
      '<line x1="20" y1="9" x2="23" y2="9"/><line x1="20" y1="14" x2="23" y2="14"/>' +
      '<line x1="1" y1="9" x2="4" y2="9"/><line x1="1" y1="14" x2="4" y2="14"/></svg>'
    );
  }

  // A "gauge" card: kicker + subtitle, big value + temp chip, sparkline, extra slot.
  function gaugeCard(key, kicker, sparkClass) {
    let card = monState.cards.get(key);
    if (card) return card;
    const root = el("div", "card mon-card");
    const head = el("div", "mon-card-head");
    const kickWrap = el("span", `mon-kicker-wrap${sparkClass ? ` ${sparkClass}` : ""}`);
    kickWrap.innerHTML = kickerIconSvg(sparkClass);
    const kick = el("span", "card-kicker", kicker);
    kickWrap.appendChild(kick);
    const sub = el("span", "mon-sub");
    head.append(kickWrap, sub);
    const big = el("div", "mon-big");
    const value = el("span", "mon-value");
    const chip = el("span", "temp-chip none", "— °C");
    big.append(value, chip);
    const well = el("div", "spark-well");
    const spark = makeSpark(sparkClass);
    well.appendChild(spark);
    const extra = el("div", "mon-rows");
    root.append(head, big, well, extra);
    card = { root, kick, sub, value, chip, spark, extra };
    monState.cards.set(key, card);
    return card;
  }

  function listCard(key, kicker, wide, iconKind, divided) {
    let card = monState.cards.get(key);
    if (card) return card;
    const root = el("div", `card mon-card${wide ? " wide" : ""}`);
    const head = el("div", "mon-card-head");
    const toneClass = iconKind === "bat" ? " sec" : iconKind === "drives" ? " warn" : "";
    const kickWrap = el("span", `mon-kicker-wrap${toneClass}`);
    kickWrap.innerHTML = kickerIconSvg(iconKind);
    const kick = el("span", "card-kicker", kicker);
    kickWrap.appendChild(kick);
    const sub = el("span", "mon-sub");
    head.append(kickWrap, sub);
    const rows = el("div", `mon-rows${divided ? " divided" : ""}`);
    root.append(head, rows);
    card = { root, kick, sub, rows };
    monState.cards.set(key, card);
    return card;
  }

  function setBigValue(node, value, unit) {
    node.replaceChildren(document.createTextNode(value), el("small", "", unit));
  }

  function setChip(chip, c) {
    chip.className = `temp-chip ${tempClass(c)}`;
    chip.textContent = fmtTemp(c);
  }

  function renderCpu(cpu) {
    const card = gaugeCard("cpu", "CPU");
    const freq = cpu.freq_mhz ? `${(cpu.freq_mhz / 1000).toFixed(2)} GHz` : "";
    const load = Number.isFinite(cpu.load1) ? `load ${cpu.load1.toFixed(2)}` : "";
    card.sub.textContent = [freq, load].filter(Boolean).join(" · ");
    setBigValue(card.value, fmtPct(cpu.percent), "%");
    setChip(card.chip, cpu.temp_c);
    drawSpark(card.spark, pushHistory("cpu", cpu.percent), 100);

    const cores = Array.isArray(cpu.cores) ? cpu.cores : [];
    let strip = card.extra.querySelector(".core-strip");
    if (!strip || strip.childElementCount !== cores.length) {
      const wrap = el("div", "core-wrap");
      const meta = el("div", "core-meta", `${cores.length} cores · per-core load`);
      strip = el("div", "core-strip");
      strip.setAttribute("aria-label", `${cores.length} cores`);
      for (let i = 0; i < cores.length; i += 1) strip.appendChild(el("span"));
      wrap.append(meta, strip);
      card.extra.replaceChildren(wrap);
    }
    cores.forEach((p, i) => {
      const bar = strip.children[i];
      const v = Number.isFinite(p) ? p : 0;
      bar.style.height = `${Math.max(4, v)}%`;
      bar.title = `Core ${i}: ${Math.round(v)}%`;
    });
    return [card.root];
  }

  function renderGpus(gpus) {
    return gpus.map((gpu) => {
      const card = gaugeCard(`gpu:${gpu.id}`, "GPU", "gpu");
      card.sub.textContent = gpu.name || "";
      setBigValue(card.value, fmtPct(gpu.util), "%");
      setChip(card.chip, gpu.temp_c);
      drawSpark(card.spark, pushHistory(`gpu:${gpu.id}`, gpu.util), 100);

      const rows = [];
      if (Number.isFinite(gpu.vram_total) && gpu.vram_total > 0) {
        const pct = (gpu.vram_used * 100) / gpu.vram_total;
        const r = el("div", "mon-row");
        r.append(rowLine("VRAM", `${formatBytes(gpu.vram_used)} / ${formatBytes(gpu.vram_total)}`), meter(pct));
        rows.push(r);
      }
      const bits = [];
      if (Number.isFinite(gpu.power_w)) bits.push(`${gpu.power_w.toFixed(0)} W`);
      if (Number.isFinite(gpu.fan_rpm)) bits.push(`fan ${gpu.fan_rpm} RPM`);
      else if (Number.isFinite(gpu.fan_percent)) bits.push(gpu.fan_percent === 0 ? "fan idle" : `fan ${gpu.fan_percent}%`);
      if (bits.length) rows.push(rowLine("Power / fan", bits.join(" · ")));
      card.extra.replaceChildren(...rows);
      return card.root;
    });
  }

  function renderMemory(mem) {
    const card = listCard("mem", "Memory", false, "mem");
    const pct = mem.total ? (mem.used * 100) / mem.total : 0;
    card.sub.textContent = `${Math.round(pct)}% used`;
    const ram = el("div", "mon-row");
    ram.append(rowLine("RAM", `${formatBytes(mem.used)} / ${formatBytes(mem.total)}`), meter(pct, false, "sec"));
    const rows = [ram];
    if (mem.swap_total > 0) {
      const swap = el("div", "mon-row");
      swap.append(
        rowLine("Swap", `${formatBytes(mem.swap_used)} / ${formatBytes(mem.swap_total)}`),
        meter((mem.swap_used * 100) / mem.swap_total)
      );
      rows.push(swap);
    }
    card.rows.replaceChildren(...rows);
    return [card.root];
  }

  function renderFans(fans) {
    if (!fans.length) return [];
    const card = listCard("fans", "Fans", false, "fans", true);
    const live = fans.filter((f) => f.connected || f.rpm > 0);
    const idle = fans.length - live.length;
    const stalled = live.some((f) => f.stalled);
    card.sub.className = stalled ? "mon-sub err" : "mon-sub ok";
    card.sub.textContent = stalled ? "Stall detected" : `${live.length} spinning`;
    const rows = live.map((f) =>
      rowLine(`${f.label} · ${f.chip}`, f.stalled ? "0 RPM · stopped" : `${f.rpm} RPM`, f.stalled ? "err" : "")
    );
    if (idle > 0) rows.push(rowLine(`${idle} empty header${idle === 1 ? "" : "s"}`, "0 RPM", "muted"));
    card.rows.replaceChildren(...rows);
    return [card.root];
  }

  function renderDrives(drives) {
    if (!drives.length) return [];
    const card = listCard("drives", "Drive temps", false, "drives", true);
    card.sub.textContent = "";
    card.rows.replaceChildren(
      ...drives.map((d) => rowLine(d.label, fmtTemp(d.temp_c), tempClass(d.temp_c) === "err" ? "err" : ""))
    );
    return [card.root];
  }

  function renderBattery(batteries) {
    if (!batteries.length) return [];
    return batteries.map((b) => {
      const card = listCard(`bat:${b.name}`, "Battery", false, "bat");
      card.sub.textContent = b.status || "";
      const r = el("div", "mon-row");
      const watts = Number.isFinite(b.power_w) ? ` · ${b.power_w.toFixed(1)} W` : "";
      r.append(rowLine(b.name, `${fmtPct(b.percent)}%${watts}`), meter(b.percent, true));
      card.rows.replaceChildren(r);
      return card.root;
    });
  }

  function renderStorage(storage) {
    if (!storage.length) return [];
    const card = listCard("storage", "Storage", true, "storage");
    card.sub.textContent = "";
    card.rows.replaceChildren(
      ...storage.map((s) => {
        const r = el("div", "mon-row");
        r.append(
          rowLine(s.label, `${formatBytes(s.free)} free of ${formatBytes(s.total)}`),
          meter((s.used * 100) / s.total)
        );
        return r;
      })
    );
    return [card.root];
  }

  function renderAlerts(alerts) {
    if (!alerts || !alerts.length) {
      monAlerts.hidden = true;
      monAlerts.replaceChildren();
      return;
    }
    monAlerts.replaceChildren(...alerts.map((a) => el("div", a.level === "warn" ? "warn" : "", a.text)));
    monAlerts.hidden = false;
  }

  function handleTelemetry(frame) {
    monState.lastFrameAt = Date.now();
    setMonPill("ok", "1s polling");
    monUpdated.textContent = `Updated ${new Date(frame.ts * 1000).toLocaleTimeString()}`;
    renderAlerts(frame.alerts);
    const cards = [
      ...renderCpu(frame.cpu || {}),
      ...renderGpus(frame.gpus || []),
      ...renderMemory(frame.mem || {}),
      ...renderBattery(frame.battery || []),
      ...renderFans(frame.fans || []),
      ...renderDrives(frame.drives || []),
      ...renderStorage(frame.storage || []),
    ];
    // Re-append only when the card set changes (keeps layout stable).
    const current = Array.from(monGrid.children);
    if (current.length !== cards.length || current.some((c, i) => c !== cards[i])) {
      monGrid.replaceChildren(...cards);
    }
  }

  function sendWs(payload) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(payload));
      return true;
    }
    return false;
  }

  function updateMonitorSubscription() {
    const want = activeTab === "monitor" && document.visibilityState === "visible";
    if (want && !monState.subscribed) {
      if (sendWs({ type: "subscribe", topic: "telemetry" })) {
        monState.subscribed = true;
        monState.history.clear();
        setMonPill("wait", "Starting");
        if (!monState.staleTimer) {
          monState.staleTimer = window.setInterval(() => {
            if (monState.subscribed && monState.lastFrameAt && Date.now() - monState.lastFrameAt > 4000) {
              setMonPill("wait", "Stale");
            }
          }, 2000);
        }
      }
    } else if (!want && monState.subscribed) {
      sendWs({ type: "unsubscribe", topic: "telemetry" });
      monState.subscribed = false;
      monState.lastFrameAt = 0;
      setMonPill("wait", "Paused");
    }
    if (!monState.subscribed && monState.staleTimer) {
      window.clearInterval(monState.staleTimer);
      monState.staleTimer = null;
    }
  }

  document.addEventListener("visibilitychange", updateMonitorSubscription);

  // ---------------------------------------------------------------------
  // Input tab (remote keyboard, clipboard, trackpad)
  // ---------------------------------------------------------------------
  const inError = document.getElementById("in-error");
  const inStatus = document.getElementById("in-status");
  const inText = document.getElementById("in-text");
  const inEnter = document.getElementById("in-enter");
  const inTypeBtn = document.getElementById("in-type");
  const inCopyBtn = document.getElementById("in-copy");
  const inPasteBtn = document.getElementById("in-paste");
  const inCancelBtn = document.getElementById("in-cancel");
  const inKeys = document.getElementById("in-keys");
  const inFkeys = document.getElementById("in-fkeys");
  const inFkeysToggle = document.getElementById("in-fkeys-toggle");
  const inPad = document.getElementById("in-pad");
  const inSens = document.getElementById("in-sens");
  const inHold = document.getElementById("in-hold");

  const QUICK_KEYS = [
    ["Esc", "Esc"], ["Tab", "Tab"], ["Space", "Space"], ["⌫", "Backspace"],
    ["←", "Left"], ["↑", "Up"], ["↓", "Down"], ["→", "Right"],
    ["Enter", "Enter"], ["Del", "Delete"], ["PgUp", "PageUp"], ["PgDn", "PageDown"],
    ["Ctrl+A", "Ctrl+A"], ["Ctrl+C", "Ctrl+C"], ["Ctrl+V", "Ctrl+V"], ["Ctrl+Z", "Ctrl+Z"],
    ["Alt+Tab", "Alt+Tab"], ["Alt+Enter", "Alt+Enter"], ["Home", "Home"], ["Alt+F4", "Alt+F4", true],
  ];

  let inStatusLoaded = false;
  let lastInputError = "";

  function showInError(msg) {
    lastInputError = msg || "";
    inError.hidden = !msg;
    inError.textContent = msg || "";
  }

  async function postInput(url, body) {
    return apiJson(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  }

  async function loadInputStatus() {
    try {
      const st = await apiJson("/api/input/status");
      inStatusLoaded = true;
      if (!st.available) showInError(`Keyboard and trackpad unavailable: ${st.error || "no access to /dev/uinput"}`);
      else if (lastInputError.startsWith("Keyboard and trackpad unavailable")) showInError("");
    } catch (err) {
      showInError(err.message);
    }
  }

  function setTextBusy(busy) {
    inTypeBtn.disabled = busy;
    inCopyBtn.disabled = busy;
    inPasteBtn.disabled = busy;
    inCancelBtn.hidden = !busy;
  }

  inTypeBtn.addEventListener("click", async () => {
    const text = inText.value;
    if (!text && !inEnter.checked) return;
    showInError("");
    setTextBusy(true);
    inStatus.textContent = "Typing…";
    try {
      const res = await postInput("/api/input/text", { text, enter: inEnter.checked });
      const skipped = res.skipped ? ` · ${res.skipped} skipped (use Paste)` : "";
      inStatus.textContent = `${res.cancelled ? "Stopped after" : "Typed"} ${res.typed} chars${skipped}`;
    } catch (err) {
      inStatus.textContent = "";
      showInError(err.message);
    } finally {
      setTextBusy(false);
    }
  });

  inCancelBtn.addEventListener("click", () => {
    void postInput("/api/input/cancel", {}).catch(() => {});
  });

  async function sendClipboard(paste) {
    const text = inText.value;
    if (!text) return;
    showInError("");
    setTextBusy(true);
    inStatus.textContent = paste ? "Pasting…" : "Copying…";
    try {
      const res = await postInput("/api/input/clipboard", { text, paste });
      inStatus.textContent = `${res.pasted ? "Pasted" : "Copied to console"} (${res.method})`;
    } catch (err) {
      inStatus.textContent = "";
      showInError(err.message);
    } finally {
      setTextBusy(false);
    }
  }

  inCopyBtn.addEventListener("click", () => void sendClipboard(false));
  inPasteBtn.addEventListener("click", () => void sendClipboard(true));

  function keyButton(label, combo, danger) {
    const nav = ["←", "↑", "↓", "→"].includes(label);
    const btn = el("button", danger ? "danger" : nav ? "nav-key" : "", label);
    btn.type = "button";
    let armedTimer = null;
    btn.addEventListener("click", async () => {
      if (danger && !armedTimer) {
        btn.textContent = "Tap again";
        armedTimer = window.setTimeout(() => {
          armedTimer = null;
          btn.textContent = label;
        }, 2500);
        return;
      }
      if (armedTimer) {
        window.clearTimeout(armedTimer);
        armedTimer = null;
        btn.textContent = label;
      }
      btn.classList.add("flash");
      window.setTimeout(() => btn.classList.remove("flash"), 150);
      try {
        await postInput("/api/input/key", { key: combo });
      } catch (err) {
        showInError(err.message);
      }
    });
    return btn;
  }

  for (const [label, combo, danger] of QUICK_KEYS) inKeys.appendChild(keyButton(label, combo, danger));
  for (let i = 1; i <= 12; i += 1) inFkeys.appendChild(keyButton(`F${i}`, `F${i}`));
  inFkeysToggle.addEventListener("click", () => {
    inFkeys.hidden = !inFkeys.hidden;
    inFkeysToggle.textContent = inFkeys.hidden ? "F1–F12 ▾" : "F1–F12 ▴";
  });

  // Trackpad -----------------------------------------------------------
  const SENS_KEY = "pocketscope.trackpadSpeed";
  const savedSens = Number(localStorage.getItem(SENS_KEY));
  if (Number.isFinite(savedSens) && savedSens > 0) inSens.value = String(savedSens);
  inSens.addEventListener("change", () => localStorage.setItem(SENS_KEY, inSens.value));

  const pad = {
    pointers: new Map(),
    maxPointers: 0,
    startAt: 0,
    travel: 0,
    pendingX: 0,
    pendingY: 0,
    scrollAcc: 0,
    pendingScroll: 0,
    frame: 0,
    holding: false,
  };
  const SCROLL_STEP_PX = 24;
  const TAP_MS = 250;
  const TAP_TRAVEL_PX = 10;

  function flushPad() {
    pad.frame = 0;
    if (pad.pendingX || pad.pendingY) {
      sendWs({ type: "pointer", dx: Math.round(pad.pendingX * 100) / 100, dy: Math.round(pad.pendingY * 100) / 100 });
      pad.pendingX = 0;
      pad.pendingY = 0;
    }
    if (pad.pendingScroll) {
      sendWs({ type: "scroll", dy: pad.pendingScroll });
      pad.pendingScroll = 0;
    }
  }

  function scheduleFlush() {
    if (!pad.frame) pad.frame = window.requestAnimationFrame(flushPad);
  }

  inPad.addEventListener("pointerdown", (ev) => {
    ev.preventDefault();
    inPad.setPointerCapture(ev.pointerId);
    if (pad.pointers.size === 0) {
      pad.startAt = performance.now();
      pad.travel = 0;
      pad.maxPointers = 0;
      pad.scrollAcc = 0;
    }
    pad.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    pad.maxPointers = Math.max(pad.maxPointers, pad.pointers.size);
    inPad.classList.add("active");
  });

  inPad.addEventListener("pointermove", (ev) => {
    const prev = pad.pointers.get(ev.pointerId);
    if (!prev) return;
    ev.preventDefault();
    const dx = ev.clientX - prev.x;
    const dy = ev.clientY - prev.y;
    prev.x = ev.clientX;
    prev.y = ev.clientY;
    pad.travel += Math.abs(dx) + Math.abs(dy);

    if (pad.pointers.size >= 2) {
      // Two-finger drag scrolls; use only the first finger's motion.
      if (ev.pointerId !== pad.pointers.keys().next().value) return;
      pad.scrollAcc += dy;
      const steps = Math.trunc(pad.scrollAcc / SCROLL_STEP_PX);
      if (steps) {
        pad.scrollAcc -= steps * SCROLL_STEP_PX;
        pad.pendingScroll += steps;
        scheduleFlush();
      }
      return;
    }
    const speed = Math.hypot(dx, dy);
    const factor = Number(inSens.value) * (1 + Math.min(1.5, speed / 25));
    pad.pendingX += dx * factor;
    pad.pendingY += dy * factor;
    scheduleFlush();
  });

  function endPointer(ev) {
    if (!pad.pointers.has(ev.pointerId)) return;
    pad.pointers.delete(ev.pointerId);
    if (pad.pointers.size > 0) return;
    inPad.classList.remove("active");
    const quick = performance.now() - pad.startAt < TAP_MS && pad.travel < TAP_TRAVEL_PX;
    if (quick && ev.type === "pointerup") {
      sendWs({ type: "click", button: pad.maxPointers >= 2 ? "right" : "left" });
    }
  }

  inPad.addEventListener("pointerup", endPointer);
  inPad.addEventListener("pointercancel", endPointer);
  inPad.addEventListener("contextmenu", (ev) => ev.preventDefault());

  for (const btn of document.querySelectorAll("[data-click]")) {
    btn.addEventListener("click", () => sendWs({ type: "click", button: btn.dataset.click }));
  }

  function setHold(on) {
    pad.holding = on;
    inHold.setAttribute("aria-pressed", on ? "true" : "false");
    inHold.textContent = on ? "Release" : "Hold";
  }

  inHold.addEventListener("click", () => {
    const next = !pad.holding;
    if (sendWs({ type: "button", button: "left", down: next })) setHold(next);
  });

  function selectTab(name) {
    activeTab = name;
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
    updateMonitorSubscription();
    if (name === "input" && !inStatusLoaded) void loadInputStatus();
  }

  for (const btn of tabs) {
    btn.addEventListener("click", () => selectTab(btn.dataset.tab));
  }

  for (const btn of document.querySelectorAll("[data-jump-tab]")) {
    btn.addEventListener("click", () => selectTab(btn.dataset.jumpTab));
  }

  let pingSentAt = 0;
  function measureLatency() {
    if (ws && ws.readyState === WebSocket.OPEN) {
      pingSentAt = performance.now();
      sendWs({ type: "ping" });
    }
  }

  statusPowerBtn.addEventListener("click", () => {
    statusPowerBtn.classList.add("pinging");
    window.setTimeout(() => statusPowerBtn.classList.remove("pinging"), 250);
    void loadStatus();
    if (ws && ws.readyState === WebSocket.OPEN) measureLatency();
    else connectWs();
  });

  async function loadStatus() {
    try {
      const res = await fetch("/api/status", { cache: "no-store" });
      if (res.status === 401) {
        location.reload();
        return;
      }
      const data = await res.json();
      const host = data.hostname || "Console";
      hostLabel.textContent = host;
      statusBadge.className = "hero-badge hero-badge-ok";
      statusMsg.textContent = data.message || "PocketScope ready";
      statusPort.textContent = String(data.port ?? "—");
      statusClients.textContent = String(data.clients ?? "—");
      statusHeadline.textContent = "Gamescope Connected";
      statusMeta.textContent = `v${data.version || "0.1.0"} · ${host}`;
    } catch {
      statusBadge.className = "hero-badge hero-badge-err";
      statusMsg.textContent = "Unable to reach console";
      statusHeadline.textContent = "Console Unreachable";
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
      statusPowerBtn.classList.add("live");
      monState.subscribed = false;
      updateMonitorSubscription();
      void loadStatus();
      void loadJobs();
      measureLatency();
    });
    ws.addEventListener("message", (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "pong") {
          if (pingSentAt > 0) {
            const ms = Math.max(1, Math.round(performance.now() - pingSentAt));
            statusLatency.textContent = `${ms} ms`;
            pingSentAt = 0;
          }
        } else if (msg.type === "hello" && msg.hostname) {
          hostLabel.textContent = msg.hostname;
        } else if (msg.type === "job_update" && msg.job) {
          upsertJob(msg.job);
        } else if (msg.type === "input_error") {
          if (msg.error !== lastInputError) showInError(msg.error);
        } else if (msg.type === "telemetry") {
          if (monState.subscribed) handleTelemetry(msg);
        }
      } catch {
        // Ignore malformed frames
      }
    });
    ws.addEventListener("close", (ev) => {
      statusPowerBtn.classList.remove("live");
      if (pad.holding) setHold(false); // the server releases held buttons on disconnect
      if (monState.subscribed) {
        monState.subscribed = false;
        setMonPill("wait", "Reconnecting");
      }
      statusLatency.textContent = "—";
      if (ev.code === 4001) {
        setPill("err", "Unpaired");
        statusBadge.className = "hero-badge hero-badge-err";
        statusMsg.textContent = "Session rotated";
        statusHeadline.textContent = "Session Rotated";
        statusMeta.textContent = "Scan the new QR code in Decky Quick Access Menu.";
        return;
      }
      setPill("wait", "Reconnecting");
      statusBadge.className = "hero-badge hero-badge-wait";
      statusHeadline.textContent = "Reconnecting…";
      renderJobsPill(sortedJobs());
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
  void loadJobs(); // the "Needs you" banner shows right after a reload
  connectWs();
})();
