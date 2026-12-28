# UV-5R Studio // RF & Firmware Workstation

A self-contained, single-file Python GUI (`uv5r_standalone.py`) for customizing themes, flashing verified firmware, managing channels, and uploading boot logos across multiple handheld radios. Massively Coded with the help from AI based on the problems Radio users have openly complained about. Have complaints? Suggestions? Ideas? Contributions? Gripes? Let me know. I want this application to do it all. Keep in mind, this application is NOT perfect. Flash at your own risk. This is a tool I made for myself, built for my system specifications. 


## Screenshots

- **01 // Theme Studio:** ![Theme Editor](theme_editor.png)
- **02 // Flash Deck:** ![Flash Studio](flash_studio.png)
- **03 // Codeplug & Channels:** ![Codeplug Clone](codeplug_clone.png)
- **04 // Boot Logo:** ![Boot Logo](boot_logo.png)

- **05 // Serial Console:** ![Serial Console](serial_console.png)
- **06 // Extra Tools:** ![Extra Tools](extra_tools.png)

## Supported Radios

- **Baofeng UV-5R Mini / Mini-5** (`NRFB V0.05`, `NRFB V0.04`, `NRF V0.27`): Full 6-slot RGB565 theme editor, emulated dry-run flasher, 999-channel codeplug editor, MM9PDY zones, 64KB calibration backup, and boot logo uploader.
- **Baofeng UV-17 Pro / UV-21 Pro / UV-25**: 1000-channel codeplug editor, CHIRP `.img`/`.csv` import/export, local repeater lookup, and starter packs.
- **Quansheng UV-K5 / UV-K5(8) / UV-K6**: 200-channel USB serial read/write (`38400` baud), CHIRP `.csv`/`.img` editing, and repeater lookup.
- **Tidradio TD-H3 / TD-H8**: 199-channel USB-C serial read/write (`38400` baud) without needing the Odmaster cloud app.

## Quick Start

1. **Linux:** Install dependencies (`sudo apt install -y python3-tk python3-serial`), then run `python3 uv5r_standalone.py` or `./install_linux.sh`.
2. **Windows:** Download `UV5R_Studio.exe` from Releases (or run `Launch_UV5R_Studio.bat`).
3. **Normal Mode vs. Update Mode:** Use **normal power-on** for Tabs 03 and 04; hold **PTT-A + `=`** while powering on (`UPDATE...`) for Tab 02 firmware flashing.

## What's New in v1.44.0

- **Baofeng DM-32 / DM-32UV (WaveX & Stock) Support:** Added `Baofeng DM-32 / DM-32UV (WaveX / Stock)` to the top **TARGET** selector along with a **WaveX 21-Column Multi-Mode CSV ↔ CHIRP Analog CSV Bridge** in Tab 03 (`DMR`, `YSF/DN`, `P25`, `M17/NXDN/DIG`, `D-STAR/DV`, and `AM` metadata preserved for WaveX and auto-converted for standard CHIRP).
- **1-Click Radio Doctor Preflight Wizard (`Radio Doctor`):** Added a cross-platform (Windows / macOS / Linux) 4-step diagnostic button in the top HUD bar checking USB drivers, port locks, `dialout` permissions, DTR/RTS serial signaling, live firmware handshakes (`!up info`, `PROGRAMCOLORPROU`, `PSEARCH`, `UPDATE` bootloader), and auto-selecting the matching radio variant.
- **Multi-File App Compiler & One-Click App Uninstaller (`!up xrm` / `!up rm`):** Expanded **App Manager** to compile multi-file apps (`manifest["more"]` / `sources`) and uninstall selected apps directly from the radio.

## What's New in v1.43.8

- **6 kHz IMA ADPCM USB Audio Streamer (`!audio 1`, Tab 06):** Added live 6 kHz IMA ADPCM decoding and cross-platform PCM playback (`paplay` / `aplay` / `sounddevice`) inside the **Live RF Waterfall & Band-Scope Sweeper** for RX-wire modded and digital-mode radios.
- **Clear Hardware Audio Guidance (Idiot-Proof UX):** Labeled the USB audio toggle as `USB Audio (RX-Wire/Digital)` and added inline status guidance explaining that inserting a standard K1-to-USB programming cable physically disconnects the radio's internal speaker (and carries serial data only, not analog audio)—to hear audio on an unmodified radio, press `MENU` inside `WATERFALL` to tune VFO A and unplug the K1 cable (or use a 3.5 mm audio cable into PC Line-In).

## What's New in v1.43.7

- **Open-UV5R-Mini Codeplug XOR Key Auto-Detection (`detect_cp_key`, Tab 03):** Fixed `detect_cp_key()` so empty `0xFF` blocks at Channel 1 (`0x0000`) no longer default to stock `"BHT "` XOR scrambling when reading Open-UV5R-Mini (`"CO 7"`), eliminating garbled frequencies and channel names on download.
- **Printable ASCII Channel Name Sanitizer (`decode_channel_record`):** Stripped trailing non-printable and high-byte padding cleanly when decoding channel names.

## What's New in v1.43.6

- **Cross-Platform Live RF Waterfall & Band-Scope Sweeper (Tab 06, BK4819 DSP):** Added a self-contained panoramic spectrum trace (with decaying peak-hold markers and click-to-center tuning via `!w 0002AE44`) paired with a scrolling thermal waterfall (`black -> navy -> cyan -> yellow -> red -> white`) that works across Windows (`COMx`), macOS (`/dev/cu.*`), and Linux (`/dev/ttyUSB*`) with an auto-detected port selector, Refresh button, and preflight diagnostics.
- **15+ FPS Radio Hardware Sweep Mirror (`!rb 0x0002AE4A`):** Streams the on-radio `WATERFALL` app's hardware-swept `s_now` RSSI buffer (`64 x uint16_t`) and `s_centre` (`0x0002AE44`) directly from RAM at 15+ FPS with zero VCO collision, plus band presets (`2m Ham`, `70cm Ham`, `Airband AM`, `NOAA Weather`, `FRS/GMRS`) and an offline **Demo** mode.

![Live RF Waterfall & Band-Scope Sweeper — NOAA Weather](screenshots/NOAA.png)

## What's New in v1.43.5

- **Unique `APP_ID` External Flash Shelf App Installer (`install_mini_app_xmod`, Tab 06):** Moved `install_mini_app_xmod()` and `open_mini_app_installer_dialog()` above `root.mainloop()`, resolved each app's exported `APP_*` symbol via `llvm-nm` and unique `manifest.json` `APP_ID` (`--defsym=APP_ID=...`, preventing `SHELF_Put()` from replacing previously installed apps), linked with `-T src/module/module.ld` + `tools/modstamp.py`, and streamed directly via `!up xmod` + `radio_update.send_data()`.
- **Scrollable App Picker with Live Manifest Descriptions:** Replaced the plain combobox with a themed `Listbox` showing each app's folder and `ID`, paired with a live description panel displaying `title`, `version`, `category`, `description`, and any `warning` note.

## What's New in v1.43.4

- **Open-UV5R-Mini v1.0.26 Dynamic Theme Compatibility (Tab 01 & Tab 02):** Updated `apply_openuv5r_theme()` and `Update Source` to write `#define THEME_DEFAULT_* RGB565(r, g, b)` macros when present instead of overwriting `COLOR_*` (`gTheme[THEME_*]`) indirection or `THEME_Init` (holding `EXIT` at power-on skips any saved `0xB000` runtime theme record).

## What's New in v1.43.3

- **Open-UV5R Firmware Version Selector & Safe `Update Source` (Tab 02):** Added a slim sub-bar (`Open-UV5R Firmware Version:` + `Update Source`) listing the pinned `Tested Baseline (917c2de)`, `Latest Upstream (origin/main)`, `Local Custom (Keep Edits)`, and local `v*` release tags while preserving `#define COLOR_*` values in place and checking `THEME_Init` and `BK4819_AF_AM = 7`. Automatically hides in `Simple` mode and when `MM9PDY Patch (.json)` is selected.
- **Fixed `Open Releases` URL (Tab 02):** Updated the button target from `/Open-UV5R-Mini/Open-UV5R-Mini/releases` to `/MegaTheLEGEND/Open-UV5R-Mini/releases`.

## What's New in v1.43.2

- **Live Per-Firmware Terminal `[GUIDE]` & `Guide` Button (Tab 02):** Prints a short, mode-specific flashing guide into Tab 02's output terminal on load and whenever the radio variant or firmware source changes (`MM9PDY Stock Patch`, `Open-UV5R-Mini`, `Custom`, `Quansheng UV-K5/K6`, and `Tidradio TD-H3/H8`), with a `Guide` button on the top strip to reprint it anytime.
- **Explicit Row 0 / Row 1 / Row 2 File Breakdown:** Spells out what belongs in Row 0 (`stock-*.ufw`), Row 1 (`.patch.json` only for MM9PDY mods, blank for `Open-UV5R-Mini`), and Row 2 (flashable `.ufw` / `.bin`) so users do not mix up `.json` and `.ufw` slots.

## What's New in v1.43.1

- **Upstream Open-UV5R-Mini 1.0.26 Airband AM Fix (`4adf6cf`):** Updated `patches/openuv5r-nrfb-am-fix.patch` to use `BK4819_AF_AM = 7` (`REG_47 = 0x6742` on `NRFB`, fixing muffled CTCSS-tap `type 6` audio from issue #60).
- **Theme Header Compatibility (`apply_openuv5r_theme`):** Updated `src/ui/theme.h` patching to modify `#define COLOR_*` values in place so upstream `1.0.26`'s `THEME_Init` declaration stays intact.

## What's New in v1.43.0

- **Top-Bar Beginner Strip & 3-Step Readiness Checklist (Tab 02):** Added a `Simple` / `Advanced` view mode switcher (saved in `~/.uv5rstudio_ui.json`, hiding Tabs 05 and 06 in `Simple` mode) alongside live `[OK]` status lights (`1. Stock backup matched`, `2. Target firmware ready`, `3. Dry-run passed`) pinned to the top of **02 // FLASH DECK**.
- **Target Auto-Detect & Upstream Releases Link (Tab 02):** Added `Auto-Detect Target` (matching bundled `patches/*.json` mods by variant or local `open-uv5r-mini-*.ufw` / `firmware-nrfb.bin` builds without auto-downloading factory stock `.ufw` files) and `Open Releases`.
- **Pre-Flash Cable/Mode Guard & Radio-Aware Controls:** Added a plain-English cable and `UPDATE...` mode confirmation before hardware flashing (`PTT-A` + `=`, USB-C charger unplugged) and automatic disabling of Mini-5-only controls on non-Mini radios.

## What's New in v1.42.0

- **Concise `[UV5R-DIAG]` Flash Diagnostics & `Copy Diag` Button (Tab 02):** Prints a compact, privacy-safe summary whenever a dry run or real flash fails (OS/arch, Python and `pyserial` versions, mode, selected variant, port, stock/firmware basenames, sizes, 12-char SHA-256 prefixes, firmware kind, and root failure line) with one-click clipboard copy.
- **Built-In GitHub Self-Updater (`Check Update`, Tab 02):** Compares the local version against `121v31287/uv5rstudio`, downloads and syntax-checks `uv5r_standalone.py` with a `.prev` rollback backup on source installs (offering in-place restart), or opens the latest `UV5R_Studio.exe` release download on frozen Windows builds.

## What's New in v1.41.0

- **Open-UV5R-Mini Theme Studio & Live 128x128 LCD Preview (Tab 01):** Added a **Theme Firmware Target** switcher (`MM9PDY / Stock Patch` vs. `Open-UV5R-Mini (src/ui/theme.h)`) with all 10 `RGB565` `COLOR_*` macros, built-in presets, custom palette save/delete (`~/.uv5rstudio_ui.json`), `.json` theme import/export, and a 2x scaled preview canvas (`Home (RX)`, `TX + Mic Bar`, and `Menu List`) using privacy-safe sample channels.
- **One-Click Theme Rebuild & Tab 02 Hand-Off:** Clicking **Apply & Rebuild Mini-5 (nrfb05)** writes `src/ui/theme.h` (backing up `theme.h.orig` once), builds `make nrfb`, packs `open-uv5r-mini-nrfb05.ufw`, verifies via `--port emu`, populates Tab 02's flash fields, and switches straight to **02 // FLASH DECK**.
- **External Flash Shelf App Installer (`!up xmod`):** Added `install_mini_app_xmod()` and `open_mini_app_installer_dialog()` to compile single-file apps from `UV-5R-Mini-Apps` (`MAP_RUN` `0x01E56000`, `APP_UNITS=8`, `APP_FLAGS=12`) and install them onto the external flash shelf.

## What's New in v1.40.0

- **Dual-Stack Open-UV5R-Mini & MM9PDY Support (Tab 02):** Added a firmware source selector (`MM9PDY Patch (.json)`, `Open-UV5R-Mini (.bin/.ufw)`, `Any Custom (.ufw/.bin)`), an integrated **Safe Open-UV5R-Mini Builder** (`make nrfb` / `make all` with automatic Mini-5 `nrfb05` V0.05 loader packing and `--port emu` verification), and an NRFB AM receive patch (`patches/openuv5r-nrfb-am-fix.patch`).
- **Open-UV5R-Mini Live Rig Deck & App Manager (Tab 06):** Added live serial/BLE rig control (`!state`, `!screen` LCD mirror, virtual keypad `!key`, `!bkdump`) and an external flash App Manager (`!up info`) for `UV-5R-Mini-Apps`.

## What's New in v1.39.0
- **Dedicated `06 // EXTRA TOOLS` Tab & Decluttered Tab 03:** Moved optional field utilities, audio/CW generators, and hardware toggle matrices into their own organized 3-section launch deck (`06 // EXTRA TOOLS`), keeping Tab 03 focused purely on channel and codeplug editing.

## What's New in v1.38.0
- **Dedicated `Optional Features ▾` Menu & One-Click Satellite Doppler Radio Write:** Added a dedicated `Optional Features ▾` menu bar in Tab 03 housing the **ISS & FM Satellite Doppler Generator** (now with one-click `Generate & Write to Radio (USB)`), **CW / Morse Callsign ID Generator**, and **PC Audio CTCSS / 1750Hz / DTMF Tester**.

## What's New in v1.37.0
- **Radio Hardware & Firmware Feature Toggle Matrix (`Radio Config ▾`):** Added a structured On/Off toggle table for hidden hardware and firmware switches (`Voice Prompts`, `Keypad Beep`, `Auto Keypad Lock`, `Dual Watch`, `FM Broadcast 65–108 MHz`, `Emergency Alarm Siren`, `NOAA Weather Alert`, `Busy Channel Lockout`, `Tail Tone Elimination`, and `Roger Beep`) with direct USB EEPROM write (`0x9000`).

## What's New in v1.36.0
- **ISS & FM Satellite Doppler Calculator + CW/Morse ID Generator (`Tools ▾`):** Added a 5-step Doppler-compensated satellite pass generator (`ISS Cross-Band`, `SO-50`, `AO-91`, `PO-101`, `ISS APRS`) with automatic MM9PDY Zone creation, plus a WPM/Hz CW Morse Code callsign audio player and `.wav` exporter.

## What's New in v1.35.0
- **Serial Console Protocol Macros & PC Audio CTCSS/DTMF Generator:** Added one-click handshake & exit macros (`Mini Handshake`, `Query Ident`, `Classic UV-5R`, `Tidradio`, `Exit Prog`) in Tab 05 (`05 // SERIAL CONSOLE`) plus an `Audio CTCSS / 1750Hz / DTMF Tester` under `Tools ▾`.

## What's New in v1.34.0
- **Live Serial Monitor & HEX/ASCII Console (`05 // SERIAL CONSOLE`):** Added a built-in serial debug terminal (`9600–115200` baud) with live RX/TX streaming, HEX/ASCII toggle, timestamps, raw hex packet injection, and session log export.

## What's New in v1.33.0
- **Classic Baofeng UV-5R / BF-F8HP (128-Channel) Support:** Added native 9600-baud K1 serial EEPROM read/write (`0x0000–0x1800`, preserving `0x1E00+` calibration), Local Repeater lookup, Starter Packs, and Cross-Radio `.IMG` export for classic 128-channel Baofeng UV-5R and BF-F8HP handhelds.

## What's New in v1.32.0
- **Universal Calibration Rescue Backup & Multi-Radio Settings Sync:** Updated `64KB Backup` to automatically dump full 8KB EEPROM + factory `0x1E00` calibration on **Quansheng UV-K5/K6** and **Tidradio TD-H3/H8** (alongside 64KB `0xF000` dumps on UV-5R Mini), and added direct USB EEPROM writes for Squelch, Battery Save, VOX, Backlight, and Roger Beep inside `Radio Settings`.

## What's New in v1.31.0
- **Multi-Radio Boot Logo Studio (Tab 4):** Expanded Tab 4 (`04 // BOOT LOGO`) to support **Quansheng UV-K5 / K5(8) / K6** (`128x64` 1-bit monochrome LCD boot bitmap written directly over USB to `0x1A00`, including Clear Logo) and **Tidradio TD-H3 / TD-H8** (`160x128` RGB565 splash screen `.bin` export), alongside **UV-5R Mini** (`128x128` RGB565).

## What's New in v1.30.0
- **Full Bidirectional CTCSS / DCS Tone & Offset Sync for Quansheng & Tidradio:** Added full 50-tone CTCSS and 104-code DTCS encoding/decoding, duplex offset mapping, TX power, bandwidth, and scan flags when reading/writing **Quansheng UV-K5 / K5(8) / K6** and **Tidradio TD-H3 / TD-H8** over USB serial.

## What's New in v1.29.0
- **Multi-Radio Theme Studio (Tab 1) & Wayland Window Grab Fix:** Expanded Tab 1 (`01 // THEME STUDIO`) to adapt dynamically across all supported radios—exporting patched `.ufw` themes for **UV-5R Mini / Mini-5**, writing 16-bit RGB565 `nicFW` color palettes directly over USB-C to **Tidradio TD-H3 / TD-H8**, toggling normal/inverted dark LCD mode over USB on **Quansheng UV-K5 / K6**, and exporting RGB565 theme binaries for **UV-17 / UV-21 / UV-25**—plus ensured all modal dialogs release X11/Wayland pointer grabs cleanly on close.

## What's New in v1.28.0
- **Side-by-Side Codeplug Diff / Compare (`Tools ▾`):** Compares your active channel table against any saved `.img` or `.bin` codeplug file and highlights Added, Removed, and Modified channels side-by-side.

## What's New in v1.27.0
- **Printable Pocket Field Cheatsheet (`File ▾`):** Exports a clean, print-ready HTML frequency & MM9PDY Zone directory (`@media print` formatted for wallet/field cards and mobile viewing).

## What's New in v1.26.0
- **Visual Squelch & RF Calibration Tuner (`Radio Config ▾`):** Added a safe, clamped hardware calibration editor (`0xF000–0xFFFF`) with Weak-Signal DX / Balanced / Urban squelch presets, TX power bias controls, battery voltage trim, and automatic backup before writing to the radio.

## What's New in v1.25.0
- **Multi-Radio `.BIN` Firmware Flasher (Tab 2):** Added direct `.bin` firmware verification and USB bootloader flashing (`38400` baud) for **Quansheng UV-K5 / K5(8) / K6** (Egzumer, F4HWN, IJV, stock) and **Tidradio TD-H3 / TD-H8** (`nicFW`, stock) right inside Tab 2.

## What's New in v1.24.0
- **Decluttered Tab 3 HUD Menu Deck, `Ctrl+Z` Undo & Cross-Radio Codeplug Export:** Reorganized Tab 3 into a clean two-tier command deck (`File ▾`, `Tools ▾`, `Radio Config ▾`, `Starter Packs ▾`), added 25-step Undo (`Ctrl+Z`), `Delete`/`Ctrl+D` keyboard shortcuts, a `Band-Plan & Offset Audit` tool, and one-click `Cross-Radio Export (.IMG)` between Baofeng UV-5R Mini, UV-17/21/25, Quansheng UV-K5/K6, and Tidradio TD-H3/H8.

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

## What's New in v1.11.0
* **Multi-Radio Channel & Codeplug Support:** Added support for **Baofeng UV-17 Pro**, **UV-21 Pro**, and **UV-25** (`1000` channels, native CHIRP `.img`/`.csv`, Starter Packs, and Radio Settings) in Tab 3, with automatic firmware-flash lockout when a non-UV-5R Mini model is selected.

## What's New in v1.10.0
* **Customizable UI Skin Switcher:** Switch the Studio's own color scheme on the fly between 7 built-in themes (**Dark Slate**, **Royal Purple**, **Midnight Navy**, **Phosphor NVG**, **Amber Ops**, **Crimson Tactical**, and **Clean Light**) with automatic preference saving (`~/.uv5rstudio_ui.json`).

## What's New in v1.7.0 – v1.9.0
* **One-Click Channel Starter Packs (Tab 3):** Instantly append **FRS / GMRS (22 Ch)**, **NOAA Weather (7 Ch, TX-locked)**, **MURS License-Free (5 Ch)**, or **Ham Simplex Calling (5 Ch)** frequency packs into open slots.
* **Visual Radio Settings Editor (Tab 3):** Configure Squelch, Battery Save, VOX, Backlight Timer, Dual Watch, TOT, VFO Display Mode, Roger Beep, and Power-On Display (`0x9000`) directly in the app.
* **MM9PDY / Open-UV5R Zone Builder (Tab 3):** Organize up to 24 named channel zones (`0xC000–0xCFFF` with `CRC-16/XMODEM`) manually or via one-click **Auto-Group Channels**.

## What's New in v1.6.0
* **Built-In 999-Channel & Frequency Spreadsheet Editor (Tab 3):** View, add, edit, and clear channels directly inside the Studio without needing external software, with double-click channel editing, **Programmed Only** filtering, and full CHIRP `.img` / `.csv` import & export.
* **Privacy-Safe Defaults:** Starts with a clean channel table and generic national simplex/NOAA preview channels (`146.52000` / `162.55000`).

## What's New in v1.5.0
* **7-Preset Theme Library & Fill All 6 (Tab 1):** One-click theme presets (`Stock Cyan`, `Royal Purple`, `Ferrite Core`, `Phosphor NVG`, `Crimson Tactical`, `Cobalt Radar`, `High-Vis Amber`) plus a **Fill All 6** button to populate all 6 slots instantly.
* **Bundled MM9PDY 1.1.2 Patches:** Mod and `to-stock` recovery patches for `NRFB V0.05`, `NRFB V0.04`, and `NRF V0.27` are built right into the repo and `UV5R_Studio.exe`—users only need to provide their single matching `stock-*.ufw` file.
* **CHIRP `.csv` Direct Import (Tab 3):** Convert standard CHIRP / RepeaterBook `.csv` exports directly into CHIRP-compatible `.img` files and upload them to the radio.
* **Linux Application Menu Installer (`install_linux.sh`):** Adds a clickable **UV-5R Mini Theme & Flash Studio** launcher to Ubuntu/Debian desktop menus.

## What's New in v1.3.0 & v1.4.0
* **Channel & Codeplug Clone (Tab 3):** Backup and clone 999 channels, settings, and MM9PDY zones at 115200 baud with native CHIRP `.img` compatibility and auto-detected cipher keys (`BHT ` / `CO 7`).
* **Boot Logo Uploader (Tab 4):** Convert PNG/JPG/BMP images to 128x128 RGB565 with live preview and upload over USB on Open-UV5R-Mini firmware.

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

## Credits & Open-Source Inspiration

UV-5R Studio builds upon the hardware, research, open-source tooling, and firmware breakthroughs created by the amateur radio community:

- **Baofeng (Fujian Nan'an Baofeng Electronics):** Affordable, accessible handheld transceiver hardware (UV-5R Mini, Mini-5, UV-17/21/25) that sparked an entire generation of radio hobbyists and modders.
- **Open-UV5R-Mini:** Clean-room open-source firmware, JieLi `.ufw` container documentation, safe cable flasher engine, and boot-logo serial protocol.
- **MM9PDY (`baofeng-uv5rmini`):** 6-slot RGB565 theme table patches, `0xC000` zone architecture, and stock recovery patches.
- **CHIRP (Dan Smith & Contributors):** Open-source radio memory mapping, `.img` container format, and multi-radio driver research.
- **Codeplug Studio (`pskillen`):** UV-5R Mini bootloader update protocol documentation and frame specifications.
- **Quansheng & Tidradio Mod Communities (`Egzumer`, `F4HWN`, `IJV`, `nicFW`):** UV-K5/K6 and TD-H3/H8 EEPROM documentation and custom firmware inspiration.
- **HearHam.live:** Free, open community repeater directory API.
- **Google Gemini (AI Co-Developer):** Assisted with UI architecture, multi-radio serial protocol integration, codeplug tooling, and debugging.

## Disclaimer & Limitation of Liability
**USE AT YOUR OWN RISK.** Modifying and flashing custom or third-party radio firmware carries an inherent risk of permanently rendering your device inoperable ("bricking"), voiding manufacturer warranties, or causing unintended RF behavior.

* **No Warranty:** This software is provided **"AS IS"**, without warranty of any kind, express or implied, including but not limited to the warranties of merchantability, fitness for a particular purpose, and non-infringement.
* **No Liability:** In no event shall the authors, contributors, or copyright holders be held liable for any claim, damages, hardware failure, bricked radios, data loss, or regulatory compliance issues arising from the use or misuse of this software or any firmware images generated or flashed with it.
* **User Responsibility:** You are solely responsible for verifying your exact radio hardware/firmware version (`NRF` vs. `NRFB V0.04` vs. `NRFB V0.05`), maintaining verified backups of your stock firmware, and ensuring all transmissions comply with local amateur/commercial radio regulations.
