# Kids Guard Windows probe (proof of concept, no Apple software)

This tests whether a plain Windows PC, with **no Apple software**, can pair an iPhone once and then read
WhatsApp from a Wi-Fi backup, **with no static IP**. It shows counts only and never message text.

How it works: for the one-time USB pairing it adds the Microsoft-signed **libusb-win32** filter driver to
the iPhone (steps adapted from [iphone-usb-reverse-tethering-windows](https://github.com/0xaander/iphone-usb-reverse-tethering-windows))
and runs its own small usbmuxd (`kgmux.py`, protocol per libimobiledevice/usbmuxd). Step 5 removes the
driver again. Wi-Fi scans find the phone by Bonjour and need no driver.

1. Download `KidsGuardProbe.exe` from the latest "Windows probe exe" run in GitHub Actions (Artifacts).
2. Run it. If Windows says "Windows protected your PC": **More info**, then **Run anyway** (unsigned exe).
3. Plug in the iPhone and unlock it. Choose **1** (Check), **2** (Install USB driver: click Yes on the admin prompt),
   then **3** (Pair: tap **Trust** on the phone).
4. Choose **5** (Remove USB driver), unplug, keep the phone on the same Wi-Fi, choose **4** (Scan). Allow the firewall prompt.
5. Choose **6**. Send back `probe-report.txt` (next to the exe).

While the driver is installed, photo import over USB from that iPhone doesn't work. Step 5 restores it.
Everything else lives in `%LOCALAPPDATA%\KidsGuardProbe`; delete it to undo. On the phone,
Settings > General > Transfer or Reset > Reset > Reset Location & Privacy removes the trust.

## Kids Guard for Windows (all-in-one app, v0.4.0)

`KidsGuard.exe` (download: releases/app-latest) runs quietly and opens its page at http://127.0.0.1:8765.

- **Phones**: add a kid's iPhone (plug in, Start, tap Trust; the USB driver installs once with one admin prompt),
  rename, remove, scan now. The app makes and keeps the backup password (Windows DPAPI), or uses the phone's existing one.
  A phone already paired by the probe can be used without USB.
- **Alerts**: flagged messages (groups + private, sent + received) and scan summaries, kept 30 days.
- **Rules**: built-in categories from rules.yml plus the parent's own words and categories.
- **Settings**: engine = word rules / rules + AI second look / AI reads every message (Gemini, Claude or OpenAI, own key);
  nightly scan time (failed scans retry every 30 min, 4 times); start with Windows; optional Telegram copy.

The page only answers on 127.0.0.1, and changes need a header other websites can't send.
Code: `kg_app.py` (server, jobs, schedule, check), `kg_store.py`, `kg_ai.py`, `web/index.html`. Tests: `test_kg_app.py`.
