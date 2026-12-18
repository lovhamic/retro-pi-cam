"""ST7735 SPI display & HDMI (pygame) mirror manager."""

from __future__ import annotations

import numbers
import os
import threading
import time
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np
from PIL import Image

import config


def _build_st7735_driver():
    """Return a Pi 5-compatible ST7735 subclass fixing init and chunked SPI writes."""
    import st7735  # type: ignore

    class ST7735Panel(st7735.ST7735):
        """ST7735R 128x160 driver using chunked writebytes2 and full power-ctrl init."""

        def send(self, data, is_data: bool = True, chunk_size: int = 4096) -> None:
            self.set_pin(self._dc, is_data)
            if isinstance(data, numbers.Number):
                self._spi.writebytes([int(data) & 0xFF])
                return
            if isinstance(data, (bytes, bytearray, memoryview)):
                buf = data
            else:
                buf = bytes(data)
            if len(buf) <= chunk_size:
                self._spi.writebytes2(buf)
            else:
                view = memoryview(buf)
                for offset in range(0, len(view), chunk_size):
                    self._spi.writebytes2(view[offset : offset + chunk_size])

        def _init(self) -> None:
            self.command(st7735.ST7735_SWRESET)
            time.sleep(0.150)

            self.command(st7735.ST7735_SLPOUT)
            time.sleep(0.500)

            self.command(st7735.ST7735_FRMCTR1)
            self.data([0x01, 0x2C, 0x2D])

            self.command(st7735.ST7735_FRMCTR2)
            self.data([0x01, 0x2C, 0x2D])

            self.command(st7735.ST7735_FRMCTR3)
            self.data([0x01, 0x2C, 0x2D, 0x01, 0x2C, 0x2D])

            self.command(st7735.ST7735_INVCTR)
            self.data([0x07])

            self.command(st7735.ST7735_PWCTR1)
            self.data([0xA2, 0x02, 0x84])

            self.command(st7735.ST7735_PWCTR2)
            self.data([0xC5])

            self.command(st7735.ST7735_PWCTR3)
            self.data([0x0A, 0x00])

            self.command(st7735.ST7735_PWCTR4)
            self.data([0x8A, 0x2A])

            self.command(st7735.ST7735_PWCTR5)
            self.data([0x8A, 0xEE])

            self.command(st7735.ST7735_VMCTR1)
            self.data([0x0E])

            self.command(st7735.ST7735_INVON if self._invert else st7735.ST7735_INVOFF)

            self.command(st7735.ST7735_MADCTL)
            self.data([0xC8 if self._bgr else 0xC0])

            self.command(st7735.ST7735_COLMOD)
            self.data([0x05])

            self.command(st7735.ST7735_CASET)
            self.data([0x00, self._offset_left, 0x00, self._width + self._offset_left - 1])

            self.command(st7735.ST7735_RASET)
            self.data([0x00, self._offset_top, 0x00, self._height + self._offset_top - 1])

            self.command(st7735.ST7735_GMCTRP1)
            self.data([
                0x02, 0x1C, 0x07, 0x12, 0x37, 0x32, 0x29, 0x2D,
                0x29, 0x25, 0x2B, 0x39, 0x00, 0x01, 0x03, 0x10,
            ])

            self.command(st7735.ST7735_GMCTRN1)
            self.data([
                0x03, 0x1D, 0x07, 0x06, 0x2E, 0x2C, 0x29, 0x2D,
                0x2E, 0x2E, 0x37, 0x3F, 0x00, 0x00, 0x02, 0x10,
            ])

            self.command(st7735.ST7735_NORON)
            time.sleep(0.010)

            self.display_on()
            time.sleep(0.100)
            self._last_keepalive = time.monotonic()

        def keepalive(self) -> None:
            """Re-assert wake/display-on/pixel-format registers to self-heal SPI glitches."""
            self.command(st7735.ST7735_SLPOUT)
            self.command(st7735.ST7735_INVON if self._invert else st7735.ST7735_INVOFF)
            self.command(st7735.ST7735_MADCTL)
            self.data([0xC8 if self._bgr else 0xC0])
            self.command(st7735.ST7735_COLMOD)
            self.data([0x05])
            self.command(st7735.ST7735_NORON)
            self.display_on()

        def display(self, image: Image.Image) -> None:
            now = time.monotonic()
            if (now - getattr(self, "_last_keepalive", 0.0)) >= config.DISPLAY_KEEPALIVE_INTERVAL:
                self.keepalive()
                self._last_keepalive = now
            self.set_window()
            pb = np.rot90(np.asarray(image.convert("RGB")), self._rotation // 90).astype(np.uint16)
            color = ((pb[:, :, 0] & 0xF8) << 8) | ((pb[:, :, 1] & 0xFC) << 3) | (pb[:, :, 2] >> 3)
            raw_bytes = np.dstack(((color >> 8) & 0xFF, color & 0xFF)).astype(np.uint8).tobytes()
            self.data(raw_bytes)

    return ST7735Panel


class DisplayManager:
    """Handles ST7735 SPI display and optional HDMI desktop/TV output via pygame."""

    def __init__(self, enable_hdmi: bool = config.ENABLE_HDMI_DISPLAY) -> None:
        self._display = None
        self.hardware_ready = False
        self.hdmi_ready = False
        self._pygame = None
        self._screen = None
        self._fullscreen = config.HDMI_FULLSCREEN
        self._blit_rect: Optional[Tuple[int, int, int, int]] = None
        self._spi_lock = threading.Lock()
        self._hw_lock = threading.Lock()
        self._spi_event = threading.Event()
        self._spi_stop = False
        self._pending_spi_image: Optional[Image.Image] = None
        self._spi_thread: Optional[threading.Thread] = None

        self._init_st7735()
        if enable_hdmi:
            self._init_hdmi()

    def _init_st7735(self) -> None:
        spidev_path = Path(f"/dev/spidev{config.SPI_PORT}.{config.SPI_CS}")
        if not spidev_path.exists():
            print(f"[DisplayManager] {spidev_path} not found; ST7735 disabled.")
            return

        try:
            ST7735Panel = _build_st7735_driver()
            self._display = ST7735Panel(
                port=config.SPI_PORT,
                cs=config.SPI_CS,
                dc=config.DC_PIN,
                backlight=config.BACKLIGHT_PIN,
                rst=config.RST_PIN,
                width=config.DISPLAY_WIDTH,
                height=config.DISPLAY_HEIGHT,
                rotation=config.DISPLAY_ROTATION,
                offset_left=config.DISPLAY_OFFSET_LEFT,
                offset_top=config.DISPLAY_OFFSET_TOP,
                invert=config.DISPLAY_INVERT,
                bgr=config.DISPLAY_BGR,
                spi_speed_hz=config.SPI_SPEED_HZ,
            )
            self.hardware_ready = True
            self._spi_thread = threading.Thread(target=self._spi_worker, daemon=True)
            self._spi_thread.start()
            print(
                f"[DisplayManager] ST7735 ready on {spidev_path} "
                f"(DC=GPIO{config.DC_PIN}, RST=GPIO{config.RST_PIN}, "
                f"rot={config.DISPLAY_ROTATION}, speed={config.SPI_SPEED_HZ // 1_000_000}MHz)"
            )
        except Exception as exc:
            self._display = None
            self.hardware_ready = False
            print(f"[DisplayManager] ST7735 init failed ({exc}); continuing without SPI TFT.")

    def _init_hdmi(self) -> None:
        uid = os.getuid()
        runtime_dir = Path(f"/run/user/{uid}")
        if runtime_dir.exists():
            os.environ.setdefault("XDG_RUNTIME_DIR", str(runtime_dir))
            if (runtime_dir / "wayland-0").exists():
                os.environ.setdefault("WAYLAND_DISPLAY", "wayland-0")
        os.environ.setdefault("DISPLAY", ":0")
        os.environ.setdefault("SDL_VIDEO_ALLOW_SCREENSAVER", "0")

        try:
            import pygame  # type: ignore

            pygame.init()
            self._pygame = pygame
            self._create_hdmi_surface()
            pygame.display.set_caption("RETRO PI CAMERA")
            pygame.mouse.set_visible(not self._fullscreen)
            self.hdmi_ready = True
            info = pygame.display.Info()
            print(f"[DisplayManager] HDMI display active ({info.current_w}x{info.current_h}, fullscreen={self._fullscreen})")
        except Exception as exc:
            self._pygame = None
            self._screen = None
            self.hdmi_ready = False
            print(f"[DisplayManager] HDMI display unavailable ({exc}).")

    def _create_hdmi_surface(self) -> None:
        pygame = self._pygame
        assert pygame is not None
        if self._fullscreen:
            info = pygame.display.Info()
            sw = info.current_w or (config.CANVAS_WIDTH * config.HDMI_WINDOW_SCALE)
            sh = info.current_h or (config.CANVAS_HEIGHT * config.HDMI_WINDOW_SCALE)
            self._screen = pygame.display.set_mode((sw, sh), pygame.FULLSCREEN)
        else:
            sw = config.CANVAS_WIDTH * config.HDMI_WINDOW_SCALE
            sh = config.CANVAS_HEIGHT * config.HDMI_WINDOW_SCALE
            self._screen = pygame.display.set_mode((sw, sh), pygame.RESIZABLE)
        self._update_blit_rect()

    def _update_blit_rect(self) -> None:
        if self._screen is None:
            return
        sw, sh = self._screen.get_size()
        scale = max(1, min(sw // config.CANVAS_WIDTH, sh // config.CANVAS_HEIGHT))
        dw = config.CANVAS_WIDTH * scale
        dh = config.CANVAS_HEIGHT * scale
        ox = (sw - dw) // 2
        oy = (sh - dh) // 2
        self._blit_rect = (ox, oy, dw, dh)

    def poll_hdmi_events(self) -> List[str]:
        """Pump pygame events on the main thread and map keys to camera actions."""
        if not self.hdmi_ready or self._pygame is None:
            return []

        pygame = self._pygame
        actions: List[str] = []
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                actions.append("quit")
            elif event.type == pygame.VIDEORESIZE:
                self._update_blit_rect()
            elif event.type == pygame.KEYDOWN:
                key = event.key
                if key in (pygame.K_SPACE, pygame.K_RETURN, pygame.K_KP_ENTER):
                    actions.append("shutter")
                elif key in (pygame.K_RIGHT, pygame.K_d):
                    actions.append("next_preset")
                elif key in (pygame.K_LEFT, pygame.K_a):
                    actions.append("prev_preset")
                elif key == pygame.K_m:
                    actions.append("toggle_hud")
                elif key == pygame.K_t:
                    actions.append("toggle_grid")
                elif key == pygame.K_g:
                    actions.append("toggle_gallery")
                elif key == pygame.K_s:
                    actions.append("toggle_video_menu")
                elif key == pygame.K_v:
                    actions.append("toggle_record")
                elif key == pygame.K_f:
                    self._fullscreen = not self._fullscreen
                    self._create_hdmi_surface()
                    pygame.mouse.set_visible(not self._fullscreen)
                elif key in (pygame.K_q, pygame.K_ESCAPE):
                    actions.append("quit")
        return actions

    def _push_spi_frame(self, image: Image.Image) -> None:
        if self._display is None:
            return
        with self._hw_lock:
            try:
                self._display.display(image)
            except Exception as exc:
                print(f"[DisplayManager] ST7735 write failed ({exc}); resetting panel...")
                try:
                    self._display.reset()
                    self._display._init()
                    self._display.display(image)
                except Exception as rec_exc:
                    print(f"[DisplayManager] ST7735 recovery failed: {rec_exc}")

    def _spi_worker(self) -> None:
        while not self._spi_stop:
            self._spi_event.wait(timeout=0.1)
            self._spi_event.clear()
            with self._spi_lock:
                img = self._pending_spi_image
                self._pending_spi_image = None
            if img is not None and self._display is not None:
                self._push_spi_frame(img)

    def show(self, image: Image.Image, sync_spi: bool = False) -> None:
        """Push a 160x128 RGB Pillow image to ST7735 and/or HDMI window."""
        if image.size != (config.CANVAS_WIDTH, config.CANVAS_HEIGHT):
            image = image.resize((config.CANVAS_WIDTH, config.CANVAS_HEIGHT), Image.Resampling.NEAREST)
        if image.mode != "RGB":
            image = image.convert("RGB")

        if self.hardware_ready and self._display is not None:
            if sync_spi or self._spi_thread is None:
                self._push_spi_frame(image)
            else:
                with self._spi_lock:
                    self._pending_spi_image = image.copy()
                self._spi_event.set()

        if self.hdmi_ready and self._pygame is not None and self._screen is not None:
            pygame = self._pygame
            raw = image.tobytes()
            surf = pygame.image.frombuffer(raw, (config.CANVAS_WIDTH, config.CANVAS_HEIGHT), "RGB")
            if self._blit_rect is None:
                self._update_blit_rect()
            ox, oy, dw, dh = self._blit_rect  # type: ignore[misc]
            scaled = pygame.transform.scale(surf, (dw, dh))
            self._screen.fill(config.HDMI_BG_COLOR)
            self._screen.blit(scaled, (ox, oy))
            pygame.display.flip()

    def clear(self, color: tuple = config.COLOR_CANVAS) -> None:
        """Fill active display(s) with a solid color."""
        blank = Image.new("RGB", (config.CANVAS_WIDTH, config.CANVAS_HEIGHT), color)
        self.show(blank, sync_spi=True)

    def close(self) -> None:
        self._spi_stop = True
        self._spi_event.set()
        if self._spi_thread is not None and self._spi_thread.is_alive():
            self._spi_thread.join(timeout=1.0)
        if self.hardware_ready and self._display is not None:
            try:
                blank = Image.new("RGB", (config.CANVAS_WIDTH, config.CANVAS_HEIGHT), config.COLOR_INK)
                with self._hw_lock:
                    self._display.display(blank)
            except Exception:
                pass
        if self.hdmi_ready and self._pygame is not None:
            try:
                self._pygame.quit()
            except Exception:
                pass
            self.hdmi_ready = False
