# Retro Pi 5 Camera

A standalone, tactile retro digital camera built on **Raspberry Pi 5** with a **1.8" ST7735 SPI TFT (128×160)** display, **Raspberry Pi Camera Module 3 (`imx708`)**, **4 physical GPIO push-buttons**, **USB microphone audio**, **2-pass video stabilization**, and **silent background Google Drive sync**.

The interface uses a crisp paper-white (`#F8F8F6`), carbon-black (`#141414`), and vermilion-red (`#E63928`) minimal layout inspired by Braun industrial design, Teenage Engineering, and classic point-and-shoot cameras.

---

## Working Showcase

| Boot Splash | Live Viewfinder (`RETRO LUT (1)`) |
| :---: | :---: |
| ![Boot Splash](docs/images/ui_boot_splash.png) | ![Live Viewfinder](docs/images/ui_live_viewfinder.png) |

| Video Recording HUD (`REC` + Timer) | Video Setup Menu (Hold Gallery) |
| :---: | :---: |
| ![Recording HUD](docs/images/ui_recording_hud.png) | ![Video Setup Menu](docs/images/ui_video_setup.png) |

### Full-Resolution Sample Photo (`1920×1080` + Retro Date Stamp)
![Sample Capture](docs/images/sample_capture_lut1.jpg)

### Ported OBS Retro Effects (`presets/obs-retro/`)
![OBS Retro Effects Grid](docs/images/obs_effects_grid.png)

---

## Features

- **Raspberry Pi 5 Native:** Uses `picamera2` (`libcamera`), `st7735` v1.0.0+ (`gpiod` / `gpiodevice`), `gpiozero` / `lgpio`, `Pillow`, and `numpy` (no deprecated `RPi.GPIO` or legacy `picamera`).
- **Dual-Stream Camera Pipeline:**
  - Low-res `320×240` viewfinder stream downsampled to `152×92` for ~20 FPS live preview.
  - High-res `1920×1080` still captures processed in a background thread with optional `'YY MM DD` amber retro date stamp.
  - Continuous Phase-Detection Autofocus (`AfModeEnum.Continuous`) enabled automatically on supported sensors such as Camera Module 3 (`imx708`).
- **Dynamic Preset Engine (`presets/`):**
  - Always includes `RAW` first, then recursively discovers `.cube` 3D LUTs (accelerated via C `Pillow.ImageFilter.Color3DLUT` with 4-thread HD tiling), `.json` filter configs, and `.py` custom filter hooks.
  - Falls back to built-in retro presets (`B&W FILM`, `WARM 90S`, `LO-FI`) if `presets/` is empty.
- **Hold-to-Record Video + USB Mic + EIS Stabilization:**
  - Hold **Shutter (`GPIO17`)** for `0.6s` (or press `v`) to start `.mp4` video recording; tap Shutter to stop & save.
  - Records gap-free `48 kHz` mono audio from an auto-detected USB microphone via `arecord` and muxes cleanly with `ffmpeg`.
  - Hold **Gallery (`GPIO23`)** for `0.6s` (or press `s`) to open the **Video Setup** menu:
    - **QUALITY:** `720P` (`1280×720`) / `1080P` (`1920×1080`)
    - **FPS:** `20` / `30` / `50` / `60`
    - **FILTER:** `ON` (live LUT/preset) / `OFF` (fast `YUV420` → `libx264` high-FPS path)
    - **STAB:** `ON` / `OFF` (non-blocking 2-pass `ffmpeg` `vidstab` electronic image stabilization)
- **Dual Output (1.8" ST7735 + Optional HDMI Mirror):**
  - Asynchronous ST7735 SPI thread (8 MHz) keeps the camera loop responsive while driving the 1.8" TFT, and optionally mirrors fullscreen onto an HDMI display via `pygame`.
- **Silent Offline-Queued Google Drive Sync:**
  - Silently uploads captured photos and stabilized videos in the background via `rclone` (or Google OAuth2) without showing any messages on the camera screen.
  - Tracks completed uploads in `drive_state.json`; if Wi-Fi is offline, captures stay queued and catch up automatically every 20 seconds once reconnected.

---

## Hardware & Pinout

### Required Hardware
- Raspberry Pi 5 (Raspberry Pi OS 64-bit, Bookworm / Trixie)
- Raspberry Pi Camera Module 3 (`imx708`) or USB webcam
- 1.8" TFT SPI Display `128×160 v1.1` (`ST7735` controller)
- 4× momentary tactile push-buttons (no external resistors needed; internal pull-ups used)
- Optional: USB PnP Microphone (auto-detected via `arecord -l`)

### 1.8" ST7735 Display Wiring

| Display Pin | Function | Pi 5 BCM GPIO | Physical Header Pin | Notes |
| :--- | :--- | :--- | :--- | :--- |
| `GND` | Ground | — | **Pin 6** (or 9 / 20) | Common ground |
| `VCC` | Power | — | **Pin 2** or **Pin 4** (`5V`) | Use `5V` if PCB has `U1` regulator & open `J1` jumper (`3.3V` otherwise) |
| `LED` | Backlight | — | **Pin 1** or **Pin 17** (`3.3V`) | Hardwired 3.3V (`backlight=None`) |
| `A0` (`DC`) | Data / Command | `GPIO24` | **Pin 18** | — |
| `SDA` (`MOSI`) | SPI0 MOSI | `GPIO10` | **Pin 19** | — |
| `RESET` | Reset | `GPIO25` | **Pin 22** | — |
| `SCK` (`SCLK`) | SPI0 Clock | `GPIO11` | **Pin 23** | — |
| `CS` | SPI0 CE0 | `GPIO8` | **Pin 24** | `/dev/spidev0.0` |

### 4-Button Control Wiring

Wire one leg of each push-button to its GPIO pin and the other leg to any **`GND`** pin (e.g., Pin 9, Pin 14, Pin 30, Pin 34, Pin 39):

| Button | BCM GPIO | Physical Pin | Short Press (`< 0.6s`) | Hold (`>= 0.6s`) |
| :--- | :--- | :--- | :--- | :--- |
| **Shutter** | `GPIO17` | **Pin 11** | Capture Photo / Stop Video / Set Menu Value | Start Video Recording |
| **Next** | `GPIO27` | **Pin 13** | Next Preset / Next Photo / Menu Down | — |
| **Prev** | `GPIO22` | **Pin 15** | Previous Preset / Prev Photo / Menu Up | — |
| **Gallery** | `GPIO23` | **Pin 16** | Open or Exit Gallery / Exit Menu | Open or Close **Video Setup** |

---

## Installation (Raspberry Pi 5)

### 1. Enable SPI and Verify Camera
SSH into your Raspberry Pi 5 and enable the hardware SPI interface:

```bash
sudo raspi-config nonint do_spi 0
sudo reboot
```

After reboot, verify SPI and the camera module are detected:

```bash
ls -la /dev/spidev0.0
rpicam-hello --list-cameras
```

### 2. Install System Packages
Install `ffmpeg` (for video encoding and `vidstab` stabilization), `alsa-utils` (`arecord`), `python3-picamera2`, and `rclone` (for Google Drive sync):

```bash
sudo apt update
sudo apt install -y git ffmpeg alsa-utils python3-venv python3-picamera2 rclone
```

### 3. Clone Repository & Create Virtual Environment
Use `--system-site-packages` so the venv inherits `apt`-installed `libcamera` / `picamera2` / `gpiod` / `spidev` bindings:

```bash
git clone https://github.com/lovhamic/retro-pi-cam.git
cd retro-pi-cam
python3 -m venv --system-site-packages .venv
./.venv/bin/pip install --upgrade pip
./.venv/bin/pip install -r requirements.txt
```

### 4. Test Display & Render a Preview Frame
Run the single-frame preview test to verify camera, preset LUT, UI layout, and ST7735 output:

```bash
./.venv/bin/python main.py --render-preview --preset 1
```

This pushes a rendered `160×128` frame to the ST7735 screen and saves `debug_ui_preview.png`.

### 5. Launch the Camera App
- **Interactive (SSH keyboard + HDMI + ST7735 + GPIO buttons):**
  ```bash
  ./.venv/bin/python main.py
  ```
- **ST7735-only (headless, disable HDMI `pygame` window):**
  ```bash
  ./.venv/bin/python main.py --no-hdmi
  ```
- **Background daemon (controlled via physical GPIO buttons):**
  ```bash
  setsid -f ./.venv/bin/python -u main.py > retro_cam.log 2>&1 < /dev/null
  ```

---

## Display Calibration

Different 1.8" ST7735 PCB batches ("Red Tab", "Green Tab", "Black Tab") have slight panel differences. If colors or alignment look off on your screen, edit [config.py](config.py):

```python
DISPLAY_ROTATION = 90      # Landscape orientation: 90 or 270
DISPLAY_BGR = False        # Set True if red and blue appear swapped
DISPLAY_INVERT = False     # Set True if colors appear inverted (negative)
DISPLAY_OFFSET_LEFT = 0    # Try 2 if a 2px strip of noise appears on the edge
DISPLAY_OFFSET_TOP = 0     # Try 1 if a 1px strip of noise appears on the edge
SPI_SPEED_HZ = 8_000_000   # Lower to 4_000_000 if longer jumper wires flicker
```

---

## Controls Reference

| Action | Hardware Button | SSH / HDMI Keyboard |
| :--- | :--- | :--- |
| Capture Photo / Stop Video | Tap **Shutter** (`GPIO17`) | `SPACE` or `ENTER` |
| Start Video Recording | Hold **Shutter** (`0.6s`) | `v` |
| Cycle Preset / Gallery Photo | **Prev** (`GPIO22`) / **Next** (`GPIO27`) | `LEFT` / `RIGHT` or `a` / `d` |
| Toggle Quick Gallery | Tap **Gallery** (`GPIO23`) | `g` |
| Open / Exit Video Setup | Hold **Gallery** (`0.6s`) | `s` |
| Toggle Clean Viewfinder HUD | — | `m` |
| Toggle Rule-of-Thirds Dots | — | `t` |
| Toggle HDMI Fullscreen | — | `f` |
| Quit | — | `q` (or `ESC` in HDMI window) |

---

## Setting Up Silent Google Drive Sync

1. Set your target Google Drive folder ID in [config.py](config.py) (`DRIVE_FOLDER_ID`) or `setup_drive_sync.sh` (`FOLDER_ID`).
2. On a computer with a web browser (`rclone` installed), run the helper script to authorize Google Drive once and push the `rclone.conf` token to your Pi:
   ```bash
   ./setup_drive_sync.sh pi5
   ```
   *(Or run `ssh -t -L 53682:127.0.0.1:53682 pi5 "rclone config"` to authenticate directly via SSH port forwarding without installing `rclone` on your laptop.)*
3. Once configured, every photo and video is uploaded silently in the background. If Wi-Fi drops, captures remain queued locally in `captures/` and sync automatically in chronological order once reconnected.

---

## Adding Custom Presets

Drop any of the following into `presets/` (scanned recursively on startup):
- **`.cube`**: Standard 3D LUTs (e.g., exported from Lightroom / DaVinci Resolve).
- **`.json`**: Lightweight parametric filters supporting `contrast`, `saturation`, `warmth`, `tint`, `grain`, `vignette`, `fade`, `monochrome`, and `date_stamp`.
- **`.py`**: Custom Python module exposing `apply(frame: np.ndarray) -> np.ndarray`.

---

## Auto-Start on Boot (Optional `systemd`)

To launch the camera automatically whenever your Pi 5 powers on, create `/etc/systemd/system/retro-pi-cam.service`:

```ini
[Unit]
Description=Retro Pi 5 Camera
After=multi-user.target sound.target

[Service]
User=ts
WorkingDirectory=/home/ts/retro-pi-cam
ExecStart=/home/ts/retro-pi-cam/.venv/bin/python -u main.py --no-hdmi
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

Enable and start it:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now retro-pi-cam
```

---

## Project Structure

```text
retro-pi-cam/
├── config.py             # Pinout, display calibration, video defaults, paths
├── main.py               # Event loop, video recorder, stabilization, state machine
├── camera_manager.py     # picamera2 dual-stream, AF, USB/synthetic fallbacks
├── display_manager.py    # Async ST7735 SPI driver + HDMI pygame mirror
├── ui_renderer.py        # 160x128 minimal white retro UI compositor (Pillow)
├── preset_engine.py      # Dynamic .cube / .json / .py scanner & date stamp
├── obs_effects.py        # Fast NumPy/Pillow ports of 12 OBS Retro Effects
├── input_handler.py      # Non-blocking SSH keyboard + GPIO buttons (tap & hold)
├── drive_uploader.py     # Silent offline-queued Google Drive background uploader
├── setup_drive_sync.sh   # One-command rclone OAuth setup helper
├── assets/fonts/         # Local Silkscreen 1-bit pixel fonts
├── presets/              # User presets (.cube, .xmp, .dng)
├── docs/images/          # Showcase screenshots and sample output
├── captures/             # Saved photos & videos (gitignored)
└── requirements.txt
```
