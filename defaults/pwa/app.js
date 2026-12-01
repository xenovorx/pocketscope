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
  };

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

  function sortedJobs() {
    return Array.from(jobsState.jobs.values()).sort((a, b) => {
      const aa = ACTIVE.has(a.status) ? 0 : 1;
      const bb = ACTIVE.has(b.status) ? 0 : 1;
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
      jobsPill.textContent = `Jobs ${active[0].percent || 0}%`;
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
      bits.push(`${job.percent || 0}%`);
      if (job.detail) bits.push(job.detail);
      if (job.bytes_total) bits.push(`${formatBytes(job.bytes_done || 0)} / ${formatBytes(job.bytes_total)}`);
      const sp = formatSpeed(job.speed_bps);
      if (sp) bits.push(sp);
      const eta = formatEta(job.eta_s);
      if (eta) bits.push(eta);
    } else {
      if (job.status === "done" && job.detail) bits.push(job.detail);
      bits.push(formatAgo(job.finished_at || job.updated_at));
    }
    return bits.filter(Boolean).join(" · ");
  }

  function cardKey(job) {
    return `${job.status}|${jobsState.logs.has(job.id) ? 1 : 0}`;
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
    chip.textContent = STATUS_LABEL[job.status] || job.status;
    head.append(title, chip);
    card.appendChild(head);

    let fill = null;
    if (active) {
      const track = document.createElement("div");
      track.className = "progress-track";
      fill = document.createElement("div");
      fill.className = "progress-fill";
      fill.style.width = `${job.percent || 0}%`;
      track.appendChild(fill);
      card.appendChild(track);
    }

    const meta = document.createElement("div");
    meta.className = "job-meta";
    meta.textContent = jobMetaText(job);
    card.appendChild(meta);

    if (job.error && !active && job.status !== "cancelled") {
      const err = document.createElement("div");
      err.className = "job-error";
      err.textContent = job.error;
      card.appendChild(err);
    }

    const actions = document.createElement("div");
    actions.className = "job-actions";
    if (active) {
      actions.appendChild(
        jobButton("Cancel", "btn-danger", async (ev) => {
          ev.currentTarget.disabled = true;
          try {
            const data = await apiJson(`/api/jobs/${encodeURIComponent(job.id)}/cancel`, { method: "POST" });
            if (data.job) upsertJob(data.job);
          } catch (err) {
            showJobsToast(err.message);
          }
        })
      );
    }
    if (job.root) {
      actions.appendChild(
        jobButton("Open folder", "btn-secondary", () => {
          closeJobs();
          fsState.loaded = true;
          selectTab("files");
          void loadDir(job.root, job.status === "done" ? job.target : parentPath(job.path));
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
    if (!active) {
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
    return { el: card, key: cardKey(job), fill, meta };
  }

  function parentPath(rel) {
    if (!rel) return "";
    const idx = rel.lastIndexOf("/");
    return idx === -1 ? "" : rel.slice(0, idx);
  }

  function showJobsToast(msg) {
    const note = document.createElement("div");
    note.className = "job-error";
    note.textContent = msg;
    jobsList.before(note);
    window.setTimeout(() => note.remove(), 4000);
  }

  function renderJobs() {
    const jobs = sortedJobs();
    renderJobsPill(jobs);
    if (!jobsState.open) return;
    for (const job of jobs) if (!ACTIVE.has(job.status)) jobsState.seen.add(job.id);
    jobsClear.hidden = !jobs.some((j) => !ACTIVE.has(j.status));
    if (!jobs.length) {
      jobsState.cards.clear();
      const empty = document.createElement("div");
      empty.className = "fs-empty";
      empty.textContent = "No jobs yet. Extracting an archive shows up here.";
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
    const finished = sortedJobs().filter((j) => !ACTIVE.has(j.status));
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
    const area = document.createElementNS(SVG_NS, "path");
    area.setAttribute("class", "area");
    const line = document.createElementNS(SVG_NS, "polyline");
    line.setAttribute("class", "line");
    svg.append(area, line);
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
    const [area, line] = svg.childNodes;
    line.setAttribute("points", pts.join(" "));
    if (pts.length > 1) {
      const first = pts[0].split(",")[0];
      const last = pts[pts.length - 1].split(",")[0];
      area.setAttribute("d", `M${first},100 L${pts.join(" L")} L${last},100 Z`);
    } else {
      area.setAttribute("d", "");
    }
  }

  function meter(pct, invert) {
    const wrap = el("div", "meter");
    if (invert) wrap.dataset.invert = "1";
    const fill = el("div");
    wrap.appendChild(fill);
    setMeter(wrap, pct);
    return wrap;
  }

  function meterLevel(wrap, p) {
    // Usage meters: high is bad. Battery meters (data-invert): low is bad.
    if (wrap.dataset.invert) return p <= 10 ? " err" : p <= 20 ? " warn" : " ok";
    return p >= 95 ? " err" : p >= 85 ? " warn" : "";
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

  // A "gauge" card: kicker + subtitle, big value + temp chip, sparkline, extra slot.
  function gaugeCard(key, kicker, sparkClass) {
    let card = monState.cards.get(key);
    if (card) return card;
    const root = el("div", "card mon-card");
    const head = el("div", "mon-card-head");
    const kick = el("span", "card-kicker", kicker);
    const sub = el("span", "mon-sub");
    head.append(kick, sub);
    const big = el("div", "mon-big");
    const value = el("span", "mon-value");
    const chip = el("span", "temp-chip none", "— °C");
    big.append(value, chip);
    const spark = makeSpark(sparkClass);
    const extra = el("div", "mon-rows");
    root.append(head, big, spark, extra);
    card = { root, kick, sub, value, chip, spark, extra };
    monState.cards.set(key, card);
    return card;
  }

  function listCard(key, kicker, wide) {
    let card = monState.cards.get(key);
    if (card) return card;
    const root = el("div", `card mon-card${wide ? " wide" : ""}`);
    const head = el("div", "mon-card-head");
    const kick = el("span", "card-kicker", kicker);
    const sub = el("span", "mon-sub");
    head.append(kick, sub);
    const rows = el("div", "mon-rows");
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
      strip = el("div", "core-strip");
      strip.setAttribute("aria-label", `${cores.length} cores`);
      for (let i = 0; i < cores.length; i += 1) strip.appendChild(el("span"));
      card.extra.replaceChildren(strip);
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
    const card = listCard("mem", "Memory");
    const pct = mem.total ? (mem.used * 100) / mem.total : 0;
    card.sub.textContent = `${Math.round(pct)}% used`;
    const ram = el("div", "mon-row");
    ram.append(rowLine("RAM", `${formatBytes(mem.used)} / ${formatBytes(mem.total)}`), meter(pct));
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
    const card = listCard("fans", "Fans");
    const live = fans.filter((f) => f.connected || f.rpm > 0);
    const idle = fans.length - live.length;
    card.sub.textContent = live.some((f) => f.stalled) ? "Stall detected" : `${live.length} spinning`;
    const rows = live.map((f) =>
      rowLine(`${f.label} · ${f.chip}`, f.stalled ? "0 RPM · stopped" : `${f.rpm} RPM`, f.stalled ? "err" : "")
    );
    if (idle > 0) rows.push(rowLine(`${idle} empty header${idle === 1 ? "" : "s"}`, "0 RPM", "muted"));
    card.rows.replaceChildren(...rows);
    return [card.root];
  }

  function renderDrives(drives) {
    if (!drives.length) return [];
    const card = listCard("drives", "Drive temps");
    card.sub.textContent = "";
    card.rows.replaceChildren(
      ...drives.map((d) => rowLine(d.label, fmtTemp(d.temp_c), tempClass(d.temp_c) === "err" ? "err" : ""))
    );
    return [card.root];
  }

  function renderBattery(batteries) {
    if (!batteries.length) return [];
    return batteries.map((b) => {
      const card = listCard(`bat:${b.name}`, "Battery");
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
    const card = listCard("storage", "Storage", true);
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
    setMonPill("ok", "Live");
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
    const btn = el("button", danger ? "danger" : "", label);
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
      monState.subscribed = false;
      updateMonitorSubscription();
      void loadStatus();
      void loadJobs();
    });
    ws.addEventListener("message", (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "hello" && msg.hostname) {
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
      if (pad.holding) setHold(false); // the server releases held buttons on disconnect
      if (monState.subscribed) {
        monState.subscribed = false;
        setMonPill("wait", "Reconnecting");
      }
      if (ev.code === 4001) {
        setPill("err", "Unpaired");
        statusMsg.textContent = "Session rotated";
        statusMeta.textContent = "Scan the new QR code in Decky Quick Access Menu.";
        return;
      }
      setPill("wait", "Reconnecting");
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
  connectWs();
})();
