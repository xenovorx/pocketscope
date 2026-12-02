# Third-party notices

PocketScope is licensed under GPL-3.0-or-later (see `LICENSE`). The built
frontend bundle `dist/index.js` includes code from the packages below. The
Python backend uses only the Python standard library and the `aiohttp` that
Decky Loader already ships. Release zips may also carry a static `aria2c`
(below) for torrent and magnet downloads.

## @decky/api — LGPL-2.1

Decky Loader frontend API (`@decky/api`), Copyright (c) the Steam Deck
Homebrew team. Licensed under the GNU Lesser General Public License v2.1.
Source: https://github.com/SteamDeckHomebrew/loader-api

`@decky/ui` is used at build time for types and is provided by Decky Loader
at runtime; it is not copied into the bundle.

## uqr — MIT

QR code encoder (`uqr`), https://github.com/unjs/uqr

```
MIT License

Copyright (c) Project Nayuki
Copyright (c) 2023 Anthony Fu <https://github.com/antfu>

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## aria2 — GPL-2.0-or-later (with the OpenSSL linking exception)

`bin/aria2c` (when present) is an unmodified static build of aria2,
https://aria2.github.io/ (source: https://github.com/aria2/aria2), Copyright
(c) Tatsuhiro Tsujikawa and contributors, licensed under the GNU General
Public License version 2 or later, with an exception that permits linking with
OpenSSL. The static binary comes from https://github.com/abcfy2/aria2-static-build
(release 1.37.0, `aria2-x86_64-linux-musl_static.zip`, SHA-256
`e0a09b12ef67f35f8a8e4fdddbec851d235b7c31da549d0578bff459032b499a`), which
statically links OpenSSL, zlib-ng, xz, libiconv, libxml2 and the other libraries
listed with their sources in that release's build notes. PocketScope only runs it as a
separate program over its local RPC port.
