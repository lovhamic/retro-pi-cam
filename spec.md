# Project Spec: Retro Pi 5 Camera (1.8" ST7735 TFT)

## 1. Objective & Execution Environment
Build a standalone Python retro camera application for a **Raspberry Pi 5** equipped with a **1.8" ST7735 SPI TFT display (128×160)** and a camera module.
- **Deployment Target:** Executed and tested over SSH via CLI on Raspberry Pi OS (Bookworm or newer, 64-bit).
- **Strict Pi 5 Compatibility:** Do NOT use deprecated `RPi.GPIO` or legacy `picamera`. Use `st7735` (v1.0.0+, `gpiod` backend), `picamera2`, `lgpio`/`gpiozero`, `Pillow`, and `numpy`.
- **Self-Contained Assets:** All fonts, icons, and assets must be stored locally inside `assets/`. Do not rely on runtime URL fetches.

---

## 2. Hardware Configuration
- **Display:** 1.8" TFT SPI 128×160 v1.1 (ST7735 controller)
  - **SPI Port:** `0`, **CS:** `0` (`/dev/spidev0.0`)
  - **DC (A0):** `GPIO24` (Pin 18)
  - **RST (RESET):** `GPIO25` (Pin 22)
  - **Backlight (LED):** Hardwired to 3.3V (`backlight=None`)
  - **Orientation:** Landscape (`160×128`, `rotation=90` or `270` configurable in `config.py`)
  - **Color/Offset Config:** Expose `bgr`, `invert`, `offset_left`, and `offset_top` in `config.py` for quick panel calibration.
- **Camera:** Raspberry Pi Camera Module via `picamera2` (include a graceful fallback to OpenCV USB webcam or a synthetic test pattern if no camera is detected during SSH testing).
- **Input Controls (Dual Mode):**
  1. **SSH / Keyboard Mode (Always Active for Testing):**
     - `SPACE` / `ENTER`: Capture photo
     - `LEFT` / `RIGHT` (or `a` / `d`): Cycle filter presets
     - `m`: Toggle minimal HUD / clean viewfinder
     - `g`: Open quick gallery (view last captured photo)
     - `q`: Graceful exit
  2. **GPIO Hardware Buttons (Optional / Configurable in `config.py` via `gpiozero` with internal pull-ups):**
     - Shutter: `GPIO17`
     - Next Preset: `GPIO27`
     - Prev Preset: `GPIO22`

---

## 3. UI & Aesthetic Specification (160×128 Canvas)
The UI must embrace a **white, minimal, tactile retro aesthetic** inspired by Braun industrial design, Teenage Engineering, and classic Japanese point-and-shoot cameras.

### Color Palette
- **Primary Canvas / Chrome:** Crisp Paper White (`#F8F8F6`) and Pure White (`#FFFFFF`)
- **Primary Ink / Borders:** Matte Carbon Black (`#141414`)
- **Secondary Ink / Metadata:** Warm Gray (`#8A8A85`)
- **Accent (Shutter / Active Indicator):** Vermilion Red (`#E63928`)

### Typography
- Download and store a crisp, high-legibility pixel/retro-minimal TTF font locally in `assets/fonts/` (e.g., `Silkscreen`, `VT323`, `JetBrains Mono`, or `Press Start 2P` — prioritize crisp rendering at 8px–12px without blurry anti-aliasing).
- Disable heavy anti-aliasing (`draw.fontmode = "1"`) for tiny 8px labels so text stays razor-sharp on the 160×128 panel.

### Layout (Landscape 160×128)
- **Top Status Bar (Height: 16px, `#F8F8F6` background, 1px `#141414` bottom border):**
  - Left: Active preset name in uppercase (e.g., `KODAK 400`, truncated cleanly if long).
  - Right: Tiny red dot `●` + remaining shot counter or battery/mode icon + 4-char clock or shot count (e.g., `014`).
- **Center Viewfinder (152×92px, centered with 4px white margin and 1px black frame):**
  - Live filtered camera preview scaled and center-cropped to fit cleanly.
  - Subtle corner viewfinder brackets (`┌ ┐ └ ┘`) in white/black contrast.
  - Optional toggleable rule-of-thirds micro-dots.
- **Bottom Control Bar (Height: 16px, `#F8F8F6` background, 1px `#141414` top border):**
  - Left/Right: Minimal arrow indicators `<` and `>` showing preset navigation.
  - Center: Minimal pill or dot indicator showing current preset index (e.g., `• • ● • •`).
- **Feedback Animations:**
  - **Shutter Click:** Brief 80ms solid white flash on the viewfinder + subtle `"SAVED"` black-on-white badge for 600ms.
  - **Preset Switch:** Clean 400ms minimal white pill overlay in the center-bottom showing the preset name.
  - **Boot Screen:** 1.2s minimal white splash screen with a crisp 1-bit retro camera icon and title (`RETRO PI`).

---

## 4. Filter & Presets Engine (`presets/` Integration)
The user already has a `presets/` directory. The engine must dynamically scan `./presets/` on startup without hardcoding filenames:

1. **Auto-Discovery Formats:**
   - **`.cube` (3D LUTs):** Parse standard `.cube` files and apply via fast vectorized `numpy` trilinear/nearest lookup so preview stays responsive.
   - **`.json` (Filter Configs):** Support lightweight JSON presets defining `contrast`, `saturation`, `warmth`, `tint`, `grain`, `vignette`, `fade`, `monochrome`, and `date_stamp`.
   - **`.py` (Custom Hooks):** Optionally allow modular Python filter functions (`apply(frame: np.ndarray) -> np.ndarray`).
2. **Built-in Fallback Presets:** Always include `RAW` (no filter) first, plus 2–3 fallback retro looks (`B&W FILM`, `WARM 90s`, `LO-FI`) if the `presets/` folder is empty.
3. **Retro Post-Processing Options (Configurable per preset or globally):**
   - Subtle film grain overlay (precomputed tileable noise array for speed).
   - Optional classic amber/red retro date stamp (`'26 12 16`) burned onto saved full-res images only.

---

## 5. Dual-Stream Performance Architecture
- **Preview Stream:** Configure `picamera2` lores stream at `320×240` (RGB888), downsample to `152×92`, apply the active preset using vectorized `numpy` operations, composite onto the Pillow UI canvas, and push to ST7735. Target **15–24 FPS**.
- **Capture Stream:** On shutter trigger, capture from the high-res `picamera2` main stream (e.g., `1920×1080` or full sensor res), apply the *exact same* active preset in a background thread (so the UI doesn't freeze for long), and save to `./captures/IMG_YYYYMMDD_HHMMSS_<preset>.jpg` at quality 95.

---

## 6. Target Directory Structure
```text
retro-pi-cam/
├── spec.md
├── config.py              # Pinout, display calibration, paths, defaults
├── main.py                # Main event loop, state machine, threading
├── camera_manager.py      # picamera2 dual-stream + fallback handler
├── display_manager.py     # ST7735 initialization & frame pushing
├── ui_renderer.py         # Minimal white retro UI compositor (Pillow)
├── preset_engine.py       # Dynamic scanner for ./presets/ (.cube, .json)
├── input_handler.py       # Non-blocking SSH keyboard + GPIO buttons
├── assets/
│   └── fonts/             # Locally stored pixel/retro TTF font
├── presets/               # User's existing presets folder (DO NOT OVERWRITE)
├── captures/              # Saved full-resolution photos
└── requirements.txt