# Arils — Multi-Platform AI Agent Automation

![aria logo](./logo-512.png)

A single-file AI agent that drives your computer or phone. It reads the screen,
taps, types, launches apps, sends messages and runs system commands — on
**Android**, **Windows**, **macOS** and **Linux** — and it asks for confirmation
before doing anything that could harm the device.

On Android it can operate through either **root** (`su`) or **wireless
debugging ADB**; on desktop platforms it runs directly on the host system.

Everything lives in one file per platform.

## Supported platforms

| Platform | Entry point | Notes |
| --- | --- | --- |
| Android 11+ (API 30+) | `app.py` | Runs inside [Termux](https://f-droid.org/packages/com.termux/); root or wireless ADB |
| Windows | 
| macOS | 
| Linux | 

## Requirements

- **All platforms:** Python 3, an API key for DeepSeek or an OpenAI-compatible provider.
- **Android:** Android 11 or newer (API level 30+) — the app checks and warns below that. [Termux](https://f-droid.org/packages/com.termux/) from F-Droid (not Play).
  - For non-root devices: `pkg install android-tools` (provides `adb`).
  - Optional, for SMS / notifications / clipboard: `pkg install termux-api` plus the Termux:API app from F-Droid.

---

## Installation

```bash
git clone https://github.com/aycodewith-tech/arils-termux.git
cd arils-termux

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt   # or: pip install requests

# Optional extras
pip install aiohttp beautifulsoup4 playwright
playwright install chromium
```

---

## Running

### Android

```sh
python3 app.py --web            # start the local web UI (opened in the browser)
python3 app.py --headless --input "open settings and tell me the battery level"
python3 app.py --selftest       # offline self-test, no device needed
python3 app.py --pair 12345 654321   # pair, then:
python3 app.py --connect 5555
```


The same flags (`--web`, `--headless --input "..."`, `--selftest`) are accepted
on every platform entry point.

The web UI opens in your browser automatically and installs a shortcut the first
time so you can launch it from the home screen.

---

## Connecting an Android device

Aria detects root, wireless ADB or neither, and the status badge in the web UI
shows which. Both paths can be used from the **Connect device** panel. This
section applies to Android only — desktop platforms are ready as soon as they
start.

### Root

If Termux has been granted superuser access, Aria uses it directly — no pairing
needed. A **Check root** button reports exactly what `su -c id` said if it was
denied ("grant the Termux superuser prompt on your phone").

### Wireless debugging (non-root)

On-device only, no PC required:

1. Settings → Developer options → **Wireless debugging** → on.
2. Tap **Pair device with pairing code** — note the port and the 6-digit code.
3. Enter the pairing port and code in the Connect device panel → **Pair**.
4. Tap **Done**, note the debug port shown on the Wireless debugging screen.
5. Enter that debug port → **Connect**.

Or from a Termux shell:

```sh
adb pair localhost:<pairing_port>        # the port after the IP
adb connect localhost:<debug_port>
```

Once connected, `adb shell input tap/swipe/text`, `adb exec-out screencap -p`
and `adb shell am start -n <pkg>/<activity>` all work through the shell UID, so
the agent can drive apps and read the screen. Pairing is per-session — re-pair
if the device restarts or you turn wireless debugging off.

---

## Settings

Stored in `~/.aria/settings.json`, editable in the web UI, and shared across all
platforms.

| key | default | meaning |
| --- | --- | --- |
| `max_rounds` | 40 | max agent turns in a normal run |
| `long_term_max_rounds` | 200 | max turns when long-term mode is on |
| `auto_confirm` | false | auto-approve routine actions (privileged tools always still ask) |
| `dry_run` | false | plan actions without executing them |
| `supervisor` | — | model used to supervise long runs |

---

## What it can do

Tools are exposed to the model by name and grouped as: discover the device
(which device, mode, screen state), read the screen (`ui_dump` via `uiautomator`
on Android), input (`tap`, `swipe`, `text`, `key`), apps (launch, list, install,
uninstall, clear data), files (list, read, write), communication (SMS,
notifications, clipboard), network (wifi/airplane state), power (wake, lock,
reboot) and shell (`su` or `adb shell` on Android, native shell on desktop).

Some tools are platform-specific — for example root/`su`, wireless ADB,
`uiautomator`, SMS and airplane mode are Android-only, while desktop platforms
expose the equivalent native input, app and shell controls for their OS.

Every action that touches private data or device state goes through a
confirmation gate: the agent states what it is about to do and why, and waits.
Privileged tools (`install_app`, `uninstall_app`, `clear_app_data`, `reboot`,
`wifi_toggle`, `airplane_toggle`) always ask, even with auto-confirm on.

## Plugins and scheduling

- Drop a `.py` file into `~/.aria/plugins/` to add tools; the agent can also
  install plugins for itself. Each plugin declares its tools and is loaded on
  the next start. Plugins are shared across platforms.
- Schedules are saved in `schedules.json` and run by a background thread while
  the app is running.

## Known limits

- The Android root branch and the wireless-debugging handshake were never
  exercised on a real device during development — only the non-device parts were
  tested.
- Schedules are wall-clock only: they do not survive a reboot and a missed
  window is skipped, not fired late.
- `auto_confirm` auto-approves routine UI actions only; privileged tools always
  prompt.
- On Android 11+, `uiautomator dump` prefers `/data/local/tmp/` and falls back
  to `/sdcard/`; some ROMs block one or the other.
- Desktop platform drivers (`win.py`, `mac.py`, `lin.py`) mirror the Android
  tool set, but their OS-specific tools behave differently per platform.

## Licence

MIT — see [LICENSE](LICENSE).
