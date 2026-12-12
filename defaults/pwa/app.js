(() => {
  const hostLabel = document.getElementById("host-label");
  const connPill = document.getElementById("conn-pill");
  const homeFoot = document.getElementById("home-foot");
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
  const sheetPanel = sheetBackdrop.querySelector(".sheet");

  let reconnectMs = 1000;
  let ws = null;
  const fsState = {
    root: "",
    path: "",
    roots: [],
    loaded: false,
  };
  // The Add wizard's state (see "Add wizard" below); here because opening or
  // closing any sheet checks it.
  const wiz = { open: false, away: false, step: "start" };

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
    if (wiz.open) wizClosed();
  }

  sheetClose.addEventListener("click", closeSheet);
  sheetBackdrop.addEventListener("click", (ev) => {
    if (ev.target === sheetBackdrop) closeSheet();
  });

  function openSheet(title, buildFn, opts = {}) {
    // The Jobs drawer sits above sheets: close it, or a sheet opened from a
    // job card (Pick the game file, Abort, Shortcut) stays hidden behind it.
    if (jobsState.open) closeJobs();
    // Another sheet replaces the Add wizard (it can be resumed from the
    // banner or the job card); the wizard itself passes ``wizard: true``.
    if (wiz.open && !opts.wizard) wizClosed();
    sheetSeq += 1;
    sheetPanel.classList.toggle("sheet-full", Boolean(opts.full));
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

  // Inline SVG icons (no CDN): folder, file, archive, torrent, Windows, Linux.
  const ICON_PATHS = {
    dir: '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>',
    file: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/>',
    arc:
      '<path d="M21 8v13H3V8"/><rect x="1" y="3" width="22" height="5" rx="1"/><line x1="10" y1="12" x2="14" y2="12"/>',
    tor: '<path d="M12 3v12"/><polyline points="7 10 12 15 17 10"/><path d="M5 21h14"/><circle cx="12" cy="3" r="0.5"/>',
    win:
      '<rect x="3" y="3" width="8" height="8" rx="1"/><rect x="13" y="3" width="8" height="8" rx="1"/>' +
      '<rect x="3" y="13" width="8" height="8" rx="1"/><rect x="13" y="13" width="8" height="8" rx="1"/>',
    lin: '<polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/>',
    pkg:
      '<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/>' +
      '<polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/>',
  };
  const ICON_LABEL = {
    dir: "Folder", file: "File", arc: "Archive", tor: "Torrent", win: "Windows program", lin: "Linux program", pkg: "Flatpak package",
  };

  function entryKind(entry) {
    if (entry.is_dir) return "dir";
    if (entry.is_archive) return "arc";
    if (entry.is_torrent) return "tor";
    if (FLATPAK_EXT_RE.test(entry.name)) return "pkg";
    if (/\.(exe|msi|bat)$/i.test(entry.name)) return "win";
    if (/\.(appimage|sh|x86_64|x86)$/i.test(entry.name)) return "lin";
    return "file";
  }

  function fileIcon(kind) {
    const span = document.createElement("span");
    span.className = `fs-ico ${kind}`;
    span.setAttribute("role", "img");
    span.setAttribute("aria-label", ICON_LABEL[kind] || "File");
    span.innerHTML =
      '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" ' +
      `stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON_PATHS[kind] || ICON_PATHS.file}</svg>`;
    return span;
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

      const badge = fileIcon(entryKind(entry));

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

      if (!entry.is_dir && FLATPAK_EXT_RE.test(entry.name)) {
        body.appendChild(
          button("Install Flatpak…", "btn-secondary", () =>
            openWizardFlatpak({ root: fsState.root, path: rel, name: entry.name })
          )
        );
      }
      if (entry.is_dir || GAME_EXT_RE.test(entry.name)) {
        body.appendChild(button("Add to Steam…", "btn-secondary", () => openWizardAt({ root: fsState.root, path: rel })));
      }
      if (!entry.is_dir && APPIMAGE_EXT_RE.test(entry.name)) {
        body.appendChild(
          button("Adopt into Apps…", "btn-secondary", () =>
            openAdoptSheet({ root: fsState.root, path: rel, name: entry.name })
          )
        );
      }
      if (entry.protected) {
        body.appendChild(note("🔒 PocketScope protects this folder: Steam or Decky need it, so it can't be moved, renamed or deleted here."));
        return;
      }

      const moveBtn = button("Move to…", "btn-secondary", () => openMoveSheet(entry, rel));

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

      body.append(moveBtn, renameBtn, delBtn);
    });
  }

  // Move: instant on one drive (toast with Undo); to another drive it is a
  // background job that copies first and removes the original at the end.
  function openMoveSheet(entry, rel) {
    const from = { root: fsState.root, path: fsState.path };
    const dest = { root: fsState.root, path: fsState.path, free: null };
    openSheet(`Move ${entry.name}`, (body) => {
      const destText = el("span", "dl-dest-text");
      const destRow = el("div", "dl-dest");
      destRow.append(destText);
      const msg = el("div", "fs-meta");
      const go = button("Move here", "btn-primary", () => void doMove());
      let moving = false;
      // A folder can't go into itself: hide it from the list (a link to a
      // folder moves as itself, so it may go into the folder it points to).
      const realDir = entry.is_dir && !entry.is_symlink;
      const picker = folderPicker(dest, renderDest, { exclude: realDir ? { root: from.root, path: rel } : null });
      function renderDest() {
        destText.textContent = `${rootLabel(dest.root)}${dest.path ? ` / ${dest.path}` : ""}`;
        if (moving) return;
        const same = dest.root === from.root && dest.path === from.path;
        go.disabled = same;
        setNote(msg, same ? "It is in this folder now: open the folder to move it to." : "", false);
      }
      async function doMove() {
        if (moving) return;
        moving = true;
        go.disabled = true;
        setNote(msg, "Moving…", false);
        try {
          const res = await postJson("/api/fs/move", {
            root: from.root,
            path: rel,
            dest_root: dest.root,
            dest_path: dest.path,
          });
          closeSheet();
          if (res.job) {
            jobsState.watched.add(res.job.id);
            upsertJob(res.job);
            showActionToast(`Moving “${entry.name}” to another drive: it copies first`, "Jobs", async () => openJobs());
            return;
          }
          await loadDir(fsState.root, fsState.path);
          const where = `${rootLabel(res.root)}${res.folder ? ` / ${res.folder}` : ""}`;
          showActionToast(`Moved “${entry.name}” to ${where}`, "Undo", async () => {
            await postJson("/api/fs/move", { root: res.root, path: res.path, dest_root: from.root, dest_path: from.path });
            if (fsState.loaded) await loadDir(fsState.root, fsState.path);
          });
        } catch (err) {
          moving = false;
          renderDest();
          setNote(msg, err.message, true);
        }
      }
      renderDest();
      body.append(
        labelled("Move to", destRow),
        picker.el,
        el("p", "card-meta", "To another drive it copies first, then removes the original. Steam shortcuts and Apps that use it don't follow the move."),
        go,
        msg
      );
      void picker.show();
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

  // A toast for ~10 s with one action button (Undo, Jobs…); a failed action
  // shows its error in the toast for 4 s.
  function showActionToast(text, actionLabel, action) {
    hideUndoToast();
    const t = el("div", "toast");
    t.setAttribute("role", "status");
    const label = el("span", "toast-text", text);
    const btn = button(actionLabel, "toast-btn", async () => {
      btn.disabled = true;
      window.clearTimeout(undoToast.timer); // the action may take a while: keep the toast for its answer
      try {
        await action();
        hideUndoToast();
      } catch (err) {
        label.textContent = err.message;
        btn.hidden = true;
        window.clearTimeout(undoToast.timer);
        undoToast.timer = window.setTimeout(hideUndoToast, 4000);
      }
    });
    t.append(label, btn);
    document.body.appendChild(t);
    undoToast.el = t;
    undoToast.timer = window.setTimeout(hideUndoToast, 10000);
  }

  function showUndoToast(text, trashIds) {
    const ids = (Array.isArray(trashIds) ? trashIds : [trashIds]).filter(Boolean);
    showActionToast(text, "Undo", async () => {
      let lastRes = null;
      for (const id of ids) {
        lastRes = await postJson("/api/fs/restore", { trash_id: id });
      }
      if (fsState.loaded && lastRes && lastRes.root === fsState.root) await loadDir(fsState.root, fsState.path);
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
    const movedFromHere = job.kind === "move" && (job.meta || {}).src_root === fsState.root;
    if ((job.status === "done" || job.kind === "move") && fsState.loaded && (job.root === fsState.root || movedFromHere)) {
      void loadDir(fsState.root, fsState.path);
    }
    if (
      job.status === "done" &&
      ["app_install", "app_update", "flatpak_install", "flatpak_update", "flatpak_uninstall"].includes(job.kind)
    ) {
      appsState.loadedAt = 0;
      if (libState.tab === "apps") void loadApps(true);
    }
    if (job.status === "done" && job.kind === "flatpak_uninstall" && (job.meta || {}).data_trash_id) {
      showUndoToast("App data moved to the Trash", job.meta.data_trash_id);
    }
    if (job.status === "error" && jobsState.watched.has(job.id)) {
      showFsError(`${job.title}: ${job.error || "failed"}`);
    }
    jobsState.watched.delete(job.id);
  }

  function upsertJob(job) {
    const prev = jobsState.jobs.get(job.id);
    if (prev && (job.updated_at || 0) < (prev.updated_at || 0)) {
      // An older snapshot: an HTTP answer (e.g. the 202 of a quick move) that
      // lost the race with the WebSocket push of the job's end. Keep the newer
      // one; if that end was never handled for a watched job, handle it now.
      if (jobsState.watched.has(job.id) && ACTIVE.has(job.status) && !ACTIVE.has(prev.status)) {
        onJobFinished(prev, job);
      }
      return;
    }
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

  const homeJobsLabel = document.getElementById("home-jobs-label");
  function renderJobsPill(jobs) {
    const active = jobs.filter((j) => ACTIVE.has(j.status));
    updateJobsPoll(active.length);
    homeJobsLabel.textContent = active.length ? `Jobs (${active.length})` : "Jobs";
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
    return `${job.status}|${jobsState.logs.has(job.id) ? 1 : 0}|${m.pausable ? 1 : 0}${m.resumable ? 1 : 0}|${m.stage || ""}|${m.no_cancel ? 1 : 0}${m.indeterminate ? 1 : 0}`;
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
    if (active && !meta.no_cancel) {
      actions.appendChild(jobAction("Cancel", "btn-danger", `/api/jobs/${jid}/cancel`));
    }
    if (job.kind === "steam_install" && active && meta.stage === "installing") {
      actions.appendChild(jobButton("Open the install", "btn-primary", () => openWizardForJob(job)));
    }
    if (job.kind === "steam_install" && !active && INSTALL_PENDING.has(meta.stage)) {
      actions.appendChild(jobButton("Pick the game file", "btn-primary", () => openWizardForJob(job)));
      actions.appendChild(jobButton("Abort", "btn-danger", () => openInstallAbortSheet(job)));
    }
    if (job.kind === "steam_install" && meta.stage === "finished" && meta.appid) {
      actions.appendChild(jobButton("Game", "btn-secondary", () => openGameSheet({ appid: meta.appid, name: meta.name })));
    }
    const addable = addableFromJob(job);
    if (addable) {
      actions.appendChild(jobButton("Add to Steam…", "btn-primary", () => openWizardAt(addable)));
    }
    const flatpakFile = flatpakFromJob(job);
    if (flatpakFile) {
      actions.appendChild(jobButton("Install Flatpak…", "btn-primary", () => openWizardFlatpak(flatpakFile)));
    }
    if (job.status === "done" && (job.kind === "app_install" || job.kind === "flatpak_install")) {
      actions.appendChild(
        jobButton("Open in Apps", "btn-secondary", () => {
          closeJobs();
          selectTab("home");
          setLibraryTab("apps", true);
        })
      );
      if (job.kind === "app_install" && meta.root && meta.path) {
        actions.appendChild(
          jobButton("Add to Steam…", "btn-primary", () =>
            openWizardAt({ root: meta.root, path: meta.path }, { appId: meta.app_id || "", moveAppimage: false, lockAppimagePath: true })
          )
        );
      }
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

  // A finished download or extraction that left one game folder or file:
  // its card offers "Add to Steam…" (the wizard at step 1).
  function addableFromJob(job) {
    if (job.status !== "done" || !job.root) return null;
    const m = job.meta || {};
    if ((job.kind === "download" || job.kind === "torrent") && m.added) {
      return m.added_dir || GAME_EXT_RE.test(m.added) ? { root: job.root, path: m.added } : null;
    }
    if (job.kind === "extract" && m.mode === "folder" && job.target) return { root: job.root, path: job.target };
    return null;
  }

  function flatpakFromJob(job) {
    if (job.status !== "done" || !job.root) return null;
    const m = job.meta || {};
    if ((job.kind === "download" || job.kind === "torrent") && m.added && FLATPAK_EXT_RE.test(m.added)) {
      return { root: job.root, path: m.added, name: m.added.split("/").pop() };
    }
    return null;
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
    if (!job || !wizPill.hidden) {
      needsBanner.hidden = true;
      needsBanner.onclick = null;
      return;
    }
    const name = (job.meta || {}).name || job.title;
    // Both states open the Add wizard at that job's step (2 or 3).
    needsBanner.onclick = () => openWizardForJob(jobsState.jobs.get(job.id) || job);
    if (waiting(job)) {
      const what = (job.meta || {}).stage === "pick_exe" ? "the installer finished" : "the installer stopped";
      needsBanner.textContent = `${name}: ${what}. Pick the game file →`;
      needsBanner.classList.add("needs-act");
    } else {
      needsBanner.textContent = `${name}: the installer is running on the PC →`;
      needsBanner.classList.remove("needs-act");
    }
    needsBanner.hidden = false;
  }

  function renderJobs() {
    const jobs = sortedJobs();
    renderNeedsBanner(jobs);
    wizJobTick();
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
    if (document.visibilityState === "visible") {
      void loadJobs();
      if (activeTab === "home") void loadLibrary(false);
    } else updateJobsPoll(0);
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

  function isHomeRoot(rootId) {
    const r = fsState.roots.find((x) => x.id === rootId);
    return r ? (typeof r.is_home === "boolean" ? r.is_home : r.id === "home") : rootId === "home";
  }

  function folderPicker(dest, onChange, opts = {}) {
    // Browse folders; the folder shown is the destination. ``opts.exclude``
    // ({root, path}) is a folder left out of the list (Move: the folder itself).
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
        const ex = opts.exclude;
        const dirs = (data.entries || []).filter(
          (e) => e.is_dir && !(ex && ex.root === dest.root && joinRelPath(dest.path, e.name) === ex.path)
        );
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
    const dest = opts.dest ? { ...opts.dest, free: null } : { root: fsState.root, path: fsState.path, free: null };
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
        const autoCheck = checkRow("Check for updates automatically (asks github.com once each time PocketScope starts)", st.check_updates !== false);
        const updInfo = note("Checking for updates…");
        const updLinkRow = el("div", "fs-meta");
        updLinkRow.hidden = true;
        const updCheckBtn = button("Check for updates", "btn-secondary", async () => {
          updCheckBtn.disabled = true;
          setNote(updInfo, "Checking GitHub Releases…");
          try {
            const u = await postJson("/api/update/check", {});
            renderUpdateBlock(u);
          } catch (e) {
            setNote(updInfo, e.message, true);
          }
          updCheckBtn.disabled = false;
        });

        function renderUpdateBlock(u) {
          if (!u) return;
          settingsBtn.classList.toggle("has-update", Boolean(u.has_update));
          updLinkRow.replaceChildren();
          updLinkRow.hidden = true;
          const ver = u.current_version ? `v${u.current_version}` : (conn.version ? `v${conn.version}` : "PocketScope");
          if (!u.checked_ok) {
            setNote(updInfo, u.error ? `${ver} — ${u.error}` : `${ver} — not checked yet.`);
            return;
          }
          if (!u.has_update) {
            setNote(updInfo, `${ver} — up to date.`);
            return;
          }
          const extras = [];
          if (u.gaming) extras.push("Close the running game first.");
          else if (u.active_jobs) extras.push("Wait for active jobs to finish first.");
          const how = u.sha256
            ? "Open PocketScope in Decky's Quick Access Menu on the console to install it in one tap."
            : "This release has no checksum file, so install its zip by hand from the release page.";
          setNote(
            updInfo,
            `Update available: v${u.latest_version} (installed ${ver}). ${how}${extras.length ? " " + extras.join(" ") : ""}`
          );
          if (u.release_url) {
            const a = el("a", "link-inline", "Release notes");
            a.href = u.release_url;
            a.target = "_blank";
            a.rel = "noopener";
            updLinkRow.appendChild(a);
            updLinkRow.hidden = false;
          }
        }

        void (async () => {
          try {
            const u = await apiJson("/api/update");
            if (guard()) renderUpdateBlock(u);
          } catch (e) {
            if (guard()) setNote(updInfo, e.message, true);
          }
        })();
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
            check_updates: autoCheck.box.checked,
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
          el("div", "card-kicker", "Updates"),
          autoCheck.lab,
          updInfo,
          updLinkRow,
          updCheckBtn,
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
  const FLATPAK_EXT_RE = /\.(flatpak|flatpakref)$/i;
  const APPIMAGE_EXT_RE = /\.appimage$/i;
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
      const badge = fileIcon(c.kind === "windows" ? "win" : "lin");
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

  function artworkPanel(appid, gameName, onApplied) {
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
      const r = await postJson(`/api/steam/shortcuts/${encodeURIComponent(appid)}/artwork`, payload).catch((e) => {
        setNote(msg, e.message, true);
        return null;
      });
      if (r && onApplied) onApplied();
      return r;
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

  async function artworkOrHint(appid, name, onApplied) {
    try {
      const st = await steamStatus();
      if (st.steamgriddb) return artworkPanel(appid, name, onApplied);
    } catch {
      // fall through to the hint
    }
    return note("Add covers: save a free SteamGridDB key in ⚙ Settings.");
  }

  // ---------------------------------------------------------------------
  // Add wizard: one step-by-step flow for a game on the PC (an installer or
  // a game that is ready to play). Steps: start → pick → found → installing
  // → gamefile → name → done; a ready game skips installing and gamefile.
  // Resumable from the "Needs you" banner and the job cards.
  // ---------------------------------------------------------------------
  const wizPill = document.getElementById("wiz-pill");
  const WIZ_KEYS = [
    ["Tab", "Tab"], ["⇧ Tab", "Shift+Tab"], ["Space", "Space"], ["Enter", "Enter"], ["Esc", "Esc"],
    ["←", "Left"], ["→", "Right"], ["↑", "Up"], ["↓", "Down"],
  ];
  const WIZ_STEPS = {
    installer: { found: 1, installing: 2, gamefile: 3, name: 4, done: 5, total: 5 },
    ready: { found: 1, name: 2, done: 3, total: 3 },
  };

  // The pill takes the "Needs you" banner's place under the top bar (away
  // from the trackpad) while the user is off on another tab.
  function showWizPill(on) {
    wizPill.hidden = !on;
    renderNeedsBanner(sortedJobs());
  }

  function wizReset(patch) {
    Object.assign(
      wiz,
      {
        step: "start",
        source: null, // {root, path} picked or passed in
        startDir: null, // where the picker opens
        scan: null, // /api/steam/scan answer for source
        sel: 0, // chosen candidate
        mode: "", // "installer" | "ready"
        modeTouched: false,
        showOthers: false,
        tool: "", // Proton version (Advanced; "" = Steam's default)
        ldPreload: false,
        moveAppimage: false,
        lockAppimagePath: false,
        name: "",
        jobId: "",
        appid: 0,
        files: null, // install/scan answer
        fileSel: 0,
        exe: "",
        art: null,
        done: null,
        away: false,
        aborting: false,
        lastJobKey: "",
        liveEl: null,
        // Phase 9d: AppImages / ports + Flatpaks
        appUrl: "",
        appResolved: null,
        appAsset: "",
        appName: "",
        appDest: null,
        appId: "",
        appMeta: null,
        fpQuery: "",
        fpResults: null,
        fpAppId: "",
        fpName: "",
        fpLocal: null,
        addToSteam: false,
      },
      patch || {}
    );
  }
  wizReset();

  function openWizard() {
    wizReset();
    renderWizard();
  }

  function openWizardAt(source, extra) {
    wizReset(Object.assign({ step: "found", source: { root: source.root, path: source.path } }, extra || {}));
    renderWizard();
  }

  function openWizardFlatpak(loc) {
    wizReset({
      step: "flatpaklocal",
      fpLocal: { root: loc.root, path: loc.path, name: loc.name || loc.path.split("/").pop() },
      fpName: (loc.name || loc.path.split("/").pop()).replace(FLATPAK_EXT_RE, ""),
    });
    renderWizard();
  }

  function openWizardForJob(job) {
    const m = job.meta || {};
    const running = ACTIVE.has(job.status) && m.stage === "installing";
    wizReset({
      step: running || (m.stage === "installing" && job.status === "error") ? "installing" : "gamefile",
      mode: "installer",
      modeTouched: true,
      jobId: job.id,
      appid: m.appid || 0,
      name: m.name || "",
      source: job.root ? { root: job.root, path: job.path } : null,
    });
    renderWizard();
  }

  function wizClosed() {
    wiz.open = false;
    wiz.liveEl = null;
    if (!wiz.away) showWizPill(false);
  }

  function wizGo(step) {
    wiz.step = step;
    renderWizard();
  }

  function wizBack() {
    if (["pick", "applink", "flathub"].includes(wiz.step)) return "start";
    if (wiz.step === "found") return wiz.appMeta ? null : "pick";
    if (wiz.step === "name") return wiz.mode === "installer" ? "gamefile" : wiz.appMeta ? "appdone" : "found";
    return null;
  }

  function wizStepLabel() {
    const path = WIZ_STEPS[wiz.mode];
    if (wiz.step === "found" && !wiz.scan) return "Step 1";
    if (["applink", "appinstall", "appdone"].includes(wiz.step)) return "App";
    if (["flathub", "flatpaklocal", "flatpakinstall", "flatpakdone"].includes(wiz.step)) return "Flatpak";
    if (!path || !path[wiz.step]) return "";
    return `Step ${path[wiz.step]} of ${path.total}`;
  }

  function wizTitle() {
    if (wiz.step === "start") return "Add a game or app";
    if (["applink", "appinstall", "appdone"].includes(wiz.step)) {
      return wiz.appName ? `Add ${wiz.appName}` : "Add from link";
    }
    if (wiz.step === "flathub") return "Add from Flathub";
    if (["flatpaklocal", "flatpakinstall", "flatpakdone"].includes(wiz.step)) {
      return wiz.fpName ? `Install ${wiz.fpName}` : "Install Flatpak";
    }
    return wiz.name && wiz.step !== "pick" ? `Add ${wiz.name}` : "Add a game";
  }

  function renderWizard() {
    wiz.open = true;
    wiz.away = false;
    wiz.liveEl = null;
    showWizPill(false);
    openSheet(
      wizTitle(),
      (body) => {
        const alive = sheetGuard();
        const head = el("div", "wiz-head");
        const back = wizBack();
        if (back) head.appendChild(button("‹ Back", "btn-ghost wiz-back", () => wizGo(back)));
        const counter = el("span", "wiz-step", wizStepLabel());
        head.appendChild(counter);
        const view = el("div", "wiz-view");
        body.append(head, view);
        const steps = {
          start: wizStart,
          pick: wizPick,
          found: wizFound,
          installing: wizInstalling,
          gamefile: wizGameFile,
          name: wizName,
          done: wizDone,
          applink: wizAppLink,
          appinstall: wizAppInstall,
          appdone: wizAppDone,
          flathub: wizFlathub,
          flatpaklocal: wizFlatpakLocal,
          flatpakinstall: wizFlatpakInstall,
          flatpakdone: wizFlatpakDone,
        };
        steps[wiz.step](view, alive, () => {
          counter.textContent = wizStepLabel();
          sheetTitle.textContent = wizTitle();
        });
      },
      { full: true, wizard: true }
    );
  }

  function wizQuestion(text) {
    return el("h2", "wiz-q", text);
  }

  function optionCard(title, sub, iconKind, onClick) {
    const b = button("", "opt-card", onClick);
    const text = el("span", "opt-text");
    text.append(el("span", "opt-title", title), el("span", "opt-sub", sub));
    b.append(fileIcon(iconKind), text);
    return b;
  }

  // Step 0: what to add.
  function wizStart(view) {
    view.append(
      wizQuestion("What do you want to add?"),
      optionCard("A game I downloaded", "Pick its folder, or its installer (a setup file)", "dir", () => wizGo("pick")),
      optionCard("From a link (AppImage / GitHub)", "Install an AppImage or Linux port from GitHub, GitLab, Codeberg, or a direct link", "lin", () => wizGo("applink")),
      optionCard("From Flathub", "Search and install Linux apps for this user", "pkg", () => wizGo("flathub")),
      optionCard("Download a game first", "From a link or a torrent. When it's done, its job card offers Add to Steam…", "tor", () => {
        closeSheet();
        void openDownloadFromHome();
      })
    );
  }

  // ~/Downloads when it exists, else the home root.
  let downloadsCache = null;
  async function downloadsDest() {
    await ensureRoots();
    const home = (fsState.roots[0] || {}).id || "";
    if (downloadsCache && downloadsCache.root === home) return { ...downloadsCache };
    let path = "";
    try {
      await apiJson(`/api/fs/list?${new URLSearchParams({ root: home, path: "Downloads" }).toString()}`);
      path = "Downloads";
    } catch {
      // no Downloads folder: the home root
    }
    downloadsCache = { root: home, path };
    return { ...downloadsCache };
  }

  async function openDownloadFromHome() {
    try {
      openDownloadSheet({ dest: await downloadsDest() });
    } catch (e) {
      showToast(e.message);
    }
  }

  // Step "pick": a folder or a game/installer file.
  function wizPick(view, alive) {
    const status = note("Loading folders…");
    view.append(wizQuestion("Where is the game?"), note("Open the game's folder and tap “Use this folder”, or tap its installer or game file.", "card-meta"), status);
    void (async () => {
      let dest;
      try {
        dest = wiz.startDir ? { ...wiz.startDir } : await downloadsDest();
      } catch (e) {
        setNote(status, e.message, true);
        return;
      }
      if (!alive()) return;
      status.remove();
      const wrap = el("div", "dl-picker wiz-picker");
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
      const use = button("Use this folder", "btn-primary");
      const list = el("div", "dl-picker-list wiz-pick-list");
      wrap.append(head, where, list);
      view.append(use, wrap);
      const choose = (loc) => {
        wiz.source = loc;
        wiz.startDir = { root: dest.root, path: dest.path };
        wiz.scan = null;
        wiz.sel = 0;
        wiz.modeTouched = false;
        wiz.mode = "";
        wiz.name = "";
        wizGo("found");
      };
      use.addEventListener("click", () => choose({ root: dest.root, path: dest.path }));
      async function show() {
        where.textContent = `${rootLabel(dest.root)}${dest.path ? ` / ${dest.path}` : ""}`;
        use.disabled = !dest.path;
        up.disabled = !dest.path;
        list.replaceChildren(note("Loading…"));
        try {
          const data = await apiJson(`/api/fs/list?${new URLSearchParams({ root: dest.root, path: dest.path }).toString()}`);
          if (!alive()) return;
          list.replaceChildren();
          const entries = (data.entries || []).filter((e) => e.is_dir || GAME_EXT_RE.test(e.name));
          if (!entries.length) list.appendChild(note("No folders or game files here."));
          for (const e of entries) {
            const row = button("", "dl-folder wiz-entry", () => {
              if (e.is_dir) {
                dest.path = joinRelPath(dest.path, e.name);
                void show();
              } else {
                choose({ root: dest.root, path: joinRelPath(dest.path, e.name) });
              }
            });
            row.append(fileIcon(entryKind(e)), el("span", "wiz-entry-name", e.name));
            list.appendChild(row);
          }
        } catch (err) {
          list.replaceChildren(note(err.message, "job-error"));
        }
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
      void show();
    })();
  }

  function sizeAndFolder(c) {
    const folder = parentPath(c.rel || "");
    return [formatBytes(c.size), folder ? `in ${folder}` : ""].filter(Boolean).join(" · ");
  }

  // Step 1: what PocketScope found there.
  function wizFound(view, alive, relabel) {
    const status = note(`Looking at ${(wiz.source && wiz.source.path.split("/").pop()) || "it"}…`);
    view.append(status);
    void (async () => {
      let st;
      try {
        const [scan, steam] = await Promise.all([
          wiz.scan ? Promise.resolve(wiz.scan) : postJson("/api/steam/scan", wiz.source),
          steamStatus(true),
        ]);
        wiz.scan = scan;
        st = steam;
      } catch (e) {
        if (!alive()) return;
        if (wiz.appMeta) {
          setNote(status, `${wiz.appName || "App"} was installed and saved in Apps, but couldn't check Steam: ${e.message}`, true);
          view.append(
            button("Keep in Apps only", "btn-primary", () => wizGo("appdone")),
            button("Try again", "btn-secondary", () => wizGo("found"))
          );
        } else {
          setNote(status, e.message, true);
          view.appendChild(button("Pick something else", "btn-secondary", () => wizGo("pick")));
        }
        return;
      }
      if (!alive()) return;
      if (!st.available) {
        if (wiz.appMeta) {
          setNote(status, `${wiz.appName || "App"} was installed and saved in Apps. Steam isn't running on the PC — start it (Game Mode) to add a shortcut, or keep it in Apps only.`);
          view.append(
            button("Keep in Apps only", "btn-primary", () => wizGo("appdone")),
            button("Try again", "btn-secondary", () => wizGo("found"))
          );
        } else {
          setNote(status, "Steam isn't running on the PC. Start it (Game Mode) and try again.", true);
          view.appendChild(button("Try again", "btn-primary", () => wizGo("found")));
        }
        return;
      }
      const cands = wiz.scan.candidates || [];
      if (!cands.length) {
        if (wiz.appMeta) {
          setNote(status, `${wiz.appName || "App"} was installed and saved in Apps, but PocketScope didn't find a game file to add to Steam.`);
          view.append(
            button("Keep in Apps only", "btn-primary", () => wizGo("appdone")),
            button("Try again", "btn-secondary", () => wizGo("found"))
          );
        } else {
          setNote(status, "No game found here. Pick the folder the game was unpacked into, or its installer.", true);
          view.appendChild(button("Pick something else", "btn-secondary", () => wizGo("pick")));
        }
        return;
      }
      status.remove();
      if (wiz.sel >= cands.length) wiz.sel = 0;
      const c = cands[wiz.sel];
      const win = c.kind === "windows";
      if (!wiz.modeTouched) wiz.mode = win && c.installer ? "installer" : "ready";
      if (wiz.mode === "installer" && !win) wiz.mode = "ready";
      if (!wiz.name) wiz.name = wiz.scan.name || "";
      relabel();
      const msg = note("");
      const card = el("div", "card wiz-card");
      if (wiz.mode === "installer") {
        const go = button("Install it", "btn-primary", async () => {
          if (!c.loc) return setNote(msg, "That file is outside the Files folders.", true);
          go.disabled = true;
          setNote(msg, "Talking to Steam…");
          try {
            const data = await postJson("/api/steam/install/start", {
              root: c.loc.root,
              path: c.loc.path,
              name: wiz.name || wiz.scan.name || c.name,
              compat_tool: wiz.tool,
            });
            if (data.job) upsertJob(data.job);
            wiz.jobId = data.job.id;
            wiz.appid = (data.job.meta || {}).appid || 0;
            if (alive()) wizGo("installing");
          } catch (e) {
            go.disabled = false;
            setNote(msg, e.message, true);
          }
        });
        card.append(
          el("div", "card-kicker", "This is an installer"),
          el("div", "wiz-file", c.name),
          el("p", "card-meta", "PocketScope starts it on the PC; you click through it on the TV or with the keys here."),
          go,
          button("No, this is the game itself", "btn-link", () => {
            wiz.mode = "ready";
            wiz.modeTouched = true;
            wizGo("found");
          })
        );
      } else {
        const srcFolder = wiz.source
          ? `Folder: ${rootLabel(wiz.source.root)}${parentPath(wiz.source.path) ? ` / ${parentPath(wiz.source.path)}` : ""}`
          : "";
        card.append(
          el("div", "card-kicker", "Ready to play"),
          el("div", "wiz-file", c.name),
          note(sizeAndFolder(c)),
          ...(srcFolder ? [note(srcFolder)] : []),
          el("p", "card-meta", win ? "Windows game (runs with Proton)" : "Linux game"),
          button("Next", "btn-primary", () => wizGo("name")),
          ...(wiz.appMeta ? [button("Keep in Apps only (skip Steam)", "btn-ghost", () => wizGo("appdone"))] : [])
        );
        if (win) {
          card.appendChild(
            button("It's an installer", "btn-link", () => {
              wiz.mode = "installer";
              wiz.modeTouched = true;
              wizGo("found");
            })
          );
        }
      }
      view.append(card, msg);
      if (cands.length > 1) {
        const others = button(wiz.showOthers ? "Hide the other files" : "Not this file? Show other files", "btn-link", () => {
          wiz.showOthers = !wiz.showOthers;
          wizGo("found");
        });
        view.appendChild(others);
        if (wiz.showOthers) {
          const list = candidateList(cands, (i) => {
            wiz.sel = i;
            wiz.modeTouched = false;
            wiz.showOthers = false;
            wizGo("found");
          });
          list.querySelectorAll("input")[wiz.sel].checked = true;
          view.appendChild(list);
        }
      }
      view.appendChild(wizAdvanced(c));
    })();
  }

  // Step 1's closed Advanced: Proton version, LD_PRELOAD, AppImage move.
  function wizAdvanced(c) {
    const adv = el("details", "st-advanced");
    adv.appendChild(el("summary", "", "Advanced"));
    if (c.kind === "windows") {
      const sel = el("select", "select");
      const def = el("option", "", "Steam's default Proton");
      def.value = "";
      sel.appendChild(def);
      sel.addEventListener("change", () => (wiz.tool = sel.value));
      let loaded = false;
      adv.addEventListener("toggle", async () => {
        if (!adv.open || loaded) return;
        loaded = true;
        try {
          const t = await compatTools();
          for (const tool of t.tools || []) {
            const extra = tool.is_default ? " (Steam default)" : tool.is_legacy ? " (old)" : "";
            const opt = el("option", "", `${tool.display_name}${extra}`);
            opt.value = tool.name;
            opt.selected = tool.name === wiz.tool;
            sel.appendChild(opt);
          }
        } catch (e) {
          adv.appendChild(note(`Proton list: ${e.message}`, "job-error"));
        }
      });
      adv.appendChild(labelled("Proton version", sel));
    } else {
      const ld = checkRow('Launch with LD_PRELOAD="" (fixes some native games on NVIDIA; the Steam overlay then stays off)', wiz.ldPreload);
      ld.box.addEventListener("change", () => (wiz.ldPreload = ld.box.checked));
      adv.appendChild(ld.lab);
      if (/\.appimage$/i.test(c.name) && !wiz.lockAppimagePath) {
        const mv = checkRow("Move the AppImage to ~/AppImages", wiz.moveAppimage);
        mv.box.addEventListener("change", () => (wiz.moveAppimage = mv.box.checked));
        adv.appendChild(mv.lab);
      }
    }
    return adv;
  }

  function wizJob() {
    return wiz.jobId ? jobsState.jobs.get(wiz.jobId) || null : null;
  }

  function liveText(job) {
    if (!job) return "Starting…";
    if (ACTIVE.has(job.status)) {
      return /^Starting/.test(job.detail || "") || !job.detail ? "Starting…" : "The installer is running on the PC";
    }
    return job.error || "The installer stopped.";
  }

  function wizKeys(msg) {
    const grid = el("div", "key-grid wiz-keys");
    for (const [label, key] of WIZ_KEYS) {
      const b = button(label, ["←", "→", "↑", "↓"].includes(label) ? "nav-key" : "", async () => {
        b.classList.add("flash");
        window.setTimeout(() => b.classList.remove("flash"), 150);
        try {
          await postJson("/api/input/key", { key });
        } catch (e) {
          setNote(msg, e.message, true);
        }
      });
      grid.appendChild(b);
    }
    return grid;
  }

  // Leave for the Input tab's trackpad; a pill brings the wizard back.
  function wizAway() {
    wiz.away = true;
    closeSheet();
    wizPill.textContent = "‹ Back to the install";
    wizPill.classList.remove("needs-act");
    showWizPill(true);
    selectTab("input");
    wizJobTick();
  }

  wizPill.addEventListener("click", () => {
    wiz.away = false;
    showWizPill(false);
    const job = wizJob();
    if (wiz.step === "installing" && job && (job.meta || {}).stage === "pick_exe") wiz.step = "gamefile";
    renderWizard();
  });

  function waitJob(id, pred, ms) {
    return new Promise((resolve, reject) => {
      const t0 = Date.now();
      const tick = () => {
        const job = jobsState.jobs.get(id);
        if (job && pred(job)) return resolve(job);
        if (Date.now() - t0 > ms) return reject(new Error("The installer is still running on the PC: close it there first."));
        void loadJobs();
        window.setTimeout(tick, 600);
      };
      tick();
    });
  }

  // "Abort and remove the shortcut" (steps 2 and 3), with a confirm.
  function abortBox(msg) {
    const wrap = el("div", "wiz-abort");
    const ask = button("Abort and remove the shortcut", "btn-danger", () => {
      ask.hidden = true;
      confirmBox.hidden = false;
    });
    const confirmBox = el("div", "dl-box wiz-confirm");
    confirmBox.hidden = true;
    const del = checkRow("Also delete what the installer put in the game's Windows files (C: drive)", false);
    const yes = button("Yes, remove it", "btn-danger", async () => {
      yes.disabled = true;
      wiz.aborting = true;
      try {
        const job = wizJob();
        if (job && ACTIVE.has(job.status)) {
          setNote(msg, "Stopping the installer…");
          await apiJson(`/api/jobs/${encodeURIComponent(wiz.jobId)}/cancel`, { method: "POST" });
          await waitJob(wiz.jobId, (j) => !ACTIVE.has(j.status), 60000);
        }
        setNote(msg, "Removing the shortcut…");
        const data = await postJson("/api/steam/install/abort", { job_id: wiz.jobId, delete_prefix: del.box.checked });
        if (data.job) upsertJob(data.job);
        closeSheet();
        wizReset();
        showToast(data.warning || "Install aborted: its Steam shortcut is gone.");
      } catch (e) {
        wiz.aborting = false;
        yes.disabled = false;
        setNote(msg, e.message, true);
      }
    });
    const no = button("Keep it", "btn-ghost", () => {
      ask.hidden = false;
      confirmBox.hidden = true;
    });
    confirmBox.append(el("p", "card-meta", "Removes the Steam shortcut made for this installer."), del.lab, yes, no);
    wrap.append(ask, confirmBox);
    return wrap;
  }

  // Step 2: the installer runs on the PC.
  function wizInstalling(view) {
    const job = wizJob();
    const msg = note("");
    const live = el("p", "wiz-live", liveText(job));
    wiz.liveEl = live;
    const active = !job || ACTIVE.has(job.status);
    view.append(wizQuestion("Installing on the PC"), live);
    if (active) {
      const track = el("div", "progress-track indeterminate");
      track.appendChild(el("div", "progress-fill"));
      view.append(
        track,
        el("p", "card-meta", "If it asks for a folder, pick one you'll find again, e.g. on a games drive."),
        el("div", "dl-label", "Keys for the installer"),
        wizKeys(msg),
        button("Trackpad", "btn-secondary", wizAway),
        button("Cancel", "btn-secondary", async (ev) => {
          ev.currentTarget.disabled = true;
          try {
            const data = await apiJson(`/api/jobs/${encodeURIComponent(wiz.jobId)}/cancel`, { method: "POST" });
            if (data.job) upsertJob(data.job);
            setNote(msg, "Asking Steam to stop it…");
          } catch (e) {
            setNote(msg, e.message, true);
          }
        })
      );
    } else {
      live.className = "wiz-live job-error";
      view.append(button("Pick the game file anyway", "btn-primary", () => wizGo("gamefile")));
    }
    view.append(msg, abortBox(msg));
  }

  // Called on every jobs render: follow the wizard's active job.
  function wizJobTick() {
    if (!wiz.jobId || (!wiz.open && !wiz.away)) return;
    const job = wizJob();
    if (!job) return;
    const m = job.meta || {};
    const key = `${job.status}|${m.stage || ""}|${job.percent || 0}|${job.detail || ""}`;
    if (key === wiz.lastJobKey) return;
    const first = !wiz.lastJobKey;
    wiz.lastJobKey = key;
    if (wiz.step === "appinstall") {
      if (job.status === "done") {
        wiz.appMeta = m;
        wiz.appId = m.app_id || wiz.appId || "";
        wiz.jobId = "";
        appsState.loadedAt = 0;
        if (m.kind === "port" && m.root && m.path) {
          wiz.source = { root: m.root, path: m.path };
          wiz.scan = null;
          wiz.mode = "";
          wiz.modeTouched = false;
          wiz.moveAppimage = false;
          wiz.lockAppimagePath = true;
          wizGo("found");
        } else {
          wizGo("appdone");
        }
      } else if (!ACTIVE.has(job.status)) {
        if (!first) wizGo("appinstall");
      } else if (wiz.liveEl) {
        wiz.liveEl(job);
      }
      return;
    }
    if (wiz.step === "flatpakinstall") {
      if (job.status === "done") {
        wiz.fpAppId = m.app_id || (m.installed && m.installed[0]) || wiz.fpAppId || "";
        wiz.jobId = "";
        appsState.loadedAt = 0;
        wizGo("flatpakdone");
      } else if (!ACTIVE.has(job.status)) {
        if (!first) wizGo("flatpakinstall");
      } else if (wiz.liveEl) {
        wiz.liveEl(job);
      }
      return;
    }
    if (wiz.step !== "installing" || wiz.aborting) return;
    const pickNow = m.stage === "pick_exe" && !ACTIVE.has(job.status);
    if (wiz.away) {
      // On the Input tab: don't move on, only say so on the pill.
      if (pickNow) {
        wizPill.textContent = "The installer finished: pick the game file →";
        wizPill.classList.add("needs-act");
      }
      return;
    }
    if (pickNow) {
      wizGo("gamefile");
    } else if (!ACTIVE.has(job.status)) {
      if (!first) wizGo("installing"); // show the failure
    } else if (wiz.liveEl) {
      wiz.liveEl.textContent = liveText(job);
    }
  }

  // Step 3: which file starts the game (installers only).
  function wizGameFile(view, alive) {
    const msg = note("");
    const status = note("Looking for the game files the installer added…");
    const body = el("div", "dl-box");
    view.append(wizQuestion("Which file starts the game?"), status, body);
    const other = button("Look in another folder", "btn-secondary");
    const adv = el("details", "st-advanced");
    adv.appendChild(el("summary", "", "Advanced"));
    adv.hidden = true;
    view.append(other, msg, adv, abortBox(msg));

    function showPicker(intro) {
      other.hidden = true;
      const box = el("div", "dl-box");
      void (async () => {
        let dest;
        try {
          dest = wiz.source ? { root: wiz.source.root, path: parentPath(wiz.source.path) } : await downloadsDest();
          await ensureRoots();
        } catch (e) {
          setNote(msg, e.message, true);
          return;
        }
        if (!alive()) return;
        const all = checkRow("Show every game file, not only the new ones", false);
        const picker = folderPicker(dest, () => {});
        const go = button("Look in this folder", "btn-secondary", () => void scan({ root: dest.root, path: dest.path, all: all.box.checked }));
        box.append(...(intro ? [el("p", "card-meta", intro)] : []), picker.el, all.lab, go);
        void picker.show();
      })();
      other.after(box);
    }
    other.addEventListener("click", () => showPicker(""));

    function render() {
      body.replaceChildren();
      const cands = (wiz.files && wiz.files.candidates) || [];
      if (wiz.files && wiz.files.prefix && adv.hidden) {
        const pfx = wiz.files.prefix;
        adv.appendChild(button("Open the game's Windows files (C: drive)", "btn-secondary", () => openInFiles(pfx.root, pfx.path)));
        adv.hidden = false;
      }
      if (!cands.length) {
        status.textContent = "";
        if (other.hidden === false) {
          showPicker("The installer may have put the game outside the game's Windows files (C: drive). Open the folder you picked in the installer.");
        }
        return;
      }
      status.textContent = cands.length > 1 ? "Best guess:" : "";
      if (wiz.fileSel >= cands.length) wiz.fileSel = 0;
      const c = cands[wiz.fileSel];
      const card = el("div", "card wiz-card");
      card.append(
        el("div", "wiz-file", c.name),
        note(sizeAndFolder(c)),
        button("Use this", "btn-primary", () => {
          wiz.exe = c.path;
          wizGo("name");
        })
      );
      body.appendChild(card);
      if (cands.length > 1) {
        const toggle = button(wiz.showOthers ? "Hide the other files" : "Show other files", "btn-link", () => {
          wiz.showOthers = !wiz.showOthers;
          render();
        });
        body.appendChild(toggle);
        if (wiz.showOthers) {
          const list = candidateList(cands, (i) => {
            wiz.fileSel = i;
            wiz.showOthers = false;
            render();
          });
          list.querySelectorAll("input")[wiz.fileSel].checked = true;
          body.appendChild(list);
        }
      }
    }

    async function scan(extra) {
      status.textContent = "Looking…";
      try {
        const data = await postJson("/api/steam/install/scan", { job_id: wiz.jobId, ...(extra || {}) });
        if (!alive()) return;
        wiz.files = data;
        wiz.fileSel = 0;
        if (!(data.candidates || []).length && extra) {
          setNote(status, "No game file in that folder.", true);
          return;
        }
        render();
      } catch (e) {
        if (alive()) setNote(status, e.message, true);
      }
    }
    if (wiz.files) render();
    else void scan();
  }

  // Step 4: name and cover; the shortcut is created (ready) or finished
  // (installer) here, then the chosen artwork is applied to it.
  function wizName(view, alive) {
    const name = textInput("Name in Steam");
    name.value = wiz.name;
    name.autocapitalize = "words";
    name.addEventListener("input", () => (wiz.name = name.value));
    const preview = el("div", "wiz-cover-row");
    const coverCtl = el("div", "dl-box");
    const msg = note("");
    const go = button(wiz.mode === "installer" ? "Finish" : "Add to Steam", "btn-primary");
    view.append(wizQuestion("Name and cover"), labelled("Name", name), preview, coverCtl, go, msg);
    if (!wiz.art) wiz.art = { state: "idle", gameId: null, gameName: "", thumb: "", pick: "", none: false, key: true };
    const art = wiz.art;

    function drawPreview() {
      const box = el("div", "lib-cover wiz-cover");
      if (art.thumb && !art.none) {
        const img = el("img");
        img.alt = "";
        img.referrerPolicy = "no-referrer";
        img.src = art.thumb;
        box.appendChild(img);
      } else {
        box.appendChild(nameTile(name.value.trim() || wiz.name));
      }
      const side = el("div", "wiz-cover-side");
      if (!art.key) {
        side.appendChild(note("Add covers: save a free SteamGridDB key in ⚙ Settings.", "card-meta"));
      } else if (art.state === "loading") {
        side.appendChild(note("Finding a cover…"));
      } else {
        side.appendChild(
          note(art.none ? "No cover" : art.gameName ? `Cover: ${art.gameName}` : "No cover found", "card-meta")
        );
        side.appendChild(button("Change cover", "btn-secondary", openChooser));
        side.appendChild(
          button(art.none ? "Use a cover" : "No cover", "btn-ghost", () => {
            art.none = !art.none;
            drawPreview();
          })
        );
      }
      preview.replaceChildren(box, side);
    }

    async function topCapsule(g) {
      const qs = new URLSearchParams({ game_id: String(g.id), kind: "capsule" });
      const data = await apiJson(`/api/steam/artwork/assets?${qs.toString()}`);
      return data.assets || [];
    }

    async function autoFind() {
      art.state = "loading";
      drawPreview();
      try {
        const term = (name.value.trim() || wiz.name).slice(0, 100);
        const data = await apiJson(`/api/steam/artwork/search?q=${encodeURIComponent(term)}`);
        const g = (data.games || [])[0];
        if (g) {
          const caps = await topCapsule(g);
          art.gameId = g.id;
          art.gameName = `${g.name}${g.year ? ` (${g.year})` : ""}`;
          art.thumb = caps.length ? caps[0].thumb : "";
          art.pick = "";
        }
      } catch {
        // no cover; the user can search by hand
      }
      art.state = "done";
      if (alive()) drawPreview();
    }

    // Pick a SteamGridDB game and (optionally) its portrait; kept in the
    // wizard and applied once the shortcut exists.
    function openChooser() {
      const q = textInput("Game name on SteamGridDB");
      q.value = name.value.trim() || wiz.name;
      const find = button("Search", "btn-secondary");
      const row = el("div", "dl-row");
      row.append(q, find);
      const results = el("div", "dl-picker-list");
      const grid = el("div", "st-art-grid st-art-capsule");
      const done = button("Done", "btn-ghost", () => coverCtl.replaceChildren());
      coverCtl.replaceChildren(row, results, grid, done);
      let seq = 0;
      async function search() {
        const term = q.value.trim();
        if (!term) return;
        const my = ++seq;
        results.replaceChildren(note("Searching…"));
        grid.replaceChildren();
        try {
          const data = await apiJson(`/api/steam/artwork/search?q=${encodeURIComponent(term)}`);
          if (my !== seq) return;
          results.replaceChildren();
          if (!(data.games || []).length) results.appendChild(note("No match. Try a shorter name."));
          for (const g of data.games || []) {
            results.appendChild(
              button(`${g.name}${g.year ? ` (${g.year})` : ""}${g.verified ? " ✓" : ""}`, "dl-folder", async () => {
                const mine = ++seq;
                grid.replaceChildren(note("Loading covers…"));
                try {
                  const caps = await topCapsule(g);
                  if (mine !== seq) return;
                  art.gameId = g.id;
                  art.gameName = `${g.name}${g.year ? ` (${g.year})` : ""}`;
                  art.thumb = caps.length ? caps[0].thumb : "";
                  art.pick = "";
                  art.none = false;
                  drawPreview();
                  grid.replaceChildren();
                  if (!caps.length) grid.appendChild(note("No portrait covers for this game: the other artwork is still used."));
                  caps.forEach((a, i) => {
                    const tile = el("button", `st-art${i === 0 ? " applied" : ""}`);
                    tile.type = "button";
                    const img = el("img");
                    img.src = a.thumb;
                    img.alt = "";
                    img.loading = "lazy";
                    img.referrerPolicy = "no-referrer";
                    tile.appendChild(img);
                    tile.addEventListener("click", () => {
                      for (const t of grid.children) t.classList.remove("applied");
                      tile.classList.add("applied");
                      art.thumb = a.thumb;
                      art.pick = i === 0 ? "" : a.url;
                      drawPreview();
                    });
                    grid.appendChild(tile);
                  });
                } catch (e) {
                  if (mine === seq) grid.replaceChildren(note(e.message, "job-error"));
                }
              })
            );
          }
        } catch (e) {
          if (my === seq) results.replaceChildren(note(e.message, "job-error"));
        }
      }
      find.addEventListener("click", () => void search());
      q.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") void search();
      });
      void search();
    }

    go.addEventListener("click", async () => {
      const finalName = name.value.trim();
      if (!finalName) return setNote(msg, "Type a name first.", true);
      wiz.name = finalName;
      go.disabled = true;
      setNote(msg, "Talking to Steam…");
      let sc;
      try {
        if (wiz.mode === "installer") {
          const data = await postJson("/api/steam/install/finish", { job_id: wiz.jobId, exe: wiz.exe, name: finalName });
          if (data.job) upsertJob(data.job);
          sc = data.shortcut || {};
        } else {
          const c = wiz.scan.candidates[wiz.sel];
          if (!c.loc) throw new Error("That file is outside the Files folders.");
          const win = c.kind === "windows";
          const data = await postJson("/api/steam/shortcuts", {
            root: c.loc.root,
            path: c.loc.path,
            name: finalName,
            compat_tool: win ? wiz.tool : "",
            move_appimage: !win && !wiz.lockAppimagePath && wiz.moveAppimage,
            clear_ld_preload: !win && wiz.ldPreload,
          });
          sc = data.shortcut || {};
          if (wiz.appId && sc.appid) {
            try {
              await postJson(`/api/apps/${encodeURIComponent(wiz.appId)}/steam-appid`, { appid: sc.appid });
              appsState.loadedAt = 0;
            } catch {
              // Best effort: the Steam shortcut is already created.
            }
          }
        }
      } catch (e) {
        go.disabled = false;
        setNote(msg, e.status === 503 ? steamDownText(e) : e.message, true);
        return;
      }
      wiz.appid = sc.appid;
      wiz.jobId = "";
      let artNote = "";
      let covered = false;
      if (art.gameId && !art.none) {
        setNote(msg, "Adding the cover…");
        try {
          const payload = { game_id: art.gameId };
          if (art.pick) payload.pick = { capsule: art.pick };
          const r = await postJson(`/api/steam/shortcuts/${encodeURIComponent(sc.appid)}/artwork`, payload);
          covered = (r.applied || []).includes("capsule");
          if ((r.failed || []).length) artNote = `Some artwork failed: ${r.failed.map((f) => f.kind).join(", ")}.`;
        } catch (e) {
          artNote = `The cover could not be added: ${e.message}`;
        }
      }
      void loadLibrary(true);
      wiz.done = { appid: sc.appid, name: sc.name || finalName, covered, artNote };
      if (alive()) wizGo("done");
    });

    drawPreview();
    void (async () => {
      try {
        art.key = Boolean((await steamStatus()).steamgriddb);
      } catch {
        art.key = false;
      }
      if (!alive()) return;
      if (art.key && art.state === "idle") void autoFind();
      else drawPreview();
    })();
  }

  // Step 5: done.
  function wizDone(view) {
    const d = wiz.done || {};
    const msg = note(d.artNote || "");
    view.append(
      el("div", "wiz-done-cover", ""),
      wizQuestion(d.name || "Done"),
      el("p", "card-meta", "is in your Steam library."),
      button("Play now", "btn-primary", () => void playGame(d.appid, msg)),
      button("Add another", "btn-secondary", openWizard),
      button("Close", "btn-ghost", closeSheet),
      msg
    );
    view.firstChild.appendChild(coverBox(d.appid, d.name, d.covered, Date.now(), "lib-cover-big"));
  }

  // AppImage / GitHub link wizard steps (9d)
  function wizAppLink(view, alive, relabel) {
    const urlInput = textInput("https://github.com/owner/repo", "url");
    urlInput.inputMode = "url";
    urlInput.value = wiz.appUrl || "";
    const urlRow = el("div", "dl-row");
    urlRow.appendChild(urlInput);
    if (canPaste) {
      urlRow.appendChild(
        button("Paste", "btn-secondary", async () => {
          try {
            urlInput.value = (await navigator.clipboard.readText()).trim();
          } catch {}
        })
      );
    }
    const checkBtn = button("Check link", "btn-primary");
    const msg = note("");
    const resultBox = el("div", "dl-box");
    view.append(wizQuestion("Install from a link"), labelled("Release or file link", urlRow), checkBtn, msg, resultBox);

    function renderResolved() {
      resultBox.replaceChildren();
      const r = wiz.appResolved;
      if (!r) return;
      const assets = r.assets || [];
      if (!assets.length) {
        resultBox.appendChild(note("No Linux x86-64 files were found in this release.", "job-error"));
        return;
      }
      const installable = assets.filter((a) => a.installable);
      if (!wiz.appAsset || !assets.some((a) => a.name === wiz.appAsset)) {
        wiz.appAsset = r.recommended || (installable[0] && installable[0].name) || assets[0].name;
      }
      const selectedAsset = () => assets.find((a) => a.name === wiz.appAsset) || assets[0];
      const defName =
        (r.source && r.source.repo ? r.source.repo.split("/").pop() : "") ||
        selectedAsset().name.replace(/\.(appimage|zip|tar\..*)$/i, "");
      if (!wiz.appName) wiz.appName = defName;
      relabel();

      const card = el("div", "card wiz-card");
      const relName = r.release ? r.release.name || r.release.tag || "Release" : "";
      const relTag = r.release && r.release.tag && r.release.tag !== relName ? ` (${r.release.tag})` : "";
      const relInfo = r.release ? `${relName}${relTag}` : "Direct link";
      card.appendChild(el("div", "card-kicker", relInfo));
      if (r.skipped) card.appendChild(note(`${r.skipped} non-Linux file(s) hidden.`));

      const assetWrap = el("div", "wiz-assets");
      for (const a of assets) {
        const lab = el("label", "st-cand");
        const radio = el("input");
        radio.type = "radio";
        radio.name = "ps-app-asset";
        radio.value = a.name;
        radio.checked = a.name === wiz.appAsset;
        radio.disabled = !a.installable;
        radio.addEventListener("change", () => {
          wiz.appAsset = a.name;
          renderDestLabel();
        });
        const info = el("span", "st-cand-text");
        const subParts = [a.kind === "appimage" ? "AppImage" : a.kind === "flatpak" ? "Flatpak (use Flathub)" : "Archive (extracts automatically)"];
        if (a.size) subParts.push(formatBytes(a.size));
        info.append(el("span", "st-cand-name", a.name), el("span", "fs-meta", subParts.join(" · ")));
        lab.append(radio, info);
        assetWrap.appendChild(lab);
      }

      const nameIn = textInput("App name");
      nameIn.value = wiz.appName;
      nameIn.addEventListener("input", () => {
        wiz.appName = nameIn.value;
        relabel();
      });

      const destLabel = el("span", "dl-dest-text");
      const destChange = button("Change folder", "btn-ghost");
      const destRow = el("div", "wiz-dest-box");
      destRow.append(destLabel, destChange);
      const pickerHolder = el("div", "dl-box");
      pickerHolder.hidden = true;
      let picker = null;

      function defaultFolderText() {
        const a = selectedAsset();
        return a.kind === "appimage" ? "~/AppImages (default)" : "~/Games/Ports (default)";
      }

      function renderDestLabel() {
        if (wiz.appDest && wiz.appDest.root) {
          destLabel.textContent = `${rootLabel(wiz.appDest.root)}${wiz.appDest.path ? ` / ${wiz.appDest.path}` : ""}`;
        } else {
          destLabel.textContent = `Saves to ${defaultFolderText()}`;
        }
      }
      renderDestLabel();

      destChange.addEventListener("click", async () => {
        if (!pickerHolder.hidden) {
          pickerHolder.hidden = true;
          destChange.textContent = "Change folder";
          return;
        }
        await ensureRoots();
        const draft = wiz.appDest ? { ...wiz.appDest } : { root: (fsState.roots[0] || {}).id || "", path: "" };
        picker = folderPicker(draft, () => {
          wiz.appDest = { root: draft.root, path: draft.path };
          renderDestLabel();
        });
        pickerHolder.replaceChildren(picker.el, button("Use default folder", "btn-ghost", () => {
          wiz.appDest = null;
          pickerHolder.hidden = true;
          destChange.textContent = "Change folder";
          renderDestLabel();
        }));
        pickerHolder.hidden = false;
        destChange.textContent = "Done";
        void picker.show();
      });

      const installBtn = button("Install", "btn-primary", async () => {
        const cur = selectedAsset();
        if (!cur.installable) return setNote(msg, "Pick an AppImage or Linux archive.", true);
        installBtn.disabled = true;
        setNote(msg, "Starting install…");
        try {
          const payload = { url: wiz.appUrl, asset: cur.name, name: wiz.appName.trim() };
          if (wiz.appDest && wiz.appDest.root) {
            payload.root = wiz.appDest.root;
            payload.path = wiz.appDest.path || "";
          }
          const data = await postJson("/api/apps/install", payload);
          if (data.job) upsertJob(data.job);
          wiz.jobId = data.job.id;
          wiz.lastJobKey = "";
          if (alive()) wizGo("appinstall");
        } catch (e) {
          installBtn.disabled = false;
          setNote(msg, e.message, true);
        }
      });
      installBtn.disabled = !installable.length;

      card.append(assetWrap, labelled("Name", nameIn), labelled("Destination folder", destRow), pickerHolder, installBtn);
      resultBox.appendChild(card);
    }

    async function doResolve() {
      const u = urlInput.value.trim();
      if (!u) return setNote(msg, "Paste a link first.", true);
      wiz.appUrl = u;
      wiz.appAsset = "";
      wiz.appName = "";
      checkBtn.disabled = true;
      setNote(msg, "Checking link…");
      try {
        wiz.appResolved = await postJson("/api/apps/resolve", { url: u });
        if (!alive()) return;
        setNote(msg, "");
        renderResolved();
      } catch (e) {
        if (!alive()) return;
        wiz.appResolved = null;
        resultBox.replaceChildren();
        setNote(msg, e.message, true);
      } finally {
        if (alive()) checkBtn.disabled = false;
      }
    }

    checkBtn.addEventListener("click", () => void doResolve());
    urlInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") void doResolve();
    });
    if (wiz.appResolved) renderResolved();
  }

  function makeJobMonitor(job, onUpdate) {
    const track = el("div", "progress-track");
    const fill = el("div", "progress-fill");
    track.appendChild(fill);
    const metaEl = el("div", "fs-meta");
    function update(j) {
      const indet = Boolean((j.meta || {}).indeterminate) || !j.bytes_total;
      track.classList.toggle("indeterminate", indet && ACTIVE.has(j.status));
      fill.style.width = indet ? "40%" : `${Math.max(0, Math.min(100, j.percent || 0))}%`;
      metaEl.textContent = jobMetaText(j) || "Starting…";
      if (onUpdate) onUpdate(j);
    }
    if (job) update(job);
    else metaEl.textContent = "Starting…";
    return { track, metaEl, update };
  }

  function wizAppInstall(view) {
    const job = wizJob();
    const active = !job || ACTIVE.has(job.status);
    const msg = note("");
    const mon = makeJobMonitor(job);
    wiz.liveEl = mon.update;
    view.append(wizQuestion(active ? "Installing app…" : "Install stopped"));
    if (active) {
      view.append(
        mon.track,
        mon.metaEl,
        button("Cancel", "btn-secondary", async (ev) => {
          ev.currentTarget.disabled = true;
          try {
            const data = await apiJson(`/api/jobs/${encodeURIComponent(wiz.jobId)}/cancel`, { method: "POST" });
            if (data.job) upsertJob(data.job);
            setNote(msg, "Cancelling…");
          } catch (e) {
            setNote(msg, e.message, true);
          }
        })
      );
    } else {
      view.append(
        note((job && job.error) || "The install did not finish.", "job-error"),
        button("Try again", "btn-primary", () => wizGo("applink")),
        button("Close", "btn-ghost", closeSheet)
      );
    }
    view.appendChild(msg);
  }

  function wizAppDone(view) {
    const m = wiz.appMeta || {};
    const where = m.root ? `${rootLabel(m.root)}${m.path ? ` / ${m.path}` : ""}` : "";
    const msg = note("");
    const addBox = checkRow("Add to Steam", Boolean(wiz.addToSteam));
    const adv = el("details", "st-advanced");
    adv.appendChild(el("summary", "", "Advanced"));
    const ld = checkRow('Launch with LD_PRELOAD="" (fixes some native games on NVIDIA; the Steam overlay then stays off)', wiz.ldPreload);
    ld.box.addEventListener("change", () => (wiz.ldPreload = ld.box.checked));
    adv.appendChild(ld.lab);
    adv.hidden = !addBox.box.checked;

    const primary = button(addBox.box.checked ? "Next: Name & cover" : "Done", "btn-primary");
    addBox.box.addEventListener("change", () => {
      wiz.addToSteam = addBox.box.checked;
      adv.hidden = !addBox.box.checked;
      primary.textContent = addBox.box.checked ? "Next: Name & cover" : "Done";
    });

    primary.addEventListener("click", async () => {
      if (!addBox.box.checked) {
        closeSheet();
        selectTab("home");
        setLibraryTab("apps", true);
        return;
      }
      if (!m.root || !m.path) return setNote(msg, "This app is outside the Files folders.", true);
      primary.disabled = true;
      setNote(msg, "Checking Steam…");
      try {
        const [scan, st] = await Promise.all([
          postJson("/api/steam/scan", { root: m.root, path: m.path }),
          steamStatus(true),
        ]);
        if (!st.available) {
          primary.disabled = false;
          return setNote(msg, "Steam isn't running on the PC. Start it (Game Mode) and try again.", true);
        }
        wiz.source = { root: m.root, path: m.path };
        wiz.scan = scan;
        wiz.sel = 0;
        wiz.mode = "ready";
        wiz.modeTouched = true;
        wiz.moveAppimage = false;
        wiz.name = wiz.appName || scan.name || "";
        wizGo("name");
      } catch (e) {
        primary.disabled = false;
        setNote(msg, e.message, true);
      }
    });

    view.append(
      wizQuestion(wiz.appName || "App installed"),
      ...(where ? [el("p", "card-meta", `Saved at ${where}`)] : []),
      addBox.lab,
      adv,
      primary,
      button("Add another", "btn-secondary", openWizard),
      msg
    );
  }

  // Flathub / Flatpak wizard steps (9d)
  function wizFlathub(view, alive) {
    const qIn = textInput("Search Flathub or paste a Flathub link", "search");
    qIn.value = wiz.fpQuery || "";
    const searchBtn = button("Search", "btn-primary");
    const statusBox = el("div", "dl-box");
    const resultsBox = el("div", "apps-list");
    const msg = note("Checking Flathub…");
    view.append(wizQuestion("Install from Flathub"), statusBox, qIn, searchBtn, msg, resultsBox);

    let fpState = null;

    async function loadFpStatus() {
      try {
        fpState = await apiJson("/api/flatpak/status");
        if (!alive()) return;
        statusBox.replaceChildren();
        if (!fpState.available) {
          setNote(msg, fpState.error || "Flatpak is not installed on this PC.", true);
          searchBtn.disabled = true;
          return;
        }
        searchBtn.disabled = false;
        if (!fpState.flathub_user) {
          const warn = el("div", "apps-warn");
          const enableBtn = button("Enable Flathub", "btn-primary", async () => {
            enableBtn.disabled = true;
            try {
              await postJson("/api/flatpak/remotes/enable-flathub", {});
              await loadFpStatus();
            } catch (e) {
              enableBtn.disabled = false;
              setNote(msg, e.message, true);
            }
          });
          warn.append(el("div", "", "Flathub isn't enabled for your user yet."), enableBtn);
          statusBox.appendChild(warn);
        }
        if (msg.textContent === "Checking Flathub…") setNote(msg, "");
      } catch (e) {
        if (alive()) setNote(msg, e.message, true);
      }
    }

    async function installHit(appId, name, btn) {
      btn.disabled = true;
      setNote(msg, `Starting install for ${name || appId}…`);
      try {
        const data = await postJson("/api/flatpak/install", { app_id: appId });
        if (data.job) upsertJob(data.job);
        wiz.fpAppId = appId;
        wiz.fpName = name || appId;
        wiz.jobId = data.job.id;
        wiz.lastJobKey = "";
        if (alive()) wizGo("flatpakinstall");
      } catch (e) {
        btn.disabled = false;
        if (e.data && e.data.need_flathub) {
          await loadFpStatus();
        }
        setNote(msg, e.message, true);
      }
    }

    function renderHits(data) {
      resultsBox.replaceChildren();
      const hits = data.app ? [data.app] : data.hits || [];
      if (!hits.length) {
        resultsBox.appendChild(note("No matching apps found on Flathub."));
        return;
      }
      for (const h of hits) {
        const card = el("div", "app-row");
        if (h.icon) {
          const img = el("img", "fp-hit-icon");
          img.src = h.icon;
          img.alt = "";
          card.appendChild(img);
        }
        const main = el("div", "app-row-main");
        main.append(
          el("div", "app-row-title", h.name || h.app_id),
          el("div", "app-row-sub", [h.developer, h.summary].filter(Boolean).join(" · ") || h.app_id)
        );
        card.appendChild(main);
        if (h.installed) {
          const pill = el("span", "app-pill app-pill-muted", h.installed === "system" ? "System" : "Installed");
          card.appendChild(pill);
        } else {
          const btn = button("Install", "btn-primary", () => void installHit(h.app_id, h.name, btn));
          card.appendChild(btn);
        }
        resultsBox.appendChild(card);
      }
    }

    async function doSearch() {
      const q = qIn.value.trim();
      if (!q) return setNote(msg, "Type an app name or paste a Flathub link.", true);
      wiz.fpQuery = q;
      searchBtn.disabled = true;
      setNote(msg, "Searching Flathub…");
      try {
        wiz.fpResults = await postJson("/api/flatpak/search", { query: q });
        if (!alive()) return;
        setNote(msg, "");
        renderHits(wiz.fpResults);
      } catch (e) {
        if (alive()) setNote(msg, e.message, true);
      } finally {
        if (alive()) searchBtn.disabled = false;
      }
    }

    searchBtn.addEventListener("click", () => void doSearch());
    qIn.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") void doSearch();
    });
    if (wiz.fpResults) renderHits(wiz.fpResults);
    void loadFpStatus();
  }

  function wizFlatpakLocal(view, alive) {
    const loc = wiz.fpLocal || {};
    const where = loc.root ? `${rootLabel(loc.root)}${loc.path ? ` / ${loc.path}` : ""}` : loc.path || "";
    const msg = note("");
    const go = button("Install Flatpak", "btn-primary", async () => {
      go.disabled = true;
      setNote(msg, "Starting Flatpak install…");
      try {
        const data = await postJson("/api/flatpak/install", { root: loc.root, path: loc.path });
        if (data.job) upsertJob(data.job);
        wiz.jobId = data.job.id;
        wiz.lastJobKey = "";
        if (alive()) wizGo("flatpakinstall");
      } catch (e) {
        go.disabled = false;
        setNote(msg, e.message, true);
      }
    });
    view.append(
      wizQuestion("Install Flatpak file"),
      el("div", "card wiz-card", ""),
      go,
      msg
    );
    view.children[1].append(
      el("div", "wiz-file", loc.name || "Flatpak"),
      el("p", "card-meta", where),
      el("p", "card-meta", "Installs for your user only.")
    );
  }

  function wizFlatpakInstall(view) {
    const job = wizJob();
    const active = !job || ACTIVE.has(job.status);
    const msg = note("");
    const mon = makeJobMonitor(job);
    wiz.liveEl = mon.update;
    view.append(wizQuestion(active ? "Installing Flatpak…" : "Flatpak install stopped"));
    if (active) {
      view.append(
        mon.track,
        mon.metaEl,
        button("Cancel", "btn-secondary", async (ev) => {
          ev.currentTarget.disabled = true;
          try {
            const data = await apiJson(`/api/jobs/${encodeURIComponent(wiz.jobId)}/cancel`, { method: "POST" });
            if (data.job) upsertJob(data.job);
            setNote(msg, "Cancelling…");
          } catch (e) {
            setNote(msg, e.message, true);
          }
        })
      );
    } else {
      view.append(
        note((job && job.error) || "The Flatpak install did not finish.", "job-error"),
        button("Back to search", "btn-primary", () => wizGo("flathub")),
        button("Close", "btn-ghost", closeSheet)
      );
    }
    view.appendChild(msg);
  }

  function wizFlatpakDone(view, alive) {
    const appId = wiz.fpAppId || "";
    const msg = note("");
    const addBox = checkRow("Add to Steam", Boolean(wiz.addToSteam));
    const nameIn = textInput("Shortcut name (optional)");
    nameIn.value = wiz.fpName || "";
    const nameWrap = labelled("Name in Steam", nameIn);
    nameWrap.hidden = !addBox.box.checked;

    const adv = el("details", "st-advanced");
    adv.appendChild(el("summary", "", "Advanced"));
    const ld = checkRow('Launch with LD_PRELOAD="" (fixes some native games on NVIDIA; the Steam overlay then stays off)', wiz.ldPreload);
    ld.box.addEventListener("change", () => (wiz.ldPreload = ld.box.checked));
    adv.appendChild(ld.lab);
    adv.hidden = !addBox.box.checked;

    const primary = button(addBox.box.checked ? "Add to Steam" : "Done", "btn-primary");
    addBox.box.addEventListener("change", () => {
      wiz.addToSteam = addBox.box.checked;
      nameWrap.hidden = !addBox.box.checked;
      adv.hidden = !addBox.box.checked;
      primary.textContent = addBox.box.checked ? "Add to Steam" : "Done";
    });

    primary.addEventListener("click", async () => {
      if (!addBox.box.checked) {
        closeSheet();
        selectTab("home");
        setLibraryTab("apps", true);
        return;
      }
      if (!appId) return setNote(msg, "Missing Flatpak app id for Steam shortcut.", true);
      primary.disabled = true;
      setNote(msg, "Adding shortcut to Steam…");
      try {
        const res = await postJson("/api/flatpak/shortcut", {
          app_id: appId,
          name: nameIn.value.trim(),
          clear_ld_preload: wiz.ldPreload,
        });
        const sc = res.shortcut || {};
        void loadLibrary(true);
        wiz.done = { appid: sc.appid, name: sc.name || wiz.fpName || appId, covered: false, artNote: "" };
        if (alive()) wizGo("done");
      } catch (e) {
        primary.disabled = false;
        setNote(msg, e.status === 503 ? steamDownText(e) : e.message, true);
      }
    });

    view.append(
      wizQuestion(wiz.fpName || appId || "Flatpak installed"),
      ...(appId ? [el("p", "card-meta", appId)] : []),
      addBox.lab,
      nameWrap,
      adv,
      primary,
      button("Add another", "btn-secondary", openWizard),
      msg
    );
  }

  function openAdoptSheet(loc) {
    openSheet(`Adopt ${loc.name}`, (body) => {
      const alive = sheetGuard();
      const nameIn = textInput("App name (optional)");
      const urlIn = textInput("GitHub / release link for updates (optional)", "url");
      const msg = note("");
      let force = false;
      const go = button("Adopt into Apps", "btn-primary", async () => {
        go.disabled = true;
        setNote(msg, "Adopting…");
        try {
          await postJson("/api/apps/adopt", {
            root: loc.root,
            path: loc.path,
            name: nameIn.value.trim(),
            source_url: urlIn.value.trim(),
            force,
          });
          appsState.loadedAt = 0;
          if (!alive()) return;
          closeSheet();
          selectTab("home");
          setLibraryTab("apps", true);
        } catch (e) {
          go.disabled = false;
          if (e.data && e.data.managed_by === "gearlever" && !force) {
            force = true;
            go.textContent = "Adopt anyway (Gear Lever also manages it)";
            go.className = "btn-danger";
          }
          setNote(msg, e.message, true);
        }
      });
      body.append(
        el("p", "card-meta", "Adds this AppImage to Library → Apps so PocketScope can track it."),
        labelled("Name", nameIn),
        labelled("Update link (optional)", urlIn),
        go,
        msg
      );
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

  // ---------------------------------------------------------------------
  // Home: Library (non-Steam games as covers) and the game sheet
  // ---------------------------------------------------------------------
  const libGrid = document.getElementById("lib-grid");
  const libStatus = document.getElementById("lib-status");
  const libSearch = document.getElementById("lib-search");
  const libMore = document.getElementById("lib-more");
  const libApps = document.getElementById("lib-apps");
  const libSegBtns = Array.from(document.querySelectorAll(".lib-seg [data-lib]"));
  const LIB_CAP = 12; // recently played first; search finds the rest
  const libState = { tab: "games", items: null, loadedAt: 0, loading: null, again: false, showAll: false, error: "" };
  const appsState = { apps: null, flatpak: null, loadedAt: 0, loading: null, error: "", checkingUpdates: false };

  function setLibraryTab(tab, forceLoad) {
    libState.tab = tab === "apps" ? "apps" : "games";
    for (const b of libSegBtns) {
      const on = b.dataset.lib === libState.tab;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", String(on));
    }
    const isGames = libState.tab === "games";
    libGrid.hidden = !isGames;
    libApps.hidden = isGames;
    if (isGames) {
      libStatus.hidden = false;
      renderLibrary();
    } else {
      libSearch.hidden = true;
      libMore.hidden = true;
      libStatus.hidden = true;
      renderApps();
      if (forceLoad || !appsState.loadedAt || Date.now() - appsState.loadedAt > 20000) {
        void loadApps(Boolean(forceLoad));
      }
    }
  }

  for (const b of libSegBtns) {
    b.addEventListener("click", () => setLibraryTab(b.dataset.lib));
  }

  function steamDownText(err) {
    return err && [502, 503, 504].includes(err.status)
      ? "Steam isn't running on the PC. Start it (Game Mode) and try again."
      : (err && err.message) || "Steam isn't reachable.";
  }

  function loadLibrary(force) {
    if (libState.loading) {
      if (force) libState.again = true;
      return libState.loading;
    }
    if (!force && libState.items && Date.now() - libState.loadedAt < 20000) {
      renderLibrary();
      return Promise.resolve();
    }
    libState.loading = (async () => {
      if (!libState.items) libStatus.textContent = "Loading your games…";
      try {
        const data = await apiJson("/api/steam/shortcuts");
        libState.items = data.shortcuts || [];
        libState.error = "";
        libState.loadedAt = Date.now();
      } catch (e) {
        libState.error = steamDownText(e);
      }
      libState.loading = null;
      renderLibrary();
      if (libState.again) {
        libState.again = false;
        await loadLibrary(true);
      }
    })();
    return libState.loading;
  }

  function coverUrl(appid, v) {
    return `/api/steam/shortcuts/${encodeURIComponent(appid)}/cover?v=${encodeURIComponent(v || 0)}`;
  }

  function nameTile(name) {
    return el("span", "lib-cover-name", name || "?");
  }

  // A portrait cover (the shortcut's own, from Steam's grid folder), or a
  // tile with the name when there is none.
  function coverBox(appid, name, hasCover, v, extra) {
    const box = el("div", `lib-cover${extra ? ` ${extra}` : ""}`);
    if (hasCover) {
      const img = el("img");
      img.alt = "";
      img.loading = "lazy";
      img.decoding = "async";
      img.addEventListener("error", () => img.replaceWith(nameTile(name)));
      img.src = coverUrl(appid, v);
      box.appendChild(img);
    } else {
      box.appendChild(nameTile(name));
    }
    return box;
  }

  function renderLibrary() {
    if (libState.tab !== "games") return;
    const items = libState.items;
    libGrid.replaceChildren();
    libMore.hidden = true;
    if (!items) {
      libSearch.hidden = true;
      libStatus.replaceChildren(
        document.createTextNode(libState.error || "Loading your games…"),
        ...(libState.error ? [button("Try again", "btn-ghost lib-retry", () => void loadLibrary(true))] : [])
      );
      return;
    }
    libSearch.hidden = items.length <= 8;
    const term = libSearch.hidden ? "" : libSearch.value.trim().toLowerCase();
    const list = term ? items.filter((s) => s.name.toLowerCase().includes(term)) : items;
    const shown = term || libState.showAll ? list : list.slice(0, LIB_CAP);
    if (!items.length) {
      libStatus.textContent = libState.error || "No games yet. Tap “Add a game or app” to add your first one.";
      return;
    }
    libStatus.textContent = libState.error || (term && !list.length ? "No game with that name." : "");
    for (const sc of shown) {
      const tile = button("", "lib-tile", () => openGameSheet(sc));
      tile.setAttribute("aria-label", sc.name);
      tile.append(coverBox(sc.appid, sc.name, sc.has_cover, sc.cover_v), el("span", "lib-name", sc.name));
      libGrid.appendChild(tile);
    }
    if (shown.length < list.length) {
      libMore.hidden = false;
      libMore.textContent = `Show all ${list.length} games`;
    }
  }

  libSearch.addEventListener("input", renderLibrary);
  libMore.addEventListener("click", () => {
    libState.showAll = true;
    renderLibrary();
  });

  function showToast(text) {
    hideUndoToast();
    const t = el("div", "toast");
    t.setAttribute("role", "status");
    t.appendChild(el("span", "toast-text", text));
    document.body.appendChild(t);
    undoToast.el = t;
    undoToast.timer = window.setTimeout(hideUndoToast, 6000);
  }

  function kindText(d) {
    if (d.kind === "linux" || (d.exe !== undefined && !d.compat_tool)) return "Linux game";
    const tool = d.compat_tool_name || d.compat_tool;
    return tool ? `Windows game · ${tool}` : "Windows game";
  }

  async function playGame(appid, msg) {
    setNote(msg, "Starting it on the PC…");
    try {
      await postJson(`/api/steam/shortcuts/${encodeURIComponent(appid)}/play`, {});
      setNote(msg, "Started: look at the TV.");
    } catch (e) {
      setNote(msg, e.status === 502 || e.status === 503 ? steamDownText(e) : e.message, true);
    }
  }

  function openGameSheet(sc) {
    const known = (libState.items || []).find((x) => x.appid === sc.appid);
    const g = known || { ...sc, has_cover: true, cover_v: Date.now() };
    openSheet(g.name || "Game", (body) => {
      const alive = sheetGuard();
      let name = g.name || "";
      const hero = el("div", "game-hero");
      const drawCover = (v) => hero.replaceChildren(coverBox(g.appid, name, g.has_cover || v, v || g.cover_v, "lib-cover-big"));
      drawCover(0);
      const kindLine = note(g.kind ? kindText(g) : "", "card-meta game-kind");
      const msg = note("");
      const play = button("Play", "btn-primary game-play", () => void playGame(g.appid, msg));
      const coverBtn = button("Change cover", "btn-secondary");
      const renameBtn = button("Rename", "btn-secondary");
      const row = el("div", "game-row");
      row.append(coverBtn, renameBtn);
      const extra = el("div", "dl-box");
      const adv = el("details", "st-advanced");
      adv.appendChild(el("summary", "", "Advanced"));
      adv.hidden = true;
      body.append(hero, kindLine, play, row, extra, adv, msg);

      coverBtn.addEventListener("click", async () => {
        extra.replaceChildren(note("Loading…"));
        const panel = await artworkOrHint(g.appid, name, () => {
          drawCover(Date.now());
          void loadLibrary(true);
        });
        if (alive()) extra.replaceChildren(panel);
      });
      renameBtn.addEventListener("click", () => {
        const input = textInput("Name in Steam");
        input.value = name;
        input.autocapitalize = "words";
        const save = button("Save name", "btn-primary", async () => {
          const next = input.value.trim();
          if (!next) return;
          save.disabled = true;
          try {
            const r = await postJson(`/api/steam/shortcuts/${encodeURIComponent(g.appid)}/rename`, { name: next });
            name = (r.shortcut && r.shortcut.name) || next;
            if (!alive()) return;
            sheetTitle.textContent = name;
            extra.replaceChildren();
            void loadLibrary(true);
          } catch (e) {
            save.disabled = false;
            setNote(msg, e.message, true);
          }
        });
        extra.replaceChildren(labelled("New name", input), save);
        input.focus();
      });

      void (async () => {
        let d;
        try {
          d = (await apiJson(`/api/steam/shortcuts/${encodeURIComponent(g.appid)}`)).shortcut;
        } catch (e) {
          if (alive()) setNote(msg, steamDownText(e), true);
          return;
        }
        if (!alive()) return;
        kindLine.textContent = kindText(d);
        if (d.compat_tool && !d.compat_tool_name) {
          compatTools()
            .then((t) => {
              const match = (t.tools || []).find((x) => x.name === d.compat_tool);
              if (alive() && match && match.display_name) {
                kindLine.textContent = kindText({ ...d, compat_tool_name: match.display_name });
              }
            })
            .catch(() => {});
        }
        if (d.prefix) {
          adv.appendChild(button("Open the game's Windows files (C: drive)", "btn-secondary", () => openInFiles(d.prefix.root, d.prefix.path)));
        }
        if (d.compat_tool && d.has_prefix) {
          adv.appendChild(button("Run a patch or redistributable…", "btn-secondary", () => openRunInPrefixPicker(d)));
        }
        adv.appendChild(button("Launch options…", "btn-secondary", () => openLaunchOptionsForGame(g.appid, name)));
        adv.appendChild(button("Remove from Steam", "btn-danger", () => openRemoveSheet({ ...d, name })));
        adv.hidden = false;
      })();
    });
  }

  function openRemoveSheet(d) {
    openSheet(`Remove ${d.name} from Steam?`, (body) => {
      const alive = sheetGuard();
      const del = checkRow("Also delete the game's Windows files (C: drive). Saves and settings kept there are lost.", false);
      del.lab.hidden = !d.has_prefix;
      const msg = note("");
      const go = button("Remove from Steam", "btn-danger", async () => {
        go.disabled = true;
        try {
          const r = await postJson(`/api/steam/shortcuts/${encodeURIComponent(d.appid)}/remove`, { delete_prefix: del.box.checked });
          void loadLibrary(true);
          if (!alive()) return;
          closeSheet();
          showToast(r.warning || `“${d.name}” is no longer in Steam.`);
        } catch (e) {
          go.disabled = false;
          setNote(msg, e.message, true);
        }
      });
      body.append(
        el("p", "card-meta", "Its Steam shortcut goes. The game's own files stay where they are: delete them in Files to get the space back."),
        del.lab,
        go,
        msg
      );
    });
  }

  fsDownloadBtn.addEventListener("click", () => openDownloadSheet());
  document.getElementById("home-add").addEventListener("click", openWizard);
  document.getElementById("home-link").addEventListener("click", () => void openDownloadFromHome());
  document.getElementById("home-jobs").addEventListener("click", openJobs);
  settingsBtn.addEventListener("click", openSettingsSheet);

  async function loadApps(force, checkUpdates) {
    if (appsState.loading && !checkUpdates) return appsState.loading;
    if (!force && !checkUpdates && appsState.loadedAt && Date.now() - appsState.loadedAt < 20000) {
      renderApps();
      return;
    }
    appsState.loading = (async () => {
      if (checkUpdates) appsState.checkingUpdates = true;
      renderApps();
      try {
        const fpUrl = checkUpdates ? "/api/flatpak/status?updates=1" : "/api/flatpak/status";
        const [appsRes, fpRes] = await Promise.all([apiJson("/api/apps/list"), apiJson(fpUrl)]);
        appsState.apps = appsRes;
        appsState.flatpak = fpRes;
        appsState.error = "";
        appsState.loadedAt = Date.now();
      } catch (e) {
        appsState.error = e.message;
      } finally {
        appsState.loading = null;
        appsState.checkingUpdates = false;
        if (libState.tab === "apps") renderApps();
      }
    })();
    return appsState.loading;
  }

  function renderApps() {
    if (libState.tab !== "apps") return;
    libApps.replaceChildren();
    if (!appsState.apps && !appsState.flatpak) {
      if (appsState.error) {
        libApps.append(note(appsState.error, "job-error"), button("Try again", "btn-ghost", () => void loadApps(true)));
      } else {
        libApps.appendChild(el("div", "fs-meta", "Loading your apps…"));
      }
      return;
    }
    if (appsState.error) libApps.appendChild(note(appsState.error, "job-error"));

    const fp = appsState.flatpak || {};
    const nv = fp.nvidia;
    if (nv && !nv.ok && nv.warning) {
      const warn = el("div", "apps-warn");
      warn.appendChild(el("div", "", nv.warning));
      if (nv.can_fix) {
        const fixBtn = button("Update NVIDIA runtime", "btn-primary", async () => {
          fixBtn.disabled = true;
          try {
            const data = await postJson("/api/flatpak/install", { nvidia_runtime: true });
            if (data.job) upsertJob(data.job);
            openJobs();
          } catch (e) {
            fixBtn.disabled = false;
            showToast(e.message);
          }
        });
        warn.appendChild(fixBtn);
      }
      libApps.appendChild(warn);
    }

    // 1. AppImages & Linux ports
    const appData = appsState.apps || { apps: [], external: [] };
    const appSec = el("div", "apps-sec");
    const appHead = el("div", "apps-sec-head");
    const checkAppBtn = button("Check updates", "btn-ghost", async () => {
      checkAppBtn.disabled = true;
      checkAppBtn.textContent = "Checking…";
      try {
        await postJson("/api/apps/check-updates", {});
        await loadApps(true);
      } catch (e) {
        showToast(e.message);
      } finally {
        checkAppBtn.disabled = false;
        checkAppBtn.textContent = "Check updates";
      }
    });
    appHead.append(el("div", "card-kicker", "AppImages & Linux ports"), checkAppBtn);
    appSec.appendChild(appHead);
    const appList = el("div", "apps-list");
    const managed = appData.apps || [];
    const external = appData.external || [];
    if (!managed.length && !external.length) {
      appList.appendChild(el("div", "fs-meta", "No AppImages or Linux ports yet."));
    }
    for (const app of managed) {
      const row = button("", "app-row", () => openTrackedAppSheet(app));
      const main = el("div", "app-row-main");
      const subBits = [app.kind === "port" ? "Linux port" : "AppImage"];
      if (app.current_tag) subBits.push(app.current_tag);
      if (app.update_status === "update" && app.latest_tag) subBits.push(`→ ${app.latest_tag}`);
      main.append(el("div", "app-row-title", app.name), el("div", "app-row-sub", subBits.join(" · ")));
      const badges = el("div", "app-badges");
      if (app.running) badges.appendChild(el("span", "app-pill app-pill-run", "Running"));
      if (app.update_status === "update") badges.appendChild(el("span", "app-pill app-pill-update", "Update"));
      row.append(main, badges);
      appList.appendChild(row);
    }
    for (const ext of external) {
      const row = button("", "app-row app-row-muted", () => openExternalAppSheet(ext));
      const main = el("div", "app-row-main");
      const sub = [
        ext.managed_by === "gearlever" ? "Gear Lever" : "External AppImage",
        ext.version || "",
        formatBytes(ext.size || 0),
      ]
        .filter(Boolean)
        .join(" · ");
      main.append(el("div", "app-row-title", ext.name), el("div", "app-row-sub", sub));
      row.append(main, el("span", "app-pill app-pill-muted", "Read-only"));
      appList.appendChild(row);
    }
    appSec.appendChild(appList);
    libApps.appendChild(appSec);

    // 2. Flatpaks
    const fpSec = el("div", "apps-sec");
    const fpHead = el("div", "apps-sec-head");
    const fpActions = el("div", "apps-sec-actions");
    if (fp.available) {
      const chkFp = button(appsState.checkingUpdates ? "Checking…" : "Check updates", "btn-ghost", () => void loadApps(true, true));
      chkFp.disabled = appsState.checkingUpdates;
      fpActions.appendChild(chkFp);
      const userUpdates = (fp.updates && fp.updates.user) || [];
      if (userUpdates.length) {
        const upAll = button(`Update all (${userUpdates.length})`, "btn-secondary", async () => {
          upAll.disabled = true;
          try {
            const data = await postJson("/api/flatpak/update", {});
            if (data.job) upsertJob(data.job);
            openJobs();
          } catch (e) {
            upAll.disabled = false;
            showToast(e.message);
          }
        });
        fpActions.appendChild(upAll);
      }
    }
    fpHead.append(el("div", "card-kicker", "Flatpaks"), fpActions);
    fpSec.appendChild(fpHead);

    if (!fp.available) {
      fpSec.appendChild(el("div", "fs-meta", fp.error || "Flatpak isn't installed on this PC."));
      libApps.appendChild(fpSec);
      return;
    }
    if (!fp.flathub_user) {
      const en = button("Enable Flathub for your user", "btn-secondary", async () => {
        en.disabled = true;
        try {
          await postJson("/api/flatpak/remotes/enable-flathub", {});
          await loadApps(true);
        } catch (e) {
          en.disabled = false;
          showToast(e.message);
        }
      });
      fpSec.appendChild(en);
    }

    const userApps = fp.apps || [];
    const updateIds = new Set(((fp.updates && fp.updates.user) || []).map((u) => u.app_id));
    const userList = el("div", "apps-list");
    if (!userApps.length) {
      userList.appendChild(el("div", "fs-meta", "No user Flatpaks installed."));
    }
    for (const a of userApps) {
      const row = button("", "app-row", () => openFlatpakSheet(a, false));
      const main = el("div", "app-row-main");
      main.append(
        el("div", "app-row-title", a.name || a.app_id),
        el("div", "app-row-sub", [a.app_id, a.version].filter(Boolean).join(" · "))
      );
      const badges = el("div", "app-badges");
      if (a.running) badges.appendChild(el("span", "app-pill app-pill-run", "Running"));
      if (updateIds.has(a.app_id)) badges.appendChild(el("span", "app-pill app-pill-update", "Update"));
      row.append(main, badges);
      userList.appendChild(row);
    }
    fpSec.appendChild(userList);

    const sysApps = fp.system_apps || [];
    if (sysApps.length) {
      const det = el("details", "apps-sys");
      det.appendChild(el("summary", "", `System apps (${sysApps.length}) — update in Desktop Mode`));
      const sysList = el("div", "apps-list");
      for (const a of sysApps) {
        const row = button("", "app-row app-row-muted", () => openFlatpakSheet(a, true));
        const main = el("div", "app-row-main");
        main.append(
          el("div", "app-row-title", a.name || a.app_id),
          el("div", "app-row-sub", [a.app_id, a.version].filter(Boolean).join(" · "))
        );
        row.append(main, el("span", "app-pill app-pill-muted", "System"));
        sysList.appendChild(row);
      }
      det.appendChild(sysList);
      fpSec.appendChild(det);
    }
    libApps.appendChild(fpSec);
  }

  function openTrackedAppSheet(app) {
    openSheet(app.name, (body) => {
      const alive = sheetGuard();
      const msg = note("");
      const where = app.loc ? `${rootLabel(app.loc.root)}${app.loc.path ? ` / ${app.loc.path}` : ""}` : app.path;
      const metaText = [app.kind === "port" ? "Linux port" : "AppImage", app.current_tag || "", where].filter(Boolean).join(" · ");
      const choicesBox = el("div", "dl-box");
      body.append(el("p", "card-meta", metaText), choicesBox);

      if (app.can_update) {
        const upLabel = app.update_status === "update" && app.latest_tag ? `Update to ${app.latest_tag}` : "Update";
        const upBtn = button(upLabel, "btn-primary", async () => {
          upBtn.disabled = true;
          setNote(msg, "Starting update…");
          try {
            const data = await postJson("/api/apps/update", { id: app.id });
            if (data.job) upsertJob(data.job);
            if (alive()) {
              closeSheet();
              openJobs();
            }
          } catch (e) {
            upBtn.disabled = false;
            if (e.data && Array.isArray(e.data.choices) && e.data.choices.length) {
              setNote(msg, "Pick the file to update with:");
              choicesBox.replaceChildren(
                ...e.data.choices.map((c) =>
                  button(c, "btn-secondary", async () => {
                    try {
                      const d = await postJson("/api/apps/update", { id: app.id, asset: c });
                      if (d.job) upsertJob(d.job);
                      if (alive()) {
                        closeSheet();
                        openJobs();
                      }
                    } catch (err) {
                      setNote(msg, err.message, true);
                    }
                  })
                )
              );
            } else {
              setNote(msg, e.message, true);
            }
          }
        });
        const chkBtn = button("Check updates", "btn-secondary", async () => {
          chkBtn.disabled = true;
          try {
            const r = await postJson("/api/apps/check-updates", { id: app.id });
            const item = (r.results || [])[0] || {};
            setNote(
              msg,
              item.status === "update"
                ? `Update available: ${item.latest_tag}`
                : item.status === "up_to_date"
                  ? "Already on the latest release."
                  : item.error || `Status: ${item.status || "unknown"}`
            );
            void loadApps(true);
          } catch (e) {
            setNote(msg, e.message, true);
          } finally {
            chkBtn.disabled = false;
          }
        });
        body.append(upBtn, chkBtn);
      }

      if (app.has_prev) {
        const rbBtn = button(`Roll back${app.prev_tag ? ` to ${app.prev_tag}` : ""}`, "btn-secondary", async () => {
          rbBtn.disabled = true;
          try {
            await postJson("/api/apps/rollback", { id: app.id });
            appsState.loadedAt = 0;
            void loadApps(true);
            if (alive()) {
              closeSheet();
              showToast(`Rolled back “${app.name}”.`);
            }
          } catch (e) {
            rbBtn.disabled = false;
            setNote(msg, e.message, true);
          }
        });
        body.appendChild(rbBtn);
      }

      if (app.steam_appid) {
        body.appendChild(button("Open in Games", "btn-secondary", () => openGameSheet({ appid: app.steam_appid, name: app.name })));
      } else if (app.loc) {
        body.appendChild(
          button("Add to Steam…", "btn-secondary", () =>
            openWizardAt(app.loc, { appId: app.id, moveAppimage: false, lockAppimagePath: true })
          )
        );
      }
      if (app.loc) {
        body.appendChild(button("Open folder", "btn-secondary", () => openInFiles(app.loc.root, parentPath(app.loc.path))));
      }
      body.appendChild(
        button("Remove", "btn-danger", () => openAppRemoveSheet(app))
      );
      body.appendChild(msg);
    });
  }

  function openAppRemoveSheet(app) {
    openSheet(`Remove ${app.name}?`, (body) => {
      const alive = sheetGuard();
      const delFiles = checkRow("Also move the app's files to the Trash", false);
      const delSteam = checkRow("Also remove its Steam shortcut", false);
      delSteam.lab.hidden = !app.steam_appid;
      const msg = note("");
      const go = button("Remove app", "btn-danger", async () => {
        go.disabled = true;
        try {
          const r = await postJson("/api/apps/remove", { id: app.id, delete_files: delFiles.box.checked });
          if (delSteam.box.checked && r.steam_appid) {
            try {
              await postJson(`/api/steam/shortcuts/${encodeURIComponent(r.steam_appid)}/remove`, { delete_prefix: false });
              void loadLibrary(true);
            } catch {}
          }
          appsState.loadedAt = 0;
          void loadApps(true);
          if (!alive()) return;
          closeSheet();
          const trashIds = (r.trashed || []).map((t) => t && t.trash_id).filter(Boolean);
          if (trashIds.length) {
            showUndoToast(`Removed “${app.name}” from Apps; files moved to the Trash`, trashIds);
          } else {
            showToast(`Removed “${app.name}” from Apps.`);
          }
        } catch (e) {
          go.disabled = false;
          setNote(msg, e.message, true);
        }
      });
      body.append(
        el("p", "card-meta", "Removes PocketScope's tracking for this app."),
        delFiles.lab,
        delSteam.lab,
        go,
        msg
      );
    });
  }

  function openExternalAppSheet(ext) {
    openSheet(ext.name, (body) => {
      const where = ext.loc ? `${rootLabel(ext.loc.root)}${ext.loc.path ? ` / ${ext.loc.path}` : ""}` : "";
      const noteText =
        ext.managed_by === "gearlever"
          ? "Managed by Gear Lever. PocketScope leaves it read-only unless you adopt it."
          : "External AppImage found in your AppImages folder.";
      body.append(el("p", "card-meta", [noteText, where].filter(Boolean).join(" · ")));
      if (ext.loc) {
        body.append(
          button("Adopt into PocketScope", "btn-primary", () => openAdoptSheet({ ...ext.loc, name: ext.name })),
          button("Add to Steam…", "btn-secondary", () => openWizardAt(ext.loc, { moveAppimage: false, lockAppimagePath: true })),
          button("Open folder", "btn-secondary", () => openInFiles(ext.loc.root, parentPath(ext.loc.path)))
        );
      }
    });
  }

  function openFlatpakSheet(app, isSystem) {
    openSheet(app.name || app.app_id, (body) => {
      const alive = sheetGuard();
      const msg = note("");
      const subBits = [app.app_id, app.version, isSystem ? "System Flatpak — update in Desktop Mode" : "User Flatpak"].filter(Boolean);
      body.append(el("p", "card-meta", subBits.join(" · ")));

      if (!isSystem) {
        const upBtn = button("Update", "btn-primary", async () => {
          upBtn.disabled = true;
          try {
            const data = await postJson("/api/flatpak/update", { app_id: app.app_id });
            if (data.job) upsertJob(data.job);
            if (alive()) {
              closeSheet();
              openJobs();
            }
          } catch (e) {
            upBtn.disabled = false;
            setNote(msg, e.message, true);
          }
        });
        body.appendChild(upBtn);
      }

      // Folder access
      const grantsCard = el("div", "card wiz-card");
      const grantsList = el("div", "apps-list");
      grantsCard.append(el("div", "card-kicker", "Folder access"), grantsList);
      const grantBtn = button("Grant folder access…", "btn-secondary", () => openGrantFolderSheet(app, () => void loadOverrides()));
      grantsCard.appendChild(grantBtn);
      body.appendChild(grantsCard);

      async function loadOverrides() {
        grantsList.replaceChildren(el("div", "fs-meta", "Loading folder permissions…"));
        try {
          const data = await apiJson(`/api/flatpak/overrides?${new URLSearchParams({ app_id: app.app_id }).toString()}`);
          if (!alive()) return;
          grantsList.replaceChildren();
          const grants = data.grants || [];
          if (!grants.length) {
            grantsList.appendChild(el("div", "fs-meta", "No extra folder grants."));
          }
          for (const g of grants) {
            const row = el("div", "grant-row");
            const lbl = `${g.path || g.entry}${g.mode === "ro" ? " (read-only)" : ""}${g.negated ? " (blocked)" : ""}`;
            row.appendChild(el("span", "grant-path", lbl));
            if (g.can_revoke) {
              const rev = button("Revoke", "btn-ghost", async () => {
                rev.disabled = true;
                try {
                  await postJson("/api/flatpak/overrides", { action: "revoke", app_id: app.app_id, entry: g.entry });
                  await loadOverrides();
                } catch (e) {
                  rev.disabled = false;
                  setNote(msg, e.message, true);
                }
              });
              row.appendChild(rev);
            }
            grantsList.appendChild(row);
          }
        } catch (e) {
          if (alive()) grantsList.replaceChildren(note(e.message, "job-error"));
        }
      }
      void loadOverrides();

      // Add to Steam
      const steamBtn = button("Add to Steam…", "btn-secondary", () => openFlatpakShortcutSheet(app));
      body.appendChild(steamBtn);

      if (!isSystem) {
        body.appendChild(button("Uninstall…", "btn-danger", () => openFlatpakUninstallSheet(app)));
      }
      body.appendChild(msg);
    });
  }

  function openGrantFolderSheet(app, onDone) {
    openSheet(`Grant folder to ${app.name || app.app_id}`, (body) => {
      const alive = sheetGuard();
      const msg = note("Loading folders…");
      const dest = { root: "", path: "" };
      const ro = checkRow("Read-only access", false);
      const pickerHolder = el("div", "dl-box");
      const destText = el("div", "fs-meta");
      const go = button("Grant access", "btn-primary");
      go.disabled = true;
      body.append(destText, pickerHolder, ro.lab, go, msg);

      function updateDest() {
        const blocked = !dest.root || (isHomeRoot(dest.root) && !dest.path);
        destText.textContent = blocked
          ? `${rootLabel(dest.root)} (pick a subfolder)`
          : `${rootLabel(dest.root)}${dest.path ? ` / ${dest.path}` : " (whole drive)"}`;
        go.disabled = blocked;
      }

      void (async () => {
        try {
          await ensureRoots();
          if (!alive()) return;
          dest.root = (fsState.roots[0] || {}).id || "";
          const picker = folderPicker(dest, updateDest);
          updateDest();
          pickerHolder.appendChild(picker.el);
          setNote(msg, "");
          void picker.show();
        } catch (e) {
          if (alive()) setNote(msg, e.message, true);
        }
      })();

      go.addEventListener("click", async () => {
        if (!dest.root || (isHomeRoot(dest.root) && !dest.path)) {
          return setNote(msg, "Pick a subfolder inside Home, or a drive.", true);
        }
        go.disabled = true;
        try {
          await postJson("/api/flatpak/overrides", {
            action: "grant",
            app_id: app.app_id,
            root: dest.root,
            path: dest.path,
            read_only: ro.box.checked,
          });
          if (!alive()) return;
          openFlatpakSheet(app, Boolean(app.read_only));
          if (onDone) onDone();
        } catch (e) {
          go.disabled = false;
          setNote(msg, e.message, true);
        }
      });
    });
  }

  function openFlatpakShortcutSheet(app) {
    openSheet(`Add ${app.name || app.app_id} to Steam`, (body) => {
      const alive = sheetGuard();
      const nameIn = textInput("Shortcut name");
      nameIn.value = app.name || app.app_id;
      const adv = el("details", "st-advanced");
      adv.appendChild(el("summary", "", "Advanced"));
      const ld = checkRow('Launch with LD_PRELOAD="" (fixes some native apps on NVIDIA; the Steam overlay then stays off)', false);
      adv.appendChild(ld.lab);
      const msg = note("");
      const go = button("Add to Steam", "btn-primary", async () => {
        go.disabled = true;
        setNote(msg, "Talking to Steam…");
        try {
          await postJson("/api/flatpak/shortcut", {
            app_id: app.app_id,
            name: nameIn.value.trim(),
            clear_ld_preload: ld.box.checked,
          });
          void loadLibrary(true);
          if (!alive()) return;
          closeSheet();
          showToast(`Added “${nameIn.value.trim() || app.name}” to Steam.`);
        } catch (e) {
          go.disabled = false;
          setNote(msg, e.status === 503 ? steamDownText(e) : e.message, true);
        }
      });
      body.append(labelled("Name in Steam", nameIn), adv, go, msg);
    });
  }

  function openFlatpakUninstallSheet(app) {
    openSheet(`Uninstall ${app.name || app.app_id}?`, (body) => {
      const alive = sheetGuard();
      const preview = note("Checking app data size…");
      const del = checkRow("Also move app data to the Trash", false);
      del.lab.hidden = true;
      const msg = note("");
      const go = button("Uninstall", "btn-danger", async () => {
        go.disabled = true;
        try {
          const data = await postJson("/api/flatpak/uninstall", {
            app_id: app.app_id,
            delete_data: del.box.checked,
          });
          if (data.job) upsertJob(data.job);
          if (alive()) {
            closeSheet();
            openJobs();
          }
        } catch (e) {
          go.disabled = false;
          setNote(msg, e.message, true);
        }
      });
      body.append(preview, del.lab, go, msg);
      void (async () => {
        try {
          const info = await postJson("/api/flatpak/uninstall", { app_id: app.app_id, dry_run: true });
          if (!alive()) return;
          if (info.running) {
            setNote(preview, "This app is currently running. Close it first.", true);
            go.disabled = true;
            return;
          }
          if (info.data_shared) {
            preview.textContent = "App data is shared with the system install, so it will be kept.";
          } else if (info.data_exists) {
            preview.textContent = `App data (${formatBytes(info.data_bytes || 0)}) is kept by default.`;
            del.lab.childNodes[1].textContent = ` Also move app data to the Trash (${formatBytes(info.data_bytes || 0)})`;
            del.lab.hidden = false;
          } else {
            preview.textContent = "This app has no local user data folder.";
          }
        } catch (e) {
          if (alive()) setNote(preview, e.message, true);
        }
      })();
    });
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
    const spinning = live.filter((f) => f.rpm > 0).length;
    card.sub.textContent = stalled ? "Stall detected" : spinning ? `${spinning} spinning` : "Stopped (idle)";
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
    if (!text) return false;
    showInError("");
    setTextBusy(true);
    inStatus.textContent = paste ? "Pasting…" : "Copying…";
    try {
      const res = await postInput("/api/input/clipboard", { text, paste });
      inStatus.textContent = `${res.pasted ? "Pasted" : "Copied to console"} (${res.method})`;
      return true;
    } catch (err) {
      inStatus.textContent = "";
      showInError(err.message);
      return false;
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

  // Launch Options composer + Steam direct editor -------------------------
  const inLoCard = document.getElementById("in-lo-card");
  const inLoStatus = document.getElementById("in-lo-status");
  const inLoModeBtns = Array.from(document.querySelectorAll("[data-lo-mode]"));
  const inLoGameRow = document.getElementById("in-lo-game-row");
  const inLoPickBtn = document.getElementById("in-lo-pick");
  const inLoPickName = document.getElementById("in-lo-pick-name");
  const inLoGameMeta = document.getElementById("in-lo-game-meta");
  const inLoInput = document.getElementById("in-lo-input");
  const inLoWarn = document.getElementById("in-lo-warn");
  const inLoWarnText = document.getElementById("in-lo-warn-text");
  const inLoFixBtn = document.getElementById("in-lo-fix");
  const inLoChips = document.getElementById("in-lo-chips");
  const inLoDllRow = document.getElementById("in-lo-dll-row");
  const inLoDllInput = document.getElementById("in-lo-dll-input");
  const inLoDllAdd = document.getElementById("in-lo-dll-add");
  const inLoSaveToggle = document.getElementById("in-lo-save-toggle");
  const inLoSaveRow = document.getElementById("in-lo-save-row");
  const inLoSaveLabel = document.getElementById("in-lo-save-label");
  const inLoSaveValue = document.getElementById("in-lo-save-value");
  const inLoSaveCancel = document.getElementById("in-lo-save-cancel");
  const inLoSaveBtn = document.getElementById("in-lo-save-btn");
  const inLoSaved = document.getElementById("in-lo-saved");
  const inLoSteamActions = document.getElementById("in-lo-steam-actions");
  const inLoApplySteam = document.getElementById("in-lo-apply-steam");
  const inLoClearSteam = document.getElementById("in-lo-clear-steam");
  const inLoTextActions = document.getElementById("in-lo-text-actions");
  const inLoInsertPaste = document.getElementById("in-lo-insert-paste");
  const inLoInsertText = document.getElementById("in-lo-insert-text");
  const inLoClearText = document.getElementById("in-lo-clear-text");

  const LO_ENV_RE = /^[A-Za-z_][A-Za-z0-9_]*=/;
  const LO_DLL_SAFE_RE = /^[A-Za-z0-9_.-]+(?:=[nb,]+)?$/;

  function tokenizeLaunchOptions(str) {
    const out = [];
    let cur = "";
    let quote = "";
    let inTok = false;
    const s = String(str || "");
    for (let i = 0; i < s.length; i += 1) {
      const ch = s[i];
      if (quote) {
        cur += ch;
        if (ch === "\\" && quote === '"' && i + 1 < s.length) {
          i += 1;
          cur += s[i];
        } else if (ch === quote) {
          quote = "";
        }
      } else if (ch === '"' || ch === "'") {
        quote = ch;
        cur += ch;
        inTok = true;
      } else if (/\s/.test(ch)) {
        if (inTok) {
          out.push(cur);
          cur = "";
          inTok = false;
        }
      } else {
        cur += ch;
        inTok = true;
      }
    }
    if (inTok) out.push(cur);
    return out;
  }

  function stripOuterQuotes(v) {
    if (v.length >= 2 && ((v.startsWith('"') && v.endsWith('"')) || (v.startsWith("'") && v.endsWith("'")))) {
      const inner = v.slice(1, -1);
      return v.startsWith('"') ? inner.replace(/\\"/g, '"') : inner;
    }
    return v;
  }

  function splitEnvToken(tok) {
    const eq = tok.indexOf("=");
    if (eq <= 0) return null;
    const key = tok.slice(0, eq);
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) return null;
    return { key, rawVal: stripOuterQuotes(tok.slice(eq + 1)) };
  }

  function formatEnvToken(key, rawVal) {
    if (rawVal === "") return `${key}=""`;
    if (key === "WINEDLLOVERRIDES" || /[\s;"'$\\`]/.test(rawVal)) {
      return `${key}="${rawVal.replace(/"/g, '\\"')}"`;
    }
    return `${key}=${rawVal}`;
  }

  function parseLaunchOptions(str) {
    const tokens = tokenizeLaunchOptions(str);
    const idx = tokens.indexOf("%command%");
    const envs = [];
    const wrappers = [];
    let after = [];
    if (idx === -1) {
      after = tokens;
    } else {
      for (const tok of tokens.slice(0, idx)) {
        if (LO_ENV_RE.test(tok)) envs.push(tok);
        else wrappers.push(tok);
      }
      after = tokens.slice(idx + 1);
    }
    return { envs, wrappers, after, bareLeading: idx === 0 };
  }

  function buildLaunchOptions(parsed) {
    const envs = parsed.envs || [];
    const wrappers = parsed.wrappers || [];
    const after = parsed.after || [];
    if (envs.length || wrappers.length) {
      return [...envs, ...wrappers, "%command%", ...after].join(" ");
    }
    return after.join(" ");
  }

  function getDllOverrides(parsed) {
    const idx = parsed.envs.findIndex((t) => t.startsWith("WINEDLLOVERRIDES="));
    if (idx === -1) return [];
    const kv = splitEnvToken(parsed.envs[idx]);
    if (!kv || !kv.rawVal) return [];
    return kv.rawVal.split(";").map((x) => x.trim()).filter(Boolean);
  }

  function setDllOverrides(parsed, entries) {
    const envs = parsed.envs.filter((t) => !t.startsWith("WINEDLLOVERRIDES="));
    const clean = [];
    const seen = new Set();
    for (const e of entries) {
      const k = e.toLowerCase();
      if (!e || seen.has(k)) continue;
      seen.add(k);
      clean.push(e);
    }
    if (clean.length) envs.push(formatEnvToken("WINEDLLOVERRIDES", clean.join(";")));
    return { ...parsed, envs };
  }

  function toggleDllOverride(str, entry) {
    const p = parseLaunchOptions(str);
    const entries = getDllOverrides(p);
    const target = entry.toLowerCase();
    const has = entries.some((x) => x.toLowerCase() === target);
    const next = has ? entries.filter((x) => x.toLowerCase() !== target) : [...entries, entry];
    return buildLaunchOptions(setDllOverrides(p, next));
  }

  function hasEnvOption(parsed, key, val) {
    const tok = parsed.envs.find((t) => t.startsWith(`${key}=`));
    if (!tok) return false;
    const kv = splitEnvToken(tok);
    return Boolean(kv && kv.rawVal === val);
  }

  function toggleEnvOption(str, key, val) {
    const p = parseLaunchOptions(str);
    const active = hasEnvOption(p, key, val);
    const envs = p.envs.filter((t) => !t.startsWith(`${key}=`));
    if (!active) envs.push(formatEnvToken(key, val));
    return buildLaunchOptions({ ...p, envs });
  }

  function toggleWrapperOption(str, wrapper) {
    const p = parseLaunchOptions(str);
    const has = p.wrappers.includes(wrapper);
    const wrappers = has ? p.wrappers.filter((w) => w !== wrapper) : [...p.wrappers, wrapper];
    return buildLaunchOptions({ ...p, wrappers });
  }

  function mergeLaunchOptions(currentStr, presetStr) {
    if (!currentStr.trim()) return presetStr.trim();
    const cur = parseLaunchOptions(currentStr);
    const pre = parseLaunchOptions(presetStr);
    let next = {
      envs: [...cur.envs],
      wrappers: [...cur.wrappers],
      after: [...cur.after],
    };
    for (const tok of pre.envs) {
      const kv = splitEnvToken(tok);
      if (!kv) continue;
      if (kv.key === "WINEDLLOVERRIDES") {
        const merged = [...getDllOverrides(next), ...kv.rawVal.split(";").map((x) => x.trim()).filter(Boolean)];
        next = setDllOverrides(next, merged);
      } else {
        next.envs = next.envs.filter((t) => !t.startsWith(`${kv.key}=`));
        next.envs.push(tok);
      }
    }
    for (const w of pre.wrappers) {
      if (!next.wrappers.includes(w)) next.wrappers.push(w);
    }
    for (const a of pre.after) {
      if (!next.after.includes(a)) next.after.push(a);
    }
    return buildLaunchOptions(next);
  }

  function fixBareCommand(str) {
    const t = String(str || "").trim();
    if (t === "%command%") return "";
    return t.replace(/^%command%\s+/, "");
  }

  const LO_CHIPS = [
    { id: "bepinex-proton", label: "BepInEx (Proton)", kind: "dll", value: "winhttp=n,b" },
    { id: "bepinex-linux", label: "BepInEx (Linux)", kind: "wrapper", value: "./run_bepinex.sh" },
    { id: "ld-preload", label: 'LD_PRELOAD=""', kind: "env", key: "LD_PRELOAD", value: "" },
    { id: "mangohud", label: "MangoHud", kind: "wrapper", value: "mangohud" },
    { id: "gamemode", label: "GameMode", kind: "wrapper", value: "gamemoderun" },
    { id: "dxvk-hdr", label: "HDR (DXVK)", kind: "env", key: "DXVK_HDR", value: "1" },
    { id: "nvapi", label: "NVAPI", kind: "env", key: "PROTON_ENABLE_NVAPI", value: "1" },
    { id: "proton-log", label: "Proton Log", kind: "env", key: "PROTON_LOG", value: "1" },
  ];

  const loState = {
    mode: "steam",
    selectedApp: null,
    presets: [],
    presetsLoaded: false,
    busy: false,
  };

  function isBareLeadingCommand(str) {
    const t = String(str || "").trim();
    return t === "%command%" || /^%command%\s/.test(t);
  }

  function loAppKindLabel(app) {
    if (!app) return "";
    const parts = [];
    if (app.is_proton) parts.push(app.compat_tool_name || "Proton");
    else parts.push("Native Linux");
    parts.push(app.is_shortcut ? "Non-Steam" : "Steam game");
    if (app.running) parts.push("Running");
    return parts.join(" · ");
  }

  function renderLaunchChips() {
    const parsed = parseLaunchOptions(inLoInput.value);
    const dlls = getDllOverrides(parsed).map((x) => x.toLowerCase());
    inLoChips.replaceChildren();
    for (const c of LO_CHIPS) {
      let active = false;
      if (c.kind === "dll") active = dlls.includes(c.value.toLowerCase());
      else if (c.kind === "env") active = hasEnvOption(parsed, c.key, c.value);
      else if (c.kind === "wrapper") active = parsed.wrappers.includes(c.value);
      const b = button(c.label, "lo-chip", () => {
        if (c.kind === "dll") inLoInput.value = toggleDllOverride(inLoInput.value, c.value);
        else if (c.kind === "env") inLoInput.value = toggleEnvOption(inLoInput.value, c.key, c.value);
        else if (c.kind === "wrapper") inLoInput.value = toggleWrapperOption(inLoInput.value, c.value);
        syncLaunchOptionsUi();
      });
      b.dataset.loChip = c.id;
      b.setAttribute("aria-pressed", active ? "true" : "false");
      if (active) b.classList.add("active");
      inLoChips.appendChild(b);
    }
    const dllBtn = button("+ DLL", "lo-chip", () => {
      inLoDllRow.hidden = !inLoDllRow.hidden;
      dllBtn.setAttribute("aria-pressed", inLoDllRow.hidden ? "false" : "true");
      if (!inLoDllRow.hidden) inLoDllInput.focus();
    });
    dllBtn.dataset.loChip = "add-dll";
    dllBtn.setAttribute("aria-pressed", inLoDllRow.hidden ? "false" : "true");
    inLoChips.appendChild(dllBtn);
  }

  function renderSavedPresets() {
    inLoSaved.replaceChildren();
    for (const p of loState.presets) {
      const pill = el("div", "lo-saved-pill");
      const apply = el("button", "lo-saved-apply", p.label);
      apply.type = "button";
      apply.title = p.value;
      apply.addEventListener("click", () => {
        inLoInput.value = mergeLaunchOptions(inLoInput.value, p.value);
        syncLaunchOptionsUi();
      });
      const del = el("button", "lo-saved-del", "×");
      del.type = "button";
      del.setAttribute("aria-label", `Delete preset ${p.label}`);
      let armedTimer = null;
      del.addEventListener("click", async () => {
        if (!armedTimer) {
          del.textContent = "Remove?";
          del.classList.add("armed");
          armedTimer = window.setTimeout(() => {
            armedTimer = null;
            del.textContent = "×";
            del.classList.remove("armed");
          }, 2500);
          return;
        }
        window.clearTimeout(armedTimer);
        armedTimer = null;
        del.disabled = true;
        try {
          const res = await apiJson(`/api/launch-options/presets/${encodeURIComponent(p.id)}`, { method: "DELETE" });
          loState.presets = res.presets || [];
          renderSavedPresets();
        } catch (err) {
          showInError(err.message);
          del.disabled = false;
        }
      });
      pill.append(apply, del);
      inLoSaved.appendChild(pill);
    }
  }

  function syncLaunchOptionsUi() {
    const val = inLoInput.value;
    const bare = isBareLeadingCommand(val);
    const parsed = parseLaunchOptions(val);
    const protonLd =
      loState.mode === "steam" &&
      loState.selectedApp &&
      loState.selectedApp.is_proton &&
      hasEnvOption(parsed, "LD_PRELOAD", "");

    if (bare) {
      inLoWarn.hidden = false;
      inLoWarn.className = "lo-warn lo-warn-err";
      inLoWarnText.textContent = "Steam drops a leading %command% and treats flags as a command. Remove %command% when passing only game flags.";
      inLoFixBtn.hidden = false;
    } else if (protonLd) {
      inLoWarn.hidden = false;
      inLoWarn.className = "lo-warn";
      inLoWarnText.textContent = 'Tip: LD_PRELOAD="" is usually only needed for native Linux games, not Proton.';
      inLoFixBtn.hidden = true;
    } else {
      inLoWarn.hidden = true;
      inLoWarnText.textContent = "";
      inLoFixBtn.hidden = true;
    }

    inLoApplySteam.disabled = loState.busy || !loState.selectedApp || bare;
    inLoInsertPaste.disabled = loState.busy || bare || !val.trim();
    inLoInsertText.disabled = loState.busy || bare || !val.trim();
    renderLaunchChips();
  }

  function setLaunchMode(mode) {
    loState.mode = mode === "text" ? "text" : "steam";
    for (const btn of inLoModeBtns) {
      const on = btn.dataset.loMode === loState.mode;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    }
    inLoGameRow.hidden = loState.mode !== "steam";
    inLoSteamActions.hidden = loState.mode !== "steam";
    inLoTextActions.hidden = loState.mode !== "text";
    syncLaunchOptionsUi();
  }

  for (const btn of inLoModeBtns) {
    btn.addEventListener("click", () => setLaunchMode(btn.dataset.loMode));
  }

  inLoInput.addEventListener("input", () => {
    inLoStatus.textContent = "";
    syncLaunchOptionsUi();
  });

  inLoFixBtn.addEventListener("click", () => {
    inLoInput.value = fixBareCommand(inLoInput.value);
    syncLaunchOptionsUi();
  });

  function addCustomDll() {
    const raw = inLoDllInput.value.trim();
    if (!raw) return;
    if (!LO_DLL_SAFE_RE.test(raw)) {
      showInError("DLL name may only contain letters, numbers, dots, dashes, underscores, or =n,b");
      return;
    }
    showInError("");
    const entry = raw.includes("=") ? raw : `${raw}=n,b`;
    const parsed = parseLaunchOptions(inLoInput.value);
    const existing = getDllOverrides(parsed);
    const stem = entry.split("=")[0].toLowerCase();
    const filtered = existing.filter((x) => x.split("=")[0].toLowerCase() !== stem);
    filtered.push(entry);
    inLoInput.value = buildLaunchOptions(setDllOverrides(parsed, filtered));
    inLoDllInput.value = "";
    inLoDllRow.hidden = true;
    syncLaunchOptionsUi();
  }

  inLoDllAdd.addEventListener("click", addCustomDll);
  inLoDllInput.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      addCustomDll();
    }
  });

  inLoSaveToggle.addEventListener("click", () => {
    const opening = inLoSaveRow.hidden;
    inLoSaveRow.hidden = !opening;
    if (opening) {
      const cur = inLoInput.value.trim();
      if (!inLoSaveValue.value.trim() && cur && !isBareLeadingCommand(cur)) {
        inLoSaveValue.value = cur;
      }
      inLoSaveLabel.focus();
    }
  });

  inLoSaveCancel.addEventListener("click", () => {
    inLoSaveRow.hidden = true;
    inLoSaveLabel.value = "";
    inLoSaveValue.value = "";
    showInError("");
  });

  async function saveCurrentPreset() {
    const label = inLoSaveLabel.value.trim();
    const value = inLoSaveValue.value.trim();
    if (!label) {
      showInError("Enter a name for the preset");
      inLoSaveLabel.focus();
      return;
    }
    if (!value) {
      showInError("Enter launch options for the preset");
      inLoSaveValue.focus();
      return;
    }
    if (isBareLeadingCommand(value)) {
      showInError("Launch options cannot start with %command%");
      inLoSaveValue.focus();
      return;
    }
    showInError("");
    inLoSaveBtn.disabled = true;
    try {
      const res = await postJson("/api/launch-options/presets", { label, value });
      loState.presets = res.presets || [];
      inLoSaveLabel.value = "";
      inLoSaveValue.value = "";
      inLoSaveRow.hidden = true;
      renderSavedPresets();
      inLoStatus.textContent = "Preset added";
    } catch (err) {
      showInError(err.message);
    } finally {
      inLoSaveBtn.disabled = false;
    }
  }

  inLoSaveBtn.addEventListener("click", () => void saveCurrentPreset());
  for (const field of [inLoSaveLabel, inLoSaveValue]) {
    field.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        void saveCurrentPreset();
      }
    });
  }

  async function loadLaunchPresets(force = false) {
    if (loState.presetsLoaded && !force) return;
    try {
      const res = await apiJson("/api/launch-options/presets");
      loState.presets = res.presets || [];
      loState.presetsLoaded = true;
      renderSavedPresets();
    } catch {
      // Non-fatal if server doesn't have presets yet.
    }
  }

  let loLoadSeq = 0;

  async function selectLaunchGame(appid, fallbackName = "") {
    const seq = ++loLoadSeq;
    showInError("");
    inLoStatus.textContent = "Loading…";
    // Forget the previous game first: if this load fails, "Save to Steam"
    // must not write to the old game while the label shows the new one.
    loState.selectedApp = null;
    inLoGameMeta.hidden = true;
    inLoPickName.textContent = fallbackName || "Choose a game…";
    syncLaunchOptionsUi();
    try {
      const res = await apiJson(`/api/steam/apps/${encodeURIComponent(appid)}/launch-options`);
      if (seq !== loLoadSeq) return; // a newer pick won
      const app = res.app;
      loState.selectedApp = app;
      inLoPickName.textContent = app.name || fallbackName || `App ${appid}`;
      inLoGameMeta.textContent = loAppKindLabel(app);
      inLoGameMeta.hidden = false;
      inLoInput.value = app.launch_options || "";
      inLoStatus.textContent = app.running ? "Game is running (takes effect next launch)" : "Loaded";
    } catch (err) {
      if (seq !== loLoadSeq) return;
      inLoStatus.textContent = "";
      inLoPickName.textContent = "Choose a game…";
      showInError(steamDownText(err));
    }
    syncLaunchOptionsUi();
  }

  function openLaunchGamePicker() {
    openSheet("Pick a Steam game", (body) => {
      const alive = sheetGuard();
      const search = textInput("Search installed games…", "search");
      const status = note("Loading games from Steam…");
      const list = el("div", "dl-picker-list lo-picker-list");
      let apps = [];

      const draw = () => {
        const q = search.value.trim().toLowerCase();
        const filtered = q ? apps.filter((a) => (a.name || "").toLowerCase().includes(q)) : apps;
        list.replaceChildren();
        if (!filtered.length) {
          list.appendChild(note(q ? "No matching installed games." : "No installed Steam games or shortcuts found."));
          return;
        }
        for (const a of filtered) {
          const row = el("button", "app-row");
          row.type = "button";
          const main = el("div", "app-row-main");
          main.appendChild(el("div", "app-row-title", a.name || `App ${a.appid}`));
          main.appendChild(el("div", "app-row-sub", a.is_shortcut ? "Non-Steam shortcut" : "Steam game"));
          row.appendChild(main);
          if (loState.selectedApp && loState.selectedApp.appid === a.appid) {
            row.appendChild(el("span", "app-pill app-pill-update", "Selected"));
          }
          row.addEventListener("click", () => {
            closeSheet();
            void selectLaunchGame(a.appid, a.name || "");
          });
          list.appendChild(row);
        }
      };

      search.addEventListener("input", draw);
      body.append(search, status, list);

      void (async () => {
        try {
          const res = await apiJson("/api/steam/apps");
          if (!alive()) return;
          apps = res.apps || [];
          status.textContent = `${apps.length} installed`;
          draw();
          search.focus();
        } catch (err) {
          if (!alive()) return;
          setNote(status, steamDownText(err), true);
        }
      })();
    });
  }

  inLoPickBtn.addEventListener("click", openLaunchGamePicker);

  inLoApplySteam.addEventListener("click", async () => {
    if (!loState.selectedApp) return;
    showInError("");
    loState.busy = true;
    inLoStatus.textContent = "Saving…";
    syncLaunchOptionsUi();
    try {
      const res = await postJson(
        `/api/steam/apps/${encodeURIComponent(loState.selectedApp.appid)}/launch-options`,
        { launch_options: inLoInput.value }
      );
      if (res.app) {
        loState.selectedApp = res.app;
        inLoInput.value = res.app.launch_options || "";
        inLoGameMeta.textContent = loAppKindLabel(res.app);
      }
      inLoStatus.textContent = res.app && res.app.running ? "Saved (takes effect next launch)" : "Saved to Steam";
    } catch (err) {
      inLoStatus.textContent = "";
      showInError(steamDownText(err));
    } finally {
      loState.busy = false;
      syncLaunchOptionsUi();
    }
  });

  inLoClearSteam.addEventListener("click", () => {
    inLoInput.value = "";
    inLoStatus.textContent = loState.selectedApp ? "Cleared — tap Save to Steam to apply" : "";
    syncLaunchOptionsUi();
  });

  inLoClearText.addEventListener("click", () => {
    inLoInput.value = "";
    inLoStatus.textContent = "";
    syncLaunchOptionsUi();
  });

  inLoInsertText.addEventListener("click", () => {
    const val = inLoInput.value.trim();
    if (!val || isBareLeadingCommand(val)) return;
    inText.value = val;
    inLoStatus.textContent = "Placed in Text box";
    inText.focus();
    inText.scrollIntoView({ behavior: "smooth", block: "center" });
  });

  inLoInsertPaste.addEventListener("click", async () => {
    const val = inLoInput.value.trim();
    if (!val || isBareLeadingCommand(val)) return;
    inText.value = val;
    const ok = await sendClipboard(true);
    inLoStatus.textContent = ok ? "Pasted" : "";
  });

  function openLaunchOptionsForGame(appid, name = "") {
    closeSheet();
    if (jobsState.open) closeJobs();
    selectTab("input");
    setLaunchMode("steam");
    void loadLaunchPresets(false);
    void selectLaunchGame(appid, name);
    inLoCard.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  syncLaunchOptionsUi();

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
    if (name === "home") void loadLibrary(false);
    updateMonitorSubscription();
    if (name === "input") {
      if (!inStatusLoaded) void loadInputStatus();
      void loadLaunchPresets(false);
    }
  }

  for (const btn of tabs) {
    btn.addEventListener("click", () => selectTab(btn.dataset.tab));
  }

  let pingSentAt = 0;
  function measureLatency() {
    if (ws && ws.readyState === WebSocket.OPEN) {
      pingSentAt = performance.now();
      sendWs({ type: "ping" });
    }
  }

  // Home footer: "Connected · <host> · v<version> · <latency> ms"; tap →
  // a sheet with port, clients and Refresh (the old power button's job).
  const conn = { state: "wait", host: "", version: "", port: null, clients: null, latency: null, note: "" };
  function renderFoot() {
    const bits =
      conn.state === "ok"
        ? ["Connected", conn.host, conn.version ? `v${conn.version}` : "", conn.latency ? `${conn.latency} ms` : ""]
        : conn.state === "err"
          ? [conn.note || "Can't reach the PC", conn.host]
          : [conn.note || "Reconnecting…", conn.host];
    homeFoot.textContent = bits.filter(Boolean).join(" · ");
    homeFoot.className = `home-foot home-foot-${conn.state}`;
  }

  function refreshConnection() {
    void loadStatus();
    void loadUpdateBadge();
    if (ws && ws.readyState === WebSocket.OPEN) measureLatency();
    else connectWs();
  }

  function openConnectionSheet() {
    openSheet("Connection", (body) => {
      const alive = sheetGuard();
      const info = el("div", "conn-grid");
      const draw = () => {
        info.replaceChildren();
        for (const [k, v] of [
          ["PC", conn.host || "—"],
          ["Version", conn.version ? `v${conn.version}` : "—"],
          ["Port", conn.port ?? "—"],
          ["Phones connected", conn.clients ?? "—"],
          ["Latency", conn.latency ? `${conn.latency} ms` : "—"],
        ]) {
          info.append(el("span", "conn-k", k), el("span", "conn-v", String(v)));
        }
      };
      draw();
      const msg = note(homeFoot.textContent);
      const refresh = button("Refresh", "btn-primary", async () => {
        refresh.disabled = true;
        refreshConnection();
        await loadStatus();
        window.setTimeout(() => {
          if (!alive()) return;
          draw();
          setNote(msg, homeFoot.textContent);
          refresh.disabled = false;
        }, 400);
      });
      body.append(info, msg, refresh);
    });
  }
  homeFoot.addEventListener("click", openConnectionSheet);

  async function loadStatus() {
    try {
      const res = await fetch("/api/status", { cache: "no-store" });
      if (res.status === 401) {
        location.reload();
        return;
      }
      const data = await res.json();
      conn.host = data.hostname || "PC";
      conn.version = data.version || "";
      conn.port = data.port ?? null;
      conn.clients = data.clients ?? null;
      hostLabel.textContent = conn.host;
      if (conn.state === "err") conn.state = "wait";
      if (ws && ws.readyState === WebSocket.OPEN) conn.state = "ok";
    } catch {
      conn.state = "err";
      conn.note = "Can't reach the PC: check the Wi-Fi";
    }
    renderFoot();
  }

  function connectWs() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    setPill("wait", "Connecting");
    ws = new WebSocket(`${proto}//${location.host}/ws`);
    ws.addEventListener("open", () => {
      reconnectMs = 1000;
      setPill("ok", "Live");
      conn.state = "ok";
      conn.note = "";
      renderFoot();
      monState.subscribed = false;
      updateMonitorSubscription();
      void loadStatus();
      void loadUpdateBadge();
      void loadJobs();
      measureLatency();
    });
    ws.addEventListener("message", (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "pong") {
          if (pingSentAt > 0) {
            const ms = Math.max(1, Math.round(performance.now() - pingSentAt));
            conn.latency = ms;
            renderFoot();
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

      if (pad.holding) setHold(false); // the server releases held buttons on disconnect
      if (monState.subscribed) {
        monState.subscribed = false;
        setMonPill("wait", "Reconnecting");
      }
      conn.latency = null;
      if (ev.code === 4001) {
        setPill("err", "Unpaired");
        conn.state = "err";
        conn.note = "Session rotated: scan the new QR code in Decky's Quick Access Menu";
        renderFoot();
        return;
      }
      setPill("wait", "Reconnecting");
      if (conn.state !== "err") {
        conn.state = "wait";
        conn.note = "";
      }
      renderFoot();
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

  async function loadUpdateBadge() {
    try {
      const res = await fetch("/api/update", { cache: "no-store" });
      if (!res.ok) return;
      const u = await res.json();
      settingsBtn.classList.toggle("has-update", Boolean(u && u.has_update));
    } catch {
      // Best effort
    }
  }

  void loadStatus();
  void loadUpdateBadge();
  void loadJobs(); // the "Needs you" banner shows right after a reload
  void loadLibrary(false);
  connectWs();
})();
