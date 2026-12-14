## Screenshots

<table>
  <tr>
    <td><strong>1. Theme Editor</strong><br><img src="theme_editor.png" width="420"></td>
    <td><strong>2. Safe Flasher</strong><br><img src="flash_studio.png" width="420"></td>
  </tr>
  <tr>
    <td><strong>3. Codeplug &amp; Channel Clone</strong><br><img src="codeplug_clone.png" width="420"></td>
    <td><strong>4. Boot Logo Uploader</strong><br><img src="boot_logo.png" width="420"></td>
  </tr>
</table>

# UV-5R Mini Standalone Theme & Flash Studio

A single-file Python GUI studio for customizing the 6 built-in RGB565 color themes and safely flashing firmware on **Baofeng UV-5R Mini (Hardware V1.7)** radios—including **NRFB V0.05 (Mini 5)**, **NRFB V0.04**, and **NRF V0.27**.

## Features
- **100% Standalone Single File (`uv5r_standalone.py`):** Includes built-in JieLi `.ufw` encryption/decryption, nested CRC-16 recalculation, `.patch.json` patching, emulated dry-run verification, and the serial bootloader flasher—no external `.py` dependencies required.
- **Channel-Mode Theme Studio (Tab 1):** Edit all 6 theme slots (25 RGB565 colors each) with live 16-bit LCD preview, linked Channel-Mode palette groups, and reusable `.json` presets.
- **Two-Stage Safe Flasher (Tab 2):** Mandatory `--port emu` dry-run verification unlocks live serial flashing only after all container, CRC, and update-mode checks pass.

## Requirements
- Python 3.8+ with `tkinter` and `pyserial` (`sudo apt install -y python3-tk python3-serial` on Ubuntu/Debian)
- Your radio's matching stock `.ufw` (`stock-nrfb-v0.05.ufw`, `stock-nrfb-v0.04.ufw`, or `stock-nrf-v0.27.ufw`) and MM9PDY `.patch.json` file in the same directory.

## Usage
1. Run `python3 uv5r_standalone.py`
2. Select your radio variant in the top bar, customize your themes in **Tab 1**, and click **Export & Send to Flasher ->**.
3. Run **Step 1: Run Dry-Run Test (`--port emu`)**.
4. Put the radio in `UPDATE...` mode (Power OFF -> Hold **PTT-A + `=`** -> Power ON), click **Refresh Ports**, and click **Step 2: Flash Radio Now**.

## Windows Quick Start (No Terminal Needed)
* **Option A (Prebuilt `.exe`):** Download `UV5R_Studio.exe` from the [Releases](../../releases) page, place it in a folder with your stock `.ufw` and MM9PDY `.patch.json` files, and double-click to run.
* **Option B (Python Launcher):** Download the repository, ensure Python 3 is installed, and double-click `Launch_UV5R_Studio.bat`.

## What's New in v1.2.0 (Master Suite)
* **One-Click Back to Stock (`v1.1.0`):** Automatically pairs your stock `.ufw` with MM9PDY's `to-stock` recovery patch, verifies via `--port emu`, and restores Baofeng factory firmware safely.
* **Automatic Variant Detection:** Verifies stock `.ufw` SHA-256 hashes and auto-selects `NRFB V0.05`, `NRFB V0.04`, or `NRF V0.27`.
* **Universal Firmware & Patch Loader (`v1.2.0`):** Load and flash *any* compatible `.ufw` (including clean-room `Open-UV5R-Mini` builds) or `.patch.json` mod directly from Tab 2.

### 5. Channel & Codeplug Backup / Clone (Tab 3)
1. Power the radio **ON** normally (**do not** hold `PTT-A + =` for bootloader mode).
2. Open **Tab 3 (Channel & Codeplug Clone)** and click **Refresh Ports**.
3. Click **1. Download / Backup Channels from Radio** to save a CHIRP-compatible `.img` file (plus an optional `.zones.bin` sidecar for MM9PDY zones).
4. To clone onto another radio (or upload a `.img` edited in CHIRP), connect the target radio in normal power-on mode and click **2. Upload / Clone Channels to Radio** (calibration at `0xF000+` is never touched).

### 6. Boot Logo Uploader (Tab 4 — Open-UV5R-Mini Firmware)
1. Power the radio **ON** normally and open **Tab 4 (Boot Logo Uploader)**.
2. Click **Choose Image (PNG/JPG/BMP)** to auto-resize and preview your splash screen in `128x128` RGB565.
3. Click **Upload Logo to Radio** (or **Clear Logo** to restore a blank boot screen) and power cycle the radio.

## What's New in v1.3.0 & v1.4.0
* **Channel & Codeplug Clone (Tab 3):** Backup and clone 999 channels, settings, and MM9PDY zones at 115200 baud with native CHIRP `.img` compatibility and auto-detected cipher keys (`BHT ` / `CO 7`).
* **Boot Logo Uploader (Tab 4):** Convert PNG/JPG/BMP images to 128x128 RGB565 with live preview and upload over USB on Open-UV5R-Mini firmware.


## What's New in v1.5.0
* **7-Preset Theme Library & Fill All 6 (Tab 1):** One-click theme presets (`Stock Cyan`, `Royal Purple`, `Ferrite Core`, `Phosphor NVG`, `Crimson Tactical`, `Cobalt Radar`, `High-Vis Amber`) plus a **Fill All 6** button to populate all 6 slots instantly.
* **Bundled MM9PDY 1.1.2 Patches:** Mod and `to-stock` recovery patches for `NRFB V0.05`, `NRFB V0.04`, and `NRF V0.27` are built right into the repo and `UV5R_Studio.exe`—users only need to provide their single matching `stock-*.ufw` file.
* **CHIRP `.csv` Direct Import (Tab 3):** Convert standard CHIRP / RepeaterBook `.csv` exports directly into CHIRP-compatible `.img` files and upload them to the radio.
* **Linux Application Menu Installer (`install_linux.sh`):** Adds a clickable **UV-5R Mini Theme & Flash Studio** launcher to Ubuntu/Debian desktop menus.

## What's New in v1.6.0
* **Built-In 999-Channel & Frequency Spreadsheet Editor (Tab 3):** View, add, edit, and clear channels directly inside the Studio without needing external software, with double-click channel editing, **Programmed Only** filtering, and full CHIRP `.img` / `.csv` import & export.
* **Privacy-Safe Defaults:** Starts with a clean channel table and generic national simplex/NOAA preview channels (`146.52000` / `162.55000`).

## What's New in v1.7.0 – v1.9.0
* **One-Click Channel Starter Packs (Tab 3):** Instantly append **FRS / GMRS (22 Ch)**, **NOAA Weather (7 Ch, TX-locked)**, **MURS License-Free (5 Ch)**, or **Ham Simplex Calling (5 Ch)** frequency packs into open slots.
* **Visual Radio Settings Editor (Tab 3):** Configure Squelch, Battery Save, VOX, Backlight Timer, Dual Watch, TOT, VFO Display Mode, Roger Beep, and Power-On Display (`0x9000`) directly in the app.
* **MM9PDY / Open-UV5R Zone Builder (Tab 3):** Organize up to 24 named channel zones (`0xC000–0xCFFF` with `CRC-16/XMODEM`) manually or via one-click **Auto-Group Channels**.

## What's New in v1.10.0
* **Customizable UI Skin Switcher:** Switch the Studio's own color scheme on the fly between 7 built-in themes (**Dark Slate**, **Royal Purple**, **Midnight Navy**, **Phosphor NVG**, **Amber Ops**, **Crimson Tactical**, and **Clean Light**) with automatic preference saving (`~/.uv5rstudio_ui.json`).

## What's New in v1.11.0
* **Multi-Radio Channel & Codeplug Support:** Added support for **Baofeng UV-17 Pro**, **UV-21 Pro**, and **UV-25** (`1000` channels, native CHIRP `.img`/`.csv`, Starter Packs, and Radio Settings) in Tab 3, with automatic firmware-flash lockout when a non-UV-5R Mini model is selected.

## What's New in v1.23.0
- **Tidradio TD-H3 & TD-H8 USB-C Support (Tab 3):** Added native 199-channel USB-C serial codeplug read/write (`38400` baud), CHIRP `.csv`/`.img` editing, Starter Packs, and Local Repeater lookup for Tidradio TD-H3 and TD-H8 handhelds without needing the Odmaster cloud app.

## What's New in v1.22.0
- **Quansheng UV-K5 / UV-K5(8) / UV-K6 Multi-Radio Support (Tab 3):** Added native 200-channel serial EEPROM read/write (`38400` baud XOR protocol, preserving factory `0x1E00+` calibration), CHIRP `.csv`/`.img` editing, Starter Packs, and Local Repeater lookup for Quansheng UV-K5/K6 handhelds.

## What's New in v1.21.0
- **Live Channel Search/Filter & Quick Channel Clone (`Clone Ch`) (Tab 3):** Added an instant search bar above the channel table to filter by name, frequency, tone, or mode with live programmed-channel counters, plus `Clone Ch` to duplicate selected channels into the next open slots.

## What's New in v1.20.0
- **Smart Zone-Sync Compact & Sort (Tab 3):** Added `Compact & Sort` to pack channels tightly into `Ch 001..N` (preserving order, sorting A–Z by Name, or sorting Low–High by RX Frequency) while automatically remapping all MM9PDY Zone channel bitmasks (`0xC000`).

## What's New in v1.19.0
- **Built-In Local Repeater Proximity Lookup (Tab 3):** Added `Local Repeaters` powered by HearHam's open repeater directory (with local offline caching) to search on-air 2m and 70cm repeaters by ZIP code or City/State and radius (miles), automatically calculate offsets and CTCSS PL tones, append selected repeaters into open channel slots, and auto-create a matching MM9PDY Zone (`0xC000`).

## What's New in v1.18.0
- **Full 64KB Calibration Rescue Backup & Smart Cable/Mode Probe (Tab 3):** Added `Backup 64KB (+Cal)` to dump the complete `0x0000–0xFFFF` memory space (preserving factory `0xF000` RF calibration) and `Probe Radio` to auto-detect whether the radio is in Normal Mode (`115200` baud) or Bootloader `UPDATE...` Mode (`9600`/`19200` baud) with plain-English K1 cable diagnostics.

## What's New in v1.16.0
- **Animated RF Deck HUD Interface:** Added a tactical `UV-5R STUDIO // RF DECK` header with a live 12-bar animated RF oscilloscope, full-width laser sweep progress line during TX/RX operations, smooth RGB fade button hover animations, and glowing cyan HUD borders.

## What's New in v1.15.0
- **Sleek Obsidian & Electric Cyan UI Refresh:** Upgraded the default `Dark Slate` theme with deeper `#0A0C10` obsidian panels, `#00E5FF` electric cyan accents, flat modern buttons, and custom dark-styled dropdowns, scrollbars, and progress bars.

## What's New in v1.14.0
- **Channel Reordering, Multi-Select Bulk Edit & Duplicate Finder (Tab 3):** Added `▲`/`▼` row reordering (`Alt+Up`/`Alt+Down`), multi-row `Bulk Edit` for power/mode/scan/duplex/offset, and `Find Dupes` with one-click cleanup.

## What's New in v1.13.0
- **Inline Spreadsheet Cell Editing (Tab 3):** Double-click any channel cell (`Name`, `RX Freq`, `Dup`, `Offset`, `Power`, `Mode`, `Scan`) to edit text in place or pick from auto-opening dropdowns, while keeping the full popup dialog available for tones and multi-field edits.

## What's New in v1.12.1
- **Channel Editor Dialog & CHIRP CSV Import Fix (Tab 3):** Fixed a Linux/X11 window-mapping timing bug where double-clicking a frequency row could open an unpopulated channel editor dialog, added `Enter` / `Escape` keyboard shortcuts, and removed a duplicate `import_chirp_csv` override so imported CHIRP `.csv` channels load directly into the live channel table.

## What's New in v1.12.0
* **DTMF / ANI & PTT-ID Editor (Tab 3):** Edit your Own Radio ANI ID (`0xA000`), PTT-ID mode (`Off`, `BOT`, `EOT`, `Both`), DTMF tone/gap speed, and Up/Down DTMF sequences (`0xA180–0xA19F`) right inside the Studio.
* **Custom Application Icon (`uv5rstudio.png` / `.ico`):** Added a custom handheld radio icon across the window title bar, Linux desktop launcher (`install_linux.sh`), and Windows `UV5R_Studio.exe` executable.

## Disclaimer & Limitation of Liability
**USE AT YOUR OWN RISK.** Modifying and flashing custom or third-party radio firmware carries an inherent risk of permanently rendering your device inoperable ("bricking"), voiding manufacturer warranties, or causing unintended RF behavior.

* **No Warranty:** This software is provided **"AS IS"**, without warranty of any kind, express or implied, including but not limited to the warranties of merchantability, fitness for a particular purpose, and non-infringement.
* **No Liability:** In no event shall the authors, contributors, or copyright holders be held liable for any claim, damages, hardware failure, bricked radios, data loss, or regulatory compliance issues arising from the use or misuse of this software or any firmware images generated or flashed with it.
* **User Responsibility:** You are solely responsible for verifying your exact radio hardware/firmware version (`NRF` vs. `NRFB V0.04` vs. `NRFB V0.05`), maintaining verified backups of your stock firmware, and ensuring all transmissions comply with local amateur/commercial radio regulations.
