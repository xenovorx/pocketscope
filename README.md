# PocketScope

A [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader) plugin that turns your phone into a companion for a Game Mode console (Steam Deck, SteamOS, CachyOS Handheld and other Gamescope sessions). Scan a QR code in the Quick Access Menu and your phone's browser gets:

- **Files**: browse the console, upload files and **Save to phone** in the other direction, make folders, rename, delete, and extract `.zip`, `.tar.*`, `.7z` and `.rar` archives. Made safe for people new to Linux: hidden (dot) files stay out of sight unless you turn on *Show hidden files* in ⚙ Settings, folders Steam or Decky need (`homebrew`, Steam and its libraries, `.config`, `.ssh`, Flatpak…) are locked against rename and delete, and **Delete** moves things to the Trash (the freedesktop one, so Desktop Mode's file manager can restore them too) with **Undo**; *Delete permanently* frees the space, and ⚙ Settings shows the trash size with **Empty trash**.
- **Downloads** (**Get from link** in Files): paste a link, pick a `.torrent` (from the phone or one already on the console) or paste a magnet, choose the folder, and the console downloads it itself. Pause and resume, pick which files of a torrent you want, optionally unpack archives afterwards and delete them, cap the speed, and let PocketScope slow downloads down automatically while a game runs.
- **Jobs**: long tasks (archive extraction, downloads) run on the console with live progress, a log and Cancel. They keep going when the phone locks or the page closes, and while a job runs PocketScope holds a logind idle inhibitor (`systemd-inhibit --what=idle`), released as soon as the last job ends.
- **Steam games**: add a game folder, `.exe`, AppImage or `.sh` to Steam as a non-Steam shortcut from **Files** (PocketScope picks the likely executable and lets you choose the Proton version). A Windows `setup.exe` runs with Proton first (the box is ticked when PocketScope spots an installer); when it closes, a *Needs you* bar on every tab leads to **Pick the game file**, and the same shortcut keeps the prefix the installer filled. Game names come out clean (`Hades.II.v1.0.Build.1234-RUNE` → *Hades II*). From the Home tab's Steam games: **Open the game's Windows files (C: drive)** in Files, run a patch or redistributable inside a game's prefix (under *Advanced*), and, with your own SteamGridDB API key, pick artwork. No Heroic or other launcher needed, and the library updates at once (no Steam restart).
- **Monitor**: live CPU, GPU, VRAM, RAM, fans, drive temperatures, storage and battery. Sensors are only read while a phone has this tab open, so an unwatched console pays nothing.
- **Input**: type text into Steam or a game, set the console clipboard (any language or emoji) and paste it, quick keys (Esc, arrows, Alt+Enter, F1–F12…), and a touch trackpad.

Nothing to install on the phone: it is a web page served by the console over your Wi-Fi (or Tailscale).

| Home | Files | Monitor | Input |
|---|---|---|---|
| ![Home tab](assets/screenshots/status.png) | ![Files tab](assets/screenshots/files.png) | ![Monitor tab](assets/screenshots/monitor.png) | ![Input tab](assets/screenshots/input.png) |

*(Screenshots are rendered from demo data.)*

## Install

PocketScope is distributed as a release zip, not through the Decky Plugin Store.

1. Download `pocketscope-vX.Y.Z.zip` from the [Releases](../../releases) page, or copy its URL.
2. On the console: **Quick Access Menu → Decky → ⚙ (settings) → General → Developer mode** on.
3. In the new **Developer** page: **Install Plugin from ZIP File** (pick the downloaded zip) or **Install Plugin from URL** (paste the release asset URL).
4. Open PocketScope in the Quick Access Menu and scan the QR code with your phone.

To update, install the newer zip the same way. To uninstall, use Decky's plugin list.

## Pairing and security

- The console listens on TCP **8795** (changeable in the panel) on all interfaces, so phones on the same network can connect. The panel lets you pick which address the QR code uses (LAN or Tailscale).
- The QR code holds a random 256-bit pairing token. Opening it sets an `HttpOnly` session cookie and removes the token from the address bar. Every page, API call and WebSocket needs that cookie; state-changing requests and the WebSocket also need a same-origin `Origin`.
- **Rotate token / Disconnect all** in the panel signs out every paired phone. An optional 4-digit PIN (rate-limited) lets a phone pair without the QR code.
- It is plain HTTP. Use it on networks you trust, or over Tailscale.
- **Downloads** accept only `http://`/`https://` links and refuse the console's own loopback addresses (checked on every redirect and at DNS time). Query strings and passwords in links, and tracker URLs in magnets, are left out of job titles and logs; job logs are private to your user (`0700`/`0600`). Torrent paths are checked before anything is written, and files land in a hidden staging folder until they are complete. `aria2c` runs only while a torrent does, listens on `127.0.0.1` with a random secret that is never on its command line, and stops about a minute after the last torrent (or with the plugin). Seeding is off by default.
- **Steam games** talk to Steam's own UI through the same local Chromium debug port Decky uses; PocketScope never edits `shortcuts.vdf`. Windows shortcuts keep `LD_PRELOAD` (the Steam overlay needs it); clearing it is an opt-in for native Linux games only. A SteamGridDB API key is stored in the plugin's private (`0600`) settings file, is never sent back to the phone or written to logs, and artwork is only downloaded from SteamGridDB's own HTTPS hosts (PNG/JPEG, size-capped).
- The plugin runs as your normal user (`flags: []`), never as root, so uploaded and extracted files belong to you. File access is limited to your home folder and mounted drives (`/run/media/<user>`, `/mnt`); symlink and `..` escapes are blocked and archive members are checked before anything is extracted.

## Requirements and distro notes

- Decky Loader 3.x (plugin API v2). The backend uses only Python's standard library plus the `aiohttp` that Decky already ships.
- **Firewall**: if your distro runs one (for example `firewalld`), allow TCP 8795 from your LAN, e.g. `sudo firewall-cmd --permanent --add-port=8795/tcp && sudo firewall-cmd --reload`.
- **Torrents and magnets** need `aria2c`: release zips ship a static build in `bin/` (see `THIRD_PARTY_NOTICES.md`); a system `aria2c` works too. Link downloads need nothing extra. Magnets download every file (the list only arrives from peers); `.torrent` files let you pick.
- **Archives**: `.zip` and `.tar.*` work everywhere. `.7z` needs `7z` or `bsdtar`, `.rar` needs `unrar` or `bsdtar`.
- **Telemetry**: Intel (`coretemp`) and AMD (`k10temp`, `zenpower`) CPUs; AMD GPUs through sysfs (APUs such as the Steam Deck's included); NVIDIA through `nvidia-smi` when it is installed. A runtime-suspended NVIDIA GPU on a hybrid laptop is shown as asleep instead of being woken every second. A fan is flagged as stopped only after it has been seen spinning, so empty motherboard headers stay quiet.
- **Input** uses `/dev/uinput`. Steam's udev rules normally give the logged-in user access; if not, the Input tab says so. **Type** sends US-keyboard key presses, so it expects a US layout; use **Paste** for anything else.
- **Steam games** need Steam running (Game Mode or desktop). Proton versions are Steam's own list. Changing a shortcut's Proton version in Steam deletes its prefix, so after an installer PocketScope only repoints the shortcut and never touches the tool. Installers that unpack to `Z:\` or a Linux path: use "Look in another folder" in **Pick the game file**.
- **Clipboard** is set through Steam's own Big Picture window (via the local Chromium debug port that Decky already uses), so it works in Game Mode without extra tools, and under Gamescope it reaches games too. `wl-copy`, `xclip` or `xsel` are used as fallbacks when installed.
- Tested on CachyOS Handheld Edition (Intel + NVIDIA desktop). Steam Deck (SteamOS) testing is in progress.

## Development

Needs Node.js, `pnpm` (Decky's builder uses pnpm 12) and Python 3.

```sh
pnpm install --frozen-lockfile
pnpm run typecheck && pnpm run build                 # -> dist/index.js
python3 -m venv .venv && .venv/bin/pip install aiohttp
.venv/bin/python -m unittest discover -s tests -v   # backend tests
python3 scripts/fetch_aria2c.py                      # -> bin/aria2c (static, SHA-256 pinned; optional)
python3 scripts/package.py                           # -> out/pocketscope-v<version>.zip
.venv/bin/python scripts/screenshots.py              # re-render the README screenshots (needs chromium)
```

| Path | What |
|---|---|
| `src/` | Quick Access Menu panel (React, `@decky/ui`) with the QR code |
| `main.py` | Decky entry point (`_main`, `_unload`, the panel's RPC calls) |
| `py_modules/pocketscope/` | Backend: `server.py` (aiohttp), `auth.py`, `files.py`, `archives.py`, `jobs.py`, `downloads.py`, `telemetry.py`, `uinput_hid.py`, `clipboard.py`, `steam_cef.py`, `steam_games.py`, `steamgriddb.py`, `net.py` |
| `defaults/pwa/` | The phone web app (plain HTML/CSS/JS, no build step). Decky's packager copies `defaults/*` to the plugin root, so it ships as `pwa/` |
| `tests/` | `unittest` suite with fixture `/proc` and `/sys` trees and a mocked `/dev/uinput` |
| `scripts/` | Release zip builder, screenshot renderer, static `aria2c` fetcher |

The release zip has the same layout as `decky plugin build`: `LICENSE`, `README.md`, `main.py`, `package.json`, `plugin.json`, `dist/`, `bin/` (mode 0755), `py_modules/` and the contents of `defaults/`.

## How this was made

PocketScope was written with substantial help from AI coding assistants (Google Gemini and Anthropic Claude), directed, reviewed and tested on real hardware by the maintainer. Bug reports and code reviews are welcome.

## License

GPL-3.0-or-later; see `LICENSE`. Third-party code in the frontend bundle is listed in `defaults/THIRD_PARTY_NOTICES.md` (shipped as `THIRD_PARTY_NOTICES.md` in the zip).
