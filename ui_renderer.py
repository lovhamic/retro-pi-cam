"""Minimal white tactile retro UI compositor for 160x128 ST7735 canvas."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

import config


@dataclass
class UIState:
    preset_name: str = "RAW"
    preset_index: int = 0
    preset_count: int = 1
    shots_remaining: int = 999
    minimal_hud: bool = False
    show_grid: bool = config.DEFAULT_SHOW_GRID
    gallery_mode: bool = False
    gallery_label: str = ""
    shutter_flash: bool = False
    saved_badge: bool = False
    badge_text: str = "SAVED"
    preset_pill: Optional[str] = None
    is_recording: bool = False
    record_elapsed: float = 0.0
    video_menu_mode: bool = False
    video_menu_row: int = 0
    video_quality: str = config.DEFAULT_VIDEO_QUALITY
    video_fps: int = config.DEFAULT_VIDEO_FPS
    video_filter: bool = config.DEFAULT_VIDEO_FILTER
    video_stab: bool = config.DEFAULT_VIDEO_STABILIZATION
    is_stabilizing: bool = False
    frames_enabled: bool = config.DEFAULT_FRAMES_ENABLED
    frames_count: int = 0
    frames_label: str = "OFF"
    frame_select_mode: bool = False
    frame_select_label: str = "OFF"
    frame_select_index: int = 0
    frame_select_total: int = 2


def _load_font(path, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.truetype(str(path), size)
    except OSError:
        return ImageFont.load_default()


def _truncate_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
) -> str:
    if draw.textlength(text, font=font) <= max_width:
        return text
    ellipsis = ".."
    trimmed = text
    while trimmed and draw.textlength(trimmed + ellipsis, font=font) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed + ellipsis) if trimmed else ellipsis


class UIRenderer:
    """Renders boot splash, live viewfinder HUD, feedback badges, and gallery."""

    def __init__(self) -> None:
        self.width = config.CANVAS_WIDTH
        self.height = config.CANVAS_HEIGHT
        self.font_sm = _load_font(config.FONT_REGULAR_PATH, 8)
        self.font_bold = _load_font(config.FONT_BOLD_PATH, 8)
        self.font_title = _load_font(config.FONT_BOLD_PATH, 12)

        # Precompute viewfinder box coordinates (centered 152x92 inside 160x128)
        vf_w, vf_h = config.VIEWFINDER_SIZE
        self.vf_x0 = (self.width - vf_w) // 2
        self.vf_y0 = config.TOP_BAR_HEIGHT + ((self.height - config.TOP_BAR_HEIGHT - config.BOTTOM_BAR_HEIGHT - vf_h) // 2)
        self.vf_x1 = self.vf_x0 + vf_w - 1
        self.vf_y1 = self.vf_y0 + vf_h - 1

    def _new_canvas(self) -> Tuple[Image.Image, ImageDraw.ImageDraw]:
        img = Image.new("RGB", (self.width, self.height), config.COLOR_CANVAS)
        draw = ImageDraw.Draw(img)
        draw.fontmode = "1"  # Disable blurry anti-aliasing for crisp 1-bit pixel type
        return img, draw

    def render_boot_splash(self) -> Image.Image:
        """Render minimal white splash screen with 1-bit retro camera icon & title."""
        img, draw = self._new_canvas()

        # Crisp 1-bit Braun/Leica-inspired rangefinder camera icon centered above title
        cx = self.width // 2
        cy = 50
        body_w, body_h = 46, 28
        bx0 = cx - body_w // 2
        by0 = cy - body_h // 2
        bx1 = bx0 + body_w
        by1 = by0 + body_h

        # Top shutter button + prism bump
        draw.rectangle([bx0 + 6, by0 - 3, bx0 + 12, by0], fill=config.COLOR_ACCENT)
        draw.rectangle([bx0 + 17, by0 - 2, bx0 + 31, by0], fill=config.COLOR_INK)
        # Camera body outline
        draw.rectangle([bx0, by0, bx1, by1], fill=config.COLOR_WHITE, outline=config.COLOR_INK, width=2)
        # Rangefinder window
        draw.rectangle([bx0 + 6, by0 + 5, bx0 + 13, by0 + 9], fill=config.COLOR_INK)
        # Main lens barrel
        lx, ly = cx + 4, cy + 1
        draw.ellipse([lx - 9, ly - 9, lx + 9, ly + 9], fill=config.COLOR_CANVAS, outline=config.COLOR_INK, width=2)
        draw.ellipse([lx - 4, ly - 4, lx + 4, ly + 4], fill=config.COLOR_INK)
        draw.point((lx - 2, ly - 2), fill=config.COLOR_WHITE)

        # Title "RETRO PI"
        title = "RETRO PI"
        tw = draw.textlength(title, font=self.font_title)
        draw.text(((self.width - tw) / 2, 74), title, font=self.font_title, fill=config.COLOR_INK)

        # Subtle minimal subtitle rule
        sub = "ST7735 // PI 5"
        sw = draw.textlength(sub, font=self.font_sm)
        draw.text(((self.width - sw) / 2, 92), sub, font=self.font_sm, fill=config.COLOR_MUTED)
        return img

    def render_frame(self, viewfinder_rgb: np.ndarray, state: UIState) -> Image.Image:
        """Composite live/gallery frame and minimal white retro chrome into 160x128."""
        img, draw = self._new_canvas()
        vf_w, vf_h = config.VIEWFINDER_SIZE

        # 1. Center Viewfinder Frame (152x92)
        if state.frame_select_mode:
            self._draw_frame_selector(img, draw, viewfinder_rgb, state)
        elif state.video_menu_mode:
            self._draw_video_menu(draw, state)
        elif state.shutter_flash:
            draw.rectangle([self.vf_x0, self.vf_y0, self.vf_x1, self.vf_y1], fill=config.COLOR_WHITE)
        else:
            vf_img = Image.fromarray(viewfinder_rgb, mode="RGB")
            if vf_img.size != (vf_w, vf_h):
                vf_img = vf_img.resize((vf_w, vf_h), Image.Resampling.BILINEAR)
            img.paste(vf_img, (self.vf_x0, self.vf_y0))

            if not state.minimal_hud and not state.gallery_mode:
                self._draw_viewfinder_guides(draw, state.show_grid)

        # Crisp 1px Matte Carbon Black viewfinder border
        draw.rectangle(
            [self.vf_x0 - 1, self.vf_y0 - 1, self.vf_x1 + 1, self.vf_y1 + 1],
            outline=config.COLOR_INK,
            width=1,
        )

        # 2. Top Status Bar (Height: 16px)
        self._draw_top_bar(draw, state)

        # 3. Bottom Control Bar (Height: 16px)
        self._draw_bottom_bar(draw, state)

        # 4. Feedback Overlays
        if state.is_recording and not state.shutter_flash and not state.video_menu_mode:
            self._draw_rec_pill(draw, state.record_elapsed)
        if state.saved_badge:
            self._draw_badge(draw, state.badge_text, center_y=self.vf_y0 + vf_h // 2)
        elif state.is_stabilizing and not state.video_menu_mode and not state.is_recording:
            self._draw_badge(draw, "STABILIZING", center_y=self.vf_y1 - 12)
        elif state.preset_pill and not state.gallery_mode and not state.video_menu_mode:
            self._draw_badge(draw, state.preset_pill, center_y=self.vf_y1 - 12)

        return img

    def _draw_video_menu(self, draw: ImageDraw.ImageDraw, state: UIState) -> None:
        """Draw crisp minimal white Setup card inside the 152x92 viewfinder."""
        draw.rectangle([self.vf_x0, self.vf_y0, self.vf_x1, self.vf_y1], fill=config.COLOR_WHITE)
        rows = [
            ("QUALITY", state.video_quality),
            ("FPS", f"{state.video_fps}"),
            ("FILTER", "ON" if state.video_filter else "OFF"),
            ("STAB", "ON" if state.video_stab else "OFF"),
            ("FRAMES", state.frames_label),
        ]
        row_h = 13
        gap = 2
        start_y = self.vf_y0 + 3
        for idx, (key_label, val_label) in enumerate(rows):
            ry0 = start_y + idx * (row_h + gap)
            ry1 = ry0 + row_h
            rx0 = self.vf_x0 + 6
            rx1 = self.vf_x1 - 6
            selected = idx == state.video_menu_row
            if selected:
                draw.rectangle([rx0, ry0, rx1, ry1], fill=config.COLOR_INK)
                draw.rectangle([rx0 + 3, ry0 + 4, rx0 + 6, ry0 + 8], fill=config.COLOR_ACCENT)
                fg_key = config.COLOR_WHITE
                fg_val = config.COLOR_WHITE
            else:
                draw.rectangle([rx0, ry0, rx1, ry1], fill=config.COLOR_CANVAS, outline=config.COLOR_MUTED, width=1)
                fg_key = config.COLOR_INK
                fg_val = config.COLOR_INK

            draw.text((rx0 + 10, ry0 + 2), key_label, font=self.font_bold, fill=fg_key)
            val_fit = _truncate_text(draw, val_label, self.font_bold, 66)
            vw = draw.textlength(val_fit, font=self.font_bold)
            draw.text((rx1 - vw - 8, ry0 + 2), val_fit, font=self.font_bold, fill=fg_val)

        if state.video_menu_row == 4:
            note = f"SHUTTER:SCROLL ({state.frames_count})"
            note_col = config.COLOR_ACCENT if state.frames_enabled else config.COLOR_MUTED
        elif not state.video_filter:
            note = "FAST H264" + (" + EIS" if state.video_stab else " (NO LUT)")
            note_col = config.COLOR_ACCENT
        elif state.video_quality == "1080P":
            note = "LUT 1080P" + (" + EIS" if state.video_stab else " (~12FPS)")
            note_col = config.COLOR_MUTED
        else:
            note = f"LUT {state.video_quality}" + (" + EIS" if state.video_stab else " (~20FPS)")
            note_col = config.COLOR_MUTED
        nw = draw.textlength(note, font=self.font_sm)
        draw.text((self.vf_x0 + (config.VIEWFINDER_SIZE[0] - nw) / 2, self.vf_y1 - 11), note, font=self.font_sm, fill=note_col)

    def _draw_frame_selector(
        self,
        img: Image.Image,
        draw: ImageDraw.ImageDraw,
        viewfinder_rgb: np.ndarray,
        state: UIState,
    ) -> None:
        """Render scrollable frame preview selector inside the 152x92 viewfinder."""
        vf_w, vf_h = config.VIEWFINDER_SIZE
        if state.frame_select_label in ("OFF", "RANDOM"):
            draw.rectangle([self.vf_x0, self.vf_y0, self.vf_x1, self.vf_y1], fill=config.COLOR_WHITE)
            title = "NO FRAME" if state.frame_select_label == "OFF" else "RANDOM FRAME"
            sub = "ORIGINAL PHOTO ONLY" if state.frame_select_label == "OFF" else "NEW FRAME EACH SHOT"
            tw = draw.textlength(title, font=self.font_title)
            sw = draw.textlength(sub, font=self.font_sm)
            draw.text(
                (self.vf_x0 + (vf_w - tw) / 2, self.vf_y0 + 28),
                title,
                font=self.font_title,
                fill=config.COLOR_INK if state.frame_select_label == "OFF" else config.COLOR_ACCENT,
            )
            draw.text(
                (self.vf_x0 + (vf_w - sw) / 2, self.vf_y0 + 48),
                sub,
                font=self.font_sm,
                fill=config.COLOR_MUTED,
            )
        else:
            vf_img = Image.fromarray(viewfinder_rgb, mode="RGB")
            if vf_img.size != (vf_w, vf_h):
                vf_img = vf_img.resize((vf_w, vf_h), Image.Resampling.BILINEAR)
            img.paste(vf_img, (self.vf_x0, self.vf_y0))
            self._draw_badge(draw, state.frame_select_label, center_y=self.vf_y1 - 11)

    def _draw_rec_pill(self, draw: ImageDraw.ImageDraw, elapsed: float) -> None:
        """Draw a tiny crisp REC pill inside the top-left of the viewfinder."""
        bx0, by0 = self.vf_x0 + 5, self.vf_y0 + 5
        bx1, by1 = bx0 + 30, by0 + 11
        draw.rectangle([bx0, by0, bx1, by1], fill=config.COLOR_WHITE, outline=config.COLOR_INK, width=1)
        if int(elapsed * 2) % 2 == 0:
            draw.ellipse([bx0 + 3, by0 + 3, bx0 + 7, by0 + 7], fill=config.COLOR_ACCENT)
        draw.text((bx0 + 10, by0 + 1), "REC", font=self.font_bold, fill=config.COLOR_ACCENT)

    def _draw_top_bar(self, draw: ImageDraw.ImageDraw, state: UIState) -> None:
        draw.rectangle([0, 0, self.width - 1, config.TOP_BAR_HEIGHT - 1], fill=config.COLOR_CANVAS)
        draw.line([0, config.TOP_BAR_HEIGHT - 1, self.width - 1, config.TOP_BAR_HEIGHT - 1], fill=config.COLOR_INK)

        if state.frame_select_mode:
            draw.text((4, 3), "PICK FRAME", font=self.font_bold, fill=config.COLOR_INK)
            if state.frame_select_index <= 1:
                right_text = state.frame_select_label
            else:
                right_text = f"{state.frame_select_index - 1}/{max(1, state.frame_select_total - 2)}"
            rw = draw.textlength(right_text, font=self.font_sm)
            draw.text((self.width - rw - 4, 3), right_text, font=self.font_sm, fill=config.COLOR_ACCENT)
            return

        if state.video_menu_mode:
            draw.text((4, 3), "SETUP", font=self.font_bold, fill=config.COLOR_INK)
            right_text = "G:DONE"
            rw = draw.textlength(right_text, font=self.font_sm)
            draw.text((self.width - rw - 4, 3), right_text, font=self.font_sm, fill=config.COLOR_ACCENT)
            return

        if state.gallery_mode:
            left_text = "GALLERY"
            right_text = _truncate_text(draw, state.gallery_label or "LAST", self.font_sm, 82)
            rw = draw.textlength(right_text, font=self.font_sm)
            draw.text((4, 3), left_text, font=self.font_bold, fill=config.COLOR_INK)
            draw.text((self.width - rw - 4, 4), right_text, font=self.font_sm, fill=config.COLOR_MUTED)
            return

        if state.is_recording:
            secs = max(0, int(state.record_elapsed))
            timer_str = f"{secs // 60:02d}:{secs % 60:02d}"
            tw = draw.textlength(timer_str, font=self.font_bold)
            timer_x = self.width - tw - 4
            dot_x = timer_x - 8
            if int(state.record_elapsed * 2) % 2 == 0:
                draw.ellipse([dot_x, 6, dot_x + 4, 10], fill=config.COLOR_ACCENT)
            draw.text((timer_x, 3), timer_str, font=self.font_bold, fill=config.COLOR_ACCENT)
        else:
            # Right cluster: optional [F] frame indicator + tiny red dot + 3-digit shot counter
            counter_str = f"{max(0, state.shots_remaining):03d}"
            cw = draw.textlength(counter_str, font=self.font_sm)
            counter_x = self.width - cw - 4
            dot_x = counter_x - 8
            draw.ellipse([dot_x, 6, dot_x + 4, 10], fill=config.COLOR_ACCENT)
            draw.text((counter_x, 3), counter_str, font=self.font_sm, fill=config.COLOR_INK)
            if state.frames_enabled:
                fx1 = dot_x - 4
                fx0 = fx1 - 9
                draw.rectangle([fx0, 3, fx1, 12], fill=config.COLOR_ACCENT)
                draw.text((fx0 + 2, 3), "F", font=self.font_bold, fill=config.COLOR_WHITE)
                dot_x = fx0

        # Left cluster: active preset name in uppercase, cleanly truncated
        max_name_w = max(40, int(dot_x - 8))
        label = _truncate_text(draw, state.preset_name.upper(), self.font_bold, max_name_w)
        draw.text((4, 3), label, font=self.font_bold, fill=config.COLOR_INK)

    def _draw_bottom_bar(self, draw: ImageDraw.ImageDraw, state: UIState) -> None:
        y0 = self.height - config.BOTTOM_BAR_HEIGHT
        draw.rectangle([0, y0, self.width - 1, self.height - 1], fill=config.COLOR_CANVAS)
        draw.line([0, y0, self.width - 1, y0], fill=config.COLOR_INK)

        # Left / Right navigation arrows
        draw.text((5, y0 + 4), "<", font=self.font_sm, fill=config.COLOR_INK)
        rw = draw.textlength(">", font=self.font_sm)
        draw.text((self.width - rw - 5, y0 + 4), ">", font=self.font_sm, fill=config.COLOR_INK)

        if state.frame_select_mode:
            hint = "SELECT:SHUTTER"
            hw = draw.textlength(hint, font=self.font_sm)
            draw.text(((self.width - hw) / 2, y0 + 4), hint, font=self.font_sm, fill=config.COLOR_INK)
            return

        if state.video_menu_mode:
            hint = "SET:SHUTTER"
            hw = draw.textlength(hint, font=self.font_sm)
            draw.text(((self.width - hw) / 2, y0 + 4), hint, font=self.font_sm, fill=config.COLOR_INK)
            return

        if state.gallery_mode:
            hint = "G/SHUTTER: BACK"
            hw = draw.textlength(hint, font=self.font_sm)
            draw.text(((self.width - hw) / 2, y0 + 4), hint, font=self.font_sm, fill=config.COLOR_MUTED)
            return

        # Center dot indicator
        total = max(1, state.preset_count)
        max_dots = 11
        if total <= max_dots:
            visible_count = total
            active_pos = state.preset_index
        else:
            visible_count = max_dots
            half = max_dots // 2
            start = max(0, min(state.preset_index - half, total - max_dots))
            active_pos = state.preset_index - start

        spacing = 8
        span = (visible_count - 1) * spacing
        start_x = (self.width - span) // 2
        cy = y0 + 8
        for i in range(visible_count):
            dx = start_x + i * spacing
            if i == active_pos:
                draw.ellipse([dx - 2, cy - 2, dx + 2, cy + 2], fill=config.COLOR_ACCENT)
            else:
                draw.ellipse([dx - 1, cy - 1, dx + 1, cy + 1], fill=config.COLOR_MUTED)

    def _draw_viewfinder_guides(self, draw: ImageDraw.ImageDraw, show_grid: bool) -> None:
        pad = 5
        arm = 6
        x0 = self.vf_x0 + pad
        y0 = self.vf_y0 + pad
        x1 = self.vf_x1 - pad
        y1 = self.vf_y1 - pad

        corners = [
            ((x0, y0), (x0 + arm, y0), (x0, y0 + arm)),
            ((x1, y0), (x1 - arm, y0), (x1, y0 + arm)),
            ((x0, y1), (x0 + arm, y1), (x0, y1 - arm)),
            ((x1, y1), (x1 - arm, y1), (x1, y1 - arm)),
        ]
        # Subtle 1px dark shadow + crisp white corner brackets for contrast on any scene
        for (cx, cy), (hx, hy), (vx, vy) in corners:
            draw.line([(cx + 1, cy + 1), (hx + 1, hy + 1)], fill=config.COLOR_INK)
            draw.line([(cx + 1, cy + 1), (vx + 1, vy + 1)], fill=config.COLOR_INK)
            draw.line([(cx, cy), (hx, hy)], fill=config.COLOR_WHITE)
            draw.line([(cx, cy), (vx, vy)], fill=config.COLOR_WHITE)

        if show_grid:
            vf_w, vf_h = config.VIEWFINDER_SIZE
            for tx in (self.vf_x0 + vf_w // 3, self.vf_x0 + (2 * vf_w) // 3):
                for ty in (self.vf_y0 + vf_h // 3, self.vf_y0 + (2 * vf_h) // 3):
                    draw.rectangle([tx, ty, tx + 1, ty + 1], fill=config.COLOR_INK)
                    draw.point((tx, ty), fill=config.COLOR_WHITE)

    def _draw_badge(self, draw: ImageDraw.ImageDraw, text: str, center_y: int) -> None:
        label = _truncate_text(draw, text.upper(), self.font_bold, config.VIEWFINDER_SIZE[0] - 16)
        tw = int(draw.textlength(label, font=self.font_bold))
        pad_x = 6
        pad_y = 3
        bw = tw + pad_x * 2
        bh = 13
        bx0 = (self.width - bw) // 2
        by0 = center_y - bh // 2
        bx1 = bx0 + bw
        by1 = by0 + bh
        draw.rectangle([bx0, by0, bx1, by1], fill=config.COLOR_WHITE, outline=config.COLOR_INK, width=1)
        draw.text((bx0 + pad_x, by0 + pad_y - 1), label, font=self.font_bold, fill=config.COLOR_INK)
