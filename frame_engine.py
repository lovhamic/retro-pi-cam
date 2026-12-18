"""Automatic interior-background cutout & random retro frame compositor."""

from __future__ import annotations

import random
import threading
from collections import deque
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageFilter

import config

_VALID_FRAME_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def _cover_fit_pil(photo_rgb: np.ndarray, target_size: Tuple[int, int]) -> Image.Image:
    """Scale and center-crop RGB array to fill target_size without distortion."""
    tw, th = max(1, int(target_size[0])), max(1, int(target_size[1]))
    src = Image.fromarray(photo_rgb, mode="RGB")
    sw, sh = src.size
    if sw == tw and sh == th:
        return src
    scale = max(tw / sw, th / sh)
    rw = max(1, int(round(sw * scale)))
    rh = max(1, int(round(sh * scale)))
    resized = src.resize((rw, rh), Image.Resampling.LANCZOS)
    x0 = max(0, (rw - tw) // 2)
    y0 = max(0, (rh - th) // 2)
    return resized.crop((x0, y0, x0 + tw, y0 + th))


def _extract_cutout_rgba(path: Path) -> Optional[Tuple[Image.Image, Tuple[int, int, int, int]]]:
    """Load a frame image, auto-cut opaque interior background if needed, and return RGBA + cutout box."""
    with Image.open(path) as im:
        rgba = im.convert("RGBA")

    arr = np.asarray(rgba, dtype=np.uint8)
    alpha = arr[..., 3]
    if int(alpha.max()) < 10:
        return None  # Skip empty transparent placeholder files

    h, w = alpha.shape
    clear_frac = float(np.mean(alpha < 32))
    opaque_frac = float(np.mean(alpha > 220))

    if clear_frac > 0.02 and opaque_frac > 0.05:
        out_rgba = rgba
    else:
        rgb = arr[..., :3]
        cy, cx = h // 2, w // 2
        patch = rgb[max(0, cy - 4):min(h, cy + 5), max(0, cx - 4):min(w, cx + 5)].astype(np.float32)
        seed_rgb = np.median(patch.reshape(-1, 3), axis=0)
        seed_lum = float(0.299 * seed_rgb[0] + 0.587 * seed_rgb[1] + 0.114 * seed_rgb[2])
        seed_chroma = float(seed_rgb.max() - seed_rgb.min())

        is_dark_screen = seed_lum < 40.0 and seed_chroma < 30.0
        is_bright_neutral = seed_lum > 175.0 and seed_chroma < 45.0

        def _bg_mask(rgb_img: np.ndarray, *, loose: bool = False) -> np.ndarray:
            rf = rgb_img.astype(np.int32)
            mx = rf.max(axis=2)
            mn = rf.min(axis=2)
            chroma = mx - mn
            lum = (77 * rf[..., 0] + 150 * rf[..., 1] + 29 * rf[..., 2]) >> 8
            if is_dark_screen:
                return (mx < 32) & (chroma < 28)
            if is_bright_neutral:
                if loose:
                    return (lum > 138) & (chroma < 40)
                return (lum > 172) & (chroma < 48)
            diff = rf - seed_rgb.astype(np.int32)[None, None, :]
            dist2 = (diff * diff).sum(axis=2)
            thresh = 72 if loose else 58
            return dist2 <= (thresh * thresh)

        # Fast flood-fill from interior center on <=360px coarse grid
        scale = min(1.0, 360.0 / max(w, h))
        sw = max(16, int(round(w * scale)))
        sh = max(16, int(round(h * scale)))
        small_rgb = np.asarray(
            Image.fromarray(rgb, mode="RGB").resize((sw, sh), Image.Resampling.BILINEAR),
            dtype=np.uint8,
        )
        cand_s = _bg_mask(small_rgb)
        sy, sx = sh // 2, sw // 2
        if not cand_s[sy, sx]:
            win = cand_s[max(0, sy - 15):min(sh, sy + 15), max(0, sx - 15):min(sw, sx + 15)]
            ys, xs = np.where(win)
            if len(ys) > 0:
                sy = max(0, sy - 15) + int(ys[0])
                sx = max(0, sx - 15) + int(xs[0])

        hole_s = np.zeros((sh, sw), dtype=bool)
        if cand_s[sy, sx]:
            q = deque([(sy, sx)])
            hole_s[sy, sx] = True
            while q:
                y, x = q.popleft()
                for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                    if 0 <= ny < sh and 0 <= nx < sw and not hole_s[ny, nx] and cand_s[ny, nx]:
                        hole_s[ny, nx] = True
                        q.append((ny, nx))

        if float(np.mean(hole_s)) < 0.05:
            return None  # Failed to find a valid interior window

        hole_s_img = Image.fromarray((hole_s.astype(np.uint8) * 255), mode="L")
        hole_dilated_up = np.asarray(
            hole_s_img.filter(ImageFilter.MaxFilter(5)).resize((w, h), Image.Resampling.NEAREST),
            dtype=np.uint8,
        ) > 127
        cand_full = _bg_mask(rgb, loose=False)
        hole_full = hole_dilated_up & cand_full

        # Clean isolated paper-crease speckles inside interior core & trim 1px colored LCD halo
        if is_bright_neutral or not is_dark_screen:
            core_up = np.asarray(
                hole_s_img.filter(ImageFilter.MinFilter(5)).resize((w, h), Image.Resampling.NEAREST),
                dtype=np.uint8,
            ) > 127
            hole_full = hole_full | (core_up & _bg_mask(rgb, loose=True))

        new_alpha = np.where(hole_full, 0, 255).astype(np.uint8)
        a_img = Image.fromarray(new_alpha, mode="L").filter(ImageFilter.GaussianBlur(radius=0.7))
        out_rgba = Image.fromarray(np.dstack([rgb, np.asarray(a_img, dtype=np.uint8)]), mode="RGBA")

    # Upscale small frames so 1080p captures stay crisp inside the frame cutout
    if max(w, h) < 1000:
        up_scale = 1200.0 / max(w, h)
        nw = int(round(w * up_scale))
        nh = int(round(h * up_scale))
        out_rgba = out_rgba.resize((nw, nh), Image.Resampling.LANCZOS)

    out_alpha = np.asarray(out_rgba.getchannel("A"), dtype=np.uint8)
    ys, xs = np.where(out_alpha < 128)
    if len(xs) > 0:
        box = (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)
    else:
        box = (0, 0, out_rgba.width, out_rgba.height)

    return out_rgba, box


class FrameEngine:
    """Discovers frames in config.FRAMES_DIR, caches cutouts, and composites random frames."""

    def __init__(self, frames_dir: Path = config.FRAMES_DIR) -> None:
        self.frames_dir = Path(frames_dir)
        self._lock = threading.Lock()
        self._cache: Dict[Path, Optional[Tuple[Image.Image, Tuple[int, int, int, int]]]] = {}
        self.frame_paths: List[Path] = self._discover_frames()

    def _discover_frames(self) -> List[Path]:
        if not self.frames_dir.exists():
            return []
        candidates = sorted(
            p for p in self.frames_dir.iterdir()
            if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in _VALID_FRAME_EXTS
        )
        valid: List[Path] = []
        for path in candidates:
            try:
                with Image.open(path) as im:
                    if im.mode in ("RGBA", "LA"):
                        _, amax = im.getchannel("A").getextrema()
                        if amax < 10:
                            continue
                valid.append(path)
            except Exception:
                continue
        return valid

    @property
    def has_frames(self) -> bool:
        return len(self.frame_paths) > 0

    @property
    def count(self) -> int:
        return len(self.frame_paths)

    def _get_cutout(self, path: Path) -> Optional[Tuple[Image.Image, Tuple[int, int, int, int]]]:
        with self._lock:
            if path in self._cache:
                return self._cache[path]

        extracted = _extract_cutout_rgba(path)
        with self._lock:
            self._cache[path] = extracted
        return extracted

    def apply_frame(self, photo_rgb: np.ndarray, frame_path: Path) -> Optional[np.ndarray]:
        """Composite photo_rgb behind the cutout window of frame_path."""
        cutout = self._get_cutout(frame_path)
        if cutout is None:
            return None
        frame_rgba, (x0, y0, x1, y1) = cutout
        hw = max(1, x1 - x0)
        hh = max(1, y1 - y0)
        fitted_photo = _cover_fit_pil(photo_rgb, (hw, hh))

        canvas = Image.new("RGBA", frame_rgba.size, (0, 0, 0, 255))
        canvas.paste(fitted_photo.convert("RGBA"), (x0, y0))
        composited = Image.alpha_composite(canvas, frame_rgba).convert("RGB")
        return np.asarray(composited, dtype=np.uint8)

    def apply_random_frame(
        self,
        photo_rgb: np.ndarray,
        rng: Optional[random.Random] = None,
    ) -> Optional[Tuple[np.ndarray, str]]:
        """Pick a random usable frame and composite photo_rgb inside it."""
        if not self.frame_paths:
            return None
        candidates = list(self.frame_paths)
        chooser = rng or random
        chooser.shuffle(candidates)
        for path in candidates:
            try:
                out = self.apply_frame(photo_rgb, path)
                if out is not None:
                    return out, path.name
            except Exception as exc:
                print(f"[FrameEngine] Skipping {path.name}: {exc}")
        return None
