# UV-5R Mini Standalone Theme & Flash Studio

A single-file Python GUI studio for customizing the 6 built-in RGB565 color themes and safely flashing firmware on **Baofeng UV-5R Mini (Hardware V1.7)** radios—including **NRFB V0.05 (Mini 5)**, **NRFB V0.04**, and **NRF V0.27**.

---

## Features
* **100% Standalone Single File (`uv5r_standalone.py`):** Includes built-in JieLi `.ufw` decryption/encryption (`jl_crypt`, `app_area_crypt`), nested CRC-16 recalculation, MM9PDY `.patch.json` patching, an emulated radio dry-run verifier, and the serial bootloader flasher—no external helper `.py` modules required.
* **Channel-Mode Theme Studio (Tab 1):**
  * Edit all **6 theme slots** (25 RGB565 colors per slot) with live 16-bit LCD preview.
  * **Linked Channel-Mode Palette Groups:** Update background, card/box fills, borders, active channel names, frequency digits, and dimmed VFO text together with one click.
  * Import/export individual theme slots as reusable `.json` presets or extract existing themes directly from a `.ufw` file.
* **Two-Stage Safe Flasher (Tab 2):**
  * **Step 1 — Mandatory Dry-Run (`--port emu`):** Verifies container structure, nested CRCs, writable flash regions, radio variant match, and cable update-mode integrity before unlocking hardware flashing.
  * **Step 2 — Live Serial Flash:** Streams unbuffered progress, displays clear status banners, and alerts you when flashing completes.

---

## Supported Radio Variants (Hardware V1.7)
Check **MENU → Radio Info** (and the hold-`8` power-on screen for `NRF` vs `NRFB`) before selecting a variant:

| Studio Variant | Radio Info Firmware | Boot Suffix | Stock Base File Required |
| :--- | :--- | :--- | :--- |
| **NRFB V0.05 (Mini 5)** | `Firmware:V0.05` / `Hardware:V1.7` | `5RMINI NRFB` | `stock-nrfb-v0.05.ufw` |
| **NRFB V0.04 (HW 1.7)** | `Firmware:V0.04` / `Hardware:V1.7` | `5RMINI NRFB` | `stock-nrfb-v0.04.ufw` |
| **NRF V0.27 (HW 1.7)** | `Firmware:V0.27` / `Hardware:V1.7` | `5RMINI NRF` | `stock-nrf-v0.27.ufw` |

> **Warning:** Never flash an `NRF` image onto an `NRFB` radio (or mix `V0.04` and `V0.05` images)—their internal flash layouts and bootloaders differ and flashing the wrong variant will prevent the radio from booting.

---

## Requirements & Installation

1. **Python 3.8+** with `tkinter` and `pyserial`:
   * **Ubuntu / Debian:**
     ```bash
     sudo apt update && sudo apt install -y python3-tk python3-serial
     ```
   * **Windows / macOS:** Standard Python 3 includes `tkinter`; install `pyserial` via:
     ```bash
     pip install pyserial
     ```
2. **Linux Serial Permissions (Ubuntu/Debian):**
   Add your user to the `dialout` group so you can access `/dev/ttyUSB0` without `sudo` (log out and back in once after running):
   ```bash
   sudo usermod -aG dialout \$USER
   ```
3. **Required Base Files (Place in the Same Folder as `uv5r_standalone.py`):**
   * Your radio's matching **stock `.ufw` file** (e.g., `stock-nrfb-v0.05.ufw`).
   * The matching **MM9PDY `.patch.json` file** (e.g., `uv5rmini-fw-1.1.2-nrfb-v0.05-hw1.7.patch.json`).

---

## Quick Start Guide

### 1. Launch the Studio
```bash
python3 uv5r_standalone.py
```

### 2. Customize Themes (Tab 1: Theme Editor)
1. Select your **Radio Variant** in the top bar.
2. Choose a **Theme Slot (`Slot 1` – `Slot 6`)**.
3. Use the **Linked Channel-Mode Groups** buttons (`1. Background`, `2. Boxes/Borders`, `3. Channel Name & Accents`, `4. Frequency Digits`, `5. Inactive VFO`)—or click any individual color index—to customize your palette.
   * *LCD Tip:* Blue subpixels overpower red on the UV-5R Mini LCD. For true purple/violet, boost the red channel (e.g., `#C828FF` or `#E830FF`).
4. Click **Export & Send to Flasher ->** to save your encrypted `.ufw` with recalculated CRC-16 checksums and load it into Tab 2.

### 3. Verify & Flash (Tab 2: Test & Flash Radio)
1. Click **Step 1: Run Dry-Run Test (`--port emu`)** and wait for `DRY-RUN PASSED` to unlock Step 2.
2. Prepare the radio for flashing:
   * Ensure the battery is charged.
   * Turn the radio **OFF** and plug the Kenwood 2-pin USB programming cable firmly into the side jack.
   * Hold **PTT-A + `=`** (or PTT + top side key) while turning the power knob **ON** until the screen displays the computer icon and **`UPDATE...`**.
3. Click **Refresh Ports**, select your serial port (e.g., `/dev/ttyUSB0` or `COMx`), and click **Step 2: Flash Radio Now**.
4. Wait ~2–3 minutes until the banner turns green (**`FLASH COMPLETE — Safe to Unplug & Power Cycle Radio!`**), then unplug the cable and power cycle the radio.

---

## Credits & Acknowledgments
* Built around the JieLi AC695N `.ufw` container format, `app_area_crypt` cipher, and bootloader protocol documented by **Open-UV5R-Mini** and **Codeplug Studio / MM9PDY**.
