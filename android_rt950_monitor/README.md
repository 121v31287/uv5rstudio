# Radtel RT-950 Pro — Android BLE ACARS & APRS Bedroom Monitor

Stream live **ACARS** and **APRS** packets from your **Radtel RT-950 Pro (Ferrite)** in another room directly to your Android phone over Bluetooth Low Energy (`BLE` GATT Service `0xFFE0`, advertised as `"walkie-talkie"`).

## Why `"walkie-talkie"` Doesn't Show in Android's Normal Bluetooth Settings
The RT-950 Pro's built-in Bluetooth chip uses **BLE GATT (`0xFFE0` / `0xFFE1` / `0xFF31`)** rather than standard Classic Bluetooth pairing. Android's system Bluetooth menu hides raw BLE UART peripherals unless an app scans specifically for UUID `0000ffe0-0000-1000-8000-00805f9b34fb`.

## Quick Start (Works Tonight in Android Chrome)
1. Enable **Bluetooth** on your **Radtel RT-950 Pro** and tune to your ACARS (`131.550` / `131.725` MHz) or APRS (`144.390` MHz) channel.
2. Open **`android_rt950_monitor/index.html`** in **Chrome on Android** (via GitHub Pages or `python3 -m http.server 8080` on your LAN).
3. Tap **Connect to `"walkie-talkie"` (BLE)** — the app automatically filters on `0xFFE0`, sends the `0xFF31` unlock packet (`????\x02` + 15 random bytes), and streams decoded **ACARS** & **APRS** cards in dark mode.
4. Tap **⋮ → Add to Home screen** in Android Chrome to install it as a full-screen bedside app.
