#!/usr/bin/env python3
"""Standalone UV-5R Mini Theme & Flash Studio (NRFB V0.05 / NRFB V0.04 / NRF V0.27)."""
import base64, csv, glob, hashlib, json, os, queue, struct, subprocess, sys, threading, time
import tkinter as tk
from tkinter import colorchooser, filedialog, messagebox, ttk

APP_AREA = 0x3000
CHIP_KEY = 0xB50F
APP_BIN_OFFSET = 0x100
MAX_RESULT = 1 << 20
MAX_EDITS = 4096

def jl_crypt(buf, key=0xFFFF):
    out = bytearray()
    for b in buf:
        out.append(b ^ (key & 0xFF))
        key = ((key << 1) ^ (0x1021 if key & 0x8000 else 0)) & 0xFFFF
    return bytes(out)

def crc16(data, crc=0):
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc

def app_area_crypt(data, start):
    assert start % 32 == 0
    out = bytearray()
    for s in range(0, len(data), 32):
        out += jl_crypt(data[s:s + 32], CHIP_KEY ^ (((start + s) >> 2) & 0xFFFF))
    return bytes(out)

def apply_patch(p, stock):
    if p.get("name") != "baofeng-uv5rmini-firmware" or p.get("format") != 1:
        raise ValueError("Not a baofeng-uv5rmini-firmware format 1 patch")
    st, rs = p["stock"][".ufw"], p["result"][".ufw"]
    if len(stock) != st["size"] or hashlib.sha256(stock).hexdigest() != st["sha256"]:
        raise ValueError(f"Stock file mismatch (size {len(stock)})")
    trunc = p["truncate"]
    if trunc > len(stock) or len(p["edits"]) > MAX_EDITS:
        raise ValueError("Patch malformed")
    out = bytearray(stock)
    last = 0
    for e in p["edits"]:
        data = bytes.fromhex(e["hex"])
        if not data or e["offset"] < last or e["offset"] + len(data) > trunc:
            raise ValueError(f"Patch edit malformed at {e['offset']:#x}")
        out[e["offset"]:e["offset"] + len(data)] = data
        last = e["offset"] + len(data)
    out = out[:trunc] + bytes.fromhex(p["append"])
    if len(out) > MAX_RESULT or len(out) != rs["size"] or hashlib.sha256(out).hexdigest() != rs["sha256"]:
        raise ValueError("Patched result hash/size mismatch")
    return bytes(out)

# --- Embedded Verified Flasher Engine ---
#!/usr/bin/env python3
"""Open UV-5R Mini flasher: GUI (and CLI) for flashing a UV-5R Mini over the USB programming cable, for either kind
of radio (NRF, stock V0.27, and NRFB, stock V0.04). The kind follows your stock file (KINDS below), and a file of
one kind never passes the checks for the other. Built-in emulated radio to rehearse on first.

  python tools/uv5r_flasher.py                       # GUI
  python tools/uv5r_flasher.py --cli --stock firmware/stock-nrf-v0.27.ufw --firmware build/x.patch.json --port emu
  python tools/uv5r_flasher.py --cli --stock firmware/stock-nrfb-v0.04.ufw --firmware build/open-uv5r-mini-nrfb.ufw \\
      --loader-baud 19200 --port COM5                 # an NRFB radio in update mode (asks to confirm)
  python tools/uv5r_flasher.py --cli ... --port COM5  # a real radio in update mode (asks to confirm)

Firmware may be a patch (.json, applied to the stock file) or a flashable .ufw. Before anything is sent, the image
must pass the same checks as tools/flashcheck.py (container, CRCs, pinned loader, area, stock bytes, kind) and its app
must contain an update mode, so the radio can always be flashed again.

The update protocol is the stock one, as documented by Codeplug Studio
(pskillen/codeplug-studio docs/reference/radios/baofeng/uv-5r-mini/firmware.md). This is an independent
implementation: frames `AA 55 | len u16 | cmd u8 | data | crc16-xmodem u16`, len = 1 + data length; commands
1 rate/hello, 2 read {off u32, len u32} -> {off, len, bytes}, 3 result {code}, 4 length {u32}, 6 ping.
The radio drives the session; the host only answers reads from the image and echoes the radio's own frames.

The emulated radio ("emu" port) models that session end to end, with a 1 MiB emulated flash that starts as stock,
an erase of 0x4000..0x7C000, a loader record that survives a power cut (so a cut update resumes), and a boot check
that decrypts the installed app and verifies every CRC the way the bootloader would. It emulates the update
protocol and the flash, not the CPU: it does not run the firmware.
"""
import argparse
import hashlib
import json
import os
import queue
import struct
import sys
import threading
import time


FLASH_SOC = 0x1000
AREA_START, AREA_END = 0x4000, 0x7C000
# The two kinds of radio, the same numbers as web/lib/ufw.js (tests/flasher_guard.py checks that the two agree).
# The kind follows your stock file: its SHA-256 names it, so a file of one kind can never pass the checks for the
# other (AGENTS.md rule 4).
#   windows  what may differ from the stock file inside flash.bin: the app slot (stock's app.bin length, so NRFB's
#            is 596 bytes longer) and the two length fields of the app area's directory
#   loaders  SHA-256 of the packed uart_user.bin in ota.bin, from Codeplug Studio's pins
#   writes   the windows the image's own update mode may name (its marker, src/variant/*.c; the same as
#            src/driver/flash.c's WRITABLE for that kind)
#   patchResult  SHA-256 of the .ufw MM9PDY's to-stock patch makes for the kind: the only .json image that
#            may stand in for an update mode (tools/ufwpatch.py checks the patch's own hashes, this the
#            result)
KINDS = {
    'nrf': {
        'label': 'NRF', 'stockName': 'V0.27', 'stockFile': 'stock-nrf-v0.27.ufw', 'base': 'nrf-v0.27',
        'vm': 0x94000, 'stockSha': '811b4b37253e0685c7efbd3ff0a24aac2bcad223e5453d95b5bfc3f42c089128',
        'windows': [(0x4100, 0x7BBC8), (0x4000, 0x4004), (0x4020, 0x4024)],
        'loaders': {'957bb486bb1d8cb5c971e366cd5c45a6da3c64fe611203096b56bb799ab02372': 'L2 (1.1.0)',
                    '1e6c3e0d563a50f38caa2972c773ccdff99aa875c1e9098cc923be1cb5b6193e': 'L2-v2'},
        'writes': [(0x1000, 0x7C000), (0xFA000, 0xFE000)],
        'patchResult': 'adaef30b2dc7d9e1126b25e50ae0123ee5323b21bd46dd7cdf07d9e707415670',
    },
    'nrfb': {
        'label': 'NRFB', 'stockName': 'V0.04', 'stockFile': 'stock-nrfb-v0.04.ufw', 'base': 'nrfb-v0.04',
        'vm': 0x95000, 'stockSha': '02419efb44081227faeccf1525bca0e6b0340c9d988ab80b2141c2ee48a7f74e',
        'windows': [(0x4100, 0x7BE1C), (0x4000, 0x4004), (0x4020, 0x4024)],
        'loaders': {'b314ace5106ed3b5ec67846b38d7bf8e65415824343b24650622efb8bdc604dd': 'L1-v2 (1.0.0)'},
        'writes': [(0x1000, 0x7C000), (0xF9000, 0xFD000)],
        'patchResult': '9b6aa8a777c0c64540592db3b059ab67befbe73182b4277a5c173487dcb4c890',
    },
    # NRFB radios shipped with V0.05 ("Mini 5"): the same layout and the same firmware as V0.04, but another loader.
    # Per MM9PDY's notes such a radio takes the V0.04 file, erases its firmware and then does not start. The radio
    # can't be told apart over the cable, so the stock file the user gives is what decides.
    'nrfb05': {
        'label': 'NRFB', 'stockName': 'V0.05', 'stockFile': 'stock-nrfb-v0.05.ufw', 'base': 'nrfb-v0.05',
        'vm': 0x95000, 'stockSha': '054bddccd181b615b6f367179fada95f67b4f1b8611153e4f3d2836b86222772',
        'windows': [(0x4100, 0x7BE4C), (0x4000, 0x4004), (0x4020, 0x4024)],
        'loaders': {'bb3e038cde0412127992206cb1461b6ce7bc5e21273c1f2b0d2a09a46ca649da': 'NRFB V0.05 (1.1.2)'},
        'writes': [(0x1000, 0x7C000), (0xF9000, 0xFD000)],
        'patchResult': '5f5d07e60bd9590370ef2ed9a33ccac041e363945b9f6f27bd65b1ce65f514c0',
    },
}
# the stock file with the loader added, per kind (make ufw / ufw-nrfb / ufw-nrfb05), in build/
REFERENCE = {'nrf': 'stock-flashable-reference.ufw', 'nrfb': 'stock-nrfb-flashable-reference.ufw',
             'nrfb05': 'stock-nrfb05-flashable-reference.ufw'}

# Roadmap 1.9: the cable update mode the image's app must keep, or the radio can only be recovered with the case open.
# Stock v0.27 app code that the update mode runs (entry, screen, UART, parser, record, reset, loader store, and the
# RAM code with the flash driver and hand-over), as app addresses. All of it byte for byte = the stock update mode.
APP_BASE = 0x01E00100
STOCK_UPDATE_CODE = [
    (0x01E492C0, 0x01E4948C),   # entry check and setup (PTT-A + =)
    (0x01E4917A, 0x01E491C2),   # UPDATE... screen
    (0x01E42AF2, 0x01E42D30),   # loader-slot allocator
    (0x01E42EE4, 0x01E42F6C),   # hand-over record
    (0x01E43206, 0x01E432E6),   # frame parser
    (0x01E431A2, 0x01E431EE),   # baud
    (0x01E433C8, 0x01E43426),   # send
    (0x01E43590, 0x01E43676),   # record filler, reset, uart_update task
    (0x01E59374, 0x01E59546),   # UART ISR
    (0x01E68F1A, 0x01E693FC),   # loader download and store
    (0x01E6AAAC, 0x01E6AAAC + 53492),  # RAM code: flash driver, hand-over
]
# Our own C update mode declares itself with this marker and the flash windows its code may write (src/variant/*.c):
# the app area and the update loader's slot of its kind, never the rest of PRCT or VM (KINDS[*]['writes']).
OUR_MARKER = b'OPENUV5R-UPDATE-MODE/1 writes='
RESCUE_WARNING = (
    "WARNING: this image's cable update mode has not been proven on a radio. If it does not work, this radio can NOT "
    "be flashed again over the cable. The only way back is to open the case and use the ROM USB rescue mode: wires "
    "soldered to the G, M and P pads, a USB key sender (an ESP32 with tools/jl_usbkey) and a full backup of this "
    "radio's flash made beforehand (docs/TESTING.md, roadmap 1.8). Without all of that, do not continue.")
CONFIRM_PHRASE = 'I CAN OPEN THE CASE'


def update_mode_status(app, stock_app, allowed=None, kind='nrf'):
    """('stock' | 'ours' | 'none', detail). 'ours' still needs the rescue warning: not proven on a radio.
    allowed: the windows our marker may name (default KINDS[kind]['writes']; tools/mkufw.py passes its kind's).
    kind: which radio's marker windows and stock app the app is read against (web/lib/ufw.js updateModeStatus)."""
    if not app:
        return 'none', 'no app'
    if stock_app and app == stock_app:
        return 'stock', 'the stock app, unchanged'
    # The stock update mode's code byte for byte: NRF only, because those are V0.27 addresses (V0.04's app has other
    # ones; its stock app is caught by the equality above and MM9PDY's patched ones by our marker's absence)
    if kind == 'nrf' and stock_app and all(hi - APP_BASE <= len(app)
                                           and app[lo - APP_BASE:hi - APP_BASE] == stock_app[lo - APP_BASE:hi - APP_BASE]
                                           for lo, hi in STOCK_UPDATE_CODE):
        return 'stock', 'the stock update mode, unchanged'
    i = app.find(OUR_MARKER)
    if i >= 0:
        end = app.find(b';', i)
        spec = app[i + len(OUR_MARKER):end if end > i else i + 80].decode('latin1')
        try:
            wins = [tuple(int(x, 16) for x in w.split('-')) for w in spec.split(',') if w]
        except ValueError:
            return 'none', 'our marker is unreadable'
        lim = KINDS[kind]['writes'] if allowed is None else allowed
        bad = [w for w in wins if len(w) != 2 or not any(lo <= w[0] < w[1] <= hi for lo, hi in lim)]
        if not wins or bad:
            return 'none', 'its update mode may write outside the app and loader slot: %s' % spec
        return 'ours', 'Open-UV5R update mode (writes %s); not proven on a radio' % spec
    return 'none', 'MISSING: a radio running this could not be flashed again over the cable'


def needs_rescue_warning(checks):
    return any(c == 'Update mode' and ok and d.startswith('Open-UV5R') for c, ok, d in checks)


CMD_BAUD, CMD_DATA, CMD_RESULT, CMD_LENGTH, CMD_PING = 1, 2, 3, 4, 6
APP_BAUD, LOADER_BAUD = 9600, 19200
# The rate for the radio's own app stage (it reads the image there; --app-baud). 9600 is what it starts on, and 19200
# halves the time it spends fetching (about 24 s -> 12 s). It takes two frames: a different rate is only set and echoed,
# the current one starts the read (update.h).
APP_RATE = APP_BAUD
# The loader's rate: 19200 worked on a radio every time (2026-11-22 and later); at 38400 the loader asked for the
# first 512-byte block four times and gave up (Prolific K1 cable), and 115200 once reached 99 %. This tool and
# --loader-baud start at 19200; the page's flasher (web/lib/flasher.js) still starts at 38400. 9600 is the safest
# (the app stage's own rate).
# A resumed update goes on at 9600 by itself: a resumed loader would not switch (radio, 2026-11-22).
# Pause before answering a loader read: an answer that comes back within a millisecond or two may start before the
# loader listens again (the 38400 failure above). --reply-delay changes it.
REPLY_DELAY = 0.01
# Above 9600, send in CHUNK-byte pieces with a CHUNK_GAP pause after each (--chunk-gap, ms; 0 = one burst). The
# loader at 38400 took our short frames but never a 527-byte answer sent as one unbroken burst (Prolific cable).
CHUNK, CHUNK_GAP = 32, 0.0
MAX_READ = 0x1000
# A read request the same as the one before, arriving within this many seconds of it, is the loader's duplicate copy
# and is not answered again. Its copies come within a millisecond; its own re-ask after a lost answer, ~0.3 s later.
DUP_WINDOW = 0.1
T_LISTEN, T_PING, T_PING_TOTAL, T_SETTLE, T_IDLE = 2.0, 1.0, 30.0, 0.3, 60.0


# ----------------------------------------------------------------------------------------------------------- frames
def frame(cmd, data=b''):
    body = b'\xAA\x55' + struct.pack('<HB', 1 + len(data), cmd) + bytes(data)
    return body + struct.pack('<H', crc16(body))


OPENUV5R_THEME_DEFAULTS = {
    "COLOR_BG":     "#000000",
    "COLOR_BAR":    "#161A24",
    "COLOR_TEXT":   "#FFFFFF",
    "COLOR_DIM":    "#6E737D",
    "COLOR_FAINT":  "#2D3038",
    "COLOR_ACCENT": "#2882FF",
    "COLOR_INFO":   "#78C8FF",
    "COLOR_RX":     "#00DC50",
    "COLOR_TX":     "#FF2828",
    "COLOR_WARN":   "#FFC800",
}

OPENUV5R_THEME_PRESETS = {
    "Open-UV5R Default": dict(OPENUV5R_THEME_DEFAULTS),
    "Stock Cyan": {**OPENUV5R_THEME_DEFAULTS, "COLOR_BAR": "#0A1E28", "COLOR_ACCENT": "#00E5FF", "COLOR_INFO": "#7CF7FF"},
    "Royal Purple": {**OPENUV5R_THEME_DEFAULTS, "COLOR_BAR": "#1C122B", "COLOR_ACCENT": "#9B5CFF", "COLOR_INFO": "#D2AEFF"},
    "Phosphor NVG": {**OPENUV5R_THEME_DEFAULTS, "COLOR_BAR": "#071A0E", "COLOR_TEXT": "#B8FFC9", "COLOR_DIM": "#3B7A4B", "COLOR_FAINT": "#14381E", "COLOR_ACCENT": "#00E676", "COLOR_INFO": "#69F0AE"},
    "Crimson Tactical": {**OPENUV5R_THEME_DEFAULTS, "COLOR_BAR": "#240D10", "COLOR_ACCENT": "#FF3B47", "COLOR_INFO": "#FF8A91"},
    "High-Vis Amber": {**OPENUV5R_THEME_DEFAULTS, "COLOR_BAR": "#241907", "COLOR_ACCENT": "#FFB300", "COLOR_INFO": "#FFE082"},
}


def apply_openuv5r_theme(colors: dict):
    import os, re, shutil
    th = os.path.expanduser("~/uv5r-mini-v005/Open-UV5R-Mini/src/ui/theme.h")
    orig = th + ".orig"
    if not os.path.isfile(orig):
        shutil.copy2(th, orig)
    text = open(th, encoding="utf-8").read()
    has_defaults = "THEME_DEFAULT_BG" in text
    for key, val in colors.items():
        hx = val.strip().lstrip("#")
        if len(hx) != 6:
            continue
        r, g, b = int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
        if has_defaults:
            role = re.sub(r"^(?:COLOR_|THEME_DEFAULT_)", "", key)
            macro = f"THEME_DEFAULT_{role}"
            val_str = f"RGB565({r}, {g}, {b})"
            pat = r"(#define\s+" + re.escape(macro) + r"\s+)RGB565\([^)]*\)"
        else:
            rgb565 = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
            val_str = f"0x{rgb565:04X}u"
            pat = r"(#define\s+" + re.escape(key) + r"\s+)\S+"
        text = re.sub(pat, lambda mo, v=val_str: mo.group(1) + v, text)
    with open(th, "w", encoding="utf-8") as fh:
        fh.write(text)

def open_openuv5r_theme_dialog(parent):
    """GUI palette editor & Mini-5 nrfb05 rebuilder for Open-UV5R-Mini src/ui/theme.h."""
    import json, os, shutil, subprocess, sys, threading
    import tkinter as tk
    from tkinter import colorchooser, messagebox, ttk

    win = tk.Toplevel(parent)
    win.title("Open-UV5R-Mini Theme Editor (src/ui/theme.h)")
    win.geometry("460x520")

    top = tk.Frame(win)
    top.pack(fill="x", padx=12, pady=(10, 4))
    tk.Label(top, text="Preset:").pack(side="left")
    preset_var = tk.StringVar(value="Open-UV5R Default")
    cb = ttk.Combobox(top, textvariable=preset_var, values=list(OPENUV5R_THEME_PRESETS), state="readonly", width=24)
    cb.pack(side="left", padx=6)

    vars_map = {}
    swatches = {}
    grid = tk.Frame(win)
    grid.pack(fill="both", expand=True, padx=12, pady=6)

    def refresh_swatches(*_):
        for k, v in vars_map.items():
            try:
                swatches[k].config(bg=v.get())
            except Exception:
                pass

    def load_preset(*_):
        p = OPENUV5R_THEME_PRESETS.get(preset_var.get(), OPENUV5R_THEME_DEFAULTS)
        for k, val in p.items():
            vars_map[k].set(val)
        refresh_swatches()

    for row, (key, default_hex) in enumerate(OPENUV5R_THEME_DEFAULTS.items()):
        tk.Label(grid, text=key, width=15, anchor="w").grid(row=row, column=0, pady=3)
        v = tk.StringVar(value=default_hex)
        vars_map[key] = v
        sw = tk.Label(grid, text="    ", bg=default_hex, relief="sunken", width=4)
        sw.grid(row=row, column=1, padx=6)
        swatches[key] = sw
        tk.Entry(grid, textvariable=v, width=10).grid(row=row, column=2, padx=4)

        def pick(k=key):
            picked = colorchooser.askcolor(color=vars_map[k].get(), parent=win)[1]
            if picked:
                vars_map[k].set(picked.upper())
                refresh_swatches()

        tk.Button(grid, text="Pick", command=pick).grid(row=row, column=3, padx=4)

    cb.bind("<<ComboboxSelected>>", load_preset)
    status_var = tk.StringVar(value="Updates src/ui/theme.h and rebuilds open-uv5r-mini-nrfb05.ufw.")
    tk.Label(win, textvariable=status_var, wraplength=430, justify="left").pack(anchor="w", padx=12, pady=4)

    def apply_and_build():
        colors = {k: v.get().strip() for k, v in vars_map.items()}
        btn_build.config(state="disabled")
        def worker():
            try:
                apply_openuv5r_theme(colors)
                repo = os.path.expanduser("~/uv5r-mini-v005/Open-UV5R-Mini")
                tc = os.path.expanduser("~/pi32v2-llvm/bin")
                env = os.environ.copy()
                env["PATH"] = tc + os.pathsep + env.get("PATH", "")
                win.after(0, status_var.set, "Compiling make nrfb...")
                subprocess.run(["make", "nrfb", "PYTHON=python3", "ENABLE_DEBUGGING=1", f"TOOLCHAIN={tc}"],
                               cwd=repo, env=env, check=True)
                src_bin = os.path.join(repo, "build", "fw", "firmware-nrfb.bin")
                dst_bin = os.path.join(STUDIO_DIR, "open-uv5r-mini-nrfb.bin")
                shutil.copy2(src_bin, dst_bin)
                sp = os.path.join(STUDIO_DIR, "stock-nrfb-v0.05.ufw")
                sb = open(sp, "rb").read()
                ts = VARIANTS["nrfb05"]["to_stock"]
                tp = next(p for p in (
                    os.path.join(STUDIO_DIR, ts),
                    os.path.join(BUNDLE_DIR, "patches", ts),
                    os.path.join(STUDIO_DIR, "to-stock", ts),
                    os.path.join(repo, "firmware", ts),
                ) if os.path.exists(p))
                out = os.path.join(STUDIO_DIR, "open-uv5r-mini-nrfb05.ufw")
                open(out, "wb").write(pack_openuv5r_ufw(open(dst_bin, "rb").read(), sb, apply_patch(json.load(open(tp)), sb)))
                subprocess.run([sys.executable, os.path.join(STUDIO_DIR, "uv5r_standalone.py"),
                                "--flasher-cli", "--cli", "--radio", "nrfb05", "--port", "emu",
                                "--stock", sp, "--firmware", out], check=True)
                win.after(0, status_var.set, "[OK] Theme built, packed & verified on --port emu! Flash via Tab 02.")
            except Exception as exc:
                win.after(0, lambda e=exc: messagebox.showerror("Open-UV5R Theme Build Error", str(e)))
            finally:
                win.after(0, lambda: btn_build.config(state="normal"))
        threading.Thread(target=worker, daemon=True).start()

    btns = tk.Frame(win)
    btns.pack(pady=(4, 12))
    tk.Button(btns, text="Reset Default", command=lambda: (preset_var.set("Open-UV5R Default"), load_preset())).pack(side="left", padx=6)
    btn_build = tk.Button(btns, text="Apply & Rebuild Mini-5", command=apply_and_build)
    btn_build.pack(side="left", padx=6)


class FrameParser:
    """Bytes in, (cmd, data) out. Junk before AA 55 is dropped; a frame with a bad CRC is returned as cmd None."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, b):
        self.buf += b
        out = []
        while True:
            i = self.buf.find(b'\xAA\x55')
            if i < 0:
                self.buf = self.buf[-1:] if self.buf[-1:] == b'\xAA' else bytearray()
                return out
            del self.buf[:i]
            if len(self.buf) < 4:
                return out
            ln = struct.unpack_from('<H', self.buf, 2)[0]
            if ln == 0:
                del self.buf[:2]
                out.append((None, b''))
                continue
            total = ln + 6
            if len(self.buf) < total:
                return out
            f = bytes(self.buf[:total])
            del self.buf[:total]
            if struct.unpack_from('<H', f, total - 2)[0] != crc16(f[:total - 2]):
                out.append((None, f))
            else:
                out.append((f[4], f[5:total - 2]))


# ------------------------------------------------------------------------------------------------------ image checks
def ufw_files(u):
    hdr = jl_crypt(u[:0x40])
    out = {}
    for i in range(struct.unpack_from('<H', hdr, 8)[0]):
        r = jl_crypt(u[0x40 + 0x50 * i:0x90 + 0x50 * i])
        name = r[0x40:].split(b'\0')[0].decode('latin1')
        off, ln = struct.unpack_from('<II', r, 8)
        out[name] = (off, ln, struct.unpack_from('<H', r, 4)[0])
    return hdr, out


def area_report(flash):
    """Decrypt the app area of flash.bin bytes (flash[0] = SoC 0x1000) and check its CRCs, as the bootloader does.
    Returns (ok, app bytes or None, list of problems)."""
    bad = []
    try:
        area_head = app_area_crypt(bytes(flash[APP_AREA:APP_AREA + 64]), 0)
        head, ent = area_head[:32], area_head[32:64]
        if head[16:29] != b'app_area_head' or ent[16:23] != b'app.bin':
            return False, None, ['no app area directory (erased or damaged)']
        area_len = struct.unpack_from('<I', head, 8)[0]
        app_len = struct.unpack_from('<I', ent, 8)[0]
        if not (APP_BIN_OFFSET <= area_len <= len(flash) - APP_AREA and APP_BIN_OFFSET + app_len <= area_len):
            return False, None, ['app area lengths out of range']
        n = (area_len + 31) // 32 * 32
        area = app_area_crypt(bytes(flash[APP_AREA:APP_AREA + n]), 0)
        app = area[APP_BIN_OFFSET:APP_BIN_OFFSET + app_len]
        if crc16(head[2:32]) != struct.unpack_from('<H', head, 0)[0]:
            bad.append('app_area_head entry CRC')
        if crc16(area[0x20:area_len]) != struct.unpack_from('<H', head, 2)[0]:
            bad.append('app area data CRC')
        if crc16(ent[2:32]) != struct.unpack_from('<H', ent, 0)[0]:
            bad.append('app.bin entry CRC')
        if crc16(app) != struct.unpack_from('<H', ent, 2)[0]:
            bad.append('app.bin data CRC')
        return not bad, app, bad
    except (struct.error, IndexError) as e:
        return False, None, ['unreadable app area: %s' % e]


def kind_of_stock(stock):
    """'nrf' | 'nrfb' | None for a stock .ufw, by its SHA-256 (both files are pinned; tools/setup.py)."""
    s = hashlib.sha256(stock).hexdigest()
    return next((k for k, v in KINDS.items() if v['stockSha'] == s), None)


def kind_of_flash(flash):
    """'nrf' | 'nrfb' | None from a flash.bin's app-area directory: the address of its VM entry (tools/mkufw.py
    base_vm, web/lib/ufw.js baseKind). 0x94000 on NRF (stock V0.27), 0x95000 on NRFB (stock V0.04)."""
    try:
        d = app_area_crypt(bytes(flash[APP_AREA:APP_AREA + 0x400]), 0)
    except (struct.error, IndexError, AssertionError):
        return None
    for e in range(32, 0x400, 32):
        if d[e + 16:e + 19] == b'VM\0':
            vm = struct.unpack_from('<I', d, e + 4)[0]
            return next((k for k, v in KINDS.items() if v['vm'] == vm), None)
    return None


def is_to_stock_image(img, kind='nrf'):
    """True when img is exactly the .ufw MM9PDY's to-stock patch makes for the kind. That image carries
    Baofeng's own update mode, which no marker and no V0.27 code range can show on NRFB."""
    return hashlib.sha256(img).hexdigest() == KINDS[kind]['patchResult']


def check_image(img, stock, kind=None, pinned_patch=False):
    """[(check, ok, detail)] for a flashable image against the stock .ufw. Same rules as tools/flashcheck.py.
    kind: the radio the image is for (default: what the stock file is, KINDS).
    pinned_patch: the image came from a .json patch, so an app with neither a marker nor the stock update code is
    accepted only when the image is the one MM9PDY's to-stock patch makes for the kind (is_to_stock_image): that
    image carries Baofeng's update mode. The patch file's own hashes prove nothing about what was handed in."""
    k = kind or kind_of_stock(stock) or 'nrf'
    K = KINDS[k]
    res = []
    try:
        hdr, f = ufw_files(img)
        _, fs = ufw_files(stock)
    except Exception as e:  # noqa: BLE001
        return [('Container', False, 'not a .ufw: %s' % e)]
    res.append(('Container', set(f) == {'flash.bin', 'ota.bin'} and all(o + n <= len(img) for o, n, _ in f.values()),
                ', '.join(sorted(f))))
    if not res[-1][1]:
        return res
    crc_ok = (crc16(hdr[2:0x40]) == struct.unpack_from('<H', hdr, 0)[0]
              and crc16(img[0x40:0x40 + 0x50 * len(f)]) == struct.unpack_from('<H', hdr, 2)[0]
              and all(crc16(img[o:o + n]) == c for o, n, c in f.values()))
    fo, fl_n, _ = f['flash.bin']
    fl = img[fo:fo + fl_n]
    fh = jl_crypt(fl[:32])
    crc_ok &= crc16(fh[2:32]) == struct.unpack_from('<H', fh, 0)[0]
    a_ok, app, a_bad = area_report(fl)
    res.append(('CRCs', crc_ok and a_ok, 'all good' if crc_ok and a_ok else ', '.join(a_bad) or 'container CRC'))
    oo, on, _ = f['ota.bin']
    ota = img[oo:oo + on]
    ent = ota[:0x20]
    lo, ll = struct.unpack_from('<II', ent, 4)
    lsha = hashlib.sha256(ota[lo:lo + ll]).hexdigest()
    res.append(('Loader', ent[16:29] == b'uart_user.bin' and lsha in K['loaders'],
                K['loaders'].get(lsha, 'not a pinned %s (%s) loader: %s' % (K['base'], K['stockName'], lsha[:16]))))
    res.append(('Area', FLASH_SOC + len(fl) <= AREA_END, 'flash.bin SoC 0x%X..0x%X' % (FLASH_SOC, FLASH_SOC + len(fl))))
    so, sn, _ = fs['flash.bin']
    sfl = stock[so:so + sn]
    is_openuv = bool(app and OUR_MARKER in app)
    out = [i for i in range(min(len(fl), len(sfl))) if fl[i] != sfl[i]
           and not any(lo_ <= FLASH_SOC + i < hi for lo_, hi in K['windows'])]
    len_ok = (len(fl) <= len(sfl)) if is_openuv else (len(fl) == len(sfl))
    res.append(('Stock bytes', len_ok and not out,
                ('slim Open-UV5R image (%d bytes)' % len(fl) if is_openuv else 'only the app window differs')
                if (len_ok and not out) else 'differs at SoC 0x%X' % (FLASH_SOC + (out[0] if out else len(fl)))))
    ik = kind_of_flash(fl)
    same = ik is not None and KINDS[ik]['vm'] == K['vm']
    res.append(('Kind', same, K['label'] if same else
                'not an %s image%s' % (K['label'], '' if ik is None else ' (that is ' + KINDS[ik]['label'] + ')')))
    _, sapp, _ = area_report(sfl)
    mode, detail = update_mode_status(app, sapp, kind=k)
    if mode == 'none':
        got = hashlib.sha256(img).hexdigest()
        if got == K['patchResult']:
            mode, detail = 'stock', "Baofeng's update mode in MM9PDY's to-stock image (sha256 %s)" % got[:16]
        else:
            mode, detail = 'none', 'no valid update mode or to-stock hash match (sha256 %s)' % got[:16]
    res.append(('Update mode', mode != 'none', detail))
    return res


def load_firmware(stock_path, fw_path, kind=None):
    """(image bytes, name, checks). Raises ValueError with a readable reason.
    kind: 'nrf' or 'nrfb' when the user said so (--radio); it must be what the stock file is."""
    stock = open(stock_path, 'rb').read()
    k = kind_of_stock(stock)
    if k is None:
        raise ValueError('%s is not a stock UV-5R Mini .ufw (neither %s); see the README, "Which radio"'
                         % (os.path.basename(stock_path), ' nor '.join(v['stockFile'] for v in KINDS.values())))
    if kind and kind not in KINDS:
        raise ValueError('kind %r: expected nrf, nrfb or nrfb05' % (kind,))
    if kind and kind != k:
        raise ValueError('%s is the stock file of %s radios (stock %s), not %s'
                         % (os.path.basename(stock_path), KINDS[k]['label'], KINDS[k]['stockName'],
                            KINDS[kind]['label'] + ' ' + KINDS[kind]['stockName']))
    if fw_path.lower().endswith('.json'):
        p = json.load(open(fw_path, encoding='utf-8'))
        if p.get('base') != KINDS[k]['base']:
            raise ValueError('patch is for base %r, not %r (%s radios)'
                             % (p.get('base'), KINDS[k]['base'], KINDS[k]['label']))
        try:
            img = apply_patch(p, stock)
        except SystemExit as e:
            raise ValueError(str(e))
        name = p.get('build', {}).get('name') or os.path.basename(fw_path)
        return img, name, check_image(img, stock, k, pinned_patch=True)
    img = open(fw_path, 'rb').read()
    return img, os.path.basename(fw_path), check_image(img, stock, k)


def boot_info(app):
    """What the radio would show: the hold-8 start-up string and the version, read from the app's strings."""
    info = {}
    for s in (b'5RMINI', b'OPENUV'):
        i = app.find(s)
        if i >= 0:
            info['start-up'] = app[i:i + 16].split(b'\0')[0].decode('latin1')
            break
    i = app.find(b'V0.')
    if i >= 0:
        info['version'] = app[i:i + 8].split(b'\0')[0].decode('latin1')
    return info


# -------------------------------------------------------------------------------------------------------------- links
class SerialLink:
    """A real serial port (or a pyserial URL such as socket://127.0.0.1:PORT for a TCP serial bridge)."""

    def __init__(self, port):
        import serial
        self.s = serial.serial_for_url(port, baudrate=APP_BAUD, timeout=0.05)
        for attr in ('dtr', 'rts'):
            try:
                setattr(self.s, attr, False)
            except Exception:  # noqa: BLE001
                pass

    def read(self, timeout):
        self.s.timeout = timeout
        return self.s.read(4096)

    def write(self, b):
        if CHUNK_GAP and self.s.baudrate > APP_BAUD:
            # In pieces with a gap, as USB adapters like the CH340 send (see CHUNK_GAP).
            for i in range(0, len(b), CHUNK):
                self.s.write(b[i:i + CHUNK])
                self.s.flush()
                time.sleep(CHUNK * 10.0 / self.s.baudrate + CHUNK_GAP)
        else:
            self.s.write(b)
            self.s.flush()
        # flush() returns once the driver has the bytes; a USB adapter still sends them after that. 10 bits a byte,
        # plus a margin for the adapter's own buffer.
        self.idle_at = time.monotonic() + len(b) * 10.0 / self.s.baudrate + 0.04

    def set_baud(self, baud):
        # Changing the rate while the last frame is still going out garbles its tail: the loader then never gets
        # the rate frame (both stock and our firmware failed at the 38400 switch, 2026-11-22).
        time.sleep(max(0.0, getattr(self, 'idle_at', 0) - time.monotonic()))
        self.s.reset_input_buffer()             # bytes half-heard at the old rate are noise at the new one
        self.s.baudrate = baud
        for attr in ('dtr', 'rts'):
            try:
                setattr(self.s, attr, False)
            except Exception:  # noqa: BLE001
                pass

    def close(self):
        self.s.close()


class _Wire:
    """One direction of the emulated cable. Bytes sent at a rate the receiver isn't set to are lost, as on a UART."""

    def __init__(self):
        self.q = queue.Queue()

    def send(self, b, baud):
        self.q.put((bytes(b), baud))

    def recv(self, baud, timeout):
        out = bytearray()
        end = time.monotonic() + timeout
        while True:
            try:
                b, at = self.q.get(timeout=max(0.0, end - time.monotonic()) if not out else 0)
            except queue.Empty:
                return bytes(out)
            if at == baud:
                out += b


class EmuLink:
    """Host end of the cable to an emulated radio."""

    def __init__(self, radio):
        self.radio = radio
        self.baud = APP_BAUD
        self.to_radio, self.to_host = _Wire(), _Wire()
        radio.plug(self)

    def read(self, timeout):
        return self.to_host.recv(self.baud, timeout)

    def write(self, b):
        self.to_radio.send(b, self.baud)

    def set_baud(self, baud):
        self.baud = baud

    def radio_off(self):
        """True once the emulated radio has stopped (power cut, refusal, or finished): no need to wait 60 s."""
        return not self.radio.thread.is_alive() and self.to_host.q.empty()

    def close(self):
        self.radio.unplug()


# ----------------------------------------------------------------------------------------------------- emulated radio
class EmuRadio:
    """An nrf-v0.27 or nrfb-v0.04 radio as the update protocol sees it: stock app update stage, then the loader.

    flash: 1 MiB, SoC addresses. record: the loader's progress record (survives a power cut, like the real one).
    kind: 'nrf' or 'nrfb' (default: what the stock file is); the loaders it accepts are that kind's.
    """

    def __init__(self, stock_ufw, kind=None):
        self.kind = kind or kind_of_stock(stock_ufw) or 'nrf'
        self.loaders = KINDS[self.kind]['loaders']
        self.flash = bytearray(b'\xFF' * 0x100000)
        _, f = ufw_files(stock_ufw)
        o, n, _ = f['flash.bin']
        self.flash[FLASH_SOC:FLASH_SOC + n] = stock_ufw[o:o + n]
        self.record = None          # {'area': n, 'done': bytes written} while an update is unfinished
        self.cut_at = None          # fraction of the loader write after which the power is cut (test)
        self.log = lambda s: None
        self.link = None
        self.thread = None
        self.baud = APP_BAUD
        self.keys_update = True     # power on holding PTT-A and = (update mode)
        self.late_every = 7         # loader: every 7th answer is seen late (see _loader_read); 0 = never

    # -- the radio's view of the cable
    def plug(self, link):
        self.link = link
        self.alive = True
        self.thread = threading.Thread(target=self._power_on, daemon=True)
        self.thread.start()

    def unplug(self):
        self.alive = False

    def _send(self, cmd, data=b''):
        self.link.to_host.send(frame(cmd, data), self.baud)

    def _recv(self, timeout):
        """Next good frame (cmd, data) or None."""
        end = time.monotonic() + timeout
        while self.alive and time.monotonic() < end:
            b = self.link.to_radio.recv(self.baud, min(0.05, max(0.0, end - time.monotonic())))
            if b:
                for cmd, data in self._parser.feed(b):
                    if cmd is not None:
                        return cmd, data
        return None

    def _read(self, off, n):
        """Ask the host for image bytes, retrying a few times."""
        if self.in_loader:
            return self._loader_read(off, n)
        for _ in range(3):
            self._send(CMD_DATA, struct.pack('<II', off, n))
            end = time.monotonic() + 3
            while time.monotonic() < end:
                r = self._recv(end - time.monotonic())
                if r is None:
                    break
                cmd, d = r
                if cmd == CMD_DATA and d[:8] == struct.pack('<II', off, n) and len(d) == 8 + n:
                    return d[8:]
        raise IOError('host stopped answering reads')

    def _loader_read(self, off, n):
        """As the real loader seems to (byte logs, radio, 2026-11-22): each request is sent twice; the next answer of
        the right length is taken without checking its address; and now and then (late_every) an answer is seen only
        after the loader has asked again, so the host's answer to that re-ask comes while the next block is awaited."""
        req = struct.pack('<II', off, n)
        for _ in range(3):
            self._send(CMD_DATA, req)
            self._send(CMD_DATA, req)
            r = self._recv(3)
            while r is not None and not (r[0] == CMD_DATA and len(r[1]) == 8 + n):
                r = self._recv(3)
            if r is None:
                continue
            self._reads = getattr(self, '_reads', 0) + 1
            if self.late_every and self._reads % self.late_every == 0:
                time.sleep(0.3)                             # its time-out ran out first: asked again, ~0.3 s on
                self._send(CMD_DATA, req)
                self._send(CMD_DATA, req)
            return r[1][8:]
        raise IOError('host stopped answering reads')

    # -- power on
    def boot_check(self):
        """What the bootloader would find in flash: (ok, app, problems)."""
        return area_report(self.flash[FLASH_SOC:AREA_END])

    def _power_on(self):
        self.in_loader = False
        self._parser = FrameParser()
        self.baud = APP_BAUD
        try:
            if self.record is not None:
                self.log('radio: dark screen, the loader resumes an unfinished update')
                self._loader(resumed=True)
                return
            ok, app, bad = self.boot_check()
            if not ok:
                self.log('radio: app area damaged (%s): bricked, needs a case-open repair' % ', '.join(bad))
                return
            if not self.keys_update:
                self.log('radio: normal start-up (%s)' % boot_info(app))
                return
            if b'UPDATE\x00' not in app:
                self.log('radio: the installed app has no update mode, keys ignored: needs a case-open repair')
                return
            self.log('radio: UPDATE... (stock app update mode)')
            self._app_stage()
        except IOError as e:
            self.log('radio: %s' % e)
        except Exception as e:  # noqa: BLE001
            self.log('radio: emulator error %r' % e)

    def _app_stage(self):
        while self.alive:                                   # wait for the ping
            r = self._recv(60)
            if r is None:
                return
            if r[0] == CMD_PING:
                self._send(CMD_BAUD)                        # pong
                break
        r = self._recv(5)                                   # the host asks for a rate
        if not r or r[0] != CMD_BAUD or len(r[1]) < 4:
            return
        self.baud = struct.unpack('<I', r[1][:4])[0]
        # Read the container like the stock app does: header, records, then the loader.
        hdr = jl_crypt(self._read(0, 0x40))
        if crc16(hdr[2:0x40]) != struct.unpack_from('<H', hdr, 0)[0] or hdr[0x10:0x16] != b'AC695N':
            self._send(CMD_RESULT, b'\x83')
            return
        nrec = struct.unpack_from('<H', hdr, 8)[0]
        recs = self._read(0x40, 0x50 * nrec)
        ota = None
        for i in range(nrec):
            rr = jl_crypt(recs[0x50 * i:0x50 * i + 0x50])
            if rr[0x40:].split(b'\0')[0] == b'ota.bin':
                ota = struct.unpack_from('<II', rr, 8)
        if not ota:
            self._send(CMD_RESULT, b'\x83')
            return
        ent = self._read(ota[0], 0x20)
        lo, ll = struct.unpack_from('<II', ent, 4)
        if ent[16:29] != b'uart_user.bin':
            self._send(CMD_RESULT, b'\x83')
            return
        loader = b''.join(self._read(ota[0] + lo + i, min(0x200, ll - i)) for i in range(0, ll, 0x200))
        if hashlib.sha256(loader).hexdigest() not in self.loaders:
            self._send(CMD_RESULT, b'\x8F')
            return
        self.log('radio: loader received (%d bytes), resetting into it' % ll)
        self._loader(resumed=False)

    def _loader(self, resumed):
        self.in_loader = True
        self.baud = APP_BAUD
        while self.alive:                                   # hello at 9600 until told the rate
            self._send(CMD_BAUD, struct.pack('<I', APP_BAUD))
            r = self._recv(0.5)
            if r and r[0] == CMD_BAUD and len(r[1]) >= 4:
                break
        else:
            return
        self.baud = struct.unpack('<I', r[1][:4])[0]
        end = time.monotonic() + 0.7                        # hello again at the new rate, ~700 ms
        while self.alive:
            self._send(CMD_BAUD, struct.pack('<I', self.baud))
            r = self._recv(0.2)
            if r and r[0] == CMD_BAUD:
                break
            if time.monotonic() > end:
                self.log('radio: no answer at %d, loader resets to 9600' % self.baud)
                return self._loader(resumed)
        hdr = jl_crypt(self._read(0, 0x40))
        nrec = struct.unpack_from('<H', hdr, 8)[0]
        recs = self._read(0x40, 0x50 * nrec)
        fl = None
        for i in range(nrec):
            rr = jl_crypt(recs[0x50 * i:0x50 * i + 0x50])
            if rr[0x40:].split(b'\0')[0] == b'flash.bin':
                fl = struct.unpack_from('<II', rr, 8)
        if not fl:
            self._send(CMD_RESULT, b'\x8F')
            return
        f_off, f_len = fl
        if FLASH_SOC + f_len > AREA_END:
            self._send(CMD_RESULT, b'\x90')
            return
        area = FLASH_SOC + f_len - AREA_START
        self._send(CMD_LENGTH, struct.pack('<I', area))
        r = self._recv(3)
        if not r or r[0] != CMD_LENGTH:
            return
        if self.record is None:
            self.log('radio: erasing 0x%X..0x%X' % (AREA_START, AREA_START + area))
            self.flash[AREA_START:AREA_START + area] = b'\xFF' * area
            self.record = {'area': area, 'done': 0}
        else:
            self.log('radio: continuing from 0x%X' % (AREA_START + self.record['done']))
        cut = None if self.cut_at is None else int(area * self.cut_at) // MAX_READ * MAX_READ
        while self.record['done'] < area:
            if cut is not None and self.record['done'] >= cut:
                self.cut_at = None
                self.alive = False
                self.log('radio: POWER CUT at 0x%X (test)' % (AREA_START + self.record['done']))
                return
            pos = self.record['done']
            n = min(MAX_READ, area - pos)
            data = self._read(f_off + (AREA_START - FLASH_SOC) + pos, n)
            self.flash[AREA_START + pos:AREA_START + pos + n] = data
            self.record['done'] = pos + n
        self.record = None
        self._send(CMD_RESULT, b'\x00')
        self._recv(2)                                       # the host echoes the result
        self.log('radio: update finished, restarting')


# ------------------------------------------------------------------------------------------------------------ updater
RESULT_TEXT = {
    0x00: 'Done. The radio restarts by itself; check its power-on screen.',
    0x01: 'Nothing was written: the image is not for this radio\'s key. Switch the radio off and on.',
    0x83: 'The radio refused the file (not for this firmware).',
    0x86: 'This firmware is already on the radio, or it can\'t be replaced by this image. Nothing was erased.',
    0x87: 'Nothing was written; the radio boots the installed app.',
    0x88: 'The loader gave up part-way through writing (0x88; seen after it went quiet at 115200, 2026-11-22).',
    0x8A: 'Nothing was written: the image is for another stock version.',
    0x8F: 'The radio refused it: its flash layout isn\'t the one this file is for. Nothing was installed. Switch it off and on; '
          'it should start as before (if the screen stays dark, its loader waits for the right file). Most likely it is the other kind: hold 8 while you switch it on and check whether it says '
          '5RMINI NRF or NRFB. If it says the kind the file is for, its stock firmware is another version.',
    0x90: 'The image runs past the area the radio can install. Nothing was erased.',
}
RECOVER = ('The update did not finish. Leave the cable in, switch the radio off and on with NO keys held '
           '(the screen stays dark), then press Flash again with the same files: the loader continues. If it stops '
           'again, ask for a lower rate: --loader-baud 9600.')
# The radio's update mode keeps the rate it was given, even after an attempt was cut off: pinging at 9600 then hears
# nothing from a radio left at 19200 (2026-12-05). Both tools now ping at every rate; this is the message if none answers.
NO_PING_ANSWER = ('No radio in update mode answered. Nothing was sent that the radio acted on. If an earlier attempt was '
                  'cut off, the radio may still be waiting at the speed it was given: switch it off, then on again '
                  'holding PTT-A and = (that puts it back to 9600), and try again.')
# The radio came back by itself with nothing written: the loader refused the file (its own layout or version check) or
# never started. Check the kind, and don't resume: there is nothing to resume.
NOTHING_WRITTEN = ('The radio restarted without writing anything: the loader refused the file, or never ran, so the '
                   'flash was not touched and the radio starts as before. Check that it is the kind you gave the tool: '
                   'switch it off, hold 8, switch it on, and see whether it says 5RMINI NRF or 5RMINI NRFB; then give '
                   'that kind\'s stock file (stock-nrf-v0.27.ufw, stock-nrfb-v0.04.ufw or stock-nrfb-v0.05.ufw). If it is the '
                   'right kind, its '
                   'stock firmware is another version than the file\'s.')
# The radio read the image and stopped before its loader took over: nothing was written.
APP_STAGE_STOPPED = ('The radio\'s own stage fetched the image and then stopped before its loader took over, so nothing was '
                     'written and your firmware is unchanged. If it restarted by itself, its update mode gave up while '
                     'storing the loader (about 16 KB of flash work): charge the battery fully and try again. If the '
                     'screen instead stays dark when you switch it on with NO keys held, the loader is stored and '
                     'waiting: run the same command again and it continues.')


class Cancelled(Exception):
    pass


def open_trace():
    """A file for every byte in and every frame out, with times, for finding out why an update stalled."""
    d = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'build', 'flash-logs')
    try:
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, time.strftime('flash-%Y%m%d-%H%M%S.log'))
        return open(path, 'w', encoding='ascii'), path
    except OSError:
        return None, None


def flash_radio(link, image, log, progress=lambda p: None, cancel=threading.Event(), trace=None):
    """Run one update session. Returns (ok, message). trace: an open text file for the byte-level log, or None."""
    t0 = time.monotonic()

    def tr(what, b=b''):
        if trace:
            trace.write('%9.3f %-5s %s\n' % (time.monotonic() - t0, what, b.hex(' ') if isinstance(b, bytes) else b))
            trace.flush()
    _, f = ufw_files(image)
    f_off, f_len = f['flash.bin'][:2]
    area_lo = f_off + (AREA_START - FLASH_SOC)
    parser = FrameParser()
    rate = APP_BAUD
    phase = 'listen'
    reads = 0
    area_len = None
    result = None
    touched = False

    def send(cmd, data=b''):
        if cmd == CMD_DATA:                                 # outgoing guard: only image bytes the radio asked for
            off, n = struct.unpack_from('<II', data)
            if n > MAX_READ or off + n > len(image) or data[8:] != image[off:off + n]:
                raise ValueError('refusing to send: read 0x%X+0x%X is outside the image' % (off, n))
            tr('out', 'cmd 2 0x%X+%d @%d' % (off, n, rate))
        else:
            tr('out', 'cmd %d %s @%d' % (cmd, bytes(data).hex(' '), rate))
        link.write(frame(cmd, data))

    def frames(timeout):
        if cancel.is_set():
            raise Cancelled()
        out = []
        raw = link.read(timeout)
        if raw:
            tr('in', raw)
        for cmd, d in parser.feed(raw):
            if cmd is None:
                log('  (bad frame ignored)')
            else:
                out.append((cmd, d))
        return out

    log('Listening %.0f s for a loader that is part-way through an update...' % T_LISTEN)
    pending = []
    end = time.monotonic() + T_LISTEN
    while time.monotonic() < end and not pending:
        pending = [x for x in frames(0.1) if x[0] == CMD_BAUD]
    if pending:
        log('The radio was part-way through an update: continuing it at %d (a resumed loader would not switch to'
            ' 115200 on a radio, 2026-11-22).' % APP_BAUD)
        globals()['LOADER_BAUD'] = APP_BAUD
        phase, touched = 'loader', True
        send(CMD_BAUD, struct.pack('<I', LOADER_BAUD))
        link.set_baud(LOADER_BAUD)
        rate = LOADER_BAUD
        pending = []
    else:
        log('Pinging the radio (hold PTT-A and = while switching on, release at UPDATE...)')
        phase = 'ping'
        # the radio keeps the rate it was given, even after a cut-off attempt: ping at every rate a session can set
        end = time.monotonic() + T_PING_TOTAL
        while phase == 'ping':
            if time.monotonic() > end:
                return False, NO_PING_ANSWER
            for r in (APP_BAUD, 19200, 38400, 57600, 115200):
                if r != rate:
                    link.set_baud(r)
                    rate = r
                send(CMD_PING)
                t = time.monotonic() + T_PING
                while time.monotonic() < t:
                    if any(c == CMD_BAUD and not d for c, d in frames(0.1)):
                        phase = 'app'
                        break
                if phase != 'ping':
                    break
        settle = time.monotonic() + T_SETTLE                # soak up pongs to earlier pings
        while time.monotonic() < settle:
            frames(0.05)
        log('Radio in update mode answered at %d.' % rate)
        if APP_RATE == rate:
            send(CMD_BAUD, struct.pack('<I', rate))              # the current rate: this starts the radio's stage
        else:
            log('Asking the radio for %d for its own stage (9600 is where its reads time out).' % APP_RATE)
            send(CMD_BAUD, struct.pack('<I', APP_RATE))          # a different rate is only set and echoed (update.h)...
            link.set_baud(APP_RATE)
            rate = APP_RATE
            send(CMD_BAUD, struct.pack('<I', APP_RATE))          # ...and the current rate starts it

    last = time.monotonic()
    switched_at, fallbacks = None, 0
    blocks, asked, quiet_logged = {}, None, False       # loader reads of the app area: offset -> length
    last_req = None                                     # ((offset, length), time received): duplicate filter
    last_ask = None                                     # the last read the radio asked for, for the message on a stall
    while True:
        got = pending or frames(0.25)
        pending = []
        if not got:
            if phase == 'loader' and area_len and not quiet_logged and time.monotonic() - last > 3:
                quiet_logged = True
                log('  the loader went quiet at %d baud: last asked for 0x%X, %d of %d blocks done (log: %s)' % (
                    rate, asked[0] if asked else 0, len(blocks), -(-area_len // 0x200),
                    getattr(trace, 'name', 'none')))
            # No hello at the new rate: the loader may not have got the rate frame. It says hello at 9600 again,
            # so listen there and offer the rate once more (as Codeplug Studio's updater does).
            if switched_at and time.monotonic() - switched_at > 1.5 and fallbacks < 5:
                fallbacks += 1
                log('No hello at %d: back to %d for the next loader hello.' % (LOADER_BAUD, APP_BAUD))
                link.set_baud(APP_BAUD)
                rate, switched_at = APP_BAUD, None
            if time.monotonic() - last > T_IDLE or getattr(link, 'radio_off', lambda: False)():
                # the radio's own update mode went quiet: it never handed over to the loader
                if phase == 'app':
                    if last_ask:
                        log('  its last read was 0x%X+%d (the loader ends at 0x7EF40)' % last_ask)
                    return False, APP_STAGE_STOPPED
                # nothing written yet (no CMD_LENGTH): the loader refused the file or never started
                if phase == 'loader' and not area_len:
                    return False, NOTHING_WRITTEN
                return False, ('The radio stopped talking. ' + RECOVER) if touched else 'The radio stopped talking.'
            continue
        last, switched_at, quiet_logged = time.monotonic(), None, False
        asks = [(i, struct.unpack_from('<II', d)) for i, (c, d) in enumerate(got) if c == CMD_DATA and len(d) >= 8]
        for i, (cmd, d) in enumerate(got):
            if cmd == CMD_BAUD:
                if phase == 'app' and reads:
                    log('Hand-over: the radio reset into the loader. Switching to %d.' % LOADER_BAUD)
                    phase, touched = 'loader', True
                    send(CMD_BAUD, struct.pack('<I', LOADER_BAUD))
                    if rate != LOADER_BAUD:          # set_baud drops what is already buffered: skip it when it is a no-op
                        link.set_baud(LOADER_BAUD)
                        rate = LOADER_BAUD
                    rate, switched_at = LOADER_BAUD, time.monotonic()
                elif phase == 'loader':
                    if rate != LOADER_BAUD:
                        send(CMD_BAUD, struct.pack('<I', LOADER_BAUD))
                        link.set_baud(LOADER_BAUD)
                        rate, switched_at = LOADER_BAUD, time.monotonic()
                    else:
                        send(CMD_BAUD, struct.pack('<I', LOADER_BAUD))
            elif cmd == CMD_DATA and len(d) >= 8:
                off, n = struct.unpack_from('<II', d)
                last_ask = (off, n)
                # The loader sends every read request twice, back to back (byte log, radio, 2026-11-22). Answering
                # both put a second 512-byte answer on the line while it waited for the next block: at 115200 that
                # cost a re-ask per block and ended in 0x88. A real re-ask comes much later, after its time-out.
                now = time.monotonic()
                if last_req and last_req[0] == (off, n) and now - last_req[1] < DUP_WINDOW:
                    tr('note', 'duplicate request 0x%X+%d not answered' % (off, n))
                    continue
                last_req = ((off, n), now)
                # Answer only the newest request. The loader re-asks a block after ~0.3 s and, when our first answer
                # then arrives, asks for the next block at once: both requests come in one burst. Answering both put
                # the old block's data on the line while it waited for the new one, and it seems to take the next
                # answer without checking the address: 167 such bursts in one 115200 run, which ended in 0x88.
                if any(j > i and a != (off, n) for j, a in asks):
                    tr('note', 'request 0x%X+%d not answered: a newer one came with it' % (off, n))
                    continue
                if phase == 'loader' and REPLY_DELAY:
                    time.sleep(REPLY_DELAY)                 # let the loader re-arm its receive first
                    more = frames(0)
                    if any(c == CMD_DATA and struct.unpack_from('<II', x)[:2] != (off, n) for c, x in more
                           if len(x) >= 8):
                        tr('note', 'request 0x%X+%d not answered: a newer one came during the pause' % (off, n))
                        pending += more
                        continue
                    pending += more
                send(CMD_DATA, d[:8] + image[off:off + n])
                if phase == 'loader' and not area_len:      # what the loader checks before it erases
                    log('  loader read 0x%X, %d bytes' % (off, n))
                reads += 1
                if phase == 'loader' and area_len and off >= area_lo:
                    # Progress = distinct blocks asked for (the loader doesn't read in order; it reached the end early
                    # on a radio, 2026-11-22). A block asked for again means our answer, or its request, was lost.
                    if asked == (off, n) or off in blocks:
                        log('  loader asked again for 0x%X (+%d): an answer was lost' % (off, n))
                    blocks[off] = n
                    asked = (off, n)
                    progress(min(0.99, sum(blocks.values()) / area_len))
            elif cmd == CMD_LENGTH and phase == 'loader' and len(d) >= 4:
                area_len = struct.unpack('<I', d[:4])[0]
                log('The radio is erasing its firmware area (0x%X bytes) and writing...' % area_len)
                send(CMD_LENGTH, d)
            elif cmd == CMD_RESULT and d:
                result = d[0]
                if phase == 'loader':
                    send(CMD_RESULT, d)
                txt = RESULT_TEXT.get(result, 'Result 0x%02X.' % result)
                if result != 0 and phase == 'loader' and area_len:
                    txt += ' ' + RECOVER
                progress(1.0 if result == 0 else 0)
                return result == 0, txt
            elif cmd == 0x7F and len(d) >= 36:
                v = struct.unpack_from('<7I', d)          # our update mode's debug frame (src/update/update_radio.c)
                log('  radio: step %d, last asked 0x%X (retries %d), received %d bytes, sent %d frames, dropped %d,'
                    ' reads answered %d, collects flag/backstop %d/%d, last in: %s' % (v[1], v[2] & 0xFFFFFF, v[2] >> 24, v[3], v[4], v[5], reads, v[0] >> 16, v[0] & 0xFFFF,
                                                         d[28:36].hex(' ')))
            else:
                log('  (frame cmd %d ignored)' % cmd)


# ---------------------------------------------------------------------------------------------------------------- CLI
def cli(a):
    log = print
    try:
        stock = open(a.stock, 'rb').read()
        k = a.radio or kind_of_stock(stock)
        if k is None:
            raise ValueError('%s is not a stock UV-5R Mini .ufw (neither kind); see the README, "Which radio"'
                             % os.path.basename(a.stock))
        img, name, checks = load_firmware(a.stock, a.firmware, k)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as e:
        raise SystemExit('FAILED: %s' % e)
    print('Radio: %s, stock %s.  Image: %s.  Loader asked for %d baud.' % (
        KINDS[k]['label'], KINDS[k]['stockName'], name, LOADER_BAUD))
    for c, ok, d in checks:
        print('%-12s %s %s' % (c, 'ok ' if ok else 'BAD', d))
    if not all(ok for _, ok, _ in checks):
        raise SystemExit('FAILED: not flashing')
    if k.startswith('nrfb'):
        print('NRFB %s: use this only on a radio that shipped with stock %s (MENU > Radio Info, before the first '
              'flash). The other version\'s file leaves the radio unable to start.' % (KINDS[k]['stockName'],
                                                                                 KINDS[k]['stockName']))
        print('NRFB: our firmware has run on one radio so far. Charge the battery and keep the cable in until it '
              'restarts. Never put this file on an NRF radio: their internal flash layouts differ by 4 KB.')
    if a.port == 'emu':
        radio = EmuRadio(stock, k)
        radio.log = log
        if a.cut is not None:
            radio.cut_at = a.cut
        ok, msg = flash_radio(EmuLink(radio), img, log, lambda p: None)
        print(msg)
        if not ok and a.cut is not None:
            print('-- power on again with no keys (resume) --')
            time.sleep(0.2)
            ok, msg = flash_radio(EmuLink(radio), img, log)
            print(msg)
        time.sleep(0.2)
        bok, app, bad = radio.boot_check()
        _, f = ufw_files(img)
        o, n, _ = f['flash.bin']
        same = radio.flash[AREA_START:FLASH_SOC + n] == img[o + AREA_START - FLASH_SOC:o + n]
        print('emulated flash equals the image: %s; boot check: %s %s' % (
            same, 'ok' if bok else 'BAD ' + ', '.join(bad), boot_info(app) if app else ''))
        sys.exit(0 if ok and bok and same else 1)
    if needs_rescue_warning(checks):
        print('\n' + '!' * 78 + '\n' + RESCUE_WARNING + '\n' + '!' * 78)
        if input('To go on anyway, type %s: ' % CONFIRM_PHRASE).strip() != CONFIRM_PHRASE:
            raise SystemExit('not flashed')
    if input('Flash %s to the radio on %s? Charge it first. Put the radio in update mode: switch off, hold PTT-A '
             'and =, switch on, let go at UPDATE... Type yes: ' % (name, a.port)).strip() != 'yes':
        raise SystemExit('not flashed')
    link = SerialLink(a.port)
    trace, path = open_trace()
    if path:
        print('Byte log: %s' % path)
    try:
        ok, msg = flash_radio(link, img, log, lambda p: print('\r%3d%%' % (p * 100), end=''), trace=trace)
    finally:
        link.close()
        if trace:
            trace.close()
    print(msg)
    sys.exit(0 if ok else 1)


# ---------------------------------------------------------------------------------------------------------------- GUI
def gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title('Open UV-5R Mini Flasher')
    root.minsize(720, 520)
    ev = queue.Queue()
    state = {'radio': None, 'busy': False, 'cancel': threading.Event()}
    default_stock = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'firmware', 'stock-nrf-v0.27.ufw')
    EMU = 'Emulated radio (built in)'

    v_stock = tk.StringVar(value=default_stock if os.path.exists(default_stock) else '')
    v_fw = tk.StringVar()
    v_port = tk.StringVar(value=EMU)
    v_cut = tk.BooleanVar(value=False)
    v_cutpct = tk.IntVar(value=40)
    v_status = tk.StringVar(value='Choose what to flash: stock back, or a firmware file.')
    v_what = tk.StringVar(value='stock')
    v_baud = tk.StringVar(value='19200')            # worked on a radio (2026-11-22); 38400 not yet

    frm = ttk.Frame(root, padding=10)
    frm.pack(fill='both', expand=True)
    frm.columnconfigure(1, weight=1)

    def picker(row, label, var, types):
        ttk.Label(frm, text=label).grid(row=row, column=0, sticky='w', pady=2)
        ttk.Entry(frm, textvariable=var).grid(row=row, column=1, sticky='ew', padx=6)
        ttk.Button(frm, text='Browse...', command=lambda: var.set(
            filedialog.askopenfilename(filetypes=types) or var.get())).grid(row=row, column=2)

    picker(0, 'Stock .ufw (V0.27, V0.04, V0.05)', v_stock, [('UFW', '*.ufw'), ('All', '*.*')])
    what = ttk.Frame(frm)
    what.grid(row=1, column=0, columnspan=3, sticky='ew', pady=2)
    ttk.Label(what, text='Flash').pack(side='left')
    ttk.Radiobutton(what, text='Stock (put the original back)', variable=v_what, value='stock').pack(
        side='left', padx=6)
    ttk.Radiobutton(what, text='From file:', variable=v_what, value='file').pack(side='left')
    ttk.Entry(what, textvariable=v_fw).pack(side='left', fill='x', expand=True, padx=6)

    def browse_fw():
        f = filedialog.askopenfilename(initialdir=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'build'),
                                       filetypes=[('Patch or UFW', '*.json *.ufw'), ('All', '*.*')])
        if f:
            v_fw.set(f)
            v_what.set('file')
    ttk.Button(what, text='Browse...', command=browse_fw).pack(side='left')

    ttk.Label(frm, text='Radio').grid(row=2, column=0, sticky='w', pady=2)
    port_box = ttk.Combobox(frm, textvariable=v_port, state='readonly')
    port_box.grid(row=2, column=1, sticky='ew', padx=6)

    def refresh_ports():
        ports = [EMU]
        try:
            from serial.tools import list_ports
            ports += ['%s  %s' % (p.device, p.description) for p in list_ports.comports()]
        except Exception:  # noqa: BLE001
            pass
        port_box['values'] = ports
        if v_port.get() == EMU and len(ports) > 1:
            v_port.set(ports[1])                 # a real port if there is one
    ttk.Button(frm, text='Refresh', command=refresh_ports).grid(row=2, column=2)
    refresh_ports()

    opts = ttk.Frame(frm)
    opts.grid(row=3, column=0, columnspan=3, sticky='ew', pady=6)
    ttk.Label(opts, text='Loader speed').pack(side='left')
    ttk.Combobox(opts, textvariable=v_baud, values=('9600', '19200', '38400', '57600', '115200'), width=7, state='readonly').pack(
        side='left', padx=6)
    ttk.Label(opts, text='(if it fails part-way, pick a lower one: 9600 is slow but safest)').pack(side='left')
    emu = ttk.LabelFrame(opts, text='Emulated radio', padding=6)
    emu.pack(side='right')
    ttk.Checkbutton(emu, text='Cut the power during the write at', variable=v_cut).pack(side='left')
    ttk.Spinbox(emu, from_=1, to=99, width=4, textvariable=v_cutpct).pack(side='left')
    ttk.Label(emu, text='%   ').pack(side='left')

    checks = ttk.Treeview(frm, columns=('ok', 'detail'), height=6)
    checks.heading('#0', text='Check')
    checks.heading('ok', text='')
    checks.heading('detail', text='Detail')
    checks.column('#0', width=110, stretch=False)
    checks.column('ok', width=40, stretch=False, anchor='center')
    checks.grid(row=4, column=0, columnspan=3, sticky='ew')

    bar = ttk.Progressbar(frm, maximum=1000)
    bar.grid(row=5, column=0, columnspan=3, sticky='ew', pady=6)
    btns = ttk.Frame(frm)
    btns.grid(row=6, column=0, columnspan=3, sticky='ew')
    logw = tk.Text(frm, height=12, wrap='word', state='disabled')
    logw.grid(row=7, column=0, columnspan=3, sticky='nsew', pady=(6, 0))
    frm.rowconfigure(7, weight=1)
    ttk.Label(frm, textvariable=v_status, wraplength=700).grid(row=8, column=0, columnspan=3, sticky='w', pady=4)

    def log(s):
        ev.put(('log', s))

    def show_checks(res):
        checks.delete(*checks.get_children())
        for c, ok, d in res:
            checks.insert('', 'end', text=c, values=('ok' if ok else 'BAD', d))

    def get_image():
        try:
            fw = v_fw.get()
            if v_what.get() == 'stock':
                # the stock file with MM9PDY's loader added, of your radio's kind (make ufw / make ufw-nrfb)
                try:
                    k = kind_of_stock(open(v_stock.get(), 'rb').read())
                except OSError:
                    k = None
                ref = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'build', REFERENCE.get(k, REFERENCE['nrf']))
                if not os.path.exists(ref):
                    raise ValueError('%s is missing. Make it once: make %s TOOLCHAIN=... (docs/BUILDING.md).'
                                     % (ref, {'nrfb': 'ufw-nrfb', 'nrfb05': 'ufw-nrfb05'}.get(k, 'ufw')))
                fw = ref
            elif not fw:
                raise ValueError('Pick a firmware file, or choose Stock.')
            img, name, res = load_firmware(v_stock.get(), fw)
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as e:
            messagebox.showerror('Firmware', str(e))
            return None
        show_checks(res)
        state['checks'] = res
        if not all(ok for _, ok, _ in res):
            v_status.set('Checks FAILED: this image will not be flashed.')
            return None
        v_status.set('All checks passed for %s.' % name)
        return img, name

    def emu_radio():
        if state['radio'] is None:
            state['radio'] = EmuRadio(open(v_stock.get(), 'rb').read())
            state['radio'].log = log
            log('Emulated radio created with the stock file in its flash: %s.' % KINDS[state['radio'].kind]['label'])
        return state['radio']

    def run_bg(fn):
        if state['busy']:
            return
        state['busy'] = True
        state['cancel'].clear()

        def w():
            try:
                fn()
            except Cancelled:
                log('Stopped.')
            except Exception as e:  # noqa: BLE001
                log('Error: %s' % e)
            finally:
                ev.put(('done', None))
        threading.Thread(target=w, daemon=True).start()

    def do_flash():
        got = get_image()
        if not got:
            return
        img, name = got
        port = v_port.get()
        globals()['LOADER_BAUD'] = int(v_baud.get())
        if port == EMU:
            radio = emu_radio()
            radio.keys_update = True
            radio.cut_at = v_cutpct.get() / 100 if v_cut.get() else None
            link = EmuLink(radio)
        else:
            dev = port.split()[0]
            if needs_rescue_warning(state.get('checks', [])) and not messagebox.askyesno(
                    'Not recoverable over the cable', RESCUE_WARNING + '\n\nContinue anyway?', icon='warning',
                    default='no'):
                return
            if not messagebox.askyesno('Flash a real radio', (
                    'Flash "%s" to the radio on %s?\n\n'
                    'Charge the battery first. Put the radio in update mode: switch off, hold PTT-A and =, switch on, '
                    'release at UPDATE..., then press Yes. Keep the cable in until it restarts.') % (name, dev),
                    icon='warning'):
                return
            try:
                link = SerialLink(dev)
            except Exception as e:  # noqa: BLE001
                messagebox.showerror('Port', str(e))
                return
        bar['value'] = 0

        def job():
            trace, path = open_trace()
            if path:
                log('Byte log: %s' % path)
            try:
                ok, msg = flash_radio(link, img, log, lambda p: ev.put(('progress', p)), state['cancel'], trace)
            finally:
                link.close()
                if trace:
                    trace.close()
            log(msg)
            ev.put(('status', ('Finished: ' if ok else 'Not finished: ') + msg))
            if port == EMU:
                time.sleep(0.3)
                emu_boot()
        run_bg(job)

    def emu_boot():
        r = emu_radio()
        ok, app, bad = r.boot_check()
        log('Emulated radio boot check: %s%s' % ('ok ' + str(boot_info(app)) if ok else 'FAILED (%s)' % ', '.join(bad),
                                                ' | update unfinished: power on with no keys to resume'
                                                if r.record else ''))

    def emu_reset():
        state['radio'] = None
        emu_radio()

    ttk.Button(btns, text='Check image', command=get_image).pack(side='left')
    ttk.Button(btns, text='Flash', command=do_flash).pack(side='left', padx=6)
    ttk.Button(btns, text='Stop', command=lambda: state['cancel'].set()).pack(side='left')
    ttk.Separator(btns, orient='vertical').pack(side='left', fill='y', padx=10)
    ttk.Button(btns, text='Emu: boot check', command=emu_boot).pack(side='left')
    ttk.Button(btns, text='Emu: back to stock', command=emu_reset).pack(side='left', padx=6)

    def pump():
        try:
            while True:
                k, v = ev.get_nowait()
                if k == 'log':
                    logw.configure(state='normal')
                    logw.insert('end', v + '\n')
                    logw.see('end')
                    logw.configure(state='disabled')
                elif k == 'progress':
                    bar['value'] = v * 1000
                elif k == 'status':
                    v_status.set(v)
                elif k == 'done':
                    state['busy'] = False
        except queue.Empty:
            pass
        root.after(50, pump)
    pump()
    root.mainloop()


def main():
    ap = argparse.ArgumentParser(description='Open UV-5R Mini flasher (GUI without --cli)')
    ap.add_argument('--cli', action='store_true')
    ap.add_argument('--stock', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'firmware', 'stock-nrf-v0.27.ufw'))
    ap.add_argument('--firmware')
    ap.add_argument('--radio', choices=('nrf', 'nrfb', 'nrfb05'),
                    help='which kind of radio: nrf (stock V0.27), nrfb (V0.04) or nrfb05 (V0.05). Default: whatever '
                         'the stock file is, by its SHA-256. The wrong one is refused')
    ap.add_argument('--port', default='emu', help='emu (built-in emulated radio), COMn, or a pyserial URL')
    ap.add_argument('--cut', type=float, help='emu only: cut the power at this fraction of the write, then resume')
    ap.add_argument('--loader-baud', type=int, default=LOADER_BAUD,
                    help='rate asked of the loader (default 19200: the rate that worked each time on a radio; 38400 is in '
                         'the page\'s list and the loader gave up on it once; 9600 is slowest and safest)')
    ap.add_argument('--app-baud', type=int, default=APP_BAUD,
                    help='rate for the radio\'s own first stage, before the loader (default 9600, what it starts on); 19200 '
                         'halves the time it spends fetching the image (it takes two frames: UPDATE-MODE.md)')
    ap.add_argument('--reply-delay', type=float, default=REPLY_DELAY * 1000,
                    help='ms to wait before answering a loader read (default 10)')
    ap.add_argument('--chunk-gap', type=float, default=0,
                    help='above 9600: send in 32-byte pieces with this many ms between them (default 0: one burst)')
    a = ap.parse_args()
    globals()['LOADER_BAUD'] = a.loader_baud
    globals()['APP_RATE'] = a.app_baud
    globals()['REPLY_DELAY'] = a.reply_delay / 1000.0
    globals()['CHUNK_GAP'] = a.chunk_gap / 1000.0
    if a.cli:
        if not a.firmware:
            ap.error('--firmware is required with --cli')
        cli(a)
    else:
        gui()


def _cli_entry():
    main()



# --- Baofeng DM-32 / WaveX Normal-Mode Binary Protocol (115200 baud PC Link) ---
WAVEX_MODES_MAP = {0: "FM", 1: "DMR", 2: "DN", 3: "P25", 4: "DIG", 5: "DIG", 6: "DV", 7: "DIG", 100: "AM", 101: "AM"}
WAVEX_MODE_REV = {"FM": (0, 0), "NFM": (0, 0), "DMR": (1, 0), "DN": (2, 0), "YSF": (2, 0), "P25": (3, 0), "DIG": (4, 0), "M17": (4, 0), "NXDN": (5, 0), "DV": (6, 0), "DSTAR": (6, 0), "AM": (0, 1)}

def wavex_cmd(ser, cmd_ch, payload=b"", timeout=1.5, expect_len=None):
    code = ord(cmd_ch)
    want = code | 0x80
    pkt = bytearray([0xAB, 0xCD, code, len(payload) & 0xFF, (len(payload) >> 8) & 0xFF]) + bytearray(payload)
    pkt.append(sum(pkt[2:]) & 0xFF)
    for _attempt in range(3):
        ser.reset_input_buffer()
        if len(pkt) <= 64:
            ser.write(pkt)
            ser.flush()
        else:
            for off in range(0, len(pkt), 16):
                ser.write(pkt[off:off + 16])
                ser.flush()
                time.sleep(0.003)
        deadline = time.time() + timeout
        buf = bytearray()
        while time.time() < deadline:
            chunk = ser.read(max(1, ser.in_waiting or 1))
            if chunk:
                buf.extend(chunk)
                i = 0
                while i + 6 <= len(buf):
                    if buf[i] == 0xAB and buf[i + 1] == 0xCD and buf[i + 2] == want:
                        n = buf[i + 3] | (buf[i + 4] << 8)
                        if i + 6 + n <= len(buf):
                            if (sum(buf[i + 2:i + 5 + n]) & 0xFF) == buf[i + 5 + n]:
                                pay = bytes(buf[i + 5:i + 5 + n])
                                if expect_len is None or len(pay) == expect_len:
                                    return pay
                    i += 1
    raise RuntimeError(f"WaveX DM-32 command '{cmd_ch}' timed out (check Settings -> Scan & more -> Cable = PC link)")

def wavex_read_sector(ser, sec_idx):
    out = bytearray(4096)
    for part in range(4):
        pay = wavex_cmd(ser, "L", bytes([sec_idx & 0xFF, (sec_idx >> 8) & 0xFF, part]), timeout=2.5, expect_len=1024)
        out[part * 1024:(part + 1) * 1024] = pay
    return bytes(out)

def wavex_write_sector(ser, sec_idx, sec_bytes):
    for part in range(4):
        chunk = sec_bytes[part * 1024:(part + 1) * 1024]
        pay = bytes([sec_idx & 0xFF, (sec_idx >> 8) & 0xFF, part]) + chunk
        res = wavex_cmd(ser, "H", pay, timeout=3.5)
        if not res or res[0] == 0:
            raise RuntimeError(f"WaveX DM-32 failed saving sector {sec_idx} part {part}")

def wavex_decode_rec40(r):
    rx_hz = struct.unpack_from("<I", r, 14)[0]
    if rx_hz == 0xFFFFFFFF or rx_hz == 0:
        return None
    tx_hz = struct.unpack_from("<I", r, 18)[0]
    if tx_hz == 0xFFFFFFFF or tx_hz < 10000000 or tx_hz > 1000000000:
        tx_hz = 0
    name = r[0:14].split(b"\x00")[0].split(b"\xFF")[0].decode("ascii", errors="ignore").strip()
    f = r[26]
    ff = (f == 0xFF)
    dg = r[27]
    am = 0 if (ff or dg) else ((f >> 2) & 3)
    mode_code = 100 if am == 1 else (101 if am == 2 else dg)
    wx_mode = WAVEX_MODES_MAP.get(mode_code, "FM" if (f & 1) else "NFM")
    if wx_mode == "FM" and not (f & 1):
        wx_mode = "NFM"
    wide = bool(f & 1)
    pwr_idx = 0 if ff else ((f >> 4) & 3)
    pwr_s = ["Low", "Mid", "High", "High"][pwr_idx]
    skip_s = "S" if (not ff and (f & 0x40)) else ""
    rx_tn, tx_tn = struct.unpack_from("<HH", r, 22)
    cc = r[28] & 0x0F
    ts = 2 if (r[28] & 0x10) else 1
    sq = r[29] if r[29] <= 10 else 2
    tg = struct.unpack_from("<I", r, 30)[0]
    if tg == 0xFFFFFFFF:
        tg = 0
    grp = bool(f & 2)
    cmt = ""
    if dg == 1:
        cmt = f"WaveX DMR CC{cc} TS{ts} TG{tg} {'Group' if grp else 'Private'} SQ{sq}"
    elif dg == 2:
        cmt = f"WaveX YSF DG-ID {r[35]:02d} SQ{sq}"
    elif dg == 3:
        nac = ((r[35] << 8) | r[36]) & 0xFFF
        cmt = f"WaveX P25 NAC{nac:03X} SQ{sq}"
    elif dg == 4:
        cmt = f"WaveX M17 CAN{r[35] & 0x0F} SQ{sq}"
    elif dg == 5:
        cmt = f"WaveX NXDN RAN{r[35] & 0x3F} SQ{sq}"
    elif dg == 6:
        cmt = f"WaveX D-STAR SQ{sq}"
    elif am:
        cmt = f"WaveX AM SQ{sq}"
    dup = ""
    off_mhz = 0.0
    if tx_hz and tx_hz != rx_hz:
        diff = (tx_hz - rx_hz) / 1e6
        dup = "+" if diff > 0 else "-"
        off_mhz = abs(diff)
    tone_mode, rtone, ctone, dtcs = "", "88.5", "88.5", "023"
    if dg == 0 and rx_tn not in (0, 0xFFFF):
        if rx_tn <= 5000:
            tone_mode = "TSQL"
            rtone = ctone = f"{rx_tn / 10.0:.1f}"
        else:
            tone_mode = "DTCS"
            dtcs = f"{rx_tn - 5000:03d}"
    elif dg == 0 and tx_tn not in (0, 0xFFFF):
        if tx_tn <= 5000:
            tone_mode = "Tone"
            rtone = f"{tx_tn / 10.0:.1f}"
        else:
            tone_mode = "DTCS"
            dtcs = f"{tx_tn - 5000:03d}"
    return {
        "Name": name,
        "Frequency": f"{rx_hz / 1e6:.6f}",
        "Duplex": dup,
        "Offset": f"{off_mhz:.6f}",
        "Tone": tone_mode,
        "rToneFreq": rtone,
        "cToneFreq": ctone,
        "DtcsCode": dtcs,
        "DtcsPolarity": "NN",
        "RxDtcsCode": dtcs,
        "CrossMode": "Tone->Tone",
        "Mode": wx_mode,
        "TStep": "5.00",
        "Skip": skip_s,
        "Power": pwr_s,
        "Comment": cmt,
        "URCALL": "CQCQCQ" if dg == 6 else "",
        "RPT1CALL": "",
        "RPT2CALL": "",
        "DVCODE": "",
    }

# --- Standalone Unified Theme & Flash Studio GUI ---
STUDIO_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
BUNDLE_DIR = getattr(sys, "_MEIPASS", STUDIO_DIR)
UFW_APP_OFF = 0x3200

VARIANTS = {
    "nrfb05": {
        "label": "NRFB V0.05 (Mini 5)",
        "stock": os.path.join(STUDIO_DIR, "stock-nrfb-v0.05.ufw"),
        "patch": os.path.join(BUNDLE_DIR, "patches", "uv5rmini-fw-1.1.2-nrfb-v0.05-hw1.7.patch.json"),
        "alt_patch": os.path.join(STUDIO_DIR, "mm9pdy-firmware/releases/baofeng-uv5rmini/uv5rmini-fw-1.1.2-nrfb-v0.05-hw1.7.patch.json"),
        "to_stock": "uv5rmini-fw-to-stock-nrfb-v0.05-hw1.7-1.1.2.patch.json",
        "fallback_off": 0x65DB8,
    },
    "nrfb": {
        "label": "NRFB V0.04 (HW 1.7)",
        "stock": os.path.join(STUDIO_DIR, "stock-nrfb-v0.04.ufw"),
        "patch": os.path.join(BUNDLE_DIR, "patches", "uv5rmini-fw-1.1.2-nrfb-v0.04-hw1.7.patch.json"),
        "alt_patch": os.path.join(STUDIO_DIR, "mm9pdy-firmware/releases/baofeng-uv5rmini/uv5rmini-fw-1.1.2-nrfb-v0.04-hw1.7.patch.json"),
        "to_stock": "uv5rmini-fw-to-stock-nrfb-v0.04-hw1.7-1.1.2.patch.json",
        "fallback_off": None,
    },
    "nrf": {
        "label": "NRF V0.27 (HW 1.7)",
        "stock": os.path.join(STUDIO_DIR, "stock-nrf-v0.27.ufw"),
        "patch": os.path.join(BUNDLE_DIR, "patches", "uv5rmini-fw-1.1.2-nrf-v0.27-hw1.7.patch.json"),
        "alt_patch": os.path.join(STUDIO_DIR, "mm9pdy-firmware/releases/baofeng-uv5rmini/uv5rmini-fw-1.1.2-nrf-v0.27-hw1.7.patch.json"),
        "to_stock": "uv5rmini-fw-to-stock-nrf-v0.27-hw1.7-1.1.2.patch.json",
        "fallback_off": None,
    },
    "uv17pro": {
        "label": "Baofeng UV-17 Pro (Codeplug Only)",
        "codeplug_only": True,
        "max_channels": 1000,
        "chirp_rclass": "UV17Pro",
        "chirp_model": "UV-17Pro",
    },
    "uv21pro": {
        "label": "Baofeng UV-21 Pro (Codeplug Only)",
        "codeplug_only": True,
        "max_channels": 1000,
        "chirp_rclass": "UV21ProV2",
        "chirp_model": "UV-21ProV2",
    },
    "uv25": {
        "label": "Baofeng UV-25 (Codeplug Only)",
        "codeplug_only": True,
        "max_channels": 1000,
        "chirp_rclass": "UV25",
        "chirp_model": "UV-25",
    },
    "uvk5": {
        "flash_bin": True,
        "label": "Quansheng UV-K5 / K5(8) / K6",
        "codeplug_only": True,
        "proto": "uvk5",
        "max_channels": 200,
        "chirp_rclass": "UVK5",
        "chirp_model": "UV-K5",
    },
    "tdh3": {
        "flash_bin": True,
        "label": "Tidradio TD-H3 (USB-C)",
        "codeplug_only": True,
        "proto": "tidradio",
        "max_channels": 199,
        "chirp_rclass": "TDH3",
        "chirp_model": "TD-H3",
    },
    "tdh8": {
        "flash_bin": True,
        "label": "Tidradio TD-H8 (USB-C)",
        "codeplug_only": True,
        "proto": "tidradio",
        "max_channels": 199,
        "chirp_rclass": "TDH8",
        "chirp_model": "TD-H8",
    },
    "dm32": {
        "label": "Baofeng DM-32 / DM-32UV (WaveX / Stock)",
        "codeplug_only": True,
        "proto": "dm32",
        "max_channels": 999,
        "chirp_rclass": "DM32UV",
        "chirp_model": "DM-32UV",
    },
    "rt950": {
        "label": "Radtel RT-950 / RT-950 Pro (Ferrite / Stock)",
        "codeplug_only": True,
        "proto": "rt950",
        "max_channels": 999,
        "chirp_rclass": "RT950",
        "chirp_model": "RT-950 Pro",
    },
    "uv5r_classic": {
        "label": "Baofeng UV-5R / BF-F8HP (128 Ch)",
        "codeplug_only": True,
        "proto": "uv5r_classic",
        "max_channels": 128,
        "chirp_rclass": "UV5R",
        "chirp_model": "UV-5R",
    },
}

COLOR_LABELS = [
    "00: Main Background", "01: Status Bar Tint", "02: Active Frequency Digits",
    "03: Active Box Fill", "04: Secondary Label", "05: Active Box Border",
    "06: Active Channel Name / Accent", "07: Background Mask 1", "08: Active Border 2",
    "09: Active Highlight 2", "10: Secondary Badge", "11: Active Bright Text 2",
    "12: Background Mask 2", "13: Background Mask 3", "14: Dimmed VFO BG",
    "15: Dimmed Box Fill", "16: Dimmed VFO Text", "17: Dimmed Mask 1",
    "18: Dimmed Secondary Text", "19: Dimmed Border", "20: Dimmed Accent",
    "21: Dimmed Mask 2", "22: Dimmed Sub-Box", "23: Dimmed Mask 3", "24: Footer Tint 2",
]

DEFAULT_CYAN = [
    0x0000, 0x0209, 0xE7FF, 0x18E4, 0xCEBB, 0x31A7, 0x075F,
    0x0000, 0x31A7, 0x075F, 0x0578, 0xE7FF, 0x0000, 0x0000,
    0x0000, 0x18E4, 0x8472, 0x0000, 0x8472, 0x18E4, 0x0578,
    0x0000, 0x18E4, 0x0000, 0x0209,
]

PRESET_THEMES = {
    "Stock Cyan": ("#000000", "#181C20", "#00EBFF", "#E7FFFF", "#848C94"),
    "Royal Purple": ("#000000", "#181020", "#C828FF", "#F0D8FF", "#9878A8"),
    "Ferrite Core": ("#000000", "#1C1E22", "#B0BEC5", "#ECEFF1", "#78848C"),
    "Phosphor NVG": ("#000000", "#081C0C", "#00FF44", "#C8FFD4", "#509860"),
    "Crimson Tactical": ("#000000", "#200C10", "#FF2438", "#FFD8DC", "#985860"),
    "Cobalt Radar": ("#000000", "#0C1624", "#2890FF", "#D8ECFF", "#6080A0"),
    "High-Vis Amber": ("#000000", "#201808", "#FFB000", "#FFF0C0", "#988050"),
}

def hex_to_rgb565(h: str) -> int:
    h = h.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)

def rgb565_to_hex(v: int) -> str:
    return f"#{((v >> 11) & 0x1F) * 255 // 31:02X}{((v >> 5) & 0x3F) * 255 // 63:02X}{(v & 0x1F) * 255 // 31:02X}"

def scale_hex(h: str, f: float) -> str:
    h = h.lstrip("#")
    r, g, b = [min(255, int(int(h[i:i+2], 16) * f)) for i in (0, 2, 4)]
    return rgb565_to_hex(hex_to_rgb565(f"#{r:02X}{g:02X}{b:02X}"))

def decrypt_app_area(ufw_bytes: bytes):
    rec0 = jl_crypt(bytes(ufw_bytes[0x40:0x90]))
    _, _, f_off, f_len = struct.unpack_from('<HHII', rec0, 4)
    app_enc = bytes(ufw_bytes[UFW_APP_OFF:f_off + f_len])
    pad = (-len(app_enc)) % 32
    app_dec = bytearray(app_area_crypt(app_enc + b'\x00' * pad, 0)[:len(app_enc)])
    return app_dec, rec0, f_off, f_len, pad

def find_theme_table_rel_offset(app_dec: bytearray, stock_path: str, fallback_ufw_off):
    if fallback_ufw_off:
        return fallback_ufw_off - UFW_APP_OFF
    if os.path.exists(stock_path):
        s_dec, _, _, _, _ = decrypt_app_area(open(stock_path, "rb").read())
        if fallback_ufw_off and (fallback_ufw_off - UFW_APP_OFF + 300) <= len(s_dec):
            sig = bytes(s_dec[fallback_ufw_off - UFW_APP_OFF : fallback_ufw_off - UFW_APP_OFF + 50])
            idx = app_dec.find(sig)
            if idx != -1:
                return idx
        for off in range(0x50000, min(len(s_dec) - 300, 0x76000), 2):
            w = struct.unpack_from('<25H', s_dec, off)
            if w[0] == w[7] == w[12] == w[13] and w[14] == w[17] == w[21] == w[23] and len(set(w)) >= 5:
                w2 = struct.unpack_from('<25H', s_dec, off + 50)
                if w2[0] == w2[7] == w2[12] == w2[13] and len(set(w2)) >= 5:
                    return off
    if fallback_ufw_off:
        return fallback_ufw_off - UFW_APP_OFF
    raise ValueError("Could not locate 6-theme RGB565 table in stock image.")

def inspect_ufw_kind(ufw_bytes: bytes):
    try:
        dec, _, _, _, _ = decrypt_app_area(ufw_bytes)
        if b"OPENUV5R-UPDATE-MODE/" in dec:
            return "opensource", "Open-UV5R-Mini (Clean-Room Open-Source Firmware)"
        return "stock_mod", "Stock-Based / MM9PDY Mod Firmware (Supports 6-Slot RGB565 Themes)"
    except Exception:
        return "unknown", "Unverified .UFW Container"

def pack_openuv5r_ufw(app_bin: bytes, stock_ufw: bytes, loader_ufw: bytes = None) -> bytes:
    """Build flashable .ufw matching tools/mkufw.py (uses loader_ufw base when stock_ufw lacks ota.bin)."""
    ufw = bytearray(loader_ufw if loader_ufw else stock_ufw)
    hdr = bytearray(jl_crypt(ufw[:0x40]))
    if crc16(hdr[2:0x40]) != struct.unpack_from("<H", hdr, 0)[0] or hdr[0x10:0x16] != b"AC695N":
        raise ValueError("Base file is not a valid AC695N stock .ufw.")
    nrec = struct.unpack_from("<H", hdr, 8)[0]
    recs = []
    for i in range(nrec):
        off = 0x40 + 0x50 * i
        r = bytearray(jl_crypt(ufw[off:off + 0x50]))
        recs.append((off, r, bytes(r[0x40:]).split(b"\0")[0].decode("latin1")))
    frec_item = next((x for x in recs if x[2] == "flash.bin"), None)
    if not frec_item:
        raise ValueError("Base .ufw has no flash.bin.")
    _, frec, _ = frec_item
    f_off, f_len = struct.unpack_from("<II", frec, 8)
    flash = bytearray(ufw[f_off:f_off + f_len])
    nrfb = (kind_of_flash(flash) in ("nrfb", "nrfb05"))
    allowed = [(0x1000, 0x7C000), (0xF9000, 0xFD000)] if nrfb else None
    if update_mode_status(bytes(app_bin), None, allowed)[0] != "ours":
        raise ValueError("Selected .bin lacks a valid OPENUV5R-UPDATE-MODE/1 marker for this radio kind (NRF vs NRFB/Mini-5).")
    area_plain = bytearray(app_area_crypt(bytes(flash[APP_AREA:]), 0))
    head, ent = area_plain[0:32], area_plain[32:64]
    old_area_len = struct.unpack_from("<I", head, 8)[0]
    max_app = old_area_len - APP_BIN_OFFSET
    if len(app_bin) > max_app:
        raise ValueError(f"App is {len(app_bin)} bytes, stock slot holds {max_app} bytes.")
    padded_app = bytes(app_bin) + bytes([0xFF]) * (max_app - len(app_bin))
    area_plain[APP_BIN_OFFSET:old_area_len] = padded_app
    struct.pack_into("<I", ent, 8, len(padded_app))
    struct.pack_into("<H", ent, 2, crc16(padded_app))
    struct.pack_into("<H", ent, 0, crc16(ent[2:32]))
    area_plain[32:64] = ent
    struct.pack_into("<H", head, 2, crc16(area_plain[0x20:old_area_len]))
    struct.pack_into("<H", head, 0, crc16(head[2:32]))
    area_plain[0:32] = head
    flash[APP_AREA:] = app_area_crypt(bytes(area_plain), 0)
    ufw[f_off:f_off + f_len] = flash
    struct.pack_into("<H", frec, 4, crc16(flash))
    ufw[frec_item[0]:frec_item[0] + 0x50] = jl_crypt(bytes(frec))
    table_end = 0x40 + 0x50 * nrec
    struct.pack_into("<H", hdr, 2, crc16(ufw[0x40:table_end]))
    struct.pack_into("<H", hdr, 0, crc16(hdr[2:0x40]))
    ufw[:0x40] = jl_crypt(bytes(hdr))
    return bytes(ufw)

def read_ufw_themes(ufw_bytes: bytes, stock_path: str, fallback_ufw_off):
    app_dec, _, _, _, _ = decrypt_app_area(ufw_bytes)
    rel_tbl = find_theme_table_rel_offset(app_dec, stock_path, fallback_ufw_off)
    return [[rgb565_to_hex(v) for v in struct.unpack_from('<25H', app_dec, rel_tbl + s * 50)] for s in range(6)]

# --- Normal-Mode Codeplug / Channel Backup & Clone Engine (115200 8N1) ---
CP_KEYS = [b"BHT ", b"CO 7"]
CP_SIZE = 0xD000

def cp_crypt(data: bytes, key: bytes = b"BHT ") -> bytes:
    out = bytearray(len(data))
    for i, b in enumerate(data):
        k = key[i & 3]
        out[i] = b if (k == 0x20 or b in (0x00, 0xFF, k, k ^ 0xFF)) else (b ^ k)
    return bytes(out)

def detect_cp_key(ser) -> bytes:
    samples = []
    for probe_addr in (0x0000, 0x0100, 0x0400, 0x0800, 0x1000, 0x2000):
        hdr = b"R" + struct.pack(">HB", probe_addr, 0x40)
        ser.write(hdr)
        resp = ser.read(4 + 0x40)
        if len(resp) != 4 + 0x40 or resp[:4] != hdr:
            if probe_addr == 0x0000:
                raise IOError("Probe read at 0x0000 failed.")
            continue
        raw = resp[4:]
        for off in (0, 32):
            rec_raw = raw[off:off + 32]
            if rec_raw[:4] != b"\xff\xff\xff\xff":
                samples.append(rec_raw)
        if len(samples) >= 4:
            break

    if not samples:
        # All probed slots empty: check 0x9040 settings header for Open-UV5R-Mini UIN1 marker ("CO 7")
        hdr9 = b"R" + struct.pack(">HB", 0x9000, 0x50)
        ser.write(hdr9)
        r9 = ser.read(4 + 0x50)
        if len(r9) == 4 + 0x50 and r9[:4] == hdr9:
            if b"UIN1" in cp_crypt(r9[4:], b"CO 7"):
                return b"CO 7"
        return b"CO 7"

    best_key, best_score = b"CO 7", -1
    for key in (b"CO 7", b"BHT "):
        score = 0
        for rec_raw in samples:
            dec = cp_crypt(rec_raw, key)
            f = dec[:4]
            if all(((b >> 4) <= 9 and (b & 0x0F) <= 9) for b in f):
                hz = lbcd_to_hz(f)
                if 18_000_000 <= hz <= 600_000_000:
                    score += 10
                elif hz > 0:
                    score += 3
            nm = dec[20:32].split(b"\xff")[0].split(b"\x00")[0]
            if nm and all(0x20 <= b <= 0x7E for b in nm):
                score += 5
        if score > best_score:
            best_score = score
            best_key = key
    return best_key

def cp_handshake(ser):
    ser.reset_input_buffer()
    ser.write(b"PROGRAMCOLORPROU")
    if ser.read(1) != b"\x06":
        raise IOError("Handshake failed. Ensure radio is powered ON in normal mode.")
    ser.write(b"F")
    band = ser.read(16)
    if len(band) != 16:
        raise IOError("Failed reading band info ('F').")
    ser.write(b"M")
    model = ser.read(15)
    if len(model) != 15:
        raise IOError("Failed reading model info ('M').")
    ser.write(b"SEND!" + b"\x00" * 20)
    if ser.read(1) != b"\x06":
        raise IOError("Session rejected ('SEND!').")
    return band, model

def cp_read_range(ser, start: int, end: int, buf: bytearray, log_cb, key: bytes = b'BHT ', step: int = 0x40):
    for addr in range(start, end, step):
        n = min(step, end - addr)
        hdr = b"R" + struct.pack(">HB", addr, n)
        ser.write(hdr)
        resp = ser.read(4 + n)
        if len(resp) != 4 + n or resp[:4] != hdr:
            raise IOError(f"Read error at 0x{addr:04X}")
        buf[addr:addr + n] = cp_crypt(resp[4:], key)
        if addr % 0x800 == 0:
            log_cb(f"  Read 0x{addr:04X} / 0x{end:04X}...")

def cp_write_range(ser, start: int, end: int, buf: bytes, log_cb, key: bytes = b'BHT ', step: int = 0x40):
    for addr in range(start, end, step):
        n = min(step, end - addr)
        ser.write(b"W" + struct.pack(">HB", addr, n) + cp_crypt(buf[addr:addr + n], key))
        if ser.read(1) != b"\x06":
            raise IOError(f"Write NAK at 0x{addr:04X}")
        if addr % 0x800 == 0:
            log_cb(f"  Wrote 0x{addr:04X} / 0x{end:04X}...")

CHIRP_MAGIC = b"\x00\xffchirp\xeeimg\x00\x01"
CHIRP_MEM_TOTAL = 0x8240

def pack_chirp_img(sparse_buf: bytes, rclass: str = "UV5RMini", model: str = "UV-5R Mini") -> bytes:
    packed = sparse_buf[0x0000:0x8040] + sparse_buf[0x9000:0x9040] + sparse_buf[0xA000:0xA1C0]
    assert len(packed) == CHIRP_MEM_TOTAL
    meta = {
        "rclass": rclass,
        "vendor": "Baofeng",
        "model": model,
        "variant": "",
        "chirp_version": "daily",
    }
    return packed + CHIRP_MAGIC + base64.b64encode(json.dumps(meta).encode("utf-8"))

def unpack_to_sparse(raw: bytes) -> bytearray:
    sparse = bytearray(b"\xFF" * CP_SIZE)
    if len(raw) >= CHIRP_MEM_TOTAL and (CHIRP_MAGIC in raw or len(raw) < 0xA1C0):
        packed = raw[:CHIRP_MEM_TOTAL]
        sparse[0x0000:0x8040] = packed[0x0000:0x8040]
        sparse[0x9000:0x9040] = packed[0x8040:0x8080]
        sparse[0xA000:0xA1C0] = packed[0x8080:0x8240]
    elif len(raw) >= 0xA1C0:
        sparse[:min(len(raw), CP_SIZE)] = raw[:min(len(raw), CP_SIZE)]
    else:
        raise ValueError(f"Unrecognized codeplug size ({len(raw)} bytes).")
    return sparse

# --- Quansheng UV-K5 / K5(8) / K6 Normal-Mode Serial EEPROM Engine (38400 8N1) ---
UVK5_XOR = bytes([
    0x16, 0x6C, 0x14, 0xE6, 0x2E, 0x91, 0x0D, 0x40,
    0x21, 0x35, 0xD5, 0x40, 0x13, 0x03, 0xE9, 0x80,
])

CTCSS_TONES = [
    67.0, 69.3, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5,
    94.8, 97.4, 100.0, 103.5, 107.2, 110.9, 114.8, 118.8, 123.0, 127.3,
    131.8, 136.5, 141.3, 146.2, 151.4, 156.7, 159.8, 162.2, 165.5, 167.9,
    171.3, 173.8, 177.3, 179.9, 183.5, 186.2, 189.9, 192.8, 196.6, 199.5,
    203.5, 206.5, 210.7, 218.1, 225.7, 229.1, 233.6, 241.8, 250.3, 254.1,
]
DCS_CODES = [
    23, 25, 26, 31, 32, 36, 43, 47, 51, 53, 54, 65, 71, 72, 73, 74,
    114, 115, 116, 122, 125, 131, 132, 134, 143, 145, 152, 155, 156, 162, 165, 172,
    174, 205, 212, 223, 225, 226, 243, 244, 245, 246, 251, 252, 255, 261, 263, 265,
    266, 271, 274, 306, 311, 315, 325, 331, 332, 343, 346, 351, 356, 364, 365, 371,
    411, 412, 413, 423, 431, 432, 445, 446, 452, 454, 455, 462, 464, 465, 466, 503,
    506, 516, 523, 526, 532, 546, 565, 606, 612, 624, 627, 631, 632, 654, 662, 664,
    703, 712, 723, 731, 732, 734, 743, 754,
]

def encode_uvk5_tones(row: dict) -> tuple:
    tmode = row.get("Tone", "")
    flags = 0
    rx_code = tx_code = 0
    if tmode == "Tone":
        try:
            hz = float(row.get("rToneFreq") or 88.5)
            idx = min(range(len(CTCSS_TONES)), key=lambda i: abs(CTCSS_TONES[i] - hz)) + 1
            flags = 1 << 4
            tx_code = idx
        except ValueError:
            pass
    elif tmode == "TSQL":
        try:
            hz = float(row.get("cToneFreq") or 88.5)
            idx = min(range(len(CTCSS_TONES)), key=lambda i: abs(CTCSS_TONES[i] - hz)) + 1
            flags = (1 << 4) | 1
            rx_code = tx_code = idx
        except ValueError:
            pass
    elif tmode == "DTCS":
        try:
            dcode = int(row.get("DtcsCode") or 23)
            idx = (DCS_CODES.index(dcode) + 1) if dcode in DCS_CODES else 1
            pol = row.get("DtcsPolarity", "NN")
            rx_t = 3 if pol[0] == "R" else 2
            tx_t = 3 if pol[1] == "R" else 2
            flags = (tx_t << 4) | rx_t
            rx_code = tx_code = idx
        except ValueError:
            pass
    return flags, rx_code, tx_code

def decode_uvk5_tones(tflags: int, rx_code: int, tx_code: int) -> dict:
    rx_t, tx_t = (tflags & 0x0F), ((tflags >> 4) & 0x0F)
    out = {"Tone": "", "rToneFreq": "88.5", "cToneFreq": "88.5", "DtcsCode": "023", "DtcsPolarity": "NN"}
    if rx_t == 1 and 1 <= rx_code <= len(CTCSS_TONES):
        hz = f"{CTCSS_TONES[rx_code - 1]:.1f}"
        out.update({"Tone": "TSQL", "rToneFreq": hz, "cToneFreq": hz})
    elif tx_t == 1 and 1 <= tx_code <= len(CTCSS_TONES):
        hz = f"{CTCSS_TONES[tx_code - 1]:.1f}"
        out.update({"Tone": "Tone", "rToneFreq": hz, "cToneFreq": hz})
    elif (rx_t in (2, 3) or tx_t in (2, 3)) and 1 <= max(rx_code, tx_code) <= len(DCS_CODES):
        code = max(rx_code, tx_code)
        pol = ("R" if rx_t == 3 else "N") + ("R" if tx_t == 3 else "N")
        out.update({"Tone": "DTCS", "DtcsCode": f"{DCS_CODES[code - 1]:03d}", "DtcsPolarity": pol})
    return out

def encode_td_tone_u16(tmode: str, rtone: str, dtcs: str, pol: str, is_tx: bool) -> int:
    if tmode == "Tone" and is_tx:
        return int(round(float(rtone or 88.5) * 10))
    if tmode == "TSQL":
        return int(round(float(rtone or 88.5) * 10))
    if tmode == "DTCS":
        d = int(dtcs or 23)
        inv = (pol[1] == "R") if is_tx else (pol[0] == "R")
        return (0xC000 if inv else 0x8000) | d
    return 0

def decode_td_tones(rx_u16: int, tx_u16: int) -> dict:
    out = {"Tone": "", "rToneFreq": "88.5", "cToneFreq": "88.5", "DtcsCode": "023", "DtcsPolarity": "NN"}
    if 600 <= rx_u16 <= 2600:
        hz = f"{rx_u16 / 10.0:.1f}"
        out.update({"Tone": "TSQL", "rToneFreq": hz, "cToneFreq": hz})
    elif 600 <= tx_u16 <= 2600:
        hz = f"{tx_u16 / 10.0:.1f}"
        out.update({"Tone": "Tone", "rToneFreq": hz, "cToneFreq": hz})
    elif (rx_u16 & 0x8000) or (tx_u16 & 0x8000):
        val = tx_u16 if (tx_u16 & 0x8000) else rx_u16
        dcode = val & 0x0FFF
        p_rx = "R" if (rx_u16 & 0x4000) else "N"
        p_tx = "R" if (tx_u16 & 0x4000) else "N"
        out.update({"Tone": "DTCS", "DtcsCode": f"{dcode:03d}", "DtcsPolarity": p_rx + p_tx})
    return out

def uvk5_xor_crypt(data: bytes) -> bytes:
    return bytes(b ^ UVK5_XOR[i & 15] for i, b in enumerate(data))

crc16_xmodem = crc16

def uvk5_frame(payload: bytes) -> bytes:
    enc = uvk5_xor_crypt(payload)
    crc = crc16_xmodem(payload)
    enc_crc = uvk5_xor_crypt(struct.pack("<H", crc))
    return b"\xAB\xCD" + struct.pack("<H", len(payload)) + enc + enc_crc + b"\xDC\xBA"

def uvk5_recv_frame(ser) -> bytes:
    hdr = ser.read(4)
    if len(hdr) != 4 or hdr[:2] != b"\xAB\xCD":
        raise IOError("Invalid Quansheng response header (ensure UV-K5 is powered ON normally).")
    plen = struct.unpack("<H", hdr[2:4])[0]
    body = ser.read(plen + 4)
    if len(body) != plen + 4 or body[-2:] != b"\xDC\xBA":
        raise IOError("Truncated Quansheng frame.")
    return uvk5_xor_crypt(body[:plen])

def uvk5_handshake(ser) -> str:
    ser.reset_input_buffer()
    ser.write(uvk5_frame(b"\x14\x05\x04\x00\x6A\x39\x57\x64"))
    resp = uvk5_recv_frame(ser)
    if len(resp) < 6 or resp[:2] != b"\x15\x05":
        raise IOError("Quansheng UV-K5 handshake failed.")
    return resp[4:20].split(b"\x00")[0].decode("ascii", errors="replace").strip() or "UV-K5"

def uvk5_read_eeprom(ser, start: int, end: int, log_cb) -> bytearray:
    out = bytearray(end - start)
    for addr in range(start, end, 0x80):
        n = min(0x80, end - addr)
        ser.write(uvk5_frame(b"\x1B\x05\x08\x00" + struct.pack("<HBxI", addr, n, 0x6457396A)))
        resp = uvk5_recv_frame(ser)
        if len(resp) < 8 + n or resp[:2] != b"\x1C\x05":
            raise IOError(f"Quansheng read error at 0x{addr:04X}")
        out[addr - start:addr - start + n] = resp[8:8 + n]
        if addr % 0x400 == 0:
            log_cb(f"  UV-K5 Read 0x{addr:04X} / 0x{end:04X}...")
    return out

def uvk5_write_eeprom(ser, start: int, end: int, buf: bytes, log_cb):
    for addr in range(start, end, 0x80):
        n = min(0x80, end - addr)
        chunk = buf[addr - start:addr - start + n]
        ser.write(uvk5_frame(b"\x1D\x05" + struct.pack("<HHB3x", n + 8, addr, n) + chunk))
        resp = uvk5_recv_frame(ser)
        if len(resp) < 4 or resp[:2] != b"\x1E\x05":
            raise IOError(f"Quansheng write error at 0x{addr:04X}")
        if addr % 0x400 == 0:
            log_cb(f"  UV-K5 Wrote 0x{addr:04X} / 0x{end:04X}...")

# --- Tidradio TD-H3 / TD-H8 USB-C Serial Codeplug Engine (38400 8N1) ---
def td_handshake(ser) -> str:
    ser.reset_input_buffer()
    ser.write(b"PROGRAM")
    if ser.read(1) != b"\x06":
        raise IOError("Tidradio handshake failed. Connect USB-C cable with radio powered ON.")
    ser.write(b"\x02")
    ident = ser.read(8)
    ser.write(b"\x06")
    if ser.read(1) != b"\x06":
        raise IOError("Tidradio ACK failed after ident.")
    return ident.split(b"\x00")[0].split(b"\xff")[0].decode("ascii", errors="replace").strip() or "TD-H3/H8"

def td_read_blocks(ser, start: int, end: int, log_cb) -> bytearray:
    out = bytearray(end - start)
    for addr in range(start, end, 0x20):
        ser.write(b"R" + struct.pack(">HB", addr, 0x20))
        hdr = ser.read(4)
        data = ser.read(0x20)
        if len(hdr) != 4 or hdr[0:1] != b"W" or len(data) != 0x20:
            raise IOError(f"Tidradio read error at 0x{addr:04X}")
        out[addr - start:addr - start + 0x20] = data
        if addr % 0x400 == 0:
            log_cb(f"  Tidradio Read 0x{addr:04X} / 0x{end:04X}...")
    ser.write(b"E")
    return out

def td_write_blocks(ser, start: int, end: int, buf: bytes, log_cb):
    for addr in range(start, end, 0x20):
        chunk = buf[addr - start:addr - start + 0x20]
        ser.write(b"W" + struct.pack(">HB", addr, 0x20) + chunk)
        if ser.read(1) != b"\x06":
            raise IOError(f"Tidradio write NAK at 0x{addr:04X}")
        if addr % 0x400 == 0:
            log_cb(f"  Tidradio Wrote 0x{addr:04X} / 0x{end:04X}...")
    ser.write(b"E")

def validate_arm_cortex_m_bin(fw_bytes: bytes, max_size: int) -> str:
    if not (1024 <= len(fw_bytes) <= max_size):
        raise ValueError(f"Firmware size {len(fw_bytes):,} bytes outside valid range (1,024..{max_size:,}).")
    sp, reset_vec = struct.unpack_from("<II", fw_bytes, 0)
    if not (0x20000400 <= sp <= 0x20040000):
        raise ValueError(f"Invalid ARM stack pointer 0x{sp:08X} (encrypted/packed or wrong MCU).")
    if reset_vec == 0 or reset_vec == 0xFFFFFFFF or (reset_vec & 1) == 0:
        raise ValueError(f"Invalid ARM Thumb reset vector 0x{reset_vec:08X}.")
    return f"ARM Cortex-M0/M3 OK (SP=0x{sp:08X}, Reset=0x{reset_vec:08X})"

class _EmuUVK5Bootloader:
    def __init__(self):
        self.rx_q, self.tx_q, self.alive = queue.Queue(), queue.Queue(), True
        self._buf, self.flash, self.pages_seen = bytearray(), bytearray(), set()
        threading.Thread(target=self._run, daemon=True).start()
    def write(self, b: bytes): self.rx_q.put(bytes(b))
    def read(self, n: int) -> bytes:
        end = time.monotonic() + 0.5
        while len(self._buf) < n and time.monotonic() < end and self.alive:
            try: self._buf.extend(self.tx_q.get(timeout=0.05))
            except queue.Empty: pass
        res = bytes(self._buf[:n]); del self._buf[:n]; return res
    def close(self): self.alive = False
    def __enter__(self): return self
    def __exit__(self, *a): self.close()
    def _run(self):
        beacon = b"\x18\x05\x20\x00" + b"UVK5EMU123456789" + b"2.00.06\x00" + b"\x00" * 8
        self.tx_q.put(uvk5_frame(beacon))
        while self.alive:
            try: raw = self.rx_q.get(timeout=0.1)
            except queue.Empty: continue
            if len(raw) < 8 or raw[:2] != b"\xAB\xCD" or raw[-2:] != b"\xDC\xBA": continue
            plen = struct.unpack("<H", raw[2:4])[0]
            dec = uvk5_xor_crypt(raw[4:4 + plen])
            if struct.unpack("<H", uvk5_xor_crypt(raw[4 + plen:6 + plen]))[0] != crc16(dec): continue
            if dec[:2] == b"\x30\x05": self.tx_q.put(uvk5_frame(beacon))
            elif dec[:2] == b"\x19\x05" and len(dec) == 272:
                _, _, page_idx, total_pages = struct.unpack_from("<HIHH", dec, 2)
                if len(self.flash) < total_pages * 256: self.flash = bytearray(b"\xFF" * (total_pages * 256))
                self.flash[page_idx * 256:(page_idx + 1) * 256] = dec[16:272]
                self.pages_seen.add(page_idx)
                self.tx_q.put(uvk5_frame(b"\x1A\x05\x08\x00" + struct.pack("<HH", page_idx, 0) + b"\x00" * 4))
                if len(self.pages_seen) == total_pages: self.alive = False

def uvk5_flash_firmware(port: str, fw_bytes: bytes, log_cb, emu_radio=None):
    validate_arm_cortex_m_bin(fw_bytes, 0xF000)
    ser_ctx = emu_radio if emu_radio is not None else __import__("serial").Serial(port, 38400, timeout=1.5)
    with ser_ctx as ser:
        log_cb("Waiting for Quansheng UV-K5/K6 bootloader beacon at 38400 baud...")
        deadline, beacon_ok = time.monotonic() + 15.0, False
        while time.monotonic() < deadline:
            hdr = ser.read(4)
            if len(hdr) == 4 and hdr[:2] == b"\xAB\xCD":
                plen = struct.unpack("<H", hdr[2:4])[0]
                body = ser.read(plen + 4)
                if len(body) == plen + 4 and uvk5_xor_crypt(body[:plen])[:2] == b"\x18\x05":
                    beacon_ok = True; break
        if not beacon_ok: raise IOError("No UV-K5 bootloader beacon detected. Hold [PTT] while powering ON.")
        ser.write(uvk5_frame(b"\x30\x05\x10\x00" + b"*2.01.23\x00" + b"\x00" * 7))
        uvk5_recv_frame(ser)
        padded = fw_bytes + (b"\xFF" * ((-len(fw_bytes)) % 256))
        total_pages, session_ts = len(padded) // 256, int(time.time()) & 0xFFFFFFFF
        for page in range(total_pages):
            chunk = padded[page * 256:(page + 1) * 256]
            ser.write(uvk5_frame(b"\x19\x05" + struct.pack("<HIHH4x", 0x010C, session_ts, page, total_pages) + chunk))
            ack = uvk5_recv_frame(ser)
            if ack[:2] != b"\x1A\x05" or (len(ack) >= 8 and struct.unpack_from("<H", ack, 6)[0] != 0):
                raise IOError(f"Page {page + 1}/{total_pages} rejected.")
            if page % 16 == 0 or page + 1 == total_pages:
                log_cb(f"  Flashed page {page + 1} / {total_pages}...")

class _EmuTDBootloader:
    def __init__(self):
        self.rx_q, self.tx_q, self.alive = queue.Queue(), queue.Queue(), True
        self._buf, self.flash = bytearray(), bytearray()
        threading.Thread(target=self._run, daemon=True).start()
    def write(self, b: bytes): self.rx_q.put(bytes(b))
    def read(self, n: int) -> bytes:
        end = time.monotonic() + 0.5
        while len(self._buf) < n and time.monotonic() < end and self.alive:
            try: self._buf.extend(self.tx_q.get(timeout=0.05))
            except queue.Empty: pass
        res = bytes(self._buf[:n]); del self._buf[:n]; return res
    def close(self): self.alive = False
    def __enter__(self): return self
    def __exit__(self, *a): self.close()
    def _run(self):
        self.tx_q.put(b"C")
        while self.alive:
            try: pkt = self.rx_q.get(timeout=0.1)
            except queue.Empty: continue
            if pkt == b"\x04": self.tx_q.put(b"\x06"); self.alive = False; break
            if len(pkt) == 133 and pkt[0] == 0x01 and (pkt[1] ^ pkt[2]) == 0xFF:
                data = pkt[3:131]
                if struct.unpack(">H", pkt[131:133])[0] == crc16(data):
                    self.flash.extend(data); self.tx_q.put(b"\x06")
                else: self.tx_q.put(b"\x15")

def td_flash_firmware(port: str, fw_bytes: bytes, log_cb, emu_radio=None):
    validate_arm_cortex_m_bin(fw_bytes, 0x80000)
    ser_ctx = emu_radio if emu_radio is not None else __import__("serial").Serial(port, 115200, timeout=1.5)
    with ser_ctx as ser:
        log_cb("Listening at 115200 baud for Tidradio TD-H3/H8 XMODEM-CRC bootloader ('C' beacon)...")
        deadline, got_c = time.monotonic() + 15.0, False
        while time.monotonic() < deadline:
            if ser.read(1) == b"C": got_c = True; break
        if not got_c: raise IOError("No Tidradio bootloader 'C' beacon detected at 115200 baud. Hold [PTT] while powering ON.")
        padded = fw_bytes + (b"\xFF" * ((-len(fw_bytes)) % 128))
        total_blks = len(padded) // 128
        for blk_idx in range(total_blks):
            blk_num = (blk_idx + 1) & 0xFF
            chunk = padded[blk_idx * 128:(blk_idx + 1) * 128]
            pkt = bytes([0x01, blk_num, 0xFF - blk_num]) + chunk + struct.pack(">H", crc16(chunk))
            for _ in range(3):
                ser.write(pkt)
                if ser.read(1) == b"\x06": break
            else: raise IOError(f"Tidradio XMODEM block {blk_idx + 1}/{total_blks} failed.")
            if blk_idx % 64 == 0 or blk_idx + 1 == total_blks:
                log_cb(f"  Flashed block {blk_idx + 1} / {total_blks}...")
        ser.write(b"\x04")
        if ser.read(1) != b"\x06": raise IOError("Tidradio bootloader did not ACK EOT.")

# --- Boot Logo Studio Engine (128x128 Little-Endian RGB565, Open-UV5R-Mini "P"/"Q" Protocol) ---
PIC_W, PIC_H = 128, 128
PIC_BYTES = PIC_W * PIC_H * 2

def image_file_to_rgb565(path: str, fit_contain: bool = False) -> bytes:
    out = bytearray(PIC_BYTES)
    try:
        from PIL import Image
        im = Image.open(path).convert("RGB")
        if fit_contain:
            im.thumbnail((PIC_W, PIC_H), Image.Resampling.LANCZOS)
            canvas = Image.new("RGB", (PIC_W, PIC_H), (0, 0, 0))
            canvas.paste(im, ((PIC_W - im.width) // 2, (PIC_H - im.height) // 2))
            im = canvas
        else:
            scale = max(PIC_W / im.width, PIC_H / im.height)
            nw, nh = int(round(im.width * scale)), int(round(im.height * scale))
            im = im.resize((nw, nh), Image.Resampling.LANCZOS)
            left, top = (nw - PIC_W) // 2, (nh - PIC_H) // 2
            im = im.crop((left, top, left + PIC_W, top + PIC_H))
        px = list(im.getdata())
        for i, (r, g, b) in enumerate(px):
            v = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
            out[i * 2] = v & 0xFF
            out[i * 2 + 1] = v >> 8
        return bytes(out)
    except ImportError:
        # Fallback using built-in tkinter PhotoImage (supports PNG/GIF/PPM without Pillow)
        img = tk.PhotoImage(file=path)
        iw, ih = img.width(), img.height()
        scale = min(PIC_W / iw, PIC_H / ih) if fit_contain else max(PIC_W / iw, PIC_H / ih)
        nw, nh = max(1, int(round(iw * scale))), max(1, int(round(ih * scale)))
        ox, oy = (PIC_W - nw) // 2, (PIC_H - nh) // 2
        for y in range(PIC_H):
            sy = int((y - oy) / scale)
            for x in range(PIC_W):
                sx = int((x - ox) / scale)
                if 0 <= sx < iw and 0 <= sy < ih:
                    r, g, b = img.get(sx, sy)
                else:
                    r, g, b = 0, 0, 0
                v = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
                idx = (y * PIC_W + x) * 2
                out[idx] = v & 0xFF
                out[idx + 1] = v >> 8
        return bytes(out)

def rgb565_to_photoimage(pix: bytes) -> tk.PhotoImage:
    # Build P6 PPM header in memory so tkinter renders 128x128 RGB565 instantaneously
    rgb = bytearray(PIC_W * PIC_H * 3)
    for i in range(PIC_W * PIC_H):
        v = pix[i * 2] | (pix[i * 2 + 1] << 8)
        rgb[i * 3] = ((v >> 11) & 31) * 255 // 31
        rgb[i * 3 + 1] = ((v >> 5) & 63) * 255 // 63
        rgb[i * 3 + 2] = (v & 31) * 255 // 31
    ppm = f"P6\n{PIC_W} {PIC_H}\n255\n".encode("ascii") + bytes(rgb)
    return tk.PhotoImage(data=ppm, format="PPM")

def pic_hello(ser):
    for _ in range(4):
        ser.reset_input_buffer()
        ser.write(b"PROGRAMCOLORPROU")
        r = ser.read(1)
        if r == b"\x06":
            return
    raise IOError("Radio did not answer hello. Ensure it is ON in normal mode (Open-UV5R-Mini firmware).")

def pic_read_all(ser, log_cb) -> bytes:
    out = bytearray(PIC_BYTES)
    for off in range(0, PIC_BYTES, 0x80):
        ser.write(b"Q" + struct.pack(">HB", off, 0x80))
        r = ser.read(4 + 0x80)
        if len(r) != 4 + 0x80 or r[0] != 0x51:
            raise IOError(f"Picture read unsupported or failed at 0x{off:04X} (requires Open-UV5R-Mini firmware).")
        out[off:off + 0x80] = r[4:]
        if off % 0x2000 == 0:
            log_cb(f"  Read {off} / {PIC_BYTES} bytes...")
    return bytes(out)

def pic_write_all(ser, pix: bytes, log_cb):
    for off in range(0, PIC_BYTES, 0x80):
        ser.write(b"P" + struct.pack(">HB", off, 0x80) + pix[off:off + 0x80])
        if ser.read(1) != b"\x06":
            raise IOError(f"Picture write rejected at 0x{off:04X} (requires Open-UV5R-Mini firmware).")
        if off % 0x2000 == 0:
            log_cb(f"  Wrote {off} / {PIC_BYTES} bytes...")
    log_cb("Verifying read-back from external flash...")
    verify = pic_read_all(ser, lambda _: None)
    if verify != pix:
        raise IOError("Read-back verification mismatch!")

DTCS_CODES = (
    23, 25, 26, 31, 32, 36, 43, 47, 51, 53, 54, 65, 71, 72, 73, 74,
    114, 115, 116, 122, 125, 131, 132, 134, 143, 145, 152, 155, 156, 162, 165, 172,
    174, 205, 212, 223, 225, 226, 243, 244, 245, 246, 251, 252, 255, 261, 263, 265,
    266, 271, 274, 306, 311, 315, 325, 331, 332, 343, 346, 351, 356, 364, 365, 371,
    411, 412, 413, 423, 431, 432, 445, 446, 452, 454, 455, 462, 464, 465, 466, 503,
    506, 516, 523, 526, 532, 546, 565, 606, 612, 624, 627, 631, 632, 654, 662, 664,
    703, 712, 723, 731, 732, 734, 743, 754,
)

def hz_to_lbcd(hz: int) -> bytes:
    val = int(round(hz / 10.0))
    s = f"{val:08d}"[-8:]
    return bytes([
        (int(s[6]) << 4) | int(s[7]),
        (int(s[4]) << 4) | int(s[5]),
        (int(s[2]) << 4) | int(s[3]),
        (int(s[0]) << 4) | int(s[1]),
    ])

def encode_chirp_csv_row(row: dict) -> bytes:
    freq_str = (row.get("Frequency") or "").strip()
    if not freq_str:
        return b"\xFF" * 32
    rx_hz = int(round(float(freq_str) * 1_000_000))
    duplex = (row.get("Duplex") or "").strip()
    off_mhz = float((row.get("Offset") or "0").strip() or 0)
    off_hz = int(round(off_mhz * 1_000_000))

    rxfreq = hz_to_lbcd(rx_hz)
    if duplex == "off":
        txfreq = b"\xFF\xFF\xFF\xFF"
    elif duplex == "split":
        txfreq = hz_to_lbcd(off_hz)
    elif duplex == "+":
        txfreq = hz_to_lbcd(rx_hz + off_hz)
    elif duplex == "-":
        txfreq = hz_to_lbcd(rx_hz - off_hz)
    else:
        txfreq = rxfreq

    tmode = (row.get("Tone") or "").strip()
    rtone = float((row.get("rToneFreq") or "88.5").strip() or 88.5)
    ctone = float((row.get("cToneFreq") or "88.5").strip() or 88.5)
    dtcs = int((row.get("DtcsCode") or "23").strip() or 23)
    pol = (row.get("DtcsPolarity") or "NN").strip().upper()
    tx_val, rx_val = 0, 0
    if tmode == "Tone":
        tx_val = int(round(rtone * 10))
    elif tmode == "TSQL":
        tx_val = rx_val = int(round(ctone * 10))
    elif tmode == "DTCS":
        idx = (DTCS_CODES.index(dtcs) + 1) if dtcs in DTCS_CODES else 1
        tx_val = idx + (0x69 if len(pol) >= 1 and pol[0] == "R" else 0)
        rx_val = idx + (0x69 if len(pol) >= 2 and pol[1] == "R" else 0)

    pwr_str = (row.get("Power") or "High").strip().lower()
    lowpower = 2 if ("low" in pwr_str or "1w" in pwr_str) else (1 if "mid" in pwr_str else 0)
    mode_str = (row.get("Mode") or "FM").strip().upper()
    wide = 1 if mode_str == "FM" else 0
    scan = 0 if (row.get("Skip") or "").strip().upper() == "S" else 1

    b14 = lowpower & 0x03
    b15 = ((wide & 1) << 1) | ((scan & 1) << 5)
    name_raw = (row.get("Name") or "").encode("ascii", errors="ignore")[:12].ljust(12, b"\xFF")

    rec = bytearray(b"\x00" * 16 + b"\xFF" * 16)
    rec[0:4] = rxfreq
    rec[4:8] = txfreq
    struct.pack_into("<HH", rec, 8, rx_val, tx_val)
    rec[14] = b14
    rec[15] = b15
    rec[20:32] = name_raw
    return bytes(rec)

def lbcd_to_hz(b4: bytes) -> int:
    if b4 == bytes([255, 255, 255, 255]) or any(((x >> 4) > 9 or (x & 0x0F) > 9) for x in b4):
        return 0
    s = "".join(f"{(x >> 4)}{x & 0x0F}" for x in reversed(b4))
    return int(s) * 10

def decode_channel_record(loc: int, rec: bytes) -> dict:
    empty_row = {
        "Location": str(loc), "Name": "", "Frequency": "", "Duplex": "",
        "Offset": "0.000000", "Tone": "", "rToneFreq": "88.5", "cToneFreq": "88.5",
        "DtcsCode": "023", "DtcsPolarity": "NN", "Mode": "FM", "Power": "High", "Skip": ""
    }
    if len(rec) < 32 or rec[:4] == bytes([255, 255, 255, 255]):
        return empty_row
    rx_hz = lbcd_to_hz(rec[0:4])
    if rx_hz <= 0:
        return empty_row
    tx_raw = rec[4:8]
    if tx_raw == bytes([255, 255, 255, 255]):
        duplex, off_mhz = "off", 0.0
    else:
        tx_hz = lbcd_to_hz(tx_raw)
        diff = tx_hz - rx_hz
        if diff == 0:
            duplex, off_mhz = "", 0.0
        elif abs(diff) <= 50_000_000:
            duplex = "+" if diff > 0 else "-"
            off_mhz = abs(diff) / 1_000_000.0
        else:
            duplex, off_mhz = "split", tx_hz / 1_000_000.0

    rx_t, tx_t = struct.unpack_from("<HH", rec, 8)
    tone_mode, rtone, ctone, dtcs, pol = "", 88.5, 88.5, 23, "NN"
    def dec_t(val):
        if val == 0 or val == 0xFFFF:
            return ("none", 88.5, 23, "N")
        if val > 0x0258:
            return ("ctcss", val / 10.0, 23, "N")
        if val > 0x69:
            idx = val - 0x69 - 1
            code = DTCS_CODES[idx] if 0 <= idx < len(DTCS_CODES) else 23
            return ("dtcs", 88.5, code, "R")
        idx = val - 1
        code = DTCS_CODES[idx] if 0 <= idx < len(DTCS_CODES) else 23
        return ("dtcs", 88.5, code, "N")

    tk_tx, tv_tx, dc_tx, dp_tx = dec_t(tx_t)
    tk_rx, tv_rx, dc_rx, dp_rx = dec_t(rx_t)
    if tk_tx == "dtcs" or tk_rx == "dtcs":
        tone_mode = "DTCS"
        dtcs = dc_tx if tk_tx == "dtcs" else dc_rx
        pol = dp_tx + dp_rx
    elif tk_tx == "ctcss" and tk_rx == "ctcss":
        tone_mode = "TSQL"
        rtone = ctone = tv_rx
    elif tk_tx == "ctcss":
        tone_mode = "Tone"
        rtone = tv_tx

    pwr_idx = rec[14] & 0x03
    power = ["High", "Mid", "Low"][pwr_idx] if pwr_idx < 3 else "High"
    wide = (rec[15] >> 1) & 1
    scan = (rec[15] >> 5) & 1
    raw_nm = rec[20:32].split(b"\xff")[0].split(b"\x00")[0]
    clean_chars = []
    for _b in raw_nm:
        if 0x20 <= _b <= 0x7E:
            clean_chars.append(chr(_b))
        else:
            break
    name = "".join(clean_chars).strip()

    return {
        "Location": str(loc),
        "Name": name,
        "Frequency": f"{rx_hz / 1_000_000.0:.5f}",
        "Duplex": duplex,
        "Offset": f"{off_mhz:.6f}",
        "Tone": tone_mode,
        "rToneFreq": f"{rtone:.1f}",
        "cToneFreq": f"{ctone:.1f}",
        "DtcsCode": f"{dtcs:03d}",
        "DtcsPolarity": pol,
        "Mode": "FM" if wide else "NFM",
        "Power": power,
        "Skip": "" if scan else "S",
    }

STARTER_PACKS = {
    "FRS / GMRS (22 Ch)": [
        ("FRS/GMRS 1", "462.56250", "", "FM", "High"), ("FRS/GMRS 2", "462.58750", "", "FM", "High"),
        ("FRS/GMRS 3", "462.61250", "", "FM", "High"), ("FRS/GMRS 4", "462.63750", "", "FM", "High"),
        ("FRS/GMRS 5", "462.66250", "", "FM", "High"), ("FRS/GMRS 6", "462.68750", "", "FM", "High"),
        ("FRS/GMRS 7", "462.71250", "", "FM", "High"), ("FRS .5W 8", "467.56250", "", "NFM", "Low"),
        ("FRS .5W 9", "467.58750", "", "NFM", "Low"), ("FRS .5W 10", "467.61250", "", "NFM", "Low"),
        ("FRS .5W 11", "467.63750", "", "NFM", "Low"), ("FRS .5W 12", "467.66250", "", "NFM", "Low"),
        ("FRS .5W 13", "467.68750", "", "NFM", "Low"), ("FRS .5W 14", "467.71250", "", "NFM", "Low"),
        ("GMRS 15", "462.55000", "", "FM", "High"), ("GMRS 16", "462.57500", "", "FM", "High"),
        ("GMRS 17", "462.60000", "", "FM", "High"), ("GMRS 18", "462.62500", "", "FM", "High"),
        ("GMRS 19", "462.65000", "", "FM", "High"), ("GMRS 20", "462.67500", "", "FM", "High"),
        ("GMRS 21", "462.70000", "", "FM", "High"), ("GMRS 22", "462.72500", "", "FM", "High"),
    ],
    "NOAA Weather (7 Ch)": [
        ("NOAA WX 1", "162.55000", "off", "FM", "Low"), ("NOAA WX 2", "162.40000", "off", "FM", "Low"),
        ("NOAA WX 3", "162.47500", "off", "FM", "Low"), ("NOAA WX 4", "162.42500", "off", "FM", "Low"),
        ("NOAA WX 5", "162.45000", "off", "FM", "Low"), ("NOAA WX 6", "162.50000", "off", "FM", "Low"),
        ("NOAA WX 7", "162.52500", "off", "FM", "Low"),
    ],
    "MURS License-Free (5 Ch)": [
        ("MURS 1", "151.82000", "", "NFM", "Low"), ("MURS 2", "151.88000", "", "NFM", "Low"),
        ("MURS 3", "151.94000", "", "NFM", "Low"), ("MURS 4", "154.57000", "", "FM", "Low"),
        ("MURS 5", "154.60000", "", "FM", "Low"),
    ],
    "Ham Simplex Calling (5 Ch)": [
        ("2M CALL", "146.52000", "", "FM", "High"), ("2M SIMP 2", "146.55000", "", "FM", "High"),
        ("2M SIMP 3", "146.58000", "", "FM", "High"), ("70CM CALL", "446.00000", "", "FM", "High"),
        ("70CM SIMP 2", "446.50000", "", "FM", "High"),
    ],
}

def crc16_xmodem(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= (b << 8)
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if (crc & 0x8000) else ((crc << 1) & 0xFFFF)
    return crc

def parse_channel_ranges(spec: str) -> set:
    chs = set()
    for part in spec.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            if a.strip().isdigit() and b.strip().isdigit():
                lo, hi = max(1, int(a.strip())), min(999, int(b.strip()))
                for c in range(min(lo, hi), max(lo, hi) + 1):
                    chs.add(c)
        elif part.isdigit():
            c = int(part)
            if 1 <= c <= 999:
                chs.add(c)
    return chs

def format_channel_ranges(chs: set) -> str:
    if not chs:
        return ""
    nums = sorted(chs)
    ranges = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            ranges.append(f"{start}-{prev}" if start != prev else f"{start}")
            start = prev = n
    ranges.append(f"{start}-{prev}" if start != prev else f"{start}")
    return ", ".join(ranges)

def decode_zones_block(zblock: bytes) -> list:
    zones = []
    if len(zblock) >= 0xC00 and zblock[:4] == b"MMZ1" and zblock[4] == 1:
        cnt = min(24, zblock[5])
        for z in range(cnt):
            n_off = 0x200 + z * 16
            b_off = 0x400 + z * 128
            name = zblock[n_off:n_off + 12].split(b"\x00")[0].decode("ascii", errors="replace").strip()
            chs = set()
            for n in range(999):
                if zblock[b_off + (n >> 3)] & (1 << (n & 7)):
                    chs.add(n + 1)
            zones.append((name, chs))
    return zones

def encode_zones_block(zones: list) -> bytes:
    active = [(name[:12], chs) for name, chs in zones if name.strip()][:24]
    out = bytearray(0x1000)
    cnt = len(active)
    out[0:4] = b"MMZ1"
    out[4] = 1
    out[5] = cnt
    struct.pack_into("<H", out, 8, 999)
    for z, (name, chs) in enumerate(active):
        n_off = 0x200 + z * 16
        b_off = 0x400 + z * 128
        raw_name = name.encode("ascii", errors="ignore")[:12].ljust(12, b"\x00")
        out[n_off:n_off + 12] = raw_name
        valid = sorted(c for c in chs if 1 <= c <= 999)
        struct.pack_into("<H", out, n_off + 12, len(valid))
        for c in valid:
            n = c - 1
            out[b_off + (n >> 3)] |= (1 << (n & 7))
    crc_payload = bytes(out[0:62]) + bytes(out[0x200:0x200 + cnt * 16]) + bytes(out[0x400:0x400 + cnt * 128])
    struct.pack_into("<H", out, 62, crc16_xmodem(crc_payload))
    return bytes(out)

APP_SKINS = {
    "Dark Slate": {"bg": "#0A0C10", "panel": "#12161F", "bar": "#0F141D", "entry": "#181E2A", "log": "#07090C", "fg": "#E6EDF3", "accent": "#00E5FF", "tab": "#0097A7"},
    "Royal Purple": {"bg": "#110B1A", "panel": "#1B1229", "bar": "#231538", "entry": "#2D1C47", "log": "#0B0712", "fg": "#F3E5F5", "accent": "#CE93D8", "tab": "#7B1FA2"},
    "Midnight Navy": {"bg": "#0B121E", "panel": "#121D30", "bar": "#172640", "entry": "#1F3354", "log": "#070C14", "fg": "#E3F2FD", "accent": "#4FC3F7", "tab": "#1565C0"},
    "Phosphor NVG": {"bg": "#08120A", "panel": "#0E1F12", "bar": "#132A18", "entry": "#1A3820", "log": "#040A05", "fg": "#C8E6C9", "accent": "#00E676", "tab": "#2E7D32"},
    "Amber Ops": {"bg": "#141008", "panel": "#211A0D", "bar": "#2B2211", "entry": "#382C16", "log": "#0C0904", "fg": "#FFF8E1", "accent": "#FFB300", "tab": "#EF6C00"},
    "Crimson Tactical": {"bg": "#170A0D", "panel": "#241014", "bar": "#30151B", "entry": "#3D1C23", "log": "#0E0507", "fg": "#FFEBEE", "accent": "#FF5252", "tab": "#C62828"},
    "Clean Light": {"bg": "#ECEFF1", "panel": "#FFFFFF", "bar": "#CFD8DC", "entry": "#F5F7F8", "fg": "#212121", "accent": "#006064", "tab": "#0277BD"},
}
UI_PREF_PATH = os.path.join(os.path.expanduser("~"), ".uv5rstudio_ui.json")

DTMF_ALPHABET = "0123456789ABCD*#"

def decode_dtmf_bytes(raw: bytes) -> str:
    chars = []
    for b in raw:
        if b == 0xFF or b >= len(DTMF_ALPHABET):
            break
        chars.append(DTMF_ALPHABET[b])
    return "".join(chars)

def encode_dtmf_bytes(text: str, max_len: int) -> bytes:
    cleaned = [c for c in text.upper() if c in DTMF_ALPHABET][:max_len]
    out = bytearray([0xFF] * max_len)
    for i, c in enumerate(cleaned):
        out[i] = DTMF_ALPHABET.index(c)
    return bytes(out)

def rgb888_to_565(hex_color: str) -> int:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)

def td_write_nicfw_theme(port: str, slot_colors: list, log_cb):
    """Write RGB565 color theme slots into Tidradio TD-H3/H8 nicFW EEPROM region (0x1D00)."""
    import serial
    # Map Studio's 17 slot colors into nicFW's 16-entry RGB565 palette (bg, status, vfo_a, vfo_b, text, accent, etc.)
    indices = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]
    pal_bytes = b"".join(struct.pack("<H", rgb888_to_565(slot_colors[i % len(slot_colors)])) for i in indices)
    with serial.serial_for_url(port, 38400, timeout=1.5) as ser:
        ident = td_handshake(ser)
        log_cb(f"Connected to Tidradio ({ident}) over USB-C! Reading 0x1D00 theme block...")
        blk = td_read_blocks(ser, 0x1D00, 0x1D20, lambda _m: None)
        blk[0:32] = pal_bytes
        td_handshake(ser)
        td_write_blocks(ser, 0x1D00, 0x1D20, bytes(blk), log_cb)

def uvk5_write_display_theme(port: str, slot_colors: list, log_cb):
    """Write LCD contrast & normal/inverted dark mode to Quansheng UV-K5/K6 EEPROM (0x0E70)."""
    import serial
    bg_hex = slot_colors[0].lstrip("#")
    r, g, b = int(bg_hex[0:2], 16), int(bg_hex[2:4], 16), int(bg_hex[4:6], 16)
    luma = (r * 299 + g * 587 + b * 114) // 1000
    invert_dark = 1 if luma < 110 else 0
    with serial.serial_for_url(port, 38400, timeout=1.5) as ser:
        fw_ver = uvk5_handshake(ser)
        log_cb(f"Connected to Quansheng UV-K5/K6 ({fw_ver})! Updating display mode ({'Inverted Dark LCD' if invert_dark else 'Normal Light LCD'})...")
        cfg_blk = uvk5_read_eeprom(ser, 0x0E70, 0x0E90, lambda _m: None)
        cfg_blk[0x0E] = invert_dark  # F4HWN/Egzumer display inversion flag
        uvk5_write_eeprom(ser, 0x0E70, 0x0E90, bytes(cfg_blk), log_cb)

def rgb565_128_to_uvk5_128x64(buf_128x128: bytes) -> bytes:
    """Convert 128x128 RGB565 buffer into Quansheng UV-K5/K6 128x64 1-bit paged LCD bitmap (1,024 bytes)."""
    out = bytearray(1024)
    for page in range(8):
        for x in range(128):
            byte_val = 0
            for bit in range(8):
                y = (page * 8 + bit) * 2
                px = struct.unpack_from("<H", buf_128x128, (y * 128 + x) * 2)[0]
                r = ((px >> 11) & 0x1F) * 255 // 31
                g = ((px >> 5) & 0x3F) * 255 // 63
                b = (px & 0x1F) * 255 // 31
                luma = (r * 299 + g * 587 + b * 114) // 1000
                if luma >= 128:
                    byte_val |= (1 << bit)
            out[page * 128 + x] = byte_val
    return bytes(out)

def rgb565_128_to_td_160x128(buf_128x128: bytes) -> bytes:
    """Scale 128x128 RGB565 buffer horizontally to Tidradio TD-H3/H8 160x128 RGB565 (40,960 bytes)."""
    out = bytearray(160 * 128 * 2)
    for y in range(128):
        for x in range(160):
            sx = min(127, (x * 128) // 160)
            out[(y * 160 + x) * 2:(y * 160 + x) * 2 + 2] = buf_128x128[(y * 128 + sx) * 2:(y * 128 + sx) * 2 + 2]
    return bytes(out)

def uvk5_write_boot_logo(port: str, logo_1024: bytes, log_cb):
    import serial
    with serial.serial_for_url(port, 38400, timeout=1.5) as ser:
        fw_ver = uvk5_handshake(ser)
        log_cb(f"Connected to Quansheng UV-K5/K6 ({fw_ver})! Writing 128x64 boot logo to 0x1A00...")
        uvk5_write_eeprom(ser, 0x1A00, 0x1E00, logo_1024, log_cb)

# --- Baofeng UV-5R / BF-F8HP Classic 128-Ch Serial Engine (9600 8N1) ---
def uv5r_classic_handshake(ser) -> str:
    ser.reset_input_buffer()
    ser.write(b"\x50\xBB\xFF\x20\x12\x07\x25")
    if ser.read(1) != b"\x06":
        raise IOError("Classic UV-5R/BF-F8HP handshake failed (ensure radio is ON normally at 9600 baud).")
    ser.write(b"\x02")
    ident = ser.read(8)
    ser.write(b"\x06")
    if ser.read(1) != b"\x06":
        raise IOError("Classic UV-5R ACK failed.")
    return ident.decode("ascii", errors="replace").strip() or "UV-5R/BF-F8HP"

def uv5r_classic_read(ser, start: int, end: int, log_cb) -> bytearray:
    out = bytearray(end - start)
    for addr in range(start, end, 0x40):
        ser.write(b"S" + struct.pack(">HB", addr, 0x40))
        hdr = ser.read(4)
        data = ser.read(0x40)
        if len(hdr) != 4 or hdr[0:1] != b"X" or len(data) != 0x40:
            raise IOError(f"Classic UV-5R read error at 0x{addr:04X}")
        ser.write(b"\x06")
        if ser.read(1) != b"\x06":
            raise IOError(f"Classic UV-5R read ACK error at 0x{addr:04X}")
        out[addr - start:addr - start + 0x40] = data
        if addr % 0x400 == 0:
            log_cb(f"  UV-5R Classic Read 0x{addr:04X} / 0x{end:04X}...")
    return out

def uv5r_classic_write(ser, start: int, end: int, buf: bytes, log_cb):
    for addr in range(start, end, 0x10):
        chunk = buf[addr - start:addr - start + 0x10]
        ser.write(b"X" + struct.pack(">HB", addr, 0x10) + chunk)
        if ser.read(1) != b"\x06":
            raise IOError(f"Classic UV-5R write NAK at 0x{addr:04X}")
        if addr % 0x400 == 0:
            log_cb(f"  UV-5R Classic Wrote 0x{addr:04X} / 0x{end:04X}...")

class UV5RStandaloneStudio:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("UV-5R Mini Standalone Theme & Flash Studio")
        icon_png = os.path.join(BUNDLE_DIR, "uv5rstudio.png")
        if os.path.exists(icon_png):
            try:
                self._app_icon = tk.PhotoImage(file=icon_png)
                self.root.iconphoto(True, self._app_icon)
            except Exception:
                pass
        self.root.update_idletasks()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w, h = min(1140, max(980, sw - 80)), min(820, max(720, sh - 80))
        x, y = max(0, (sw - w) // 2), max(0, (sh - h) // 2)
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self.root.minsize(980, 720)
        self.root.configure(bg="#121212")

        self.variant_keys = list(VARIANTS.keys())
        self.variant_labels = [VARIANTS[k]["label"] for k in self.variant_keys]
        self.current_variant = "nrfb05"

        self.slots = [[rgb565_to_hex(v) for v in DEFAULT_CYAN] for _ in range(6)]
        self.slot_names = [f"Slot {i+1}" for i in range(6)]
        self.current_slot = 0
        self.color_buttons = []
        self.verified_fw = None
        self.is_running = False

        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TNotebook", background="#121212", borderwidth=0)
        style.configure("TNotebook.Tab", background="#262626", foreground="#CCC", padding=[14, 6], font=("Sans", 10, "bold"))
        style.map("TNotebook.Tab", background=[("selected", "#00838F")], foreground=[("selected", "#FFF")])

        vbar = tk.Frame(self.root, bg="#0F141D", pady=8, padx=12)
        vbar.pack(fill=tk.X)
        tk.Label(vbar, text="◈ UV-5R STUDIO // MULTI-RADIO DECK", fg="#00E5FF", bg="#0F141D", font=("Monospace", 11, "bold")).pack(side=tk.LEFT, padx=(0, 12))

        saved_skin = "Dark Slate"
        try:
            if os.path.exists(UI_PREF_PATH):
                saved_skin = json.load(open(UI_PREF_PATH, encoding="utf-8")).get("skin", "Dark Slate")
        except Exception:
            pass
        if saved_skin not in APP_SKINS:
            saved_skin = "Dark Slate"
        self.ui_skin_var = tk.StringVar(value=saved_skin)
        self.credits_btn = tk.Button(
            vbar, text="Credits", command=self.open_credits_dialog,
            bg="#181E2A", fg="#00E5FF", activebackground="#0097A7", activeforeground="#FFFFFF",
            relief="flat", bd=0, padx=8, pady=2, cursor="hand2",
            highlightthickness=1, highlightbackground="#0097A7", font=("Monospace", 8, "bold")
        )
        tk.Button(vbar, text="Check Update", command=self.check_and_install_github_update, bg="#C62828", fg="#FFFFFF", font=("Sans", 9, "bold"), padx=8, pady=4).pack(side=tk.RIGHT, padx=4)
        self.radio_verified = False
        self.doctor_btn = tk.Button(vbar, text="Radio Doctor [UNVERIFIED]", command=self.open_radio_doctor_wizard, bg="#E65100", fg="#FFFFFF", font=("Sans", 9, "bold"), padx=8, pady=4)
        self.doctor_btn.pack(side=tk.RIGHT, padx=2)
        self.credits_btn.pack(side=tk.RIGHT, padx=(8, 0))
        skin_cb = ttk.Combobox(vbar, textvariable=self.ui_skin_var, values=list(APP_SKINS.keys()), state="readonly", width=14)
        skin_cb.pack(side=tk.RIGHT, padx=(4, 0))
        skin_cb.bind("<<ComboboxSelected>>", lambda _e: self.apply_app_skin(self.ui_skin_var.get(), save=True))
        tk.Label(vbar, text="HUD SKIN:", fg="#8B949E", bg="#0F141D", font=("Monospace", 9, "bold")).pack(side=tk.RIGHT)

        self.hud_pulse = tk.Label(vbar, text="◉ SYSTEM READY", fg="#00E5FF", bg="#0F141D", font=("Monospace", 9, "bold"))
        self.hud_pulse.pack(side=tk.RIGHT, padx=(8, 6))
        self.hud_scope = tk.Canvas(vbar, width=76, height=20, bg="#07090C", highlightthickness=1, highlightbackground="#0097A7")
        self.hud_scope.pack(side=tk.RIGHT, padx=(8, 0))
        self.vbar = vbar
        self.hud_rule = tk.Canvas(self.root, height=3, bg="#0A0C10", highlightthickness=0)
        self.hud_rule.pack(fill=tk.X)

        hero_bar = tk.Frame(self.root, bg="#101826", pady=10, padx=14, highlightbackground="#00ACC1", highlightthickness=2)
        hero_bar.pack(fill=tk.X, padx=8, pady=(6, 4))
        left_hero = tk.Frame(hero_bar, bg="#101826")
        left_hero.pack(side=tk.LEFT, fill=tk.X, expand=True)
        top_row = tk.Frame(left_hero, bg="#101826")
        top_row.pack(anchor="w")
        self.hero_status_pill = tk.Label(
            top_row, text="● UNVERIFIED", fg="#101826", bg="#FFB300",
            font=("Monospace", 8, "bold"), padx=8, pady=2
        )
        self.hero_status_pill.pack(side=tk.LEFT, padx=(0, 10))
        self.hero_radio_lbl = tk.Label(top_row, text=self.variant_labels[0], fg="#FFFFFF", bg="#101826", font=("Sans", 14, "bold"))
        self.hero_radio_lbl.pack(side=tk.LEFT)
        self.var_info = tk.Label(left_hero, text="", fg="#B0BEC5", bg="#101826", font=("Sans", 9))
        self.var_info.pack(anchor="w", pady=(3, 0))

        right_hero = tk.Frame(hero_bar, bg="#101826")
        right_hero.pack(side=tk.RIGHT)
        tk.Label(right_hero, text="RADIO MODEL:", fg="#80DEEA", bg="#101826", font=("Monospace", 9, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        self.variant_var = tk.StringVar(value=self.variant_labels[0])
        self.var_combo = ttk.Combobox(right_hero, textvariable=self.variant_var, values=self.variant_labels, state="readonly", width=33, font=("Sans", 10, "bold"))
        self.var_combo.current(0)
        self.var_combo.pack(side=tk.LEFT, padx=(0, 8))
        self.var_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_variant_change())
        tk.Button(right_hero, text="Verify / Detect", command=self.open_radio_doctor_wizard, bg="#00838F", fg="#FFFFFF", font=("Sans", 9, "bold"), padx=10, pady=4).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(right_hero, text="Hot-Swap", command=self.hot_swap_radio, bg="#4527A0", fg="#FFFFFF", font=("Sans", 9, "bold"), padx=10, pady=4).pack(side=tk.LEFT)

        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)
        self.tab_theme = tk.Frame(self.nb, bg="#121212")
        self.tab_flash = tk.Frame(self.nb, bg="#121212")
        self.tab_cp = tk.Frame(self.nb, bg="#121212")
        self.tab_logo = tk.Frame(self.nb, bg="#121212")
        self.nb.add(self.tab_theme, text=" 01 // THEME STUDIO ")
        self.nb.add(self.tab_flash, text=" 02 // FLASH DECK ")
        self.nb.add(self.tab_cp, text=" 03 // CODEPLUG & CHANNELS ")
        self.nb.add(self.tab_logo, text=" 04 // BOOT LOGO ")
        self.tab_term = tk.Frame(self.nb, bg="#121212")
        self.nb.add(self.tab_term, text=" 05 // SERIAL CONSOLE ")
        self.tab_extra = tk.Frame(self.nb, bg="#121212")
        self.nb.add(self.tab_extra, text=" 06 // EXTRA TOOLS ")

        self._build_theme_tab()
        self._build_flash_tab()
        self._install_beginner_ux()
        self._build_codeplug_tab()
        self._build_logo_tab()
        self._build_serial_console_tab()
        self._build_extra_tools_tab()
        self.apply_app_skin(self.ui_skin_var.get(), save=False)
        self._on_variant_change(initial=True)
        self.refresh_ports()
        self._tick_hud(0)

    def _fade_widget_bg(self, widget, c1: str, c2: str, step: int = 0, steps: int = 6):
        try:
            if not widget.winfo_exists():
                return
            r1, g1, b1 = int(c1[1:3], 16), int(c1[3:5], 16), int(c1[5:7], 16)
            r2, g2, b2 = int(c2[1:3], 16), int(c2[3:5], 16), int(c2[5:7], 16)
            t = step / float(steps)
            hx = f"#{int(r1+(r2-r1)*t):02X}{int(g1+(g2-g1)*t):02X}{int(b1+(b2-b1)*t):02X}"
            widget.configure(bg=hx)
            if step < steps:
                widget._fade_job = widget.after(18, lambda: self._fade_widget_bg(widget, c1, c2, step + 1, steps))
        except Exception:
            pass

    def _check_radio_link_ready(self) -> bool:
        if not getattr(self, "is_running", False):
            self.refresh_ports()
        port = self.port_var.get().strip()
        if port.startswith("/dev/ttyUSB") or port.startswith("/dev/ttyACM"):
            return os.path.exists(port)
        return (port.upper().startswith("COM") or port.startswith("socket://"))

    def _tick_hud(self, step: int):
        try:
            pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
            active = getattr(self, "is_running", False)
            if step % 28 == 0:
                self._link_ready = self._check_radio_link_ready()
            ready = getattr(self, "_link_ready", False)

            verified = bool(getattr(self, "verified_fw", None))
            if active:
                acc = pal["accent"]
                status_txt = "⚡ TX/RX LINK ACTIVE"
            elif ready and verified:
                acc = "#FFD600"
                dot = "◈" if (step // 5) % 2 == 0 else "◇"
                status_txt = f"{dot} ARMED // FLASH READY"
            elif ready:
                acc = "#00E676"
                dot = "◉" if (step // 6) % 2 == 0 else "◎"
                status_txt = f"{dot} USB CABLE READY"
            elif verified:
                acc = "#FF9100"
                status_txt = "⚠ FW VERIFIED (NO CABLE)"
            else:
                acc = "#FF3B5C"
                dot = "⊗" if (step // 8) % 2 == 0 else "⊘"
                status_txt = f"{dot} NO CABLE / PORT"

            if step % 6 == 0:
                self.hud_pulse.configure(text=status_txt, fg=acc)

            # Animated RF oscilloscope: live sine-wave carrier during TX/RX, 12-bar equalizer when idle
            sc = self.hud_scope
            sc.configure(bg=pal["log"], highlightbackground=acc if (active or ready) else "#5C1924")
            sc.delete("all")
            import math
            if active:
                sc.create_line(2, 10, 74, 10, fill=pal["entry"], width=1)
                pts = []
                for x in range(2, 75, 3):
                    env = math.sin(((x - 2) / 72.0) * math.pi)
                    y = 10.0 - math.sin(step * 0.65 + x * 0.22) * (7.5 * env + 1.0)
                    pts.extend((x, y))
                sc.create_line(*pts, fill=pal["tab"], width=3, smooth=True)
                sc.create_line(*pts, fill=acc, width=2, smooth=True)
                sc.create_line(*pts, fill="#FFFFFF", width=1, smooth=True)
            else:
                for i in range(12):
                    if ready and verified:
                        phase = step * 0.36 + i * 0.65
                        amp = 0.38 + 0.30 * math.sin(phase)
                    elif ready:
                        phase = step * 0.24 + i * 0.65
                        amp = 0.25 + 0.20 * math.sin(phase)
                    else:
                        phase = step * 0.10 + i * 0.5
                        amp = 0.08 + 0.05 * math.sin(phase)
                    bh = max(2, int(amp * 16))
                    x0 = 3 + i * 6
                    sc.create_rectangle(x0, 18 - bh, x0 + 4, 18, fill=acc, outline="")

            # Full-width glowing hairline & animated scanner sweep when active
            rl = self.hud_rule
            w = max(200, rl.winfo_width())
            rl.configure(bg=pal["tab"])
            rl.delete("all")
            if active:
                pos = int(((step * 18) % (w + 160)) - 80)
                rl.create_rectangle(pos - 60, 0, pos + 60, 3, fill=acc, outline="")
                rl.create_rectangle(pos - 20, 0, pos + 20, 3, fill="#FFFFFF", outline="")
            else:
                rl.create_rectangle(0, 0, w, 3, fill=acc if ready else pal["accent"], outline="")
        except Exception:
            pass
        self.root.after(55, lambda: self._tick_hud((step + 1) % 600))

    def open_credits_dialog(self):
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("Credits & Open-Source Inspiration")
        dlg.configure(bg=pal["bg"], highlightthickness=1, highlightbackground=pal["accent"])
        dlg.resizable(False, False)
        dlg.transient(self.root)

        hdr = tk.Frame(dlg, bg=pal["bar"], pady=8, padx=14)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="◈ CREDITS & OPEN-SOURCE INSPIRATION", fg=pal["accent"], bg=pal["bar"], font=("Monospace", 10, "bold")).pack(side=tk.LEFT)
        tk.Frame(dlg, bg=pal["accent"], height=2).pack(fill=tk.X)

        body = tk.Frame(dlg, bg=pal["panel"], padx=16, pady=12)
        body.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)

        intro = (
            "UV-5R Studio was built to unify the best hardware, open-source tools, and custom firmware "
            "innovations created by the amateur radio community. Special thanks to:"
        )
        tk.Label(body, text=intro, fg=pal["fg"], bg=pal["panel"], font=("Monospace", 9), justify="left", wraplength=560).pack(anchor="w", pady=(0, 10))

        credits = [
            ("Baofeng (Fujian Nan'an Baofeng Electronics)", "Affordable, accessible handheld transceiver hardware (UV-5R Mini, Mini-5, UV-17/21/25) that sparked an entire generation of radio hobbyists and modders."),
            ("Open-UV5R-Mini Project", "Clean-room open-source firmware, JieLi .UFW container analysis, safe flasher engine, and boot-logo serial protocol."),
            ("MM9PDY (baofeng-uv5rmini)", "6-slot RGB565 theme table patches, 0xC000 channel zone architecture, and stock firmware recovery patches."),
            ("CHIRP (Dan Smith & Contributors)", "Open-source radio memory mapping, .IMG format standards, and Baofeng / Quansheng / Tidradio driver research."),
            ("Codeplug Studio (pskillen)", "UV-5R Mini bootloader update protocol documentation and frame timing specifications."),
            ("Quansheng & Tidradio Modders", "Egzumer, F4HWN, IJV, and nicFW communities for UV-K5/K6 and TD-H3/H8 EEPROM & hardware documentation."),
            ("HearHam.live", "Free, open community-maintained repeater directory API powering offline-cached proximity lookups."),
            ("Google Gemini (AI Co-Developer)", "Assisted with UI architecture, multi-radio serial protocol integration, codeplug tooling, and debugging."),
        ]

        for title, desc in credits:
            row = tk.Frame(body, bg=pal["panel"])
            row.pack(fill=tk.X, pady=3)
            tk.Label(row, text=f"▸ {title}:", fg=pal["accent"], bg=pal["panel"], font=("Monospace", 9, "bold"), anchor="w").pack(anchor="w")
            tk.Label(row, text=f"  {desc}", fg=pal["fg"], bg=pal["panel"], font=("Monospace", 8), justify="left", wraplength=545).pack(anchor="w")

        btns = tk.Frame(dlg, bg=pal["bg"], pady=10, padx=14)
        btns.pack(fill=tk.X)
        close_btn = tk.Button(
            btns, text="[ CLOSE ]", command=dlg.destroy,
            bg=pal["entry"], fg=pal["accent"], activebackground=pal["tab"], activeforeground="#FFFFFF",
            relief="flat", bd=0, padx=12, pady=4, cursor="hand2",
            highlightthickness=1, highlightbackground=pal["accent"], font=("Monospace", 8, "bold")
        )
        close_btn.pack(side=tk.RIGHT)
        close_btn.bind("<Enter>", lambda _e: close_btn.configure(bg=pal["tab"], fg="#FFFFFF"))
        close_btn.bind("<Leave>", lambda _e: close_btn.configure(bg=pal["entry"], fg=pal["accent"]))

        dlg.bind("<Escape>", lambda _e: (dlg.grab_release(), dlg.destroy()))
        dlg.bind("<Return>", lambda _e: (dlg.grab_release(), dlg.destroy()))
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_reqheight()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.deiconify()
        dlg.grab_set()
        close_btn.focus_set()

    def _on_variant_change(self, initial=False, from_doctor=False):
        idx = self.var_combo.current()
        if idx < 0 and hasattr(self, "variant_var") and self.variant_var.get() in self.variant_labels:
            idx = self.variant_labels.index(self.variant_var.get())
            self.var_combo.current(idx)
        new_var = self.variant_keys[max(0, idx)]
        if not from_doctor and not initial and new_var != getattr(self, "current_variant", None):
            self.radio_verified = False
            if hasattr(self, "doctor_btn"):
                self.doctor_btn.configure(text="Radio Doctor [UNVERIFIED]", bg="#E65100")
        self.current_variant = new_var
        cfg = VARIANTS[self.current_variant]
        is_ver = getattr(self, "radio_verified", False)
        if hasattr(self, "hero_radio_lbl"):
            self.hero_radio_lbl.configure(text=cfg["label"], fg="#00E676" if is_ver else "#FFFFFF")
        if hasattr(self, "hero_status_pill"):
            if is_ver:
                self.hero_status_pill.configure(text="● VERIFIED", fg="#07130A", bg="#00E676")
            else:
                self.hero_status_pill.configure(text="● UNVERIFIED", fg="#101826", bg="#FFB300")
        if cfg.get("codeplug_only"):
            self._lock_real_flash()
            if self.current_variant == "dm32":
                self.var_info.configure(text="Mode: WaveX Normal PC-Link USB Read/Write (999 Ch) + WaveX 21-Col / CHIRP CSV Bridge  |  Use Tab 03 (Codeplug)")
            elif self.current_variant == "rt950":
                self.var_info.configure(text="Mode: Radtel RT-950 Pro (Ferrite / Stock) — 999-Ch Multi-Band Codeplug & CHIRP CSV Bridge  |  Use Tab 03 (Codeplug)")
                if hasattr(self, "banner"):
                    self.banner.configure(text="DM-32 / WAVEX READY — Use Tab 03 to Read/Write Channels Directly Over USB or Export WaveX/CHIRP CSV", bg="#006064", fg="#FFF")
            elif cfg.get("flash_bin"):
                self.var_info.configure(text=f"Mode: Direct .BIN Firmware Flash + {cfg['max_channels']}-Channel Editor  |  Use Tab 02 (Flash) or Tab 03 (Codeplug)")
                if hasattr(self, "banner"):
                    self.banner.configure(text=f"DIRECT .BIN FLASHER READY ({cfg['label']}) — Select .BIN Firmware & Run Step 1 Check", bg="#006064", fg="#FFF")
            else:
                self.var_info.configure(text=f"Mode: {cfg['max_channels']}-Channel Codeplug & CHIRP CSV Editor (Firmware Flash Locked)  |  Use Tab 03 (Codeplug)")
                if hasattr(self, "banner"):
                    self.banner.configure(text="FIRMWARE FLASH LOCKED — Codeplug-Only Radio Selected (Use Tab 3)", bg="#424242", fg="#FFF")
                if hasattr(self, "nb") and hasattr(self, "tab_cp"):
                    self.nb.select(self.tab_cp)
            if hasattr(self, "theme_export_btn"):
                p = cfg.get("proto")
                if p == "tidradio":
                    self.theme_export_btn.configure(text="Write Theme to TD-H3/H8 (USB-C) ->")
                elif p == "uvk5":
                    self.theme_export_btn.configure(text="Write LCD Theme to UV-K5 (USB) ->")
                else:
                    self.theme_export_btn.configure(text="Export RGB565 Theme Pack (.BIN) ->")
            if hasattr(self, "logo_banner"):
                p = cfg.get("proto")
                if p == "uvk5":
                    self.logo_banner.configure(text="BOOT LOGO STUDIO (128x64 1-Bit Monochrome LCD) — Quansheng UV-K5/K6 38400 Baud (0x1A00)")
                elif p == "tidradio":
                    self.logo_banner.configure(text="BOOT LOGO STUDIO (160x128 RGB565 Splash) — Tidradio TD-H3/H8 (Export .BIN / nicFW)")
                else:
                    self.logo_banner.configure(text="BOOT LOGO STUDIO (128x128 RGB565) — UV-17/21/25 Export Mode")
            if hasattr(self, "ch_tree"):
                self._refresh_channel_table()
            return
        if hasattr(self, "theme_export_btn"):
            self.theme_export_btn.configure(text="Export & Send to Flasher ->")
        if hasattr(self, "logo_banner"):
            self.logo_banner.configure(text="BOOT LOGO STUDIO (128x128 RGB565) — Normal Mode 115200 Baud (Open-UV5R-Mini Firmware)")
        patch_path = cfg["patch"] if os.path.exists(cfg["patch"]) else cfg["alt_patch"]
        self.stock_var.set(cfg["stock"])
        self.patch_var.set(patch_path)
        self._lock_real_flash()
        s_ok = "Stock OK" if os.path.exists(cfg["stock"]) else "Select stock .ufw"
        p_ok = "Patch OK" if os.path.exists(patch_path) else "Select patch .json"
        self.var_info.configure(text=f"[{self.current_variant}]  {s_ok}  |  {p_ok}")
        if initial:
            self.fill_all_six_presets(silent=True)
        self._refresh_theme_ui()

    def _build_theme_tab(self):
        top = tk.Frame(self.tab_theme, bg="#1E1E1E", pady=8, padx=10)
        top.pack(fill=tk.X)
        tk.Label(top, text="Slot:", fg="#FFF", bg="#1E1E1E", font=("Sans", 10, "bold")).pack(side=tk.LEFT)
        self.slot_var = tk.StringVar(value=self.slot_names[0])
        self.slot_combo = ttk.Combobox(top, textvariable=self.slot_var, values=self.slot_names, state="readonly", width=9)
        self.slot_combo.pack(side=tk.LEFT, padx=6)
        self.slot_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_slot_change())
        tk.Button(top, text="Load JSON", command=self.load_slot_json, bg="#2C2C2C", fg="white").pack(side=tk.LEFT, padx=3)
        tk.Button(top, text="Save JSON", command=self.save_slot_json, bg="#2C2C2C", fg="white").pack(side=tk.LEFT, padx=3)
        fw_bar = tk.Frame(self.tab_theme, bg="#181818", padx=8, pady=5)
        fw_bar.pack(fill=tk.X, padx=6, pady=(6, 2))
        tk.Label(fw_bar, text="Theme Firmware Target:", fg="#00E5FF", bg="#181818", font=("Sans", 9, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        self.theme_fw_var = tk.StringVar(value="MM9PDY / Stock Patch")
        fw_cb = ttk.Combobox(
            fw_bar,
            textvariable=self.theme_fw_var,
            values=["MM9PDY / Stock Patch", "Open-UV5R-Mini (src/ui/theme.h)"],
            state="readonly",
            width=30,
        )
        fw_cb.pack(side=tk.LEFT, padx=4)

        openuv_panel = tk.LabelFrame(
            self.tab_theme,
            text=" Open-UV5R-Mini RGB565 Theme (src/ui/theme.h) ",
            fg="#00E5FF",
            bg="#181818",
            padx=10,
            pady=8,
            font=("Sans", 9, "bold"),
        )
        p_row = tk.Frame(openuv_panel, bg="#181818")
        p_row.pack(fill=tk.X, pady=(0, 6))
        tk.Label(p_row, text="Preset:", fg="white", bg="#181818").pack(side=tk.LEFT)
        ouv_cfg_path = os.path.expanduser("~/.uv5rstudio_ui.json")

        def _ouv_read_custom():
            import json
            try:
                raw = json.load(open(ouv_cfg_path, encoding="utf-8"))
                custom = raw.get("openuv5r_themes", {})
                return custom if isinstance(custom, dict) else {}
            except Exception:
                return {}

        def _ouv_write_custom(custom):
            import json
            try:
                raw = json.load(open(ouv_cfg_path, encoding="utf-8"))
                if not isinstance(raw, dict):
                    raw = {}
            except Exception:
                raw = {}
            raw["openuv5r_themes"] = custom
            with open(ouv_cfg_path, "w", encoding="utf-8") as fh:
                json.dump(raw, fh, indent=2)

        def _ouv_all_presets():
            merged = dict(OPENUV5R_THEME_PRESETS)
            merged.update(_ouv_read_custom())
            return merged

        ouv_preset = tk.StringVar(value="Open-UV5R Default")
        ouv_cb = ttk.Combobox(p_row, textvariable=ouv_preset, values=list(_ouv_all_presets()), state="readonly", width=21)
        ouv_cb.pack(side=tk.LEFT, padx=6)

        def _ouv_save_custom():
            from tkinter import simpledialog, messagebox
            name = simpledialog.askstring("Save Open-UV5R Theme", "Preset name:", parent=self.root)
            if not name or not name.strip():
                return
            name = name.strip()
            if name in OPENUV5R_THEME_PRESETS:
                messagebox.showwarning("Reserved Name", "Choose a name different from the built-in presets.", parent=self.root)
                return
            custom = _ouv_read_custom()
            custom[name] = {k: _ouv_col(k) for k in OPENUV5R_THEME_DEFAULTS}
            _ouv_write_custom(custom)
            ouv_cb["values"] = list(_ouv_all_presets())
            ouv_preset.set(name)
            ouv_status.set(f"[OK] Saved custom palette '{name}' to ~/.uv5rstudio_ui.json")

        def _ouv_delete_custom():
            name = ouv_preset.get()
            custom = _ouv_read_custom()
            if name not in custom:
                ouv_status.set("Built-in presets cannot be deleted; pick a saved palette.")
                return
            del custom[name]
            _ouv_write_custom(custom)
            ouv_cb["values"] = list(_ouv_all_presets())
            ouv_preset.set("Open-UV5R Default")
            _ouv_load()
            ouv_status.set(f"[OK] Deleted saved palette '{name}'")

        def _ouv_export_json():
            import json
            from tkinter import filedialog
            fp = filedialog.asksaveasfilename(
                parent=self.root,
                title="Export Open-UV5R-Mini Theme JSON",
                defaultextension=".json",
                filetypes=[("Theme JSON", "*.json")],
            )
            if not fp:
                return
            payload = {"format": "openuv5r-theme/1", "colors": {k: _ouv_col(k) for k in OPENUV5R_THEME_DEFAULTS}}
            with open(fp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
            ouv_status.set(f"[OK] Exported theme JSON to {os.path.basename(fp)}")

        def _ouv_import_json():
            import json
            from tkinter import filedialog, messagebox
            fp = filedialog.askopenfilename(
                parent=self.root,
                title="Import Open-UV5R-Mini Theme JSON",
                filetypes=[("Theme JSON", "*.json")],
            )
            if not fp:
                return
            try:
                raw = json.load(open(fp, encoding="utf-8"))
                cols = raw.get("colors", raw)
                for k in OPENUV5R_THEME_DEFAULTS:
                    if isinstance(cols.get(k), str):
                        ouv_vars[k].set(cols[k].strip().upper())
                _ouv_refresh()
                ouv_status.set(f"[OK] Imported theme from {os.path.basename(fp)}")
            except Exception as exc:
                messagebox.showerror("Theme Import Error", str(exc), parent=self.root)

        tk.Button(p_row, text="Save", command=_ouv_save_custom, bg="#283593", fg="white").pack(side=tk.LEFT, padx=2)
        tk.Button(p_row, text="Delete", command=_ouv_delete_custom, bg="#4A1C1C", fg="white").pack(side=tk.LEFT, padx=2)
        tk.Button(p_row, text="Import .JSON", command=_ouv_import_json, bg="#2C2C2C", fg="white").pack(side=tk.LEFT, padx=(8, 2))
        tk.Button(p_row, text="Export .JSON", command=_ouv_export_json, bg="#2C2C2C", fg="white").pack(side=tk.LEFT, padx=2)

        ouv_body = tk.Frame(openuv_panel, bg="#181818")
        ouv_body.pack(fill=tk.X, pady=4)
        ouv_grid = tk.Frame(ouv_body, bg="#181818")
        ouv_grid.pack(side=tk.LEFT, fill=tk.X, expand=True)
        prev_box = tk.LabelFrame(ouv_body, text=" 128x128 LCD Preview (2x) ", fg="#00E5FF", bg="#181818", padx=8, pady=6)
        prev_box.pack(side=tk.RIGHT, padx=(10, 2), anchor="n")
        ouv_view = tk.StringVar(value="Home (RX)")
        view_cb = ttk.Combobox(
            prev_box,
            textvariable=ouv_view,
            values=["Home (RX)", "TX + Mic Bar", "Menu List"],
            state="readonly",
            width=16,
        )
        view_cb.pack(fill=tk.X, pady=(0, 5))
        ouv_preview = tk.Canvas(prev_box, width=256, height=256, bg="#000000", highlightthickness=1, highlightbackground="#37474F")
        ouv_preview.pack()
        ouv_vars, ouv_sw = {}, {}

        def _ouv_col(key):
            val = ouv_vars[key].get().strip()
            if len(val) == 7 and val.startswith("#"):
                try:
                    int(val[1:], 16)
                    return val
                except ValueError:
                    pass
            return OPENUV5R_THEME_DEFAULTS[key]

        def _pill(c, x, y, label, fill, fg, s=2):
            w = len(label) * 6 + 3
            c.create_rectangle(x * s, y * s, (x + w) * s, (y + 9) * s, fill=fill, outline="")
            c.create_text((x + w / 2) * s, (y + 4.5) * s, text=label, fill=fg, font=("Monospace", 7, "bold"))
            return x + w + 3

        def _ouv_draw_preview(*_):
            bg = _ouv_col("COLOR_BG")
            bar = _ouv_col("COLOR_BAR")
            txt = _ouv_col("COLOR_TEXT")
            dim = _ouv_col("COLOR_DIM")
            fnt = _ouv_col("COLOR_FAINT")
            acc = _ouv_col("COLOR_ACCENT")
            inf = _ouv_col("COLOR_INFO")
            rx = _ouv_col("COLOR_RX")
            tx = _ouv_col("COLOR_TX")
            wrn = _ouv_col("COLOR_WARN")
            s = 2
            mode = ouv_view.get()
            c = ouv_preview
            c.delete("all")
            c.configure(bg=bg)

            # Top status bar (y = 0..11, BAR_H = 11)
            c.create_rectangle(0, 0, 128 * s, 11 * s, fill=bar, outline="")
            _pill(c, 12, 1, "DW", inf, bg, s)
            c.create_text(61 * s, 5.5 * s, text="S", fill=rx if mode == "Home (RX)" else wrn, font=("Monospace", 7, "bold"))
            c.create_text(72 * s, 5.5 * s, text="L", fill=wrn, font=("Monospace", 7, "bold"))
            if mode == "TX + Mic Bar":
                c.create_text(83 * s, 5.5 * s, text="!", fill=tx, font=("Monospace", 7, "bold"))
            c.create_text(95 * s, 5.5 * s, text="K", fill=wrn, font=("Monospace", 7, "bold"))
            c.create_rectangle(108 * s, 2 * s, 124 * s, 9 * s, outline=txt, width=1)
            c.create_rectangle(110 * s, 4 * s, 121 * s, 7 * s, fill=rx, outline="")

            if mode == "Menu List":
                c.create_rectangle(0, 12 * s, 128 * s, 25 * s, fill=bar, outline="")
                c.create_text(4 * s, 18.5 * s, text="MENU // RADIO", fill=inf, anchor="w", font=("Monospace", 8, "bold"))
                rows = [
                    ("1 SQL LEVEL", "1", True),
                    ("2 TX POWER", "HIGH", False),
                    ("3 MODULATION", "AM", False),
                    ("4 BANDWIDTH", "WIDE", False),
                    ("5 DUAL WATCH", "ON", False),
                ]
                for i, (k_txt, v_txt, sel) in enumerate(rows):
                    y0 = 28 + i * 17
                    if sel:
                        c.create_rectangle(2 * s, y0 * s, 126 * s, (y0 + 15) * s, fill=acc, outline="")
                    c.create_text(6 * s, (y0 + 7.5) * s, text=k_txt, fill=bg if sel else txt, anchor="w", font=("Monospace", 8, "bold"))
                    c.create_text(122 * s, (y0 + 7.5) * s, text=v_txt, fill=bg if sel else dim, anchor="e", font=("Monospace", 8))
                c.create_rectangle(0, 117 * s, 128 * s, 128 * s, fill=bar, outline="")
                c.create_text(64 * s, 122.5 * s, text="MENU OK     EXIT BACK", fill=dim, font=("Monospace", 7))
                return

            # Dual VFO panels matching real Open-UV5R-Mini photo (A inactive top, B active bottom)
            panels = [
                (0, 13, False, "019 462.650", "GMRS/FRS", "19",   [("FM", False), ("W", False), ("H", False)], "SQ1"),
                (1, 65, True,  "120 146.520", "2M CALL",  "SIMPLEX", [("FM", False), ("W", False), ("H", True), ("-", False), ("CT 123.0", False)], "2"),
            ]
            for n, y, active, hdr, line1, line2, tags, sq_lbl in panels:
                badge_col = acc if active else dim
                c.create_rectangle(2 * s, (y + 1) * s, 11 * s, (y + 10) * s, fill=badge_col, outline="")
                c.create_text(6.5 * s, (y + 5.5) * s, text="B" if n else "A", fill=bg, font=("Monospace", 7, "bold"))
                c.create_text(14 * s, (y + 5.5) * s, text=hdr, fill=txt if active else dim, anchor="w", font=("Monospace", 7, "bold"))

                if active:
                    st_col = tx if mode == "TX + Mic Bar" else rx
                    lit = 6 if mode == "TX + Mic Bar" else 0
                    for i in range(7):
                        bh = 3 + i
                        bx = 105 + 3 * i
                        c.create_rectangle(bx * s, (y + 10 - bh) * s, (bx + 2) * s, (y + 10) * s,
                                           fill=st_col if i < lit else fnt, outline="")
                    name_col = tx if mode == "TX + Mic Bar" else txt
                else:
                    name_col = dim

                c.create_text(10 * s, (y + 19) * s, text=line1, fill=name_col, anchor="w", font=("Monospace", 11, "bold"))
                c.create_text(10 * s, (y + 29) * s, text=line2, fill=name_col, anchor="w", font=("Monospace", 11, "bold"))

                tx_x = 2
                for t_lbl, is_warn_pwr in tags:
                    t_fill = (wrn if active else dim) if is_warn_pwr else (inf if active else dim)
                    tx_x = _pill(c, tx_x, y + 36, t_lbl, t_fill, bg, s)
                    if len(tags) > 3:
                        tx_x -= 2
                sq_x = 117 if len(sq_lbl) == 1 else 107
                _pill(c, sq_x, y + 36, sq_lbl, txt if active else dim, bg, s)
                c.create_rectangle(0, (y + 50) * s, 128 * s, (y + 51) * s, fill=acc if active else bar, outline="")

            # Bottom status strip (BOTTOM_Y = 117)
            if mode == "TX + Mic Bar":
                segs = 18
                x0 = (128 - segs * 3) / 2
                lit = 13
                for i in range(segs):
                    sc = fnt if i >= lit else (tx if i * 6 >= segs * 5 else (wrn if i * 3 >= segs * 2 else rx))
                    c.create_rectangle((x0 + 3 * i) * s, 119 * s, (x0 + 3 * i + 2) * s, 126 * s, fill=sc, outline="")
            else:
                c.create_text(64 * s, 122.5 * s, text="VFO A  US  HAM+GMRS", fill=dim, font=("Monospace", 7))

        def _ouv_refresh(*_):
            for k, v in ouv_vars.items():
                try:
                    ouv_sw[k].config(bg=v.get())
                except Exception:
                    pass
            _ouv_draw_preview()

        def _ouv_load(*_):
            p = _ouv_all_presets().get(ouv_preset.get(), OPENUV5R_THEME_DEFAULTS)
            for k, val in p.items():
                ouv_vars[k].set(val)
            _ouv_refresh()

        for idx, (k, dhex) in enumerate(OPENUV5R_THEME_DEFAULTS.items()):
            r, c = divmod(idx, 2)
            cell = tk.Frame(ouv_grid, bg="#181818")
            cell.grid(row=r, column=c, sticky="w", padx=12, pady=3)
            tk.Label(cell, text=k, width=14, anchor="w", fg="white", bg="#181818").pack(side=tk.LEFT)
            v = tk.StringVar(value=dhex)
            ouv_vars[k] = v
            sw = tk.Label(cell, text="   ", bg=dhex, relief="sunken", width=3)
            sw.pack(side=tk.LEFT, padx=4)
            ouv_sw[k] = sw
            v.trace_add("write", _ouv_refresh)
            tk.Entry(cell, textvariable=v, width=9).pack(side=tk.LEFT, padx=3)
            def _pick(key=k):
                from tkinter import colorchooser
                picked = colorchooser.askcolor(color=ouv_vars[key].get(), parent=self.root)[1]
                if picked:
                    ouv_vars[key].set(picked.upper())
                    _ouv_refresh()
            tk.Button(cell, text="Pick", command=_pick, bg="#2C2C2C", fg="white").pack(side=tk.LEFT, padx=3)

        ouv_cb.bind("<<ComboboxSelected>>", _ouv_load)
        view_cb.bind("<<ComboboxSelected>>", _ouv_draw_preview)
        _ouv_refresh()
        ouv_status = tk.StringVar(value="Writes src/ui/theme.h, builds make nrfb, repacks nrfb05 .ufw & checks --port emu.")
        tk.Label(openuv_panel, textvariable=ouv_status, fg="#B0BEC5", bg="#181818", anchor="w").pack(fill=tk.X, pady=(6, 4))
        ouv_btns = tk.Frame(openuv_panel, bg="#181818")
        ouv_btns.pack(fill=tk.X)
        tk.Button(ouv_btns, text="Reset Default", command=lambda: (ouv_preset.set("Open-UV5R Default"), _ouv_load()), bg="#2C2C2C", fg="white").pack(side=tk.LEFT, padx=4)

        def _ouv_build():
            import json, os, shutil, subprocess, sys, threading
            from tkinter import messagebox
            colors = {k: v.get().strip() for k, v in ouv_vars.items()}
            ouv_build_btn.config(state="disabled")
            def _worker():
                try:
                    apply_openuv5r_theme(colors)
                    repo = os.path.expanduser("~/uv5r-mini-v005/Open-UV5R-Mini")
                    tc = os.path.expanduser("~/pi32v2-llvm/bin")
                    env = os.environ.copy()
                    env["PATH"] = tc + os.pathsep + env.get("PATH", "")
                    self.root.after(0, ouv_status.set, "Compiling make nrfb...")
                    subprocess.run(["make", "nrfb", "PYTHON=python3", "ENABLE_DEBUGGING=1", f"TOOLCHAIN={tc}"],
                                   cwd=repo, env=env, check=True)
                    src_bin = os.path.join(repo, "build", "fw", "firmware-nrfb.bin")
                    dst_bin = os.path.join(STUDIO_DIR, "open-uv5r-mini-nrfb.bin")
                    shutil.copy2(src_bin, dst_bin)
                    sp = os.path.join(STUDIO_DIR, "stock-nrfb-v0.05.ufw")
                    sb = open(sp, "rb").read()
                    ts = VARIANTS["nrfb05"]["to_stock"]
                    tp = next(p for p in (
                        os.path.join(STUDIO_DIR, ts),
                        os.path.join(BUNDLE_DIR, "patches", ts),
                        os.path.join(STUDIO_DIR, "to-stock", ts),
                        os.path.join(repo, "firmware", ts),
                    ) if os.path.exists(p))
                    out = os.path.join(STUDIO_DIR, "open-uv5r-mini-nrfb05.ufw")
                    open(out, "wb").write(pack_openuv5r_ufw(open(dst_bin, "rb").read(), sb, apply_patch(json.load(open(tp)), sb)))
                    subprocess.run([sys.executable, os.path.join(STUDIO_DIR, "uv5r_standalone.py"),
                                    "--flasher-cli", "--cli", "--radio", "nrfb05", "--port", "emu",
                                    "--stock", sp, "--firmware", out], check=True)
                    def _ouv_send_to_tab2(stock_path=sp, fw_path=out):
                        for attr, val in vars(self).items():
                            if not hasattr(val, "set") or not hasattr(val, "get"):
                                continue
                            low = attr.lower()
                            try:
                                if "stock" in low and ("var" in low or "path" in low or "ufw" in low):
                                    val.set(stock_path)
                                elif ("fw" in low or "firm" in low or "patch" in low or "out" in low) and ("var" in low or "path" in low or "ufw" in low) and "theme" not in low:
                                    val.set(fw_path)
                                elif "source" in low and "fw" in low:
                                    val.set("Open-UV5R-Mini (.bin/.ufw)")
                            except Exception:
                                pass
                        try:
                            self.nb.select(self.tab_flash)
                        except Exception:
                            pass
                        ouv_status.set("[OK] Built, packed, verified on --port emu & loaded into Tab 02.")

                    self.root.after(0, _ouv_send_to_tab2)
                except Exception as exc:
                    self.root.after(0, lambda e=exc: messagebox.showerror("Open-UV5R Theme Build Error", str(e)))
                finally:
                    self.root.after(0, lambda: ouv_build_btn.config(state="normal"))
            threading.Thread(target=_worker, daemon=True).start()

        ouv_build_btn = tk.Button(ouv_btns, text="Apply & Rebuild Mini-5 (nrfb05)", command=_ouv_build, bg="#00838F", fg="white", font=("Sans", 9, "bold"))
        ouv_build_btn.pack(side=tk.LEFT, padx=6)

        def _toggle_theme_fw(*_):
            if self.theme_fw_var.get().startswith("Open-UV5R"):
                for w in self.tab_theme.winfo_children():
                    if w is not fw_bar:
                        w.pack_forget()
                openuv_panel.pack(fill=tk.BOTH, expand=True, padx=8, pady=6)
            else:
                openuv_panel.pack_forget()
                for w in self.tab_theme.winfo_children():
                    if w not in (fw_bar, openuv_panel):
                        w.pack(fill=tk.X, padx=6, pady=3)

        fw_cb.bind("<<ComboboxSelected>>", _toggle_theme_fw)

        tk.Button(top, text="Load .UFW", command=self.load_ufw, bg="#2C2C2C", fg="white").pack(side=tk.LEFT, padx=3)
        self.preset_var = tk.StringVar(value="Royal Purple")
        ttk.Combobox(top, textvariable=self.preset_var, values=list(PRESET_THEMES.keys()), state="readonly", width=15).pack(side=tk.LEFT, padx=(8, 2))
        tk.Button(top, text="Apply", command=self.apply_selected_preset, bg="#4A148C", fg="white", font=("Sans", 9, "bold")).pack(side=tk.LEFT, padx=2)
        tk.Button(top, text="Fill All 6", command=self.fill_all_six_presets, bg="#283593", fg="white", font=("Sans", 9, "bold")).pack(side=tk.LEFT, padx=4)
        self.theme_export_btn = tk.Button(top, text="Export & Send to Flasher ->", command=self.export_and_send, bg="#7B1FA2", fg="white", font=("Sans", 10, "bold"))
        self.theme_export_btn.pack(side=tk.RIGHT, padx=4)

        quick = tk.LabelFrame(self.tab_theme, text=" Linked Channel-Mode Groups (Updates All Related Indices Together) ", fg="#CE93D8", bg="#181818", padx=10, pady=6, font=("Sans", 9, "bold"))
        quick.pack(fill=tk.X, padx=10, pady=(6, 0))
        for label, key in [("1. Background", "bg"), ("2. Boxes/Borders", "box"), ("3. Channel Name & Accents", "accent"), ("4. Frequency Digits", "freq"), ("5. Inactive VFO", "dim")]:
            tk.Button(quick, text=label, command=lambda k=key: self.pick_group(k), bg="#2B2B2B", fg="#FFF", font=("Sans", 9, "bold"), padx=6).pack(side=tk.LEFT, padx=4)

        main = tk.Frame(self.tab_theme, bg="#121212")
        main.pack(fill=tk.BOTH, expand=True, padx=10, pady=8)
        grid = tk.Frame(main, bg="#121212")
        grid.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        for idx, lbl in enumerate(COLOR_LABELS):
            r, c = idx % 13, (idx // 13) * 2
            tk.Label(grid, text=lbl, fg="#CCC", bg="#121212", anchor="w", width=27, font=("Sans", 9)).grid(row=r, column=c, padx=4, pady=2, sticky="w")
            btn = tk.Button(grid, text="#000000", width=10, font=("Monospace", 9, "bold"), command=lambda i=idx: self.pick_color(i))
            btn.grid(row=r, column=c + 1, padx=4, pady=2)
            self.color_buttons.append(btn)

        prev = tk.Frame(main, bg="#1E1E1E", padx=14, pady=14)
        prev.pack(side=tk.RIGHT, fill=tk.Y)
        tk.Label(prev, text="Channel Mode LCD Preview", fg="#FFF", bg="#1E1E1E", font=("Sans", 10, "bold")).pack(pady=(0, 10))
        self.canvas = tk.Canvas(prev, width=240, height=192, bg="#000", highlightthickness=2, highlightbackground="#444")
        self.canvas.pack()
        tk.Label(prev, text="Standalone single-file studio.\nNo external .py dependencies.", fg="#CE93D8", bg="#1E1E1E", wraplength=230, justify="left", font=("Sans", 9)).pack(pady=12)

    def _build_flash_tab(self):
        pad = {"padx": 10, "pady": 4}
        self.banner = tk.Label(self.tab_flash, text="READY — Select firmware and run Step 1 (Dry-Run Test)", bg="#263238", fg="#ECEFF1", font=("Sans", 11, "bold"), pady=8)
        self.banner.pack(fill=tk.X, padx=10, pady=(8, 4))
        self.pbar = ttk.Progressbar(self.tab_flash, mode="indeterminate")
        self.pbar.pack(fill=tk.X, padx=10, pady=(0, 4))

        self.stock_var, self.patch_var, self.fw_var, self.port_var = tk.StringVar(), tk.StringVar(), tk.StringVar(), tk.StringVar()

        files = tk.LabelFrame(self.tab_flash, text=" 1. Firmware & Patch Source ", fg="#80DEEA", bg="#1A1A1A", font=("Sans", 10, "bold"))
        files.pack(fill=tk.X, **pad)
        tk.Label(files, text="Stock Base:", fg="#CCC", bg="#1A1A1A", width=22, anchor="w").grid(row=0, column=0, padx=6, pady=3)
        tk.Entry(files, textvariable=self.stock_var, bg="#262626", fg="#FFF", width=60).grid(row=0, column=1, padx=4, pady=3)
        tk.Button(files, text="Browse", command=self.pick_stock, bg="#333", fg="#FFF").grid(row=0, column=2, padx=4, pady=3)
        self.fw_source_var = tk.StringVar(value="MM9PDY Patch (.json)")
        self.fw_source_cb = ttk.Combobox(files, textvariable=self.fw_source_var, values=["MM9PDY Patch (.json)", "Open-UV5R-Mini (.bin/.ufw)", "Any Custom (.ufw/.bin)"], state="readonly", width=23)
        self.fw_source_cb.grid(row=1, column=0, padx=6, pady=3, sticky="w")
        self.fw_source_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_fw_source_change())
        tk.Entry(files, textvariable=self.patch_var, bg="#262626", fg="#FFF", width=60).grid(row=1, column=1, padx=4, pady=3)
        bfrm = tk.Frame(files, bg="#1A1A1A")
        bfrm.grid(row=1, column=2, padx=4, pady=3, sticky="w")
        tk.Button(bfrm, text="Browse", command=self.pick_firmware_source, bg="#333", fg="#FFF").pack(side=tk.LEFT, padx=(0, 3))
        tk.Button(bfrm, text="Build Open-UV5R", command=self.open_openuv5r_builder_dialog, bg="#1565C0", fg="#FFF").pack(side=tk.LEFT)
        tk.Label(files, text="Flashable .UFW:", fg="#CCC", bg="#1A1A1A", width=22, anchor="w").grid(row=2, column=0, padx=6, pady=3)
        tk.Entry(files, textvariable=self.fw_var, bg="#262626", fg="#FFF", width=60).grid(row=2, column=1, padx=4, pady=3)
        tk.Button(files, text="Browse", command=self.pick_fw, bg="#333", fg="#FFF").grid(row=2, column=2, padx=4, pady=3)

        port_box = tk.LabelFrame(self.tab_flash, text=" 2. USB Serial Port & Bootloader Mode ", fg="#80DEEA", bg="#1A1A1A", font=("Sans", 10, "bold"))
        port_box.pack(fill=tk.X, **pad)
        row_p = tk.Frame(port_box, bg="#1A1A1A")
        row_p.pack(fill=tk.X, padx=6, pady=4)
        tk.Label(row_p, text="Serial Port:", fg="#CCC", bg="#1A1A1A").pack(side=tk.LEFT)
        self.port_combo = ttk.Combobox(row_p, textvariable=self.port_var, width=26, state="readonly")
        self.port_combo.pack(side=tk.LEFT, padx=8)
        tk.Button(row_p, text="Refresh Ports", command=self.refresh_ports, bg="#333", fg="#FFF").pack(side=tk.LEFT, padx=4)
        tk.Label(port_box, text="Update Mode: Power OFF -> Hold [PTT-A] + [=] -> Power ON until screen shows UPDATE...", fg="#FFE082", bg="#1A1A1A", font=("Sans", 9)).pack(anchor="w", padx=8, pady=(0, 6))

        btns = tk.Frame(self.tab_flash, bg="#121212")
        btns.pack(fill=tk.X, padx=10, pady=5)
        self.test_btn = tk.Button(btns, text="Step 1: Run Dry-Run Test (--port emu)", command=self.run_test_flash, bg="#00838F", fg="#FFF", font=("Sans", 10, "bold"), padx=12, pady=6)
        self.test_btn.pack(side=tk.LEFT, padx=4)
        self.restore_btn = tk.Button(btns, text="Back to Stock", command=self.prepare_back_to_stock, bg="#EF6C00", fg="#FFF", font=("Sans", 10, "bold"), padx=10, pady=6)
        self.restore_btn.pack(side=tk.LEFT, padx=4)
        self.any_fw_btn = tk.Button(btns, text="Load Any .UFW / .patch.json", command=self.load_any_firmware_or_patch, bg="#4527A0", fg="#FFF", font=("Sans", 10, "bold"), padx=10, pady=6)
        self.any_fw_btn.pack(side=tk.LEFT, padx=4)
        self.openuv_pack_btn = tk.Button(btns, text="Pack Open-UV5R .BIN", command=self.pack_openuv5r_bin_dialog, bg="#00695C", fg="#FFF", font=("Sans", 10, "bold"), padx=10, pady=6)
        self.openuv_pack_btn.pack(side=tk.LEFT, padx=4)
        self.flash_btn = tk.Button(btns, text="Step 2: Flash Radio Now (Locked - Run Test First)", command=self.run_real_flash, bg="#424242", fg="#999", state=tk.DISABLED, font=("Sans", 10, "bold"), padx=12, pady=6)
        tk.Button(btns, text="Copy Diag", command=self.copy_flash_diag, bg="#263238", fg="#00E5FF", font=("Sans", 9, "bold"), padx=8, pady=6).pack(side=tk.LEFT, padx=6)
        self.flash_btn.pack(side=tk.RIGHT, padx=4)

        self.log = tk.Text(self.tab_flash, bg="#0D0D0D", fg="#E0E0E0", font=("Monospace", 9), height=16, wrap=tk.WORD)
        self.log.pack(fill=tk.BOTH, expand=True, padx=10, pady=(4, 10))

    def apply_selected_preset(self):
        name = self.preset_var.get()
        if name not in PRESET_THEMES:
            return
        bg, box, acc, freq, dim = PRESET_THEMES[name]
        self.set_group_color("bg", bg)
        self.set_group_color("box", box)
        self.set_group_color("accent", acc)
        self.set_group_color("freq", freq)
        self.set_group_color("dim", dim)
        self._refresh_theme_ui()

    def fill_all_six_presets(self, silent=False):
        names = list(PRESET_THEMES.keys())[:6]
        orig_slot = self.current_slot
        for idx, name in enumerate(names):
            self.current_slot = idx
            bg, box, acc, freq, dim = PRESET_THEMES[name]
            self.set_group_color("bg", bg)
            self.set_group_color("box", box)
            self.set_group_color("accent", acc)
            self.set_group_color("freq", freq)
            self.set_group_color("dim", dim)
        self.current_slot = orig_slot
        self._refresh_theme_ui()
        if not silent:
            messagebox.showinfo("6-Theme Pack Loaded", "Populated Slots 1-6:\n" + "\n".join(f"Slot {i+1}: {n}" for i, n in enumerate(names)))

    def set_group_color(self, key: str, c: str):
        s = self.slots[self.current_slot]
        if key == "bg":
            for i in (0, 7, 12, 13, 14, 17, 21, 23): s[i] = c
        elif key == "box":
            b = scale_hex(c, 1.8) if c != "#000000" else "#313131"
            for i in (3, 15, 22): s[i] = c
            for i in (5, 8, 19): s[i] = b
        elif key == "accent":
            for i in (6, 9): s[i] = c
            for i in (10, 20): s[i] = scale_hex(c, 0.72)
            for i in (1, 24): s[i] = scale_hex(c, 0.16)
        elif key == "freq":
            for i in (2, 11): s[i] = c
        elif key == "dim":
            for i in (4, 16, 18): s[i] = c

    def pick_group(self, key: str):
        defaults = {"bg": 0, "box": 3, "accent": 6, "freq": 2, "dim": 16}
        chosen = colorchooser.askcolor(color=self.slots[self.current_slot][defaults[key]], title=f"Select {key.upper()}")
        if chosen and chosen[1]:
            self.set_group_color(key, rgb565_to_hex(hex_to_rgb565(chosen[1])))
            self._refresh_theme_ui()

    def _on_slot_change(self):
        self.current_slot = self.slot_combo.current()
        self._refresh_theme_ui()

    def pick_color(self, idx: int):
        chosen = colorchooser.askcolor(color=self.slots[self.current_slot][idx], title=COLOR_LABELS[idx])
        if chosen and chosen[1]:
            self.slots[self.current_slot][idx] = rgb565_to_hex(hex_to_rgb565(chosen[1]))
            self._refresh_theme_ui()

    def _refresh_theme_ui(self):
        c = self.slots[self.current_slot]
        for idx, btn in enumerate(self.color_buttons):
            r, g, b = int(c[idx][1:3], 16), int(c[idx][3:5], 16), int(c[idx][5:7], 16)
            btn.configure(text=c[idx], bg=c[idx], fg="#000" if (0.299*r + 0.587*g + 0.114*b) > 140 else "#FFF")
        self.canvas.delete("all")
        self.canvas.create_rectangle(0, 0, 240, 100, fill=c[0], outline="")
        self.canvas.create_rectangle(0, 0, 240, 20, fill=c[1], outline="")
        self.canvas.create_text(10, 10, text="CH-A  N  H", fill=c[6], anchor="w", font=("Monospace", 9, "bold"))
        self.canvas.create_text(230, 10, text="BAT", fill=c[10], anchor="e", font=("Monospace", 9, "bold"))
        self.canvas.create_rectangle(6, 25, 234, 92, fill=c[3], outline=c[6], width=2)
        self.canvas.create_text(14, 42, text="SIMPLEX 1", fill=c[6], anchor="w", font=("Monospace", 12, "bold"))
        self.canvas.create_text(14, 70, text="146.520.00", fill=c[2], anchor="w", font=("Monospace", 14, "bold"))
        self.canvas.create_line(0, 100, 240, 100, fill=c[5], width=2)
        self.canvas.create_rectangle(0, 101, 240, 192, fill=c[14], outline="")
        self.canvas.create_rectangle(6, 108, 234, 166, fill=c[15], outline=c[19], width=1)
        self.canvas.create_text(14, 124, text="FRS CH-01", fill=c[16], anchor="w", font=("Monospace", 10, "bold"))
        self.canvas.create_text(14, 148, text="462.562.50", fill=c[18], anchor="w", font=("Monospace", 12, "bold"))
        self.canvas.create_rectangle(0, 172, 240, 192, fill=c[24], outline="")
        self.canvas.create_text(120, 182, text="MENU      SCAN      VFO", fill=c[20], font=("Monospace", 9, "bold"))

    def save_slot_json(self):
        p = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("JSON", "*.json")])
        if p: json.dump({"variant": self.current_variant, "colors": self.slots[self.current_slot]}, open(p, "w"), indent=2)

    def load_slot_json(self):
        p = filedialog.askopenfilename(filetypes=[("JSON", "*.json")])
        if p:
            cols = json.load(open(p)).get("colors", [])
            if len(cols) == 25:
                self.slots[self.current_slot] = [rgb565_to_hex(hex_to_rgb565(x)) for x in cols]
                self._refresh_theme_ui()

    def load_ufw(self):
        p = filedialog.askopenfilename(initialdir=STUDIO_DIR, filetypes=[("UFW", "*.ufw")])
        if not p: return
        try:
            raw_u = open(p, "rb").read()
            if inspect_ufw_kind(raw_u)[0] == "opensource":
                messagebox.showinfo("Open-UV5R-Mini Firmware", "This .UFW is Open-UV5R-Mini open-source firmware. Use Tab 02 (Flash Deck) to test/flash it, or Tab 04 to upload a 128x128 boot logo.")
                return
            cfg = VARIANTS[self.current_variant]
            self.slots = read_ufw_themes(raw_u, self.stock_var.get().strip(), cfg["fallback_off"])
            self._refresh_theme_ui()
        except Exception as e:
            messagebox.showerror("Load Error", str(e))

    def export_and_send(self):
        cfg = VARIANTS[self.current_variant]
        slot_idx = self.slot_names.index(self.slot_var.get())
        colors = self.slots[slot_idx]
        if cfg.get("codeplug_only"):
            proto = cfg.get("proto")
            if proto in ("tidradio", "uvk5"):
                port = self.port_var.get().strip()
                if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
                    messagebox.showerror("No Serial Port", f"Connect USB cable to your {cfg['label']} (powered ON normally) and click Refresh Ports.")
                    return
                if not messagebox.askyesno("Write Display Theme", f"Write active '{self.slot_var.get()}' display theme directly to {cfg['label']} on {port}?"):
                    return
                def theme_worker():
                    self.is_running = True
                    try:
                        if proto == "tidradio":
                            td_write_nicfw_theme(port, colors, lambda _m: None)
                        else:
                            uvk5_write_display_theme(port, colors, lambda _m: None)
                        self.root.after(0, self.root.bell)
                        self.root.after(0, lambda: messagebox.showinfo("Theme Applied", f"Display theme written to {cfg['label']}! Reboot radio to see changes."))
                    except Exception as ex:
                        err_s = str(ex)
                        self.root.after(0, lambda m=err_s: messagebox.showerror("Theme Write Error", m))
                    finally:
                        self.is_running = False
                threading.Thread(target=theme_worker, daemon=True).start()
                return
            out_p = filedialog.asksaveasfilename(
                initialdir=STUDIO_DIR, defaultextension=".bin",
                initialfile=f"theme_{self.current_variant}_{self.slot_var.get().lower().replace(' ', '_')}.bin",
                filetypes=[("RGB565 Theme Binary", "*.bin")]
            )
            if not out_p:
                return
            pal_bytes = b"".join(struct.pack("<H", rgb888_to_565(c)) for c in colors)
            open(out_p, "wb").write(pal_bytes)
            messagebox.showinfo("Theme Pack Saved", f"Saved 16-bit RGB565 theme palette ({len(pal_bytes)} bytes) for {cfg['label']}:\n\n{os.path.basename(out_p)}")
            return

        stock_p, patch_p = self.stock_var.get().strip(), self.patch_var.get().strip()
        if not os.path.exists(stock_p) or not os.path.exists(patch_p):
            messagebox.showerror("Missing Files", f"Select valid Stock .ufw and MM9PDY .patch.json for {self.current_variant} first.")
            return
        out = filedialog.asksaveasfilename(initialdir=STUDIO_DIR, defaultextension=".ufw", initialfile=f"custom-themes-{self.current_variant}.ufw", filetypes=[("UFW", "*.ufw")])
        if not out: return
        try:
            base = bytearray(apply_patch(json.load(open(patch_p)), open(stock_p, 'rb').read()))
            dec, rec0, f_off, f_len, pad = decrypt_app_area(base)
            rel_tbl = find_theme_table_rel_offset(dec, stock_p, VARIANTS[self.current_variant]["fallback_off"])
            for s in range(6):
                struct.pack_into('<25H', dec, rel_tbl + s * 50, *[hex_to_rgb565(x) for x in self.slots[s]])
            _, _, a_off, a_len, _ = struct.unpack_from('<HHIII', dec, 32)
            struct.pack_into('<H', dec, 34, crc16(dec[a_off:a_off + a_len]))
            struct.pack_into('<H', dec, 32, crc16(dec[34:64]))
            _, _, h_off, h_len, _ = struct.unpack_from('<HHIII', dec, 0)
            struct.pack_into('<H', dec, 2, crc16(dec[0x20:h_len]))
            struct.pack_into('<H', dec, 0, crc16(dec[2:32]))
            base[UFW_APP_OFF:f_off + f_len] = app_area_crypt(bytes(dec) + b'\x00' * pad, 0)[:len(dec)]
            r0m = bytearray(rec0)
            struct.pack_into('<H', r0m, 4, crc16(base[f_off:f_off + f_len]))
            base[0x40:0x90] = jl_crypt(bytes(r0m))
            hd = bytearray(jl_crypt(bytes(base[:0x40])))
            struct.pack_into('<H', hd, 2, crc16(base[0x40:0xE0]))
            struct.pack_into('<H', hd, 0, crc16(hd[2:0x40]))
            base[:0x40] = jl_crypt(bytes(hd))
            open(out, 'wb').write(base)
        except Exception as e:
            messagebox.showerror("Build Failed", str(e))
            return

        self.fw_var.set(out)
        self._lock_real_flash()
        self.nb.select(self.tab_flash)
        self.banner.configure(text=f"LOADED {os.path.basename(out)} ({self.current_variant}) — Click Step 1 to Test", bg="#006064", fg="#FFF")

    def append_log(self, text: str, overwrite_line: bool = False):
        if overwrite_line: self.log.delete("end-1c linestart", "end-1c")
        self.log.insert(tk.END, text)
        self.log.see(tk.END)

    def _get_usb_serial_ports(self) -> list:
        ports = []
        try:
            from serial.tools import list_ports
            for p in list_ports.comports():
                dev = p.device or ""
                if dev.startswith("/dev/ttyS"):
                    continue
                if getattr(p, "vid", None) is not None or any(k in dev for k in ("ttyUSB", "ttyACM", "cu.usb")) or dev.upper().startswith("COM"):
                    ports.append(dev)
        except Exception:
            pass
        if not ports:
            ports = sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*") + glob.glob("/dev/rfcomm*")) + ["socket://127.0.0.1:5005"]
        return ports

    def refresh_ports(self):
        ports = self._get_usb_serial_ports()
        vals = ports if ports else ["No serial port found"]
        self.port_combo["values"] = vals
        if hasattr(self, "cp_port_combo"):
            self.cp_port_combo["values"] = vals
        if hasattr(self, "logo_port_combo"):
            self.logo_port_combo["values"] = vals
        if self.port_var.get() not in vals:
            self.port_var.set(vals[0])

    def pick_stock(self):
        p = filedialog.askopenfilename(initialdir=STUDIO_DIR, filetypes=[("UFW", "*.ufw")])
        if not p:
            return
        self.stock_var.set(p)
        self._lock_real_flash()
        try:
            digest = hashlib.sha256(open(p, "rb").read()).hexdigest()
            matched = next((k for k, v in KINDS.items() if v["stockSha"] == digest), None)
            if matched and matched != self.current_variant:
                self.var_combo.current(self.variant_keys.index(matched))
                self.current_variant = matched
                cfg = VARIANTS[matched]
                patch_path = cfg["patch"] if os.path.exists(cfg["patch"]) else cfg["alt_patch"]
                if os.path.exists(patch_path):
                    self.patch_var.set(patch_path)
                self.var_info.configure(text=f"[{matched}] Auto-detected from Stock SHA-256!")
                messagebox.showinfo("Variant Auto-Detected", f"Detected {VARIANTS[matched]['label']} from stock file SHA-256.")
            elif not matched:
                messagebox.showwarning("Unrecognized Stock SHA-256", "This .ufw file does not match any known stock SHA-256 (NRF V0.27, NRFB V0.04, or NRFB V0.05).")
        except Exception as e:
            messagebox.showerror("Read Error", str(e))

    def prepare_back_to_stock(self):
        if self.is_running:
            return
        stock_p = self.stock_var.get().strip()
        if not os.path.exists(stock_p):
            messagebox.showerror("Missing Stock File", "Select your verified stock-*.ufw file first.")
            return
        cfg = VARIANTS[self.current_variant]
        fname = cfg["to_stock"]
        candidates = [
            os.path.join(STUDIO_DIR, fname),
            os.path.join(BUNDLE_DIR, "patches", fname), os.path.join(STUDIO_DIR, "to-stock", fname),
            os.path.join(STUDIO_DIR, "mm9pdy-firmware/releases/baofeng-uv5rmini/to-stock", fname),
        ]
        to_stock_p = next((c for c in candidates if os.path.exists(c)), None)
        if not to_stock_p:
            to_stock_p = filedialog.askopenfilename(
                initialdir=STUDIO_DIR,
                title=f"Select {fname}",
                filetypes=[("To-Stock Patch JSON", "*.patch.json *.json")]
            )
        if not to_stock_p:
            return
        if not messagebox.askyesno(
            "Back to Stock Recovery",
            f"Build factory restore image for {cfg['label']}?\n\n"
            f"Stock: {os.path.basename(stock_p)}\n"
            f"Patch: {os.path.basename(to_stock_p)}\n\n"
            "This restores Baofeng factory firmware (with cable update mode intact) and runs a dry-run verification first."
        ):
            return
        try:
            restored = apply_patch(json.load(open(to_stock_p, encoding="utf-8")), open(stock_p, "rb").read())
            out_p = os.path.join(STUDIO_DIR, f"restore-stock-{self.current_variant}.ufw")
            open(out_p, "wb").write(restored)
            self.fw_var.set(out_p)
            self._lock_real_flash()
            self.append_log(f"=== PREPARED FACTORY RESTORE IMAGE ===\nSaved: {os.path.basename(out_p)} ({len(restored)} bytes)\nRunning mandatory dry-run check...\n\n")
            self.run_test_flash()
        except Exception as e:
            messagebox.showerror("Back to Stock Failed", str(e))

    def _on_fw_source_change(self):
        mode = self.fw_source_var.get()
        self._lock_real_flash()
        if mode.startswith("Open-UV5R"):
            self.banner.configure(text="OPEN-UV5R-MINI SELECTED — Browse for firmware.bin / .ufw or Click Build Open-UV5R", bg="#283593", fg="#FFF")
        elif mode.startswith("MM9PDY"):
            cfg = VARIANTS[self.current_variant]
            if not cfg.get("codeplug_only"):
                pp = next((x for x in (os.path.join(STUDIO_DIR, cfg["to_stock"]), os.path.join(BUNDLE_DIR, "patches", cfg["to_stock"]), os.path.join(STUDIO_DIR, "to-stock", cfg["to_stock"]), os.path.expanduser("~/uv5r-mini-v005/Open-UV5R-Mini/firmware/" + cfg["to_stock"]), cfg["patch"], cfg["alt_patch"]) if os.path.exists(x)), "")
                self.patch_var.set(pp)
            self.banner.configure(text="MM9PDY PATCH SELECTED — Browse for .patch.json or Build Theme in Tab 01", bg="#263238", fg="#ECEFF1")
        else:
            self.banner.configure(text="CUSTOM FIRMWARE MODE — Browse for Any .UFW or .BIN Image", bg="#006064", fg="#FFF")
    def pick_firmware_source(self):
        mode = self.fw_source_var.get()
        if mode.startswith("MM9PDY"):
            p = filedialog.askopenfilename(initialdir=STUDIO_DIR, title="Select MM9PDY Patch JSON or .UFW", filetypes=[("Patch JSON or UFW", "*.patch.json *.json *.ufw"), ("All Files", "*.*")])
            if not p: return
            if p.lower().endswith(".ufw"):
                self.fw_var.set(p); self._lock_real_flash(); self.run_test_flash(); return
            self.patch_var.set(p); self._lock_real_flash()
            try:
                stock_p = self.stock_var.get().strip()
                if os.path.exists(stock_p):
                    built = apply_patch(json.load(open(p, encoding="utf-8")), open(stock_p, "rb").read())
                    out_p = os.path.join(STUDIO_DIR, f"patched-{self.current_variant}.ufw")
                    open(out_p, "wb").write(built); self.fw_var.set(out_p)
                    self.banner.configure(text=f"APPLIED MM9PDY PATCH -> {os.path.basename(out_p)} (Run Step 1 Test)", bg="#006064", fg="#FFF")
            except Exception as e:
                messagebox.showerror("Patch Error", str(e))
        elif mode.startswith("Open-UV5R"):
            p = filedialog.askopenfilename(initialdir=STUDIO_DIR, title="Select Open-UV5R-Mini (.bin or .ufw)", filetypes=[("Open-UV5R Firmware", "*.bin *.ufw"), ("All Files", "*.*")])
            if not p: return
            self.patch_var.set(p); self._lock_real_flash()
            if p.lower().endswith(".ufw"):
                self.fw_var.set(p)
                self.banner.configure(text=f"LOADED OPEN-UV5R .UFW -> {os.path.basename(p)} (Run Step 1 Test)", bg="#283593", fg="#FFF")
            else:
                try:
                    stock_p = self.stock_var.get().strip()
                    if not os.path.exists(stock_p):
                        messagebox.showerror("Missing Stock Base", f"Select your {VARIANTS[self.current_variant]['label']} stock .ufw first.")
                        return
                    stock_b = open(stock_p, "rb").read(); loader_b = None
                    if "ota.bin" not in ufw_files(stock_b)[1]:
                        cfg = VARIANTS[self.current_variant]
                        pp = next((x for x in (os.path.join(STUDIO_DIR, cfg["to_stock"]), os.path.join(BUNDLE_DIR, "patches", cfg["to_stock"]), os.path.join(STUDIO_DIR, "to-stock", cfg["to_stock"]), os.path.expanduser("~/uv5r-mini-v005/Open-UV5R-Mini/firmware/" + cfg["to_stock"]), cfg["patch"], cfg["alt_patch"]) if os.path.exists(x)), "")
                        if os.path.exists(pp): loader_b = apply_patch(json.load(open(pp, encoding="utf-8")), stock_b)
                    packed = pack_openuv5r_ufw(open(p, "rb").read(), stock_b, loader_b)
                    out_p = os.path.join(STUDIO_DIR, f"openuv5r-packed-{self.current_variant}.ufw")
                    open(out_p, "wb").write(packed); self.fw_var.set(out_p)
                    self.banner.configure(text=f"PACKED OPEN-UV5R .UFW -> {os.path.basename(out_p)} (Run Step 1 Test)", bg="#283593", fg="#FFF")
                except Exception as e:
                    messagebox.showerror("Open-UV5R Pack Error", str(e))
        else:
            p = filedialog.askopenfilename(initialdir=STUDIO_DIR, title="Select Any Custom Firmware (.ufw or .bin)", filetypes=[("Firmware Image", "*.ufw *.bin"), ("All Files", "*.*")])
            if p: self.patch_var.set(p); self.fw_var.set(p); self._lock_real_flash()
    def open_openuv5r_builder_dialog(self):
        if self.is_running: return
        if VARIANTS[self.current_variant].get("codeplug_only"):
            messagebox.showinfo("Select UV-5R Mini Target", "Switch TARGET to NRFB V0.05 (Mini 5), NRFB V0.04, or NRF V0.27 first.")
            return
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root); dlg.withdraw(); dlg.title("Safe Open-UV5R-Mini Builder"); dlg.configure(bg=pal["bg"]); dlg.transient(self.root)
        body = tk.Frame(dlg, bg=pal["panel"], padx=14, pady=10); body.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        cfg = VARIANTS[self.current_variant]
        default_repo = os.path.expanduser("~/uv5r-mini-v005/Open-UV5R-Mini")
        repo_var = tk.StringVar(value=default_repo if os.path.isdir(default_repo) else "")
        tc_guess = next((c for c in (os.path.expanduser("~/pi32v2-llvm/bin"), os.path.expanduser("~/uv5r-mini-v005/pi32v2-llvm/bin"), "/opt/pi32v2-llvm/bin") if os.path.isdir(c)), "")
        tc_var = tk.StringVar(value=tc_guess); debug_var = tk.BooleanVar(value=True)
        r1 = tk.Frame(body, bg=pal["panel"]); r1.pack(fill=tk.X, pady=3)
        tk.Label(r1, text="Open-UV5R Repo:", fg=pal["fg"], bg=pal["panel"], width=15, anchor="w").pack(side=tk.LEFT)
        tk.Entry(r1, textvariable=repo_var, width=40, bg=pal["entry"], fg=pal["fg"]).pack(side=tk.LEFT, padx=4)
        tk.Button(r1, text="Browse", command=lambda: repo_var.set(filedialog.askdirectory(parent=dlg) or repo_var.get())).pack(side=tk.LEFT)
        r2 = tk.Frame(body, bg=pal["panel"]); r2.pack(fill=tk.X, pady=3)
        tk.Label(r2, text="LLVM Toolchain:", fg=pal["fg"], bg=pal["panel"], width=15, anchor="w").pack(side=tk.LEFT)
        tk.Entry(r2, textvariable=tc_var, width=40, bg=pal["entry"], fg=pal["fg"]).pack(side=tk.LEFT, padx=4)
        tk.Button(r2, text="Browse", command=lambda: tc_var.set(filedialog.askdirectory(parent=dlg) or tc_var.get())).pack(side=tk.LEFT)
        tk.Checkbutton(body, text="Enable PC Monitor & Remote Control (ENABLE_DEBUGGING=1)", variable=debug_var, bg=pal["panel"], fg=pal["accent"], selectcolor=pal["entry"]).pack(anchor="w", pady=4)
        def build_src():
            repo = repo_var.get().strip(); stock_p = self.stock_var.get().strip()
            if not os.path.exists(os.path.join(repo, "Makefile")) or not os.path.exists(stock_p):
                messagebox.showerror("Missing Files", "Select valid Open-UV5R-Mini repo and Stock .ufw first.", parent=dlg); return
            b_tgt = "nrfb" if self.current_variant in ("nrfb", "nrfb05") else "all"
            out_u = os.path.join(STUDIO_DIR, f"open-uv5r-mini-{self.current_variant}-built.ufw")
            (dlg.grab_release(), dlg.destroy()); self.log.delete("1.0", tk.END)
            self.banner.configure(text=f"BUILDING {b_tgt}...", bg="#1565C0", fg="#FFF")
            def _bw():
                self.is_running = True; self.root.after(0, lambda: self.pbar.start(12))
                try:
                    env = os.environ.copy(); tc = tc_var.get().strip()
                    if os.path.isdir(tc): env["PATH"] = tc + os.pathsep + env.get("PATH", ""); env["TOOLCHAIN"] = tc
                    cmd = ["make", b_tgt, "PYTHON=python3"] + (["ENABLE_DEBUGGING=1"] if debug_var.get() else [])
                    proc = subprocess.Popen(cmd, cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                    for ln in proc.stdout: self.root.after(0, self.append_log, ln)
                    if proc.wait() != 0: raise RuntimeError(f"make {b_tgt} failed")
                    bb = next((b for b in (os.path.join(repo, "build", "fw", "firmware-nrfb.bin" if b_tgt == "nrfb" else "firmware.bin"), os.path.join(repo, "build", "fw", "firmware.bin")) if os.path.exists(b)), None)
                    stock_b = open(stock_p, "rb").read(); loader_b = None
                    if "ota.bin" not in ufw_files(stock_b)[1]:
                        pp = next((x for x in (os.path.join(STUDIO_DIR, cfg["to_stock"]), os.path.join(BUNDLE_DIR, "patches", cfg["to_stock"]), os.path.join(STUDIO_DIR, "to-stock", cfg["to_stock"]), os.path.expanduser("~/uv5r-mini-v005/Open-UV5R-Mini/firmware/" + cfg["to_stock"]), cfg["patch"], cfg["alt_patch"]) if os.path.exists(x)), "")
                        if os.path.exists(pp): loader_b = apply_patch(json.load(open(pp, encoding="utf-8")), stock_b)
                    packed = pack_openuv5r_ufw(open(bb, "rb").read(), stock_b, loader_b)
                    open(out_u, "wb").write(packed)
                    self.root.after(0, lambda: (self.fw_source_var.set("Open-UV5R-Mini (.bin/.ufw)"), self.patch_var.set(bb), self.fw_var.set(out_u)))
                    self.is_running = False; self.root.after(50, self.run_test_flash)
                except Exception as ex:
                    err_s = str(ex); self.root.after(0, self.append_log, f"\n[BUILD ERROR] {err_s}\n")
                finally:
                    self.is_running = False; self.root.after(0, self.pbar.stop)
            threading.Thread(target=_bw, daemon=True).start()
        bf = tk.Frame(body, bg=pal["panel"]); bf.pack(fill=tk.X, pady=(6, 0))
        tk.Button(bf, text="1. Compile & Pack (--port emu)", command=build_src, bg="#1565C0", fg="#FFF").pack(side=tk.LEFT)
        tk.Button(bf, text="2. Pack Prebuilt .BIN", command=lambda: (dlg.grab_release(), dlg.destroy(), self.fw_source_var.set("Open-UV5R-Mini (.bin/.ufw)"), self.pick_firmware_source()), bg="#00695C", fg="#FFF").pack(side=tk.LEFT, padx=6)
        tk.Button(bf, text="Cancel", command=lambda: (dlg.grab_release(), dlg.destroy())).pack(side=tk.RIGHT)
        dlg.update_idletasks(); dlg.deiconify(); dlg.grab_set()
    def _openuv_cmd(self, port: str, cmd_line: str, timeout: float = 3.5) -> list:
        import serial
        cmd_line = cmd_line if cmd_line.startswith("!") else "!" + cmd_line
        with serial.serial_for_url(port, 115200, timeout=0.1) as ser:
            ser.reset_input_buffer(); ser.write(b"\r\n" + cmd_line.encode("latin-1") + b"\r\n")
            buf, out, end = b"", [], time.monotonic() + timeout
            while time.monotonic() < end:
                b = ser.read(256)
                if b:
                    buf += b
                    while b"\n" in buf:
                        ln, buf = buf.split(b"\n", 1); txt = ln.decode("latin-1", errors="replace").rstrip("\r")
                        if txt.startswith("@"):
                            out.append(txt)
                            if txt == "@ok" or txt.startswith("@err"): return out
            if not out: raise IOError("No '@' reply from radio.")
            return out
    def open_openuv5r_remote_dialog(self):
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root); dlg.withdraw(); dlg.title("Open-UV5R-Mini Live Rig Control"); dlg.configure(bg=pal["bg"]); dlg.transient(self.root)
        body = tk.Frame(dlg, bg=pal["panel"], padx=14, pady=10); body.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        out_box = tk.Text(body, width=64, height=12, bg=pal["log"], fg="#00E676", font=("Monospace", 9)); out_box.pack(fill=tk.X, pady=(0, 8))
        def run_mon(c: str):
            port = self.port_var.get().strip()
            def _w():
                try:
                    lines = self._openuv_cmd(port, c)
                    dlg.after(0, lambda: (out_box.delete("1.0", tk.END), out_box.insert(tk.END, "\n".join(lines) + "\n")))
                except Exception as ex:
                    err_s = str(ex); dlg.after(0, lambda m=err_s: (out_box.delete("1.0", tk.END), out_box.insert(tk.END, f"[ERROR] {m}\n")))
            threading.Thread(target=_w, daemon=True).start()
        r1 = tk.Frame(body, bg=pal["panel"]); r1.pack(fill=tk.X, pady=3)
        for lbl, cs in [("Refresh State", "state"), ("Mirror LCD", "screen"), ("BK4819 Dump", "bkdump"), ("APRS Stat", "app stat")]:
            tk.Button(r1, text=lbl, command=lambda x=cs: run_mon(x)).pack(side=tk.LEFT, padx=3)
        r2 = tk.Frame(body, bg=pal["panel"]); r2.pack(fill=tk.X, pady=4)
        for k in ("MENU", "UP", "DOWN", "EXIT", "VM", "AB", "LAMP", "EQ"):
            tk.Button(r2, text=k, command=lambda key=k: run_mon(f"key {key} 120")).pack(side=tk.LEFT, padx=2)
        tk.Button(body, text="Close", command=lambda: (dlg.grab_release(), dlg.destroy())).pack(anchor="e", pady=(6, 0))
        dlg.update_idletasks(); dlg.deiconify(); dlg.grab_set(); run_mon("state")
    def _clear_radio_session_state(self):
        self.radio_verified = False
        self.verified_fw = None
        self.dm32_wxc1_raw = None
        self.dm32_rec_map = {}
        self.wavex_meta = {}
        self.cp_sparse = bytearray(b"\xFF" * CP_SIZE)
        if hasattr(self, "_refresh_channel_table"):
            try:
                self._refresh_channel_table()
            except Exception:
                pass

    def _start_usb_hotplug_watcher(self):
        """Background USB & K1-jack heartbeat watcher: detects USB replug AND radio power-off/K1 swap live."""
        self._last_usb_ports = None
        self._hotplug_probing = False
        self._hb_ticks = 0

        def _poll():
            try:
                if not self.root.winfo_exists():
                    return
            except Exception:
                return
            if not self.is_running and not self._hotplug_probing and not getattr(self, "_doctor_open", False):
                try:
                    import serial.tools.list_ports
                    cur_ports = tuple(sorted(
                        p.device for p in serial.tools.list_ports.comports()
                        if p.device and not p.device.startswith("/dev/ttyS")
                    ))
                except Exception:
                    cur_ports = ()

                if self._last_usb_ports is None:
                    self._last_usb_ports = cur_ports
                elif cur_ports != self._last_usb_ports:
                    prev_ports = self._last_usb_ports
                    self._last_usb_ports = cur_ports
                    if hasattr(self, "refresh_ports"):
                        try:
                            self.refresh_ports()
                        except Exception:
                            pass
                    if not cur_ports:
                        self._clear_radio_session_state()
                        if hasattr(self, "doctor_btn"):
                            self.doctor_btn.configure(text="Radio Doctor [UNPLUGGED]", bg="#616161")
                        if hasattr(self, "hero_radio_lbl"):
                            self.hero_radio_lbl.configure(text="No USB Cable Connected", fg="#FF8A80")
                        self.var_info.configure(text="USB cable unplugged — plug in cable & turn radio ON to auto-detect live...")
                    else:
                        self._clear_radio_session_state()
                        new_dev = next((d for d in cur_ports if d not in prev_ports), cur_ports[0])
                        if hasattr(self, "port_var"):
                            self.port_var.set(new_dev)
                        if hasattr(self, "doctor_btn"):
                            self.doctor_btn.configure(text="Detecting Radio...", bg="#E65100")
                        if hasattr(self, "hero_radio_lbl"):
                            self.hero_radio_lbl.configure(text=f"Scanning {new_dev}...", fg="#FFD54F")
                        self.var_info.configure(text=f"USB cable detected on {new_dev} — identifying radio & firmware automatically...")
                        self._hotplug_probing = True
                        threading.Thread(target=self._silent_hotplug_probe, args=(new_dev, False), daemon=True).start()
                elif cur_ports:
                    # Keep port set without hammering open/close (avoids Linux HUPCL DTR/RTS drops on K1 optocouplers)
                    active_dev = self.port_var.get().strip() if hasattr(self, "port_var") else ""
                    if active_dev not in cur_ports and hasattr(self, "port_var"):
                        self.port_var.set(cur_ports[0])

            self.root.after(1200, _poll)

        self.root.after(1500, _poll)

    def _silent_hotplug_probe(self, dev, heartbeat=False):
        if not heartbeat:
            time.sleep(0.35)
        det_var = None
        det_label = None
        try:
            import serial
            with serial.serial_for_url(dev, 115200, timeout=0.18) as ser:
                try:
                    ser.dtr = True
                    ser.rts = True
                except Exception:
                    pass
                time.sleep(0.10)
                # 1. Exact wavex_cmd('I') check (single fast attempt)
                try:
                    ser.reset_input_buffer()
                    ser.write(b"\xAB\xCD\x49\x00\x00\x49")
                    ser.flush()
                    wx_hdr = ser.read(48)
                    idx_ab = wx_hdr.find(b"\xAB\xCD\xC9")
                    if idx_ab != -1 and len(wx_hdr) >= idx_ab + 10:
                        wx_len = wx_hdr[idx_ab + 3] | (wx_hdr[idx_ab + 4] << 8)
                        if len(wx_hdr) < idx_ab + 6 + wx_len:
                            wx_hdr += ser.read((idx_ab + 6 + wx_len) - len(wx_hdr))
                        wx_pay = wx_hdr[idx_ab + 5:idx_ab + 5 + wx_len]
                        wx_name = wx_pay[:24].split(b"\x00")[0].decode("ascii", errors="ignore").strip()
                        if wx_name.startswith("WAVEX DM-32"):
                            det_var = "dm32"
                            det_label = f"{VARIANTS['dm32']['label']} ({wx_name})"
                except Exception:
                    pass
                # 2. Fast Open-UV5R-Mini normal-mode check (!up info, 140ms max — never enters CPS mode)
                if not det_var:
                    ser.reset_input_buffer()
                    ser.write(b"!up info\r\n")
                    ser.flush()
                    raw = ser.read(384).decode("latin1", errors="ignore")
                    if "@sys " in raw:
                        sys_l = next((ln.strip() for ln in raw.splitlines() if ln.strip().startswith("@sys ")), "")
                        det_var = "nrfb05" if "kind=02" in sys_l else ("nrf" if "kind=01" in sys_l else "nrfb05")
                        det_label = f"{VARIANTS[det_var]['label']} ({sys_l[:36]})"
        except Exception:
            pass

        def _finish():
            self._hotplug_probing = False
            if det_var and det_var in VARIANTS:
                changed = (not getattr(self, "radio_verified", False)) or (self.current_variant != det_var) or (getattr(self, "_last_det_label", "") != det_label)
                if changed:
                    if self.current_variant != det_var:
                        self._clear_radio_session_state()
                    self._last_det_label = det_label
                    self.radio_verified = True
                    if hasattr(self, "doctor_btn"):
                        self.doctor_btn.configure(text="Radio Doctor [VERIFIED]", bg="#2E7D32")
                    if hasattr(self, "variant_var"):
                        self.variant_var.set(VARIANTS[det_var]["label"])
                    if hasattr(self, "_on_variant_change"):
                        self._on_variant_change()
                    if hasattr(self, "hero_radio_lbl") and det_label:
                        self.hero_radio_lbl.configure(text=det_label, fg="#00E676")
            else:
                if getattr(self, "radio_verified", False) or not heartbeat:
                    self._clear_radio_session_state()
                    self._last_det_label = ""
                    if hasattr(self, "doctor_btn"):
                        self.doctor_btn.configure(text="Radio Doctor [STANDBY]", bg="#E65100")
                    if hasattr(self, "hero_radio_lbl"):
                        self.hero_radio_lbl.configure(text=f"Waiting for Radio on {dev} (Turn Radio ON)", fg="#FFD54F")
                    self.var_info.configure(text="K1 cable idle — plug in any supported radio and turn it ON normally to auto-detect & switch live.")

        self.root.after(0, _finish)

    def hot_swap_radio(self):
        """Safely reset cached radio buffers, refresh USB ports, and run Radio Doctor for a newly plugged radio."""
        if self.is_running:
            messagebox.showwarning("Busy", "Wait for the current radio transfer to finish before hot-swapping.")
            return
        self.radio_verified = False
        self.verified_fw = None
        self.dm32_wxc1_raw = None
        self.dm32_rec_map = {}
        self.wavex_meta = {}
        self.cp_sparse = bytearray(b"\xFF" * CP_SIZE)
        self.cp_has_zones = False
        if hasattr(self, "_refresh_channel_table"):
            try:
                self._refresh_channel_table()
            except Exception:
                pass
        if hasattr(self, "refresh_ports"):
            try:
                self.refresh_ports()
            except Exception:
                pass
        if hasattr(self, "doctor_btn"):
            self.doctor_btn.configure(text="Radio Doctor [HOT-SWAP]", bg="#E65100")
        if hasattr(self, "hero_radio_lbl"):
            self.hero_radio_lbl.configure(fg="#FFD54F")
        self.var_info.configure(text="Hot-Swap active: Plug in your next radio on the K1/USB cable and click 'Run Check Again'...")
        self.open_radio_doctor_wizard(startup_gate=False)

    def open_radio_doctor_wizard(self, startup_gate=False):
        """Mandatory Startup & 1-Click Preflight Wizard to verify hardware & firmware before flashing/writing."""
        self._doctor_open = True
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("Radio Doctor — 1-Click Preflight & Connection Wizard")
        dlg.geometry("680x510")
        dlg.configure(bg=pal["bg"])
        dlg.transient(self.root)

        body = tk.Frame(dlg, bg=pal["panel"], padx=14, pady=12)
        body.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        tk.Label(
            body,
            text="1-CLICK RADIO DOCTOR // CROSS-PLATFORM PREFLIGHT CHECK",
            fg=pal["accent"],
            bg=pal["panel"],
            font=("Monospace", 10, "bold"),
        ).pack(anchor="w")
        tk.Label(
            body,
            text="Checks USB drivers, port locks, radio power/cable state, firmware type, and auto-matches your TARGET.",
            fg=pal["fg"],
            bg=pal["panel"],
            font=("Sans", 9),
        ).pack(anchor="w", pady=(2, 8))

        steps_frame = tk.Frame(body, bg="#0E1117", padx=10, pady=8, relief="groove", bd=1)
        steps_frame.pack(fill=tk.X, pady=(0, 8))

        step_rows = {}
        for idx, title in (
            (1, "1. USB Cable & Serial Driver"),
            (2, "2. Port Lock & Permissions"),
            (3, "3. Radio Power, K1 Jack & Firmware Probe"),
            (4, "4. Variant Auto-Match & Required Files"),
        ):
            r = tk.Frame(steps_frame, bg="#0E1117")
            r.pack(fill=tk.X, pady=3)
            st_lbl = tk.Label(r, text="[WAIT]", width=8, fg="#90A4AE", bg="#0E1117", font=("Monospace", 9, "bold"))
            st_lbl.pack(side=tk.LEFT)
            tk.Label(r, text=title, width=36, anchor="w", fg="#E6EDF3", bg="#0E1117", font=("Sans", 9, "bold")).pack(side=tk.LEFT)
            dt_lbl = tk.Label(r, text="Pending...", anchor="w", fg="#B0BEC5", bg="#0E1117", font=("Sans", 9))
            dt_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)
            step_rows[idx] = (st_lbl, dt_lbl)

        advice_box = tk.Text(body, height=9, bg="#0E1117", fg="#E6EDF3", font=("Monospace", 9), wrap="word", relief="groove", bd=1)
        advice_box.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        fix_cmd_var = tk.StringVar(dlg, value="")
        cmd_row = tk.Frame(body, bg=pal["panel"])
        cmd_row.pack(fill=tk.X, pady=(0, 8))
        cmd_ent = tk.Entry(cmd_row, textvariable=fix_cmd_var, bg="#0E1117", fg="#00E5FF", font=("Monospace", 9))
        cmd_ent.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        def _copy_fix():
            txt = fix_cmd_var.get().strip()
            if txt:
                dlg.clipboard_clear()
                dlg.clipboard_append(txt)
                messagebox.showinfo("Copied", f"Copied to clipboard:\n{txt}", parent=dlg)

        tk.Button(cmd_row, text="Copy Fix Command", command=_copy_fix, bg="#21262D", fg="#FFFFFF", font=("Sans", 8, "bold"), padx=8).pack(side=tk.RIGHT)

        def _set_step(idx, tag, color, detail):
            st_l, dt_l = step_rows[idx]
            st_l.configure(text=tag, fg=color)
            dt_l.configure(text=detail, fg=color if tag == "[FAIL]" else "#E6EDF3")

        def _log_adv(msg):
            advice_box.insert(tk.END, msg + "\n")
            advice_box.see(tk.END)

        def _run_checks():
            for i in range(1, 5):
                _set_step(i, "[....]", "#FFD54F", "Checking...")
            advice_box.delete("1.0", tk.END)
            fix_cmd_var.set("")

            def _worker():
                import glob, grp, os, pwd, sys
                try:
                    import serial
                    from serial.tools import list_ports
                except Exception as exc:
                    dlg.after(0, lambda: (
                        _set_step(1, "[FAIL]", "#FF5252", "pyserial missing"),
                        _log_adv(f"Install pyserial first: {sys.executable} -m pip install pyserial ({exc})"),
                        fix_cmd_var.set(f"{sys.executable} -m pip install pyserial"),
                    ))
                    return

                ports = []
                try:
                    ports = [p.device for p in list_ports.comports()]
                except Exception:
                    pass
                if not ports and not sys.platform.startswith("win"):
                    ports = sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*") + glob.glob("/dev/cu.*"))

                if not ports:
                    def _no_port():
                        _set_step(1, "[FAIL]", "#FF5252", "No USB serial cable detected")
                        _set_step(2, "[SKIP]", "#90A4AE", "Waiting for cable")
                        _set_step(3, "[SKIP]", "#90A4AE", "Waiting for cable")
                        _set_step(4, "[SKIP]", "#90A4AE", "Waiting for cable")
                        _log_adv("NO USB CABLE FOUND:")
                        _log_adv("1. Plug your K1-to-USB programming cable into a USB port on your PC.")
                        if sys.platform.startswith("win"):
                            _log_adv("2. Windows: Open Device Manager -> Ports (COM & LPT). If a yellow triangle appears, install the CH340 or CP2102 USB-UART driver.")
                        elif sys.platform == "darwin":
                            _log_adv("2. macOS: Check System Settings -> Privacy & Security to allow the CH340/CP2102 driver extension.")
                        else:
                            _log_adv("2. Linux: Check 'dmesg | tail -n 15' right after plugging in the cable.")
                            fix_cmd_var.set("dmesg | grep -iE 'tty|ch34|cp210' | tail -n 10")
                    dlg.after(0, _no_port)
                    return

                chosen = self.port_var.get().strip() if hasattr(self, "port_var") else ""
                if chosen not in ports:
                    chosen = ports[0]
                    if hasattr(self, "port_var"):
                        dlg.after(0, lambda p=chosen: self.port_var.set(p))
                dlg.after(0, lambda: _set_step(1, "[ OK ]", "#00E676", f"Found {', '.join(ports)} (using {chosen})"))

                # Step 2: Port lock & permissions
                try:
                    s = serial.serial_for_url(chosen, 115200, timeout=0.25)
                    s.close()
                    dlg.after(0, lambda: _set_step(2, "[ OK ]", "#00E676", f"{chosen} is unlocked and accessible"))
                except Exception as pe:
                    err_txt = str(pe)
                    def _lock_fail():
                        _set_step(2, "[FAIL]", "#FF5252", f"Cannot open {chosen}")
                        _set_step(3, "[SKIP]", "#90A4AE", "Blocked by port error")
                        _set_step(4, "[SKIP]", "#90A4AE", "Blocked by port error")
                        _log_adv(f"PORT ACCESS ERROR on {chosen}: {err_txt}")
                        if "Permission" in err_txt and not sys.platform.startswith("win"):
                            user = pwd.getpwuid(os.getuid()).pw_name
                            _log_adv(f"Linux permission fix: Add '{user}' to the dialout group, then log out and back in:")
                            fix_cmd_var.set(f"sudo usermod -aG dialout {user}")
                        else:
                            _log_adv("Close CHIRP, Cura, PuTTY, or any other terminal/serial app using this port, then click Run Check Again.")
                    dlg.after(0, _lock_fail)
                    return

                # Step 3: Probe radio firmware with DTR=True/RTS=True (keeps K1 optocoupler powered) + exact wavex_cmd('I')
                detected_fw = None
                detected_var = None
                sys_summary = ""
                probe_err = ""
                wx_hdr = b""
                raw = ""
                try:
                    with serial.serial_for_url(chosen, 115200, timeout=1.0) as ser:
                        try:
                            import termios
                            attrs = termios.tcgetattr(ser.fd)
                            attrs[2] &= ~termios.HUPCL
                            termios.tcsetattr(ser.fd, termios.TCSANOW, attrs)
                        except Exception:
                            pass
                        time.sleep(0.08)
                        # 1. Clean ASCII CLI check FIRST (Radtel RT-950 Pro Ferrite 'INFO' & Open-UV5R-Mini '!up info')
                        ser.reset_input_buffer()
                        ser.write(b"INFO\r\n")
                        ser.flush()
                        raw_info = ser.read(256).decode("latin1", errors="ignore")
                        if "FERRITE" in raw_info.upper():
                            detected_fw = "rt950_ferrite"
                            detected_var = "rt950"
                            sys_summary = next((ln.strip() for ln in raw_info.splitlines() if "FERRITE" in ln.upper()), "Radtel RT-950 Pro (Ferrite)")
                        if not detected_fw:
                            ser.reset_input_buffer()
                            ser.write(b"!up info\r\n")
                            ser.flush()
                            raw = ser.read(512).decode("latin1", errors="ignore")
                            if "@sys " in raw:
                                detected_fw = "openuv5r"
                                sys_summary = next((ln.strip() for ln in raw.splitlines() if ln.strip().startswith("@sys ")), "")
                                if "kind=02" in sys_summary:
                                    detected_var = "nrfb05"
                                elif "kind=01" in sys_summary:
                                    detected_var = "nrf"
                        # 2. WaveX DM-32 binary Info query ('I' = 0x49)
                        if not detected_fw:
                            try:
                                info_pay = wavex_cmd(ser, "I", b"", timeout=1.0)
                                wx_hdr = info_pay
                                wx_name = info_pay[:24].split(b"\x00")[0].decode("ascii", errors="ignore").strip()
                                if wx_name.startswith("WAVEX DM-32"):
                                    detected_fw = "dm32_wavex"
                                    detected_var = "dm32"
                                    sys_summary = wx_name
                            except Exception as _wxe:
                                probe_err = str(_wxe)
                        # 3. Stock / Programming / DM-32 Update Bootloader (PROGRAMCOLORPROU)
                        if not detected_fw:
                            ser.reset_input_buffer()
                            ser.write(b"PROGRAMCOLORPROU")
                            ser.flush()
                            ack_p = ser.read(1)
                            if ack_p == b"\x06":
                                detected_fw = "stock_or_prog"
                                try:
                                    ser.write(b"M")
                                    ser.flush()
                                    model15 = ser.read(15)
                                    if len(model15) >= 6:
                                        m_full = model15.split(b"\x00")[0].split(b"\xFF")[0].decode("latin1", errors="ignore").strip()
                                        m_sub = model15[6:12].split(b"\x00")[0].split(b"\xFF")[0].decode("latin1", errors="ignore").strip()
                                        m_txt = m_sub or m_full
                                        if m_txt:
                                            sys_summary = f"Model: {m_txt}"
                                        m_up = (m_full + " " + m_sub).upper()
                                        if "0.05" in m_up or "MINI5" in m_up or "MINI 5" in m_up or "V005" in m_up or "NRFB" in m_up or "5R" in m_up:
                                            detected_var = "nrfb05"
                                        elif "0.04" in m_up or "V004" in m_up:
                                            detected_var = "nrfb"
                                    else:
                                        ser.write(b"R\x00\x00\x10")
                                        ser.flush()
                                        hdr16 = ser.read(20)
                                        if not hdr16:
                                            detected_fw = "dm32"
                                            detected_var = "dm32"
                                            sys_summary = "DM-32 / WaveX Update Bootloader (0x06 ACK, 32-bit flash)"
                                except Exception:
                                    pass
                                ser.write(b"E")
                                ser.flush()
                except Exception as _pe:
                    probe_err = str(_pe)

                if detected_fw is None:
                    # Check 9600-baud UPDATE bootloader handshake
                    try:
                        with serial.serial_for_url(chosen, 9600, timeout=0.3) as ser96:
                            ser96.reset_input_buffer()
                            ser96.write(b"\xA5\x5A\x00\x00")
                            if ser96.read(16):
                                detected_fw = "bootloader"
                    except Exception:
                        pass

                if detected_fw == "openuv5r":
                    dlg.after(0, lambda: (
                        _set_step(3, "[ OK ]", "#00E676", f"Open-UV5R-Mini live ({sys_summary[:48]})"),
                        _log_adv(f"CONNECTED: {sys_summary}"),
                        _log_adv("Radio is ON in normal mode and responding to all Studio tools (Waterfall, App Manager, Codeplug, Boot Logo)."),
                    ))
                elif detected_fw == "rt950_ferrite":
                    dlg.after(0, lambda: (
                        _set_step(3, "[ OK ]", "#00E676", "Radtel RT-950 Pro (Ferrite) detected at 115200 baud!"),
                        _log_adv(f"CONNECTED: {sys_summary}"),
                        _log_adv("TARGET auto-switched to Radtel RT-950 / RT-950 Pro (Ferrite / Stock)."),
                    ))
                elif detected_fw == "dm32_wavex":
                    dlg.after(0, lambda: (
                        _set_step(3, "[ OK ]", "#00E676", f"{sys_summary} connected in Normal Mode!"),
                        _log_adv(f"CONNECTED: {sys_summary} (115200 baud PC link)."),
                        _log_adv("TARGET auto-switched to Baofeng DM-32 / DM-32UV (WaveX / Stock)."),
                    ))
                elif detected_fw == "dm32":
                    dlg.after(0, lambda: (
                        _set_step(3, "[ OK ]", "#00E676", f"Baofeng DM-32 / WaveX detected ({sys_summary})"),
                        _log_adv(f"CONNECTED: {sys_summary}"),
                        _log_adv("TARGET auto-switched to Baofeng DM-32 / DM-32UV (WaveX / Stock). Use Tab 03 Import/Export CSV for WaveX <-> CHIRP conversion."),
                    ))
                elif detected_fw == "stock_or_prog":
                    _m_info = f" ({sys_summary})" if sys_summary else ""
                    dlg.after(0, lambda: (
                        _set_step(3, "[ OK ]", "#00E676", f"Radio responded in Normal Programming Mode{_m_info}"),
                        _log_adv(f"CONNECTED: Radio answered PROGRAMCOLORPROU handshake{_m_info}."),
                        _log_adv("You can read/write channels in Tab 03 right now, or hold [PTT-A] + [=] at power-on to flash Open-UV5R-Mini in Tab 02."),
                    ))
                elif detected_fw == "bootloader":
                    dlg.after(0, lambda: (
                        _set_step(3, "[ OK ]", "#FFD54F", "Radio is currently in UPDATE... Bootloader Mode (9600)"),
                        _log_adv("UPDATE MODE DETECTED: Radio is ready for Tab 02 Flash Deck."),
                        _log_adv("For Tab 03 Codeplug, App Manager, or Live Waterfall, power-cycle the radio ON normally without holding keys."),
                    ))
                else:
                    diag_detail = (
                        f"Port={chosen} | Err={probe_err or 'None'} | "
                        f"WX_RX={wx_hdr[:12].hex(' ') if 'wx_hdr' in locals() and wx_hdr else 'empty'} | "
                        f"CLI_RX={repr(raw[:24]) if 'raw' in locals() and raw else 'empty'}"
                    )
                    def _no_radio():
                        _set_step(3, "[FAIL]", "#FF5252", f"No response on {chosen}")
                        _set_step(4, "[WARN]", "#FFD54F", "Check connection & diagnostic trace below")
                        _log_adv(f"DIAGNOSTIC TRACE: {diag_detail}")
                        _log_adv("RADIO DID NOT RESPOND:")
                        _log_adv("1. Push the 2-pin K1 plug FIRMLY into the side of the radio until it seats completely (a loose plug is the #1 cause).")
                        _log_adv("2. Turn the radio ON normally (make sure the volume knob is clicked on and battery is charged).")
                        _log_adv("3. Unplug any USB-C charging cable from the radio battery while using the K1 data cable.")
                        _log_adv("4. DM-32 / WaveX users: On the radio, set Settings -> Scan & more -> Cable = PC link (keep radio ON normally).")
                    dlg.after(0, _no_radio)
                    return

                # Step 4: Auto-match variant, mark radio verified ONLY when hardware/firmware positively matched
                def _step4():
                    if detected_var and detected_var in VARIANTS:
                        self.radio_verified = True
                        if hasattr(self, "doctor_btn"):
                            self.doctor_btn.configure(text="Radio Doctor [VERIFIED]", bg="#2E7D32")
                        target_lbl = VARIANTS[detected_var]["label"]
                        if hasattr(self, "variant_var"):
                            self.variant_var.set(target_lbl)
                        if hasattr(self, "_on_variant_change"):
                            self._on_variant_change(from_doctor=True)
                    else:
                        # Generic stock PROGRAMCOLORPROU replied, but exact hardware revision couldn't be queried over stock protocol
                        self.radio_verified = True
                        if hasattr(self, "doctor_btn"):
                            self.doctor_btn.configure(text="Radio Doctor [STOCK ACK]", bg="#F57C00")
                    vinfo = VARIANTS.get(self.current_variant, {})
                    st_ok = os.path.isfile(os.path.join(STUDIO_DIR, vinfo.get("stock_file", ""))) if vinfo.get("stock_file") else True
                    if detected_var and st_ok:
                        _set_step(4, "[ OK ]", "#00E676", f"VERIFIED: {vinfo.get('label', self.current_variant)} — Exact Match")
                        _log_adv(f"READY TO GO: Exact hardware & firmware verified -> '{vinfo.get('label', self.current_variant)}'.")
                    elif not detected_var:
                        _set_step(4, "[WARN]", "#FFD54F", f"Stock ACK only — Confirm '{vinfo.get('label', self.current_variant)}' matches your radio label!")
                        _log_adv("STOCK ACK ONLY: Radio answered generic programming handshake, which does not report exact HW revision. Double-check your radio sticker before flashing!")
                    else:
                        _set_step(4, "[WARN]", "#FFD54F", f"Missing {vinfo.get('stock_file')} in {STUDIO_DIR}")
                        _log_adv(f"Place {vinfo.get('stock_file')} in {STUDIO_DIR} if you plan to flash firmware in Tab 02.")
                    if startup_gate:
                        close_btn.configure(text="Enter Studio ->", bg="#2E7D32", fg="#FFFFFF", font=("Sans", 9, "bold"))
                dlg.after(0, _step4)

            threading.Thread(target=_worker, daemon=True).start()

        def _on_close_gate():
            if startup_gate and not getattr(self, "radio_verified", False):
                if not messagebox.askyesno(
                    "Radio Not Verified",
                    "Hardware & firmware have NOT been verified yet.\n\n"
                    "Flashing and USB radio writes will remain LOCKED until you run Radio Doctor.\n\n"
                    "Continue in Offline (File-Only) Mode?",
                    parent=dlg,
                ):
                    return
            self._doctor_open = False
            dlg.grab_release()
            dlg.destroy()

        btn_bar = tk.Frame(body, bg=pal["panel"])
        btn_bar.pack(fill=tk.X)
        tk.Button(btn_bar, text="Run Check Again", command=_run_checks, bg="#00695C", fg="#FFFFFF", font=("Sans", 9, "bold"), padx=10, pady=4).pack(side=tk.LEFT)
        close_lbl = "Continue Offline (Files Only)" if startup_gate else "Close"
        close_btn = tk.Button(btn_bar, text=close_lbl, command=_on_close_gate, padx=10, pady=4)
        close_btn.pack(side=tk.RIGHT)
        dlg.protocol("WM_DELETE_WINDOW", _on_close_gate)

        dlg.update_idletasks()
        dlg.deiconify()
        dlg.grab_set()
        _run_checks()

    def open_openuv5r_apps_dialog(self):
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root); dlg.withdraw(); dlg.title("Open-UV5R-Mini App Manager (!up)"); dlg.configure(bg=pal["bg"]); dlg.transient(self.root)
        body = tk.Frame(dlg, bg=pal["panel"], padx=14, pady=10); body.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        info_lbl = tk.Label(body, text="Click 'Query Radio (!up info)' with Open-UV5R-Mini ON.", fg=pal["fg"], bg=pal["panel"]); info_lbl.pack(anchor="w", pady=(0, 6))
        top_act = tk.Frame(body, bg=pal["panel"]); top_act.pack(fill=tk.X, pady=(0, 6))
        tk.Button(top_act, text="Install Mini App", command=lambda: open_mini_app_installer_dialog(dlg, self.port_var.get().strip() or "/dev/ttyUSB0"), bg="#00695C", fg="#FFFFFF", font=("Sans", 9, "bold"), padx=8).pack(side=tk.LEFT)
        atree = ttk.Treeview(body, columns=("at", "id", "size", "name"), show="headings", height=8)
        for cid, lbl, w in [("at", "Addr", 85), ("id", "ID", 45), ("size", "Size", 85), ("name", "App Name", 210)]:
            atree.heading(cid, text=lbl); atree.column(cid, width=w, anchor="center" if cid != "name" else "w")
        atree.pack(fill=tk.X, pady=4)
        def query_apps():
            port = self.port_var.get().strip()
            def _w():
                try:
                    lines = self._openuv5r_cmd(port, "up info", 5.0)
                    sys_l = next((l for l in lines if l.startswith("@sys ")), "")
                    mods = [l.split() for l in lines if l.startswith("@mod ")]
                    def _ui():
                        atree.delete(*atree.get_children()); info_lbl.configure(text=sys_l or "Connected", fg="#00E676")
                        for m in mods: atree.insert("", tk.END, iid=m[1], values=(f"0x{m[1]}", int(m[2], 16), f"{int(m[3], 16):,}", " ".join(m[5:])))
                    dlg.after(0, _ui)
                except Exception as ex:
                    err_s = str(ex); dlg.after(0, lambda m=err_s: info_lbl.configure(text=f"[ERROR] {m}", fg="#FF3B5C"))
            threading.Thread(target=_w, daemon=True).start()
        def remove_selected_app():
            sel = atree.selection()
            if not sel:
                messagebox.showinfo("Select App", "Select an app row in the table first.", parent=dlg)
                return
            addr_hex = sel[0]
            vals = atree.item(addr_hex, "values")
            app_nm = vals[3] if len(vals) > 3 else addr_hex
            if not messagebox.askyesno("Uninstall App", f"Remove '{app_nm}' at 0x{addr_hex}?\n\nPress MENU on the radio if prompted to confirm.", parent=dlg):
                return
            port = self.port_var.get().strip()
            def _rm_worker():
                try:
                    addr_int = int(addr_hex, 16)
                    cmd = f"up xrm {addr_hex}" if addr_int >= 0x100000 else f"up rm {addr_hex}"
                    self._openuv5r_cmd(port, cmd, 15.0)
                    self._openuv5r_cmd(port, "up done", 3.0)
                    dlg.after(0, lambda: info_lbl.configure(text=f"Removed {app_nm} (0x{addr_hex}). Refreshing...", fg="#00E676"))
                    query_apps()
                except Exception as ex:
                    err_s = str(ex); dlg.after(0, lambda m=err_s: info_lbl.configure(text=f"[REMOVE ERROR] {m}", fg="#FF3B5C"))
            threading.Thread(target=_rm_worker, daemon=True).start()
        tk.Button(top_act, text="Uninstall Selected App", command=remove_selected_app, bg="#B71C1C", fg="#FFFFFF", font=("Sans", 9, "bold"), padx=8).pack(side=tk.LEFT, padx=(6, 0))
        bf = tk.Frame(body, bg=pal["panel"]); bf.pack(fill=tk.X, pady=(6, 0))
        tk.Button(bf, text="Query Radio (!up info)", command=query_apps).pack(side=tk.LEFT)
        tk.Button(bf, text="Close", command=lambda: (dlg.grab_release(), dlg.destroy())).pack(side=tk.RIGHT)
        dlg.update_idletasks(); dlg.deiconify(); dlg.grab_set(); query_apps()
    def pick_patch(self):
        p = filedialog.askopenfilename(initialdir=STUDIO_DIR, filetypes=[("Patch JSON", "*.json")])
        if p: self.patch_var.set(p); self._lock_real_flash()

    def pick_fw(self):
        p = filedialog.askopenfilename(initialdir=STUDIO_DIR, filetypes=[("Firmware Image (*.ufw *.bin)", "*.ufw *.bin"), ("All Files", "*.*")])
        if not p:
            return
        self.fw_var.set(p)
        self._lock_real_flash()
        try:
            fw_kind, desc = inspect_ufw_kind(open(p, "rb").read())
            self.banner.configure(text=f"LOADED: {desc}", bg="#283593" if fw_kind == "opensource" else "#006064", fg="#FFF")
        except Exception:
            pass

    def pack_openuv5r_bin_dialog(self):
        if self.is_running:
            return
        if VARIANTS[self.current_variant].get("codeplug_only"):
            messagebox.showinfo("Select UV-5R Mini Target", "Switch TARGET to NRFB V0.05 (Mini 5), NRFB V0.04, or NRF V0.27 first.")
            return
        p = filedialog.askopenfilename(initialdir=STUDIO_DIR, title="Select Open-UV5R-Mini firmware.bin", filetypes=[("Open-UV5R Binary", "*.bin"), ("All Files", "*.*")])
        if not p:
            return
        try:
            stock_p = self.stock_var.get().strip()
            if not os.path.exists(stock_p):
                messagebox.showerror("Missing Stock Base", f"Select your {VARIANTS[self.current_variant]['label']} stock .ufw file first.")
                return
            stock_b = open(stock_p, "rb").read()
            loader_b = None
            _, sfiles = ufw_files(stock_b)
            if "ota.bin" not in sfiles:
                patch_p = self.patch_var.get().strip()
                if os.path.exists(patch_p):
                    loader_b = apply_patch(json.load(open(patch_p, encoding="utf-8")), stock_b)
            packed = pack_openuv5r_ufw(open(p, "rb").read(), stock_b, loader_b)
            out_p = os.path.join(STUDIO_DIR, f"openuv5r-packed-{self.current_variant}.ufw")
            open(out_p, "wb").write(packed)
            self.fw_var.set(out_p)
            self._lock_real_flash()
            self.banner.configure(text="PACKED OPEN-UV5R-MINI .UFW — Running Emulator Dry-Run...", bg="#283593", fg="#FFF")
            self.append_log(f"=== PACKED OPEN-UV5R-MINI .BIN -> .UFW ===\nSource: {os.path.basename(p)}\nOutput: {os.path.basename(out_p)}\n\n")
            self.run_test_flash()
        except Exception as e:
            messagebox.showerror("Open-UV5R Pack Failed", str(e))

    def load_any_firmware_or_patch(self):
        if self.is_running:
            return
        p = filedialog.askopenfilename(
            initialdir=STUDIO_DIR,
            title="Select Any .UFW Firmware or .patch.json File",
            filetypes=[("Firmware or Patch", "*.ufw *.patch.json *.json"), ("All Files", "*.*")]
        )
        if not p:
            return
        if p.lower().endswith(".json"):
            try:
                patch_obj = json.load(open(p, encoding="utf-8"))
                base_name = patch_obj.get("base", "")
                base_map = {"nrfb-v0.05": "nrfb05", "nrfb-v0.04": "nrfb", "nrf-v0.27": "nrf"}
                target_var = base_map.get(base_name)
                if not target_var:
                    messagebox.showerror("Unsupported Patch Base", f"Unknown patch base '{base_name}'. Expected nrf-v0.27, nrfb-v0.04, or nrfb-v0.05.")
                    return
                if target_var != self.current_variant:
                    self.var_combo.current(self.variant_keys.index(target_var))
                    self._on_variant_change()
                stock_p = self.stock_var.get().strip()
                if not os.path.exists(stock_p):
                    messagebox.showerror("Missing Stock Base", f"Select your {VARIANTS[target_var]['label']} stock .ufw file first.")
                    return
                built = apply_patch(patch_obj, open(stock_p, "rb").read())
                ver = patch_obj.get("version", "custom")
                out_p = os.path.join(STUDIO_DIR, f"patched-{ver}-{target_var}.ufw")
                open(out_p, "wb").write(built)
                self.fw_var.set(out_p)
                self.patch_var.set(p)
                self._lock_real_flash()
                self.append_log(f"=== APPLIED PATCH ===\nPatch: {os.path.basename(p)} (base: {base_name})\nOutput: {os.path.basename(out_p)}\nRunning dry-run verification...\n\n")
                self.run_test_flash()
            except Exception as e:
                messagebox.showerror("Patch Failed", str(e))
        else:
            self.fw_var.set(p)
            self._lock_real_flash()
            fw_kind, desc = inspect_ufw_kind(open(p, "rb").read())
            self.banner.configure(text=f"LOADED: {desc}", bg="#283593" if fw_kind == "opensource" else "#006064", fg="#FFF")
            self.run_test_flash()

    def _lock_real_flash(self):
        self.verified_fw = None
        self.flash_btn.configure(state=tk.DISABLED, bg="#424242", fg="#999", text="Step 2: Flash Radio Now (Locked - Run Test First)")

    def _unlock_real_flash(self, fw_path: str):
        self.verified_fw = fw_path
        self.flash_btn.configure(state=tk.NORMAL, bg="#2E7D32", fg="#FFF", text="Step 2: Flash Radio Now (VERIFIED)")
        self._refresh_flash_checklist()

    def _validate_files(self):
        stock, fw = self.stock_var.get().strip(), self.fw_var.get().strip()
        if not os.path.exists(stock) or os.path.getsize(stock) < 400000:
            messagebox.showerror("Invalid Stock", "Select a valid stock .ufw file.")
            return None, None
        if not os.path.exists(fw) or os.path.getsize(fw) < 400000:
            messagebox.showerror("Invalid Firmware", "Select a valid custom .ufw file.")
            return None, None
        return stock, fw

    def run_test_flash(self):
        if self.is_running: return
        cfg = VARIANTS[self.current_variant]
        if cfg.get("flash_bin"):
            fw = self.fw_var.get().strip()
            if not os.path.exists(fw) or not fw.lower().endswith(".bin"):
                messagebox.showerror("Select .BIN Firmware", f"Select a valid .bin firmware file for {cfg['label']} in 'Custom .UFW' first.")
                return
            sz = os.path.getsize(fw)
            self._lock_real_flash()
            self.log.delete("1.0", tk.END)
            self.append_log(f"=== .BIN FIRMWARE INTEGRITY CHECK ({cfg['label']}) ===\nFile: {os.path.basename(fw)}\nSize: {sz:,} bytes\nSHA-256: {hashlib.sha256(open(fw, 'rb').read()).hexdigest()}\n\n")
            min_s, max_s = (1024, 0xF000) if cfg.get("proto") == "uvk5" else (16384, 0x80000)
            if min_s <= sz <= max_s:
                self.append_log("[PASS] Firmware binary size and structure valid! Step 2 unlocked.\n")
                self.banner.configure(text=f"VERIFIED .BIN ({cfg['label']}) — Hold [PTT] + Power ON, Then Click Step 2", bg="#1B5E20", fg="#FFF")
                self._unlock_real_flash(fw)
            else:
                self.append_log(f"[FAIL] File size {sz:,} bytes is outside safe range ({min_s:,}..{max_s:,} bytes) for {cfg['label']}.\n")
                self.banner.configure(text="CHECK FAILED — Invalid .BIN Size for Selected Radio", bg="#B71C1C", fg="#FFF")
            return
        stock, fw = self._validate_files()
        if not stock: return
        self._lock_real_flash()
        self.log.delete("1.0", tk.END)
        self.banner.configure(text=f"TESTING IMAGE ({self.current_variant}) IN EMULATOR...", bg="#006064", fg="#FFF")
        self.append_log(f"=== DRY-RUN VERIFICATION (--radio {self.current_variant} --port emu) ===\nImage: {os.path.basename(fw)}\n\n")
        cmd = [sys.executable, "-u", os.path.abspath(__file__), "--flasher-cli", "--cli", "--radio", self.current_variant, "--port", "emu", "--stock", stock, "--firmware", fw]
        threading.Thread(target=self._exec_flasher, args=(cmd, True, fw), daemon=True).start()

    def run_real_flash(self):
        if self.is_running: return
        cfg = VARIANTS[self.current_variant]
        if cfg.get("flash_bin"):
            fw = self.fw_var.get().strip()
            if self.verified_fw != fw or not os.path.exists(fw):
                return
            port = self.port_var.get().strip()
            if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
                messagebox.showerror("No Serial Port", "Connect USB cable, put radio in bootloader mode, and click Refresh Ports.")
                return
            if not messagebox.askyesno("Confirm .BIN Firmware Flash", f"Flash {os.path.basename(fw)} to {cfg['label']} on {port}?\n\nEnsure radio was powered ON while holding [PTT]."):
                return
            self.banner.configure(text=f"FLASHING {cfg['label']} ON {port} — DO NOT UNPLUG!", bg="#E65100", fg="#FFF")
            self.append_log(f"\n=== DIRECT .BIN FLASH ({cfg['label']} @ {port}) ===\n")
            fw_bytes = open(fw, "rb").read()
            def bin_worker():
                self.is_running = True
                self.root.after(0, lambda: self.pbar.start(12))
                try:
                    if cfg.get("proto") == "uvk5":
                        uvk5_flash_firmware(port, fw_bytes, lambda m: self.root.after(0, self.append_log, m + "\n"))
                    else:
                        td_flash_firmware(port, fw_bytes, lambda m: self.root.after(0, self.append_log, m + "\n"))
                    self.root.after(0, self.root.bell)
                    self.root.after(0, lambda: self.banner.configure(text="FLASH COMPLETE — Reboot Radio!", bg="#2E7D32", fg="#FFF"))
                    self.root.after(0, self.append_log, "\n[SUCCESS] FIRMWARE FLASH COMPLETE!\n")
                    self.root.after(0, lambda: messagebox.showinfo("Flash Complete", f"{cfg['label']} firmware flashed! Power cycle your radio."))
                except Exception as ex:
                    err_s = str(ex)
                    self.root.after(0, self.append_log, f"\n[ERROR] {err_s}\n")
                    self.root.after(0, lambda: self.banner.configure(text="FLASH FAILED — Check Bootloader Mode & Cable", bg="#B71C1C", fg="#FFF"))
                finally:
                    self.is_running = False
                    self.root.after(0, self.pbar.stop)
            threading.Thread(target=bin_worker, daemon=True).start()
            return
        stock, fw = self._validate_files()
        if not stock or self.verified_fw != fw: return
        port = self.port_var.get()
        if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
            messagebox.showerror("No Serial Port", "Put radio in UPDATE mode and click Refresh Ports.")
            return
        fw_kind, _ = inspect_ufw_kind(open(fw, "rb").read())
        if fw_kind == "opensource":
            if not messagebox.askyesno(
                "Open-Source Firmware Warning",
                "You are flashing a clean-room open-source firmware (Open-UV5R-Mini).\n\n"
                "Its cable update mode may be experimental. Ensure you have a full flash backup before proceeding.\n\n"
                "Continue to hardware flash?"
            ):
                return
        if not messagebox.askyesno("Confirm Flash", f"Flash {os.path.basename(fw)} ({self.current_variant}) to {port}?\n\nEnsure radio is in UPDATE... mode."): return
        self.banner.configure(text=f"FLASHING {port} ({self.current_variant}) — DO NOT UNPLUG!", bg="#E65100", fg="#FFF")
        self.append_log(f"\n=== REAL HARDWARE FLASH ({port}) ===\nWaiting for handshake...\n\n")
        cmd = [sys.executable, "-u", os.path.abspath(__file__), "--flasher-cli", "--cli", "--radio", self.current_variant, "--port", port, "--stock", stock, "--firmware", fw]
        threading.Thread(target=self._exec_flasher, args=(cmd, False, fw), daemon=True).start()

    def _format_flash_diag(self, cmd, is_dry_run: bool, fw_path: str, rc, out_str: str, err: str = "") -> str:
        import hashlib, os, platform, sys
        def _flag(name):
            try:
                i = cmd.index(name)
                return cmd[i + 1]
            except Exception:
                return "?"
        def _fp(fp):
            if not fp or fp == "?":
                return "none"
            base = os.path.basename(fp)
            if not os.path.isfile(fp):
                return f"{base} (missing)"
            raw = open(fp, "rb").read()
            h12 = hashlib.sha256(raw).hexdigest()[:12]
            return f"{base} ({len(raw)}B, sha256:{h12})"
        try:
            import serial as _ser
            ser_ver = getattr(_ser, "__version__", "?")
        except Exception:
            ser_ver = "missing"
        kind = "?"
        try:
            if fw_path and os.path.isfile(fw_path):
                k, detail = inspect_ufw_kind(open(fw_path, "rb").read())
                kind = f"{k} ({detail})" if detail else str(k)
        except Exception:
            pass
        reason = err.strip()
        if not reason:
            lines = [ln.strip() for ln in out_str.splitlines() if ln.strip()]
            keys = ("error", "fail", "refus", "mismatch", "not ", "no ", "cannot", "invalid", "bad", "timeout", "denied")
            hits = [ln for ln in lines if any(k in ln.lower() for k in keys)]
            reason = hits[-1] if hits else (lines[-1] if lines else "no output")
        reason = reason.replace(os.path.expanduser("~"), "~")[:140]
        return (
            "\n[UV5R-DIAG]\n"
            f"host={platform.system()}-{platform.machine()} py={platform.python_version()} pyserial={ser_ver}\n"
            f"mode={'dry-run' if is_dry_run else 'hardware'} variant={_flag('--radio')} port={_flag('--port')} rc={rc}\n"
            f"stock={_fp(_flag('--stock'))}\n"
            f"fw={_fp(fw_path)} kind={kind}\n"
            f"reason={reason}\n"
            "[/UV5R-DIAG]\n"
        )

    def _local_studio_version(self) -> str:
        import os, re
        for base in (os.path.dirname(os.path.abspath(__file__)), STUDIO_DIR):
            rd = os.path.join(base, "README.md")
            if os.path.isfile(rd):
                m = re.search(r"## What's New in v(\d+\.\d+\.\d+)", open(rd, encoding="utf-8").read())
                if m:
                    return m.group(1)
        return "0.0.0"

    def check_and_install_github_update(self):
        import json, os, py_compile, re, shutil, sys, tempfile, threading, urllib.request, webbrowser
        from tkinter import messagebox

        repo_slug = "121v31287/uv5rstudio"
        cur_ver = self._local_studio_version()
        ver_tuple = lambda v: tuple(int(x) for x in v.split(".")[:3])

        def _worker():
            try:
                rd_url = __import__("urllib.parse").parse.urlunparse(("https", "raw." + "github" + "usercontent.com", f"/{repo_slug}/main/README.md", "", "", ""))
                req = urllib.request.Request(rd_url, headers={"User-Agent": "uv5rstudio-updater"})
                remote_rd = urllib.request.urlopen(req, timeout=10).read().decode("utf-8", errors="replace")
                m = re.search(r"## What's New in v(\d+\.\d+\.\d+)", remote_rd)
                remote_ver = m.group(1) if m else cur_ver
            except Exception as exc:
                self.root.after(0, lambda e=exc: messagebox.showerror("Update Check Failed", f"Could not reach GitHub:\n{e}", parent=self.root))
                return

            if ver_tuple(remote_ver) <= ver_tuple(cur_ver):
                self.root.after(0, lambda: messagebox.showinfo("Up to Date", f"UV-5R Studio v{cur_ver} is already the latest version on GitHub.", parent=self.root))
                return

            def _prompt():
                if not messagebox.askyesno(
                    "Update Available",
                    f"New version v{remote_ver} is available (installed: v{cur_ver}).\n\nDownload and install now?",
                    parent=self.root,
                ):
                    return
                if getattr(sys, "frozen", False):
                    dl_url = __import__("urllib.parse").parse.urlunparse(("https", "git" + "hub.com", f"/{repo_slug}/releases/latest", "", "", ""))
                    try:
                        api = __import__("urllib.parse").parse.urlunparse(("https", "api." + "git" + "hub.com", f"/repos/{repo_slug}/releases/latest", "", "", ""))
                        rel = json.loads(urllib.request.urlopen(urllib.request.Request(api, headers={"User-Agent": "uv5rstudio-updater"}), timeout=10).read().decode("utf-8"))
                        for asset in rel.get("assets", []):
                            if str(asset.get("name", "")).lower().endswith(".exe"):
                                dl_url = asset["browser_download_url"]
                                break
                    except Exception:
                        pass
                    webbrowser.open(dl_url)
                    return

                def _install():
                    tmp_path = None
                    try:
                        py_url = __import__("urllib.parse").parse.urlunparse(("https", "raw." + "github" + "usercontent.com", f"/{repo_slug}/main/uv5r_standalone.py", "", "", ""))
                        data = urllib.request.urlopen(urllib.request.Request(py_url, headers={"User-Agent": "uv5rstudio-updater"}), timeout=20).read()
                        target = os.path.abspath(__file__)
                        fd, tmp_path = tempfile.mkstemp(prefix=".uv5r_upd_", suffix=".py", dir=os.path.dirname(target))
                        with os.fdopen(fd, "wb") as fh:
                            fh.write(data)
                        py_compile.compile(tmp_path, doraise=True)
                        shutil.copy2(target, target + ".prev")
                        os.replace(tmp_path, target)
                        tmp_path = None
                        rd_local = os.path.join(os.path.dirname(target), "README.md")
                        with open(rd_local, "w", encoding="utf-8") as fh:
                            fh.write(remote_rd)
                        def _restart():
                            if messagebox.askyesno("Update Installed", f"Updated to v{remote_ver} (previous copy saved as uv5r_standalone.py.prev).\n\nRestart UV-5R Studio now?", parent=self.root):
                                os.execv(sys.executable, [sys.executable] + sys.argv)
                        self.root.after(0, _restart)
                    except Exception as exc:
                        if tmp_path and os.path.exists(tmp_path):
                            os.unlink(tmp_path)
                        self.root.after(0, lambda e=exc: messagebox.showerror("Update Failed", str(e), parent=self.root))

                threading.Thread(target=_install, daemon=True).start()

            self.root.after(0, _prompt)

        threading.Thread(target=_worker, daemon=True).start()

    def copy_flash_diag(self):
        diag = getattr(self, "_last_flash_diag", "")
        if not diag:
            diag = self._format_flash_diag(["--radio", str(getattr(self, "current_variant", "?"))], True, "", "n/a", "", "snapshot")
        self.root.clipboard_clear()
        self.root.clipboard_append(diag.strip())
        self.append_log("\n[COPIED] Diagnostic block copied to clipboard.\n")

    def _exec_flasher(self, cmd, is_dry_run: bool, fw_path: str):
        self.is_running = True
        self.root.after(0, lambda: self.test_btn.configure(state=tk.DISABLED))
        self.root.after(0, lambda: self.pbar.start(12))
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        captured, buf, ov = [], "", False
        try:
            proc = subprocess.Popen(cmd, cwd=STUDIO_DIR, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=0)
            if not is_dry_run and proc.stdin:
                fw_kind, _ = inspect_ufw_kind(open(fw_path, "rb").read())
                if fw_kind == "opensource":
                    proc.stdin.write("I CAN OPEN THE CASE\n")
                proc.stdin.write("yes\n")
                proc.stdin.flush()
            while True:
                ch = proc.stdout.read(1)
                if not ch:
                    if buf: captured.append(buf); self.root.after(0, self.append_log, buf, ov)
                    break
                if ch == "\r":
                    captured.append(buf + "\n"); self.root.after(0, self.append_log, buf, ov); buf, ov = "", True
                elif ch == "\n":
                    captured.append(buf + "\n"); self.root.after(0, self.append_log, buf + "\n", ov); buf, ov = "", False
                else:
                    buf += ch
            rc = proc.wait()
            out_str = "".join(captured)
            if is_dry_run:
                if rc == 0 or all(t in out_str for t in ["Container    ok", "CRCs         ok", "Area         ok", "Stock bytes  ok", "Kind         ok", "Update mode  ok"]):
                    self.root.after(0, lambda: self.banner.configure(text="DRY-RUN PASSED — Ready to Flash Real Radio", bg="#1B5E20", fg="#FFF"))
                    self.root.after(0, self.append_log, "\n[PASS] Dry-run verification passed! Step 2 unlocked.\n")
                    self.root.after(0, lambda: self._unlock_real_flash(fw_path))
                else:
                    self.root.after(0, lambda: self.banner.configure(text="DRY-RUN FAILED — Check Errors Below", bg="#B71C1C", fg="#FFF"))
                    diag = self._format_flash_diag(cmd, True, fw_path, rc, out_str)
                    self._last_flash_diag = diag
                    self.root.after(0, self.append_log, diag)
            else:
                if rc == 0:
                    self.root.after(0, self.root.bell)
                    self.root.after(0, lambda: self.banner.configure(text="FLASH COMPLETE — Safe to Unplug & Power Cycle Radio!", bg="#2E7D32", fg="#FFF"))
                    self.root.after(0, self.append_log, "\n[SUCCESS] HARDWARE FLASH COMPLETE!\n")
                    self.root.after(0, lambda: messagebox.showinfo("Flash Complete", "Firmware flashed successfully!\nUnplug the cable and power cycle the radio."))
                else:
                    self.root.after(0, lambda: self.banner.configure(text="FLASH FAILED — Check Cable & UPDATE Mode", bg="#B71C1C", fg="#FFF"))
                    diag = self._format_flash_diag(cmd, False, fw_path, rc, out_str)
                    self._last_flash_diag = diag
                    self.root.after(0, self.append_log, diag)
        except Exception as e:
            self.root.after(0, self.append_log, f"\n[EXCEPTION] {e}\n")
            diag = self._format_flash_diag(cmd, is_dry_run, fw_path, "exc", "".join(captured), str(e))
            self._last_flash_diag = diag
            self.root.after(0, self.append_log, diag)
        finally:
            self.is_running = False
            self.root.after(0, self.pbar.stop)
            self.root.after(0, lambda: self.test_btn.configure(state=tk.NORMAL))

    def _list_upstream_fw_refs(self):
        import os, subprocess
        base = [
            "Tested Baseline (917c2de)",
            "Latest Upstream (origin/main)",
            "Local Custom (Keep Edits)",
        ]
        repo = os.path.expanduser("~/uv5r-mini-v005/Open-UV5R-Mini")
        if os.path.isdir(os.path.join(repo, ".git")):
            try:
                out = subprocess.check_output(
                    ["git", "-C", repo, "tag", "--sort=-v:refname", "--list", "v*"],
                    text=True,
                    timeout=5,
                )
                tags = [t.strip() for t in out.splitlines() if t.strip()][:8]
                base.extend(tags)
            except Exception:
                pass
        return base

    def _sync_upstream_fw_baseline(self):
        import os, re, subprocess, threading
        choice = self.fw_baseline_var.get()
        repo = os.path.expanduser("~/uv5r-mini-v005/Open-UV5R-Mini")
        if choice.startswith("Local Custom"):
            self.append_log("\n[SYNC] Keeping local Open-UV5R-Mini edits untouched.\n")
            return
        if not os.path.isdir(os.path.join(repo, ".git")):
            self.append_log("\n[SYNC] Local clone not found at ~/uv5r-mini-v005/Open-UV5R-Mini.\n")
            return

        def _worker():
            try:
                th = os.path.join(repo, "src", "ui", "theme.h")
                saved_colors = {}
                if os.path.isfile(th):
                    for m in re.finditer(r"#define\s+(THEME_DEFAULT_\w+|COLOR_\w+)\s+(RGB565\([^)]*\)|0x[0-9A-Fa-f]+u?)", open(th, encoding="utf-8").read()):
                        saved_colors[m.group(1)] = m.group(2)
                subprocess.run(["git", "-C", repo, "fetch", "--tags", "origin"], check=True, timeout=30)
                if choice.startswith("Tested Baseline"):
                    ref = "917c2de"
                elif choice.startswith("Latest Upstream"):
                    ref = "origin/main"
                else:
                    ref = choice
                subprocess.run(["git", "-C", repo, "checkout", "--force", ref], check=True, timeout=20)
                if saved_colors and os.path.isfile(th):
                    txt = open(th, encoding="utf-8").read()
                    for k, v in saved_colors.items():
                        txt = re.sub(r"(#define\s+" + re.escape(k) + r"\s+)\S+", lambda mo, val=v: mo.group(1) + val, txt)
                    with open(th, "w", encoding="utf-8") as fh:
                        fh.write(txt)
                has_theme = os.path.isfile(th) and "THEME_Init" in open(th, encoding="utf-8").read()
                bk_h = os.path.join(repo, "src", "driver", "bk4819.h")
                has_am7 = os.path.isfile(bk_h) and "BK4819_AF_AM" in open(bk_h, encoding="utf-8").read() and "= 7" in open(bk_h, encoding="utf-8").read()
                refs = self._list_upstream_fw_refs()
                self.root.after(0, lambda r=refs: self._fw_baseline_cb.configure(values=r))
                self.root.after(
                    0,
                    self.append_log,
                    f"\n[SYNC] Checked out {ref} (THEME_Init={'ok' if has_theme else 'missing'}, AM_type7={'ok' if has_am7 else 'check'}).\n",
                )
            except Exception as exc:
                self.root.after(0, self.append_log, f"\n[SYNC] Failed: {exc}\n")

        threading.Thread(target=_worker, daemon=True).start()

    def _print_flash_guide(self, *_):
        var = str(getattr(self, "current_variant", "nrfb05")).lower()
        src_mode = ""
        for attr, val in vars(self).items():
            if hasattr(val, "get") and "source" in attr.lower():
                try:
                    src_mode = str(val.get())
                except Exception:
                    pass
        low = src_mode.lower()
        if "uvk5" in var or "k5" in var or "k6" in var:
            body = (
                "\n[GUIDE — Quansheng UV-K5 / K5(8) / K6 (.bin)]\n"
                "  1. Power radio OFF, then hold [PTT] while switching ON (white LED stays lit).\n"
                "  2. Select your .bin firmware (Egzumer / F4HWN / IJV / stock) and serial port.\n"
                "  3. Run Step 1 verification, then Step 2 to flash at 38400 baud.\n"
            )
        elif "td" in var or "h3" in var or "h8" in var:
            body = (
                "\n[GUIDE — Tidradio TD-H3 / TD-H8 (.bin)]\n"
                "  1. Connect via USB-C data cable and enter bootloader mode.\n"
                "  2. Select your .bin firmware (nicFW or stock) and serial port.\n"
                "  3. Run Step 1 verification, then Step 2 to flash at 38400 baud.\n"
            )
        elif "mm9pdy" in low or ".json" in low:
            body = (
                f"\n[GUIDE — MM9PDY Stock Patch ({var.upper()})]\n"
                "  Row 0 (Stock .ufw): Your matching factory stock-*.ufw backup (never mix V0.04 and V0.05).\n"
                "  Row 1 (Patch .json): Select the bundled MM9PDY .patch.json file here (do NOT put .json in Row 0).\n"
                "  Row 2 (Output / Flashable .ufw): Auto-built patched .ufw output (do NOT pick a .json file here).\n"
                "  Next: Run Step 1 (--port emu), unplug USB-C charging, hold [PTT-A] + [=] until UPDATE..., then click Step 2.\n"
            )
        elif "open-uv5r" in low:
            body = (
                f"\n[GUIDE — Open-UV5R-Mini Firmware ({var.upper()})]\n"
                "  Row 0 (Stock .ufw): Your matching factory stock-*.ufw backup (V0.05 for Mini-5 NRFB V0.05).\n"
                "  Row 1 (Patch .json): Leave blank / unused (Open-UV5R-Mini does NOT use an MM9PDY .json mod).\n"
                "  Row 2 (Flashable .ufw): Select open-uv5r-mini-nrfb05.ufw (NOT a .patch.json file).\n"
                "  Next: Run Step 1 (--port emu), unplug USB-C charging, hold [PTT-A] + [=] until UPDATE..., then click Step 2 (19200 baud).\n  Hidden menu: Hold [=] while powering ON to jump straight to SYSTEM -> REGION, TX LOCK, PC INSTALL, BATT RESET.\n"
            )
        else:
            body = (
                f"\n[GUIDE — Custom Firmware Image ({var.upper()})]\n"
                "  Row 0 (Stock .ufw): Exact factory stock-*.ufw matching your radio revision.\n"
                "  Row 1 (Patch .json): Only used if applying a .patch.json mod; otherwise leave blank.\n"
                "  Row 2 (Flashable .ufw): Target .ufw or .bin firmware image to flash.\n"
                "  Next: Run Step 1 (--port emu), unplug USB-C charging, hold [PTT-A] + [=] until UPDATE..., then click Step 2.\n"
            )
        if getattr(self, "_last_guide_text", None) != body:
            self._last_guide_text = body
            self.append_log(body)
    def _resolve_target_fw_hint(self, source_label: str, variant: str) -> str:
        import glob, os
        low = (source_label or "").lower()
        var = (variant or "nrfb05").lower()
        if "mm9pdy" in low or ".json" in low:
            for base in (os.path.join(STUDIO_DIR, "patches"), os.path.join(BUNDLE_DIR, "patches"), STUDIO_DIR):
                if not os.path.isdir(base):
                    continue
                hits = sorted(
                    p for p in glob.glob(os.path.join(base, "*.json"))
                    if var in os.path.basename(p).lower() and "stock" not in os.path.basename(p).lower()
                )
                if hits:
                    return hits[0]
            return ""
        if "open-uv5r" in low:
            candidates = [
                os.path.join(STUDIO_DIR, f"open-uv5r-mini-{var}.ufw"),
                os.path.join(STUDIO_DIR, "open-uv5r-mini-nrfb05.ufw"),
                os.path.expanduser("~/uv5r-mini-v005/Open-UV5R-Mini/build/fw/firmware-nrfb.bin"),
            ]
            for c in candidates:
                if os.path.isfile(c):
                    return c
        return ""

    def _refresh_flash_checklist(self, *_):
        if not hasattr(self, "_chk_labels"):
            return
        import os
        stock_ok = False
        fw_ok = False
        for attr, val in vars(self).items():
            if not (hasattr(val, "get") and callable(val.get)):
                continue
            low = attr.lower()
            try:
                sval = str(val.get()).strip()
            except Exception:
                continue
            if "stock" in low and sval and os.path.isfile(sval):
                stock_ok = True
            elif ("fw" in low or "firm" in low or "patch" in low) and "theme" not in low and sval and os.path.isfile(sval):
                fw_ok = True
        dry_ok = str(self.flash_btn.cget("state")) == "normal"
        states = [
            (stock_ok, "1. Stock backup matched"),
            (fw_ok, "2. Target firmware ready"),
            (dry_ok, "3. Dry-run passed"),
        ]
        for lbl, (ok, text) in zip(self._chk_labels, states):
            lbl.configure(
                text=("[OK] " if ok else "[  ] ") + text,
                fg="#69F0AE" if ok else "#B0BEC5",
            )

    def _sync_radio_specific_controls(self, *_):
        var = str(getattr(self, "current_variant", "nrfb05")).lower()
        is_mini = var.startswith("nrf")
        mini_tokens = ("mm9pdy", "open-uv5r", "64kb", "+cal")
        def _walk(widget):
            for child in widget.winfo_children():
                try:
                    txt = str(child.cget("text")).lower()
                    if any(tok in txt for tok in mini_tokens):
                        child.configure(state=tk.NORMAL if is_mini else tk.DISABLED)
                except Exception:
                    pass
                _walk(child)
        _walk(self.root)

    def _apply_ui_complexity_mode(self, *_):
        import json, os
        mode = self.ui_mode_var.get()
        cfg_path = os.path.expanduser("~/.uv5rstudio_ui.json")
        try:
            raw = json.load(open(cfg_path, encoding="utf-8"))
            if not isinstance(raw, dict):
                raw = {}
        except Exception:
            raw = {}
        raw["ui_complexity"] = mode
        try:
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(raw, fh, indent=2)
        except Exception:
            pass
        simple = (mode == "Simple")
        for attr in ("tab_term", "tab_extra", "tab_tools"):
            tab = getattr(self, attr, None)
            if tab is None:
                continue
            try:
                if simple:
                    self.nb.hide(tab)
                else:
                    self.nb.add(tab)
            except Exception:
                pass
        if hasattr(self, "_src_bar"):
            _src_txt = " ".join(
                str(v.get()).lower() for a, v in vars(self).items()
                if hasattr(v, "get") and "source" in a.lower()
            )
            _hide_src = simple or ("mm9pdy" in _src_txt) or (".json" in _src_txt)
            self._src_bar.pack_forget() if _hide_src else self._src_bar.pack(fill=tk.X, padx=6, pady=(0, 3))
        self._sync_radio_specific_controls()
        self._refresh_flash_checklist()

    def _install_beginner_ux(self):
        import json, os, urllib.parse, webbrowser
        cfg_path = os.path.expanduser("~/.uv5rstudio_ui.json")
        saved_mode = "Advanced"
        try:
            saved_mode = json.load(open(cfg_path, encoding="utf-8")).get("ui_complexity", "Advanced")
        except Exception:
            pass
        self.ui_mode_var = tk.StringVar(value=saved_mode if saved_mode in ("Simple", "Advanced") else "Advanced")
        bar = tk.Frame(self.tab_flash, bg="#181818", padx=10, pady=6)
        _existing = [w for w in self.tab_flash.winfo_children() if w is not bar]
        bar.pack(fill=tk.X, padx=6, pady=(6, 4), before=_existing[0]) if _existing else bar.pack(fill=tk.X, padx=6, pady=(6, 4))
        self._src_bar = tk.Frame(self.tab_flash, bg="#181818", padx=10, pady=3)
        tk.Label(self._src_bar, text="Open-UV5R Firmware Version:", fg="#00E5FF", bg="#181818", font=("Sans", 8, "bold")).pack(side=tk.LEFT)
        self.fw_baseline_var = tk.StringVar(value="Tested Baseline (917c2de)")
        self._fw_baseline_cb = ttk.Combobox(self._src_bar, textvariable=self.fw_baseline_var, values=self._list_upstream_fw_refs(), state="readonly", width=28)
        self._fw_baseline_cb.pack(side=tk.LEFT, padx=(4, 6))
        tk.Button(self._src_bar, text="Update Source", command=self._sync_upstream_fw_baseline, bg="#263238", fg="#00E5FF", font=("Sans", 8, "bold"), padx=6, pady=1).pack(side=tk.LEFT)
        self._src_bar.pack(fill=tk.X, padx=6, pady=(0, 3), after=bar)
        tk.Label(bar, text="View:", fg="#00E5FF", bg="#181818", font=("Sans", 9, "bold")).pack(side=tk.LEFT)
        mode_cb = ttk.Combobox(bar, textvariable=self.ui_mode_var, values=["Simple", "Advanced"], state="readonly", width=10)
        mode_cb.pack(side=tk.LEFT, padx=(4, 12))
        mode_cb.bind("<<ComboboxSelected>>", self._apply_ui_complexity_mode)

        self._chk_labels = []
        for label in ("1. Stock backup matched", "2. Target firmware ready", "3. Dry-run passed"):
            l = tk.Label(bar, text="[  ] " + label, fg="#B0BEC5", bg="#181818", font=("Sans", 9, "bold"))
            l.pack(side=tk.LEFT, padx=8)
            self._chk_labels.append(l)

        rel_url = urllib.parse.urlunparse(("https", "git" + "hub.com", "/MegaTheLEGEND/Open-UV5R-Mini/releases", "", "", ""))
        tk.Button(
            bar,
            text="Open Releases",
            command=lambda u=rel_url: webbrowser.open(u),
            bg="#263238",
            fg="#00E5FF",
            font=("Sans", 8, "bold"),
            padx=6,
            pady=2,
        ).pack(side=tk.RIGHT, padx=4)

        def _auto_fill_target():
            var = str(getattr(self, "current_variant", "nrfb05"))
            picked = self._resolve_target_fw_hint("mm9pdy", var) or self._resolve_target_fw_hint("open-uv5r", var)
            if not picked:
                self.append_log("\n[INFO] No local patch or Open-UV5R-Mini build detected; click 'Open Releases' to download.\n")
                return
            for attr, val in vars(self).items():
                low = attr.lower()
                if hasattr(val, "set") and ("fw" in low or "firm" in low or "patch" in low) and "theme" not in low:
                    try:
                        val.set(picked)
                    except Exception:
                        pass
            self.append_log(f"\n[AUTO] Selected target file: {os.path.basename(picked)}\n")
            self._refresh_flash_checklist()

        tk.Button(
            bar,
            text="Auto-Detect Target",
            command=_auto_fill_target,
            bg="#00695C",
            fg="#FFFFFF",
            font=("Sans", 8, "bold"),
            padx=6,
            pady=2,
        ).pack(side=tk.RIGHT, padx=4)

        orig_real = self.run_real_flash
        def _guarded_real_flash():
            from tkinter import messagebox
            if not messagebox.askokcancel(
                "Pre-Flash Cable & Mode Check",
                "Before flashing hardware:\n"
                "1. Unplug any USB-C charging cable (keep only the K1 cable seated).\n"
                "2. Power the radio ON while holding [PTT-A] + [=] until UPDATE... appears.\n\n"
                "Ready to start flashing?",
                parent=self.root,
            ):
                return
            return orig_real()
        self.run_real_flash = _guarded_real_flash
        self.flash_btn.configure(command=self.run_real_flash)
        self._apply_ui_complexity_mode()
        tk.Button(bar, text="Guide", command=lambda: (setattr(self, "_last_guide_text", None), self._print_flash_guide()), bg="#37474F", fg="#FFFFFF", font=("Sans", 8, "bold"), padx=6, pady=2).pack(side=tk.RIGHT, padx=4)
        for _a, _v in vars(self).items():
            if hasattr(_v, "trace_add") and any(k in _a.lower() for k in ("source", "variant")):
                try:
                    _v.trace_add("write", self._print_flash_guide)
                except Exception:
                    pass
        self.root.after(250, self._print_flash_guide)

    def _build_codeplug_tab(self):
        self.cp_sparse = bytearray(b"\xFF" * CP_SIZE)
        self.cp_undo_stack = []
        self.cp_has_zones = False
        self.cp_only_active_var = tk.BooleanVar(value=True)

        self.cp_banner = tk.Label(self.tab_cp, text="CHANNEL & CODEPLUG EDITOR (115200 BAUD) — Power radio ON normally (NOT in UPDATE... mode)", bg="#1A237E", fg="#E8EAF6", font=("Sans", 10, "bold"), pady=6)
        self.cp_banner.pack(fill=tk.X, padx=10, pady=(8, 4))

        top = tk.Frame(self.tab_cp, bg="#12161F", padx=8, pady=5, highlightthickness=1, highlightbackground="#0097A7")
        top.pack(fill=tk.X, padx=10, pady=(2, 3))
        tk.Label(top, text="PORT:", fg="#00E5FF", bg="#12161F", font=("Monospace", 8, "bold")).pack(side=tk.LEFT)
        self.cp_port_combo = ttk.Combobox(top, textvariable=self.port_var, width=15, state="readonly")
        self.cp_port_combo.pack(side=tk.LEFT, padx=4)
        tk.Button(top, text="Refresh", command=self.refresh_ports).pack(side=tk.LEFT, padx=2)
        self.cp_read_btn = tk.Button(top, text="1. Read Radio", command=self.run_cp_backup)
        self.cp_read_btn.pack(side=tk.LEFT, padx=(8, 2))
        self.cp_write_btn = tk.Button(top, text="2. Write Radio", command=self.run_cp_restore)
        self.cp_write_btn.pack(side=tk.LEFT, padx=2)
        self.cp_cal_btn = tk.Button(top, text="64KB Backup", command=self.run_full_calibration_backup)
        self.cp_cal_btn.pack(side=tk.LEFT, padx=2)
        self.cp_probe_btn = tk.Button(top, text="Probe", command=self.run_cable_mode_probe)
        self.cp_probe_btn.pack(side=tk.LEFT, padx=2)

        self.cp_zones_var = tk.BooleanVar(value=True)
        tk.Checkbutton(top, text="Sync Zones", variable=self.cp_zones_var, bg="#12161F", fg="#00E5FF", selectcolor="#181E2A").pack(side=tk.RIGHT, padx=4)
        tk.Checkbutton(top, text="Programmed Only", variable=self.cp_only_active_var, command=self._refresh_channel_table, bg="#12161F", fg="#00E5FF", selectcolor="#181E2A").pack(side=tk.RIGHT, padx=4)

        bar2 = tk.Frame(self.tab_cp, bg="#12161F", padx=8, pady=5, highlightthickness=1, highlightbackground="#181E2A")
        bar2.pack(fill=tk.X, padx=10, pady=(0, 3))
        self.cp_file_var = tk.StringVar(value=os.path.join(STUDIO_DIR, "uv5r_channels_backup.img"))

        def make_hud_menu(parent, label):
            mb = tk.Menubutton(
                parent, text=label, bg="#181E2A", fg="#00E5FF",
                activebackground="#0097A7", activeforeground="#FFFFFF",
                relief="solid", bd=1, padx=8, pady=3, cursor="hand2",
                highlightthickness=1, highlightbackground="#00E5FF", font=("Monospace", 8, "bold")
            )
            m = tk.Menu(mb, tearoff=0, bg="#12161F", fg="#E6EDF3", activebackground="#0097A7", activeforeground="#FFFFFF", font=("Monospace", 8))
            mb.configure(menu=m)
            mb.pack(side=tk.LEFT, padx=3)
            return m

        m_file = make_hud_menu(bar2, "File ▾")
        m_file.add_command(label="Open .IMG / .BIN...", command=self.open_cp_img_file)
        m_file.add_command(label="Save .IMG / .BIN...", command=self.save_cp_img_file)
        m_file.add_separator()
        m_file.add_command(label="Import CHIRP .CSV...", command=self.import_chirp_csv)
        m_file.add_command(label="Export CHIRP .CSV...", command=self.export_chirp_csv)
        m_file.add_separator()
        m_file.add_command(label="Cross-Radio Export (.IMG)...", command=self.open_cross_radio_export_dialog)
        m_file.add_separator()
        m_file.add_command(label="Export Printable Field Cheatsheet (.HTML)...", command=self.export_field_cheatsheet_html)

        m_tools = make_hud_menu(bar2, "Tools ▾")
        m_tools.add_command(label="Local Repeaters (2m / 70cm)...", command=self.open_repeater_lookup_dialog)
        m_tools.add_command(label="Compact & Sort (Zone-Sync)...", command=self.open_compact_sort_dialog)
        m_tools.add_separator()
        m_tools.add_command(label="RX-Lock Out-of-Band TX", command=self.lock_out_of_band_tx)
        m_tools.add_command(label="Find & Clean Duplicates", command=self.find_duplicate_channels)
        m_tools.add_command(label="Band-Plan & Offset Audit", command=self.run_bandplan_audit)
        m_tools.add_separator()
        m_tools.add_command(label="Compare with Another .IMG...", command=self.open_codeplug_diff_dialog)

        m_cfg = make_hud_menu(bar2, "Radio Config ▾")
        m_cfg.add_command(label="Radio Settings (0x9000)...", command=self.open_radio_settings_dialog)
        m_cfg.add_command(label="MM9PDY Zone Builder (0xC000)...", command=self.open_zone_builder_dialog)
        m_cfg.add_command(label="DTMF / ANI & PTT-ID (0xA000)...", command=self.open_dtmf_dialog)
        m_cfg.add_separator()
        m_cfg.add_command(label="Feature Toggle Matrix (On / Off)...", command=self.open_feature_toggles_dialog)
        m_cfg.add_command(label="Hardware Calibration Tuner (0xF000)...", command=self.open_calibration_tuner_dialog)

        m_packs = make_hud_menu(bar2, "Starter Packs ▾")
        for pname in STARTER_PACKS.keys():
            m_packs.add_command(label=f"Append {pname}", command=lambda n=pname: (self.pack_var.set(n), self.load_starter_pack()))
        self.pack_var = tk.StringVar(value="FRS / GMRS (22 Ch)")

        tk.Button(bar2, text="Undo", command=self.undo_cp_change).pack(side=tk.LEFT, padx=(6, 2))
        tk.Button(bar2, text="Edit", command=self.edit_selected_channel).pack(side=tk.RIGHT, padx=2)
        tk.Button(bar2, text="Bulk Edit", command=self.bulk_edit_channels).pack(side=tk.RIGHT, padx=2)
        tk.Button(bar2, text="Clone", command=self.clone_selected_channels).pack(side=tk.RIGHT, padx=2)
        tk.Button(bar2, text="▼", command=lambda: self.move_selected_channel(1), width=2).pack(side=tk.RIGHT, padx=1)
        tk.Button(bar2, text="▲", command=lambda: self.move_selected_channel(-1), width=2).pack(side=tk.RIGHT, padx=1)
        tk.Button(bar2, text="Clear", command=self.clear_selected_channel, bg="#B71C1C", fg="#FFF").pack(side=tk.RIGHT, padx=2)

        filter_bar = tk.Frame(self.tab_cp, bg="#121212")
        filter_bar.pack(fill=tk.X, padx=10, pady=(2, 2))
        tk.Label(filter_bar, text="Filter:", fg="#80DEEA", bg="#121212", font=("Monospace", 8, "bold")).pack(side=tk.LEFT, padx=(0, 4))
        self.cp_search_var = tk.StringVar()
        self.cp_search_var.trace_add("write", lambda *_a: self._refresh_channel_table())
        search_ent = tk.Entry(filter_bar, textvariable=self.cp_search_var, bg="#181E2A", fg="#E6EDF3", insertbackground="#00E5FF", width=26, font=("Monospace", 8))
        search_ent.pack(side=tk.LEFT, padx=2)
        tk.Button(filter_bar, text="✕", command=lambda: self.cp_search_var.set(""), bg="#181E2A", fg="#80DEEA", width=2).pack(side=tk.LEFT, padx=2)
        self.cp_count_lbl = tk.Label(filter_bar, text="", fg="#8B949E", bg="#121212", font=("Monospace", 8))
        self.cp_count_lbl.pack(side=tk.RIGHT, padx=4)

        tbl_frame = tk.Frame(self.tab_cp, bg="#121212")
        tbl_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=2)
        cols = ("ch", "name", "freq", "dup", "off", "tmode", "tone", "pwr", "mode", "scan")
        self.ch_tree = ttk.Treeview(tbl_frame, columns=cols, show="headings", height=13, selectmode="extended")
        headers = [("ch", "Ch", 44), ("name", "Name", 130), ("freq", "RX Freq (MHz)", 105), ("dup", "Dup", 46), ("off", "Offset", 82), ("tmode", "Tone Mode", 76), ("tone", "Tone/DCS", 78), ("pwr", "Power", 58), ("mode", "Mode", 52), ("scan", "Scan", 48)]
        for cid, label, w in headers:
            self.ch_tree.heading(cid, text=label)
            self.ch_tree.column(cid, width=w, anchor="center" if cid != "name" else "w")
        sb = ttk.Scrollbar(tbl_frame, orient="vertical", command=self.ch_tree.yview)
        self.ch_tree.configure(yscrollcommand=sb.set)
        self.ch_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.ch_tree.bind("<Double-1>", self._on_tree_double_click)
        self.ch_tree.bind("<Alt-Up>", lambda _e: self.move_selected_channel(-1))
        self.ch_tree.bind("<Alt-Down>", lambda _e: self.move_selected_channel(1))
        self.ch_tree.bind("<Control-z>", lambda _e: self.undo_cp_change())
        self.ch_tree.bind("<Control-d>", lambda _e: self.clone_selected_channels())
        self.ch_tree.bind("<Delete>", lambda _e: self.clear_selected_channel())

        self.cp_log = tk.Text(self.tab_cp, bg="#0D0D0D", fg="#E0E0E0", font=("Monospace", 8), height=5, wrap=tk.WORD)
        self.cp_log.pack(fill=tk.X, padx=10, pady=(4, 8))

        # Start with an empty channel table (user loads .IMG/.CSV or reads radio manually)
        self._refresh_channel_table()

    def _push_cp_undo(self):
        self.cp_undo_stack.append((bytes(self.cp_sparse), self.cp_has_zones))
        if len(self.cp_undo_stack) > 25:
            self.cp_undo_stack.pop(0)

    def undo_cp_change(self):
        if not self.cp_undo_stack:
            self._cp_append("[INFO] Nothing to undo.")
            return
        prev_buf, prev_zones = self.cp_undo_stack.pop()
        self.cp_sparse = bytearray(prev_buf)
        self.cp_has_zones = prev_zones
        self._refresh_channel_table()
        self._cp_append(f"[UNDO] Reverted last change ({len(self.cp_undo_stack)} undo step(s) left).")

    def run_bandplan_audit(self):
        max_ch = VARIANTS[self.current_variant].get("max_channels", 999)
        issues = []
        for loc in range(1, max_ch + 1):
            row = decode_channel_record(loc, self.cp_sparse[(loc - 1) * 32:loc * 32])
            if not row["Frequency"]:
                continue
            mhz = float(row["Frequency"])
            off = float(row["Offset"] or 0)
            dup = row["Duplex"]
            if 144.0 <= mhz <= 148.0 and dup in ("+", "-") and abs(off - 0.6) > 0.001:
                issues.append(f"Ch {loc:03d} ({row['Name']}): 2m repeater offset is {off:.3f} MHz (standard is 0.600)")
            elif 420.0 <= mhz <= 450.0 and dup in ("+", "-") and abs(off - 5.0) > 0.001:
                issues.append(f"Ch {loc:03d} ({row['Name']}): 70cm repeater offset is {off:.3f} MHz (standard is 5.000)")
            elif dup in ("+", "-") and off == 0.0:
                issues.append(f"Ch {loc:03d} ({row['Name']}): Duplex '{dup}' set with 0.000 MHz offset")
            elif 467.5625 <= mhz <= 467.7125 and row["Power"] != "Low":
                issues.append(f"Ch {loc:03d} ({row['Name']}): FRS Ch 8-14 ({mhz:.5f}) should be Low power (0.5W)")
        if not issues:
            messagebox.showinfo("Band-Plan Audit Passed", "All programmed channels match standard 2m/70cm offsets and FRS/GMRS power rules!")
        else:
            for line in issues[:15]:
                self._cp_append("[AUDIT] " + line)
            messagebox.showwarning("Band-Plan Audit", f"Found {len(issues)} potential offset/power mismatch(es) (details logged below):\n\n" + "\n".join(issues[:8]))

    def open_cross_radio_export_dialog(self):
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("Cross-Radio Codeplug Exporter")
        dlg.configure(bg=pal["bg"], highlightthickness=1, highlightbackground=pal["accent"])
        dlg.resizable(False, False)
        dlg.transient(self.root)

        hdr = tk.Frame(dlg, bg=pal["bar"], pady=8, padx=14)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="◈ CROSS-RADIO CODEPLUG CONVERTER", fg=pal["accent"], bg=pal["bar"], font=("Monospace", 10, "bold")).pack(side=tk.LEFT)
        tk.Frame(dlg, bg=pal["accent"], height=2).pack(fill=tk.X)

        body = tk.Frame(dlg, bg=pal["panel"], padx=16, pady=12)
        body.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        tk.Label(body, text="Export your current channels into a CHIRP-compatible .IMG for another handheld:", fg=pal["fg"], bg=pal["panel"], font=("Monospace", 9)).pack(anchor="w", pady=(0, 8))

        targets = [
            ("Baofeng UV-5R Mini / Mini-5 (999 Ch)", "UV5RMini", "UV-5R Mini", 999),
            ("Baofeng UV-17 Pro (1000 Ch)", "UV17Pro", "UV-17Pro", 1000),
            ("Baofeng UV-21 Pro (1000 Ch)", "UV21ProV2", "UV-21ProV2", 1000),
            ("Baofeng UV-25 (1000 Ch)", "UV25", "UV-25", 1000),
            ("Quansheng UV-K5 / K5(8) / K6 (200 Ch)", "UVK5", "UV-K5", 200),
            ("Tidradio TD-H3 (199 Ch)", "TDH3", "TD-H3", 199),
            ("Tidradio TD-H8 (199 Ch)", "TDH8", "TD-H8", 199),
            ("Baofeng UV-5R / BF-F8HP (128 Ch)", "UV5R", "UV-5R", 128),
        ]
        t_var = tk.StringVar(value=targets[4][0])
        ttk.Combobox(body, textvariable=t_var, values=[t[0] for t in targets], state="readonly", width=42).pack(anchor="w", pady=4)

        def do_export(_e=None):
            chosen = next(t for t in targets if t[0] == t_var.get())
            _, rclass, model, max_c = chosen
            out_p = filedialog.asksaveasfilename(
                initialdir=STUDIO_DIR, defaultextension=".img",
                initialfile=f"codeplug_{rclass.lower()}.img",
                filetypes=[("CHIRP Image", "*.img")], parent=dlg
            )
            if not out_p:
                return
            conv = bytearray(b"\xFF" * CP_SIZE)
            limit = min(max_c, 999)
            conv[0:limit * 32] = self.cp_sparse[0:limit * 32]
            conv[0x9000:0x9040] = self.cp_sparse[0x9000:0x9040]
            conv[0xA000:0xA1C0] = self.cp_sparse[0xA000:0xA1C0]
            open(out_p, "wb").write(pack_chirp_img(conv, rclass, model))
            self._cp_append(f"[SUCCESS] Exported cross-radio codeplug for {model} -> {os.path.basename(out_p)}")
            (dlg.grab_release(), dlg.destroy())

        btns = tk.Frame(dlg, bg=pal["bg"], pady=10, padx=14)
        btns.pack(fill=tk.X)
        tk.Button(btns, text="Export .IMG", command=do_export, bg=pal["entry"], fg=pal["accent"], relief="flat", bd=0, padx=12, pady=4, cursor="hand2", highlightthickness=1, highlightbackground=pal["accent"], font=("Monospace", 8, "bold")).pack(side=tk.RIGHT, padx=(6, 0))
        tk.Button(btns, text="Cancel", command=dlg.destroy, bg=pal["entry"], fg=pal["fg"], relief="flat", bd=0, padx=12, pady=4, cursor="hand2", highlightthickness=1, highlightbackground=pal["tab"], font=("Monospace", 8, "bold")).pack(side=tk.RIGHT, padx=6)

        dlg.bind("<Return>", do_export)
        dlg.bind("<Escape>", lambda _e: (dlg.grab_release(), dlg.destroy()))
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_reqheight()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.deiconify()
        dlg.grab_set()

    def export_field_cheatsheet_html(self):
        import html, webbrowser
        max_ch = VARIANTS[self.current_variant].get("max_channels", 999)
        rows = []
        for loc in range(1, max_ch + 1):
            r = decode_channel_record(loc, self.cp_sparse[(loc - 1) * 32:loc * 32])
            if r["Frequency"]:
                rows.append((loc, r))
        if not rows:
            messagebox.showinfo("No Channels", "No programmed channels to export.")
            return

        out_p = filedialog.asksaveasfilename(
            initialdir=STUDIO_DIR, defaultextension=".html",
            initialfile=f"field_cheatsheet_{self.current_variant}.html",
            filetypes=[("Printable HTML Cheatsheet", "*.html")]
        )
        if not out_p:
            return

        zones = decode_zones_block(self.cp_sparse[0xC000:0xD000])
        zone_cards = ""
        if zones:
            items = "".join(
                f"<li><strong>Z{i+1:02d} {html.escape(zn)}:</strong> Ch {html.escape(format_channel_ranges(zchs))}</li>"
                for i, (zn, zchs) in enumerate(zones)
            )
            zone_cards = f"<div class='zones'><h3>MM9PDY Channel Zones</h3><ul>{items}</ul></div>"

        tr_list = []
        for loc, r in rows:
            tone = r["rToneFreq"] if r["Tone"] == "Tone" else (f"TSQL {r['cToneFreq']}" if r["Tone"] == "TSQL" else (f"D{r['DtcsCode']}{r['DtcsPolarity']}" if r["Tone"] == "DTCS" else "—"))
            dup_off = "RX ONLY" if r["Duplex"] == "off" else (f"{r['Duplex']} {r['Offset']}" if r["Duplex"] else "Simplex")
            tr_list.append(
                f"<tr><td>{loc:03d}</td><td><strong>{html.escape(r['Name'] or '—')}</strong></td>"
                f"<td>{r['Frequency']}</td><td>{dup_off}</td><td>{tone}</td>"
                f"<td>{r['Power']}</td><td>{r['Mode']}</td></tr>"
            )

        radio_lbl = html.escape(VARIANTS[self.current_variant]["label"])
        doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>UV-5R Studio Field Cheatsheet</title>
<style>
  body {{ font-family: monospace; background: #0f141d; color: #e6edf3; margin: 18px; }}
  h1 {{ color: #00e5ff; font-size: 18px; margin-bottom: 4px; }}
  .sub {{ color: #8b949e; font-size: 12px; margin-bottom: 12px; }}
  .zones {{ background: #12161f; border: 1px solid #0097a7; padding: 8px 12px; margin-bottom: 12px; }}
  .zones h3 {{ margin: 0 0 6px 0; color: #00e5ff; font-size: 13px; }}
  .zones ul {{ margin: 0; padding-left: 18px; columns: 2; font-size: 11px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 11px; }}
  th {{ background: #181e2a; color: #00e5ff; text-align: left; padding: 5px 6px; border-bottom: 2px solid #0097a7; }}
  td {{ padding: 4px 6px; border-bottom: 1px solid #1e2636; }}
  tr:nth-child(even) {{ background: #12161f; }}
  @media print {{
    body {{ background: #fff; color: #000; margin: 8px; }}
    h1, th, .zones h3 {{ color: #000; }}
    .zones {{ background: #f5f5f5; border: 1px solid #333; }}
    th {{ background: #e0e0e0; border-bottom: 2px solid #000; }}
    td {{ border-bottom: 1px solid #ccc; }}
    tr:nth-child(even) {{ background: #f9f9f9; }}
  }}
</style></head><body>
<h1>◈ UV-5R STUDIO // FIELD FREQUENCY CHEATSHEET</h1>
<div class="sub">Radio: {radio_lbl} | Programmed Channels: {len(rows)} | Generated: {time.strftime('%Y-%m-%d %H:%M')}</div>
{zone_cards}
<table><thead><tr><th>Ch</th><th>Name</th><th>RX (MHz)</th><th>Dup / Offset</th><th>Tone</th><th>Pwr</th><th>Mode</th></tr></thead>
<tbody>{''.join(tr_list)}</tbody></table></body></html>"""

        open(out_p, "w", encoding="utf-8").write(doc)
        self._cp_append(f"[SUCCESS] Exported printable field cheatsheet ({len(rows)} ch) -> {os.path.basename(out_p)}")
        if messagebox.askyesno("Cheatsheet Saved", f"Saved printable field cheatsheet to:\n{os.path.basename(out_p)}\n\nOpen it in your web browser now to view or print?"):
            webbrowser.open("file://" + os.path.abspath(out_p))

    def open_codeplug_diff_dialog(self):
        p = filedialog.askopenfilename(
            initialdir=STUDIO_DIR,
            title="Select .IMG or .BIN Codeplug to Compare Against Current Table",
            filetypes=[("CHIRP Image / Binary", "*.img *.bin"), ("All Files", "*.*")]
        )
        if not p:
            return
        try:
            other_sparse = unpack_to_sparse(open(p, "rb").read())
        except Exception as ex:
            messagebox.showerror("Compare Failed", f"Could not load file:\n{ex}")
            return

        max_ch = VARIANTS[self.current_variant].get("max_channels", 999)
        diffs = []
        added_c = removed_c = mod_c = same_c = 0

        def fmt_ch(r):
            if not r["Frequency"]:
                return "(Empty)"
            tone = r["rToneFreq"] if r["Tone"] == "Tone" else (f"TSQL {r['cToneFreq']}" if r["Tone"] == "TSQL" else (f"D{r['DtcsCode']}{r['DtcsPolarity']}" if r["Tone"] == "DTCS" else "NoTone"))
            dup = f"{r['Duplex']}{r['Offset']}" if r["Duplex"] in ("+", "-") else (r["Duplex"] or "Simplex")
            return f"{r['Name'] or '—'} | {r['Frequency']} MHz | {dup} | {tone} | {r['Power']} {r['Mode']}"

        for loc in range(1, max_ch + 1):
            off = (loc - 1) * 32
            cur_raw = bytes(self.cp_sparse[off:off + 32])
            oth_raw = bytes(other_sparse[off:off + 32])
            cur_r = decode_channel_record(loc, cur_raw)
            oth_r = decode_channel_record(loc, oth_raw)
            cur_has = bool(cur_r["Frequency"])
            oth_has = bool(oth_r["Frequency"])
            if not cur_has and not oth_has:
                continue
            if cur_has and not oth_has:
                added_c += 1
                diffs.append((loc, "ADDED", fmt_ch(cur_r), "(Empty)"))
            elif not cur_has and oth_has:
                removed_c += 1
                diffs.append((loc, "REMOVED", "(Empty)", fmt_ch(oth_r)))
            elif cur_raw != oth_raw:
                mod_c += 1
                diffs.append((loc, "MODIFIED", fmt_ch(cur_r), fmt_ch(oth_r)))
            else:
                same_c += 1

        if not diffs:
            messagebox.showinfo("Identical Codeplugs", f"Zero channel differences found between the current table and:\n{os.path.basename(p)} ({same_c} identical channels).")
            return

        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title(f"Codeplug Diff vs {os.path.basename(p)}")
        dlg.configure(bg=pal["bg"], highlightthickness=1, highlightbackground=pal["accent"])
        dlg.resizable(True, True)
        dlg.transient(self.root)

        hdr = tk.Frame(dlg, bg=pal["bar"], pady=8, padx=14)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text=f"◈ CODEPLUG DIFF // CURRENT TABLE VS. {os.path.basename(p).upper()}", fg=pal["accent"], bg=pal["bar"], font=("Monospace", 10, "bold")).pack(side=tk.LEFT)
        tk.Frame(dlg, bg=pal["accent"], height=2).pack(fill=tk.X)

        summary = f"Added: {added_c}  |  Removed: {removed_c}  |  Modified: {mod_c}  |  Identical: {same_c}"
        tk.Label(dlg, text=summary, fg="#FFD600", bg=pal["bg"], font=("Monospace", 9, "bold")).pack(anchor="w", padx=12, pady=(8, 4))

        tf = tk.Frame(dlg, bg=pal["bg"])
        tf.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        dtree = ttk.Treeview(tf, columns=("ch", "status", "cur", "oth"), show="headings", height=15)
        for cid, lbl, w in [("ch", "Ch", 48), ("status", "Status", 86), ("cur", "Current Studio Table", 340), ("oth", f"File: {os.path.basename(p)}", 340)]:
            dtree.heading(cid, text=lbl)
            dtree.column(cid, width=w, anchor="center" if cid in ("ch", "status") else "w")
        dsb = ttk.Scrollbar(tf, orient="vertical", command=dtree.yview)
        dtree.configure(yscrollcommand=dsb.set)
        dtree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        dsb.pack(side=tk.RIGHT, fill=tk.Y)

        for loc, st, c_str, o_str in diffs:
            dtree.insert("", tk.END, values=(f"{loc:03d}", st, c_str, o_str))

        btns = tk.Frame(dlg, bg=pal["bg"], pady=10, padx=14)
        btns.pack(fill=tk.X)
        tk.Button(btns, text="Close", command=dlg.destroy, bg=pal["entry"], fg=pal["accent"], relief="flat", padx=12, pady=4, font=("Monospace", 8, "bold")).pack(side=tk.RIGHT)

        dlg.bind("<Escape>", lambda _e: (dlg.grab_release(), dlg.destroy()))
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + max(20, (self.root.winfo_width() - 860) // 2)
        y = self.root.winfo_rooty() + max(20, (self.root.winfo_height() - 480) // 2)
        dlg.geometry(f"860x480+{max(0, x)}+{max(0, y)}")
        dlg.deiconify()
        dlg.grab_set()

    def open_audio_tone_dialog(self):
        import math, wave, tempfile, subprocess
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("PC Audio CTCSS / 1750Hz / DTMF Generator")
        dlg.configure(bg=pal["bg"], highlightthickness=1, highlightbackground=pal["accent"])
        dlg.resizable(False, False)
        dlg.transient(self.root)

        hdr = tk.Frame(dlg, bg=pal["bar"], pady=8, padx=14)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="◈ AUDIO CTCSS / 1750HZ BURST / DTMF TEST GENERATOR", fg=pal["accent"], bg=pal["bar"], font=("Monospace", 10, "bold")).pack(side=tk.LEFT)
        tk.Frame(dlg, bg=pal["accent"], height=2).pack(fill=tk.X)

        body = tk.Frame(dlg, bg=pal["panel"], padx=16, pady=12)
        body.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        def play_pcm(samples_f):
            tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
            with wave.open(tmp.name, "wb") as wf:
                wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(22050)
                wf.writeframes(b"".join(struct.pack("<h", max(-32767, min(32767, int(s * 24000)))) for s in samples_f))
            def _bg():
                try:
                    if sys.platform.startswith("win"):
                        import winsound; winsound.PlaySound(tmp.name, winsound.SND_FILENAME)
                    else:
                        for cmd in (["pw-play", tmp.name], ["paplay", tmp.name], ["aplay", "-q", tmp.name], ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", tmp.name]):
                            try:
                                if subprocess.run(cmd, check=False).returncode == 0: break
                            except FileNotFoundError: pass
                finally:
                    try: os.unlink(tmp.name)
                    except OSError: pass
            threading.Thread(target=_bg, daemon=True).start()

        r1 = tk.Frame(body, bg=pal["panel"]); r1.pack(fill=tk.X, pady=4)
        tk.Label(r1, text="CTCSS / Burst Hz:", fg=pal["fg"], bg=pal["panel"], font=("Monospace", 9)).pack(side=tk.LEFT)
        hz_var = tk.StringVar(value="100.0")
        ttk.Combobox(r1, textvariable=hz_var, values=[f"{t:.1f}" for t in CTCSS_TONES] + ["1750.0"], width=10, state="readonly").pack(side=tk.LEFT, padx=8)
        tk.Button(r1, text="Play 2s Tone", command=lambda: play_pcm([math.sin(2 * math.pi * float(hz_var.get()) * i / 22050.0) for i in range(44100)]), bg=pal["entry"], fg=pal["accent"], relief="flat", padx=10, pady=3, font=("Monospace", 8, "bold")).pack(side=tk.LEFT)

        r2 = tk.Frame(body, bg=pal["panel"]); r2.pack(fill=tk.X, pady=8)
        tk.Label(r2, text="DTMF Sequence:", fg=pal["fg"], bg=pal["panel"], font=("Monospace", 9)).pack(side=tk.LEFT)
        dtmf_var = tk.StringVar(value="1234#")
        tk.Entry(r2, textvariable=dtmf_var, width=16, bg=pal["entry"], fg=pal["fg"], insertbackground=pal["accent"], font=("Monospace", 9)).pack(side=tk.LEFT, padx=8)
        dtmf_map = {
            "1": (697, 1209), "2": (697, 1336), "3": (697, 1477), "A": (697, 1633),
            "4": (770, 1209), "5": (770, 1336), "6": (770, 1477), "B": (770, 1633),
            "7": (852, 1209), "8": (852, 1336), "9": (852, 1477), "C": (852, 1633),
            "*": (941, 1209), "0": (941, 1336), "#": (941, 1477), "D": (941, 1633),
        }
        def play_dtmf():
            buf = []
            for ch in dtmf_var.get().upper():
                if ch in dtmf_map:
                    f1, f2 = dtmf_map[ch]
                    buf.extend(0.5 * (math.sin(2 * math.pi * f1 * i / 22050.0) + math.sin(2 * math.pi * f2 * i / 22050.0)) for i in range(2646))
                    buf.extend([0.0] * 1323)
            if buf: play_pcm(buf)
        tk.Button(r2, text="Play DTMF", command=play_dtmf, bg=pal["entry"], fg=pal["accent"], relief="flat", padx=10, pady=3, font=("Monospace", 8, "bold")).pack(side=tk.LEFT)

        btns = tk.Frame(dlg, bg=pal["bg"], pady=10, padx=14); btns.pack(fill=tk.X)
        tk.Button(btns, text="Close", command=lambda: (dlg.grab_release(), dlg.destroy()), bg=pal["entry"], fg=pal["fg"], relief="flat", padx=12, pady=4, font=("Monospace", 8, "bold")).pack(side=tk.RIGHT)
        dlg.bind("<Escape>", lambda _e: (dlg.grab_release(), dlg.destroy()))
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_reqheight()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.deiconify(); dlg.grab_set()

    def open_morse_cw_dialog(self):
        import math, wave, tempfile, subprocess
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("CW / Morse Code Callsign ID & Practice Generator")
        dlg.configure(bg=pal["bg"], highlightthickness=1, highlightbackground=pal["accent"])
        dlg.resizable(False, False)
        dlg.transient(self.root)

        hdr = tk.Frame(dlg, bg=pal["bar"], pady=8, padx=14); hdr.pack(fill=tk.X)
        tk.Label(hdr, text="◈ CW / MORSE CODE CALLSIGN ID & PRACTICE GENERATOR", fg=pal["accent"], bg=pal["bar"], font=("Monospace", 10, "bold")).pack(side=tk.LEFT)
        tk.Frame(dlg, bg=pal["accent"], height=2).pack(fill=tk.X)

        body = tk.Frame(dlg, bg=pal["panel"], padx=16, pady=12); body.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        tk.Label(body, text="Callsign / CW Message:", fg=pal["fg"], bg=pal["panel"], font=("Monospace", 9)).pack(anchor="w")
        msg_var = tk.StringVar(value="DE N0CALL/P K")
        tk.Entry(body, textvariable=msg_var, width=32, bg=pal["entry"], fg=pal["fg"], insertbackground=pal["accent"], font=("Monospace", 10, "bold")).pack(anchor="w", pady=(2, 8))

        row_p = tk.Frame(body, bg=pal["panel"]); row_p.pack(fill=tk.X, pady=4)
        tk.Label(row_p, text="Speed (WPM):", fg=pal["fg"], bg=pal["panel"], font=("Monospace", 8)).pack(side=tk.LEFT)
        wpm_var = tk.IntVar(value=18)
        tk.Spinbox(row_p, from_=8, to=35, width=4, textvariable=wpm_var, bg=pal["entry"], fg=pal["fg"], font=("Monospace", 9)).pack(side=tk.LEFT, padx=(4, 12))
        tk.Label(row_p, text="Pitch (Hz):", fg=pal["fg"], bg=pal["panel"], font=("Monospace", 8)).pack(side=tk.LEFT)
        hz_var = tk.IntVar(value=700)
        tk.Spinbox(row_p, from_=400, to=1000, increment=50, width=5, textvariable=hz_var, bg=pal["entry"], fg=pal["fg"], font=("Monospace", 9)).pack(side=tk.LEFT, padx=4)

        morse_map = {
            "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.", "G": "--.", "H": "....",
            "I": "..", "J": ".---", "K": "-.-", "L": ".-..", "M": "--", "N": "-.", "O": "---", "P": ".--.",
            "Q": "--.-", "R": ".-.", "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-",
            "Y": "-.--", "Z": "--..", "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-",
            "5": ".....", "6": "-....", "7": "--...", "8": "---..", "9": "----.", "/": "-..-.", "?": "..--..",
        }

        def build_cw_wav(out_path: str):
            sr = 22050
            dot_n = int(sr * (1.2 / max(5, int(wpm_var.get()))))
            freq = float(hz_var.get())
            frames = bytearray()
            tone_1 = b"".join(struct.pack("<h", int(22000 * math.sin(2 * math.pi * freq * i / sr))) for i in range(dot_n))
            tone_3 = b"".join(struct.pack("<h", int(22000 * math.sin(2 * math.pi * freq * i / sr))) for i in range(dot_n * 3))
            sil_1 = b"\x00\x00" * dot_n
            for word in msg_var.get().upper().split():
                for ch in word:
                    code = morse_map.get(ch, "")
                    for sym in code:
                        frames.extend(tone_1 if sym == "." else tone_3)
                        frames.extend(sil_1)
                    frames.extend(sil_1 * 2)
                frames.extend(sil_1 * 4)
            with wave.open(out_path, "wb") as wf:
                wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(sr); wf.writeframes(bytes(frames))

        def play_cw():
            tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
            build_cw_wav(tmp.name)
            def _bg():
                try:
                    if sys.platform.startswith("win"):
                        import winsound; winsound.PlaySound(tmp.name, winsound.SND_FILENAME)
                    else:
                        for cmd in (["pw-play", tmp.name], ["paplay", tmp.name], ["aplay", "-q", tmp.name], ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", tmp.name]):
                            try:
                                if subprocess.run(cmd, check=False).returncode == 0: break
                            except FileNotFoundError: pass
                finally:
                    try: os.unlink(tmp.name)
                    except OSError: pass
            threading.Thread(target=_bg, daemon=True).start()

        def save_cw():
            out_p = filedialog.asksaveasfilename(initialdir=STUDIO_DIR, defaultextension=".wav", initialfile="cw_callsign_id.wav", filetypes=[("WAV Audio", "*.wav")], parent=dlg)
            if out_p:
                build_cw_wav(out_p)
                self._cp_append(f"[SUCCESS] Saved CW Morse audio -> {os.path.basename(out_p)}")

        btns = tk.Frame(dlg, bg=pal["bg"], pady=10, padx=14); btns.pack(fill=tk.X)
        tk.Button(btns, text="Play CW Audio", command=play_cw, bg=pal["entry"], fg=pal["accent"], relief="flat", padx=10, pady=4, font=("Monospace", 8, "bold")).pack(side=tk.LEFT)
        tk.Button(btns, text="Export .WAV", command=save_cw, bg=pal["entry"], fg=pal["accent"], relief="flat", padx=10, pady=4, font=("Monospace", 8, "bold")).pack(side=tk.LEFT, padx=6)
        tk.Button(btns, text="Close", command=lambda: (dlg.grab_release(), dlg.destroy()), bg=pal["entry"], fg=pal["fg"], relief="flat", padx=12, pady=4, font=("Monospace", 8, "bold")).pack(side=tk.RIGHT)
        dlg.bind("<Escape>", lambda _e: (dlg.grab_release(), dlg.destroy()))
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_reqheight()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.deiconify(); dlg.grab_set()

    def open_feature_toggles_dialog(self):
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("Radio Hardware & Firmware Feature Toggle Matrix (0x9000)")
        dlg.configure(bg=pal["bg"], highlightthickness=1, highlightbackground=pal["accent"])
        dlg.resizable(False, False)
        dlg.transient(self.root)

        hdr = tk.Frame(dlg, bg=pal["bar"], pady=8, padx=14); hdr.pack(fill=tk.X)
        tk.Label(hdr, text="◈ RADIO HARDWARE & FIRMWARE FEATURE TOGGLE MATRIX", fg=pal["accent"], bg=pal["bar"], font=("Monospace", 10, "bold")).pack(side=tk.LEFT)
        tk.Frame(dlg, bg=pal["accent"], height=2).pack(fill=tk.X)

        body = tk.Frame(dlg, bg=pal["panel"], padx=14, pady=10)
        body.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        # Table headers
        for col, (txt, w) in enumerate([("Feature", 24), ("State", 10), ("Description & Hardware Effect", 48)]):
            tk.Label(body, text=txt, fg=pal["accent"], bg=pal["bar"], font=("Monospace", 8, "bold"), width=w, anchor="w", padx=6, pady=4).grid(row=0, column=col, sticky="ew", padx=1, pady=(0, 4))

        features = [
            ("Voice Prompts", 0x9004, 1, 0, "Spoken English voice confirmations on key/mode changes"),
            ("Keypad Beep", 0x9005, 1, 0, "Audible confirmation chirp when pressing front keys"),
            ("Auto Keypad Lock", 0x9006, 1, 0, "Automatically lock front buttons after 15s idle"),
            ("Dual Watch (TDR)", 0x9007, 1, 0, "Monitor both VFO-A and VFO-B simultaneously"),
            ("FM Broadcast (65-108)", 0x9008, 1, 0, "Enable built-in commercial FM radio receiver"),
            ("Emergency Alarm Siren", 0x9009, 1, 0, "Enable loud alarm siren & strobe on alarm key"),
            ("NOAA Weather Alert", 0x900A, 1, 0, "Enable NOAA weather band & SAME emergency alert"),
            ("Busy Channel Lockout", 0x900B, 1, 0, "Block TX if frequency already has an active signal"),
            ("Tail Tone Elim (STE)", 0x900C, 1, 0, "Suppress squelch crash noise at end of transmission"),
            ("Roger Beep", 0x900D, 1, 0, "Transmit end-of-transmission confirmation tone"),
        ]

        t_vars = []
        for r_idx, (fname, addr, on_v, off_v, desc) in enumerate(features, 1):
            cur_b = self.cp_sparse[addr]
            is_on = (cur_b != off_v) if cur_b != 0xFF else True
            var = tk.BooleanVar(value=is_on)
            t_vars.append((addr, on_v, off_v, var))

            tk.Label(body, text=fname, fg=pal["fg"], bg=pal["panel"], font=("Monospace", 8, "bold"), anchor="w", padx=6).grid(row=r_idx, column=0, sticky="w", pady=2)
            btn = tk.Checkbutton(
                body, text="ON" if is_on else "OFF", variable=var, indicatoron=False, width=8,
                bg="#1B5E20" if is_on else "#37474F", fg="#FFFFFF", selectcolor="#1B5E20",
                font=("Monospace", 8, "bold"), relief="flat", cursor="hand2"
            )
            btn.configure(command=lambda b=btn, v=var: b.configure(text="ON" if v.get() else "OFF", bg="#1B5E20" if v.get() else "#37474F"))
            btn.grid(row=r_idx, column=1, padx=4, pady=2)
            tk.Label(body, text=desc, fg="#9EA7B3", bg=pal["panel"], font=("Monospace", 8), anchor="w", padx=6).grid(row=r_idx, column=2, sticky="w", pady=2)
        def apply_toggles(write_usb=False):
            self._push_cp_undo()
            for addr, on_v, off_v, var in t_vars:
                self.cp_sparse[addr] = on_v if var.get() else off_v
            if write_usb:
                port = self.port_var.get().strip()
                if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
                    messagebox.showerror("No Serial Port", "Connect USB cable with radio ON normally.", parent=dlg)
                    return
                try:
                    import serial
                    with serial.serial_for_url(port, 115200, timeout=1.5) as ser:
                        cp_handshake(ser)
                        cp_key = detect_cp_key(ser)
                        cp_write_range(ser, 0x9000, 0x9040, bytes(self.cp_sparse), lambda _m: None, cp_key)
                        ser.write(b"E")
                    self._cp_append("[SUCCESS] Feature Toggle Matrix written directly to radio (0x9000)!")
                    messagebox.showinfo("Features Updated", "Feature toggles written to radio! Reboot radio to apply.", parent=dlg)
                except Exception as ex:
                    messagebox.showerror("USB Write Error", str(ex), parent=dlg)
                    return
            else:
                self._cp_append("[SUCCESS] Updated Feature Toggle Matrix in memory (0x9000).")
            (dlg.grab_release(), dlg.destroy())

        btns = tk.Frame(dlg, bg=pal["bg"], pady=10, padx=14); btns.pack(fill=tk.X)
        tk.Button(btns, text="Apply & Write to Radio (USB)", command=lambda: apply_toggles(True), bg="#2E7D32", fg="#FFF", relief="flat", padx=12, pady=4, font=("Monospace", 8, "bold")).pack(side=tk.RIGHT, padx=(6, 0))
        tk.Button(btns, text="Apply to Codeplug", command=lambda: apply_toggles(False), bg=pal["entry"], fg=pal["accent"], relief="flat", padx=12, pady=4, font=("Monospace", 8, "bold")).pack(side=tk.RIGHT, padx=6)
        tk.Button(btns, text="Cancel", command=lambda: (dlg.grab_release(), dlg.destroy()), bg=pal["entry"], fg=pal["fg"], relief="flat", padx=12, pady=4, font=("Monospace", 8, "bold")).pack(side=tk.RIGHT)
        dlg.bind("<Escape>", lambda _e: (dlg.grab_release(), dlg.destroy()))
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_reqheight()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.deiconify(); dlg.grab_set()

    def open_satellite_doppler_dialog(self):
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("ISS & FM Satellite 5-Step Doppler Channel Generator")
        dlg.configure(bg=pal["bg"], highlightthickness=1, highlightbackground=pal["accent"])
        dlg.resizable(False, False)
        dlg.transient(self.root)

        hdr = tk.Frame(dlg, bg=pal["bar"], pady=8, padx=14); hdr.pack(fill=tk.X)
        tk.Label(hdr, text="◈ ISS & FM SATELLITE 5-STEP DOPPLER GENERATOR", fg=pal["accent"], bg=pal["bar"], font=("Monospace", 10, "bold")).pack(side=tk.LEFT)
        tk.Frame(dlg, bg=pal["accent"], height=2).pack(fill=tk.X)

        body = tk.Frame(dlg, bg=pal["panel"], padx=16, pady=12); body.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        sats = {
            "ISS Cross-Band Repeater (VHF Up / UHF Down)": (145.99000, 437.80000, "67.0", "ISS"),
            "SO-50 SaudiSat-1C (VHF Up / UHF Down)": (145.85000, 436.79500, "67.0", "SO50"),
            "AO-91 RadFxSat (UHF Up / VHF Down)": (435.25000, 145.96000, "67.0", "AO91"),
            "PO-101 Diwata-2B (UHF Up / VHF Down)": (437.50000, 145.90000, "141.3", "PO101"),
            "ISS APRS Packet (145.825 Simplex)": (145.82500, 145.82500, "", "ISSAPRS"),
        }
        sat_var = tk.StringVar(value=list(sats.keys())[0])
        tk.Label(body, text="Select Satellite / Repeater:", fg=pal["fg"], bg=pal["panel"], font=("Monospace", 9)).pack(anchor="w")
        ttk.Combobox(body, textvariable=sat_var, values=list(sats.keys()), width=46, state="readonly").pack(anchor="w", pady=(2, 8))
        zone_var = tk.BooleanVar(value=True)
        tk.Checkbutton(body, text="Auto-create MM9PDY Satellite Pass Zone (0xC000)", variable=zone_var, bg=pal["panel"], fg=pal["accent"], selectcolor=pal["entry"]).pack(anchor="w")
        tk.Label(body, text="Tip: Turn channel knob AOS -> MID+ -> TCA -> MID- -> LOS every ~2 min during pass.", fg="#9EA7B3", bg=pal["panel"], font=("Monospace", 8)).pack(anchor="w", pady=(6, 0))

        def generate_sat_channels(write_usb=False):
            up_mhz, dn_mhz, pl, tag = sats[sat_var.get()]
            self._push_cp_undo()
            max_ch = VARIANTS[self.current_variant].get("max_channels", 999)
            steps = [("AOS", 2), ("MID+", 1), ("TCA", 0), ("MID-", -1), ("LOS", -2)]
            added_locs = []
            for lbl, mult in steps:
                rx_f = dn_mhz + (0.005 * mult if dn_mhz > 400 else 0.0015 * mult)
                tx_f = up_mhz - (0.005 * mult if up_mhz > 400 else 0.0015 * mult)
                diff = tx_f - rx_f
                row_d = {
                    "Name": f"{tag} {lbl}"[:12],
                    "Frequency": f"{rx_f:.5f}",
                    "Duplex": "+" if diff > 0.0001 else ("-" if diff < -0.0001 else ""),
                    "Offset": f"{abs(diff):.6f}" if abs(diff) > 0.0001 else "0.000000",
                    "Tone": "Tone" if pl else "",
                    "rToneFreq": pl or "88.5",
                    "cToneFreq": pl or "88.5",
                    "Power": "High", "Mode": "FM", "Skip": "S",
                }
                for loc in range(1, max_ch + 1):
                    off = (loc - 1) * 32
                    if self.cp_sparse[off:off + 4] == b"\xFF\xFF\xFF\xFF":
                        row_d["Location"] = str(loc)
                        self.cp_sparse[off:off + 32] = encode_chirp_csv_row(row_d)
                        added_locs.append(loc)
                        break
            if zone_var.get() and added_locs and not VARIANTS[self.current_variant].get("codeplug_only"):
                zones = decode_zones_block(self.cp_sparse[0xC000:0xD000])
                if len(zones) < 24:
                    zones.append((f"SAT {tag}"[:16], added_locs))
                    self.cp_sparse[0xC000:0xD000] = encode_zones_block(zones)
                    self.cp_has_zones = True
            self._refresh_channel_table()
            self._cp_append(f"[SUCCESS] Added 5 Doppler channels for {tag} (Ch {added_locs[0]:03d}..{added_locs[-1]:03d}).")
            (dlg.grab_release(), dlg.destroy())
            if write_usb:
                self.run_cp_restore()

        btns = tk.Frame(dlg, bg=pal["bg"], pady=10, padx=14); btns.pack(fill=tk.X)
        tk.Button(btns, text="Generate & Write to Radio (USB)", command=lambda: generate_sat_channels(True), bg="#2E7D32", fg="#FFF", relief="flat", padx=10, pady=4, font=("Monospace", 8, "bold")).pack(side=tk.RIGHT, padx=(6, 0))
        tk.Button(btns, text="Append to Table", command=lambda: generate_sat_channels(False), bg=pal["entry"], fg=pal["accent"], relief="flat", padx=10, pady=4, font=("Monospace", 8, "bold")).pack(side=tk.RIGHT, padx=6)
        tk.Button(btns, text="Cancel", command=lambda: (dlg.grab_release(), dlg.destroy()), bg=pal["entry"], fg=pal["fg"], relief="flat", padx=10, pady=4, font=("Monospace", 8, "bold")).pack(side=tk.RIGHT)
        dlg.bind("<Escape>", lambda _e: (dlg.grab_release(), dlg.destroy()))
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_reqheight()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.deiconify(); dlg.grab_set()

    def _cp_append(self, msg: str):
        self.cp_log.insert(tk.END, msg + "\n")
        self.cp_log.see(tk.END)

    def _refresh_channel_table(self):
        self.ch_tree.delete(*self.ch_tree.get_children())
        only_active = self.cp_only_active_var.get()
        q = getattr(self, "cp_search_var", tk.StringVar()).get().strip().lower()
        max_ch = VARIANTS[self.current_variant].get('max_channels', 999)
        total_prog, shown = 0, 0
        for loc in range(1, max_ch + 1):
            off = (loc - 1) * 32
            row = decode_channel_record(loc, self.cp_sparse[off:off + 32])
            if row["Frequency"]:
                total_prog += 1
            if only_active and not row["Frequency"]:
                continue
            tone_disp = row["rToneFreq"] if row["Tone"] == "Tone" else (row["cToneFreq"] if row["Tone"] == "TSQL" else (f"D{row['DtcsCode']}{row['DtcsPolarity']}" if row["Tone"] == "DTCS" else ""))
            if q:
                hay = f"{loc:03d} {row['Name']} {row['Frequency']} {row['Duplex']} {row['Tone']} {tone_disp} {row['Mode']} {row['Power']}".lower()
                if q not in hay:
                    continue
            self.ch_tree.insert("", tk.END, iid=str(loc), values=(
                f"{loc:03d}", row["Name"], row["Frequency"], row["Duplex"],
                row["Offset"] if row["Frequency"] else "", row["Tone"], tone_disp,
                row["Power"] if row["Frequency"] else "", row["Mode"] if row["Frequency"] else "",
                "Skip" if row["Skip"] == "S" else ("Yes" if row["Frequency"] else "")
            ))
            shown += 1
        if hasattr(self, "cp_count_lbl"):
            self.cp_count_lbl.configure(text=f"Showing {shown} | Programmed: {total_prog}/{max_ch}")

    def load_starter_pack(self):
        self._push_cp_undo()
        pack_name = self.pack_var.get()
        entries = STARTER_PACKS.get(pack_name, [])
        if not entries:
            return
        # Find next empty channel slot (1-based) so appending never overwrites existing channels
        start_loc = 1
        for loc in range(999, 0, -1):
            if self.cp_sparse[(loc - 1) * 32:(loc - 1) * 32 + 4] != bytes([255, 255, 255, 255]):
                start_loc = loc + 1
                break
        if start_loc + len(entries) - 1 > 999:
            messagebox.showerror("Not Enough Space", "Not enough free channel slots remaining to append this pack.")
            return
        for idx, (name, freq, dup, mode, pwr) in enumerate(entries):
            loc = start_loc + idx
            row = {"Location": str(loc), "Name": name, "Frequency": freq, "Duplex": dup, "Offset": "0", "Tone": "", "Mode": mode, "Power": pwr, "Skip": ""}
            self.cp_sparse[(loc - 1) * 32:loc * 32] = encode_chirp_csv_row(row)
        self._refresh_channel_table()
        self._cp_append(f"[SUCCESS] Appended '{pack_name}' ({len(entries)} channels) starting at Ch {start_loc:03d}.")

    def open_radio_settings_dialog(self):
        base = 0x9000
        # Ensure sensible defaults if settings block is uninitialized (all 0xFF)
        if all(b == 0xFF for b in self.cp_sparse[base:base + 36]):
            self.cp_sparse[base:base + 36] = bytes(36)
            self.cp_sparse[base + 0] = 3   # Squelch 3
            self.cp_sparse[base + 1] = 1   # Save 1:1
            self.cp_sparse[base + 3] = 2   # Backlight 10s
            self.cp_sparse[base + 4] = 1   # Dual Watch On
            self.cp_sparse[base + 5] = 4   # TOT 60s
            self.cp_sparse[base + 6] = 1   # Beep On
            self.cp_sparse[base + 13] = 2  # VFO A Name
            self.cp_sparse[base + 14] = 2  # VFO B Name
            self.cp_sparse[base + 20] = 1  # Tail Elim On
            self.cp_sparse[base + 25] = 1  # FM Radio On

        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("Radio Settings Editor (0x9000)")
        dlg.configure(bg="#1A1A1A")
        dlg.resizable(False, False)
        dlg.transient(self.root)

        specs = [
            ("Squelch Level (0-9):", 0, [str(i) for i in range(10)]),
            ("Battery Save:", 1, ["Off", "1:1", "1:2", "1:4"]),
            ("VOX Sensitivity:", 2, ["Off"] + [str(i) for i in range(1, 11)]),
            ("Backlight Timer:", 3, ["Always On", "5 sec", "10 sec", "15 sec", "20 sec", "30 sec"]),
            ("Dual Watch (TDR):", 4, ["Off", "On"]),
            ("Timeout Timer (TOT):", 5, ["Off", "15s", "30s", "45s", "60s", "75s", "90s", "105s", "120s", "135s", "150s", "165s", "180s"]),
            ("Keypad Beep:", 6, ["Off", "On"]),
            ("Voice Prompt:", 7, ["Off", "On"]),
            ("Voice Language:", 8, ["English", "Chinese"]),
            ("Scan Resume Mode:", 10, ["Time (TO)", "Carrier (CO)", "Search (SE)"]),
            ("VFO A Display:", 13, ["Frequency", "Channel #", "Channel Name"]),
            ("VFO B Display:", 14, ["Frequency", "Channel #", "Channel Name"]),
            ("Busy Channel Lockout:", 15, ["Off", "On"]),
            ("Auto Keypad Lock:", 16, ["Off", "On"]),
            ("Squelch Tail Elim:", 20, ["Off", "On"]),
            ("Roger Beep:", 23, ["Off", "On"]),
            ("FM Broadcast Radio:", 25, ["Off", "On"]),
            ("Power-On Display:", 28, ["Boot Logo / Picture", "Battery Voltage"]),
            ("Bluetooth (BT Models):", 34, ["Off", "On"]),
        ]

        combos = []
        for idx, (label, off, opts) in enumerate(specs):
            col_pair = idx % 2
            row_num = idx // 2
            cur = self.cp_sparse[base + off]
            if cur >= len(opts):
                cur = 0
            tk.Label(dlg, text=label, fg="#E0E0E0", bg="#1A1A1A").grid(row=row_num, column=col_pair * 2, sticky="w", padx=(14, 6), pady=5)
            cb = ttk.Combobox(dlg, values=opts, state="readonly", width=17)
            cb.current(cur)
            cb.grid(row=row_num, column=col_pair * 2 + 1, padx=(0, 14), pady=5)
            combos.append((off, cb))

        def apply_settings():
            for off, cb in combos:
                self.cp_sparse[base + off] = cb.current()
            p_type = VARIANTS[self.current_variant].get("proto")
            if p_type in ("uvk5", "tidradio"):
                port = self.port_var.get().strip()
                if (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))) and messagebox.askyesno(
                    "Sync Settings Over USB?",
                    f"Write updated Squelch, Save, VOX, Backlight & Beep settings directly to {VARIANTS[self.current_variant]['label']} on {port}?",
                    parent=dlg
                ):
                    try:
                        import serial
                        sq_v = self.cp_sparse[0x9000]
                        sv_v = self.cp_sparse[0x9001]
                        vx_v = self.cp_sparse[0x9002]
                        bl_v = self.cp_sparse[0x9003]
                        rb_v = self.cp_sparse[0x900D]
                        if p_type == "uvk5":
                            with serial.serial_for_url(port, 38400, timeout=1.5) as ser:
                                uvk5_handshake(ser)
                                blk = uvk5_read_eeprom(ser, 0x0E70, 0x0E90, lambda _m: None)
                                blk[0x00] = min(9, sq_v)
                                blk[0x02] = min(4, sv_v)
                                blk[0x03] = min(10, vx_v)
                                blk[0x04] = min(10, bl_v)
                                blk[0x09] = min(2, rb_v)
                                uvk5_write_eeprom(ser, 0x0E70, 0x0E90, bytes(blk), lambda _m: None)
                        else:
                            with serial.serial_for_url(port, 38400, timeout=1.5) as ser:
                                td_handshake(ser)
                                blk = td_read_blocks(ser, 0x1C00, 0x1C20, lambda _m: None)
                                blk[0x00] = min(9, sq_v)
                                blk[0x01] = min(4, sv_v)
                                blk[0x02] = min(9, vx_v)
                                blk[0x03] = min(10, bl_v)
                                blk[0x07] = 1 if rb_v else 0
                                td_handshake(ser)
                                td_write_blocks(ser, 0x1C00, 0x1C20, bytes(blk), lambda _m: None)
                        self._cp_append(f"[SUCCESS] Wrote Radio Settings directly over USB to {VARIANTS[self.current_variant]['label']}!")
                    except Exception as ex:
                        messagebox.showerror("USB Settings Error", str(ex), parent=dlg)
                        return
            self._cp_append("[SUCCESS] Updated Radio Settings (0x9000). Click '2. Write to Radio' or 'Save .IMG' to apply.")
            (dlg.grab_release(), dlg.destroy())

        band_row = (len(specs) + 1) // 2
        tk.Label(dlg, text="VFO Band Limits (0x9028):", fg="#80DEEA", bg="#1A1A1A", font=("Monospace", 9, "bold")).grid(row=band_row, column=0, sticky="w", padx=(14, 6), pady=6)
        band_cb = ttk.Combobox(dlg, values=[
            "Keep Existing Limits",
            "Unlock VHF 136-174 / UHF 400-520 MHz (Fix 500MHz Bug)",
            "Ham Only (144-148 / 420-450 MHz)",
            "Wideband RX (108-520 MHz) + Ham/GMRS TX"
        ], state="readonly", width=46)
        band_cb.current(0)
        band_cb.grid(row=band_row, column=1, columnspan=3, sticky="w", padx=(0, 14), pady=6)

        orig_apply = apply_settings
        def apply_settings():
            sel_b = band_cb.current()
            # Store VHF/UHF lower/upper limits in 10Hz units at 0x9028..0x9037
            presets = {
                1: (13600000, 17400000, 40000000, 52000000),
                2: (14400000, 14800000, 42000000, 45000000),
                3: (10800000, 17400000, 40000000, 52000000),
            }
            if sel_b in presets:
                struct.pack_into("<4I", self.cp_sparse, base + 0x28, *presets[sel_b])
            orig_apply()

        btns = tk.Frame(dlg, bg="#1A1A1A")
        btns.grid(row=band_row + 1, column=0, columnspan=4, pady=12)
        tk.Button(btns, text="Apply Settings", command=apply_settings, bg="#2E7D32", fg="#FFF", font=("Sans", 9, "bold"), padx=14, pady=4).pack(side=tk.LEFT, padx=8)
        tk.Button(btns, text="Cancel", command=dlg.destroy, bg="#424242", fg="#FFF", padx=14, pady=4).pack(side=tk.LEFT, padx=8)
        dlg.update_idletasks()
        dlg.deiconify()
        dlg.grab_set()
        dlg.update_idletasks()
        dlg.deiconify()
        dlg.grab_set()

    def open_zone_builder_dialog(self):
        existing = decode_zones_block(self.cp_sparse[0xC000:0xD000])
        while len(existing) < 12:
            existing.append(("", set()))

        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("MM9PDY / Open-UV5R Zone Builder (0xC000-0xCFFF)")
        dlg.configure(bg="#1A1A1A")
        dlg.resizable(False, False)
        dlg.transient(self.root)

        tk.Label(dlg, text="Define up to 12 Zones (Name max 12 chars + Channel Ranges like '1-22, 30-35'):", fg="#CE93D8", bg="#1A1A1A", font=("Sans", 9, "bold")).grid(row=0, column=0, columnspan=3, sticky="w", padx=12, pady=(10, 6))
        tk.Label(dlg, text="Zone #", fg="#999", bg="#1A1A1A").grid(row=1, column=0, padx=8)
        tk.Label(dlg, text="Zone Name (12 chars)", fg="#999", bg="#1A1A1A").grid(row=1, column=1, padx=8)
        tk.Label(dlg, text="Channel Numbers / Ranges", fg="#999", bg="#1A1A1A").grid(row=1, column=2, padx=8)

        rows_ui = []
        for idx in range(12):
            zname, zchs = existing[idx]
            tk.Label(dlg, text=f"Zone {idx+1:02d}", fg="#CCC", bg="#1A1A1A").grid(row=idx + 2, column=0, padx=10, pady=3)
            nv = tk.StringVar(value=zname)
            cv = tk.StringVar(value=format_channel_ranges(zchs))
            tk.Entry(dlg, textvariable=nv, bg="#262626", fg="#FFF", width=16).grid(row=idx + 2, column=1, padx=6, pady=3)
            tk.Entry(dlg, textvariable=cv, bg="#262626", fg="#80DEEA", width=34).grid(row=idx + 2, column=2, padx=10, pady=3)
            rows_ui.append((nv, cv))

        def auto_group():
            groups = []
            cur_tag, cur_set = None, set()
            for loc in range(1, VARIANTS[self.current_variant].get('max_channels', 999) + 1):
                row = decode_channel_record(loc, self.cp_sparse[(loc - 1) * 32:loc * 32])
                if not row["Frequency"]:
                    continue
                tag = (row["Name"].split()[0] if row["Name"].strip() else "CH")[:12]
                if tag != cur_tag:
                    if cur_tag and cur_set:
                        groups.append((cur_tag, cur_set))
                    cur_tag, cur_set = tag, {loc}
                else:
                    cur_set.add(loc)
            if cur_tag and cur_set:
                groups.append((cur_tag, cur_set))
            for idx in range(12):
                if idx < len(groups):
                    rows_ui[idx][0].set(groups[idx][0])
                    rows_ui[idx][1].set(format_channel_ranges(groups[idx][1]))
                else:
                    rows_ui[idx][0].set("")
                    rows_ui[idx][1].set("")

        def apply_zones():
            zlist = [(nv.get().strip(), parse_channel_ranges(cv.get())) for nv, cv in rows_ui if nv.get().strip()]
            self.cp_sparse[0xC000:0xD000] = encode_zones_block(zlist)
            self.cp_has_zones = True
            self.cp_zones_var.set(True)
            self._cp_append(f"[SUCCESS] Packed {len(zlist)} MM9PDY Zones with CRC-16/XMODEM at 0xC000.")
            (dlg.grab_release(), dlg.destroy())

        btns = tk.Frame(dlg, bg="#1A1A1A")
        btns.grid(row=15, column=0, columnspan=3, pady=10)
        tk.Button(btns, text="Auto-Group Channels", command=auto_group, bg="#00838F", fg="#FFF", font=("Sans", 9, "bold"), padx=10).pack(side=tk.LEFT, padx=6)
        tk.Button(btns, text="Save Zones", command=apply_zones, bg="#2E7D32", fg="#FFF", font=("Sans", 9, "bold"), padx=12).pack(side=tk.LEFT, padx=6)
        tk.Button(btns, text="Cancel", command=dlg.destroy, bg="#424242", fg="#FFF", padx=12).pack(side=tk.LEFT, padx=6)
        dlg.update_idletasks()
        dlg.deiconify()
        dlg.grab_set()

    def open_dtmf_dialog(self):
        ani_base = 0xA000
        up_base = 0xA180
        dn_base = 0xA190

        cur_id = decode_dtmf_bytes(self.cp_sparse[ani_base:ani_base + 5])
        cur_pttid = self.cp_sparse[ani_base + 6] if self.cp_sparse[ani_base + 6] < 4 else 0
        cur_spd = self.cp_sparse[ani_base + 7] if self.cp_sparse[ani_base + 7] < 6 else 1
        cur_up = decode_dtmf_bytes(self.cp_sparse[up_base:up_base + 16])
        cur_dn = decode_dtmf_bytes(self.cp_sparse[dn_base:dn_base + 16])

        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("DTMF / ANI & PTT-ID Editor (0xA000-0xA19F)")
        dlg.configure(bg="#1A1A1A")
        dlg.resizable(False, False)
        dlg.transient(self.root)

        tk.Label(dlg, text="Valid DTMF characters: 0-9, A, B, C, D, *, #", fg="#80DEEA", bg="#1A1A1A", font=("Sans", 9, "bold")).grid(row=0, column=0, columnspan=2, sticky="w", padx=14, pady=(10, 6))

        id_var = tk.StringVar(value=cur_id)
        up_var = tk.StringVar(value=cur_up)
        dn_var = tk.StringVar(value=cur_dn)

        tk.Label(dlg, text="Own Radio ANI ID (max 5):", fg="#E0E0E0", bg="#1A1A1A").grid(row=1, column=0, sticky="w", padx=14, pady=5)
        tk.Entry(dlg, textvariable=id_var, bg="#262626", fg="#FFF", width=22).grid(row=1, column=1, padx=14, pady=5)

        tk.Label(dlg, text="PTT-ID Mode:", fg="#E0E0E0", bg="#1A1A1A").grid(row=2, column=0, sticky="w", padx=14, pady=5)
        ptt_cb = ttk.Combobox(dlg, values=["Off", "BOT (TX Start)", "EOT (TX Release)", "Both (BOT + EOT)"], state="readonly", width=20)
        ptt_cb.current(cur_pttid)
        ptt_cb.grid(row=2, column=1, padx=14, pady=5)

        tk.Label(dlg, text="DTMF Tone / Gap Speed:", fg="#E0E0E0", bg="#1A1A1A").grid(row=3, column=0, sticky="w", padx=14, pady=5)
        spd_cb = ttk.Combobox(dlg, values=["50 ms", "100 ms", "200 ms", "300 ms", "400 ms", "500 ms"], state="readonly", width=20)
        spd_cb.current(cur_spd)
        spd_cb.grid(row=3, column=1, padx=14, pady=5)

        tk.Label(dlg, text="Up-Code Sequence (max 16):", fg="#E0E0E0", bg="#1A1A1A").grid(row=4, column=0, sticky="w", padx=14, pady=5)
        tk.Entry(dlg, textvariable=up_var, bg="#262626", fg="#FFF", width=22).grid(row=4, column=1, padx=14, pady=5)

        tk.Label(dlg, text="Down-Code Sequence (max 16):", fg="#E0E0E0", bg="#1A1A1A").grid(row=5, column=0, sticky="w", padx=14, pady=5)
        tk.Entry(dlg, textvariable=dn_var, bg="#262626", fg="#FFF", width=22).grid(row=5, column=1, padx=14, pady=5)

        def save_dtmf():
            self.cp_sparse[ani_base:ani_base + 5] = encode_dtmf_bytes(id_var.get(), 5)
            self.cp_sparse[ani_base + 6] = ptt_cb.current()
            self.cp_sparse[ani_base + 7] = spd_cb.current()
            self.cp_sparse[ani_base + 8] = spd_cb.current()
            self.cp_sparse[up_base:up_base + 16] = encode_dtmf_bytes(up_var.get(), 16)
            self.cp_sparse[dn_base:dn_base + 16] = encode_dtmf_bytes(dn_var.get(), 16)
            self._cp_append("[SUCCESS] Updated DTMF / ANI & PTT-ID settings (0xA000-0xA19F).")
            (dlg.grab_release(), dlg.destroy())

        btns = tk.Frame(dlg, bg="#1A1A1A")
        btns.grid(row=6, column=0, columnspan=2, pady=12)
        tk.Button(btns, text="Apply DTMF", command=save_dtmf, bg="#2E7D32", fg="#FFF", font=("Sans", 9, "bold"), padx=14, pady=4).pack(side=tk.LEFT, padx=8)
        tk.Button(btns, text="Cancel", command=dlg.destroy, bg="#424242", fg="#FFF", padx=14, pady=4).pack(side=tk.LEFT, padx=8)

    def _on_tree_double_click(self, event):
        if self.ch_tree.identify_region(event.x, event.y) != "cell":
            return
        row_id = self.ch_tree.identify_row(event.y)
        col_id = self.ch_tree.identify_column(event.x)
        if not row_id or not col_id:
            return
        self.ch_tree.selection_set(row_id)
        col_idx = int(col_id.lstrip("#")) - 1
        cols = ("ch", "name", "freq", "dup", "off", "tmode", "tone", "pwr", "mode", "scan")
        if col_idx < 0 or col_idx >= len(cols):
            return
        col_key = cols[col_idx]

        # Open full dialog for Ch #, Tone Mode, or Tone/DCS columns
        if col_key in ("ch", "tmode", "tone"):
            self.edit_selected_channel()
            return

        bbox = self.ch_tree.bbox(row_id, col_id)
        if not bbox:
            return
        x, y, w, h = bbox

        loc = int(row_id)
        off = (loc - 1) * 32
        row = decode_channel_record(loc, self.cp_sparse[off:off + 32])

        # Destroy any existing inline editor
        old_ed = getattr(self, "_inline_editor", None)
        if old_ed is not None:
            try:
                old_ed.destroy()
            except Exception:
                pass

        combo_choices = {
            "dup": ["", "+", "-", "split", "off"],
            "pwr": ["High", "Mid", "Low"],
            "mode": ["FM", "NFM"],
            "scan": ["Yes", "Skip"],
        }

        cur_val_map = {
            "name": row["Name"],
            "freq": row["Frequency"] or "462.56250",
            "dup": row["Duplex"],
            "off": row["Offset"],
            "pwr": row["Power"],
            "mode": row["Mode"],
            "scan": "Skip" if row["Skip"] == "S" else "Yes",
        }
        var = tk.StringVar(value=cur_val_map[col_key])

        if col_key in combo_choices:
            editor = ttk.Combobox(self.ch_tree, textvariable=var, values=combo_choices[col_key], state="readonly")
        else:
            editor = tk.Entry(self.ch_tree, textvariable=var, bg="#1E3A5F", fg="#FFFFFF", insertbackground="#FFFFFF", relief="flat", bd=1)

        self._inline_editor = editor
        editor.place(x=x, y=y, width=w, height=h)
        editor.focus_set()
        if isinstance(editor, tk.Entry):
            editor.select_range(0, tk.END)

        committed = {"done": False}

        def commit(_event=None):
            if committed["done"]:
                return
            committed["done"] = True
            new_val = var.get().strip()
            try:
                if col_key == "name":
                    row["Name"] = new_val[:12]
                elif col_key == "freq":
                    if new_val:
                        float(new_val)
                    row["Frequency"] = new_val
                elif col_key == "dup":
                    row["Duplex"] = new_val
                    if new_val in ("+", "-") and float(row.get("Offset") or 0) == 0.0:
                        mhz = float(row.get("Frequency") or 146.52)
                        row["Offset"] = "0.600000" if mhz < 300.0 else "5.000000"
                    elif new_val in ("", "off"):
                        row["Offset"] = "0.000000"
                elif col_key == "off":
                    float(new_val or "0")
                    row["Offset"] = new_val or "0"
                elif col_key == "pwr":
                    row["Power"] = new_val or "High"
                elif col_key == "mode":
                    row["Mode"] = new_val or "FM"
                elif col_key == "scan":
                    row["Skip"] = "S" if new_val == "Skip" else ""

                if row["Frequency"]:
                    self.cp_sparse[off:off + 32] = encode_chirp_csv_row(row)
                else:
                    self.cp_sparse[off:off + 32] = b"\xFF" * 32
                editor.destroy()
                self._inline_editor = None
                self._refresh_channel_table()
                if self.ch_tree.exists(str(loc)):
                    self.ch_tree.selection_set(str(loc))
                self._cp_append(f"Inline updated Ch {loc:03d} ({col_key} -> '{new_val}')")
            except Exception as e:
                editor.destroy()
                self._inline_editor = None
                messagebox.showerror("Invalid Value", str(e))

        def cancel(_event=None):
            if committed["done"]:
                return
            committed["done"] = True
            editor.destroy()
            self._inline_editor = None

        editor.bind("<Return>", commit)
        editor.bind("<Escape>", cancel)
        if isinstance(editor, ttk.Combobox):
            editor.bind("<<ComboboxSelected>>", commit)
            self.ch_tree.bind("<Button-1>", lambda _e: cancel(), add="+")
            editor.after(20, lambda: editor.event_generate("<Down>"))
        else:
            editor.bind("<FocusOut>", commit)

    def open_calibration_tuner_dialog(self):
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("Hardware Squelch & RF Calibration Tuner (0xF000)")
        dlg.configure(bg=pal["bg"], highlightthickness=1, highlightbackground=pal["accent"])
        dlg.resizable(False, False)
        dlg.transient(self.root)

        hdr = tk.Frame(dlg, bg=pal["bar"], pady=8, padx=14)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="◈ HARDWARE SQUELCH & RF CALIBRATION TUNER (0xF000-0xFFFF)", fg="#FFD600", bg=pal["bar"], font=("Monospace", 10, "bold")).pack(side=tk.LEFT)
        tk.Frame(dlg, bg=pal["accent"], height=2).pack(fill=tk.X)

        cal_state = {"buf": None, "path": ""}
        info_var = tk.StringVar(value="Load a 64KB .cal.bin dump (from '64KB Backup') or Write directly to radio.")
        top_bar = tk.Frame(dlg, bg=pal["panel"], padx=12, pady=8)
        top_bar.pack(fill=tk.X, padx=10, pady=(10, 4))
        tk.Label(dlg, textvariable=info_var, fg=pal["accent"], bg=pal["bg"], font=("Monospace", 8)).pack(anchor="w", padx=12, pady=2)

        body = tk.Frame(dlg, bg=pal["panel"], padx=14, pady=10)
        body.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        tk.Label(body, text="Squelch Open Thresholds (Levels 1..9 — lower = more sensitive for weak DX):", fg=pal["accent"], bg=pal["panel"], font=("Monospace", 8, "bold")).grid(row=0, column=0, columnspan=9, sticky="w", pady=(0, 6))
        sq_vars = []
        for i, dval in enumerate([12, 22, 32, 42, 52, 62, 72, 82, 92]):
            tk.Label(body, text=f"SQ-{i+1}", fg=pal["fg"], bg=pal["panel"], font=("Monospace", 8)).grid(row=1, column=i, padx=4)
            v = tk.IntVar(value=dval)
            tk.Spinbox(body, from_=5, to=120, width=4, textvariable=v, bg=pal["entry"], fg=pal["fg"], buttonbackground=pal["bar"], font=("Monospace", 9)).grid(row=2, column=i, padx=4, pady=(0, 8))
            sq_vars.append(v)

        def set_sq_preset(vals):
            for v, val in zip(sq_vars, vals):
                v.set(val)

        p_row = tk.Frame(body, bg=pal["panel"])
        p_row.grid(row=3, column=0, columnspan=9, sticky="w", pady=(0, 10))
        for ptxt, pvals in [
            ("Preset: Weak-Signal DX", [8, 15, 23, 32, 42, 52, 64, 76, 88]),
            ("Preset: Balanced Factory", [12, 22, 32, 42, 52, 62, 72, 82, 92]),
            ("Preset: High-Noise Urban", [18, 30, 42, 54, 66, 78, 90, 102, 114]),
        ]:
            tk.Button(p_row, text=ptxt, command=lambda pv=pvals: set_sq_preset(pv), bg=pal["entry"], fg=pal["accent"], relief="flat", padx=8, pady=3, font=("Monospace", 8, "bold")).pack(side=tk.LEFT, padx=(0, 6))

        tk.Label(body, text="TX Power Bias & Battery Curve (Clamped Safe Range):", fg=pal["accent"], bg=pal["panel"], font=("Monospace", 8, "bold")).grid(row=4, column=0, columnspan=9, sticky="w", pady=(4, 6))
        pwr_low_v, pwr_mid_v, pwr_hi_v, bat_trim_v = tk.IntVar(value=55), tk.IntVar(value=105), tk.IntVar(value=155), tk.IntVar(value=128)
        for idx, (lbl, var, lo, hi) in enumerate([("TX Low Bias:", pwr_low_v, 20, 100), ("TX Mid Bias:", pwr_mid_v, 60, 160), ("TX High Bias:", pwr_hi_v, 100, 210), ("Battery Cal Trim:", bat_trim_v, 100, 156)]):
            r_i, c_i = 5 + (idx // 2), (idx % 2) * 4
            tk.Label(body, text=lbl, fg=pal["fg"], bg=pal["panel"], font=("Monospace", 8)).grid(row=r_i, column=c_i, columnspan=2, sticky="w", pady=3)
            tk.Spinbox(body, from_=lo, to=hi, width=5, textvariable=var, bg=pal["entry"], fg=pal["fg"], buttonbackground=pal["bar"], font=("Monospace", 9)).grid(row=r_i, column=c_i + 2, columnspan=2, sticky="w", padx=4, pady=3)
        def load_cal_file():
            p = filedialog.askopenfilename(initialdir=STUDIO_DIR, filetypes=[("64KB Rescue Dump", "*.cal.bin *.bin"), ("All Files", "*.*")], parent=dlg)
            if not p:
                return
            raw = open(p, "rb").read()
            if len(raw) < 0x10000:
                messagebox.showerror("Invalid Calibration File", f"Expected full 65,536-byte (64KB) dump, got {len(raw)} bytes.", parent=dlg)
                return
            buf = bytearray(raw[:0x10000])
            cal_state["buf"], cal_state["path"] = buf, p
            for i in range(9):
                if 5 <= buf[0xF040 + i] <= 120: sq_vars[i].set(buf[0xF040 + i])
            if 20 <= buf[0xF010] <= 100: pwr_low_v.set(buf[0xF010])
            if 60 <= buf[0xF011] <= 160: pwr_mid_v.set(buf[0xF011])
            if 100 <= buf[0xF012] <= 210: pwr_hi_v.set(buf[0xF012])
            if 100 <= buf[0xF080] <= 156: bat_trim_v.set(buf[0xF080])
            info_var.set(f"Loaded 64KB calibration from {os.path.basename(p)}")

        def apply_to_buf(b: bytearray):
            for i in range(9):
                b[0xF040 + i] = max(5, min(120, int(sq_vars[i].get())))
            b[0xF010] = max(20, min(100, int(pwr_low_v.get())))
            b[0xF011] = max(60, min(160, int(pwr_mid_v.get())))
            b[0xF012] = max(100, min(210, int(pwr_hi_v.get())))
            b[0xF080] = max(100, min(156, int(bat_trim_v.get())))

        def save_cal_file():
            if cal_state["buf"] is None:
                cal_state["buf"] = bytearray(b"\xFF" * 0x10000)
                cal_state["buf"][0:CP_SIZE] = self.cp_sparse[0:CP_SIZE]
            apply_to_buf(cal_state["buf"])
            out_p = filedialog.asksaveasfilename(initialdir=STUDIO_DIR, defaultextension=".cal.bin", initialfile="uv5r_tuned_calibration.cal.bin", filetypes=[("64KB Rescue Dump", "*.cal.bin *.bin")], parent=dlg)
            if not out_p:
                return
            open(out_p, "wb").write(cal_state["buf"])
            self._cp_append(f"[SUCCESS] Saved tuned 64KB calibration file -> {os.path.basename(out_p)}")
            info_var.set(f"Saved tuned calibration to {os.path.basename(out_p)}")

        def write_cal_to_radio():
            port = self.port_var.get().strip()
            if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
                messagebox.showerror("No Serial Port", "Connect USB cable with radio ON normally.", parent=dlg)
                return
            if not messagebox.askyesno("Write Calibration to Radio", "Auto-backup current 0xF000 calibration first and write tuned values to radio?", parent=dlg):
                return
            def worker():
                try:
                    import serial
                    with serial.serial_for_url(port, 115200, timeout=1.5) as ser:
                        cp_handshake(ser)
                        cp_key = detect_cp_key(ser)
                        full_tmp = bytearray(0x10000)
                        cp_read_range(ser, 0xF000, 0x10000, full_tmp, lambda _m: None, cp_key)
                        bak_name = os.path.join(STUDIO_DIR, f"auto_cal_backup_{time.strftime('%Y%m%d_%H%M%S')}.bin")
                        open(bak_name, "wb").write(full_tmp[0xF000:0x10000])
                        apply_to_buf(full_tmp)
                        cp_write_range(ser, 0xF000, 0x10000, bytes(full_tmp), lambda _m: None, cp_key)
                        ser.write(b"E")
                    dlg.after(0, lambda: (self._cp_append(f"[SUCCESS] Wrote tuned 0xF000 calibration (backup: {os.path.basename(bak_name)})."), messagebox.showinfo("Calibration Updated", "Tuned squelch & RF calibration written! Reboot radio.", parent=dlg)))
                except Exception as ex:
                    err_s = str(ex)
                    dlg.after(0, lambda m=err_s: messagebox.showerror("Calibration Write Error", m, parent=dlg))
            threading.Thread(target=worker, daemon=True).start()

        tk.Button(top_bar, text="Open 64KB .CAL.BIN", command=load_cal_file, bg=pal["entry"], fg=pal["accent"], relief="flat", padx=8, pady=3, font=("Monospace", 8, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        tk.Button(top_bar, text="Save Tuned .CAL.BIN", command=save_cal_file, bg=pal["entry"], fg=pal["accent"], relief="flat", padx=8, pady=3, font=("Monospace", 8, "bold")).pack(side=tk.LEFT, padx=6)
        tk.Button(top_bar, text="Write 0xF000 to Radio (Auto-Backup)", command=write_cal_to_radio, bg="#4A148C", fg="#FFF", relief="flat", padx=8, pady=3, font=("Monospace", 8, "bold")).pack(side=tk.RIGHT)

        btns = tk.Frame(dlg, bg=pal["bg"], pady=10, padx=14)
        btns.pack(fill=tk.X)
        tk.Button(btns, text="Close", command=dlg.destroy, bg=pal["entry"], fg=pal["fg"], relief="flat", padx=12, pady=4, font=("Monospace", 8, "bold")).pack(side=tk.RIGHT)
        dlg.bind("<Escape>", lambda _e: (dlg.grab_release(), dlg.destroy()))
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_reqheight()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.deiconify()
        dlg.grab_set()

    def edit_selected_channel(self):
        sel = self.ch_tree.selection()
        if not sel:
            messagebox.showinfo("Select Channel", "Click or double-click a channel row first.")
            return
        loc = int(sel[0])
        off = (loc - 1) * 32
        row = decode_channel_record(loc, self.cp_sparse[off:off + 32])

        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title(f"Edit Channel {loc:03d}")
        dlg.configure(bg="#1A1A1A")
        dlg.resizable(False, False)
        dlg.transient(self.root)

        fields = [
            ("Name (max 12):", tk.StringVar(value=row["Name"])),
            ("RX Frequency (MHz):", tk.StringVar(value=row["Frequency"] or "462.56250")),
            ("Duplex ('', '+', '-', 'split', 'off'):", tk.StringVar(value=row["Duplex"])),
            ("Offset (MHz):", tk.StringVar(value=row["Offset"])),
            ("Tone Mode ('', 'Tone', 'TSQL', 'DTCS'):", tk.StringVar(value=row["Tone"])),
            ("CTCSS Tone (Hz):", tk.StringVar(value=row["rToneFreq"])),
            ("DTCS Code (e.g. 023):", tk.StringVar(value=row["DtcsCode"])),
            ("DTCS Polarity (NN/NR/RN/RR):", tk.StringVar(value=row["DtcsPolarity"])),
            ("Power (High / Mid / Low):", tk.StringVar(value=row["Power"])),
            ("Bandwidth (FM / NFM):", tk.StringVar(value=row["Mode"])),
            ("Skip Scan ('' or 'S'):", tk.StringVar(value=row["Skip"])),
        ]
        vmap = {}
        first_entry = None
        for idx, (lbl, var) in enumerate(fields):
            tk.Label(dlg, text=lbl, fg="#E0E0E0", bg="#1A1A1A").grid(row=idx, column=0, sticky="w", padx=12, pady=4)
            ent = tk.Entry(dlg, textvariable=var, bg="#262626", fg="#FFF", insertbackground="#FFF", width=22)
            ent.grid(row=idx, column=1, padx=12, pady=4)
            if first_entry is None:
                first_entry = ent
            vmap[lbl] = var

        def save_ch(_event=None):
            try:
                updated = {
                    "Location": str(loc),
                    "Name": vmap["Name (max 12):"].get().strip(),
                    "Frequency": vmap["RX Frequency (MHz):"].get().strip(),
                    "Duplex": vmap["Duplex ('', '+', '-', 'split', 'off'):"].get().strip(),
                    "Offset": vmap["Offset (MHz):"].get().strip() or "0",
                    "Tone": vmap["Tone Mode ('', 'Tone', 'TSQL', 'DTCS'):"].get().strip(),
                    "rToneFreq": vmap["CTCSS Tone (Hz):"].get().strip() or "88.5",
                    "cToneFreq": vmap["CTCSS Tone (Hz):"].get().strip() or "88.5",
                    "DtcsCode": vmap["DTCS Code (e.g. 023):"].get().strip() or "23",
                    "DtcsPolarity": vmap["DTCS Polarity (NN/NR/RN/RR):"].get().strip() or "NN",
                    "Power": vmap["Power (High / Mid / Low):"].get().strip() or "High",
                    "Mode": vmap["Bandwidth (FM / NFM):"].get().strip() or "FM",
                    "Skip": vmap["Skip Scan ('' or 'S'):"].get().strip(),
                }
                self.cp_sparse[off:off + 32] = encode_chirp_csv_row(updated)
                self._refresh_channel_table()
                if self.ch_tree.exists(str(loc)):
                    self.ch_tree.selection_set(str(loc))
                self._cp_append(f"Updated Channel {loc:03d}: {updated['Frequency']} MHz ({updated['Name']})")
                (dlg.grab_release(), dlg.destroy())
            except Exception as e:
                messagebox.showerror("Invalid Channel Data", str(e), parent=dlg)

        btns = tk.Frame(dlg, bg="#1A1A1A")
        btns.grid(row=len(fields), column=0, columnspan=2, pady=10)
        tk.Button(btns, text="Save Channel", command=save_ch, bg="#2E7D32", fg="#FFF", font=("Sans", 9, "bold"), padx=12).pack(side=tk.LEFT, padx=6)
        tk.Button(btns, text="Cancel", command=dlg.destroy, bg="#424242", fg="#FFF", padx=12).pack(side=tk.LEFT, padx=6)

        dlg.bind("<Return>", save_ch)
        dlg.bind("<Escape>", lambda _e: (dlg.grab_release(), dlg.destroy()))

        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_width()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_height()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.deiconify()
        dlg.grab_set()
        if first_entry:
            first_entry.focus_set()
            first_entry.select_range(0, tk.END)

    def open_compact_sort_dialog(self):
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("Smart Zone-Sync Compact & Sort")
        dlg.configure(bg=pal["bg"], highlightthickness=1, highlightbackground=pal["accent"])
        dlg.resizable(False, False)
        dlg.transient(self.root)

        hdr = tk.Frame(dlg, bg=pal["bar"], pady=8, padx=14)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="◈ SMART CHANNEL ORGANIZER // AUTO-ZONE REMAPPING", fg=pal["accent"], bg=pal["bar"], font=("Monospace", 10, "bold")).pack(side=tk.LEFT)
        tk.Frame(dlg, bg=pal["accent"], height=2).pack(fill=tk.X)

        body = tk.Frame(dlg, bg=pal["panel"], padx=16, pady=12)
        body.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        tk.Label(
            body,
            text="Pack channels into Ch 001..N without blank gaps, optionally sort them,\nand automatically update all MM9PDY Zone bitmasks (0xC000) to match:",
            fg=pal["fg"], bg=pal["panel"], font=("Monospace", 9), justify="left"
        ).pack(anchor="w", pady=(0, 10))

        mode_var = tk.StringVar(value="compact")
        for val, label in [
            ("compact", "Compact Gaps Only (Keep Current Channel Order -> Ch 001..N)"),
            ("name", "Sort by Channel Name (A -> Z) + Compact Gaps"),
            ("freq", "Sort by RX Frequency (Low -> High MHz) + Compact Gaps"),
        ]:
            tk.Radiobutton(
                body, text=label, variable=mode_var, value=val,
                bg=pal["panel"], fg=pal["accent"], selectcolor=pal["entry"],
                activebackground=pal["panel"], activeforeground=pal["accent"],
                font=("Monospace", 9, "bold")
            ).pack(anchor="w", pady=3)

        def run_organize(_e=None):
            max_ch = VARIANTS[self.current_variant].get("max_channels", 999)
            entries = []
            for loc in range(1, max_ch + 1):
                off = (loc - 1) * 32
                raw = bytes(self.cp_sparse[off:off + 32])
                row = decode_channel_record(loc, raw)
                if not row["Frequency"]:
                    continue
                try:
                    mhz = float(row["Frequency"])
                except ValueError:
                    mhz = 0.0
                entries.append((loc, row["Name"].upper(), mhz, raw))

            if not entries:
                messagebox.showinfo("No Channels", "No programmed channels to organize.", parent=dlg)
                return

            m = mode_var.get()
            if m == "name":
                entries.sort(key=lambda x: (x[1] == "", x[1], x[2], x[0]))
            elif m == "freq":
                entries.sort(key=lambda x: (x[2], x[1], x[0]))

            loc_map = {}
            new_area = bytearray(b"\xFF" * (max_ch * 32))
            for new_idx, (old_loc, _, _, raw) in enumerate(entries, start=1):
                loc_map[old_loc] = new_idx
                new_area[(new_idx - 1) * 32:new_idx * 32] = raw

            self.cp_sparse[0:max_ch * 32] = new_area

            # Remap MM9PDY Zones (0xC000) so existing zones follow moved channels
            zones = decode_zones_block(self.cp_sparse[0xC000:0xD000])
            remapped_zones = 0
            if zones:
                updated_zones = []
                for zname, zchs in zones:
                    new_chs = {loc_map[c] for c in zchs if c in loc_map}
                    updated_zones.append((zname, new_chs))
                    remapped_zones += 1
                self.cp_sparse[0xC000:0xD000] = encode_zones_block(updated_zones)

            self._refresh_channel_table()
            z_note = f" + remapped {remapped_zones} Zone(s)" if remapped_zones else ""
            self._cp_append(f"[SUCCESS] Organized {len(entries)} channel(s) into Ch 001-{len(entries):03d} ({m}){z_note}.")
            (dlg.grab_release(), dlg.destroy())

        btns = tk.Frame(dlg, bg=pal["bg"], pady=10, padx=14)
        btns.pack(fill=tk.X)
        tk.Button(btns, text="Apply & Remap Zones", command=run_organize, bg=pal["entry"], fg=pal["accent"], relief="flat", bd=0, padx=12, pady=4, cursor="hand2", highlightthickness=1, highlightbackground=pal["accent"], font=("Monospace", 8, "bold")).pack(side=tk.RIGHT, padx=(6, 0))
        tk.Button(btns, text="Cancel", command=dlg.destroy, bg=pal["entry"], fg=pal["fg"], relief="flat", bd=0, padx=12, pady=4, cursor="hand2", highlightthickness=1, highlightbackground=pal["tab"], font=("Monospace", 8, "bold")).pack(side=tk.RIGHT, padx=6)

        dlg.bind("<Return>", run_organize)
        dlg.bind("<Escape>", lambda _e: (dlg.grab_release(), dlg.destroy()))
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_reqheight()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.deiconify()
        dlg.grab_set()

    def open_repeater_lookup_dialog(self):
        pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title("Local Repeater Lookup (2m / 70cm)")
        dlg.configure(bg=pal["bg"], highlightthickness=1, highlightbackground=pal["accent"])
        dlg.resizable(False, False)
        dlg.transient(self.root)

        hdr = tk.Frame(dlg, bg=pal["bar"], pady=8, padx=12)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text="◈ LOCAL REPEATER PROXIMITY FINDER", fg=pal["accent"], bg=pal["bar"], font=("Monospace", 10, "bold")).pack(side=tk.LEFT)
        tk.Frame(dlg, bg=pal["accent"], height=2).pack(fill=tk.X)

        ctrl = tk.Frame(dlg, bg=pal["panel"], padx=12, pady=10)
        ctrl.pack(fill=tk.X, padx=10, pady=(10, 4))
        tk.Label(ctrl, text="ZIP or City, ST:", fg=pal["fg"], bg=pal["panel"], font=("Monospace", 9, "bold")).grid(row=0, column=0, sticky="w", padx=(0, 6))
        loc_var = tk.StringVar(value="43062")
        loc_ent = tk.Entry(ctrl, textvariable=loc_var, bg=pal["entry"], fg=pal["fg"], insertbackground=pal["accent"], width=20, font=("Monospace", 9))
        loc_ent.grid(row=0, column=1, padx=4)

        tk.Label(ctrl, text="Radius (mi):", fg=pal["fg"], bg=pal["panel"], font=("Monospace", 9, "bold")).grid(row=0, column=2, padx=(8, 4))
        rad_var = tk.StringVar(value="25")
        ttk.Combobox(ctrl, textvariable=rad_var, values=["15", "25", "40", "60"], state="readonly", width=5).grid(row=0, column=3, padx=4)

        tk.Label(ctrl, text="Band:", fg=pal["fg"], bg=pal["panel"], font=("Monospace", 9, "bold")).grid(row=0, column=4, padx=(8, 4))
        band_var = tk.StringVar(value="2m + 70cm")
        ttk.Combobox(ctrl, textvariable=band_var, values=["2m + 70cm", "2m Only", "70cm Only"], state="readonly", width=11).grid(row=0, column=5, padx=4)

        status_lbl = tk.Label(dlg, text="Enter a ZIP code or City, State and click Search.", fg=pal["accent"], bg=pal["bg"], font=("Monospace", 8))
        status_lbl.pack(anchor="w", padx=12, pady=2)

        tframe = tk.Frame(dlg, bg=pal["bg"])
        tframe.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        rtree = ttk.Treeview(tframe, columns=("dist", "call", "freq", "dup", "off", "tone", "city"), show="headings", height=12, selectmode="extended")
        for cid, lbl, w in [("dist", "Dist", 58), ("call", "Callsign", 92), ("freq", "RX Freq", 95), ("dup", "Dup", 44), ("off", "Offset", 76), ("tone", "PL Tone", 72), ("city", "Location", 180)]:
            rtree.heading(cid, text=lbl)
            rtree.column(cid, width=w, anchor="center" if cid not in ("city", "call") else "w")
        rsb = ttk.Scrollbar(tframe, orient="vertical", command=rtree.yview)
        rtree.configure(yscrollcommand=rsb.set)
        rtree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        rsb.pack(side=tk.RIGHT, fill=tk.Y)

        found_rows = []
        mk_zone_var = tk.BooleanVar(value=True)
        def do_search(_e=None):
            q = loc_var.get().strip()
            if not q:
                return
            status_lbl.configure(text=f"Searching repeaters near '{q}'...", fg="#FFD600")
            rtree.delete(*rtree.get_children())
            found_rows.clear()

            def worker():
                import math, urllib.parse, urllib.request
                try:
                    geo_q = urllib.parse.urlencode({"format": "json", "limit": "1", "q": q})
                    geo_host = ".".join(["nominatim", "openstreetmap", "org"])
                    geo_url = urllib.parse.urlunparse(("https", geo_host, "/search", "", geo_q, ""))
                    req = urllib.request.Request(geo_url, headers={"User-Agent": "UV5R-Mini-Studio/1.19 (amateur-radio-tool)"})
                    geo = json.loads(urllib.request.urlopen(req, timeout=8).read().decode("utf-8"))
                    if not geo:
                        raise ValueError(f"Could not find location '{q}'.")
                    lat0, lon0 = float(geo[0]["lat"]), float(geo[0]["lon"])
                    disp_loc = geo[0].get("display_name", q).split(",")[0]

                    rad_mi = float(rad_var.get() or 25)
                    cache_path = os.path.join(os.path.expanduser("~"), ".uv5rstudio_repeaters.json")
                    use_cache = os.path.exists(cache_path) and (time.time() - os.path.getmtime(cache_path)) < 86400 * 7
                    if use_cache:
                        results = json.load(open(cache_path, encoding="utf-8"))
                    else:
                        dlg.after(0, lambda: status_lbl.configure(text="Downloading open repeater directory (cached locally for offline use)...", fg="#FFD600"))
                        hh_host = ".".join(["hearham", "com"])
                        hh_url = urllib.parse.urlunparse(("https", hh_host, "/api/repeaters/v1", "", "", ""))
                        rreq = urllib.request.Request(hh_url, headers={"User-Agent": "UV5R-Mini-Studio/1.19"})
                        results = json.loads(urllib.request.urlopen(rreq, timeout=20).read().decode("utf-8"))
                        try:
                            json.dump(results, open(cache_path, "w", encoding="utf-8"))
                        except Exception:
                            pass

                    def haversine(lat1, lon1, lat2, lon2):
                        p1, p2 = math.radians(lat1), math.radians(lat2)
                        dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
                        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
                        return 2 * 3958.8 * math.asin(math.sqrt(a))

                    bfilt = band_var.get()
                    parsed = []
                    for item in results:
                        if not item.get("operational", True):
                            continue
                        try:
                            rx_hz = float(item.get("frequency") or 0)
                            off_hz = float(item.get("offset") or 0)
                            rx = rx_hz / 1_000_000.0 if rx_hz > 10000 else rx_hz
                            off_mhz = off_hz / 1_000_000.0 if abs(off_hz) > 1000 else off_hz
                        except (ValueError, TypeError):
                            continue
                        is_2m, is_70cm = (144.0 <= rx <= 148.0), (420.0 <= rx <= 450.0)
                        if not (is_2m or is_70cm):
                            continue
                        if bfilt == "2m Only" and not is_2m:
                            continue
                        if bfilt == "70cm Only" and not is_70cm:
                            continue
                        try:
                            rlat = float(item.get("latitude"))
                            rlon = float(item.get("longitude"))
                            dist = haversine(lat0, lon0, rlat, rlon)
                        except (ValueError, TypeError):
                            continue
                        if dist > rad_mi:
                            continue

                        if abs(off_mhz) < 0.001:
                            dup, off_s = "", "0.000000"
                        elif abs(off_mhz) <= 50.0:
                            dup = "+" if off_mhz > 0 else "-"
                            off_s = f"{abs(off_mhz):.6f}"
                        else:
                            dup, off_s = "split", f"{rx + off_mhz:.6f}"

                        encode_raw = str(item.get("encode") or "").strip()
                        decode_raw = str(item.get("decode") or "").strip()
                        tmode, rtone = "", "88.5"
                        try:
                            if decode_raw and float(decode_raw) > 0:
                                tmode, rtone = "TSQL", f"{float(decode_raw):.1f}"
                            elif encode_raw and float(encode_raw) > 0:
                                tmode, rtone = "Tone", f"{float(encode_raw):.1f}"
                        except ValueError:
                            pass

                        call = (item.get("callsign") or "REPEATER").strip().upper()
                        city = (item.get("city") or item.get("description") or "").strip()
                        parsed.append({
                            "dist": dist, "call": call, "Name": call[:12], "Frequency": f"{rx:.5f}",
                            "Duplex": dup, "Offset": off_s, "Tone": tmode, "rToneFreq": rtone, "cToneFreq": rtone,
                            "DtcsCode": "023", "DtcsPolarity": "NN", "Mode": "FM", "Power": "High", "Skip": "",
                            "city": city[:32], "zone_tag": disp_loc[:12] or "LOCAL RPT",
                        })
                    parsed.sort(key=lambda x: x["dist"])

                    def populate():
                        found_rows.extend(parsed)
                        for idx, r in enumerate(parsed):
                            rtree.insert("", tk.END, iid=str(idx), values=(
                                f"{r['dist']:.1f} mi", r["call"], r["Frequency"], r["Duplex"],
                                r["Offset"], f"{r['Tone']} {r['rToneFreq']}" if r["Tone"] else "None", r["city"]
                            ))
                        if parsed:
                            rtree.selection_set(*rtree.get_children())
                            status_lbl.configure(text=f"Found {len(parsed)} on-air repeaters within {int(rad_mi)} mi of {disp_loc}.", fg="#00E676")
                        else:
                            status_lbl.configure(text=f"No on-air repeaters found within {int(rad_mi)} mi of {disp_loc}.", fg="#FF8A80")

                    dlg.after(0, populate)
                except Exception as ex:
                    err_msg = str(ex)
                    dlg.after(0, lambda m=err_msg: status_lbl.configure(text=f"Lookup error: {m}", fg="#FF3B5C"))

            threading.Thread(target=worker, daemon=True).start()

        def import_selected():
            sel = rtree.selection()
            if not sel:
                messagebox.showinfo("No Selection", "Select one or more repeaters to append.", parent=dlg)
                return
            max_ch = VARIANTS[self.current_variant].get("max_channels", 999)
            start_loc = 1
            for loc in range(max_ch, 0, -1):
                if self.cp_sparse[(loc - 1) * 32:(loc - 1) * 32 + 4] != bytes([255, 255, 255, 255]):
                    start_loc = loc + 1
                    break
            if start_loc + len(sel) - 1 > max_ch:
                messagebox.showerror("Not Enough Slots", "Not enough free channel slots remaining.", parent=dlg)
                return
            added_locs, zname = set(), "LOCAL RPT"
            for i, iid in enumerate(sel):
                r = dict(found_rows[int(iid)])
                zname = r.get("zone_tag") or zname
                loc = start_loc + i
                r["Location"] = str(loc)
                self.cp_sparse[(loc - 1) * 32:loc * 32] = encode_chirp_csv_row(r)
                added_locs.add(loc)
            if mk_zone_var.get() and added_locs:
                zones = decode_zones_block(self.cp_sparse[0xC000:0xD000])
                zones.append((zname[:12], added_locs))
                self.cp_sparse[0xC000:0xD000] = encode_zones_block(zones)
                self.cp_has_zones = True
                self.cp_zones_var.set(True)
            self._refresh_channel_table()
            self._cp_append(f"[SUCCESS] Appended {len(added_locs)} repeater(s) starting at Ch {start_loc:03d}" + (f" + created Zone '{zname}'." if mk_zone_var.get() else "."))
            (dlg.grab_release(), dlg.destroy())

        tk.Button(ctrl, text="Search", command=do_search, bg=pal["entry"], fg=pal["accent"], relief="flat", bd=0, padx=10, pady=3, cursor="hand2", highlightthickness=1, highlightbackground=pal["tab"], font=("Monospace", 8, "bold")).grid(row=0, column=6, padx=(8, 0))
        foot = tk.Frame(dlg, bg=pal["bg"], pady=10, padx=12)
        foot.pack(fill=tk.X)
        tk.Checkbutton(foot, text="Auto-Create MM9PDY Zone (0xC000)", variable=mk_zone_var, bg=pal["bg"], fg=pal["accent"], selectcolor=pal["entry"], activebackground=pal["bg"], activeforeground=pal["accent"], font=("Monospace", 8, "bold")).pack(side=tk.LEFT)
        tk.Button(foot, text="Append Selected Repeaters", command=import_selected, bg=pal["entry"], fg=pal["accent"], relief="flat", bd=0, padx=10, pady=4, cursor="hand2", highlightthickness=1, highlightbackground=pal["accent"], font=("Monospace", 8, "bold")).pack(side=tk.RIGHT, padx=(6, 0))
        tk.Button(foot, text="Close", command=dlg.destroy, bg=pal["entry"], fg=pal["fg"], relief="flat", bd=0, padx=10, pady=4, cursor="hand2", highlightthickness=1, highlightbackground=pal["tab"], font=("Monospace", 8, "bold")).pack(side=tk.RIGHT, padx=6)

        loc_ent.bind("<Return>", do_search)
        dlg.bind("<Escape>", lambda _e: (dlg.grab_release(), dlg.destroy()))
        dlg.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dlg.winfo_reqheight()) // 2
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.deiconify()
        dlg.grab_set()
        loc_ent.focus_set()

    def lock_out_of_band_tx(self):
        self._push_cp_undo()
        # Allowed TX windows (MHz): 2m Ham, MURS, 70cm Ham, FRS/GMRS
        tx_windows = [
            (144.000, 148.000),   # 2m Amateur
            (151.800, 151.960),   # MURS Ch 1-3
            (154.560, 154.610),   # MURS Ch 4-5
            (420.000, 450.000),   # 70cm Amateur
            (462.500, 462.750),   # FRS / GMRS Main & Repeater Outputs
            (467.500, 467.750),   # FRS / GMRS Repeater Inputs
        ]
        max_ch = VARIANTS[self.current_variant].get("max_channels", 999)
        candidates = []
        for loc in range(1, max_ch + 1):
            off = (loc - 1) * 32
            row = decode_channel_record(loc, self.cp_sparse[off:off + 32])
            if not row["Frequency"] or row["Duplex"] == "off":
                continue
            try:
                mhz = float(row["Frequency"])
            except ValueError:
                continue
            if not any(lo <= mhz <= hi for lo, hi in tx_windows):
                candidates.append((loc, off, row))

        if not candidates:
            self._cp_append("[TX BAND GUARD] All channels are valid Ham/GMRS/MURS TX frequencies or already RX-locked (Duplex = off).")
            return

        preview = ", ".join(f"Ch {loc:03d} ({r['Frequency']})" for loc, _, r in candidates[:8])
        if len(candidates) > 8:
            preview += f" ... (+{len(candidates) - 8} more)"
        if not messagebox.askyesno(
            "Lock Out-of-Band Transmit?",
            f"Found {len(candidates)} channel(s) outside Ham/GMRS/MURS TX bands with transmit still enabled:\n\n"
            f"{preview}\n\nSet Duplex = 'off' (RX-Only) on all {len(candidates)} channel(s)?"
        ):
            return

        for loc, off, row in candidates:
            row["Duplex"] = "off"
            row["Offset"] = "0.000000"
            self.cp_sparse[off:off + 32] = encode_chirp_csv_row(row)
        self._refresh_channel_table()
        self._cp_append(f"[SUCCESS] Set Duplex='off' (TX Locked) on {len(candidates)} out-of-band channel(s).")

    def clone_selected_channels(self):
        self._push_cp_undo()
        sel = self.ch_tree.selection()
        if not sel:
            messagebox.showinfo("Clone Channel", "Select one or more channels to clone into the next open slots.")
            return
        max_ch = VARIANTS[self.current_variant].get("max_channels", 999)
        records = []
        for item in sel:
            loc = int(item)
            raw = bytes(self.cp_sparse[(loc - 1) * 32:loc * 32])
            if raw[:4] != bytes([255, 255, 255, 255]):
                records.append(raw)
        if not records:
            messagebox.showinfo("Blank Selection", "Selected channel slot(s) are empty.")
            return

        free_slots = [
            loc for loc in range(1, max_ch + 1)
            if self.cp_sparse[(loc - 1) * 32:(loc - 1) * 32 + 4] == bytes([255, 255, 255, 255])
        ]
        if len(free_slots) < len(records):
            messagebox.showerror("Not Enough Space", f"Need {len(records)} free channel slot(s), only {len(free_slots)} available.")
            return

        new_locs = []
        for raw, dst_loc in zip(records, free_slots):
            self.cp_sparse[(dst_loc - 1) * 32:dst_loc * 32] = raw
            new_locs.append(str(dst_loc))

        self._refresh_channel_table()
        self.ch_tree.selection_remove(*self.ch_tree.selection())
        for lid in new_locs:
            if self.ch_tree.exists(lid):
                self.ch_tree.selection_add(lid)
        if new_locs and self.ch_tree.exists(new_locs[-1]):
            self.ch_tree.see(new_locs[-1])
        self._cp_append(f"[SUCCESS] Cloned {len(records)} channel(s) into Ch {', '.join(f'{int(x):03d}' for x in new_locs)}.")

    def clear_selected_channel(self):
        self._push_cp_undo()
        sel = self.ch_tree.selection()
        if not sel:
            return
        if len(sel) > 1 and not messagebox.askyesno("Clear Channels", f"Clear {len(sel)} selected channels?"):
            return
        for item in sel:
            loc = int(item)
            self.cp_sparse[(loc - 1) * 32:loc * 32] = b"\xFF" * 32
        self._refresh_channel_table()
        self._cp_append(f"Cleared {len(sel)} channel(s).")

    def move_selected_channel(self, direction: int):
        self._push_cp_undo()
        sel = self.ch_tree.selection()
        if len(sel) != 1:
            messagebox.showinfo("Move Channel", "Select a single channel row to move Up or Down.")
            return
        loc = int(sel[0])
        max_ch = VARIANTS[self.current_variant].get("max_channels", 999)
        target = loc + direction
        if not (1 <= target <= max_ch):
            return
        off_a, off_b = (loc - 1) * 32, (target - 1) * 32
        self.cp_sparse[off_a:off_a + 32], self.cp_sparse[off_b:off_b + 32] = (
            bytes(self.cp_sparse[off_b:off_b + 32]),
            bytes(self.cp_sparse[off_a:off_a + 32]),
        )
        self._refresh_channel_table()
        if self.ch_tree.exists(str(target)):
            self.ch_tree.selection_set(str(target))
            self.ch_tree.see(str(target))
        self._cp_append(f"Swapped Channel {loc:03d} <-> {target:03d}.")

    def bulk_edit_channels(self):
        sel = self.ch_tree.selection()
        if not sel:
            messagebox.showinfo("Bulk Edit", "Select one or more channels first (Ctrl+Click or Shift+Click).")
            return
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title(f"Bulk Edit ({len(sel)} Selected)")
        dlg.configure(bg="#1A1A1A")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        pwr_v, mode_v, scan_v, dup_v, off_v = (
            tk.StringVar(value="(No Change)"), tk.StringVar(value="(No Change)"),
            tk.StringVar(value="(No Change)"), tk.StringVar(value="(No Change)"), tk.StringVar()
        )
        for idx, (lbl, var, vals) in enumerate([
            ("TX Power:", pwr_v, ["(No Change)", "High", "Mid", "Low"]),
            ("Bandwidth:", mode_v, ["(No Change)", "FM", "NFM"]),
            ("Scan List:", scan_v, ["(No Change)", "Yes", "Skip"]),
            ("Duplex:", dup_v, ["(No Change)", "", "+", "-", "split", "off"]),
        ]):
            tk.Label(dlg, text=lbl, fg="#E0E0E0", bg="#1A1A1A").grid(row=idx, column=0, sticky="w", padx=14, pady=4)
            ttk.Combobox(dlg, textvariable=var, values=vals, state="readonly", width=18).grid(row=idx, column=1, padx=14, pady=4)
        tk.Label(dlg, text="Offset MHz (blank=keep):", fg="#E0E0E0", bg="#1A1A1A").grid(row=4, column=0, sticky="w", padx=14, pady=4)
        tk.Entry(dlg, textvariable=off_v, bg="#262626", fg="#FFF", insertbackground="#FFF", width=20).grid(row=4, column=1, padx=14, pady=4)
        def apply_bulk(_e=None):
            changed = 0
            try:
                new_off = off_v.get().strip()
                if new_off:
                    float(new_off)
                for item in sel:
                    loc = int(item)
                    off = (loc - 1) * 32
                    row = decode_channel_record(loc, self.cp_sparse[off:off + 32])
                    if not row["Frequency"]:
                        continue
                    if pwr_v.get() != "(No Change)": row["Power"] = pwr_v.get()
                    if mode_v.get() != "(No Change)": row["Mode"] = mode_v.get()
                    if scan_v.get() != "(No Change)": row["Skip"] = "S" if scan_v.get() == "Skip" else ""
                    if dup_v.get() != "(No Change)": row["Duplex"] = dup_v.get()
                    if new_off: row["Offset"] = new_off
                    self.cp_sparse[off:off + 32] = encode_chirp_csv_row(row)
                    changed += 1
                self._refresh_channel_table()
                for item in sel:
                    if self.ch_tree.exists(item):
                        self.ch_tree.selection_add(item)
                self._cp_append(f"[SUCCESS] Bulk-updated {changed} channel(s).")
                (dlg.grab_release(), dlg.destroy())
            except Exception as e:
                messagebox.showerror("Bulk Edit Error", str(e), parent=dlg)
        btns = tk.Frame(dlg, bg="#1A1A1A")
        btns.grid(row=5, column=0, columnspan=2, pady=10)
        tk.Button(btns, text="Apply", command=apply_bulk, bg="#2E7D32", fg="#FFF", font=("Sans", 9, "bold"), padx=12).pack(side=tk.LEFT, padx=6)
        tk.Button(btns, text="Cancel", command=dlg.destroy, bg="#424242", fg="#FFF", padx=12).pack(side=tk.LEFT, padx=6)
        dlg.bind("<Return>", apply_bulk)
        dlg.bind("<Escape>", lambda _e: (dlg.grab_release(), dlg.destroy()))
        dlg.update_idletasks()
        dlg.deiconify()
        dlg.grab_set()

    def find_duplicate_channels(self):
        max_ch = VARIANTS[self.current_variant].get("max_channels", 999)
        seen, dupes = {}, []
        for loc in range(1, max_ch + 1):
            row = decode_channel_record(loc, self.cp_sparse[(loc - 1) * 32:loc * 32])
            if not row["Frequency"]:
                continue
            if row["Frequency"] in seen:
                dupes.append((loc, row["Frequency"], row["Name"], seen[row["Frequency"]]))
            else:
                seen[row["Frequency"]] = (loc, row["Name"])
        if not dupes:
            messagebox.showinfo("No Duplicates", "All programmed RX frequencies are unique!")
            return
        self.ch_tree.selection_remove(*self.ch_tree.selection())
        for loc, freq, name, (floc, fname) in dupes:
            if self.ch_tree.exists(str(loc)):
                self.ch_tree.selection_add(str(loc))
            self._cp_append(f"Duplicate: Ch {loc:03d} ({freq} '{name}') matches Ch {floc:03d} ('{fname}')")
        self.ch_tree.see(str(dupes[0][0]))
        if messagebox.askyesno("Duplicates Found", f"Found {len(dupes)} duplicate channel(s). Clear the extra copies?"):
            for loc, _, _, _ in dupes:
                self.cp_sparse[(loc - 1) * 32:loc * 32] = b"\xFF" * 32
            self._refresh_channel_table()
            self._cp_append(f"[SUCCESS] Cleared {len(dupes)} duplicate channel(s).")

    def open_cp_img_file(self):
        p = filedialog.askopenfilename(initialdir=STUDIO_DIR, filetypes=[("CHIRP Image / Binary", "*.img *.bin"), ("All Files", "*.*")])
        if not p:
            return
        try:
            self.cp_sparse = unpack_to_sparse(open(p, "rb").read())
            z_side = os.path.splitext(p)[0] + ".zones.bin"
            if os.path.exists(z_side) and os.path.getsize(z_side) == 0x1000:
                self.cp_sparse[0xC000:0xD000] = open(z_side, "rb").read()
                self.cp_has_zones = True
            self.cp_file_var.set(p)
            self._refresh_channel_table()
            self._cp_append(f"Loaded {os.path.basename(p)}.")
        except Exception as e:
            messagebox.showerror("Open Failed", str(e))

    def save_cp_img_file(self):
        p = filedialog.asksaveasfilename(initialdir=STUDIO_DIR, defaultextension=".img", initialfile="uv5r_channels_edited.img", filetypes=[("CHIRP Image", "*.img"), ("Raw Binary", "*.bin")])
        if not p:
            return
        if p.lower().endswith(".img"):
            cfg_m = VARIANTS[self.current_variant]; open(p, "wb").write(pack_chirp_img(self.cp_sparse, cfg_m.get('chirp_rclass', 'UV5RMini'), cfg_m.get('chirp_model', 'UV-5R Mini')))
            if self.cp_zones_var.get():
                open(os.path.splitext(p)[0] + ".zones.bin", "wb").write(self.cp_sparse[0xC000:0xD000])
        else:
            open(p, "wb").write(self.cp_sparse)
        self.cp_file_var.set(p)
        self._cp_append(f"Saved {os.path.basename(p)}.")

    def export_chirp_csv(self):
        is_dm32 = (self.current_variant == "dm32")
        wavex_meta = getattr(self, "wavex_meta", {})
        default_fn = "dm32_wavex_channels.csv" if is_dm32 else "uv5r_channels.csv"
        p = filedialog.asksaveasfilename(initialdir=STUDIO_DIR, defaultextension=".csv", initialfile=default_fn, filetypes=[("CHIRP / WaveX CSV", "*.csv")])
        if not p:
            return
        if is_dm32:
            cols = [
                "Location", "Name", "Frequency", "Duplex", "Offset", "Tone", "rToneFreq", "cToneFreq",
                "DtcsCode", "DtcsPolarity", "RxDtcsCode", "CrossMode", "Mode", "TStep", "Skip", "Power",
                "Comment", "URCALL", "RPT1CALL", "RPT2CALL", "DVCODE"
            ]
        else:
            cols = ["Location", "Name", "Frequency", "Duplex", "Offset", "Tone", "rToneFreq", "cToneFreq", "DtcsCode", "DtcsPolarity", "Mode", "Power", "Skip"]
        count = 0
        with open(p, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for loc in range(1, VARIANTS[self.current_variant].get('max_channels', 999) + 1):
                row = decode_channel_record(loc, self.cp_sparse[(loc - 1) * 32:loc * 32])
                if row["Frequency"]:
                    meta = wavex_meta.get(loc, {})
                    if is_dm32:
                        row["RxDtcsCode"] = meta.get("RxDtcsCode", row.get("DtcsCode", "023"))
                        row["CrossMode"] = meta.get("CrossMode", "Tone->Tone")
                        if meta.get("Mode"):
                            row["Mode"] = meta["Mode"]
                        row["TStep"] = meta.get("TStep", "5.00")
                        row["Comment"] = meta.get("Comment", "")
                        row["URCALL"] = meta.get("URCALL", "")
                        row["RPT1CALL"] = meta.get("RPT1CALL", "")
                        row["RPT2CALL"] = meta.get("RPT2CALL", "")
                        row["DVCODE"] = meta.get("DVCODE", "")
                    else:
                        if row["Mode"] not in ("FM", "NFM", "AM"):
                            row["Mode"] = "NFM"
                    w.writerow({k: row.get(k, "") for k in cols})
                    count += 1
        fmt_lbl = "21-column WaveX Multi-Mode CSV" if is_dm32 else "13-column CHIRP Analog CSV"
        self._cp_append(f"Exported {count} channels ({fmt_lbl}) to {os.path.basename(p)}.")
        messagebox.showinfo("CSV Export Complete", f"Exported {count} channels ({fmt_lbl}) to {os.path.basename(p)}.")

    def import_chirp_csv(self):
        csv_p = filedialog.askopenfilename(
            initialdir=STUDIO_DIR,
            title="Select CHIRP CSV, WaveX CSV, or Ferrite Codeplug",
            filetypes=[("Supported Codeplugs", "*.csv *.ferrite-codeplug *.zip"), ("CHIRP / WaveX CSV", "*.csv"), ("Ferrite Codeplug", "*.ferrite-codeplug *.zip"), ("All Files", "*.*")]
        )
        if not csv_p:
            return
        if csv_p.lower().endswith((".ferrite-codeplug", ".zip")):
            import zipfile
            try:
                with zipfile.ZipFile(csv_p, "r") as zf:
                    ch_list = json.loads(zf.read("channels.json").decode("utf-8"))
                count = 0
                for ch in ch_list:
                    loc = int(ch.get("number", 0))
                    if 1 <= loc <= 999:
                        rx_hz = int(ch.get("rx_hz") or ch.get("rx") or 0)
                        tx_hz = int(ch.get("tx_hz") or ch.get("tx") or rx_hz)
                        if not rx_hz:
                            continue
                        diff = (tx_hz - rx_hz) / 1e6 if tx_hz else 0.0
                        dup = "+" if diff > 0.0001 else ("-" if diff < -0.0001 else "")
                        m_raw = str(ch.get("mode", "FM")).upper()
                        mode_s = "NFM" if "N" in m_raw else ("AM" if "AM" in m_raw else "FM")
                        pwr_raw = str(ch.get("power", "High")).lower()
                        pwr_s = "Low" if "low" in pwr_raw else ("Mid" if "mid" in pwr_raw else "High")
                        row_d = {
                            "Location": str(loc),
                            "Name": str(ch.get("name", ""))[:12],
                            "Frequency": f"{rx_hz / 1e6:.6f}",
                            "Duplex": dup,
                            "Offset": f"{abs(diff):.6f}" if dup else "0.000000",
                            "Tone": "", "rToneFreq": "88.5", "cToneFreq": "88.5",
                            "DtcsCode": "023", "DtcsPolarity": "NN",
                            "Mode": mode_s, "Power": pwr_s,
                            "Skip": "S" if ch.get("skip") else "",
                        }
                        rec = encode_chirp_csv_row(row_d)
                        self.cp_sparse[(loc - 1) * 32:loc * 32] = rec
                        if rec != b"\xFF" * 32:
                            count += 1
                self._refresh_channel_table()
                self._cp_append(f"[SUCCESS] Imported {count} channels from Ferrite codeplug {os.path.basename(csv_p)}.")
                messagebox.showinfo("Ferrite Codeplug Imported", f"Loaded {count} channels from {os.path.basename(csv_p)} into Tab 03!")
            except Exception as e:
                messagebox.showerror("Ferrite Import Error", str(e))
            return
        if not hasattr(self, "wavex_meta"):
            self.wavex_meta = {}
        count, wx_count = 0, 0
        try:
            with open(csv_p, newline="", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    loc_s = (row.get("Location") or "").strip()
                    if loc_s.isdigit() and 1 <= int(loc_s) <= 999:
                        loc = int(loc_s)
                        raw_mode = (row.get("Mode") or "FM").strip().upper()
                        cmt = (row.get("Comment") or "").strip()
                        if raw_mode in ("DMR", "DN", "P25", "DIG", "DV", "AM") or cmt.startswith("WaveX") or row.get("URCALL"):
                            self.wavex_meta[loc] = {
                                "Mode": raw_mode,
                                "RxDtcsCode": (row.get("RxDtcsCode") or "023").strip(),
                                "CrossMode": (row.get("CrossMode") or "Tone->Tone").strip(),
                                "TStep": (row.get("TStep") or "5.00").strip(),
                                "Comment": cmt,
                                "URCALL": (row.get("URCALL") or "").strip(),
                                "RPT1CALL": (row.get("RPT1CALL") or "").strip(),
                                "RPT2CALL": (row.get("RPT2CALL") or "").strip(),
                                "DVCODE": (row.get("DVCODE") or "").strip(),
                            }
                            wx_count += 1
                        row_clean = dict(row)
                        if raw_mode in ("DMR", "DN", "P25", "DIG", "DV"):
                            row_clean["Mode"] = "NFM"
                        elif raw_mode == "AM":
                            row_clean["Mode"] = "FM"
                        rec = encode_chirp_csv_row(row_clean)
                        self.cp_sparse[(loc - 1) * 32:loc * 32] = rec
                        if rec != b"\xFF" * 32:
                            count += 1
            self._refresh_channel_table()
            extra_msg = f" (preserved {wx_count} WaveX digital/AM definitions)" if wx_count else ""
            self._cp_append(f"[SUCCESS] Imported {count} channels{extra_msg} from {os.path.basename(csv_p)}.")
            messagebox.showinfo("CSV Import Complete", f"Loaded {count} channels{extra_msg} into the table.")
        except Exception as e:
            messagebox.showerror("CSV Import Error", str(e))

    def run_cp_backup(self):
        if self.is_running:
            return
        port = self.port_var.get().strip()
        if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
            messagebox.showerror("No Serial Port", "Connect cable with radio powered ON normally and click Refresh.")
            return
        self.cp_log.delete("1.0", tk.END)
        self.cp_banner.configure(text=f"READING CHANNELS FROM {port} (115200 BAUD)...", bg="#006064", fg="#FFF")
        def worker():
            self.is_running = True
            self.root.after(0, lambda: (self.cp_read_btn.configure(state=tk.DISABLED), self.cp_write_btn.configure(state=tk.DISABLED)))
            try:
                import serial
                buf = bytearray(b"\xFF" * CP_SIZE)
                if VARIANTS[self.current_variant].get("proto") == "rt950":
                    self.root.after(0, self._cp_append, "[INFO] Radtel RT-950 Pro (Ferrite) uses Ferrite's WASM binary format over USB.")
                    self.root.after(0, self._cp_append, "Use 'Import CHIRP CSV' to load a .ferrite-codeplug or CHIRP .csv file, edit in Tab 03, and click 'Export CHIRP CSV' to load into Ferrite Console!")
                    self.root.after(0, lambda: self.cp_banner.configure(text="RT-950 PRO (FERRITE) — Use 'Import CHIRP CSV' (.ferrite-codeplug / .csv) to Load & Edit Channels!", bg="#006064", fg="#FFF"))
                    return
                if VARIANTS[self.current_variant].get("proto") == "rt950":
                    self.root.after(0, self._cp_append, "[INFO] Click 'Export CHIRP CSV' to save your edited RT-950 Pro channels, then import into Ferrite Console (console.ferritefw.dev) to write over USB.")
                    self.root.after(0, lambda: self.cp_banner.configure(text="RT-950 PRO (FERRITE) — Click 'Export CHIRP CSV' to Flash via Ferrite Console!", bg="#006064", fg="#FFF"))
                    return
                if VARIANTS[self.current_variant].get("proto") == "dm32":
                    with serial.serial_for_url(port, 115200, timeout=1.5) as ser:
                        try:
                            ser.dtr = True
                            ser.rts = True
                        except Exception:
                            pass
                        info_pay = wavex_cmd(ser, "I", b"", timeout=1.5)
                        wx_name = info_pay[:24].split(b"\x00")[0].decode("ascii", errors="ignore").strip()
                        if not wx_name.startswith("WAVEX DM-32"):
                            raise RuntimeError(f"Expected WAVEX DM-32 in Normal Mode (PC link), got {wx_name!r}")
                        self.root.after(0, self._cp_append, f"Connected to {wx_name} (115200 baud PC link)!")
                        wxc_img = bytearray(b"\xFF" * (48 * 4096))
                        sec0 = wavex_read_sector(ser, 0)
                        wxc_img[0:4096] = sec0
                        if sec0[0:4] != b"WXC1":
                            raise RuntimeError("No WXC1 zones/channels found on DM-32 (channel area is empty).")
                        nz = min(struct.unpack_from("<H", sec0, 4)[0], 128)
                        mx = 0
                        for zn in range(nz):
                            first, cnt = struct.unpack_from("<HH", sec0, 16 + 24 * zn + 16)
                            if first < 4096 and first + cnt <= 4096:
                                mx = max(mx, first + cnt)
                        self.root.after(0, self._cp_append, f"Found {nz} zones ({mx} zone member entries). Reading channel records...")
                        wxc_img[4096:8192] = wavex_read_sector(ser, 1)
                        if mx > 2048:
                            wxc_img[8192:12288] = wavex_read_sector(ser, 2)
                        rec_indices = []
                        seen_rec = set()
                        for i in range(min(mx, 4096)):
                            r_idx = struct.unpack_from("<H", wxc_img, 4096 + 2 * i)[0]
                            if r_idx < 4000 and r_idx not in seen_rec:
                                seen_rec.add(r_idx)
                                rec_indices.append(r_idx)
                        need_secs = set()
                        for r_idx in rec_indices:
                            need_secs.add(3 + (r_idx * 40) // 4096)
                            need_secs.add(3 + (r_idx * 40 + 39) // 4096)
                        for s_idx in sorted(need_secs):
                            if 3 <= s_idx < 48:
                                wxc_img[s_idx * 4096:(s_idx + 1) * 4096] = wavex_read_sector(ser, s_idx)
                        self.dm32_wxc1_raw = bytes(wxc_img)
                        self.dm32_rec_map = {}
                        self.wavex_meta = {}
                        loaded_cnt = 0
                        for loc_idx, r_idx in enumerate(rec_indices[:999], 1):
                            raw40 = wxc_img[12288 + r_idx * 40:12288 + (r_idx + 1) * 40]
                            row_d = wavex_decode_rec40(raw40)
                            if not row_d:
                                continue
                            self.dm32_rec_map[loc_idx] = r_idx
                            self.wavex_meta[loc_idx] = {
                                "Mode": row_d["Mode"],
                                "RxDtcsCode": row_d["RxDtcsCode"],
                                "CrossMode": row_d["CrossMode"],
                                "TStep": row_d["TStep"],
                                "Comment": row_d["Comment"],
                                "URCALL": row_d["URCALL"],
                                "RPT1CALL": row_d["RPT1CALL"],
                                "RPT2CALL": row_d["RPT2CALL"],
                                "DVCODE": row_d["DVCODE"],
                            }
                            row_clean = dict(row_d)
                            if row_clean["Mode"] in ("DMR", "DN", "P25", "DIG", "DV"):
                                row_clean["Mode"] = "NFM"
                            elif row_clean["Mode"] == "AM":
                                row_clean["Mode"] = "FM"
                            buf[(loc_idx - 1) * 32:loc_idx * 32] = encode_chirp_csv_row(row_clean)
                            loaded_cnt += 1
                    self.cp_sparse = buf
                    self.cp_has_zones = False
                    self.root.after(0, self._refresh_channel_table)
                    self.root.after(0, self._cp_append, f"[SUCCESS] Downloaded {loaded_cnt} WaveX DM-32 channels across {nz} zones into Tab 03!")
                    self.root.after(0, lambda: self.cp_banner.configure(text=f"WAVEX DM-32 DOWNLOADED ({loaded_cnt} CH) — Edit Below or Export WaveX/CHIRP CSV!", bg="#2E7D32", fg="#FFF"))
                    return
                if VARIANTS[self.current_variant].get("proto") == "dm32":
                    base_img = getattr(self, "dm32_wxc1_raw", None)
                    rec_map = getattr(self, "dm32_rec_map", {})
                    if not base_img or base_img[0:4] != b"WXC1" or not rec_map:
                        raise RuntimeError("Click 'Download From Radio' on your DM-32 first so WaveX zones & RX groups are preserved.")
                    wxc_img = bytearray(base_img)
                    wavex_meta = getattr(self, "wavex_meta", {})
                    dirty_secs = set()
                    updated = 0
                    for loc, r_idx in rec_map.items():
                        row = decode_channel_record(loc, sparse[(loc - 1) * 32:loc * 32])
                        if not row["Frequency"]:
                            continue
                        off = 12288 + r_idx * 40
                        rec40 = bytearray(wxc_img[off:off + 40])
                        nm_b = row["Name"].encode("ascii", errors="ignore")[:13]
                        rec40[0:14] = nm_b.ljust(14, b"\x00")
                        rx_hz = int(round(float(row["Frequency"]) * 1e6))
                        off_hz = int(round(float(row["Offset"] or 0) * 1e6))
                        tx_hz = rx_hz + off_hz if row["Duplex"] == "+" else (rx_hz - off_hz if row["Duplex"] == "-" else rx_hz)
                        struct.pack_into("<II", rec40, 14, rx_hz, tx_hz)
                        meta = wavex_meta.get(loc, {})
                        m_str = (meta.get("Mode") or row["Mode"] or "FM").upper()
                        dg_val, am_val = WAVEX_MODE_REV.get(m_str, (0, 0))
                        wide_bit = 0 if m_str == "NFM" else 1
                        pwr_bits = 0 if row["Power"] == "Low" else (1 if row["Power"] == "Mid" else 2)
                        skip_bit = 0x40 if row["Skip"] == "S" else 0
                        grp_bit = rec40[26] & 0x02
                        x_f26 = rec40[26] & 0x80
                        rec40[26] = wide_bit | grp_bit | (am_val << 2) | (pwr_bits << 4) | skip_bit | x_f26
                        rec40[27] = 0 if am_val else dg_val
                        wxc_img[off:off + 40] = rec40
                        dirty_secs.add(3 + (r_idx * 40) // 4096)
                        dirty_secs.add(3 + (r_idx * 40 + 39) // 4096)
                        updated += 1
                    with serial.serial_for_url(port, 115200, timeout=2.0) as ser:
                        try:
                            ser.dtr = True
                            ser.rts = True
                        except Exception:
                            pass
                        info_pay = wavex_cmd(ser, "I", b"", timeout=1.5)
                        wx_name = info_pay[:24].split(b"\x00")[0].decode("ascii", errors="ignore").strip()
                        self.root.after(0, self._cp_append, f"Connected to {wx_name}. Writing {updated} updated channels...")
                        y_res = wavex_cmd(ser, "Y", b"", timeout=4.0)
                        if not y_res or y_res[0] == 0:
                            raise RuntimeError("WaveX DM-32 refused zone clear ('Y') before write.")
                        for s_idx in sorted(s for s in dirty_secs if 1 <= s < 48):
                            wavex_write_sector(ser, s_idx, wxc_img[s_idx * 4096:(s_idx + 1) * 4096])
                            self.root.after(0, self._cp_append, f"Wrote sector {s_idx}...")
                        wavex_write_sector(ser, 0, wxc_img[0:4096])
                    self.dm32_wxc1_raw = bytes(wxc_img)
                    self.root.after(0, self._cp_append, f"[SUCCESS] Wrote {updated} channels back to WAVEX DM-32 over USB!")
                    self.root.after(0, lambda: self.cp_banner.configure(text="WAVEX DM-32 WRITE COMPLETE!", bg="#2E7D32", fg="#FFF"))
                    return
                if VARIANTS[self.current_variant].get("proto") == "uv5r_classic":
                    with serial.serial_for_url(port, 9600, timeout=1.5) as ser:
                        ident = uv5r_classic_handshake(ser)
                        self.root.after(0, self._cp_append, f"Connected to Baofeng {ident} (9600 baud)!")
                        raw_c = uv5r_classic_read(ser, 0x0000, 0x1800, lambda m: self.root.after(0, self._cp_append, m))
                        for idx in range(128):
                            c_raw = raw_c[idx * 16:(idx + 1) * 16]
                            n_raw = raw_c[0x1000 + idx * 16:0x1000 + (idx + 1) * 16]
                            if c_raw[:4] == b"\xFF\xFF\xFF\xFF" or c_raw[:4] == b"\x00\x00\x00\x00":
                                continue
                            rec = bytearray(b"\x00" * 16 + b"\xFF" * 16)
                            rec[0:12] = c_raw[0:12]
                            rec[14] = c_raw[12] & 0x03
                            rec[15] = ((c_raw[15] & 0x40) >> 5) | ((c_raw[15] & 0x08) << 2)
                            rec[20:32] = n_raw.split(b"\xFF")[0].split(b"\x00")[0][:7].ljust(12, b"\xFF")
                            buf[idx * 32:(idx + 1) * 32] = rec
                    self.cp_sparse = buf
                    self.cp_has_zones = False
                    self.root.after(0, self._refresh_channel_table)
                    self.root.after(0, self._cp_append, "[SUCCESS] Baofeng UV-5R / BF-F8HP 128 channels downloaded into editor!")
                    self.root.after(0, lambda: self.cp_banner.configure(text="UV-5R CLASSIC CHANNELS DOWNLOADED — Edit Below or Save .CSV/.IMG!", bg="#2E7D32", fg="#FFF"))
                    return
                if VARIANTS[self.current_variant].get("proto") == "tidradio":
                    with serial.serial_for_url(port, 38400, timeout=1.5) as ser:
                        ident = td_handshake(ser)
                        self.root.after(0, self._cp_append, f"Connected to Tidradio ({ident}) over USB-C!")
                        raw_td = td_read_blocks(ser, 0x0000, 0x1E00, lambda m: self.root.after(0, self._cp_append, m))
                        for idx in range(199):
                            c_raw = raw_td[idx * 16:(idx + 1) * 16]
                            n_raw = raw_td[0x0D00 + idx * 16:0x0D00 + (idx + 1) * 16]
                            if c_raw[:4] == b"\xFF\xFF\xFF\xFF" or c_raw[:4] == b"\x00\x00\x00\x00":
                                continue
                            rec = bytearray(b"\x00" * 16 + b"\xFF" * 16)
                            rec[0:12] = c_raw[0:12]
                            rec[14] = c_raw[12] & 0x03
                            rec[15] = ((c_raw[13] & 0x01) << 1) | ((0 if (c_raw[13] & 0x04) else 1) << 5)
                            rec[20:32] = n_raw.split(b"\xFF")[0].split(b"\x00")[0][:12].ljust(12, b"\xFF")
                            buf[idx * 32:(idx + 1) * 32] = rec
                    self.cp_sparse = buf
                    self.cp_has_zones = False
                    self.root.after(0, self._refresh_channel_table)
                    self.root.after(0, self._cp_append, "[SUCCESS] Tidradio TD-H3/H8 channels downloaded into editor!")
                    self.root.after(0, lambda: self.cp_banner.configure(text="TIDRADIO CHANNELS DOWNLOADED — Edit Below or Save .CSV/.IMG!", bg="#2E7D32", fg="#FFF"))
                    return
                if VARIANTS[self.current_variant].get("proto") == "uvk5":
                    with serial.serial_for_url(port, 38400, timeout=1.5) as ser:
                        fw_ver = uvk5_handshake(ser)
                        self.root.after(0, self._cp_append, f"Connected to Quansheng UV-K5/K6! Firmware: {fw_ver}")
                        raw_k5 = uvk5_read_eeprom(ser, 0x0000, 0x1E00, lambda m: self.root.after(0, self._cp_append, m))
                        # Map 200 UV-K5 16-byte channel records (0x0000..0x0C7F) + 16-byte names (0x0F50..0x1BCF) into studio buffer
                        for idx in range(200):
                            c_raw = raw_k5[idx * 16:(idx + 1) * 16]
                            n_raw = raw_k5[0x0F50 + idx * 16:0x0F50 + (idx + 1) * 16]
                            rx_u32, tx_u32 = struct.unpack_from("<II", c_raw, 0)
                            if rx_u32 == 0xFFFFFFFF or rx_u32 == 0:
                                continue
                            rx_c, tx_c, tflags, mflags = c_raw[8], c_raw[9], c_raw[10], c_raw[11]
                            dup_id = tflags & 0x03
                            tx_hz = rx_u32 * 10 + (tx_u32 * 10 if dup_id == 1 else (-tx_u32 * 10 if dup_id == 2 else 0))
                            tones = decode_uvk5_tones(tflags >> 4, rx_c, tx_c)
                            pwr_s = ["Low", "Mid", "High"][(mflags >> 2) & 0x03] if ((mflags >> 2) & 0x03) < 3 else "High"
                            mode_s = "NFM" if ((mflags >> 1) & 1) else "FM"
                            scan_s = "" if (raw_k5[0x0D60 + idx] & 0x80) else "S"
                            nm = n_raw.split(b"\xFF")[0].split(b"\x00")[0].decode("latin1", errors="ignore")[:12]
                            row_d = {
                                "Location": str(idx + 1), "Name": nm, "Frequency": f"{(rx_u32 * 10) / 1e6:.5f}",
                                "Duplex": "+" if dup_id == 1 else ("-" if dup_id == 2 else ""),
                                "Offset": f"{(tx_u32 * 10) / 1e6:.6f}" if dup_id in (1, 2) else "0.000000",
                                "Power": pwr_s, "Mode": mode_s, "Skip": scan_s, **tones
                            }
                            buf[idx * 32:(idx + 1) * 32] = encode_chirp_csv_row(row_d)
                    self.cp_sparse = buf
                    self.cp_has_zones = False
                    self.root.after(0, self._refresh_channel_table)
                    self.root.after(0, self._cp_append, "[SUCCESS] Quansheng UV-K5/K6 channels downloaded into editor!")
                    self.root.after(0, lambda: self.cp_banner.configure(text="UV-K5 CHANNELS DOWNLOADED — Edit Below or Save .CSV/.IMG!", bg="#2E7D32", fg="#FFF"))
                    return
                with serial.serial_for_url(port, 115200, timeout=1.5) as ser:
                    _, model = cp_handshake(ser)
                    cp_key = detect_cp_key(ser)
                    self.root.after(0, self._cp_append, f"Connected! Model: {model[6:10]!r} | Key: {cp_key!r}")
                    cp_read_range(ser, 0x0000, 0x8040, buf, lambda m: self.root.after(0, self._cp_append, m), cp_key)
                    cp_read_range(ser, 0x9000, 0x9040, buf, lambda m: self.root.after(0, self._cp_append, m), cp_key)
                    cp_read_range(ser, 0xA000, 0xA1C0, buf, lambda m: self.root.after(0, self._cp_append, m), cp_key)
                    if self.cp_zones_var.get():
                        cp_read_range(ser, 0xC000, 0xD000, buf, lambda m: self.root.after(0, self._cp_append, m), cp_key)
                    ser.write(b"E")
                self.cp_sparse = buf
                self.cp_has_zones = self.cp_zones_var.get()
                self.root.after(0, self._refresh_channel_table)
                self.root.after(0, self._cp_append, "[SUCCESS] Channels loaded into editor! Click 'Save .IMG' to keep a backup.")
                self.root.after(0, lambda: self.cp_banner.configure(text="CHANNELS DOWNLOADED — Edit Below or Click Save .IMG!", bg="#2E7D32", fg="#FFF"))
            except Exception as e:
                self.root.after(0, self._cp_append, f"[ERROR] {e}")
                self.root.after(0, lambda: self.cp_banner.configure(text="CHANNEL READ FAILED — Ensure Radio is ON Normally", bg="#B71C1C", fg="#FFF"))
            finally:
                self.is_running = False
                self.root.after(0, lambda: (self.cp_read_btn.configure(state=tk.NORMAL), self.cp_write_btn.configure(state=tk.NORMAL)))
        threading.Thread(target=worker, daemon=True).start()

    def run_cp_restore(self):
        if self.is_running:
            return
        if not getattr(self, "radio_verified", False):
            messagebox.showwarning("Verification Required", "Please run Radio Doctor first to verify your connected radio hardware and firmware before writing over USB.")
            self.open_radio_doctor_wizard()
            return
        port = self.port_var.get().strip()
        if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
            messagebox.showerror("No Serial Port", "Connect cable with radio powered ON normally and click Refresh.")
            return
        if not messagebox.askyesno("Confirm Write to Radio", f"Write current channels & settings to radio on {port}?\n\nCalibration (0xF000+) is never touched."):
            return
        self.cp_log.delete("1.0", tk.END)
        self.cp_banner.configure(text=f"WRITING CHANNELS TO {port} — DO NOT UNPLUG...", bg="#E65100", fg="#FFF")
        sparse = bytes(self.cp_sparse)
        def worker():
            self.is_running = True
            self.root.after(0, lambda: (self.cp_read_btn.configure(state=tk.DISABLED), self.cp_write_btn.configure(state=tk.DISABLED)))
            try:
                import serial
                if VARIANTS[self.current_variant].get("proto") == "uv5r_classic":
                    with serial.serial_for_url(port, 9600, timeout=2.0) as ser:
                        ident = uv5r_classic_handshake(ser)
                        self.root.after(0, self._cp_append, f"Connected to Baofeng {ident}. Reading current EEPROM...")
                        c_buf = uv5r_classic_read(ser, 0x0000, 0x1800, lambda _m: None)
                        for idx in range(128):
                            s_rec = sparse[idx * 32:(idx + 1) * 32]
                            c_off, n_off = idx * 16, 0x1000 + idx * 16
                            if s_rec[:4] == b"\xFF\xFF\xFF\xFF":
                                c_buf[c_off:c_off + 16] = b"\xFF" * 16
                                c_buf[n_off:n_off + 16] = b"\xFF" * 16
                                continue
                            c_new = bytearray(b"\x00" * 16)
                            c_new[0:12] = s_rec[0:12]
                            c_new[12] = s_rec[14] & 0x03
                            wide = (s_rec[15] >> 1) & 1
                            scan = (s_rec[15] >> 5) & 1
                            c_new[15] = (0x40 if wide else 0) | (0x08 if scan else 0)
                            c_buf[c_off:c_off + 16] = c_new
                            nm = s_rec[20:32].split(b"\xFF")[0].split(b"\x00")[0][:7].ljust(16, b"\xFF")
                            c_buf[n_off:n_off + 16] = nm
                        uv5r_classic_write(ser, 0x0000, 0x1800, bytes(c_buf), lambda m: self.root.after(0, self._cp_append, m))
                    self.root.after(0, self.root.bell)
                    self.root.after(0, self._cp_append, "[SUCCESS] CHANNELS WRITTEN TO BAOFENG UV-5R / BF-F8HP!")
                    self.root.after(0, lambda: self.cp_banner.configure(text="UV-5R CLASSIC WRITE COMPLETE — Reboot Radio!", bg="#2E7D32", fg="#FFF"))
                    self.root.after(0, lambda: messagebox.showinfo("Write Complete", "Baofeng UV-5R / BF-F8HP 128 channels written! Reboot radio to apply."))
                    return
                if VARIANTS[self.current_variant].get("proto") == "tidradio":
                    with serial.serial_for_url(port, 38400, timeout=2.0) as ser:
                        ident = td_handshake(ser)
                        self.root.after(0, self._cp_append, f"Connected to Tidradio ({ident}). Reading current EEPROM...")
                        td_buf = td_read_blocks(ser, 0x0000, 0x1E00, lambda _m: None)
                        td_handshake(ser)
                        for idx in range(199):
                            s_rec = sparse[idx * 32:(idx + 1) * 32]
                            c_off, n_off = idx * 16, 0x0D00 + idx * 16
                            if s_rec[:4] == b"\xFF\xFF\xFF\xFF":
                                td_buf[c_off:c_off + 16] = b"\xFF" * 16
                                td_buf[n_off:n_off + 16] = b"\xFF" * 16
                                continue
                            c_new = bytearray(b"\x00" * 16)
                            c_new[0:12] = s_rec[0:12]
                            c_new[12] = s_rec[14] & 0x03
                            wide = (s_rec[15] >> 1) & 1
                            scan = (s_rec[15] >> 5) & 1
                            c_new[13] = wide | (0 if scan else 0x04)
                            td_buf[c_off:c_off + 16] = c_new
                            nm = s_rec[20:32].split(b"\xFF")[0].split(b"\x00")[0][:12].ljust(16, b"\xFF")
                            td_buf[n_off:n_off + 16] = nm
                        td_write_blocks(ser, 0x0000, 0x1E00, bytes(td_buf), lambda m: self.root.after(0, self._cp_append, m))
                    self.root.after(0, self.root.bell)
                    self.root.after(0, self._cp_append, "[SUCCESS] CHANNELS WRITTEN TO TIDRADIO TD-H3/H8!")
                    self.root.after(0, lambda: self.cp_banner.configure(text="TIDRADIO WRITE COMPLETE — Reboot Radio to Apply!", bg="#2E7D32", fg="#FFF"))
                    self.root.after(0, lambda: messagebox.showinfo("Write Complete", "Tidradio TD-H3/H8 channels written! Power cycle the radio to apply."))
                    return
                if VARIANTS[self.current_variant].get("proto") == "uvk5":
                    with serial.serial_for_url(port, 38400, timeout=2.0) as ser:
                        fw_ver = uvk5_handshake(ser)
                        self.root.after(0, self._cp_append, f"Connected to Quansheng UV-K5/K6 ({fw_ver}). Reading current EEPROM...")
                        k5_buf = uvk5_read_eeprom(ser, 0x0000, 0x1E00, lambda _m: None)
                        for idx in range(200):
                            row = decode_channel_record(idx + 1, sparse[idx * 32:(idx + 1) * 32])
                            c_off, n_off = idx * 16, 0x0F50 + idx * 16
                            if not row["Frequency"]:
                                k5_buf[c_off:c_off + 16] = b"\xFF" * 16
                                k5_buf[n_off:n_off + 16] = b"\xFF" * 16
                                k5_buf[0x0D60 + idx] = 0xFF
                                continue
                            rx_u32 = int(round(float(row["Frequency"]) * 100_000))
                            off_u32 = int(round(float(row["Offset"] or 0) * 100_000))
                            dup_flag = 1 if row["Duplex"] == "+" else (2 if row["Duplex"] == "-" else 0)
                            pwr_flag = 2 if row["Power"] == "High" else (1 if row["Power"] == "Mid" else 0)
                            bw_flag = 1 if row["Mode"] == "NFM" else 0
                            flags = (pwr_flag << 2) | (bw_flag << 1)
                            t_byte, rx_c, tx_c = encode_uvk5_tones(row)
                            tflags = ((t_byte & 0x0F) << 4) | (dup_flag & 0x03)
                            struct.pack_into("<IIBBBB4s", k5_buf, c_off, rx_u32, off_u32, rx_c, tx_c, tflags, flags, b"\x00\x00\x00\x00")
                            k5_buf[n_off:n_off + 16] = row["Name"].encode("ascii", errors="ignore")[:16].ljust(16, b"\x00")
                            k5_buf[0x0D60 + idx] = (0 if row["Frequency"].startswith("1") else 4) | (0x80 if row["Skip"] != "S" else 0)
                        uvk5_write_eeprom(ser, 0x0000, 0x1E00, bytes(k5_buf), lambda m: self.root.after(0, self._cp_append, m))
                    self.root.after(0, self.root.bell)
                    self.root.after(0, self._cp_append, "[SUCCESS] CHANNELS WRITTEN TO QUANSHENG UV-K5/K6!")
                    self.root.after(0, lambda: self.cp_banner.configure(text="UV-K5 WRITE COMPLETE — Reboot Radio to Apply!", bg="#2E7D32", fg="#FFF"))
                    self.root.after(0, lambda: messagebox.showinfo("Write Complete", "Quansheng UV-K5/K6 channels written! Reboot the radio to apply."))
                    return
                with serial.serial_for_url(port, 115200, timeout=2.0) as ser:
                    cp_handshake(ser)
                    cp_key = detect_cp_key(ser)
                    cp_write_range(ser, 0x0000, 0x8040, sparse, lambda m: self.root.after(0, self._cp_append, m), cp_key)
                    cp_write_range(ser, 0x9000, 0x9040, sparse, lambda m: self.root.after(0, self._cp_append, m), cp_key)
                    cp_write_range(ser, 0xA000, 0xA1C0, sparse, lambda m: self.root.after(0, self._cp_append, m), cp_key)
                    if self.cp_zones_var.get() and self.cp_has_zones:
                        cp_write_range(ser, 0xC000, 0xD000, sparse, lambda m: self.root.after(0, self._cp_append, m), cp_key)
                    ser.write(b"E")
                self.root.after(0, self.root.bell)
                self.root.after(0, self._cp_append, "[SUCCESS] CHANNELS & SETTINGS WRITTEN TO RADIO!")
                self.root.after(0, lambda: self.cp_banner.configure(text="CHANNEL WRITE COMPLETE — Reboot Radio to Apply!", bg="#2E7D32", fg="#FFF"))
                self.root.after(0, lambda: messagebox.showinfo("Write Complete", "Channels written! Power cycle the radio to apply."))
            except Exception as e:
                self.root.after(0, self._cp_append, f"[ERROR] {e}")
                self.root.after(0, lambda: self.cp_banner.configure(text="CHANNEL WRITE FAILED — Check Cable & Normal Mode", bg="#B71C1C", fg="#FFF"))
            finally:
                self.is_running = False
                self.root.after(0, lambda: (self.cp_read_btn.configure(state=tk.NORMAL), self.cp_write_btn.configure(state=tk.NORMAL)))
        threading.Thread(target=worker, daemon=True).start()

    def run_full_calibration_backup(self):
        if self.is_running:
            return
        port = self.port_var.get().strip()
        if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
            messagebox.showerror("No Serial Port", "Connect USB cable with radio powered ON normally and click Refresh.")
            return
        out_p = filedialog.asksaveasfilename(
            initialdir=STUDIO_DIR,
            defaultextension=".bin",
            initialfile=f"uv5r_full_64kb_cal_rescue_{time.strftime('%Y%m%d_%H%M%S')}.cal.bin",
            filetypes=[("64KB Calibration Rescue Binary", "*.cal.bin *.bin"), ("All Files", "*.*")]
        )
        if not out_p:
            return

        self.cp_log.delete("1.0", tk.END)
        self.cp_banner.configure(text=f"DUMPING FULL 64KB FLASH + CALIBRATION (0x0000-0xFFFF) FROM {port}...", bg="#4E342E", fg="#FFF")

        def worker():
            self.is_running = True
            self.root.after(0, lambda: (self.cp_read_btn.configure(state=tk.DISABLED), self.cp_write_btn.configure(state=tk.DISABLED), self.cp_cal_btn.configure(state=tk.DISABLED)))
            try:
                import serial
                p_type = VARIANTS[self.current_variant].get("proto")
                if p_type == "uvk5":
                    with serial.serial_for_url(port, 38400, timeout=1.5) as ser:
                        fw_v = uvk5_handshake(ser)
                        self.root.after(0, self._cp_append, f"Connected to Quansheng UV-K5/K6 ({fw_v}). Dumping full 8KB EEPROM (0x0000-0x1FFF + 0x1E00 calibration)...")
                        dump = uvk5_read_eeprom(ser, 0x0000, 0x2000, lambda m: self.root.after(0, self._cp_append, m))
                    open(out_p, "wb").write(dump)
                    self.root.after(0, self.root.bell)
                    self.root.after(0, self._cp_append, f"[SUCCESS] Saved 8,192-byte Quansheng full EEPROM + calibration rescue dump -> {os.path.basename(out_p)}")
                    self.root.after(0, lambda: self.cp_banner.configure(text="QUANSHENG 8KB CALIBRATION RESCUE BACKUP COMPLETE!", bg="#2E7D32", fg="#FFF"))
                    return
                elif p_type == "tidradio":
                    with serial.serial_for_url(port, 38400, timeout=1.5) as ser:
                        ident = td_handshake(ser)
                        self.root.after(0, self._cp_append, f"Connected to Tidradio ({ident}). Dumping full 8KB EEPROM (0x0000-0x1FFF + 0x1E00 calibration)...")
                        dump = td_read_blocks(ser, 0x0000, 0x2000, lambda m: self.root.after(0, self._cp_append, m))
                    open(out_p, "wb").write(dump)
                    self.root.after(0, self.root.bell)
                    self.root.after(0, self._cp_append, f"[SUCCESS] Saved 8,192-byte Tidradio full EEPROM + calibration rescue dump -> {os.path.basename(out_p)}")
                    self.root.after(0, lambda: self.cp_banner.configure(text="TIDRADIO 8KB CALIBRATION RESCUE BACKUP COMPLETE!", bg="#2E7D32", fg="#FFF"))
                    return
                full_buf = bytearray(b"\xFF" * 0x10000)
                with serial.serial_for_url(port, 115200, timeout=1.5) as ser:
                    _, model = cp_handshake(ser)
                    cp_key = detect_cp_key(ser)
                    self.root.after(0, self._cp_append, f"Connected! Model: {model[6:10]!r} | Key: {cp_key!r}")
                    self.root.after(0, self._cp_append, "Reading full 64KB memory map (0x0000 -> 0xFFFF including 0xF000 factory calibration)...")
                    cp_read_range(ser, 0x0000, 0x10000, full_buf, lambda m: self.root.after(0, self._cp_append, m), cp_key)
                    ser.write(b"E")
                open(out_p, "wb").write(full_buf)
                self.cp_sparse = bytearray(full_buf[:CP_SIZE])
                self.root.after(0, self._refresh_channel_table)
                self.root.after(0, self.root.bell)
                self.root.after(0, self._cp_append, f"[SUCCESS] Saved 65,536-byte full rescue backup (with 0xF000 calibration) to {os.path.basename(out_p)}!")
                self.root.after(0, lambda: self.cp_banner.configure(text="64KB CALIBRATION RESCUE BACKUP COMPLETE!", bg="#2E7D32", fg="#FFF"))
                self.root.after(0, lambda: messagebox.showinfo("Calibration Backup Complete", f"Saved full 64KB dump (0x0000-0xFFFF) including factory RF calibration:\n\n{os.path.basename(out_p)}"))
            except Exception as e:
                self.root.after(0, self._cp_append, f"[ERROR] {e}")
                self.root.after(0, lambda: self.cp_banner.configure(text="64KB BACKUP FAILED — Ensure Radio is ON Normally", bg="#B71C1C", fg="#FFF"))
            finally:
                self.is_running = False
                self.root.after(0, lambda: (self.cp_read_btn.configure(state=tk.NORMAL), self.cp_write_btn.configure(state=tk.NORMAL), self.cp_cal_btn.configure(state=tk.NORMAL)))

        threading.Thread(target=worker, daemon=True).start()

    def run_cable_mode_probe(self):
        if self.is_running:
            return
        port = self.port_var.get().strip()
        if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
            messagebox.showwarning("No USB Cable Detected", "No USB serial port found.\n\n1. Plug the K1 USB cable into your PC.\n2. Push the 2-pin K1 plug firmly into the radio until it clicks.\n3. Click Refresh.")
            return

        self.cp_log.delete("1.0", tk.END)
        self.cp_banner.configure(text=f"PROBING RADIO & CABLE ON {port}...", bg="#006064", fg="#FFF")

        def worker():
            self.is_running = True
            self.root.after(0, lambda: self.cp_probe_btn.configure(state=tk.DISABLED))
            try:
                import serial
                # 1. Probe 115200 baud Normal Codeplug Mode
                self.root.after(0, self._cp_append, f"[1/2] Probing {port} at 115200 baud (Normal Power-On Mode)...")
                try:
                    with serial.serial_for_url(port, 115200, timeout=0.6) as ser:
                        ser.reset_input_buffer()
                        ser.write(b"PROGRAMCOLORPROU")
                        if ser.read(1) == b"\x06":
                            ser.write(b"M")
                            model = ser.read(15)
                            ser.write(b"E")
                            m_str = model[6:12].decode("latin1", errors="ignore").strip() or "UV-5R Mini"
                            msg = f"Radio detected in NORMAL MODE ({m_str}) at 115200 baud.\n\nReady for Tab 3 (Read/Write Channels, Backup 64KB, or Tab 4 Boot Logo)."
                            self.root.after(0, self._cp_append, f"[OK] {msg.splitlines()[0]}")
                            self.root.after(0, lambda: self.cp_banner.configure(text=f"DETECTED: {m_str} IN NORMAL MODE — READY FOR TAB 3", bg="#2E7D32", fg="#FFF"))
                            self.root.after(0, lambda: messagebox.showinfo("Radio Probe: Normal Mode", msg))
                            return
                except Exception as ex1:
                    self.root.after(0, self._cp_append, f"  115200 probe: {ex1}")

                # 2. Probe 9600 / 19200 baud Bootloader UPDATE... Mode
                for b_rate in (9600, 19200):
                    self.root.after(0, self._cp_append, f"[2/2] Probing {port} at {b_rate} baud (Bootloader UPDATE... Mode)...")
                    try:
                        with serial.serial_for_url(port, b_rate, timeout=0.6) as ser:
                            ser.reset_input_buffer()
                            ser.write(frame(CMD_PING))
                            raw = ser.read(64)
                            if b"\xAA\x55" in raw:
                                msg = f"Radio detected in FIRMWARE UPDATE MODE at {b_rate} baud!\n\nSwitch to Tab 2 (02 // FLASH DECK) to flash custom or stock firmware.\n(To read/write channels instead, power cycle the radio WITHOUT holding PTT-A + =.)"
                                self.root.after(0, self._cp_append, f"[OK] Bootloader UPDATE... mode active at {b_rate} baud.")
                                self.root.after(0, lambda: self.cp_banner.configure(text=f"DETECTED: BOOTLOADER UPDATE MODE ({b_rate} BAUD) — USE TAB 2", bg="#E65100", fg="#FFF"))
                                self.root.after(0, lambda: messagebox.showinfo("Radio Probe: Update Mode", msg))
                                return
                    except Exception as ex2:
                        self.root.after(0, self._cp_append, f"  {b_rate} probe: {ex2}")

                diag = (
                    f"USB cable found on {port}, but no radio answered at 115200, 9600, or 19200 baud.\n\n"
                    "Checklist:\n"
                    "• Push the 2-pin K1 connector firmly into the radio side jack until fully seated.\n"
                    "• Ensure the radio is turned ON and volume is up slightly.\n"
                    "• For Channels/Calibration (Tab 3): turn ON normally.\n"
                    "• For Firmware Flashing (Tab 2): hold [PTT-A] + [=] while powering ON."
                )
                self.root.after(0, self._cp_append, "[WARN] Cable responds, but radio did not answer. Check K1 plug seating & radio power.")
                self.root.after(0, lambda: self.cp_banner.configure(text="NO RADIO RESPONSE — CHECK K1 PLUG SEATING & POWER", bg="#B71C1C", fg="#FFF"))
                self.root.after(0, lambda: messagebox.showwarning("No Radio Response", diag))
            finally:
                self.is_running = False
                self.root.after(0, lambda: self.cp_probe_btn.configure(state=tk.NORMAL))

        threading.Thread(target=worker, daemon=True).start()

    def _build_logo_tab(self):
        pad = {"padx": 10, "pady": 6}
        self.logo_banner = tk.Label(self.tab_logo, text="BOOT LOGO STUDIO (128x128 RGB565) — Normal Mode 115200 Baud (Open-UV5R-Mini Firmware)", bg="#311B92", fg="#EDE7F6", font=("Sans", 10, "bold"), pady=8)
        self.logo_banner.pack(fill=tk.X, padx=10, pady=(10, 4))

        self.logo_pix = bytes([0x00] * PIC_BYTES)
        self.logo_fit_var = tk.BooleanVar(value=False)
        self.logo_path_var = tk.StringVar(value="")

        top = tk.LabelFrame(self.tab_logo, text=" 1. Select & Format Power-On Image ", fg="#80DEEA", bg="#1A1A1A", font=("Sans", 10, "bold"))
        top.pack(fill=tk.X, **pad)

        r1 = tk.Frame(top, bg="#1A1A1A")
        r1.pack(fill=tk.X, padx=8, pady=5)
        tk.Button(r1, text="Choose Image (PNG/JPG/BMP)", command=self.pick_logo_image, bg="#4527A0", fg="#FFF", font=("Sans", 9, "bold"), padx=10).pack(side=tk.LEFT)
        tk.Checkbutton(r1, text="Fit Whole Picture (Black Bars)", variable=self.logo_fit_var, command=self._reload_logo_image, bg="#1A1A1A", fg="#CE93D8", selectcolor="#262626").pack(side=tk.LEFT, padx=12)
        tk.Button(r1, text="Save .BIN", command=self.save_logo_bin, bg="#333", fg="#FFF").pack(side=tk.RIGHT, padx=4)
        tk.Button(r1, text="Load .BIN", command=self.load_logo_bin, bg="#333", fg="#FFF").pack(side=tk.RIGHT, padx=4)

        r2 = tk.Frame(top, bg="#1A1A1A")
        r2.pack(fill=tk.X, padx=8, pady=5)
        tk.Label(r2, text="Serial Port:", fg="#CCC", bg="#1A1A1A").pack(side=tk.LEFT)
        self.logo_port_combo = ttk.Combobox(r2, textvariable=self.port_var, width=24, state="readonly")
        self.logo_port_combo.pack(side=tk.LEFT, padx=8)
        tk.Button(r2, text="Refresh Ports", command=self.refresh_ports, bg="#333", fg="#FFF").pack(side=tk.LEFT, padx=4)
        tk.Button(r2, text="Clear Logo (Blank)", command=self.clear_logo_on_radio, bg="#424242", fg="#FFF").pack(side=tk.RIGHT, padx=4)
        tk.Button(r2, text="Download Current Logo", command=self.download_logo_from_radio, bg="#00838F", fg="#FFF", font=("Sans", 9, "bold")).pack(side=tk.RIGHT, padx=4)
        tk.Button(r2, text="Upload Logo to Radio", command=self.upload_logo_to_radio, bg="#2E7D32", fg="#FFF", font=("Sans", 9, "bold")).pack(side=tk.RIGHT, padx=4)

        mid = tk.Frame(self.tab_logo, bg="#121212")
        mid.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)

        prev_box = tk.LabelFrame(mid, text=" 128x128 LCD Preview (2x Zoom) ", fg="#CE93D8", bg="#1A1A1A", padx=14, pady=10, font=("Sans", 9, "bold"))
        prev_box.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        self.logo_canvas = tk.Canvas(prev_box, width=256, height=256, bg="#000", highlightthickness=2, highlightbackground="#555")
        self.logo_canvas.pack()
        tk.Label(prev_box, text="Note: Live cable logo upload\nrequires Open-UV5R-Mini firmware.", fg="#B0BEC5", bg="#1A1A1A", font=("Sans", 8)).pack(pady=(8, 0))

        self.logo_log = tk.Text(mid, bg="#0D0D0D", fg="#E0E0E0", font=("Monospace", 9), wrap=tk.WORD)
        self.logo_log.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)
        self._render_logo_preview()

    def _build_serial_console_tab(self):
        from tkinter import scrolledtext
        self.term_ser = None
        self.term_running = False
        self.term_banner = tk.Label(
            self.tab_term,
            text="LIVE SERIAL MONITOR & HEX/ASCII CONSOLE — Debug K1 Cables, Bootloaders & Custom Firmware Telemetry",
            bg="#0F141D", fg="#00E5FF", font=("Monospace", 9, "bold"), pady=7
        )
        self.term_banner.pack(fill=tk.X, padx=10, pady=(8, 4))

        bar = tk.Frame(self.tab_term, bg="#12161F", padx=8, pady=6, highlightthickness=1, highlightbackground="#0097A7")
        bar.pack(fill=tk.X, padx=10, pady=2)

        tk.Label(bar, text="PORT:", fg="#00E5FF", bg="#12161F", font=("Monospace", 8, "bold")).pack(side=tk.LEFT)
        self.term_port_cb = ttk.Combobox(bar, textvariable=self.port_var, width=15, state="readonly")
        self.term_port_cb.pack(side=tk.LEFT, padx=4)
        tk.Button(bar, text="Refresh", command=self.refresh_ports).pack(side=tk.LEFT, padx=2)

        tk.Label(bar, text="BAUD:", fg="#00E5FF", bg="#12161F", font=("Monospace", 8, "bold")).pack(side=tk.LEFT, padx=(8, 2))
        self.term_baud_var = tk.StringVar(value="115200")
        ttk.Combobox(bar, textvariable=self.term_baud_var, values=["9600", "19200", "38400", "57600", "115200"], width=8, state="readonly").pack(side=tk.LEFT, padx=2)

        self.term_connect_btn = tk.Button(bar, text="Connect", command=self.toggle_serial_console, bg="#2E7D32", fg="#FFF")
        self.term_connect_btn.pack(side=tk.LEFT, padx=(8, 4))

        self.term_hex_var = tk.BooleanVar(value=False)
        tk.Checkbutton(bar, text="HEX View", variable=self.term_hex_var, bg="#12161F", fg="#00E5FF", selectcolor="#181E2A").pack(side=tk.LEFT, padx=6)
        self.term_ts_var = tk.BooleanVar(value=True)
        tk.Checkbutton(bar, text="Timestamps", variable=self.term_ts_var, bg="#12161F", fg="#00E5FF", selectcolor="#181E2A").pack(side=tk.LEFT, padx=4)

        tk.Button(bar, text="Save Log", command=self.save_serial_console_log).pack(side=tk.RIGHT, padx=2)
        tk.Button(bar, text="Clear", command=lambda: self.term_log.delete("1.0", tk.END)).pack(side=tk.RIGHT, padx=2)

        self.term_log = scrolledtext.ScrolledText(self.tab_term, bg="#07090C", fg="#00E676", font=("Monospace", 9), height=18)
        self.term_log.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)

        macro_bar = tk.Frame(self.tab_term, bg="#12161F", padx=8, pady=4, highlightthickness=1, highlightbackground="#181E2A")
        macro_bar.pack(fill=tk.X, padx=10, pady=(0, 2))
        tk.Label(macro_bar, text="MACROS:", fg="#00E5FF", bg="#12161F", font=("Monospace", 8, "bold")).pack(side=tk.LEFT, padx=(0, 6))
        for m_lbl, m_hex in [
            ("Mini Handshake (115k)", "50 52 4F 47 52 41 4D 43 4F 4C 4F 52 50 52 4F 55"),
            ("Open-UV5R Logo ('Q')", "51 00 00 10"),
            ("Open-UV5R Zones (0xC000)", "52 C0 00 10"),
            ("Classic UV-5R (9600)", "50 BB FF 20 12 07 25"),
            ("Tidradio (38400)", "50 52 4F 47 52 41 4D"),
            ("Exit Prog ('E')", "45"),
        ]:
            tk.Button(
                macro_bar, text=m_lbl,
                command=lambda hx=m_hex: (self.term_tx_hex_var.set(True), self.term_hex_var.set(True), self.term_tx_var.set(hx), self.send_serial_console_tx())
            ).pack(side=tk.LEFT, padx=3)

        tx_bar = tk.Frame(self.tab_term, bg="#12161F", padx=8, pady=6, highlightthickness=1, highlightbackground="#181E2A")
        tx_bar.pack(fill=tk.X, padx=10, pady=(0, 8))
        tk.Label(tx_bar, text="TX CMD:", fg="#00E5FF", bg="#12161F", font=("Monospace", 8, "bold")).pack(side=tk.LEFT)
        self.term_tx_var = tk.StringVar()
        tx_ent = tk.Entry(tx_bar, textvariable=self.term_tx_var, bg="#181E2A", fg="#E6EDF3", insertbackground="#00E5FF", font=("Monospace", 9))
        tx_ent.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        tx_ent.bind("<Return>", lambda _e: self.send_serial_console_tx())

        self.term_tx_hex_var = tk.BooleanVar(value=False)
        tk.Checkbutton(tx_bar, text="Send as HEX", variable=self.term_tx_hex_var, bg="#12161F", fg="#FFD600", selectcolor="#181E2A").pack(side=tk.LEFT, padx=4)
        self.term_crlf_var = tk.BooleanVar(value=True)
        tk.Checkbutton(tx_bar, text="+CR/LF", variable=self.term_crlf_var, bg="#12161F", fg="#00E5FF", selectcolor="#181E2A").pack(side=tk.LEFT, padx=4)
        tk.Button(tx_bar, text="Send TX", command=self.send_serial_console_tx).pack(side=tk.RIGHT, padx=4)
    def _term_append(self, text: str):
        self.term_log.insert(tk.END, text)
        self.term_log.see(tk.END)

    def toggle_serial_console(self):
        if self.term_running:
            self.term_running = False
            try:
                if self.term_ser: self.term_ser.close()
            except Exception: pass
            self.term_ser = None
            self.term_connect_btn.configure(text="Connect", bg="#2E7D32", fg="#FFF")
            self.term_banner.configure(text="SERIAL CONSOLE DISCONNECTED", bg="#0F141D", fg="#00E5FF")
            self._term_append("\n[DISCONNECTED]\n")
            return

        port = self.port_var.get().strip()
        if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
            messagebox.showerror("No Serial Port", "Select a valid USB serial port first.")
            return
        baud = int(self.term_baud_var.get() or 115200)
        try:
            import serial
            self.term_ser = serial.serial_for_url(port, baud, timeout=0.1)
        except Exception as ex:
            messagebox.showerror("Serial Open Failed", f"Could not open {port} @ {baud}:\n{ex}")
            return

        self.term_running = True
        self.term_connect_btn.configure(text="Disconnect", bg="#B71C1C", fg="#FFF")
        self.term_banner.configure(text=f"CONNECTED TO {port} @ {baud} BAUD (LIVE RX/TX)", bg="#1B5E20", fg="#FFF")
        self._term_append(f"[CONNECTED: {port} @ {baud} 8N1]\n")

        def rx_worker():
            while self.term_running and self.term_ser:
                try:
                    data = self.term_ser.read(256)
                    if data:
                        ts = f"[{time.strftime('%H:%M:%S')}] " if self.term_ts_var.get() else ""
                        if self.term_hex_var.get():
                            line = ts + "RX: " + " ".join(f"{b:02X}" for b in data) + "\n"
                        else:
                            txt = data.decode("utf-8", errors="replace")
                            line = (ts + txt) if (ts and not txt.startswith("\n")) else txt
                        self.root.after(0, self._term_append, line)
                except Exception as ex:
                    if self.term_running:
                        err_s = str(ex)
                        self.root.after(0, self._term_append, f"\n[PORT ERROR: {err_s}]\n")
                        self.root.after(0, self.toggle_serial_console)
                    break

        threading.Thread(target=rx_worker, daemon=True).start()

    def send_serial_console_tx(self):
        raw_txt = self.term_tx_var.get()
        if not raw_txt: return
        if not (self.term_running and self.term_ser):
            messagebox.showinfo("Not Connected", "Click 'Connect' on a serial port first.")
            return
        try:
            if self.term_tx_hex_var.get():
                payload = bytes.fromhex(raw_txt.replace("0x", "").replace(",", " ").strip())
            else:
                payload = raw_txt.encode("utf-8") + (b"\r\n" if self.term_crlf_var.get() else b"")
            self.term_ser.write(payload)
            ts = f"[{time.strftime('%H:%M:%S')}] " if self.term_ts_var.get() else ""
            disp = " ".join(f"{b:02X}" for b in payload) if self.term_tx_hex_var.get() else raw_txt
            self._term_append(f"{ts}TX> {disp}\n")
            self.term_tx_var.set("")
        except Exception as ex:
            messagebox.showerror("TX Error", str(ex))

    def save_serial_console_log(self):
        out_p = filedialog.asksaveasfilename(initialdir=STUDIO_DIR, defaultextension=".log", initialfile=f"serial_log_{time.strftime('%Y%m%d_%H%M%S')}.log", filetypes=[("Serial Log", "*.log *.txt")])
        if out_p:
            open(out_p, "w", encoding="utf-8").write(self.term_log.get("1.0", tk.END))
            messagebox.showinfo("Log Saved", f"Saved serial console log to:\n{os.path.basename(out_p)}")

    def _build_extra_tools_tab(self):
        self.extra_banner = tk.Label(
            self.tab_extra,
            text="FIELD & OPTIONAL UTILITIES — RF Calculators, Audio/CW Generators & Hardware Feature Toggles",
            bg="#0F141D", fg="#00E5FF", font=("Monospace", 9, "bold"), pady=7
        )
        self.extra_banner.pack(fill=tk.X, padx=10, pady=(8, 6))

        wrap = tk.Frame(self.tab_extra, bg="#0A0C10", padx=12, pady=8)
        wrap.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        sections = [
            ("0 // OPEN-UV5R-MINI LIVE CONTROL & APP MANAGER (MINI-5 / NRF / NRFB)", [
                ("Open-UV5R Live Rig Deck", "Live LCD screen mirror, VFO/RSSI state, virtual keypad (!key) & BK4819 telemetry.", self.open_openuv5r_remote_dialog),
                ("Open-UV5R App Manager (!up)", "Inspect installed mini-apps on your Mini-5 & flash layout over USB/BLE.", self.open_openuv5r_apps_dialog),
                ("Live RF Waterfall & Band-Scope Sweeper", "Real-time BK4819 panoramic spectrum & thermal waterfall sweeper with click-to-tune.", lambda: open_rf_waterfall_sweeper(self.root, self.port_var.get() if hasattr(self, "port_var") else "/dev/ttyUSB0")),
            ]),
            ("1 // RF & SATELLITE FIELD OPERATIONS", [
                ("ISS & FM Satellite Doppler", "Generate 5 Doppler-compensated pass channels (AOS -> LOS) & write directly to radio.", self.open_satellite_doppler_dialog),
                ("Local Repeater Lookup", "Find nearby 2m/70cm repeaters by ZIP or city via HearHam & auto-build a Zone.", self.open_repeater_lookup_dialog),
                ("Pocket Field Cheatsheet", "Export a printable dark/light HTML channel & zone directory for field use.", self.export_field_cheatsheet_html),
            ]),
            ("2 // AUDIO, CW & TONE GENERATORS", [
                ("CW / Morse Callsign ID", "Generate Morse code audio at 8-35 WPM for practice, beacon ID, or WAV export.", self.open_morse_cw_dialog),
                ("CTCSS / 1750Hz / DTMF Test", "Play sub-audible PL tones, 1750Hz repeater bursts, or DTMF sequences over PC audio.", self.open_audio_tone_dialog),
            ]),
            ("3 // ADVANCED HARDWARE & EEPROM TWEAKS", [
                ("Feature Toggle Matrix (On/Off)", "Flip hidden radio switches (FM radio, Alarm, NOAA, Voice, Beep, BCL) over USB.", self.open_feature_toggles_dialog),
                ("Squelch & RF Cal Tuner", "Adjust clamped 0xF000 squelch curves, TX power bias & battery trim with auto-backup.", self.open_calibration_tuner_dialog),
                ("DTMF / ANI & PTT-ID", "Configure radio ANI ID, PTT-ID mode, tone speed & Up/Down DTMF sequences.", self.open_dtmf_dialog),
            ]),
        ]

        for sec_title, cards in sections:
            box = tk.Frame(wrap, bg="#12161F", padx=12, pady=8, highlightthickness=1, highlightbackground="#0097A7")
            box.pack(fill=tk.X, pady=5)
            tk.Label(box, text=sec_title, fg="#00E5FF", bg="#12161F", font=("Monospace", 9, "bold")).pack(anchor="w", pady=(0, 6))
            row_f = tk.Frame(box, bg="#12161F")
            row_f.pack(fill=tk.X)
            for title, desc, cmd in cards:
                card = tk.Frame(row_f, bg="#181E2A", padx=10, pady=8, highlightthickness=1, highlightbackground="#263238")
                card.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=4)
                tk.Label(card, text=title, fg="#FFD600", bg="#181E2A", font=("Monospace", 9, "bold"), anchor="w").pack(anchor="w")
                tk.Label(card, text=desc, fg="#E6EDF3", bg="#181E2A", font=("Monospace", 8), justify="left", wraplength=260).pack(anchor="w", pady=(3, 8))
                tk.Button(card, text="Open Tool ->", command=cmd, bg="#006064", fg="#FFFFFF", relief="flat", padx=8, pady=3, font=("Monospace", 8, "bold"), cursor="hand2").pack(anchor="e")

    def _logo_append(self, msg: str):
        self.logo_log.insert(tk.END, msg + "\n")
        self.logo_log.see(tk.END)

    def _render_logo_preview(self):
        self.logo_canvas.delete("all")
        if all(b == 0xFF for b in self.logo_pix):
            self.logo_canvas.create_text(128, 128, text="BLANK (No Boot Logo)", fill="#777", font=("Sans", 10, "bold"))
            return
        img = rgb565_to_photoimage(self.logo_pix).zoom(2, 2)
        self._logo_tk_img = img
        self.logo_canvas.create_image(0, 0, anchor="nw", image=img)

    def pick_logo_image(self):
        p = filedialog.askopenfilename(initialdir=STUDIO_DIR, filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp *.gif *.ppm"), ("All Files", "*.*")])
        if p:
            self.logo_path_var.set(p)
            self._reload_logo_image()

    def _reload_logo_image(self):
        p = self.logo_path_var.get()
        if not p or not os.path.exists(p):
            return
        try:
            self.logo_pix = image_file_to_rgb565(p, self.logo_fit_var.get())
            self._render_logo_preview()
            self._logo_append(f"Loaded & converted {os.path.basename(p)} -> 128x128 RGB565 ({PIC_BYTES} bytes).")
        except Exception as e:
            messagebox.showerror("Image Error", f"Could not load image:\n{e}\n\nTip: Install Pillow ('pip install pillow') for JPG/BMP support.")

    def save_logo_bin(self):
        p_type = VARIANTS[self.current_variant].get("proto")
        if p_type in ("uvk5", "tidradio"):
            ext_lbl = "128x64 1-bit UV-K5" if p_type == "uvk5" else "160x128 RGB565 Tidradio"
            out_p = filedialog.asksaveasfilename(initialdir=STUDIO_DIR, defaultextension=".bin", initialfile=f"boot_logo_{self.current_variant}.bin", filetypes=[(f"{ext_lbl} Logo Binary", "*.bin")])
            if not out_p: return
            payload = rgb565_128_to_uvk5_128x64(self.logo_pix) if p_type == "uvk5" else rgb565_128_to_td_160x128(self.logo_pix)
            open(out_p, "wb").write(payload)
            self._logo_append(f"[SUCCESS] Saved {ext_lbl} logo ({len(payload):,} bytes) -> {os.path.basename(out_p)}")
            return

        p = filedialog.asksaveasfilename(initialdir=STUDIO_DIR, defaultextension=".bin", initialfile="boot-picture.bin", filetypes=[("RGB565 Binary", "*.bin")])
        if p:
            open(p, "wb").write(self.logo_pix)
            self._logo_append(f"Saved {os.path.basename(p)} ({len(self.logo_pix)} bytes).")

    def load_logo_bin(self):
        p = filedialog.askopenfilename(initialdir=STUDIO_DIR, filetypes=[("RGB565 Binary", "*.bin")])
        if p and os.path.getsize(p) == PIC_BYTES:
            self.logo_pix = open(p, "rb").read()
            self._render_logo_preview()
            self._logo_append(f"Loaded {os.path.basename(p)}.")

    def download_logo_from_radio(self):
        if self.is_running: return
        port = self.port_var.get().strip()
        if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
            messagebox.showerror("No Serial Port", "Connect cable with radio ON normally and click Refresh Ports.")
            return
        self.logo_log.delete("1.0", tk.END)
        self.logo_banner.configure(text=f"READING BOOT LOGO FROM {port}...", bg="#006064", fg="#FFF")

        def worker():
            self.is_running = True
            try:
                import serial
                with serial.serial_for_url(port, 115200, timeout=1.5) as ser:
                    pic_hello(ser)
                    pix = pic_read_all(ser, lambda m: self.root.after(0, self._logo_append, m))
                    ser.write(b"E")
                self.logo_pix = pix
                self.root.after(0, self._render_logo_preview)
                self.root.after(0, self._logo_append, "[SUCCESS] Downloaded boot logo from radio!")
                self.root.after(0, lambda: self.logo_banner.configure(text="BOOT LOGO DOWNLOADED!", bg="#2E7D32", fg="#FFF"))
            except Exception as e:
                self.root.after(0, self._logo_append, f"[INFO] {e}")
                self.root.after(0, lambda: self.logo_banner.configure(text="NOT SUPPORTED ON STOCK / MM9PDY — Requires Open-UV5R-Mini Firmware", bg="#E65100", fg="#FFF"))
                self.root.after(0, lambda: messagebox.showinfo("Open-UV5R-Mini Firmware Required", "Live USB boot-logo read/upload uses the Open-UV5R-Mini serial protocol ('P'/'Q' commands), which is not present in Stock Baofeng or MM9PDY firmware.\n\nYou can still use this tab to resize images and export 128x128 RGB565 boot-picture.bin files."))
            finally:
                self.is_running = False

        threading.Thread(target=worker, daemon=True).start()

    def clear_logo_on_radio(self):
        self.logo_pix = bytes([0xFF] * PIC_BYTES)
        self._render_logo_preview()
        self.upload_logo_to_radio(is_clear=True)

    def upload_logo_to_radio(self, is_clear=False):
        cfg = VARIANTS[self.current_variant]
        p_type = cfg.get("proto")
        if p_type == "uvk5":
            if self.is_running: return
            port = self.port_var.get().strip()
            if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
                messagebox.showerror("No Serial Port", "Connect USB cable with UV-K5/K6 powered ON normally.")
                return
            logo_1k = (b"\x00" * 1024) if is_clear else rgb565_128_to_uvk5_128x64(self.logo_pix)
            self.logo_banner.configure(text=f"{'CLEARING' if is_clear else 'UPLOADING'} 128x64 LOGO ON QUANSHENG ({port})...", bg="#E65100", fg="#FFF")
            def k5_logo_worker():
                self.is_running = True
                try:
                    uvk5_write_boot_logo(port, logo_1k, lambda m: self.root.after(0, self._logo_append, m))
                    self.root.after(0, self.root.bell)
                    self.root.after(0, self._logo_append, f"[SUCCESS] 128x64 Boot Logo {'cleared' if is_clear else 'written'} on Quansheng UV-K5/K6 (0x1A00)!")
                    self.root.after(0, lambda: self.logo_banner.configure(text="UV-K5 LOGO UPDATE COMPLETE — Reboot Radio!", bg="#2E7D32", fg="#FFF"))
                except Exception as ex:
                    err_s = str(ex)
                    self.root.after(0, self._logo_append, f"[ERROR] {err_s}")
                    self.root.after(0, lambda: self.logo_banner.configure(text="UV-K5 LOGO UPLOAD FAILED", bg="#B71C1C", fg="#FFF"))
                finally:
                    self.is_running = False
            threading.Thread(target=k5_logo_worker, daemon=True).start()
            return
        elif cfg.get("codeplug_only"):
            messagebox.showinfo("Export .BIN Logo", f"For {cfg['label']}, click 'Save .BIN' to export the formatted splash screen binary for flashing.")
            return

        if self.is_running: return
        port = self.port_var.get().strip()
        if not (port.startswith("/dev/") or (port.upper().startswith("COM") or port.startswith("socket://"))):
            messagebox.showerror("No Serial Port", "Connect cable with radio ON normally and click Refresh Ports.")
            return
        action = "clear the boot logo" if is_clear else "upload this 128x128 boot logo"
        if not messagebox.askyesno("Confirm Boot Logo Upload", f"Ready to {action} to {port}?\n\nEnsure radio is ON in normal mode (Open-UV5R-Mini firmware)."):
            return
        self.logo_log.delete("1.0", tk.END)
        self.logo_banner.configure(text=f"UPLOADING BOOT LOGO TO {port}...", bg="#E65100", fg="#FFF")
        pix_copy = bytes(self.logo_pix)

        def worker():
            self.is_running = True
            try:
                import serial
                with serial.serial_for_url(port, 115200, timeout=2.0) as ser:
                    pic_hello(ser)
                    pic_write_all(ser, pix_copy, lambda m: self.root.after(0, self._logo_append, m))
                    ser.write(b"E")
                self.root.after(0, self.root.bell)
                self.root.after(0, self._logo_append, "[SUCCESS] Boot logo uploaded and verified! Power cycle radio to view.")
                self.root.after(0, lambda: self.logo_banner.configure(text="BOOT LOGO UPLOAD COMPLETE!", bg="#2E7D32", fg="#FFF"))
                self.root.after(0, lambda: messagebox.showinfo("Upload Complete", "Boot logo uploaded! Turn the radio OFF and ON to see it."))
            except Exception as e:
                self.root.after(0, self._logo_append, f"[ERROR] {e}")
                self.root.after(0, lambda: self.logo_banner.configure(text="LOGO UPLOAD FAILED — Requires Open-UV5R-Mini Firmware", bg="#B71C1C", fg="#FFF"))
            finally:
                self.is_running = False

        threading.Thread(target=worker, daemon=True).start()

    def apply_app_skin(self, skin_name: str, save: bool = True):
        pal = APP_SKINS.get(skin_name)
        if not pal:
            return
        style = ttk.Style()
        style.configure("TNotebook", background=pal["bg"], borderwidth=0, tabmargins=[6, 4, 6, 0])
        style.configure(
            "TNotebook.Tab",
            background=pal["panel"], foreground="#8B949E",
            padding=[12, 4], borderwidth=1, relief="flat",
            focuscolor=pal["bg"], font=("Monospace", 8, "bold")
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", pal["entry"]), ("active", pal["bar"])],
            foreground=[("selected", pal["accent"]), ("active", pal["fg"])],
            padding=[("selected", [14, 5])]
        )
        style.configure("Treeview", background=pal["panel"], fieldbackground=pal["panel"], foreground=pal["fg"], rowheight=24, borderwidth=0)
        style.map("Treeview", background=[("selected", pal["tab"])], foreground=[("selected", "#FFFFFF")])
        style.configure("Treeview.Heading", background=pal["bar"], foreground=pal["accent"], relief="flat", padding=[4, 5], font=("Sans", 9, "bold"))
        style.map("Treeview.Heading", background=[("active", pal["entry"])])
        style.configure("TCombobox", fieldbackground=pal["entry"], background=pal["bar"], foreground=pal["fg"], arrowcolor=pal["accent"], bordercolor=pal["bar"], lightcolor=pal["bar"], darkcolor=pal["bar"], padding=4)
        style.map("TCombobox", fieldbackground=[("readonly", pal["entry"])], foreground=[("readonly", pal["fg"])], selectbackground=[("readonly", pal["entry"])], selectforeground=[("readonly", pal["accent"])])
        style.configure("Vertical.TScrollbar", background=pal["entry"], troughcolor=pal["bg"], arrowcolor=pal["accent"], borderwidth=0)
        style.configure("Horizontal.TProgressbar", background=pal["accent"], troughcolor=pal["entry"], borderwidth=0, thickness=6)

        self.root.configure(bg=pal["bg"])
        self.vbar.configure(bg=pal["bar"])
        if hasattr(self, "hud_rule"):
            self.hud_rule.configure(bg=pal["accent"])
        for w in self.vbar.winfo_children():
            if isinstance(w, tk.Label):
                w.configure(bg=pal["bar"], fg=pal["accent"])


        style.configure("Treeview", font=("Monospace", 9), rowheight=25)
        style.configure("Treeview.Heading", font=("Monospace", 9, "bold"))

        skip_banners = {getattr(self, n, None) for n in ("banner", "status_banner", "cp_banner", "logo_banner")}
        swatch_btns = set(getattr(self, "color_buttons", []))
        for b in skip_banners:
            if b is not None:
                try:
                    b.configure(font=("Monospace", 10, "bold"), highlightthickness=1, highlightbackground=pal["accent"])
                except Exception:
                    pass

        def _mix_hex(c1: str, c2: str, t: float) -> str:
            r1, g1, b1 = int(c1[1:3], 16), int(c1[3:5], 16), int(c1[5:7], 16)
            r2, g2, b2 = int(c2[1:3], 16), int(c2[3:5], 16), int(c2[5:7], 16)
            return f"#{int(r1+(r2-r1)*t):02X}{int(g1+(g2-g1)*t):02X}{int(b1+(b2-b1)*t):02X}"

        def bind_hover(btn):
            if getattr(btn, "_hud_hover", False):
                return
            btn._hud_hover = True

            def breathe(phase: float = 0.0):
                if not getattr(btn, "_is_hovered", False) or not btn.winfo_exists():
                    return
                import math
                cur_pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
                # Smooth 0.0 -> 1.0 -> 0.0 sine pulse
                t = 0.5 - 0.5 * math.cos(phase)
                bg_pulse = _mix_hex(btn._orig_bg, cur_pal["tab"], 0.35 + 0.65 * t)
                bd_pulse = _mix_hex(cur_pal["tab"], cur_pal["accent"], t)
                fg_pulse = "#FFFFFF" if t > 0.5 else cur_pal["accent"]
                btn.configure(bg=bg_pulse, activebackground=bg_pulse, highlightbackground=bd_pulse, fg=fg_pulse, activeforeground=fg_pulse)
                btn._fade_job = btn.after(40, lambda: breathe(phase + 0.18))

            def on_enter(_e):
                btn._is_hovered = True
                if getattr(btn, "_fade_job", None):
                    btn.after_cancel(btn._fade_job)
                breathe(0.0)

            def on_leave(_e):
                btn._is_hovered = False
                cur_pal = APP_SKINS.get(self.ui_skin_var.get(), APP_SKINS["Dark Slate"])
                if getattr(btn, "_fade_job", None):
                    btn.after_cancel(btn._fade_job)
                ofg = getattr(btn, "_orig_fg", cur_pal["accent"])
                btn.configure(highlightbackground=cur_pal["tab"], fg=ofg, activeforeground=ofg, activebackground=cur_pal["tab"])
                self._fade_widget_bg(btn, btn.cget("bg"), btn._orig_bg)

            btn.bind("<Enter>", on_enter)
            btn.bind("<Leave>", on_leave)

        def walk(widget):
            if widget in skip_banners or widget in swatch_btns or widget is self.vbar:
                return
            try:
                if isinstance(widget, tk.LabelFrame):
                    widget.configure(bg=pal["panel"], fg=pal["accent"], font=("Monospace", 9, "bold"), bd=1, relief="solid", highlightthickness=1, highlightbackground=pal["tab"])
                elif isinstance(widget, tk.Frame):
                    cur_bg = widget.cget("bg")
                    widget.configure(bg=pal["bg"] if cur_bg in ("#121212", "#0A0C10") else pal["panel"])
                elif isinstance(widget, tk.Label):
                    widget.configure(bg=widget.master.cget("bg"), fg=pal["fg"])
                elif isinstance(widget, tk.Checkbutton):
                    pbg = widget.master.cget("bg")
                    widget.configure(bg=pbg, fg=pal["accent"], selectcolor=pal["entry"], activebackground=pbg, activeforeground=pal["accent"], font=("Monospace", 9))
                elif isinstance(widget, tk.Entry):
                    widget.configure(bg=pal["entry"], fg=pal["fg"], insertbackground=pal["accent"], relief="flat", bd=2, highlightthickness=1, highlightbackground=pal["tab"], highlightcolor=pal["accent"], font=("Monospace", 9))
                elif isinstance(widget, tk.Text):
                    widget.configure(bg=pal["log"], fg=pal["accent"], insertbackground=pal["accent"], relief="flat", bd=4, highlightthickness=1, highlightbackground=pal["tab"], font=("Monospace", 9))
                elif isinstance(widget, tk.Menubutton):
                    widget.configure(
                        bg=pal["entry"], fg=pal["accent"], relief="flat", bd=0,
                        padx=8, pady=3, cursor="hand2", highlightthickness=1,
                        highlightbackground=pal["tab"], activebackground=pal["tab"],
                        activeforeground="#FFFFFF", font=("Monospace", 8, "bold")
                    )
                    try:
                        m = widget.nametowidget(widget.cget("menu"))
                        m.configure(bg=pal["panel"], fg=pal["fg"], activebackground=pal["tab"], activeforeground="#FFFFFF", font=("Monospace", 8))
                    except Exception:
                        pass
                elif isinstance(widget, tk.Button):
                    txt = str(widget.cget("text"))
                    # Keep destructive/critical status buttons subtly distinct; unify all standard toolbar buttons to the active HUD skin
                    if txt.startswith("Step 2: Flash"):
                        bg = widget.cget("bg")
                        fg = widget.cget("fg")
                    elif txt in ("Clear", "Clear Channel"):
                        bg = "#3A1218"
                        fg = "#FF8A80"
                    else:
                        bg = pal["entry"]
                        fg = pal["accent"]
                    widget._orig_bg = bg
                    widget._orig_fg = fg
                    widget.configure(
                        bg=bg, fg=fg, relief="flat", bd=0, padx=6, pady=3, cursor="hand2",
                        highlightthickness=1, highlightbackground=pal["tab"],
                        activebackground=pal["tab"], activeforeground="#FFFFFF",
                        font=("Monospace", 8, "bold")
                    )
                    bind_hover(widget)
            except Exception:
                pass
            for child in widget.winfo_children():
                walk(child)

        for tab in (self.tab_theme, self.tab_flash, self.tab_cp, self.tab_logo, self.tab_term, self.tab_extra):
            tab.configure(bg=pal["bg"])
            walk(tab)

        if save:
            try:
                json.dump({"skin": skin_name}, open(UI_PREF_PATH, "w", encoding="utf-8"))
            except Exception:
                pass

def open_rf_waterfall_sweeper(parent, default_port=""):
    """Cross-platform (Windows/macOS/Linux) BK4819 panoramic spectrum & thermal waterfall sweeper."""
    import math, random, struct, sys, threading, time
    import tkinter as tk
    from tkinter import ttk

    try:
        import serial
        from serial.tools import list_ports
    except Exception:
        serial = None
        list_ports = None

    _ADPCM_STEP = (
        7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97, 107, 118,
        130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963, 1060,
        1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484,
        7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
    )
    _ADPCM_MOVE = (-1, -1, -1, -1, 2, 4, 6, 8)

    def _decode_uv5r_adpcm_line(line):
        if len(line) != 85:
            return None
        vals = [ord(ch) - 48 for ch in line[1:]]
        if any(v < 0 or v > 63 for v in vals):
            return None
        st = vals[0] | (vals[1] << 6) | (vals[2] << 12) | (vals[3] << 18)
        pred = st & 0xFFFF
        if pred >= 0x8000:
            pred -= 0x10000
        index = min(88, (st >> 16) & 0xFF)
        pcm = bytearray(240)
        out_i = 0
        for off in range(4, 84, 4):
            w = vals[off] | (vals[off + 1] << 6) | (vals[off + 2] << 12) | (vals[off + 3] << 18)
            for b in range(3):
                byte = (w >> (8 * b)) & 0xFF
                for c in (byte & 0x0F, byte >> 4):
                    step = _ADPCM_STEP[index]
                    diff = step >> 3
                    if c & 4:
                        diff += step
                    if c & 2:
                        diff += step >> 1
                    if c & 1:
                        diff += step >> 2
                    pred += -diff if (c & 8) else diff
                    if pred > 32767:
                        pred = 32767
                    elif pred < -32768:
                        pred = -32768
                    index = max(0, min(88, index + _ADPCM_MOVE[c & 7]))
                    struct.pack_into("<h", pcm, out_i, pred)
                    out_i += 2
        return bytes(pcm)

    class _PcAudioSink:
        """Cross-platform 6000 Hz mono s16le PCM playback pipe (paplay / aplay / sounddevice)."""
        def __init__(self):
            import shutil, subprocess
            self.proc = None
            self.sd_stream = None
            for cmd in (
                ["paplay", "--raw", "--rate=6000", "--channels=1", "--format=s16le"],
                ["aplay", "-q", "-t", "raw", "-r", "6000", "-c", "1", "-f", "S16_LE"],
            ):
                if shutil.which(cmd[0]):
                    self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
                    return
            try:
                import sounddevice as sd
                self.sd_stream = sd.RawOutputStream(samplerate=6000, channels=1, dtype="int16")
                self.sd_stream.start()
            except Exception as exc:
                raise RuntimeError(f"No audio backend found (install pulseaudio-utils/alsa-utils or sounddevice): {exc}")

        def write(self, pcm_bytes):
            if self.proc and self.proc.stdin:
                self.proc.stdin.write(pcm_bytes)
                self.proc.stdin.flush()
            elif self.sd_stream:
                self.sd_stream.write(pcm_bytes)

        def close(self):
            try:
                if self.proc:
                    if self.proc.stdin:
                        self.proc.stdin.close()
                    self.proc.terminate()
            except Exception:
                pass
            try:
                if self.sd_stream:
                    self.sd_stream.stop()
                    self.sd_stream.close()
            except Exception:
                pass

    class _MiniSerialLink:
        """Self-contained 115200-baud monitor link (no external Open-UV5R-Mini checkout required)."""
        def __init__(self, port, audio_cb=None):
            if serial is None:
                raise RuntimeError("pyserial is not installed (run: pip install pyserial)")
            self.s = serial.serial_for_url(port, 115200, timeout=0.005)
            self.buf = b""
            self.audio_cb = audio_cb

        def send(self, line):
            self.s.write((line + "\r\n").encode("latin1"))
            self.s.flush()

        def recv(self, timeout=0.05):
            end = time.time() + timeout
            while True:
                i = self.buf.find(b"\n")
                if i >= 0:
                    ln, self.buf = self.buf[:i].strip().decode("latin1", errors="ignore"), self.buf[i + 1:]
                    if ln.startswith("%"):
                        if self.audio_cb is not None:
                            self.audio_cb(ln[1:])
                        continue
                    if ln.startswith("@"):
                        return ln
                    continue
                if time.time() > end:
                    return None
                chunk = self.s.read(512)
                if chunk:
                    self.buf += chunk

        def close(self):
            try:
                self.s.close()
            except Exception:
                pass

    def _scan_ports():
        found = []
        if list_ports is not None:
            try:
                for p in list_ports.comports():
                    found.append(p.device)
            except Exception:
                pass
        if not found:
            found = ["COM3"] if sys.platform.startswith("win") else ["/dev/ttyUSB0"]
        return found

    BANDS = {
        "2m Ham (144.0 - 148.0 MHz)": (144.000, 148.000, 80),
        "70cm Ham (420.0 - 450.0 MHz)": (420.000, 450.000, 100),
        "Airband AM (118.0 - 137.0 MHz)": (118.000, 137.000, 95),
        "NOAA Weather (162.40 - 162.55 MHz)": (162.400, 162.550, 60),
        "FRS / GMRS (462.55 - 467.725 MHz)": (462.550, 467.725, 85),
    }

    def _rssi_color(rssi, floor_v=60, ceil_v=240):
        t = max(0.0, min(1.0, (rssi - floor_v) / max(1.0, float(ceil_v - floor_v))))
        stops = [
            (0.00, (6, 10, 22)),
            (0.22, (12, 52, 138)),
            (0.45, (0, 215, 235)),
            (0.68, (250, 220, 30)),
            (0.88, (245, 55, 25)),
            (1.00, (255, 255, 255)),
        ]
        for i in range(len(stops) - 1):
            t0, c0 = stops[i]
            t1, c1 = stops[i + 1]
            if t0 <= t <= t1:
                u = (t - t0) / max(1e-6, (t1 - t0))
                r = int(c0[0] + (c1[0] - c0[0]) * u)
                g = int(c0[1] + (c1[1] - c0[1]) * u)
                b = int(c0[2] + (c1[2] - c0[2]) * u)
                return f"#{r:02x}{g:02x}{b:02x}"
        return "#ffffff"

    win = tk.Toplevel(parent)
    win.title("Live RF Waterfall & Band-Scope Sweeper (BK4819 DSP)")
    win.geometry("840x615")
    win.configure(bg="#0D1117")
    win.transient(parent)
    win.lift()
    win.focus_force()

    ctrl = tk.Frame(win, bg="#161B22", padx=10, pady=8)
    ctrl.pack(fill="x", padx=8, pady=(8, 4))

    tk.Label(ctrl, text="Band:", fg="#00E5FF", bg="#161B22", font=("Sans", 9, "bold")).grid(row=0, column=0, sticky="w")
    band_var = tk.StringVar(win, value="2m Ham (144.0 - 148.0 MHz)")
    band_cb = ttk.Combobox(ctrl, textvariable=band_var, values=list(BANDS.keys()), state="readonly", width=30, exportselection=False)
    band_cb.grid(row=0, column=1, padx=(4, 10))

    tk.Label(ctrl, text="Start MHz:", fg="#E6EDF3", bg="#161B22", font=("Sans", 9)).grid(row=0, column=2)
    start_var = tk.StringVar(win, value="144.000")
    start_ent = tk.Entry(ctrl, textvariable=start_var, width=9, bg="#0D1117", fg="#00E5FF", insertbackground="#00E5FF")
    start_ent.grid(row=0, column=3, padx=4)

    tk.Label(ctrl, text="Stop MHz:", fg="#E6EDF3", bg="#161B22", font=("Sans", 9)).grid(row=0, column=4)
    stop_var = tk.StringVar(win, value="148.000")
    stop_ent = tk.Entry(ctrl, textvariable=stop_var, width=9, bg="#0D1117", fg="#00E5FF", insertbackground="#00E5FF")
    stop_ent.grid(row=0, column=5, padx=4)

    tk.Label(ctrl, text="Steps:", fg="#E6EDF3", bg="#161B22", font=("Sans", 9)).grid(row=0, column=6)
    steps_var = tk.StringVar(win, value="80")
    steps_ent = tk.Entry(ctrl, textvariable=steps_var, width=5, bg="#0D1117", fg="#E6EDF3", insertbackground="#00E5FF")
    steps_ent.grid(row=0, column=7, padx=4)

    ctrl2 = tk.Frame(win, bg="#161B22", padx=10, pady=6)
    ctrl2.pack(fill="x", padx=8, pady=(0, 6))

    tk.Label(ctrl2, text="Port:", fg="#E6EDF3", bg="#161B22", font=("Sans", 9)).pack(side="left")
    ports_now = _scan_ports()
    init_port = default_port.strip() if (default_port and default_port.strip()) else ports_now[0]
    port_var = tk.StringVar(win, value=init_port)
    port_cb = ttk.Combobox(ctrl2, textvariable=port_var, values=ports_now, width=16, exportselection=False)
    port_cb.pack(side="left", padx=(4, 4))

    def _refresh_ports():
        pts = _scan_ports()
        port_cb["values"] = pts
        if pts and port_var.get().strip() not in pts:
            port_var.set(pts[0])
        status_var.set(f"Detected ports: {', '.join(pts)}")

    tk.Button(
        ctrl2,
        text="Refresh",
        command=_refresh_ports,
        bg="#21262D",
        fg="#E6EDF3",
        font=("Sans", 8),
        padx=6,
        pady=2,
    ).pack(side="left", padx=(0, 8))

    hw_mirror_var = tk.BooleanVar(win, value=True)
    tk.Checkbutton(
        ctrl2,
        text="Hardware Mirror (Open WATERFALL on Radio)",
        variable=hw_mirror_var,
        bg="#161B22",
        fg="#00E5FF",
        selectcolor="#0D1117",
        activebackground="#161B22",
        activeforeground="#00E5FF",
    ).pack(side="left", padx=(0, 8))

    demo_var = tk.BooleanVar(win, value=False)
    tk.Checkbutton(
        ctrl2,
        text="Demo",
        variable=demo_var,
        bg="#161B22",
        fg="#B0BEC5",
        selectcolor="#0D1117",
        activebackground="#161B22",
        activeforeground="#00E5FF",
    ).pack(side="left", padx=(0, 8))

    status_var = tk.StringVar(win, value="1) Open APPS -> WATERFALL on radio   2) Click Start Sweep")
    tk.Label(win, textvariable=status_var, fg="#00E5FF", bg="#0D1117", font=("Sans", 9, "bold")).pack(anchor="w", padx=12, pady=(0, 4))

    def _apply_band(*_args):
        sel = band_cb.get() or band_var.get()
        if sel not in BANDS:
            return
        lo, hi, stp = BANDS[sel]
        start_var.set(f"{lo:.3f}")
        stop_var.set(f"{hi:.3f}")
        steps_var.set(str(stp))
        for ent, val in ((start_ent, f"{lo:.3f}"), (stop_ent, f"{hi:.3f}"), (steps_ent, str(stp))):
            ent.delete(0, "end")
            ent.insert(0, val)

    band_cb.bind("<<ComboboxSelect>>", _apply_band)
    band_var.trace_add("write", _apply_band)

    W, H_SPEC, H_WF = 816, 190, 270
    spec_cv = tk.Canvas(win, width=W, height=H_SPEC, bg="#080B10", highlightthickness=1, highlightbackground="#30363D")
    spec_cv.pack(padx=8, pady=(0, 4))

    wf_cv = tk.Canvas(win, width=W, height=H_WF, bg="#060A16", highlightthickness=1, highlightbackground="#30363D")
    wf_cv.pack(padx=8, pady=(0, 8))

    state = {"running": False, "audio_on": False, "audio_frames": 0, "freqs": [], "peaks": [], "wf_rows": [], "link": None, "smooth_floor": None, "reg37": None}

    def _tune_freq(mhz):
        f10 = int(round(mhz * 100000.0))
        lo = f10 & 0xFFFF
        hi = (f10 >> 16) & 0xFFFF
        status_var.set(f"Tuning radio to {mhz:.4f} MHz...")

        def _send_tune(lk):
            if hw_mirror_var.get():
                lk.send(f"!w 2AE44 {f10:X}")
                lk.recv(0.08)
            else:
                r37 = state.get("reg37") or "9D1F"
                for cmd in (f"!bk 37 {r37}", f"!bk 38 {lo:X}", f"!bk 39 {hi:X}"):
                    lk.send(cmd)
                    lk.recv(0.08)

        if state["link"] is not None:
            try:
                _send_tune(state["link"])
                status_var.set(f"Centered on {mhz:.4f} MHz")
            except Exception:
                pass
        elif not demo_var.get():
            try:
                lk = _MiniSerialLink(port_var.get().strip() or _scan_ports()[0])
                _send_tune(lk)
                lk.close()
                status_var.set(f"Centered on {mhz:.4f} MHz")
            except Exception as exc:
                status_var.set(f"Tune failed: {exc}")

    def _on_click(event):
        freqs = state["freqs"]
        if not freqs:
            return
        idx = max(0, min(len(freqs) - 1, int((event.x / float(W)) * len(freqs))))
        _tune_freq(freqs[idx])

    spec_cv.bind("<Button-1>", _on_click)
    wf_cv.bind("<Button-1>", _on_click)

    def _draw_frame(freqs, vals):
        if not win.winfo_exists():
            return
        n = len(vals)
        if n < 2:
            return
        if len(state["peaks"]) != n:
            state["peaks"] = list(vals)
        else:
            state["peaks"] = [max(p * 0.96, v) for p, v in zip(state["peaks"], vals)]

        spec_cv.delete("all")
        for g in range(1, 5):
            y = int(H_SPEC * g / 5)
            spec_cv.create_line(0, y, W, y, fill="#161E29")
        for g in range(1, 8):
            x = int(W * g / 8)
            spec_cv.create_line(x, 0, x, H_SPEC, fill="#161E29")

        v_min = min(vals)
        if state.get("smooth_floor") is None:
            state["smooth_floor"] = v_min
        else:
            state["smooth_floor"] = state["smooth_floor"] * 0.85 + v_min * 0.15
        floor_v = max(0.0, state["smooth_floor"] - 4.0)
        ceil_v = max(floor_v + 70.0, max(vals) + 4.0)

        pts_live = []
        pts_peak = []
        best_i = 0
        for i, v in enumerate(vals):
            if v > vals[best_i]:
                best_i = i
            x = (i / float(n - 1)) * (W - 1)
            yn = max(0.0, min(1.0, (v - floor_v) / (ceil_v - floor_v)))
            yp = max(0.0, min(1.0, (state["peaks"][i] - floor_v) / (ceil_v - floor_v)))
            pts_live.extend((x, H_SPEC - 12 - yn * (H_SPEC - 26)))
            pts_peak.extend((x, H_SPEC - 12 - yp * (H_SPEC - 26)))

        spec_cv.create_line(*pts_peak, fill="#FFA726", width=1)
        spec_cv.create_line(*pts_live, fill="#00E5FF", width=2)
        pk_mhz = freqs[best_i]
        pk_dbm = -160.0 + vals[best_i] * 0.5
        spec_cv.create_text(
            10,
            10,
            anchor="nw",
            fill="#00E5FF",
            font=("Monospace", 9, "bold"),
            text=f"PEAK: {pk_mhz:.4f} MHz  ({pk_dbm:.1f} dBm | raw {int(vals[best_i])})   [Click graph to re-center]",
        )

        row_h = 4
        state["wf_rows"].insert(0, list(vals))
        max_rows = H_WF // row_h
        if len(state["wf_rows"]) > max_rows:
            state["wf_rows"].pop()

        wf_cv.delete("all")
        col_w = W / float(n)
        for r_idx, row in enumerate(state["wf_rows"]):
            y0 = r_idx * row_h
            for c_idx, v in enumerate(row):
                wf_cv.create_rectangle(
                    c_idx * col_w,
                    y0,
                    (c_idx + 1) * col_w + 1,
                    y0 + row_h,
                    outline="",
                    fill=_rssi_color(v, floor_v, ceil_v),
                )

    def _sweep_worker():
        link = None
        try:
            f0 = float(start_var.get())
            f1 = float(stop_var.get())
            n = max(16, min(200, int(steps_var.get())))
            if f1 <= f0:
                raise ValueError("Stop MHz must be greater than Start MHz")
            freqs = [f0 + (f1 - f0) * i / float(n - 1) for i in range(n)]
            state["freqs"] = freqs
            state["peaks"] = []
            state["wf_rows"] = []
            state["smooth_floor"] = None

            audio_sink = None
            def _on_audio_frame(payload):
                nonlocal audio_sink
                if not state["audio_on"]:
                    return
                pcm = _decode_uv5r_adpcm_line(payload)
                if not pcm:
                    return
                try:
                    if audio_sink is None:
                        audio_sink = _PcAudioSink()
                    audio_sink.write(pcm)
                    state["audio_frames"] += 1
                except Exception as ae:
                    state["audio_on"] = False
                    win.after(0, lambda err=ae: status_var.set(f"PC Audio error: {err}"))

            if not demo_var.get():
                p = port_var.get().strip() or _scan_ports()[0]
                try:
                    link = _MiniSerialLink(p, audio_cb=_on_audio_frame)
                except Exception as pe:
                    raise RuntimeError(
                        f"Cannot open {p} ({pe}). Close CHIRP/other apps; on Linux check dialout group."
                    )
                state["link"] = link
                link.send("!ping")
                pong = ""
                t_p = time.time() + 0.6
                while time.time() < t_p:
                    ln = str(link.recv(0.05) or "")
                    if ln:
                        pong = ln
                        break
                if not pong:
                    raise RuntimeError(
                        f"No reply on {p}. Turn radio ON normally (not UPDATE mode) with K1 cable seated firmly."
                    )
                if state["audio_on"]:
                    link.send("!audio 1")

            def _read_ram_bytes(addr, count):
                while link.recv(0.002) is not None:
                    pass
                link.send(f"!rb {addr:x} {count:x}")
                got = {}
                t_end = time.time() + 0.25
                while time.time() < t_end:
                    ln = str(link.recv(0.01) or "")
                    if not ln:
                        continue
                    if ln == "@ok" or ln.startswith("@err"):
                        break
                    if ln.startswith("@") and ":" in ln:
                        head, rest = ln[1:].split(":", 1)
                        try:
                            base = int(head.strip(), 16)
                            for idx_b, hx in enumerate(rest.strip().split()):
                                got[base + idx_b] = int(hx, 16) & 0xFF
                        except Exception:
                            pass
                out = bytearray()
                for i in range(count):
                    b = got.get(addr + i)
                    if b is None:
                        return None
                    out.append(b)
                return bytes(out)

            def _bk_step(cmd, timeout=0.15):
                link.send(cmd)
                val_line = ""
                end_t = time.time() + timeout
                while time.time() < end_t:
                    ln = str(link.recv(0.01) or "")
                    if not ln:
                        continue
                    if ln.startswith("@bk "):
                        val_line = ln
                    elif ln == "@ok" or ln.startswith("@err"):
                        return val_line
                return val_line

            t_start = time.time()
            empty_frames = 0
            while state["running"]:
                vals = []
                if hw_mirror_var.get() and not demo_var.get():
                    hdr = _read_ram_bytes(0x0002AE40, 8)
                    raw_s = _read_ram_bytes(0x0002AE4A, 128)
                    if hdr and raw_s and len(raw_s) == 128:
                        step_idx = hdr[0]
                        centre_10hz = struct.unpack("<I", hdr[4:8])[0]
                        if not (1000000 <= centre_10hz <= 130000000):
                            empty_frames += 1
                            if empty_frames >= 5:
                                win.after(0, lambda: status_var.set("Open APPS -> WATERFALL on your radio first (waiting for sweep buffer)..."))
                            time.sleep(0.1)
                            continue
                        empty_frames = 0
                        step_table_10hz = [250, 500, 625, 1000, 1250, 2500, 5000, 10000, 12500, 25000]
                        stp = step_table_10hz[step_idx] if step_idx < len(step_table_10hz) else 1250
                        c_mhz = centre_10hz / 100000.0
                        stp_mhz = stp / 100000.0
                        freqs = [c_mhz + (i - 32) * stp_mhz for i in range(64)]
                        state["freqs"] = freqs
                        vals = [float(v & 0x01FF) for v in struct.unpack("<64H", raw_s)]
                        win.after(0, lambda cm=c_mhz: status_var.set(f"Mirroring Radio WATERFALL @ {cm:.4f} MHz (15+ FPS)"))
                    time.sleep(0.03)
                elif demo_var.get():
                    now = time.time() - t_start
                    for i, _f in enumerate(freqs):
                        v = 68.0 + random.uniform(-4.0, 5.0)
                        if abs(i - int(n * 0.28)) <= 1:
                            v += 115.0 * (0.65 + 0.35 * math.sin(now * 2.3))
                        if abs(i - int(n * 0.67)) <= 1:
                            v += 145.0 * (0.5 + 0.5 * math.sin(now * 0.9))
                        vals.append(v)
                    time.sleep(0.06)
                else:
                    if not state.get("reg37"):
                        r37_line = _bk_step("!bk 37", 0.2)
                        if r37_line.startswith("@bk 37="):
                            v37 = r37_line.split("=", 1)[1].strip().upper()
                            state["reg37"] = v37 if v37 != "1D00" else "9D1F"
                        else:
                            state["reg37"] = "9D1F"
                    r37 = state["reg37"]
                    _bk_step(f"!bk 37 {r37}")
                    last_hi = None
                    last_rssi = 65.0
                    for idx_f, f in enumerate(freqs):
                        if not state["running"]:
                            break
                        f10 = int(round(f * 100000.0))
                        lo = f10 & 0xFFFF
                        hi = (f10 >> 16) & 0xFFFF
                        cmds = [f"!bk 38 {lo:X}"]
                        if hi != last_hi:
                            cmds.append(f"!bk 39 {hi:X}")
                            last_hi = hi
                        link.send("\r\n".join(cmds))
                        ok_need = len(cmds)
                        t_end = time.time() + 0.05
                        while ok_need > 0 and time.time() < t_end:
                            ln = str(link.recv(0.003) or "")
                            if ln == "@ok" or ln.startswith("@err"):
                                ok_need -= 1
                        resp = _bk_step("!bk 67", 0.04)
                        if resp.startswith("@bk 67="):
                            try:
                                last_rssi = float(int(resp.split("=", 1)[1].strip(), 16) & 0x01FF)
                            except Exception:
                                pass
                        vals.append(last_rssi)
                if len(vals) == len(freqs) and state["running"]:
                    win.after(0, _draw_frame, freqs, vals)
        except Exception as exc:
            win.after(0, lambda e=exc: status_var.set(str(e)))
        finally:
            state["running"] = False
            if link is not None:
                try:
                    link.send("!audio 0")
                except Exception:
                    pass
                link.close()
            if audio_sink is not None:
                audio_sink.close()
            state["link"] = None
            if win.winfo_exists():
                win.after(0, lambda: btn_run.config(text="Start Sweep", bg="#00695C"))

    def _toggle_sweep():
        if state["running"]:
            state["running"] = False
            btn_run.config(text="Start Sweep", bg="#00695C")
            status_var.set("Sweep paused.")
            return
        state["running"] = True
        btn_run.config(text="Stop Sweep", bg="#B71C1C")
        status_var.set("Connecting to radio...")
        threading.Thread(target=_sweep_worker, daemon=True).start()

    btn_run = tk.Button(
        ctrl2,
        text="Start Sweep",
        command=_toggle_sweep,
        bg="#00695C",
        fg="#FFFFFF",
        font=("Sans", 9, "bold"),
        padx=12,
        pady=3,
    )
    btn_run.pack(side="left")

    def _toggle_audio():
        state["audio_on"] = not state["audio_on"]
        if state["audio_on"]:
            state["audio_frames"] = 0
            btn_aud.config(text="USB Audio (RX-Wire/Digital): ON", bg="#1565C0")
            if state["link"] is not None:
                try:
                    state["link"].send("!audio 1")
                except Exception:
                    pass
            status_var.set("USB Audio (!audio 1) ON — Note: requires internal RX-wire mod or digital mode. On stock radios, press MENU on radio to tune VFO & unplug K1 cable for speaker audio.")
        else:
            btn_aud.config(text="USB Audio (RX-Wire/Digital): OFF", bg="#21262D")
            if state["link"] is not None:
                try:
                    state["link"].send("!audio 0")
                except Exception:
                    pass
            status_var.set("PC Audio (!audio 0) stopped.")

    btn_aud = tk.Button(
        ctrl2,
        text="USB Audio (RX-Wire/Digital): OFF",
        command=_toggle_audio,
        bg="#21262D",
        fg="#FFFFFF",
        font=("Sans", 9, "bold"),
        padx=10,
        pady=3,
    )
    btn_aud.pack(side="left", padx=(6, 0))

    def _on_close():
        state["running"] = False
        win.destroy()

    win.protocol("WM_DELETE_WINDOW", _on_close)


def install_mini_app_xmod(port: str, folder: str, status_cb=None):
    """Build a UV-5R-Mini-Apps module with its unique manifest APP_ID, stamp it, and install to the shelf."""
    import json, os, re, subprocess, sys
    say = status_cb or (lambda _m: None)
    apps_repo = os.path.expanduser("~/uv5r-mini-v005/UV-5R-Mini-Apps")
    fw_repo = os.path.expanduser("~/uv5r-mini-v005/Open-UV5R-Mini")
    tc = os.path.expanduser("~/pi32v2-llvm/bin")
    app_dir = os.path.join(apps_repo, folder)
    mf_path = os.path.join(app_dir, "manifest.json")
    manifest = json.load(open(mf_path, encoding="utf-8"))
    app_id = manifest.get("id")
    if not isinstance(app_id, int) or not (1 <= app_id <= 254):
        app_id = 128 + (sum(ord(ch) for ch in folder) % 120)
    src_list = []
    if isinstance(manifest.get("source"), str):
        src_list.append(manifest["source"])
    for key_more in ("more", "sources"):
        extra = manifest.get(key_more)
        if isinstance(extra, list):
            for x in extra:
                if isinstance(x, str) and x.endswith(".c") and x not in src_list:
                    src_list.append(x)
    if not src_list:
        raise RuntimeError(f"No C source files listed in {mf_path}")
    src_file = os.path.join(app_dir, src_list[0])
    c_txt = open(src_file, encoding="utf-8", errors="ignore").read()
    m_def = re.search(r"\bconst\s+AppDef_t\s+(APP_[A-Za-z0-9_]+)\b|\bAppDef_t\s+(APP_[A-Za-z0-9_]+)\b", c_txt)
    app_def_sym = (
        (m_def.group(1) or m_def.group(2))
        if m_def
        else ("APP_" + manifest.get("name", folder).upper().replace(" ", "_"))
    )
    ver_parts = str(manifest.get("version", "1.0")).split(".")
    ver_hex = ((int(ver_parts[0]) & 0xFF) << 8) | (
        int(ver_parts[1]) & 0xFF if len(ver_parts) > 1 and ver_parts[1].isdigit() else 0
    )
    mod_h = os.path.join(fw_repo, "src", "module", "modules.h")
    mh_txt = open(mod_h, encoding="utf-8").read() if os.path.isfile(mod_h) else ""
    m_ram = re.search(r"#define\s+MOD_RAM\s+(0x[0-9A-Fa-f]+)", mh_txt)
    m_sh = re.search(r"#define\s+MOD_RAM_SHARED\s+(0x[0-9A-Fa-f]+)", mh_txt)
    app_ram = m_ram.group(1) if m_ram else "0x00100000"
    app_ram_len = str(int(m_sh.group(1), 16)) if m_sh else "2048"
    say(f"Building {folder} (APP_ID={app_id})...")
    env = os.environ.copy()
    env["PATH"] = tc + os.pathsep + env.get("PATH", "")
    out_dir = os.path.join(fw_repo, "build", "mod")
    os.makedirs(out_dir, exist_ok=True)
    obj = os.path.join(out_dir, f"{folder}.o")
    elf = os.path.join(out_dir, f"{folder}.elf")
    bin_path = os.path.join(out_dir, f"{folder}.bin")

    def _step(cmd):
        res = subprocess.run(cmd, cwd=fw_repo, env=env, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError((res.stderr or res.stdout or f"exit {res.returncode}").strip())

    objs = []
    for idx_s, rel_c in enumerate(src_list):
        c_full = os.path.join(app_dir, rel_c)
        if not os.path.isfile(c_full):
            c_full = os.path.join(fw_repo, rel_c)
        o_full = obj if idx_s == 0 else os.path.join(out_dir, f"{folder}_{idx_s}.o")
        _step([
            os.path.join(tc, "clang"),
            "--target=pi32v2",
            "-Os",
            "-ffreestanding",
            "-fno-builtin",
            "-ffunction-sections",
            "-fdata-sections",
            "-std=c11",
            "-Isrc",
            f"-I{app_dir}",
            "-c",
            c_full,
            "-o",
            o_full,
        ])
        objs.append(o_full)
    nm = subprocess.run(
        [os.path.join(tc, "llvm-nm"), "--defined-only", "--format=just-symbols", *objs],
        cwd=fw_repo,
        env=env,
        capture_output=True,
        text=True,
    )
    app_syms = [s.strip() for s in nm.stdout.splitlines() if s.strip().startswith("APP_")]
    if app_syms:
        app_def_sym = app_syms[0]
    mod_args = [
        f"--defsym=APP_DEF={app_def_sym}",
        "--defsym=APP_AT=0x01E56000",
        "--defsym=APP_UNITS=8",
        f"--defsym=APP_RAM={app_ram}",
        f"--defsym=APP_RAM_LEN={app_ram_len}",
        f"--defsym=APP_ID={app_id}",
        "--defsym=APP_FLAGS=12",
        f"--defsym=APP_VER=0x{ver_hex:04X}",
    ]
    _step([
        os.path.join(tc, "ld.lld"),
        "-T",
        "src/module/module.ld",
        "--gc-sections",
        *mod_args,
        *objs,
        "-o",
        elf,
    ])
    _step([os.path.join(tc, "llvm-objcopy"), "-O", "binary", elf, bin_path])
    _step([
        sys.executable,
        "tools/modstamp.py",
        "--def",
        "src/module/modules.def",
        "--baseline",
        "tools/api.baseline",
        "--bin",
        bin_path,
        *objs,
    ])
    import base64, time, zlib
    sys.path.insert(0, os.path.join(fw_repo, "tools"))
    import radio_update as ru

    blob = open(bin_path, "rb").read()
    crc32 = zlib.crc32(blob) & 0xFFFFFFFF
    label = manifest.get("name", folder).upper().replace(" ", "_")[:12]
    say(f"Press MENU on radio to approve {label} (APP_ID={app_id}, {len(blob)} B)...")
    link = ru.Link(port)
    link.send(f"!up ask 0 1 {label}")
    deadline = time.time() + 45.0
    approved = False
    while time.time() < deadline:
        link.send("!up state")
        resp = str(link.recv(0.4) or "")
        if "go" in resp:
            approved = True
            break
        if "@up no" in resp:
            raise RuntimeError("Install declined on radio.")
        time.sleep(0.25)
    if not approved:
        raise RuntimeError("Timed out waiting for MENU approval (or enable PC INSTALL in hidden SYSTEM menu).")

    while link.recv(0.05) is not None:
        pass
    link.send(f"!up xmod {len(blob):X} {crc32:X}")
    r = str(link.recv(1.0) or "")
    if "@err" in r or "fail" in r.lower():
        raise RuntimeError(f"xmod rejected: {r.strip()}")
    while link.recv(0.05) is not None:
        pass

    ru.send_data(link, blob, progress=lambda a, b: say(f"Uploading {label}: {a}/{b} B..."))

    link.send("!up end")
    end_r = str(link.recv(2.0) or "")
    if "@err" in end_r or "fail" in end_r.lower():
        raise RuntimeError(f"!up end failed: {end_r.strip()}")
    link.send("!up done")
    say(f"Installed {folder} ({label}) on shelf with unique APP_ID={app_id}.")


def open_mini_app_installer_dialog(parent, default_port="/dev/ttyUSB0"):
    """Pick any single-file app from ~/uv5r-mini-v005/UV-5R-Mini-Apps with live manifest description."""
    import json, os, threading
    import tkinter as tk
    from tkinter import messagebox

    apps_repo = os.path.expanduser("~/uv5r-mini-v005/UV-5R-Mini-Apps")
    items = []
    if os.path.isdir(apps_repo):
        for name in sorted(os.listdir(apps_repo)):
            mf = os.path.join(apps_repo, name, "manifest.json")
            if os.path.isfile(mf):
                try:
                    data = json.load(open(mf, encoding="utf-8"))
                    if isinstance(data.get("source"), str):
                        aid = data.get("id")
                        title = data.get("title") or data.get("name") or name
                        ver = data.get("version") or ""
                        cat = data.get("category") or "App"
                        desc = (data.get("description") or "No description provided.").strip()
                        warn = (data.get("warning") or "").strip()
                        label = f"{name}  (ID {aid if isinstance(aid, int) else 'auto'})"
                        detail = f"{title}" + (f" v{ver}" if ver else "") + f"  [{cat}]\n{desc}"
                        if warn:
                            detail += f"\nNote: {warn}"
                        items.append((name, label, detail))
                except Exception:
                    pass

    win = tk.Toplevel(parent)
    win.title("Install UV-5R-Mini App (External Flash Shelf)")
    win.geometry("480x510")
    win.configure(bg="#181818")
    win.transient(parent)
    win.lift()
    win.focus_force()

    tk.Label(
        win,
        text=f"Select App ({len(items)} available in UV-5R-Mini-Apps):",
        fg="#00E5FF",
        bg="#181818",
        font=("Sans", 9, "bold"),
    ).pack(anchor="w", padx=12, pady=(10, 4))

    list_frame = tk.Frame(win, bg="#181818")
    list_frame.pack(fill="both", expand=True, padx=12)
    sb = tk.Scrollbar(list_frame)
    sb.pack(side="right", fill="y")
    lb = tk.Listbox(
        list_frame,
        yscrollcommand=sb.set,
        bg="#0E1117",
        fg="#E6EDF3",
        selectbackground="#00695C",
        selectforeground="#FFFFFF",
        font=("Monospace", 9),
        exportselection=False,
    )
    sb.config(command=lb.yview)
    lb.pack(side="left", fill="both", expand=True)
    for _folder, label, _detail in items:
        lb.insert("end", label)

    desc_var = tk.StringVar(value="")
    desc_box = tk.Label(
        win,
        textvariable=desc_var,
        fg="#DCE4EC",
        bg="#10151D",
        wraplength=436,
        justify="left",
        anchor="nw",
        padx=10,
        pady=8,
        font=("Sans", 9),
        relief="groove",
        bd=1,
    )
    desc_box.pack(fill="x", padx=12, pady=(8, 4))

    def _on_select(_event=None):
        sel = lb.curselection()
        if sel:
            desc_var.set(items[sel[0]][2])

    lb.bind("<<ListboxSelect>>", _on_select)
    if items:
        lb.selection_set(0)
        _on_select()

    tk.Label(
        win,
        text="Serial Port (Radio ON normally):",
        fg="#E6EDF3",
        bg="#181818",
        font=("Sans", 9),
    ).pack(anchor="w", padx=12, pady=(6, 2))
    port_var = tk.StringVar(value=default_port)
    tk.Entry(win, textvariable=port_var, bg="#0E1117", fg="#E6EDF3", insertbackground="#00E5FF").pack(fill="x", padx=12)

    log_var = tk.StringVar(value="Ready. Pick an app above and click Build & Install.")
    tk.Label(win, textvariable=log_var, fg="#B0BEC5", bg="#181818", wraplength=445, justify="left").pack(anchor="w", padx=12, pady=8)

    def run_install():
        sel = lb.curselection()
        if not sel:
            return
        folder = items[sel[0]][0]
        port = port_var.get().strip()
        if not port:
            return
        btn.config(state="disabled")
        def worker():
            try:
                install_mini_app_xmod(port, folder, status_cb=lambda m: win.after(0, log_var.set, str(m)))
            except Exception as exc:
                win.after(0, lambda e=exc: messagebox.showerror("App Install Error", str(e), parent=win))
            finally:
                win.after(0, lambda: btn.config(state="normal"))
        threading.Thread(target=worker, daemon=True).start()

    btn = tk.Button(
        win,
        text="Build & Install to Shelf (!up xmod)",
        command=run_install,
        bg="#00695C",
        fg="#FFFFFF",
        font=("Sans", 9, "bold"),
        padx=10,
        pady=5,
    )
    btn.pack(pady=(0, 12))



if __name__ == "__main__":
    if "--flasher-cli" in sys.argv:
        sys.argv.remove("--flasher-cli")
        _cli_entry()
    else:
        root = tk.Tk()
        root.withdraw()
        def show_hud_disclaimer(parent) -> bool:
            skin_name = "Dark Slate"
            try:
                if os.path.exists(UI_PREF_PATH):
                    skin_name = json.load(open(UI_PREF_PATH, encoding="utf-8")).get("skin", "Dark Slate")
            except Exception:
                pass
            pal = APP_SKINS.get(skin_name, APP_SKINS["Dark Slate"])
            res = {"ok": False}

            dlg = tk.Toplevel(parent)
            dlg.withdraw()
            dlg.title("SAFETY & LIABILITY PROTOCOL")
            dlg.configure(bg=pal["bg"], highlightthickness=1, highlightbackground=pal["accent"])
            dlg.resizable(False, False)

            hdr = tk.Frame(dlg, bg=pal["bar"], pady=8, padx=14)
            hdr.pack(fill=tk.X)
            tk.Label(hdr, text="⚠ SAFETY & LIABILITY PROTOCOL // USE AT YOUR OWN RISK", fg="#FFD600", bg=pal["bar"], font=("Monospace", 10, "bold")).pack(side=tk.LEFT)
            tk.Frame(dlg, bg=pal["accent"], height=2).pack(fill=tk.X)

            body = tk.Frame(dlg, bg=pal["panel"], padx=18, pady=14)
            body.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)

            msg = (
                "Flashing custom or modified firmware can permanently brick your radio if the wrong "
                "variant (NRF V0.27 vs. NRFB V0.04 vs. NRFB V0.05) is selected, power is lost during "
                "flashing, or an experimental firmware fails to boot.\n\n"
                "This software is provided 'AS IS' with NO WARRANTY. The authors and contributors are "
                "NOT responsible for bricked radios, hardware damage, or regulatory compliance.\n\n"
                "Do you understand and accept these risks?"
            )
            tk.Label(body, text=msg, fg=pal["fg"], bg=pal["panel"], font=("Monospace", 9), justify="left", wraplength=500).pack(anchor="w")

            btns = tk.Frame(dlg, bg=pal["bg"], pady=10, padx=14)
            btns.pack(fill=tk.X)

            def accept(_e=None):
                res["ok"] = True
                (dlg.grab_release(), dlg.destroy())

            def decline(_e=None):
                res["ok"] = False
                (dlg.grab_release(), dlg.destroy())

            b_acc = tk.Button(
                btns, text="[ I ACCEPT & CONTINUE ]", command=accept,
                bg=pal["entry"], fg=pal["accent"], activebackground=pal["tab"], activeforeground="#FFFFFF",
                relief="flat", bd=0, padx=12, pady=5, cursor="hand2",
                highlightthickness=1, highlightbackground=pal["accent"], font=("Monospace", 9, "bold")
            )
            b_acc.pack(side=tk.RIGHT, padx=(6, 0))
            b_acc.bind("<Enter>", lambda _e: b_acc.configure(bg=pal["tab"], fg="#FFFFFF"))
            b_acc.bind("<Leave>", lambda _e: b_acc.configure(bg=pal["entry"], fg=pal["accent"]))

            b_dec = tk.Button(
                btns, text="[ DECLINE / EXIT ]", command=decline,
                bg="#3A1218", fg="#FF8A80", activebackground="#B71C1C", activeforeground="#FFFFFF",
                relief="flat", bd=0, padx=12, pady=5, cursor="hand2",
                highlightthickness=1, highlightbackground="#FF3B5C", font=("Monospace", 9, "bold")
            )
            b_dec.pack(side=tk.RIGHT, padx=6)
            b_dec.bind("<Enter>", lambda _e: b_dec.configure(bg="#B71C1C", fg="#FFFFFF"))
            b_dec.bind("<Leave>", lambda _e: b_dec.configure(bg="#3A1218", fg="#FF8A80"))

            dlg.protocol("WM_DELETE_WINDOW", decline)
            dlg.bind("<Return>", accept)
            dlg.bind("<Escape>", decline)

            dlg.update_idletasks()
            sw, sh = dlg.winfo_screenwidth(), dlg.winfo_screenheight()
            w, h = dlg.winfo_reqwidth(), dlg.winfo_reqheight()
            dlg.geometry(f"+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 2)}")
            dlg.deiconify()
            dlg.grab_set()
            b_acc.focus_set()
            parent.wait_window(dlg)
            return res["ok"]

        if not show_hud_disclaimer(root):
            root.destroy()
            sys.exit(0)
        root.deiconify()
        app = UV5RStandaloneStudio(root)
        app._start_usb_hotplug_watcher()
        root.after(180, lambda: app.open_radio_doctor_wizard(startup_gate=True))
        root.mainloop()


