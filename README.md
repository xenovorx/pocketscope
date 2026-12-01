# PocketScope

Open-source Decky Loader plugin and embedded LAN mobile PWA for Gamescope / SteamOS / CachyOS Handheld devices. Pair a phone over Wi-Fi via QR code in the Quick Access Menu to manage files, extract archives, monitor hardware telemetry with zero idle overhead, and send remote input without leaving Game Mode.

## Development

Requirements: Node.js + `pnpm`, and Python 3.12+ with `aiohttp` (for local unit tests; Decky Loader bundles Python + `aiohttp` at runtime).

```bash
pnpm install
pnpm run typecheck
pnpm run build
```

Run unit tests:

```bash
python3 -m unittest discover -s tests -v
```

## License

GNU General Public License v3.0 or later (`GPL-3.0-or-later`). See [LICENSE](LICENSE).
