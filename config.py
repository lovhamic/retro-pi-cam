"""Configuration, pinout, display calibration, and UI constants for Retro Pi 5 Camera."""

from pathlib import Path

# ---------------------------------------------------------------------------
# Project Paths (all self-contained inside workspace)
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / "assets"
FONTS_DIR = ASSETS_DIR / "fonts"
PRESETS_DIR = BASE_DIR / "presets"
FRAMES_DIR = BASE_DIR / "frames"
CAPTURES_DIR = BASE_DIR / "captures"
DEBUG_PREVIEW_PATH = BASE_DIR / "debug_ui_preview.png"

# ---------------------------------------------------------------------------
# Background Google Drive Sync (silent, offline-queued)
# ---------------------------------------------------------------------------
ENABLE_DRIVE_UPLOAD = True
DRIVE_FOLDER_ID = "1T0xV5jHpW8pzXeoDquwO9mDbtW9-QG_t"
DRIVE_RCLONE_REMOTE = "gdrive"
DRIVE_TOKEN_PATH = BASE_DIR / "drive_token.json"
DRIVE_STATE_PATH = BASE_DIR / "drive_state.json"
SETUP_STATE_PATH = BASE_DIR / "setup_state.json"
DRIVE_RETRY_INTERVAL = 10.0
DRIVE_RCD_PORT = 5572
DRIVE_MAX_WORKERS = 2

FONT_REGULAR_PATH = FONTS_DIR / "Silkscreen-Regular.ttf"
FONT_BOLD_PATH = FONTS_DIR / "Silkscreen-Bold.ttf"

# ---------------------------------------------------------------------------
# ST7735 1.8" SPI TFT Display Configuration (Raspberry Pi 5)
# ---------------------------------------------------------------------------
SPI_PORT = 0                   # /dev/spidev0.0
SPI_CS = 0                     # CE0
DC_PIN = 24                    # GPIO24 (Physical Pin 18)
RST_PIN = 25                   # GPIO25 (Physical Pin 22)
BACKLIGHT_PIN = None           # Hardwired to 3.3V

# Native ST7735 panel dimensions & landscape UI canvas
DISPLAY_WIDTH = 128
DISPLAY_HEIGHT = 160
CANVAS_WIDTH = 160
CANVAS_HEIGHT = 128

# Panel calibration (adjust for your specific 1.8" ST7735 module)
DISPLAY_ROTATION = 270         # Landscape: 90 or 270 (270 for upside-down mount)
DISPLAY_BGR = False            # Set True if red/blue channels appear swapped on panel
DISPLAY_INVERT = False         # Set True if colors appear inverted on panel
DISPLAY_OFFSET_LEFT = 0        # Column offset (e.g. 0 or 2 depending on panel tab)
DISPLAY_OFFSET_TOP = 0         # Row offset (e.g. 0 or 1 depending on panel tab)
SPI_SPEED_HZ = 6_000_000       # 6 MHz SPI clock (cleaner signal integrity over jumper wires)
DISPLAY_KEEPALIVE_INTERVAL = 3.0  # Seconds between non-flickering SLPOUT/DISPON wake refreshes

# ---------------------------------------------------------------------------
# HDMI Preview Display Output (pygame on Pi desktop / TV)
# ---------------------------------------------------------------------------
ENABLE_HDMI_DISPLAY = True     # Mirror 160x128 canvas onto HDMI monitor/TV
HDMI_FULLSCREEN = True         # Fullscreen centered pixel-crisp scaling on TV
HDMI_WINDOW_SCALE = 8          # Windowed scale (160x8=1280 x 128x8=1024)
HDMI_BG_COLOR = (20, 20, 20)   # Matte black letterbox surround on TV

# ---------------------------------------------------------------------------
# Camera & Dual-Stream Configuration
# ---------------------------------------------------------------------------
PREVIEW_STREAM_SIZE = (320, 240)
CAPTURE_STREAM_SIZE = (1920, 1080)
VIDEO_SIZE = (1280, 720)
VIDEO_QUALITY_OPTIONS = ("720P", "1080P")
VIDEO_FPS_OPTIONS = (20, 30, 50, 60)
DEFAULT_VIDEO_QUALITY = "720P"
DEFAULT_VIDEO_FPS = 20
DEFAULT_VIDEO_FILTER = True
DEFAULT_VIDEO_STABILIZATION = True
ENABLE_VIDEO_AUDIO = True      # Record audio into .mp4 if capture device is found
AUDIO_DEVICE = "auto"          # "auto" scans `arecord -l` for USB mic (or e.g. "plughw:2,0")
AUDIO_SAMPLE_RATE = 48000
AUDIO_CHANNELS = 1
VIEWFINDER_SIZE = (152, 92)    # Centered 152x92 viewfinder in 160x128 canvas
CAPTURE_JPEG_QUALITY = 95
TARGET_FPS = 20
USB_CAMERA_INDEX = 0
CAMERA_ROTATION = 180          # 0 or 180 (180 for upside-down camera mount)
ENABLE_AUTOFOCUS = True        # Enable continuous PDAF on supported sensors (e.g. imx708)
AUTOFOCUS_FAST = False         # True = AfSpeedEnum.Fast, False = AfSpeedEnum.Normal

# ---------------------------------------------------------------------------
# GPIO Hardware Buttons (gpiozero with internal pull-ups)
# ---------------------------------------------------------------------------
ENABLE_GPIO_BUTTONS = True
BUTTON_SHUTTER_PIN = 17        # GPIO17 (Physical Pin 11)
BUTTON_NEXT_PRESET_PIN = 27    # GPIO27 (Physical Pin 13)
BUTTON_PREV_PRESET_PIN = 22    # GPIO22 (Physical Pin 15)
BUTTON_GALLERY_PIN = 23        # GPIO23 (Physical Pin 16)
BUTTON_BOUNCE_TIME = 0.015     # 15ms hardware debounce (prevents swallowing quick taps)
SHUTTER_HOLD_TIME = 0.6        # Seconds to hold shutter button to start video recording
GALLERY_HOLD_TIME = 0.6        # Seconds to hold gallery button to open video settings

# ---------------------------------------------------------------------------
# UI Palette (White Minimal Tactile Retro)
# ---------------------------------------------------------------------------
COLOR_CANVAS = (248, 248, 246)     # #F8F8F6 Crisp Paper White
COLOR_WHITE = (255, 255, 255)      # #FFFFFF Pure White
COLOR_INK = (20, 20, 20)           # #141414 Matte Carbon Black
COLOR_MUTED = (138, 138, 133)      # #8A8A85 Warm Gray
COLOR_ACCENT = (230, 57, 40)       # #E63928 Vermilion Red
COLOR_DATE_STAMP = (245, 132, 34)  # Classic amber/red retro film date stamp

# UI Layout Metrics (160x128 Landscape)
TOP_BAR_HEIGHT = 16
BOTTOM_BAR_HEIGHT = 16
VIEWFINDER_MARGIN_X = 4
VIEWFINDER_MARGIN_Y = 2
VIEWFINDER_BORDER = 1

# Feedback & Splash Timings (seconds)
BOOT_SPLASH_DURATION = 1.2
SHUTTER_FLASH_DURATION = 0.08
SAVED_BADGE_DURATION = 0.60
PRESET_PILL_DURATION = 0.40

# ---------------------------------------------------------------------------
# Retro Post-Processing Defaults
# ---------------------------------------------------------------------------
DEFAULT_DATE_STAMP = True          # Burn 'YY MM DD onto saved full-res captures
DEFAULT_SHOW_GRID = False          # Toggleable rule-of-thirds micro-dots
DEFAULT_FRAMES_ENABLED = False     # Save original + randomly framed photo when ON
SHOT_COUNTER_MAX = 999             # Simulated roll capacity display
