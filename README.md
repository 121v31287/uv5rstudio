# UV-5R Studio // Multi-Radio RF Deck (v1.55.2)

Cross-platform desktop studio for flashing firmware, reading/writing codeplugs over USB, converting multi-mode channel lineups, customizing LCD themes & boot logos, and streaming live RF waterfalls across multiple handheld radios.

## Supported Radios & Protocols
* **Baofeng UV-5R Mini / HW 1.7 (NRFB V0.05, NRFB V0.04, Open-UV5R-Mini)** — Full firmware flashing, 999-channel + zone USB read/write (115200 baud), Live RF Waterfall, `!up` App Manager, RGB565 Theme Designer, and 128x128 Boot Logo uploader.
* **Baofeng DM-32 / DM-32UV (WaveX 1.8 & Stock)** — Normal-mode 115200 baud PC-Link (0xAB 0xCD) USB read & write (WXC1 sectors, preserving zones, RX groups, and DMR/YSF/P25/M17/NXDN/D-STAR/AM metadata) + 21-column WaveX <-> 13-column CHIRP CSV bridge.
* **Radtel RT-950 / RT-950 Pro (Ferrite & Stock)** — 115200 baud Ferrite `INFO` auto-detection, 999-channel editor, and `.ferrite-codeplug` ZIP + CHIRP CSV import/export (native USB sector read/write coming next).
* **Quansheng UV-K5 / UV-K6** — 38400 baud 200-channel EEPROM read/write & display theme support.
* **Tidradio TD-H3 / TD-H8 (nicFW / Stock)** — 38400 baud 199-channel EEPROM read/write & RGB565 theme/logo support.
* **Baofeng UV-5R / BF-F8HP Classic** — 9600 baud 128-channel EEPROM read/write.

## Key Features
* **Mandatory Startup Radio Doctor Verification Gate:** Automatically probes connected hardware & firmware at startup and locks Flash / USB Write actions until the target radio is positively verified (`VERIFIED` pill).
* **Prominent Active Radio Hero Banner & Hot-Swap:** Large status pill (`VERIFIED` / `UNVERIFIED`), plain-English capability guide per radio, and 1-click Hot-Swap buffer reset for switching radios without restarting the app.
* **Linux K1 Cable HUPCL Protection:** Automatically clears `termios.HUPCL` on Linux `/dev/ttyUSB*` ports so closing serial probes never drops DTR/RTS power to opto-isolated K1 programming cables.

## Quick Start
    git clone https://github.com
    cd uv5rstudio
    python3 uv5r_standalone.py
