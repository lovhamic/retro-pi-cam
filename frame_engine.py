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

_FRAME_LABELS: Dict[str, str] = {
    "0aa38a1d287b85b079c8c92f96140b36.jpg": "NOKIA",
    "0fdeeb205a3e6876b687dcf111f95dcd.jpg": "ARCADE",
    "5d6f2df240c1b5ba3bc73550c3964552.jpg": "RETRO TV",
    "a2e326ca98a040d064c62cccee5c66a1.jpg": "WMP RETRO",
    "ce8e1b7a49486d3d01c369ad9c25f794.jpg": "WMP BLUE",
    "download (3).png": "GINGHAM",
    "download (4).png": "STARRY",
    "download (5).png": "KIKI CAT",
    "download (6).png": "ROCKSTAR",
    "download (7).png": "2026 CAM",
    "download (8).png": "COLLAGE",
    "download.png": "GRAFFITI",
    "f5bea664534111d9653990d1fb051c46.jpg": "PIXEL",
}


def get_frame_label(path: Path) -> str:
    """Return concise human-readable uppercase label for a frame file."""
    mapped = _FRAME_LABELS.get(path.name.lower())
    if mapped:
        return mapped
    stem = "".join(ch if ch.isalnum() or ch in (" ", "-", "_") else " " for ch in path.stem)
    cleaned = " ".join(stem.replace("_", " ").split()).upper()
    return (cleaned[:12] or "FRAME")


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


def _trim_flat_margin(rgba: Image.Image) -> Image.Image:
    """Trim wide uniform solid outer letterbox margins (e.g., solid grey padding) if present."""
    arr = np.asarray(rgba, dtype=np.uint8)
    rgb = arr[..., :3]
    h, w = rgb.shape[:2]
    col_span = np.ptp(rgb, axis=0).max(axis=1)
    row_span = np.ptp(rgb, axis=1).max(axis=1)
    left = 0
    while left < w // 3 and int(col_span[left]) < 6:
        left += 1
    right = w - 1
    while right > (2 * w) // 3 and int(col_span[right]) < 6:
        right -= 1
    top = 0
    while top < h // 3 and int(row_span[top]) < 6:
        top += 1
    bottom = h - 1
    while bottom > (2 * h) // 3 and int(row_span[bottom]) < 6:
        bottom -= 1

    # Only trim if substantial flat padding exists on opposite margins
    x0 = left if (left > w * 0.08 and (w - 1 - right) > w * 0.08) else 0
    x1 = (right + 1) if x0 > 0 else w
    y0 = top if (top > h * 0.08 and (h - 1 - bottom) > h * 0.08) else 0
    y1 = (bottom + 1) if y0 > 0 else h
    if (x0, y0, x1, y1) != (0, 0, w, h) and (x1 - x0) >= 64 and (y1 - y0) >= 64:
        return rgba.crop((x0, y0, x1, y1))
    return rgba


def _extract_cutout_rgba(path: Path) -> Optional[Tuple[Image.Image, Tuple[int, int, int, int]]]:
    """Load a frame image, orient horizontally, auto-cut interior background, and return RGBA + box."""
    with Image.open(path) as im:
        rgba = im.convert("RGBA")

    if rgba.height / max(1, rgba.width) > 1.15:
        rgba = rgba.transpose(Image.Transpose.ROTATE_90)
    rgba = _trim_flat_margin(rgba)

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
        self._thumb_cache: Dict[
            Tuple[Path, Tuple[int, int]],
            Optional[Tuple[Image.Image, Tuple[int, int], Tuple[int, int, int, int]]],
        ] = {}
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

    def find_by_name(self, filename: Optional[str]) -> Optional[Path]:
        if not filename:
            return None
        for path in self.frame_paths:
            if path.name == filename:
                return path
        return None

    def label_for(self, path: Path) -> str:
        return get_frame_label(path)

    def _get_cutout(self, path: Path) -> Optional[Tuple[Image.Image, Tuple[int, int, int, int]]]:
        with self._lock:
            if path in self._cache:
                return self._cache[path]

        extracted = _extract_cutout_rgba(path)
        with self._lock:
            self._cache[path] = extracted
        return extracted

    def render_preview_thumbnail(
        self,
        vf_rgb: np.ndarray,
        frame_path: Path,
        size: Tuple[int, int] = config.VIEWFINDER_SIZE,
    ) -> Optional[np.ndarray]:
        """Composite live viewfinder vf_rgb behind a cached mini cutout for Setup scrolling."""
        key = (frame_path, size)
        with self._lock:
            cached = self._thumb_cache.get(key)
            has_key = key in self._thumb_cache

        if not has_key:
            cutout = self._get_cutout(frame_path)
            if cutout is None:
                cached = None
            else:
                frame_rgba, (x0, y0, x1, y1) = cutout
                fw, fh = frame_rgba.size
                tw, th = size
                scale = min(tw / fw, th / fh)
                nw, nh = max(1, int(round(fw * scale))), max(1, int(round(fh * scale)))
                ox, oy = (tw - nw) // 2, (th - nh) // 2
                thumb_rgba = frame_rgba.resize((nw, nh), Image.Resampling.BILINEAR)
                bx0 = ox + int(round(x0 * scale))
                by0 = oy + int(round(y0 * scale))
                bx1 = max(bx0 + 1, ox + int(round(x1 * scale)))
                by1 = max(by0 + 1, oy + int(round(y1 * scale)))
                cached = (thumb_rgba, (ox, oy), (bx0, by0, bx1, by1))
            with self._lock:
                self._thumb_cache[key] = cached

        if cached is None:
            return None
        thumb_rgba, (ox, oy), (bx0, by0, bx1, by1) = cached
        bw, bh = max(1, bx1 - bx0), max(1, by1 - by0)
        fitted = _cover_fit_pil(vf_rgb, (bw, bh))
        canvas = Image.new("RGBA", size, (*config.COLOR_CANVAS, 255))
        canvas.paste(fitted.convert("RGBA"), (bx0, by0))
        canvas.paste(thumb_rgba, (ox, oy), thumb_rgba)
        return np.asarray(canvas.convert("RGB"), dtype=np.uint8)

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
