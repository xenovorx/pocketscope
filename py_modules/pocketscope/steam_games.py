"""Non-Steam games: live Steam shortcuts, Proton, Windows installers, prefixes.

Everything goes through Steam's own UI (``SharedJSContext`` over CEF, see
``steam_cef.py``), never through ``shortcuts.vdf``, so the library updates at
once and Steam writes its files itself. Live findings this relies on
(Steam client of 2026-12, Phase 7.0):

* ``SteamClient.Apps.AddShortcut(name, exe, startDir, launchOptions)``
  resolves to the new appid but names the shortcut after the exe, so
  ``SetShortcutName`` follows. Steam quotes the exe itself.
* ``SpecifyCompatTool(appid, "")`` selects the *global default* tool, and
  ``ClearProton()`` never settles: a Linux shortcut simply never gets a tool.
* Changing or clearing a shortcut's tool makes Steam delete
  ``compatdata/<appid>`` ("uninstalled, deleting compatibility data"), so an
  installed prefix is kept by never touching the tool again: the installer
  flow only repoints exe / start dir / name.
* The compat tool list comes from Steam's ``CompatManager.GetCompatTools``
  service, reached through the React hook its webpack module exports.
* Artwork: ``SetCustomArtworkForApp(appid, base64, ext, type)`` with type
  0 portrait (``<id>p``), 1 hero, 2 logo, 3 wide (``<id>``); the icon is a
  file path for ``SetShortcutIcon``.
* A running game is Steam's ``reaper SteamLaunch AppId=<id>`` process.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import json
import logging
import math
import os
import re
import shlex
import shutil
import stat
import time
from collections import deque
from pathlib import Path
from typing import Any

from .downloads import game_running
from .files import FileError, FileManager
from .jobs import ACTIVE_STATUSES, JobContext, JobManager
from .launch_options import validate_launch_options
from .steam_cef import SteamCef, SteamError

SHORTCUT_APP_TYPE = 1073741824
STEAMID64_BASE = 76561197960265728
ART_TYPES = {"capsule": 0, "hero": 1, "logo": 2, "wide": 3}
ART_KINDS = (*ART_TYPES, "icon")
MAX_NAME = 128
SCAN_MAX_DEPTH = 5
SCAN_MAX_ENTRIES = 20000
SCAN_LIMIT = 25

WINDOWS_EXTS = {".exe"}
LINUX_EXTS = {".appimage", ".sh", ".x86_64", ".x86"}

_SKIP_STEM_RE = re.compile(
    r"^(unins\d*|uninstall.*|vc_?redist.*|vcredist.*|dxsetup|dxwebsetup|dotnet.*|ndp\d.*|oalinst|physx.*"
    r"|ue\d?prereqsetup.*|.*crash_?handler.*|.*crashreport.*|.*crashpad.*|dgvoodoocpl|easyanticheat.*setup.*"
    r"|eac_?launcher.*|notification_helper|dxdiag|winecfg|regedit|explorer|wineconsole|iexplore|wmplayer"
    r"|cleanup|.*[_-]debug|steam|steamerrorreporter.*|steamservice|gameoverlayui.*)$",
    re.I,
)
# Folder names never searched for a game's executable (redistributables,
# engine tools, and the parts of a Proton prefix that Wine itself creates).
_SKIP_DIRS = {
    "_commonredist",
    "commonredist",
    "_redist",
    "redist",
    "redistributables",
    "directx",
    "dotnetfx",
    "vcredist",
    "__installer",
    "prereqs",
    "prerequisites",
    "engine",
    "windows",
    "internet explorer",
    "windows media player",
    "windows nt",
    "windowspowershell",
    "temp",
    "steam",
    "__macosx",
}
_INSTALLER_RE = re.compile(r"(^(setup|install)|[\s_.\-](setup|installer|install)([\s_.\-\d(]|$)|(setup|installer)$)", re.I)
_GENERIC_DIRS = {"bin", "bin64", "bin32", "binaries", "win64", "win32", "x64", "x86", "game", "games", "linux", "windows"}
# Folders that hold loose files of every kind: a lone executable there is named
# after itself, not after the folder (``~/7z2606-x64.exe`` is not "xenovorx").
_LOOSE_DIRS = {"downloads", "download", "desktop", "documents", "tmp", "temp"}
_ARCH_RE = re.compile(r"(?i)\b(x64|x86|x86 64|amd64|arm64|win64|win32|64 ?bit|32 ?bit)\b")


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def is_installer_name(name: str) -> bool:
    stem = Path(name).stem
    return bool(_INSTALLER_RE.search(stem))


def app_running(appid: int, proc_dir: str = "/proc") -> bool:
    """True while Steam's ``reaper SteamLaunch AppId=<appid>`` process exists."""
    want = f"AppId={int(appid)}".encode()
    try:
        pids = [p for p in os.listdir(proc_dir) if p.isdigit()]
    except OSError:
        return False
    for pid in pids:
        try:
            with open(f"{proc_dir}/{pid}/cmdline", "rb") as fh:
                raw = fh.read(4096)
        except OSError:
            continue
        if b"SteamLaunch" not in raw:
            continue
        args = raw.split(b"\x00")
        if os.path.basename(args[0]) == b"reaper" and want in args:
            return True
    return False


# Separator-aware edges: ``_`` is a word character, so ``\b`` never matches
# inside ``_1.32_`` or ``_v1.2_``.
_L = r"(?<![^\s._\-(\[,+])"
_R = r"(?![^\s._\-)\],+])"
_VERSION_RE = re.compile(
    _L + r"(?:v(?:rc|beta|alpha|b|r)?\d+(?:\.\d+)*[a-z]?|\d+(?:\.\d+)+[a-z]?)" + _R, re.I
)
_BUILD_RE = re.compile(_L + r"build[\s._\-]*\d+" + _R, re.I)
_SIZE_RE = re.compile(r"\d+(?:[.,]\d+)?\s*(?:[kmgt]i?b)\b", re.I)
_LANGS = (
    "en|eng|de|ger|fr|fre|es|spa|it|ita|ru|rus|jp|ja|jpn|pl|pol|pt|br|cn|zh|chs|cht|ko|kr|kor|tr|nl|"
    "sv|no|da|fi|cs|hu|ro|uk|ar|el|he|th|vi|id|multi"
)
_LANG_LIST_RE = re.compile(r"^\s*(?:" + _LANGS + r")(?:\s*[,/+&\s]\s*(?:" + _LANGS + r"))*\s*$", re.I)
_TAG_WORD_RE = re.compile(
    r"(?<![a-z0-9])(?:gog|multi\d*|repack|drm(?:[\s-]?free)?|x64|x86|win64|win32|amd64|\d+\s?-?bit|"
    r"build|fix(?:es)?|update|dlcs?|portable|v\d)(?![a-z])",
    re.I,
)
_PAREN_RE = re.compile(r"\(([^()]*)\)")
_SCENE_RE = re.compile(r"^(?P<head>.+?)-(?P<tag>[A-Z0-9]{3,})$")


def _tag_paren(inner: str) -> bool:
    return bool(
        _VERSION_RE.search(inner) or _TAG_WORD_RE.search(inner) or _SIZE_RE.search(inner) or _LANG_LIST_RE.match(inner)
    )


def clean_title(name: str) -> str:
    """A game's name without release clutter: ``[FitGirl Repack]``, ``(GOG)``,
    versions, builds and scene groups (``Hades.II.v1.0.Build.1234-RUNE`` →
    ``Hades II``). Falls back to ``name`` when nothing would be left."""
    orig = str(name or "")
    s = re.sub(r"\[[^\]]*\]", " ", orig)
    s = _PAREN_RE.sub(lambda m: " " if _tag_paren(m.group(1)) else m.group(0), s)
    s = s.strip(" ._-")
    m = _SCENE_RE.match(s)
    if m and not m.group("tag").isdigit():
        head = m.group("head")
        # ``F-ZERO`` / ``PAC-MAN`` / ``X-COM``: an all-caps word before the
        # dash is the title itself, not a release name.
        if re.search(r"[a-z]", head) or re.search(r"[._]", head):
            s = head
    s = _BUILD_RE.sub(" ", s)
    s = _VERSION_RE.sub(" ", s)
    s = re.sub(r"[_.]+", " ", s)
    s = re.sub(r"\(\s*\)", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" -+,&")
    return s or orig.strip()


def suggest_name(path: Path) -> str:
    """A shortcut name from a game folder or executable path."""
    p = path if path.is_dir() else path.parent
    for _ in range(4):
        if p.name and p.name.lower() not in _GENERIC_DIRS:
            break
        p = p.parent
    name = p.name if path.is_dir() or p.name else path.stem
    name = clean_title(name) or re.sub(r"[_.]+", " ", name).strip() or path.stem
    return name[:MAX_NAME]


def installer_title(filename: str) -> str:
    """A game name from an installer's file name
    (``setup_the_witcher_3_1.32_(12345).exe`` → ``The Witcher 3``)."""
    s = Path(filename).stem if Path(filename).suffix.lower() in {".exe", ".msi"} else str(filename)
    s = re.sub(r"\(\d+\)", " ", s)  # GOG build ids
    if " " not in s and "_" not in s:
        s = s.replace("-", " ")  # ``7z2606-x64``: dashes are the only separators
    s = re.sub(_L + r"(?:setup|installer|install)" + _R, " ", s, flags=re.I)
    s = re.sub(r"(?i)(setup|installer)$", " ", s)
    s = s.strip(" ._-")
    if not s:
        return ""
    s = clean_title(s)
    s = _ARCH_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" -")
    if s and s == s.lower():
        s = s.title()
    return s[:MAX_NAME]


def _is_elf(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == b"\x7fELF"
    except OSError:
        return False


def _candidate_kind(path: Path, st: os.stat_result) -> str | None:
    ext = path.suffix.lower()
    if ext in WINDOWS_EXTS:
        return "windows"
    if ext in LINUX_EXTS:
        return "linux"
    if ext == "" and st.st_mode & 0o111 and st.st_size > 4096 and _is_elf(path):
        return "linux"
    return None


def score_candidate(path: Path, base: Path, size: int, title: str) -> int:
    """Higher = more likely the game's main executable."""
    try:
        rel_parts = path.relative_to(base).parts
    except ValueError:
        rel_parts = path.parts
    depth = max(0, len(rel_parts) - 1)
    stem = path.stem
    stem_n = _norm(stem)
    title_n = _norm(title)
    score = 100 - 12 * depth
    if stem_n and title_n and (stem_n in title_n or title_n in stem_n):
        score += 30
    else:
        words = [w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) >= 3]
        score += min(24, 8 * sum(1 for w in words if w in stem_n))
    if size > 0:
        score += int(min(25.0, math.log2(size / 1_000_000 + 1) * 5))
    if "launcher" in stem_n:
        score -= 6
    lowered = [p.lower() for p in rel_parts[:-1]]
    if any(p in ("win64", "x64", "bin64", "x86_64") for p in lowered):
        score += 4
    if any(p in ("win32", "x86", "bin32") for p in lowered):
        score -= 4
    if path.suffix.lower() == ".sh":
        score += 10 if stem.lower() in ("start", "run", "launch", "play") else -8
    if is_installer_name(path.name):
        score -= 45
    return score


def scan_executables(
    base: Path,
    title: str = "",
    *,
    newer_than: float | None = None,
    max_depth: int = SCAN_MAX_DEPTH,
    limit: int = SCAN_LIMIT,
    kinds: frozenset[str] | set[str] | None = None,
) -> list[dict[str, Any]]:
    """Rank the executables (.exe, AppImage, .sh, ELF) below ``base``.

    Skips hidden folders, redistributables, uninstallers and crash handlers;
    never follows symlinked folders. ``newer_than`` keeps only files created
    or changed since then (``st_ctime``: installers often keep the original
    mtimes of the files they unpack). ``kinds`` keeps only "windows" or
    "linux" candidates (before ``limit``). Breadth-first, so shallow game
    files are found before the entry cap is reached in a big tree."""
    title = title or suggest_name(base)
    found: list[dict[str, Any]] = []
    visited = 0
    stack: deque[tuple[Path, int]] = deque([(base, 0)])
    while stack:
        folder, depth = stack.popleft()
        try:
            with os.scandir(folder) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            visited += 1
            if visited > SCAN_MAX_ENTRIES:
                stack.clear()
                break
            name = entry.name
            if name.startswith("."):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < max_depth and name.lower() not in _SKIP_DIRS:
                        stack.append((Path(entry.path), depth + 1))
                    continue
                if not entry.is_file(follow_symlinks=True):
                    continue
                st = entry.stat(follow_symlinks=True)
            except OSError:
                continue
            path = Path(entry.path)
            if _SKIP_STEM_RE.match(path.stem):
                continue
            kind = _candidate_kind(path, st)
            if kind is None or (kinds is not None and kind not in kinds):
                continue
            if newer_than is not None and max(st.st_mtime, st.st_ctime) < newer_than:
                continue
            found.append(
                {
                    "path": str(path),
                    "rel": str(path.relative_to(base)) if path.is_relative_to(base) else path.name,
                    "name": path.name,
                    "kind": kind,
                    "size": int(st.st_size),
                    "installer": kind == "windows" and is_installer_name(path.name),
                    "score": score_candidate(path, base, int(st.st_size), title),
                }
            )
    found.sort(key=lambda c: (-c["score"], c["rel"].lower()))
    return found[:limit]


def find_steam_root(home: Path | None = None) -> Path | None:
    home = home or Path.home()
    for cand in (
        home / ".local/share/Steam",
        home / ".steam/steam",
        home / ".steam/root",
        home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
    ):
        try:
            real = Path(os.path.realpath(cand))
        except OSError:
            continue
        if (real / "steamapps").is_dir() and (real / "userdata").is_dir():
            return real
    return None


COVER_EXTS = (".png", ".jpg", ".jpeg", ".webp")
IDS_TTL = 60.0


def parse_compat_mapping(text: str) -> dict[int, str]:
    """``CompatToolMapping`` of Steam's ``config/config.vdf``: appid → tool
    name. Steam writes the tool of every shortcut that has one there (checked
    on CachyGaming 2026-12-04: all 13 Proton shortcuts, explicit names)."""
    start = text.find('"CompatToolMapping"')
    if start < 0:
        return {}
    brace = text.find("{", start)
    if brace < 0:
        return {}
    depth = 0
    end = len(text)
    for i in range(brace, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    block = text[brace + 1 : end]
    out: dict[int, str] = {}
    for m in re.finditer(r'"(\d+)"\s*\{([^{}]*)\}', block):
        name = re.search(r'"name"\s*"([^"]*)"', m.group(2))
        out[int(m.group(1))] = name.group(1) if name else ""
    return out


def _kind_from_tool(tool: str | None) -> str | None:
    if tool is None:
        return None
    return "linux" if tool.startswith("steamlinuxruntime") else "windows"


def _clean_name(name: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f]", "", str(name or "")).strip()
    if not name:
        raise FileError(400, "Name required")
    return name[:MAX_NAME]


def _parent_rel(rel: str) -> str:
    parts = [p for p in str(rel).split("/") if p]
    return "/".join(parts[:-1])


def _unquote(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    return text


# --------------------------------------------------------------------------
# JavaScript run in Steam's SharedJSContext. ``__ARGS__`` becomes a JSON
# literal, so no value is ever spliced into code as text.
# --------------------------------------------------------------------------

_PRELUDE = r"""
const ARGS = __ARGS__;
const A = SteamClient.Apps;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const overview = (id) => { try { return appStore.GetAppOverviewByAppID(id) || null; } catch (e) { return null; } };
const isShortcut = (o) => !!o && o.app_type === 1073741824;
const isEditableApp = (o) => !!o && (o.app_type === 1 || o.app_type === 2 || o.app_type === 1073741824);
const details = (id, ms = 4000) => new Promise((res) => {
  let reg = null, done = false, t = null;
  const finish = (v) => {
    if (done) return; done = true; if (t) clearTimeout(t);
    setTimeout(() => { try { reg && reg.unregister(); } catch (e) {} }, 0);
    res(v);
  };
  t = setTimeout(() => finish(null), ms);
  try { reg = A.RegisterForAppDetails(id, (d) => finish(d)); } catch (e) { finish(null); }
});
const waitGameId = async (id, ms = 6000) => {
  const end = Date.now() + ms; let o = overview(id);
  while (!(o && o.m_gameid) && Date.now() < end) { await sleep(100); o = overview(id); }
  return o && o.m_gameid ? o : null;
};
const info = (id, d, o) => ({
  appid: id,
  name: (d && d.strDisplayName) || (o && o.display_name) || '',
  exe: d ? d.strShortcutExe : null,
  start_dir: d ? d.strShortcutStartDir : null,
  launch_options: d ? (d.strShortcutLaunchOptions || d.strLaunchOptions || '') : null,
  compat_tool: d ? d.strCompatToolName : null,
  compat_tool_name: d ? d.strCompatToolDisplayName : null,
});
const needShortcut = (id) => { const o = overview(id); if (!isShortcut(o)) throw new Error('Not a non-Steam shortcut: ' + id); return o; };
"""

_JS_STATUS = r"""
const u = (typeof App !== 'undefined' && App.m_CurrentUser) || null;
return { steamid: u ? u.strSteamID : null, apps: !!(A && A.AddShortcut && A.RunGame) };
"""

_JS_LIST = r"""
const out = [];
for (const [id, o] of appStore.m_mapApps) {
  if (isShortcut(o)) out.push({ appid: id, name: o.display_name || '', last_played: o.rt_last_time_played || 0 });
}
return out;
"""

_JS_GET = r"""
const o = needShortcut(ARGS.appid);
return info(ARGS.appid, await details(ARGS.appid), o);
"""

_JS_COMPAT_TOOLS = r"""
const R = window.SP_REACT;
const internals = R && R.__CLIENT_INTERNALS_DO_NOT_USE_OR_WARN_USERS_THEY_CANNOT_UPGRADE;
if (!internals || !window.webpackChunksteamui) throw new Error('compat tool list unavailable');
if (!window.__pocketscopeCompatHook) {
  if (!window.__pocketscopeRequire) {
    window.webpackChunksteamui.push([[Symbol('pocketscope')], {}, (r) => { window.__pocketscopeRequire = r; }]);
  }
  const req = window.__pocketscopeRequire;
  search: for (const id of Object.keys((req && req.m) || {})) {
    let src = '';
    try { src = req.m[id].toString(); } catch (e) { continue; }
    if (!src.includes('CompatManager.GetCompatTools')) continue;
    let ex = null;
    try { ex = req(id); } catch (e) { continue; }
    for (const v of Object.values(ex || {})) {
      if (typeof v === 'function' && String(v).includes('GetCompatTools')) { window.__pocketscopeCompatHook = v; break search; }
    }
  }
}
const hook = window.__pocketscopeCompatHook;
if (!hook) throw new Error('compat tool list unavailable');
// The hook is a React hook: run it with a stand-in dispatcher. Other hooks get
// inert answers; the first useCallback (the fetch function) is kept, then stop.
// Synchronous, and the real dispatcher is put back before anything else runs.
const STOP = {};
let fetchFn = null;
const prev = internals.H;
const inert = {
  useCallback: (fn) => { fetchFn = fn; throw STOP; },
  useState: (v) => [typeof v === 'function' ? v() : v, () => {}],
  useReducer: (r, v, init) => [init ? init(v) : v, () => {}],
  useRef: (v) => ({ current: v }),
  useMemo: (fn) => fn(),
  useContext: (c) => (c ? c._currentValue : undefined),
  useId: () => 'pocketscope',
};
internals.H = new Proxy({}, { get: (_, name) => inert[name] || (() => undefined) });
try { hook(ARGS.appid || 0); } catch (e) { if (e !== STOP) { internals.H = prev; throw e; } } finally { internals.H = prev; }
if (!fetchFn) throw new Error('compat tool list unavailable');
return await fetchFn();
"""

_JS_ADD = r"""
const id = await A.AddShortcut(ARGS.name, ARGS.exe, ARGS.start_dir, ARGS.launch_options || '');
if (!id) throw new Error('Steam did not create the shortcut');
const o = await waitGameId(id);
A.SetShortcutName(id, ARGS.name);
if (ARGS.launch_options) A.SetAppLaunchOptions(id, ARGS.launch_options);
// "" selects Steam's global default (Phase 7.0); Linux shortcuts get no call.
if (ARGS.compat_tool || ARGS.default_tool) A.SpecifyCompatTool(id, ARGS.compat_tool || '');
await sleep(500);
return info(id, await details(id), o || overview(id));
"""

_JS_REPOINT = r"""
needShortcut(ARGS.appid);
if (ARGS.exe) A.SetShortcutExe(ARGS.appid, '"' + ARGS.exe + '"');
if (ARGS.start_dir) A.SetShortcutStartDir(ARGS.appid, ARGS.start_dir);
if (ARGS.name) A.SetShortcutName(ARGS.appid, ARGS.name);
await sleep(500);
return info(ARGS.appid, await details(ARGS.appid), overview(ARGS.appid));
"""

_JS_RUN = r"""
needShortcut(ARGS.appid);
const o = await waitGameId(ARGS.appid, 3000);
if (!o) throw new Error('Steam has no game id for this shortcut yet');
A.RunGame(o.m_gameid, '', -1, 100);
return true;
"""

_JS_TERMINATE = r"""
const o = overview(ARGS.appid);
if (!o || !o.m_gameid) return false;
A.TerminateApp(o.m_gameid, !!ARGS.force);
return true;
"""

_JS_CHECK = r"""
needShortcut(ARGS.appid);
return true;
"""

_JS_REMOVE = r"""
const o = overview(ARGS.appid);
if (!o) return true;
if (!isShortcut(o)) throw new Error('Not a non-Steam shortcut: ' + ARGS.appid);
A.RemoveShortcut(ARGS.appid);
await sleep(400);
return !overview(ARGS.appid);
"""

_JS_ART = r"""
needShortcut(ARGS.appid);
await A.SetCustomArtworkForApp(ARGS.appid, ARGS.data, ARGS.ext, ARGS.type);
return true;
"""

_JS_ICON = r"""
needShortcut(ARGS.appid);
await A.SetShortcutIcon(ARGS.appid, ARGS.path);
return true;
"""

_JS_LIST_APPS = r"""
const out = [];
for (const [id, o] of appStore.m_mapApps) {
  if (o && o.installed && isEditableApp(o)) {
    out.push({
      appid: id,
      name: o.display_name || '',
      app_type: o.app_type,
      is_shortcut: isShortcut(o),
      last_played: o.rt_last_time_played || 0,
    });
  }
}
return out;
"""

_JS_GET_LAUNCH_OPTIONS = r"""
const o = overview(ARGS.appid);
if (!isEditableApp(o)) throw new Error('App not found: ' + ARGS.appid);
const d = await details(ARGS.appid);
return {
  appid: ARGS.appid,
  name: (d && d.strDisplayName) || o.display_name || '',
  app_type: o.app_type,
  is_shortcut: isShortcut(o),
  installed: !!o.installed,
  launch_options: (d && (d.strLaunchOptions || d.strShortcutLaunchOptions)) || '',
  compat_tool: (d && d.strCompatToolName) || '',
  compat_tool_name: (d && d.strCompatToolDisplayName) || '',
};
"""

_JS_SET_LAUNCH_OPTIONS = r"""
const o = overview(ARGS.appid);
if (!isEditableApp(o)) throw new Error('App not found: ' + ARGS.appid);
A.SetAppLaunchOptions(ARGS.appid, ARGS.launch_options || '');
await sleep(250);
const d = await details(ARGS.appid);
return {
  appid: ARGS.appid,
  name: (d && d.strDisplayName) || o.display_name || '',
  app_type: o.app_type,
  is_shortcut: isShortcut(o),
  installed: !!o.installed,
  launch_options: (d && (d.strLaunchOptions || d.strShortcutLaunchOptions)) || '',
  compat_tool: (d && d.strCompatToolName) || '',
  compat_tool_name: (d && d.strCompatToolDisplayName) || '',
};
"""


LAUNCH_KINDS = ("steam_install", "steam_prefix_run")
INSTALL_PENDING = ("installing", "pick_exe")


class SteamGames:
    """Non-Steam shortcuts, installers and prefixes, driven from the PWA."""

    def __init__(
        self,
        files: FileManager,
        jobs: JobManager,
        cef: SteamCef | None = None,
        logger: logging.Logger | None = None,
        steam_root: Path | None = None,
        home: Path | None = None,
        proc_dir: str = "/proc",
        poll_interval: float = 2.0,
        start_timeout: float = 90.0,
        stop_grace: float = 20.0,
    ) -> None:
        self.files = files
        self.jobs = jobs
        self.logger = logger or logging.getLogger("pocketscope.steam")
        self.cef = cef or SteamCef(logger=self.logger)
        self._steam_root = steam_root
        self.home = home or Path.home()
        self.proc_dir = proc_dir
        self.poll_interval = poll_interval
        self.start_timeout = start_timeout
        self.stop_grace = stop_grace
        # Called when a temporary shortcut could not be removed yet (the
        # server then retries ``cleanup_pending`` until none is left).
        self.on_cleanup_needed: Any = None
        self._tools_cache: tuple[float, dict[str, Any]] | None = None
        # Library: the shortcut appids (so the cover route needs no CEF call
        # per image), the grid folder, and the kind of shortcuts added here
        # (Steam writes ``config.vdf`` later than the shortcut appears).
        self._ids_cache: tuple[float, set[int]] | None = None
        self._ids_refresh: asyncio.Future[set[int]] | None = None
        self._grid_cache: Path | None = None
        self._kinds: dict[int, str] = {}
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------- plumbing

    async def _js(self, body: str, timeout: float = 10.0, **args: Any) -> Any:
        expr = "(async () => {" + _PRELUDE.replace("__ARGS__", json.dumps(args)) + body + "})()"
        return await self.cef.evaluate(expr, timeout=timeout)

    def steam_root(self) -> Path:
        root = self._steam_root or find_steam_root(self.home)
        if root is None:
            raise SteamError(503, "Steam's folder was not found")
        self._steam_root = root
        return root

    def compatdata(self, appid: int) -> Path:
        return self.steam_root() / "steamapps" / "compatdata" / str(int(appid))

    def prefix_drive_c(self, appid: int) -> Path:
        return self.compatdata(appid) / "pfx" / "drive_c"

    def _loc(self, path: Path) -> dict[str, str] | None:
        loc = self.files.locate(path)
        return {"root": loc[0], "path": loc[1]} if loc else None

    async def _grid_dir(self) -> Path:
        st = await self._js(_JS_STATUS)
        steamid = (st or {}).get("steamid")
        if not steamid or not str(steamid).isdigit():
            raise SteamError(503, "No Steam user is signed in")
        account = int(steamid) - STEAMID64_BASE
        if account <= 0:
            raise SteamError(503, "Unexpected Steam ID")
        self._grid_cache = self.steam_root() / "userdata" / str(account) / "config" / "grid"
        return self._grid_cache

    @staticmethod
    def _check_appid(appid: Any) -> int:
        try:
            num = int(appid)
        except (TypeError, ValueError) as exc:
            raise FileError(400, "Invalid appid") from exc
        if not 0 < num < 2**32:
            raise FileError(400, "Invalid appid")
        return num

    def _resolve_file(self, root: str, rel: str) -> Path:
        _, path = self.files.resolve_safe_path(root, rel)
        if not path.is_file():
            raise FileError(400, "Pick a file")
        return path

    # ------------------------------------------------------------- queries

    async def status(self) -> dict[str, Any]:
        try:
            st = await self._js(_JS_STATUS, timeout=4.0)
        except SteamError as exc:
            return {"available": False, "error": exc.message, "game_running": False}
        ok = bool(st and st.get("apps"))
        return {
            "available": ok,
            "error": "" if ok else "Steam's shortcut API is missing",
            "signed_in": bool(st and st.get("steamid")),
            "game_running": await asyncio.to_thread(self._game_running),
        }

    def _game_running(self) -> bool:
        return game_running(self.proc_dir)

    async def compat_tools(self, appid: int = 0) -> dict[str, Any]:
        now = time.monotonic()
        if self._tools_cache and now - self._tools_cache[0] < 60 and not appid:
            return self._tools_cache[1]
        body = await self._js(_JS_COMPAT_TOOLS, appid=int(appid or 0))
        tools = []
        for t in (body or {}).get("tools", []) if isinstance(body, dict) else []:
            name = str(t.get("name", ""))
            if not name or t.get("is_incompatible") or name.startswith("steamlinuxruntime"):
                continue
            tools.append(
                {
                    "name": name,
                    "display_name": str(t.get("display_name") or name),
                    "is_default": bool(t.get("is_default")),
                    "is_legacy": bool(t.get("is_legacy")),
                }
            )
        default = next((t["name"] for t in tools if t["is_default"]), tools[0]["name"] if tools else "")
        res = {"tools": tools, "default": default}
        if not appid:
            self._tools_cache = (now, res)
        return res

    async def _pick_tool(self, compat_tool: str) -> tuple[str, bool]:
        """``(tool, use_default)``: a tool Steam lists, or Steam's own default
        (``SpecifyCompatTool(id, "")``) when none was chosen and the list
        can't be read."""
        tool = str(compat_tool or "")
        try:
            tools = await self.compat_tools()
        except SteamError:
            if tool:
                raise
            return "", True
        if tool:
            if tool not in {t["name"] for t in tools["tools"]}:
                raise FileError(400, "Unknown Proton version: pick one from the list")
            return tool, False
        if tools.get("default"):
            return tools["default"], False
        raise FileError(400, "No Proton version found in Steam")

    async def list_shortcuts(self) -> list[dict[str, Any]]:
        items = await self._js(_JS_LIST, timeout=8.0)
        grid: Path | None = self._grid_cache
        if grid is None:
            try:
                grid = await self._grid_dir()
            except SteamError:
                grid = None  # no covers, the list still works
        out = await asyncio.to_thread(self._decorate, items or [], grid)
        self._ids_cache = (time.monotonic(), {s["appid"] for s in out})
        return out

    def _read_compat_mapping(self) -> dict[int, str]:
        try:
            text = (self.steam_root() / "config" / "config.vdf").read_text(encoding="utf-8", errors="replace")
        except (OSError, SteamError):
            return {}
        return parse_compat_mapping(text)

    @staticmethod
    def _covers(grid: Path | None) -> dict[int, tuple[str, int]]:
        """appid → (file name, mtime) of the newest portrait cover, from one
        ``os.scandir`` of the grid folder."""
        covers: dict[int, tuple[str, int]] = {}
        if grid is None:
            return covers
        try:
            with os.scandir(grid) as it:
                entries = list(it)
        except OSError:
            return covers
        for entry in entries:
            stem, ext = os.path.splitext(entry.name)
            if ext.lower() not in COVER_EXTS or not stem.endswith("p") or not stem[:-1].isdigit():
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                mtime = int(entry.stat(follow_symlinks=False).st_mtime)
            except OSError:
                continue
            appid = int(stem[:-1])
            if appid not in covers or mtime >= covers[appid][1]:
                covers[appid] = (entry.name, mtime)
        return covers

    def _decorate(self, items: list[Any], grid: Path | None) -> list[dict[str, Any]]:
        mapping = self._read_compat_mapping()
        covers = self._covers(grid)
        out = []
        for it in items:
            appid = int((it or {}).get("appid") or 0)
            if not appid:
                continue
            drive_c = self.prefix_drive_c(appid)
            has_prefix = drive_c.is_dir()
            kind = _kind_from_tool(mapping.get(appid)) or self._kinds.get(appid)
            if kind is None:
                kind = "windows" if self.compatdata(appid).is_dir() else "linux"
            cover = covers.get(appid)
            out.append(
                {
                    "appid": appid,
                    "name": str(it.get("name") or ""),
                    "last_played": int(it.get("last_played") or 0),
                    "kind": kind,
                    "has_cover": cover is not None,
                    "cover_v": cover[1] if cover else 0,
                    "has_prefix": has_prefix,
                    "prefix": self._loc(drive_c) if has_prefix else None,
                }
            )
        out.sort(key=lambda s: (-s["last_played"], s["name"].lower()))
        return out

    async def _shortcut_ids(self, appid: int) -> set[int]:
        """The cached shortcut ids; re-read from Steam (one call) when stale,
        or when ``appid`` is missing and the cache is more than a few seconds
        old (a shortcut added from Steam itself)."""
        now = time.monotonic()
        cached = self._ids_cache
        if cached and (now - cached[0] < IDS_TTL) and (appid in cached[1] or now - cached[0] < 5):
            return cached[1]
        if self._ids_refresh is not None and not self._ids_refresh.done():
            # A page of covers asks at once: one Steam call for all of them.
            return await asyncio.shield(self._ids_refresh)
        fut: asyncio.Future[set[int]] = asyncio.get_running_loop().create_future()
        self._ids_refresh = fut
        try:
            items = await self._js(_JS_LIST, timeout=8.0)
            ids = {int((it or {}).get("appid") or 0) for it in items or []} - {0}
            self._ids_cache = (time.monotonic(), ids)
            fut.set_result(ids)
            return ids
        except BaseException as exc:
            fut.set_exception(exc)
            fut.exception()  # mark retrieved when nobody else waits
            raise

    async def cover_file(self, appid: Any) -> Path:
        """The portrait cover of a non-Steam shortcut (404 for anything else)."""
        appid = self._check_appid(appid)
        if appid not in await self._shortcut_ids(appid):
            raise FileError(404, "Not a non-Steam shortcut")
        grid = self._grid_cache or await self._grid_dir()
        found = await asyncio.to_thread(self._covers_for, grid, appid)
        if found is None:
            raise FileError(404, "No cover")
        return found

    @staticmethod
    def _covers_for(grid: Path, appid: int) -> Path | None:
        best: tuple[float, Path] | None = None
        for ext in COVER_EXTS:
            p = grid / f"{appid}p{ext}"
            try:
                st = p.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if best is None or st.st_mtime >= best[0]:
                best = (st.st_mtime, p)
        return best[1] if best else None

    async def shortcut(self, appid: Any) -> dict[str, Any]:
        appid = self._check_appid(appid)
        info = await self._js(_JS_GET, appid=appid)
        drive_c = self.prefix_drive_c(appid)
        info["exe"] = _unquote(info.get("exe"))
        info["start_dir"] = _unquote(info.get("start_dir"))
        info["has_prefix"] = drive_c.is_dir()
        info["prefix"] = self._loc(drive_c) if info["has_prefix"] else None
        return info

    def scan(self, root: str, rel: str) -> dict[str, Any]:
        root_path, target = self.files.resolve_safe_path(root, rel)
        if target.is_file():
            st = target.stat()
            kind = _candidate_kind(target, st)
            if kind is None:
                raise FileError(400, "Not a game executable (.exe, AppImage, .sh or Linux binary)")
            parent = target.parent
            loose = parent == root_path or parent == self.home or parent.name.lower() in _LOOSE_DIRS
            title = suggest_name(target)
            if loose or (kind == "windows" and is_installer_name(target.name)):
                title = installer_title(target.name) or title
            return {
                "name": title,
                "folder": False,
                "candidates": [
                    {
                        "path": str(target),
                        "rel": target.name,
                        "name": target.name,
                        "kind": kind,
                        "size": int(st.st_size),
                        "installer": kind == "windows" and is_installer_name(target.name),
                        "score": 100,
                        "loc": self._loc(target),
                    }
                ],
            }
        if not target.is_dir():
            raise FileError(404, "Not found")
        title = suggest_name(target)
        cands = scan_executables(target, title)
        for c in cands:
            c["loc"] = self._loc(Path(c["path"]))
        return {"name": title, "folder": True, "candidates": cands}

    # ------------------------------------------------------------- shortcuts

    async def add_shortcut(
        self,
        root: str,
        rel: str,
        name: str,
        compat_tool: str = "",
        *,
        move_appimage: bool = False,
        clear_ld_preload: bool = False,
    ) -> dict[str, Any]:
        exe = self._resolve_file(root, rel)
        name = _clean_name(name)
        kind = _candidate_kind(exe, exe.stat())
        if kind is None:
            raise FileError(400, "Not a game executable (.exe, AppImage, .sh or Linux binary)")
        launch = ""
        tool, use_default = "", False
        moved_from: Path | None = None
        if kind == "windows":
            tool, use_default = await self._pick_tool(compat_tool)
            # LD_PRELOAD stays untouched for Proton: Steam's overlay needs it.
        else:
            if move_appimage and exe.suffix.lower() == ".appimage":
                new = await asyncio.to_thread(self._move_to_appimages, exe)
                if new != exe:
                    moved_from, exe = exe, new
            await asyncio.to_thread(self._make_executable, exe)
            if clear_ld_preload:
                launch = 'LD_PRELOAD="" %command%'
        try:
            async with self._lock:
                info = await self._js(
                    _JS_ADD,
                    name=name,
                    exe=str(exe),
                    start_dir=str(exe.parent),
                    launch_options=launch,
                    compat_tool=tool,
                    default_tool=use_default,
                )
        except SteamError:
            if moved_from is not None:
                # No shortcut: put the AppImage back where the user had it.
                await asyncio.to_thread(self._move_back, exe, moved_from)
            raise
        self.logger.info("Added Steam shortcut %s (%s, %s)", info.get("appid"), kind, tool or "native")
        self._remember(info.get("appid"), kind)
        info["exe"] = _unquote(info.get("exe"))
        info["start_dir"] = _unquote(info.get("start_dir"))
        info["kind"] = kind
        return info

    def _move_to_appimages(self, exe: Path) -> Path:
        try:
            dest_dir = self.home / "AppImages"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_dir = Path(os.path.realpath(dest_dir))
            if Path(os.path.realpath(exe.parent)) == dest_dir:
                return exe
            st = exe.stat()
            if st.st_dev != dest_dir.stat().st_dev:
                # A copy across drives: keep the home drive's headroom.
                self.files.check_free_space(dest_dir, st.st_size)
            dest = dest_dir / exe.name
            idx = 2
            while dest.exists() or dest.is_symlink():
                dest = dest_dir / f"{exe.stem} ({idx}){exe.suffix}"
                idx += 1
            shutil.move(str(exe), str(dest))
            return dest
        except OSError as exc:
            raise FileError(507 if exc.errno == errno.ENOSPC else 500, f"Could not move the AppImage: {exc.strerror or exc}") from exc

    def _move_back(self, exe: Path, original: Path) -> None:
        try:
            if not original.exists() and not original.is_symlink():
                shutil.move(str(exe), str(original))
        except OSError as exc:
            self.logger.warning("Could not move %s back to %s: %s", exe, original, exc)

    @staticmethod
    def _make_executable(exe: Path) -> None:
        mode = exe.stat().st_mode
        if not mode & stat.S_IXUSR:
            try:
                os.chmod(exe, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except OSError as exc:
                raise FileError(403, f"Cannot make it executable: {exc}") from exc

    def _remember(self, appid: Any, kind: str) -> None:
        try:
            num = int(appid)
        except (TypeError, ValueError):
            return
        self._kinds[num] = kind
        if self._ids_cache:
            self._ids_cache[1].add(num)

    # ------------------------------------------------------------- library

    def _owning_job(self, appid: int) -> dict[str, Any] | None:
        """A job that still owns this shortcut: a pending install, or a
        Run-in-prefix that runs in it or hasn't removed its temp shortcut."""
        for job in self.jobs.raw_jobs():
            meta = job.get("meta") or {}
            kind = job.get("kind")
            if kind == "steam_install" and int(meta.get("appid") or 0) == appid:
                if job.get("status") in ACTIVE_STATUSES or meta.get("stage") in INSTALL_PENDING:
                    return job
            if kind == "steam_prefix_run" and appid in (int(meta.get("appid") or 0), int(meta.get("temp_appid") or 0)):
                if job.get("status") in ACTIVE_STATUSES or (meta.get("temp_appid") and not meta.get("temp_removed")):
                    return job
        return None

    async def play(self, appid: Any) -> dict[str, Any]:
        """Start a non-Steam shortcut through Steam (no job: Steam owns it)."""
        appid = self._check_appid(appid)
        async with self._lock:
            await self._check_can_launch()
            await self._js(_JS_RUN, appid=appid)
        self.logger.info("Started shortcut %s", appid)
        return {"ok": True, "appid": appid}

    async def rename(self, appid: Any, name: str) -> dict[str, Any]:
        appid = self._check_appid(appid)
        name = _clean_name(name)
        async with self._lock:
            info = await self._js(_JS_REPOINT, appid=appid, name=name)
        info["exe"] = _unquote(info.get("exe"))
        info["start_dir"] = _unquote(info.get("start_dir"))
        return {"ok": True, "shortcut": info}

    async def remove(self, appid: Any, delete_prefix: bool = False) -> dict[str, Any]:
        """Remove a non-Steam shortcut (and, if asked, its compatdata). Refused
        while it runs or while an install / prefix run still owns it."""
        appid = self._check_appid(appid)
        warning = ""
        deleted = False
        async with self._lock:
            await self.require_shortcut(appid)
            job = self._owning_job(appid)
            if job is not None:
                raise FileError(409, f"“{job.get('title') or 'A job'}” still uses this game: finish or abort it first")
            if await asyncio.to_thread(app_running, appid, self.proc_dir):
                raise FileError(409, "The game is running: close it first")
            await self._js(_JS_REMOVE, appid=appid)
            self._kinds.pop(appid, None)
            if self._ids_cache:
                self._ids_cache[1].discard(appid)
            if delete_prefix:
                try:
                    deleted = await asyncio.to_thread(self._delete_compatdata, appid)
                except OSError as exc:
                    warning = f"The game's Windows files could not be fully deleted: {exc.strerror or exc}"
        self.logger.info("Removed shortcut %s%s", appid, " and its prefix" if deleted else "")
        return {"ok": True, "prefix_deleted": deleted, "warning": warning}

    async def set_artwork(self, appid: Any, kind: str, data: bytes, ext: str) -> dict[str, Any]:
        appid = self._check_appid(appid)
        if kind not in ART_KINDS:
            raise FileError(400, "Unknown artwork kind")
        if ext not in ("png", "jpg"):
            raise FileError(400, "Artwork must be PNG or JPEG")
        if kind == "icon":
            await self.require_shortcut(appid)
            grid = await self._grid_dir()
            await asyncio.to_thread(grid.mkdir, parents=True, exist_ok=True)
            path = grid / f"{appid}_icon.{ext}"
            await asyncio.to_thread(path.write_bytes, data)
            await self._js(_JS_ICON, appid=appid, path=str(path))
        else:
            await self._js(
                _JS_ART,
                timeout=20.0,
                appid=appid,
                data=base64.b64encode(data).decode("ascii"),
                ext=ext,
                type=ART_TYPES[kind],
            )
        return {"ok": True, "kind": kind}

    async def require_shortcut(self, appid: Any) -> int:
        """The appid of a non-Steam shortcut, or an error before any download
        or file write."""
        appid = self._check_appid(appid)
        try:
            await self._js(_JS_CHECK, appid=appid)
        except SteamError as exc:
            if exc.status == 502:
                raise FileError(404, "That is not a non-Steam shortcut") from exc
            raise
        return appid

    # ------------------------------------------------------------- running

    def _launch_busy(self) -> bool:
        return any(
            j.get("kind") in LAUNCH_KINDS and j.get("status") in ACTIVE_STATUSES for j in self.jobs.raw_jobs()
        )

    async def _check_can_launch(self) -> None:
        """Hold ``_lock`` and create the job before releasing it, so a double
        tap can't start two launches."""
        if self._launch_busy():
            raise FileError(409, "An installer or prefix run is still going: finish it first")
        if await asyncio.to_thread(self._game_running):
            raise FileError(409, "A game is running: close it first")

    async def _stop_app(self, ctx: JobContext, appid: int, force: bool) -> None:
        try:
            await self._js(_JS_TERMINATE, appid=appid, force=force)
        except SteamError as exc:
            ctx.log(f"Stop request failed: {exc.message}")

    async def _run_and_wait(self, ctx: JobContext, appid: int, label: str) -> str:
        """Launch a shortcut through Steam and follow it in ``/proc``.

        Returns ``"exited"``, ``"not_started"`` (not seen within
        ``start_timeout``) or ``"running"`` (cancelled, but it would not stop:
        left to the user on the console). Cancel asks Steam to stop it, also
        when it shows up after the Cancel (Steam was still starting it), and
        asks again with force after ``stop_grace``."""
        await self._js(_JS_RUN, appid=appid)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.start_timeout
        seen = False
        cancel_at: float | None = None
        forced = False
        while True:
            running = await asyncio.to_thread(app_running, appid, self.proc_dir)
            now = loop.time()
            if running and not seen:
                seen = True
                ctx.update(detail=f"{label} is running on the console")
                ctx.log(f"{label} started")
                if cancel_at is not None:
                    # Cancelled while Steam was still starting it.
                    cancel_at = now
                    await self._stop_app(ctx, appid, force=False)
            if seen and not running:
                ctx.log(f"{label} exited")
                return "exited"
            if ctx.cancelled and cancel_at is None:
                cancel_at = now
                ctx.update(detail="Asking Steam to stop it…")
                await self._stop_app(ctx, appid, force=False)
            if not seen and now > deadline:
                return "not_started"
            if seen and cancel_at is not None:
                if not forced and now - cancel_at > self.stop_grace:
                    forced = True
                    ctx.log(f"{label} did not stop; asking Steam again")
                    await self._stop_app(ctx, appid, force=True)
                elif forced and now - cancel_at > 2 * self.stop_grace:
                    ctx.log(f"{label} is still running: close it on the console")
                    return "running"
            await asyncio.sleep(self.poll_interval)

    # ------------------------------------------------------------- installer

    def _install_job(self, job_id: str) -> dict[str, Any]:
        job = self.jobs.raw(job_id)
        if not job or job.get("kind") != "steam_install":
            raise FileError(404, "Install job not found")
        return job

    async def start_install(self, root: str, rel: str, name: str, compat_tool: str = "") -> dict[str, Any]:
        setup = self._resolve_file(root, rel)
        if setup.suffix.lower() not in WINDOWS_EXTS:
            raise FileError(400, "The installer must be a Windows .exe")
        name = _clean_name(name)
        tool, use_default = await self._pick_tool(compat_tool)
        async with self._lock:
            await self._check_can_launch()
            info = await self._js(
                _JS_ADD,
                name=name,
                exe=str(setup),
                start_dir=str(setup.parent),
                launch_options="",
                compat_tool=tool,
                default_tool=use_default,
            )
            appid = int(info["appid"])
            self._remember(appid, "windows")
            tool = tool or str(info.get("compat_tool") or "")
            meta = {
                "appid": appid,
                "stage": "installing",
                "t0": time.time() - 2,
                "name": name,
                "compat_tool": tool,
                "indeterminate": True,
                "keep": "Finish or abort this install first",
            }

            async def runner(ctx: JobContext) -> dict[str, Any]:
                ctx.log(f"Shortcut {appid} created with {tool or 'Steam default'}; starting {setup.name}")
                ctx.update(detail="Starting the installer (Proton may set up the prefix first)…")
                state = await self._run_and_wait(ctx, appid, "The installer")
                if ctx.cancelled:
                    self.jobs.set_meta(ctx.job_id, stage="pick_exe")
                    return {}
                if state == "not_started":
                    raise FileError(504, "The installer did not start. Remove the shortcut with Abort, or try again")
                return {"detail": "Installer closed: pick the game file", "meta": {"stage": "pick_exe"}}

            return self.jobs.start(
                "steam_install",
                f"Install {name}",
                runner,
                root=root,
                path=rel,
                target=_parent_rel(rel),
                meta=meta,
            )

    async def install_scan(self, job_id: str, root: str = "", rel: str = "", all_files: bool = False) -> dict[str, Any]:
        job = self._install_job(job_id)
        meta = job.get("meta") or {}
        appid = int(meta.get("appid") or 0)
        t0 = float(meta.get("t0") or 0)
        title = str(meta.get("name") or "")
        if root:
            _, base = self.files.resolve_safe_path(root, rel)
            if not base.is_dir():
                raise FileError(400, "Pick a folder")
            newer = None if all_files else t0
        elif rel:
            raise FileError(400, "Pick a Files location (root missing)")
        else:
            base = self.prefix_drive_c(appid)
            if not base.is_dir():
                return {"candidates": [], "prefix": None, "note": "No prefix yet: the installer never ran"}
            newer = t0
        cands = await asyncio.to_thread(
            scan_executables, base, title, newer_than=newer, max_depth=7, kinds=frozenset({"windows"})
        )
        for c in cands:
            c["loc"] = self._loc(Path(c["path"]))
        drive_c = self.prefix_drive_c(appid)
        return {"candidates": cands, "prefix": self._loc(drive_c) if drive_c.is_dir() else None}

    def _check_pick(self, appid: int, exe: Path) -> Path:
        """The chosen game exe: anywhere in a Files root, or inside this prefix."""
        try:
            real = Path(os.path.realpath(exe))
        except (ValueError, OSError) as exc:  # e.g. an embedded NUL byte
            raise FileError(400, "Invalid path") from exc
        drive_c = Path(os.path.realpath(self.prefix_drive_c(appid)))
        inside_prefix = os.path.commonpath([str(drive_c), str(real)]) == str(drive_c)
        if not inside_prefix and self.files.locate(real) is None:
            raise FileError(403, "That file is outside the prefix and the Files roots")
        if not real.is_file() or real.suffix.lower() not in WINDOWS_EXTS:
            raise FileError(400, "Pick the game's .exe")
        return real

    async def _pending_install(self, job_id: str) -> int:
        """Checks for Finish / Abort; call with ``_lock`` held. Returns the appid."""
        job = self._install_job(job_id)
        if job.get("status") in ACTIVE_STATUSES:
            raise FileError(409, "The installer job is still running (Cancel it first)")
        meta = job.get("meta") or {}
        if meta.get("stage") not in INSTALL_PENDING:
            raise FileError(409, "This install is already finished or aborted")
        appid = int(meta.get("appid") or 0)
        if appid <= 0:
            raise FileError(409, "This install has no Steam shortcut")
        # After a PocketScope restart the job says "interrupted" while Steam
        # may still run the installer: never repoint or delete under it.
        if await asyncio.to_thread(app_running, appid, self.proc_dir):
            raise FileError(409, "The installer is still running on the console: close it there first")
        return appid

    async def install_finish(
        self, job_id: str, root: str = "", rel: str = "", path: str = "", name: str = ""
    ) -> dict[str, Any]:
        self._install_job(job_id)
        if root:
            exe = self._resolve_file(root, rel)
        else:
            if not path or not os.path.isabs(path):
                raise FileError(400, "Pick the game's .exe")
            exe = Path(path)
        new_name = _clean_name(name) if str(name or "").strip() else ""
        async with self._lock:
            appid = await self._pending_install(job_id)
            exe = self._check_pick(appid, exe)
            # Same appid and the same tool: the prefix with the installed game
            # stays. ``name`` (optional) renames the shortcut in the same call.
            info = await self._js(
                _JS_REPOINT, appid=appid, exe=str(exe), start_dir=str(exe.parent) + "/", name=new_name
            )
            extra = {"name": new_name} if new_name else {}
            self.jobs.set_meta(
                job_id,
                detail=f"Ready to play: {exe.name}",
                fields={"status": "done", "error": ""},
                stage="finished",
                exe=str(exe),
                keep=None,
                **extra,
            )
        self.jobs.log(job_id, f"Shortcut now starts {exe}")
        info["exe"] = _unquote(info.get("exe"))
        info["start_dir"] = _unquote(info.get("start_dir"))
        return {"ok": True, "shortcut": info, "job": self.jobs.get(job_id)}

    async def install_abort(self, job_id: str, delete_prefix: bool = False) -> dict[str, Any]:
        self._install_job(job_id)
        warning = ""
        deleted = False
        async with self._lock:
            appid = await self._pending_install(job_id)
            await self._js(_JS_REMOVE, appid=appid)
            self._kinds.pop(appid, None)
            if self._ids_cache:
                self._ids_cache[1].discard(appid)
            if delete_prefix:
                try:
                    deleted = await asyncio.to_thread(self._delete_compatdata, appid)
                except OSError as exc:
                    warning = f"The prefix could not be fully deleted: {exc.strerror or exc}"
            self.jobs.set_meta(
                job_id,
                detail="Aborted: shortcut removed",
                fields={"status": "cancelled", "error": ""},
                stage="aborted",
                keep=None,
            )
        self.jobs.log(job_id, f"Shortcut {appid} removed{' and prefix deleted' if deleted else ''}")
        if warning:
            self.jobs.log(job_id, warning)
        return {"ok": True, "prefix_deleted": deleted, "warning": warning, "job": self.jobs.get(job_id)}

    def _delete_compatdata(self, appid: int) -> bool:
        """Delete ``compatdata/<appid>`` only: a real folder (no symlink),
        directly inside Steam's compatdata folder. OSError propagates."""
        if int(appid) <= 0:
            return False
        path = self.compatdata(appid)
        base = path.parent
        if path.name != str(int(appid)) or path.is_symlink() or not path.is_dir():
            return False
        if Path(os.path.realpath(path)).parent != Path(os.path.realpath(base)):
            return False
        shutil.rmtree(path)
        return True

    # ------------------------------------------------------------- prefixes

    async def run_in_prefix(self, appid: Any, root: str, rel: str) -> dict[str, Any]:
        """Run a Windows .exe (patch, redistributable) inside an existing
        shortcut's prefix. A temporary shortcut with the game's Proton version
        points ``STEAM_COMPAT_DATA_PATH`` at the game's compatdata; the game's
        own shortcut is never touched."""
        appid = self._check_appid(appid)
        exe = self._resolve_file(root, rel)
        if exe.suffix.lower() not in WINDOWS_EXTS:
            raise FileError(400, "Pick a Windows .exe")
        game = await self._js(_JS_GET, appid=appid)
        tool = str(game.get("compat_tool") or "")
        if not tool:
            raise FileError(400, "That shortcut doesn't use Proton")
        compat = self.compatdata(appid)
        if not (compat / "pfx").is_dir():
            raise FileError(404, "That game has no prefix yet: start it once first")
        game_name = str(game.get("name") or appid)
        launch = f"STEAM_COMPAT_DATA_PATH={shlex.quote(str(compat))} %command%"
        async with self._lock:
            if await asyncio.to_thread(app_running, appid, self.proc_dir):
                raise FileError(409, "Close the game first")
            await self._check_can_launch()
            tmp = await self._js(
                _JS_ADD,
                name=f"PocketScope: {exe.name}",
                exe=str(exe),
                start_dir=str(exe.parent),
                launch_options=launch,
                compat_tool=tool,
            )
            tmp_id = int(tmp["appid"])
            meta = {
                "appid": appid,
                "temp_appid": tmp_id,
                "temp_removed": False,
                "indeterminate": True,
                "keep": "PocketScope still has to remove its temporary Steam shortcut",
            }

            async def runner(ctx: JobContext) -> dict[str, Any]:
                ctx.log(f"Temporary shortcut {tmp_id} ({tool}) runs {exe.name} in {compat}")
                state = "not_started"
                try:
                    state = await self._run_and_wait(ctx, tmp_id, exe.name)
                finally:
                    # Skipped (and retried later) while it still runs.
                    await self._remove_temp(ctx.job_id, tmp_id, appid)
                if ctx.cancelled:
                    return {}
                if state == "not_started":
                    raise FileError(504, f"{exe.name} did not start")
                return {"detail": f"Finished in {game_name}'s prefix"}

            return self.jobs.start(
                "steam_prefix_run",
                f"Run {exe.name} in {game_name}",
                runner,
                root=root,
                path=rel,
                target=_parent_rel(rel),
                meta=meta,
            )

    async def _remove_temp(self, job_id: str, tmp_id: int, game_appid: int) -> bool:
        """Remove a Run-in-prefix temporary shortcut and its own (empty)
        compatdata. Never the game's; never while it runs. False = try later."""
        if tmp_id <= 0 or tmp_id == game_appid:
            self.jobs.log(job_id, f"Refusing to remove shortcut {tmp_id}: not a temporary one")
            self.jobs.set_meta(job_id, temp_removed=True, keep=None)
            return True
        if await asyncio.to_thread(app_running, tmp_id, self.proc_dir):
            self.jobs.log(job_id, f"Temporary shortcut {tmp_id} is still running; it is removed once it's closed")
            self._cleanup_needed()
            return False
        try:
            async with self._lock:
                await self._js(_JS_REMOVE, appid=tmp_id)
        except SteamError as exc:
            self.jobs.log(job_id, f"Could not remove temporary shortcut {tmp_id} yet: {exc.message}")
            self._cleanup_needed()
            return False
        own = self.compatdata(tmp_id)
        # Steam may leave an empty compatdata/<temp id>; a prefix there would
        # mean the override didn't take, so say so instead of hiding it.
        try:
            if (own / "pfx").exists() and not own.is_symlink():
                self.jobs.log(job_id, f"Warning: Proton also made a prefix for the temporary shortcut: {own}")
            await asyncio.to_thread(self._delete_compatdata, tmp_id)
        except OSError as exc:
            self.jobs.log(job_id, f"Could not clean {own}: {exc}")
        self.jobs.set_meta(job_id, temp_removed=True, keep=None)
        return True

    def _cleanup_needed(self) -> None:
        if self.on_cleanup_needed is not None:
            self.on_cleanup_needed()

    async def cleanup_pending(self) -> int:
        """Remove temporary shortcuts left by an interrupted or still-running
        Run-in-prefix. Returns how many are still left."""
        left = 0
        for job in self.jobs.raw_jobs():
            meta = job.get("meta") or {}
            if (
                job.get("kind") == "steam_prefix_run"
                and job.get("status") not in ACTIVE_STATUSES
                and meta.get("temp_appid")
                and not meta.get("temp_removed")
            ):
                if not await self._remove_temp(job["id"], int(meta["temp_appid"]), int(meta.get("appid") or 0)):
                    left += 1
        return left

    # ------------------------------------------------- command shortcuts (9c)

    async def add_command_shortcut(self, name: str, exe: str, launch_options: str) -> dict[str, Any]:
        """A native shortcut that runs ``exe`` with ``launch_options`` (Phase 9c:
        ``/usr/bin/flatpak`` + ``run <app_id>``). Never Proton: no
        ``SpecifyCompatTool``. Only reached through ``POST /api/flatpak/shortcut``
        with a checked app id; no route passes an arbitrary command here."""
        name = _clean_name(name)
        path = Path(str(exe or ""))
        if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
            raise FileError(400, "Program not found")
        try:
            opts = validate_launch_options(launch_options)
        except ValueError as exc:
            raise FileError(400, str(exc)) from exc
        async with self._lock:
            info = await self._js(
                _JS_ADD,
                name=name,
                exe=str(path),
                start_dir=str(self.home),
                launch_options=opts,
                compat_tool="",
                default_tool=False,
            )
            self._remember(info["appid"], "linux")
        self.logger.info("Added Steam command shortcut %s (%s)", info.get("appid"), path.name)
        info["exe"] = _unquote(info.get("exe"))
        info["start_dir"] = _unquote(info.get("start_dir"))
        info["kind"] = "linux"
        return info

    # ------------------------------------------------ launch options (Steam + shortcuts)

    def _is_proton_app(self, appid: int, compat_tool: str) -> bool:
        if compat_tool.startswith("steamlinuxruntime"):
            return False
        if compat_tool:
            return True
        return (self.compatdata(appid) / "pfx").exists()

    async def list_installed_apps(self) -> list[dict[str, Any]]:
        """List installed Steam games/apps and non-Steam shortcuts, newest played first."""
        items = await self._js(_JS_LIST_APPS, timeout=8.0)
        out = [dict(x) for x in items or [] if isinstance(x, dict)]
        out.sort(key=lambda x: (-float(x.get("last_played") or 0), str(x.get("name") or "").lower()))
        return out

    async def get_launch_options(self, appid: Any) -> dict[str, Any]:
        """Read current launch options and compat info for an installed Steam app or shortcut."""
        appid = self._check_appid(appid)
        try:
            res = await self._js(_JS_GET_LAUNCH_OPTIONS, appid=appid)
        except SteamError as exc:
            if exc.status == 502 and "App not found" in exc.message:
                raise FileError(404, "Game not found in Steam") from exc
            raise
        if not isinstance(res, dict):
            raise FileError(502, "Unexpected Steam response")
        res = dict(res)
        res["is_proton"] = await asyncio.to_thread(self._is_proton_app, appid, str(res.get("compat_tool") or ""))
        res["running"] = await asyncio.to_thread(app_running, appid, self.proc_dir)
        return res

    async def set_launch_options(self, appid: Any, launch_options: Any) -> dict[str, Any]:
        """Validate and write launch options live via Steam CEF."""
        appid = self._check_appid(appid)
        try:
            clean = validate_launch_options(launch_options)
        except ValueError as exc:
            raise FileError(400, str(exc)) from exc
        async with self._lock:
            if self._owning_job(appid) is not None:
                raise FileError(409, "An installer or prefix run is currently using this game: finish or abort it first")
            try:
                res = await self._js(_JS_SET_LAUNCH_OPTIONS, appid=appid, launch_options=clean)
            except SteamError as exc:
                if exc.status == 502 and "App not found" in exc.message:
                    raise FileError(404, "Game not found in Steam") from exc
                raise
        if not isinstance(res, dict):
            raise FileError(502, "Unexpected Steam response")
        res = dict(res)
        res["is_proton"] = await asyncio.to_thread(self._is_proton_app, appid, str(res.get("compat_tool") or ""))
        res["running"] = await asyncio.to_thread(app_running, appid, self.proc_dir)
        self.logger.info("Updated launch options for Steam app %s", appid)
        return {"ok": True, "app": res}
