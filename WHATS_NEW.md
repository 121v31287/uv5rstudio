# What's New in UV-5R Studio (v1.55.2)

## v1.55.0 - v1.55.2 — Radtel RT-950 Pro (Ferrite) & .ferrite-codeplug Support
* Added Radtel RT-950 / RT-950 Pro (Ferrite / Stock) (999 channels) to the Active Radio selector and Radio Doctor (115200 baud INFO handshake).
* Added direct `.ferrite-codeplug` ZIP import in Tab 03 alongside standard CHIRP CSVs.

## v1.54.0 - v1.54.2 — Redesigned Active Radio Hero Banner
* Replaced the small top-bar dropdown with a full-width Active Radio Hero Banner featuring a color-coded VERIFIED / UNVERIFIED status pill, 14 pt bold model readout, plain-English per-radio capability guide, and Verify / Detect + Hot-Swap controls.

## v1.46.0 - v1.52.2 — Mandatory Startup Radio Doctor, Hot-Swap & Linux -hupcl Fix
* Made Radio Doctor a mandatory startup preflight gate before flashing or writing over USB (with an explicit Offline File-Only mode option).
* Added 1-click Hot-Swap to safely clear cached radio buffers and re-verify when switching radios mid-session.
* Added 15-byte 'M' stock model string identification for UV-5R Mini (NRFB V0.05) and disabled Linux `termios.HUPCL` on `/dev/ttyUSB*` so K1 programming cables never wedge on port close.

## v1.45.0 — Native USB Read & Write for Baofeng DM-32 (WAVEX DM-32 1.8)
* Reverse-engineered WaveX's 115200 baud 0xAB 0xCD normal-mode PC-Link protocol ('I', 'L', 'Y', 'H') and WXC1 40-byte channel sector format.
* Wired native Download From Radio and Upload To Radio directly into Tab 03 for WAVEX DM-32 while preserving zones, RX groups, and multi-mode digital metadata (DMR, YSF, P25, M17, NXDN, D-STAR, AM).
