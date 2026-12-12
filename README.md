# PocketScope

A [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader) plugin that turns your phone into a companion for a Game Mode console (Steam Deck, SteamOS, CachyOS Handheld and other Gamescope sessions). Scan a QR code in the Quick Access Menu and your phone's browser gets:

- **Files**: browse the console, upload files and **Save to phone** in the other direction, make folders, rename, **Move to…** another folder or drive (to another drive it copies first, with progress and Cancel, and removes the original only once the copy is complete), delete, and extract `.zip`, `.tar.*`, `.7z` and `.rar` archives. Made safe for people new to Linux: hidden (dot) files stay out of sight unless you turn on *Show hidden files* in ⚙ Settings, folders Steam or Decky need (`homebrew`, Steam and its libraries, `.config`, `.ssh`, Flatpak…) are locked against rename, move and delete, and **Delete** moves things to the Trash (the freedesktop one, so Desktop Mode's file manager can restore them too) with **Undo**; *Delete permanently* frees the space, and ⚙ Settings shows the trash size with **Empty trash**.
- **Downloads** (**Get from link** in Files): paste a link, pick a `.torrent` (from the phone or one already on the console) or paste a magnet, choose the folder, and the console downloads it itself. Pause and resume, pick which files of a torrent you want, optionally unpack archives afterwards and delete them, cap the speed, and let PocketScope slow downloads down automatically while a game runs.
- **Jobs**: long tasks (archive extraction, downloads, moves to another drive) run on the console with live progress, a log and Cancel. They keep going when the phone locks or the page closes, and while a job runs PocketScope holds a logind idle inhibitor (`systemd-inhibit --what=idle`), released as soon as the last job ends.
- **Add a game or app** (the big button on Home): one step-by-step flow for **a game you downloaded** (a ready-to-play folder or a Windows installer), an **AppImage or Linux port from a link** (GitHub, GitLab, Codeberg or a direct link), an app **from Flathub**, or **downloading a game first**. A Windows `setup.exe` runs with Proton on the console while you click through it on the TV or with the arrow keys on the phone; when it closes, PocketScope finds the game file, cleans up the name (`Hades.II.v1.0.Build.1234-RUNE` → *Hades II*), picks a cover (with your own SteamGridDB API key) and adds it to Steam, keeping the prefix the installer filled. The Steam library updates at once (no Steam restart), and no Heroic or other launcher is needed.
- **Library**: **Games** shows your non-Steam shortcuts as covers with **Play**, **Change cover**, **Rename** and, under *Advanced*, **Open the game's Windows files (C: drive)**, **Run a patch or redistributable** inside the game's prefix, and **Remove from Steam**. **Apps** lists AppImages and ports PocketScope installed (Check updates, Update with a one-tap **Roll back**, Add to Steam, Remove to the Trash), AppImages managed elsewhere (e.g. Gear Lever, left alone unless you adopt them) and your Flatpaks (Update, **Folder access** for SD cards and other drives, Add to Steam, Uninstall keeping the app's data unless you tick it). System Flatpaks are shown read-only; on NVIDIA, a missing Flatpak GL driver runtime is flagged with a one-tap fix.
- **Monitor**: live CPU, GPU, VRAM, RAM, fans, drive temperatures, storage and battery. Sensors are only read while a phone has this tab open, so an unwatched console pays nothing.
- **Input**: type text into Steam or a game, set the console clipboard (any language or emoji) and paste it, quick keys (Esc, arrows, Alt+Enter, F1–F12…), a touch trackpad, and **Launch Options**: compose a game's Steam launch options on the phone (saved presets included) and write them straight to a Steam or non-Steam game, or type them into a text box.

Nothing to install on the phone: it is a web page served by the console over your Wi-Fi (or Tailscale).

| Home | Add a game or app | Files | Monitor | Input |
|---|---|---|---|---|
| ![Home tab](assets/screenshots/status.png) | ![Add a game or app](assets/screenshots/add.png) | ![Files tab](assets/screenshots/files.png) | ![Monitor tab](assets/screenshots/monitor.png) | ![Input tab](assets/screenshots/input.png) |

*(Screenshots are rendered from demo data.)*

## Install

PocketScope is distributed as a release zip, not through the Decky Plugin Store.

1. Download `pocketscope-vX.Y.Z.zip` from the [Releases](../../releases) page, or copy its URL.
2. On the console: **Quick Access Menu → Decky → ⚙ (settings) → General → Developer mode** on.
3. In the new **Developer** page: **Install Plugin from ZIP File** (pick the downloaded zip) or **Install Plugin from URL** (paste the release asset URL).
4. Open PocketScope in the Quick Access Menu and scan the QR code with your phone.

To uninstall, use Decky's plugin list.

### Updates

From v0.3.1 on, PocketScope can update itself. When **Check for updates automatically** is on (the default; the switch is in the phone app's ⚙ Settings), it asks github.com once each time it starts whether a newer release exists, using the `releases/latest` redirect (no GitHub API calls, nothing about your console is sent). When one does, the console shows a toast, the phone app's ⚙ gets a dot, and the panel's **Updates** section offers **Update to vX.Y.Z**; **Check for Updates** there asks again at any time. Tapping Update downloads the release zip, checks it against the release's `SHA256SUMS` and only then hands the checked file to Decky, which asks you to confirm. Your settings and paired phones are kept. Update is refused while a game or a job runs, and for a release without `SHA256SUMS`. Prereleases (`-dev`, `-rc` tags) are never offered. Older versions (v0.3.0 and earlier) have no updater: install the newer zip once the same way as above.

## Pairing and security

- The console listens on TCP **8795** (changeable in the panel) on all interfaces, so phones on the same network can connect. The panel lets you pick which address the QR code uses (LAN or Tailscale).
- The QR code holds a random 256-bit pairing token. Opening it sets an `HttpOnly` session cookie and removes the token from the address bar. Every page, API call and WebSocket needs that cookie; state-changing requests and the WebSocket also need a same-origin `Origin`.
- **Rotate token / Disconnect all** in the panel signs out every paired phone. An optional 4-digit PIN (rate-limited) lets a phone pair without the QR code.
- It is plain HTTP. Use it on networks you trust, or over Tailscale.
- **Downloads** accept only `http://`/`https://` links and refuse the console's own loopback addresses (checked on every redirect and at DNS time). Query strings and passwords in links, and tracker URLs in magnets, are left out of job titles and logs; job logs are private to your user (`0700`/`0600`). Torrent paths are checked before anything is written, and files land in a hidden staging folder until they are complete. `aria2c` runs only while a torrent does, listens on `127.0.0.1` with a random secret that is never on its command line, and stops about a minute after the last torrent (or with the plugin). Seeding is off by default.
- **Steam games** talk to Steam's own UI through the same local Chromium debug port Decky uses; PocketScope never edits `shortcuts.vdf`. Windows shortcuts keep `LD_PRELOAD` (the Steam overlay needs it); clearing it is an opt-in for native Linux games only. A SteamGridDB API key is stored in the plugin's private (`0600`) settings file, is never sent back to the phone or written to logs, and artwork is only downloaded from SteamGridDB's own HTTPS hosts (PNG/JPEG, size-capped).
- **AppImages and Flatpaks**: release lookups go to GitHub/GitLab/Codeberg only when you ask (no background polling; PocketScope's own update check is the one automatic lookup, see *Updates*). A downloaded AppImage is checked for an x86-64 ELF + AppImage signature **without running it**, installed under a stable name (so Steam shortcuts survive updates) and keeps the previous version as `.prev` for Roll back; updates are refused while the app or a game runs. Flatpaks are installed, updated and removed in the **user** installation only (`flatpak --user`, never polkit or sudo); app IDs are checked before they reach `flatpak`, folder access is granted only to a folder you browse to (never Home itself or `/`), and a Flatpak's Steam shortcut never gets a Proton version.
- The plugin runs as your normal user (`flags: []`), never as root, so uploaded and extracted files belong to you. File access is limited to your home folder and mounted drives (`/run/media/<user>`, `/mnt`); symlink and `..` escapes are blocked and archive members are checked before anything is extracted.

## Requirements and distro notes

- Decky Loader 3.x (plugin API v2). The backend uses only Python's standard library plus the `aiohttp` that Decky already ships.
- **Firewall**: if your distro runs one (for example `firewalld`), allow TCP 8795 from your LAN, e.g. `sudo firewall-cmd --permanent --add-port=8795/tcp && sudo firewall-cmd --reload`.
- **Torrents and magnets** need `aria2c`: release zips ship a static build in `bin/` (see `THIRD_PARTY_NOTICES.md`); a system `aria2c` works too. Link downloads need nothing extra. Magnets download every file (the list only arrives from peers); `.torrent` files let you pick.
- **Archives**: `.zip` and `.tar.*` work everywhere. `.7z` needs `7z` or `bsdtar`, `.rar` needs `unrar` or `bsdtar`.
- **Telemetry**: Intel (`coretemp`) and AMD (`k10temp`, `zenpower`) CPUs; AMD GPUs through sysfs (APUs such as the Steam Deck's included); NVIDIA through `nvidia-smi` when it is installed. A runtime-suspended NVIDIA GPU on a hybrid laptop is shown as asleep instead of being woken every second. On motherboard sensor chips a fan is flagged as stopped only after it has been seen spinning, so empty headers stay quiet; a handheld's or laptop's own fan (e.g. the Steam Deck's) may stop at idle and is never flagged.
- **Input** uses `/dev/uinput`. Steam's udev rules normally give the logged-in user access; if not, the Input tab says so. **Type** sends US-keyboard key presses, so it expects a US layout; use **Paste** for anything else.
- **Flatpaks** need `flatpak` (SteamOS and most handheld distros ship it); PocketScope adds the user `flathub` remote on request. The first app may pull a runtime into your home folder, so check the free space on a full Steam Deck.
- **Steam games** need Steam running (Game Mode or desktop). Proton versions are Steam's own list. Changing a shortcut's Proton version in Steam deletes its prefix, so after an installer PocketScope only repoints the shortcut and never touches the tool. Installers that unpack to `Z:\` or a Linux path: use "Look in another folder" in **Pick the game file**.
- **Clipboard** is set through Steam's own Big Picture window (via the local Chromium debug port that Decky already uses), so it works in Game Mode without extra tools, and under Gamescope it reaches games too. `wl-copy`, `xclip` or `xsel` are used as fallbacks when installed.
- Tested on CachyOS Handheld Edition (Intel + NVIDIA desktop) and a Steam Deck OLED (SteamOS 3.9, AMD).

## Development

Needs Node.js, `pnpm` (Decky's builder uses pnpm 12) and Python 3.

```sh
pnpm install --frozen-lockfile
pnpm run typecheck && pnpm run build                 # -> dist/index.js
python3 -m venv .venv && .venv/bin/pip install aiohttp
.venv/bin/python -m unittest discover -s tests -v   # backend tests
python3 scripts/fetch_aria2c.py                      # -> bin/aria2c (static, SHA-256 pinned; optional)
python3 scripts/package.py                           # -> out/pocketscope-v<version>.zip + out/SHA256SUMS
.venv/bin/python scripts/screenshots.py              # re-render the README screenshots (needs chromium)
```

| Path | What |
|---|---|
| `src/` | Quick Access Menu panel (React, `@decky/ui`) with the QR code |
| `main.py` | Decky entry point (`_main`, `_unload`, the panel's RPC calls) |
| `py_modules/pocketscope/` | Backend: `server.py` (aiohttp), `auth.py`, `files.py`, `archives.py`, `jobs.py`, `downloads.py`, `telemetry.py`, `uinput_hid.py`, `clipboard.py`, `steam_cef.py`, `steam_games.py`, `steamgriddb.py`, `launch_options.py`, `releases.py` + `apps.py` (AppImages and ports), `flatpaks.py`, `updater.py` (self-update), `net.py` |
| `defaults/pwa/` | The phone web app (plain HTML/CSS/JS, no build step). Decky's packager copies `defaults/*` to the plugin root, so it ships as `pwa/` |
| `tests/` | `unittest` suite with fixture `/proc` and `/sys` trees and a mocked `/dev/uinput` |
| `scripts/` | Release zip builder, screenshot renderer, static `aria2c` fetcher |

The release zip has the same layout as `decky plugin build`: `LICENSE`, `README.md`, `main.py`, `package.json`, `plugin.json`, `dist/`, `bin/` (mode 0755), `py_modules/` and the contents of `defaults/`.

**Releasing:** set the version in `package.json` and `py_modules/pocketscope/__init__.py`, commit, and push a tag `vX.Y.Z`. The *Release* workflow runs the tests, builds the zip and `SHA256SUMS` and publishes the release; tags with a `-` (`v0.4.0-dev.1`) become prereleases. Never replace a zip under a tag that is already published: bump the version instead (installed copies check the zip against `SHA256SUMS`).

## How this was made

PocketScope was written with substantial help from AI coding assistants (Google Gemini and Anthropic Claude), directed, reviewed and tested on real hardware by the maintainer. Bug reports and code reviews are welcome.

## License

GPL-3.0-or-later; see `LICENSE`. Third-party code in the frontend bundle is listed in `defaults/THIRD_PARTY_NOTICES.md` (shipped as `THIRD_PARTY_NOTICES.md` in the zip).
